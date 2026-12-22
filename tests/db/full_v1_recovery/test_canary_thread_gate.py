"""FV1-RECOVERY-CANARY（UCV-12）：正式對話入口的分租戶渠道閘門與停寫後查核。

走正式 schema、app_role、WSGI 與新連線。只模擬登入、渠道 provider、供應商與模型輸出。
"""
import json
from types import SimpleNamespace

import pytest

from db.repository import db, full_v1
from services.aftercare.service import operation_key
from services.aftercare.thread_tools import RemedyRuntime
from services.application.http import Application, StaticSessionResolver
from services.application.threads import ThreadRuntime
from services.conversations.agent import View
from services.conversations.context import read_tool_receipts
from services.conversations.text import load_text_thread_state
from services.ops.canary import CanaryRegistry, ChannelFlag, measure_unresolved
from services.ops.telemetry import TelemetryHandler
from tests.db.full_v1_aftercare.test_thread_tools_pg import prepare
from tests.db.full_v1_application.test_thread_http import Provider, login
from tests.db.full_v1_schema.test_thread import inbound, ref, room, stores, uid  # noqa: F401
from tests.full_v1.application.test_http_entrypoint import call


@pytest.fixture
def telemetry():
    exported = []
    handler = TelemetryHandler(exported.append).attach()
    yield SimpleNamespace(handler=handler, exported=exported)
    handler.close()


def enable(registry, x, channel):
    return registry.with_flag(ChannelFlag(x["store"], channel, "MOCK", mode="ENABLED", single_owner=True))


def test_inbound_is_closed_by_default_and_redelivers_once_after_stop(conn, stores, app_database_url, telemetry):
    actor, x, other = stores
    thread = uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        line = room(conn, x, "LINE", thread, [x["case"]])
        web = room(conn, x, "WEB", thread, [x["case"]])
    # Provider 自報渠道刻意與資料列不同，閘門只採信 source_account。
    providers = dict(line=Provider(x, actor, "TEXT", line, inbound(x, line[0], 1)),
                     web=Provider(x, actor, "TEXT", web, inbound(x, web[0], 1)))
    state = SimpleNamespace(registry=CanaryRegistry())
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
                            channels=lambda c, ctx, tid, name: providers[name], canary=lambda: state.registry)
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor), "south": login(other, actor)}),
                      workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"

    def send(provider="line", payload="synthetic-private-text", token="merchant"):
        return call(app, "POST", path + "inbound", token=token,
                    body=dict(provider=provider, payload=payload, signature="verified"))[:2]

    def stored():
        with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
            return tuple(conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s", (x["store"],)).fetchone()[0]
                         for table in ("inbox_event", "conversation_event", "outbox_event"))

    empty = stored()

    def assert_blocked(provider="line"):
        status, problem = send(provider)
        assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")

    # 預設關閉，另一租戶啟用也不影響本店。
    assert_blocked()
    state.registry = enable(state.registry, other, "LINE")
    assert_blocked()
    assert stored() == empty and providers["line"].acks == []

    state.registry = enable(state.registry, x, "LINE")
    assert_blocked("web")
    assert send()[1]["outcome"] == "CREATED"
    assert send()[1]["outcome"] == "DUPLICATE"
    # 他店登入不能借用本店的啟用設定。
    assert send(token="south")[0] == 403
    accepted = stored()

    # 停寫期間新事件不寫入也不 ACK，讀取照常。恢復後以原事件重送只建立一次。
    state.registry = state.registry.stop_mutations(x["store"], "LINE", policy_version="v2")
    providers["line"].record = inbound(x, line[0], 1)
    assert_blocked()
    assert stored() == accepted and providers["line"].acks == ["CREATED", "DUPLICATE"]
    state.registry = enable(state.registry, x, "LINE")
    assert [send()[1]["outcome"] for _ in range(2)] == ["CREATED", "DUPLICATE"]
    assert stored()[1] == accepted[1] + 1

    counts = telemetry.handler.drain(x["store"])
    assert (counts.cross_tenant_rejections, counts.scope_denied) == (0, 0)
    assert telemetry.handler.drain(other["store"]).scope_denied == 1
    gates = [r["attributes"] for r in telemetry.exported if r.get("event_name") == "canary_gate"]
    assert [(g["travel.channel"], g["travel.outcome"]) for g in gates[:4]] == [
        ("LINE", "DEFAULT_DISABLED"), ("LINE", "DEFAULT_DISABLED"), ("WEB", "DEFAULT_DISABLED"), ("LINE", "ENABLED")]
    assert "synthetic-private-text" not in json.dumps(telemetry.exported)


def test_stopped_channel_reconciles_unknown_with_original_key_only(conn, stores, app_database_url, telemetry):
    """啟用後逾時成為 UNKNOWN，停寫後仍以原鍵查回結果，不再送出第二次。"""
    actor, x, _ = stores
    source, selected, owner, _ = prepare(conn, stores, "RESCHEDULE")
    binding = selected.binding
    tenant, thread, sid = x["store"], binding["thread"]["id"], binding["session"]["id"]
    plan = source.approved["plan"]
    key = operation_key(plan["order"], "RESCHEDULE", plan["source"])
    tool = "aftercare.reschedule.propose"
    proposal = dict(schema_version="1.1", tenant_id=tenant, binding=binding, proposal=ref(x, selected.preview),
                    proposal_revision=1, request_hash=selected.digest, expires_at=plan["source"]["expires_at"],
                    output=dict(tool=tool))
    origin = dict(schema_version="1.0", tenant_id=tenant, source=ref(x, x["source"]), account=ref(x, x["account"]),
                  scope=ref(x, tenant), external_ref="mock", observed_at="2026-01-01T00:00:00Z",
                  source_revision="1", usage="ACTIVE", purpose="RESCHEDULE")
    operation = dict(schema_version="1.0", tenant_id=tenant, actor=owner["owner"], ownership=owner,
                     task=ref(x, uid()), resource=binding["resource"], target_revision=plan["order"]["revision"],
                     demand_revision=1, operation="aftercare.reschedule", business_key=key,
                     request_hash=selected.digest, policy_version="v1", source=origin)
    source.replies = ["TIMEOUT", "SUCCEEDED"]
    state = SimpleNamespace(registry=CanaryRegistry(), models=0)

    def run(connection):
        source.conn = connection

        def options(*_):
            def read(c):
                revision = load_text_thread_state(c, thread_id=thread)["revision"]
                current = dict(binding, thread_revision=revision)
                rows = read_tool_receipts(c, current)
                return View(current, [], [] if rows else [proposal], rows, operation if not rows else None)

            def model(context):
                state.models += 1
                return dict(tool="receipt.lookup" if context["receipts"] else tool)

            return dict(read=read, model=model, holder="worker",
                        aftercare=RemedyRuntime(connection, actor, source, source,
                                                lambda *_: (selected, owner, True)))

        runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK", turns=options,
                                canary=lambda: state.registry)
        app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
        return call(app, "POST", f"/v1/threads/{thread}/turn", body=dict(session_id=sid))[:2]

    def unresolved():
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            return measure_unresolved(conn, tenant_id=tenant)

    # 未啟用時連模型都不呼叫，也不產生任務。
    assert run(conn)[0] == 422 and state.models == 0 and source.calls == []
    assert unresolved().unknown == 0

    state.registry = enable(state.registry, x, "LINE")
    status, first = run(conn)
    assert (status, first["status"]) == (200, "UNKNOWN") and source.calls == [("submit", key)]
    assert unresolved().unknown == 1

    # 停寫並換新連線，模擬回退前重建的程序。
    state.registry = state.registry.stop_mutations(tenant, "LINE", policy_version="v2")
    with db.connect(app_database_url) as fresh:
        status, final = run(fresh)
        assert (status, final["status"]) == (200, "SUCCEEDED")
        models = state.models
        # 已無未決收據，停寫中的渠道不再接受新回合。
        assert run(fresh)[0] == 422 and state.models == models
    assert source.calls == [("submit", key), ("lookup", key)]
    assert unresolved().unknown == 0
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("SELECT count(*) FROM remedy_action WHERE tenant_id=%s AND business_key=%s",
                            (tenant, key)).fetchone() == (1,)

    operations = [r["attributes"] for r in telemetry.exported if r.get("event_name") == "conversation_operation"]
    assert [o["travel.outcome"] for o in operations] == ["UNKNOWN", "SUCCEEDED"]
    for record, receipt in zip(operations, (first["receipt"], final["receipt"])):
        assert (record["travel.thread_id"], record["travel.channel_session_id"], record["travel.case_id"],
                record["travel.owner_epoch"]) == (thread, sid, x["case"], 1)
        assert record["travel.operation_ref"] == record["travel.event_id"] == receipt["id"]


def test_unresolved_counts_open_and_unknown_reply_deliveries(conn, stores):
    """投遞已開始未記錄、結果 UNKNOWN 與未派送的回覆都阻擋回退，補查後才解除。"""
    from db.repository.outbox_inbox_repository import append_next_outbox_event

    actor, x, other = stores
    tenant, reply, attempt = x["store"], uid(), uid()
    at = "2026-01-01T00:00:00+00:00"

    def append(kind, aggregate, aggregate_id, event_id=None, **payload):
        append_next_outbox_event(conn, tenant_id=tenant, event_id=event_id or uid(), aggregate_type=aggregate,
                                 aggregate_id=aggregate_id, event_type="Conversation." + kind,
                                 schema_version="1.0", payload=payload, occurred_at=at)

    def counts():
        found = measure_unresolved(conn, tenant_id=tenant)
        return found.pending, found.unknown, found.in_flight

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert counts() == (0, 0, 0)
        append("CustomerReplyRequested", "Case", x["case"])
        assert counts() == (1, 0, 0)
        append("DeliveryAttemptStarted", "CustomerReplyDispatch", attempt)
        assert counts() == (1, 1, 0)
        append("DeliveryAttemptRecorded", "CustomerReplyDelivery", reply, attempt, attempt_id=attempt, status="UNKNOWN")
        assert counts() == (1, 1, 0)
        append("DeliveryAttemptReconciled", "CustomerReplyDelivery", reply, attempt_id=attempt, status="DELIVERED")
        assert counts() == (1, 0, 0)
    with full_v1.store_transaction(conn, tenant_id=other["store"], actor_id=actor):
        with pytest.raises(ValueError, match="tenant"):
            measure_unresolved(conn, tenant_id=tenant)
