"""FV1-INTEGRATE-THREAD 的訂單通知重連與執行結果收件邊界。"""
from dataclasses import asdict, replace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from psycopg.rows import dict_row

from connectors.messaging import VerifiedInboundTextEnvelope
from db.repository import db, full_v1
from services.application.__main__ import create_dev_application
from services.application.http import StaticSessionResolver
from services.delivery.orders import CONTRACT, Notice
from services.delivery.policy_events import append_policy_event
from services.delivery.service import notification_center
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_execution._helpers import create_store_case, make_mock_connector, setup_store
from tests.db.test_fulfillment_workflow import _accept_and_approve, connector, fulfillment


@pytest.fixture
def store(admin_database_url, app_database_url):
    app = create_dev_application(app_database_url)
    merchant = app._sessions.resolve("Bearer dev-merchant")
    return setup_store(admin_database_url, app_database_url, actor_id=UUID(merchant.actor["actor_id"]))


@pytest.fixture
def tenant_a(store):
    return store["tenant_id"]


def _application(url, store):
    app = create_dev_application(url)
    merchant = app._sessions.resolve("Bearer dev-merchant")
    north = replace(merchant, tenant_id=store["tenant_id"])
    app._sessions = StaticSessionResolver({
        "north": north,
        "write-only": replace(north, capabilities=frozenset({"workbench:write"})),
        "south": replace(merchant, tenant_id=store["south_tenant_id"]),
    })
    return app


@pytest.fixture
def accepted_notice(store, tenant_a, conn, app_database_url, fulfillment):
    # 沿用訂單履約流程，只有外部訂位、通知渠道及登入使用合成資料。
    actor, account = store["actor"], store["account_id"]
    with conn.transaction():
        conn.execute("SELECT set_config('app.actor_id', %s, false)", (actor,))
    case = create_store_case(app_database_url, tenant_id=tenant_a, actor_id=actor)
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case)
    work = accepted["work"]
    scope = dict(tenant_id=tenant_a, work_id=work["id"])
    source = dict(connector_account_id=account, environment="MOCK", producer="notify-channel")
    with db.tenant_transaction(conn, tenant_a):
        mock = make_mock_connector(tenant_a, account, "2025-01-01T00:00:00Z", contract_version=CONTRACT)
        descriptor = replace(mock.describe_capability("publication.update"), capability_key="notification.send")
        full_v1.record_capability(conn, tenant_id=tenant_a, descriptor=descriptor, contract_version=CONTRACT)
        for kind, purpose in (("ACTIVE", None), ("GRANTED", "SERVICE")):
            append_policy_event(
                conn, tenant_id=tenant_a, subject_id=work["principal"]["actor_id"],
                channel_id="contact", event_type=kind, purpose=purpose, resource_revision=1,
                expires_at="2099-01-01T00:00:00Z", **source,
            )

    adapter = Mock()
    adapter.authorize.return_value = True
    adapter.plan.return_value = [Notice("VOUCHER", "contact", **source, voucher_ref="ticket@7", required=True)]
    adapter.send.return_value = dict(source=source, source_event_id="voucher-accepted", kind="ACCEPTED")
    fulfillment._delivery = adapter
    fulfillment._worker_actor_id = actor
    result = fulfillment.dispatch_booking(
        conn, tenant_id=tenant_a, task_id=approved["task"]["id"], holder="worker",
        now="2026-12-01T00:10:00+00:00",
    )
    assert result["work"]["status"] == "VERIFYING"
    with db.tenant_transaction(conn, tenant_a):
        note, = notification_center(conn, **scope)
    note_id = note["notification_id"]
    sent = fulfillment.send_notification(**scope, notification_id=note_id)
    assert sent["status"] == "ACCEPTED"
    adapter.send.assert_called_once()
    return work["id"], note_id, adapter.send.call_args.kwargs["attempt_id"]


@pytest.fixture
def snapshot(store, app_database_url, accepted_notice):
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=store["actor"])
    tenant = store["tenant_id"]
    work_id, note_id, attempt_id = accepted_notice

    def read():
        # 查整個合成據點，連意外另開 work 或換 business_key 的操作都能偵測。
        with repo.short_tx(tenant) as conn, conn.cursor(row_factory=dict_row) as cur:
            def rows(query):
                return cur.execute(query, (tenant,)).fetchall()

            return {
                "works": rows("SELECT * FROM work WHERE tenant_id=%s ORDER BY id"),
                "tasks": rows("SELECT * FROM execution_task WHERE tenant_id=%s ORDER BY id"),
                "attempts": rows("SELECT * FROM execution_attempt WHERE tenant_id=%s ORDER BY id"),
                "observations": rows(
                    "SELECT * FROM execution_attempt_observation WHERE tenant_id=%s ORDER BY attempt_id, sequence"
                ),
                "notes": rows("SELECT * FROM notification_condition WHERE tenant_id=%s ORDER BY id"),
                "inbox": rows("SELECT * FROM inbox_event WHERE tenant_id=%s ORDER BY id"),
                "outbox": rows("SELECT * FROM outbox_event WHERE tenant_id=%s ORDER BY id"),
            }

    before = read()
    note, = [n for n in before["notes"] if str(n["work_id"]) == work_id]
    assert str(note["id"]) == note_id and note["status"] == "ACCEPTED"
    task, = [t for t in before["tasks"] if t["business_key"] == note["business_key"]]
    assert task["operation"] == "notification.send" and task["status"] == "WAITING"
    attempt, = [a for a in before["attempts"] if a["task_id"] == task["id"]]
    assert str(attempt["id"]) == attempt_id and attempt["attempt_kind"] == "DISPATCH"
    receipt, = [r for r in before["inbox"] if r["source_event_id"] == "voucher-accepted"]
    assert receipt["raw_payload"]["notification_id"] == note_id
    assert receipt["raw_payload"]["attempt_id"] == attempt_id
    return read, before, str(receipt["id"])


def test_notification_reconnect_is_read_only(app_database_url, store, accepted_notice, snapshot):
    work_id, note_id, attempt_id = accepted_notice
    read, before, receipt_id = snapshot
    path = f"/v1/works/{work_id}/notifications"
    original = _application(app_database_url, store)
    status, body = _call(original, path, "north")
    assert status == 200 and body["work_id"] == work_id
    item, = body["items"]
    assert (item["notification_id"], item["status"]) == (note_id, "ACCEPTED")
    assert item["receipts"] == {receipt_id: [attempt_id, "ACCEPTED"]}
    assert read() == before

    rebuilt = _application(app_database_url, store)
    for _ in range(2):
        assert _call(rebuilt, path, "north") == (200, body)
        assert read() == before


def test_personal_read_survives_reconnect_without_marking_channel_or_work_done(
        app_database_url, admin_database_url, store, accepted_notice, snapshot):
    from dataclasses import replace as dc_replace
    from uuid import uuid4
    from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
    from services.application.threads import ThreadRuntime, create_application
    from tests.db.full_v1_execution._helpers import grant_proposal_operator

    def _reconnect(url, st, sessions, wid, *, can_mark=False):
        def connect():
            return db.connect(url)

        def authorize(conn, context, target, action):
            return (context.tenant_id == st["tenant_id"] and target == wid
                    and (action == "work.trace" or (can_mark and action == "work.notification_attention")))

        return create_application(
            sessions=sessions, environment="MOCK", connector=OtaDelayedPublicationMock(),
            repository=PostgresWorkbenchRepository(connect, actor_id=st["actor"]),
            threads=ThreadRuntime(connect, authorize, "MOCK"),
        )

    work_id, nid, _ = accepted_notice
    read, before, _ = snapshot
    grant_proposal_operator(admin_database_url, tenant_id=store["tenant_id"], actor_id=store["actor"])
    merchant = _application(app_database_url, store)._sessions.resolve("Bearer north")
    current = dc_replace(merchant, session_id=str(uuid4()))
    sessions = StaticSessionResolver({
        "operator": current,
        "reader": dc_replace(current, capabilities=frozenset({"workbench:read"})),
    })
    app = _reconnect(app_database_url, store, sessions, work_id, can_mark=True)
    path = f"/v1/works/{work_id}/notifications"
    item, = _call(app, path, "operator")[1]["items"]
    assert not item["read"] and item["attention"]["available_actions"] == ["mark-read"]
    body = {"action": "mark-read", "notification_id": nid, "if_match_version": item["attention"]["version"]}
    write = {"method": "POST", "body": body, "headers": {"HTTP_IDEMPOTENCY_KEY": "notify-read"}}
    assert _call(app, path, "reader", **write)[0] == 403
    assert _call(app, path, "operator", **write)[0] == 200
    rebuilt = _reconnect(app_database_url, store, sessions, work_id, can_mark=True)
    assert _call(rebuilt, path, "operator", **write)[0] == 200
    note, = _call(rebuilt, path, "reader")[1]["items"]
    assert note["attention"]["state"] == "READ" and not note["read"] and note["status"] == "ACCEPTED"
    status, detail = _call(rebuilt, f"/v1/workbench/works/{work_id}/status", "reader")
    assert status == 200 and all(e["event_type"] != "work.notification_attention" for e in detail["events"])
    # 重連後從實際派送渠道搜尋，再由通知回到同一份未完成的工作。
    status, page = _call(rebuilt, "/v1/search?channel=contact", "reader")
    assert status == 200 and [row["work_id"] for row in page["items"]] == [work_id]
    match, = page["items"]
    assert match["tenant_id"] == store["tenant_id"] and match["matched_by"] == ["channel"]
    assert match["status"] == detail["status"] and "contact" in match["channels"]
    status, empty = _call(rebuilt, "/v1/search?channel=contact&order_ref=unrelated", "reader")
    assert status == 200 and empty["items"] == [] and empty["view_state"] == "EMPTY"
    status, link = _call(rebuilt, f"/v1/links/work/{work_id}?source=notification", "reader")
    assert status == 200 and link["source"] == "notification"
    assert link["work"]["work_id"] == work_id and link["work"]["completed"] is False
    assert link["work"]["notifications"] == detail["notifications"]
    assert any(n["id"] == nid and n["status"] == "ACCEPTED" and n["required_for_completion"]
               for n in detail["notifications"])
    with rebuilt._workspace.repository.short_tx(store["tenant_id"]) as tx:
        assert tx.execute(
            """SELECT count(*) FROM work_event WHERE tenant_id=%s AND work_id=%s
               AND event_type='work.notification_attention' AND correlation_id=%s""",
            (store["tenant_id"], work_id, nid),
        ).fetchone() == (1,)
    assert read() == before


def test_notification_access_denied_without_disclosure(app_database_url, store, accepted_notice, snapshot):
    work_id, note_id, attempt_id = accepted_notice
    read, before, receipt_id = snapshot
    app = _application(app_database_url, store)
    app._sessions.revoke("north")
    for token, expected, code in (
        ("north", 401, "SESSION_INVALID"),
        ("write-only", 403, "SCOPE_DENIED"),
        ("south", 404, "WORK_NOT_FOUND"),
    ):
        status, problem = _call(app, f"/v1/works/{work_id}/notifications", token)
        assert (status, problem["code"]) == (expected, code)
        assert set(problem) == {"type", "title", "status", "detail", "code", "trace_id", "retryable"}
        for private in (note_id, attempt_id, receipt_id, "ticket@7", "VOUCHER", "ACCEPTED"):
            assert private not in str(problem)
        assert read() == before


def _channel_messages(store, task_id):
    now = "2026-12-21T10:00:00Z"
    envelope = VerifiedInboundTextEnvelope(
        tenant_id=store["tenant_id"], account_id=store["account_id"], environment="MOCK",
        channel_type="WEB", producer="trusted-web", source_event_id="text-1",
        external_conversation_ref="external-room", provider_session_ref="provider-session",
        external_actor_ref="external-user", occurred_at=now, received_at=now, text="請協助查詢",
        raw_source={"provider_event": "text-1"}, signature_verified=True,
        signature_ref="verifier:receipt-1", content_ref_id=str(uuid4()),
    )
    message = asdict(envelope)
    # 完整封套先被 HTTP 身分邊界擋下。移除據點宣告後仍須由結果 webhook 拒絕。
    yield message, "UNTRUSTED_CONTEXT_CLAIM"
    routed = {key: value for key, value in message.items() if key != "tenant_id"}
    yield routed, "INVALID_REQUEST"
    # 即使混入完整執行結果欄位並指向現有任務，也不得忽略渠道欄位後套用結果。
    yield dict(routed, task_id=task_id, event_id=str(uuid4()), outcome="CONFIRMED", now=now), "INVALID_REQUEST"


def test_result_webhook_rejects_channel_message(app_database_url, store, snapshot, accepted_notice):
    read, before, _ = snapshot
    _, _, attempt_id = accepted_notice
    task_id, = [str(a["task_id"]) for a in before["attempts"] if str(a["id"]) == attempt_id]
    app = _application(app_database_url, store)
    for message, code in _channel_messages(store, task_id):
        status, problem = _call(app, "/v1/conversations/inbound", "north", method="POST", body=message)
        assert (status, problem["code"]) == (400, code)
        assert read() == before
