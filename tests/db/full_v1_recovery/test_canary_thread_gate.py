"""FV1-RECOVERY-CANARY（UCV-12）：正式對話入口的分租戶渠道閘門與停寫後查核。

走正式 schema、app_role、WSGI 與新連線。只模擬登入、渠道 provider、供應商與模型輸出。
"""
import json
from types import SimpleNamespace

import pytest

from db.repository import db, full_v1
from db.repository.outbox_inbox_repository import append_next_outbox_event
from services.aftercare.service import operation_key
from services.aftercare.thread_tools import RemedyRuntime
from services.application.http import Application, StaticSessionResolver
from services.application.threads import ThreadRuntime
from services.conversations.agent import View
from services.conversations.context import read_tool_receipts
from services.conversations.text import load_text_thread_state
from services.delivery.receipt_replay import RECEIPT_SCHEMA
from services.ops.canary import (
    CanaryRegistry, ChannelFlag, UnresolvedOperations, assess_rollback_readiness, measure_unresolved,
)
from services.ops.telemetry import TelemetryHandler
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService
from tests.db.full_v1_aftercare.test_thread_tools_pg import prepare
from tests.db.full_v1_application.test_thread_http import Provider, login
from tests.db.full_v1_recovery.test_transfer_metrics import _active_session
from tests.db.full_v1_schema.test_thread import inbound, ref, room, stores, uid  # noqa: F401
from tests.full_v1.application.test_http_entrypoint import call


@pytest.fixture
def telemetry():
    exported = []
    handler = TelemetryHandler(exported.append).attach()
    yield SimpleNamespace(handler=handler, exported=exported)
    handler.close()


def enable(registry, x, channel, policy_version="v1"):
    return registry.with_flag(ChannelFlag(x["store"], channel, "MOCK", mode="ENABLED", single_owner=True,
                                          policy_version=policy_version))


def assess(conn, actor, x, registry, *, external_committed):
    """未決計數一律讀自資料庫，判定對象是目前的 LINE 開關。"""
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        found = measure_unresolved(conn, tenant_id=x["store"])
    return found, assess_rollback_readiness(registry.flag(x["store"], "LINE"), unresolved=found,
                                            schema_compatible=True, external_committed=external_committed)


def gate_records(telemetry, x):
    return [(r["attributes"].get("travel.policy_version"), r["attributes"]["travel.outcome"])
            for r in telemetry.exported
            if r.get("event_name") == "canary_gate" and r["attributes"]["travel.tenant_id"] == x["store"]]


def append_reply_event(conn, x, kind, aggregate, aggregate_id, event_id=None, **payload):
    append_next_outbox_event(conn, tenant_id=x["store"], event_id=event_id or uid(), aggregate_type=aggregate,
                             aggregate_id=aggregate_id, event_type="Conversation." + kind,
                             schema_version="1.0", payload=payload, occurred_at="2026-01-01T00:00:00+00:00")


def inbound_entry(conn, stores, app_database_url):
    """收件入口。registry 可逐步替換，正式 ThreadRuntime 每次請求都重讀。"""
    actor, x, other = stores
    thread = uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        line = room(conn, x, "LINE", thread, [x["case"]])
        web = room(conn, x, "WEB", thread, [x["case"]])
    # Provider 自報渠道刻意與資料列不同，閘門只採信 source_account。
    providers = dict(line=Provider(x, actor, "TEXT", line, inbound(x, line[0], 1)),
                     web=Provider(x, actor, "TEXT", web, inbound(x, web[0], 1)))
    state = SimpleNamespace(registry=CanaryRegistry(), providers=providers, line=line)
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
                            channels=lambda c, ctx, tid, name: providers[name], canary=lambda: state.registry)
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor), "south": login(other, actor)}),
                      workbench=None, threads=runtime)

    def send(provider="line", payload="synthetic-private-text", token="merchant", thread=thread):
        return call(app, "POST", f"/v1/threads/{thread}/inbound", token=token,
                    body=dict(provider=provider, payload=payload, signature="verified"))[:2]

    def stored(store=x):
        with full_v1.store_transaction(conn, tenant_id=store["store"], actor_id=actor):
            return tuple(conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s",
                                      (store["store"],)).fetchone()[0]
                         for table in ("inbox_event", "conversation_event", "outbox_event"))

    def assert_blocked(provider="line"):
        status, problem = send(provider)
        assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")

    state.send, state.stored, state.assert_blocked = send, stored, assert_blocked
    return state


def test_inbound_is_closed_by_default_and_redelivers_once_after_stop(conn, stores, app_database_url, telemetry):
    _, x, other = stores
    state = inbound_entry(conn, stores, app_database_url)
    providers, line, send = state.providers, state.line, state.send
    stored, assert_blocked = state.stored, state.assert_blocked
    empty = stored()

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


def test_rolled_back_inbound_channel_reopens_with_new_version_and_redelivers_once(
        conn, stores, app_database_url, telemetry):
    """ENABLED v1、STOPPED v2、DISABLED v3、ENABLED v4 依序走完，停用期間被拒的原事件只建立一次。"""
    actor, x, other = stores
    tenant, south, attempt, reply = x["store"], uid(), uid(), uid()
    state = inbound_entry(conn, stores, app_database_url)
    line, stored = state.providers["line"], state.stored
    with full_v1.store_transaction(conn, tenant_id=other["store"], actor_id=actor):
        south_line = room(conn, other, "LINE", south, [other["case"]])
    state.providers["south"] = Provider(other, actor, "TEXT", south_line, inbound(other, south_line[0], 1))
    state.registry = enable(state.registry, other, "LINE", "south-v1")
    south_flag, south_before = state.registry.flag(other["store"], "LINE"), stored(other)

    def flag():
        current = state.registry.flag(tenant, "LINE")
        return current.mode, current.policy_version

    def assert_refused():
        """以新事件送件，不寫入也不 ACK。"""
        line.record = inbound(x, state.line[0], 1)
        before, acks = stored(), list(line.acks)
        state.assert_blocked()
        assert stored() == before and line.acks == acks

    state.registry = enable(state.registry, x, "LINE")
    assert state.send()[1]["outcome"] == "CREATED" and line.acks == ["CREATED"]
    # 停寫前已開始投遞一則回覆，尚無結果。
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        append_reply_event(conn, x, "DeliveryAttemptStarted", "CustomerReplyDispatch", attempt)

    state.registry = state.registry.stop_mutations(tenant, "LINE", policy_version="v2")
    assert flag() == ("STOPPED", "v2")
    assert_refused()

    def assert_rollback_blocked():
        # 只有這則投遞未決，首筆收件沒有另外留下未決回覆。
        found, assessment = assess(conn, actor, x, state.registry, external_committed=False)
        assert found == UnresolvedOperations(pending=0, unknown=1, in_flight=0)
        assert (assessment.action, assessment.blockers) == ("BLOCKED", ("UNKNOWN",))
        with pytest.raises(ValueError, match="BLOCKED"):
            state.registry.rollback(assessment, policy_version="v3")
        assert flag() == ("STOPPED", "v2")

    assert_rollback_blocked()
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        append_reply_event(conn, x, "DeliveryAttemptRecorded", "CustomerReplyDelivery", reply, attempt,
                           attempt_id=attempt, status="UNKNOWN")
    assert_rollback_blocked()
    # 查核結果為未送達，外部沒有成交。
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        append_reply_event(conn, x, "DeliveryAttemptReconciled", "CustomerReplyDelivery", reply,
                           attempt_id=attempt, status="FAILED")
    found, assessment = assess(conn, actor, x, state.registry, external_committed=False)
    assert found == UnresolvedOperations(0, 0, 0)
    assert (assessment.action, assessment.blockers) == ("ROLLBACK_READY", ())

    state.registry = state.registry.rollback(assessment, policy_version="v3")
    assert flag() == ("DISABLED", "v3")
    assert_refused()
    # 本店停用時，另一租戶照常收件。
    assert state.send("south", token="south", thread=south)[1]["outcome"] == "CREATED"

    before = stored()
    state.registry = enable(state.registry, x, "LINE", "v4")
    assert flag() == ("ENABLED", "v4")
    # line.record 仍是停用期間被拒的那一筆。
    assert state.send()[1]["outcome"] == "CREATED"
    created = stored()
    assert created[1] == before[1] + 1
    assert state.send()[1]["outcome"] == "DUPLICATE"
    assert stored() == created and line.acks == ["CREATED", "CREATED", "DUPLICATE"]

    assert gate_records(telemetry, x) == [
        ("v1", "ENABLED"), ("v2", "MUTATIONS_STOPPED"), ("v3", "CHANNEL_DISABLED"),
        ("v4", "ENABLED"), ("v4", "ENABLED")]
    assert gate_records(telemetry, other) == [("south-v1", "ENABLED")]
    assert state.registry.flag(other["store"], "LINE") == south_flag
    assert stored(other)[1] == south_before[1] + 1


def turn_entry(conn, stores, app_database_url):
    """回合入口。每次 run 都重建 ThreadRuntime，source.calls 記錄送達供應商的呼叫。"""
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
    # tool 可指定模型固定選用的工具，未指定時有收據就查核。
    state = SimpleNamespace(registry=CanaryRegistry(), models=0, tool=None, source=source, key=key,
                            thread=thread, sid=sid)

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
                return dict(tool=state.tool or ("receipt.lookup" if context["receipts"] else tool))

            return dict(read=read, model=model, holder="worker",
                        aftercare=RemedyRuntime(connection, actor, source, source,
                                                lambda *_: (selected, owner, True)))

        runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK", turns=options,
                                canary=lambda: state.registry)
        app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
        return call(app, "POST", f"/v1/threads/{thread}/turn", body=dict(session_id=sid))[:2]

    def actions():
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            return conn.execute("SELECT count(*) FROM remedy_action WHERE tenant_id=%s AND business_key=%s",
                                (tenant, key)).fetchone()[0]

    state.run, state.actions = run, actions
    return state


def test_stopped_channel_reconciles_unknown_with_original_key_only(conn, stores, app_database_url, telemetry):
    """啟用後逾時成為 UNKNOWN，停寫後仍以原鍵查回結果，不再送出第二次。"""
    actor, x, _ = stores
    state = turn_entry(conn, stores, app_database_url)
    source, key, run, tenant = state.source, state.key, state.run, x["store"]
    source.replies = ["TIMEOUT", "SUCCEEDED"]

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
    assert state.actions() == 1

    operations = [r["attributes"] for r in telemetry.exported if r.get("event_name") == "conversation_operation"]
    assert [o["travel.outcome"] for o in operations] == ["UNKNOWN", "SUCCEEDED"]
    for record, receipt in zip(operations, (first["receipt"], final["receipt"])):
        assert (record["travel.thread_id"], record["travel.channel_session_id"], record["travel.case_id"],
                record["travel.owner_epoch"]) == (state.thread, state.sid, x["case"], 1)
        assert record["travel.operation_ref"] == record["travel.event_id"] == receipt["id"]


def test_operation_first_proposed_while_rolled_back_submits_once_after_reenable(
        conn, stores, app_database_url, telemetry):
    """操作在回退停用後才首次提出，不呼叫模型與供應商。以新版本恢復後，原業務鍵只送出一次。"""
    actor, x, _ = stores
    state = turn_entry(conn, stores, app_database_url)
    source, tenant = state.source, x["store"]
    # 只備一個回應，第二次 submit 會直接失敗。
    source.replies = ["SUCCEEDED"]

    state.registry = enable(state.registry, x, "LINE")
    state.registry = state.registry.stop_mutations(tenant, "LINE", policy_version="v2")
    # 前置資料沒有留下未決任務，供應商也從未被呼叫，故外部未成交。
    found, assessment = assess(conn, actor, x, state.registry, external_committed=bool(source.calls))
    assert found == UnresolvedOperations(0, 0, 0)
    assert (assessment.action, assessment.blockers) == ("ROLLBACK_READY", ())
    state.registry = state.registry.rollback(assessment, policy_version="v3")
    assert state.registry.flag(tenant, "LINE").mode == "DISABLED"

    status, problem = state.run(conn)
    assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")
    assert (state.models, source.calls, state.actions()) == (0, [], 0)
    assert set(gate_records(telemetry, x)) == {("v3", "CHANNEL_DISABLED")}

    telemetry.exported.clear()
    state.registry = enable(state.registry, x, "LINE", "v4")
    status, first = state.run(conn)
    assert (status, first["status"]) == (200, "SUCCEEDED") and source.calls == [("submit", state.key)]

    # 換新連線重跑。模型改為查核或堅持再提案，都只讀回原收據。
    with db.connect(app_database_url) as fresh:
        for tool in (None, "aftercare.reschedule.propose"):
            state.tool = tool
            status, again = state.run(fresh)
            assert (status, again) == (200, first)
    assert source.calls == [("submit", state.key)] and state.actions() == 1
    assert set(gate_records(telemetry, x)) == {("v4", "ENABLED")}


def test_unresolved_counts_open_and_unknown_reply_deliveries(conn, stores):
    """投遞已開始未記錄、結果 UNKNOWN 與未派送的回覆都阻擋回退，補查後才解除。"""
    actor, x, other = stores
    tenant, reply, attempt = x["store"], uid(), uid()

    def counts():
        found = measure_unresolved(conn, tenant_id=tenant)
        return found.pending, found.unknown, found.in_flight

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert counts() == (0, 0, 0)
        append_reply_event(conn, x, "CustomerReplyRequested", "Case", x["case"])
        assert counts() == (1, 0, 0)
        append_reply_event(conn, x, "DeliveryAttemptStarted", "CustomerReplyDispatch", attempt)
        assert counts() == (1, 1, 0)
        append_reply_event(conn, x, "DeliveryAttemptRecorded", "CustomerReplyDelivery", reply, attempt,
                           attempt_id=attempt, status="UNKNOWN")
        assert counts() == (1, 1, 0)
        append_reply_event(conn, x, "DeliveryAttemptReconciled", "CustomerReplyDelivery", reply,
                           attempt_id=attempt, status="DELIVERED")
        assert counts() == (1, 0, 0)
    with full_v1.store_transaction(conn, tenant_id=other["store"], actor_id=actor):
        with pytest.raises(ValueError, match="tenant"):
            measure_unresolved(conn, tenant_id=tenant)


def test_open_voice_transfer_blocks_rollback_until_terminal(conn, tenant_a, tenant_b, case_factory):
    """正式 VoiceService 受理的轉接在 REQUESTED、RINGING 都阻擋回退，終態才解除，他店不計入。"""
    voice = VoiceService(transfer_destinations={"desk"})
    registry = CanaryRegistry([
        ChannelFlag(tenant, "VOICE", "MOCK", mode="STOPPED", single_owner=True) for tenant in (tenant_a, tenant_b)])

    def assess(tenant):
        with db.tenant_transaction(conn, tenant):
            found = measure_unresolved(conn, tenant_id=tenant)
        return found, assess_rollback_readiness(registry.flag(tenant, "VOICE"), unresolved=found,
                                                schema_compatible=True, external_committed=False)

    def apply(transfer, status, receipt):
        with db.tenant_transaction(conn, tenant_a):
            voice.apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=transfer, status=status,
                                        provider_result_ref=receipt)

    def assert_blocked(blocker, **counts):
        found, assessment = assess(tenant_a)
        assert found == UnresolvedOperations(**(dict(pending=0, unknown=0, in_flight=0) | counts))
        assert (assessment.action, assessment.blockers) == ("BLOCKED", (blocker,))
        with pytest.raises(ValueError, match="BLOCKED"):
            registry.rollback(assessment, policy_version="v2")

    def assert_ready(tenant):
        found, assessment = assess(tenant)
        assert found == UnresolvedOperations(0, 0, 0)
        assert registry.rollback(assessment, policy_version="v2").flag(tenant, "VOICE").mode == "DISABLED"

    assert_ready(tenant_a)
    for terminal in ("FAILED", "CONNECTED"):
        session = _active_session(voice, conn, tenant_a, case_factory)
        with db.tenant_transaction(conn, tenant_a):
            transfer = voice.request_transfer(conn, tenant_id=tenant_a, session_id=session, destination_ref="desk")
        assert_blocked("PENDING", pending=1)
        apply(transfer, "RINGING", "ring")
        assert_blocked("PENDING", pending=1)
        assert_ready(tenant_b)
        apply(transfer, terminal, "provider-result")
        assert_ready(tenant_a)

    # 沒有供應商結果的 CONNECTED 不足以證明接通，不能當成已排空。
    session = _active_session(voice, conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        transfer = voice.request_transfer(conn, tenant_id=tenant_a, session_id=session, destination_ref="desk")
    apply(transfer, "RINGING", "ring")
    apply(transfer, "CONNECTED", None)
    assert_blocked("UNKNOWN", unknown=1)
    assert_ready(tenant_b)


@pytest.mark.parametrize("ringing", [False, True])
def test_late_transfer_failure_after_close_unblocks_rollback(conn, tenant_a, tenant_b, case_factory, ringing):
    """通話先關閉時，晚到的響鈴與接通不能解除阻擋，供應商回報的失敗才可以。他店各自計數。"""
    voice = VoiceService(transfer_destinations={"desk"})

    def pending(tenant):
        session = _active_session(voice, conn, tenant, case_factory)
        with db.tenant_transaction(conn, tenant):
            return session, voice.request_transfer(conn, tenant_id=tenant, session_id=session, destination_ref="desk")

    def assess(tenant):
        with db.tenant_transaction(conn, tenant):
            found = measure_unresolved(conn, tenant_id=tenant)
        flag = ChannelFlag(tenant, "VOICE", "MOCK", mode="STOPPED", single_owner=True)
        return found.pending, found.unknown, found.in_flight, assess_rollback_readiness(
            flag, unresolved=found, schema_compatible=True, external_committed=False).action

    def report(status):
        """回傳拒絕原因與入帳後的回退判定。"""
        rejected = None
        with db.tenant_transaction(conn, tenant_a):
            try:
                voice.apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=transfer, status=status,
                                            provider_result_ref="late")
            except VoiceStateConflict as exc:
                rejected = str(exc)
        return rejected, assess(tenant_a)

    session, transfer = pending(tenant_a)
    pending(tenant_b)
    if ringing:
        assert report("RINGING")[0] is None
    with db.tenant_transaction(conn, tenant_a):
        voice.close_session(conn, tenant_id=tenant_a, session_id=session)
    blocked = (1, 0, 0, "BLOCKED")
    assert assess(tenant_a) == assess(tenant_b) == blocked
    for status in ("RINGING", "CONNECTED"):
        assert report(status) == ("invalid transfer/session transition", blocked)
    assert report("FAILED") == (None, (0, 0, 0, "ROLLBACK_READY"))
    assert assess(tenant_b) == blocked


def test_unresolved_counts_received_inbox_until_processed(conn, tenant_a, tenant_b):
    """已收未投影的收件阻擋回退。通知回執以 RECEIVED 為常態，由通知狀態計數，不重複計入。"""
    from db.repository.outbox_inbox_repository import mark_inbox_processed, record_inbound_event

    def record(payload):
        event = uid()
        record_inbound_event(conn, tenant_id=tenant_a, event_id=event, connector_account_id=None, environment="MOCK",
                             producer="fixture", source_event_id=event, raw_hash="a" * 64, raw_payload=payload)
        return event

    def counts(tenant):
        with db.tenant_transaction(conn, tenant):
            return measure_unresolved(conn, tenant_id=tenant)

    with db.tenant_transaction(conn, tenant_a):
        record(dict(schema=RECEIPT_SCHEMA))
    assert counts(tenant_a) == UnresolvedOperations(0, 0, 0)
    with db.tenant_transaction(conn, tenant_a):
        event = record(dict(text="synthetic"))
    assert counts(tenant_a) == UnresolvedOperations(pending=1, unknown=0, in_flight=0)
    assert counts(tenant_b) == UnresolvedOperations(0, 0, 0)
    with db.tenant_transaction(conn, tenant_a):
        mark_inbox_processed(conn, tenant_id=tenant_a, event_id=event, processed_at="2026-01-01T00:00:00+00:00")
    assert counts(tenant_a) == UnresolvedOperations(0, 0, 0)
