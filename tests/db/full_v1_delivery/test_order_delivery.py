"""以正式據點、履約、通知條件與 RLS 驗證，只替換外部連接。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from db.repository import db, full_v1, work_repository
from db.repository.outbox_inbox_repository import InboxOutcome
from services.delivery.orders import CONTRACT, Notice, plan_order
from services.delivery.service import notification_center, receive
from services.fulfillment.service import FulfillmentService
from tests.db.full_v1_execution._helpers import create_store_case, make_mock_connector, setup_store
from tests.db.test_fulfillment_workflow import _accept_and_approve, connector, fulfillment
from test_policy_events import write


@pytest.fixture
def store(admin_database_url, app_database_url):
    return setup_store(admin_database_url, app_database_url)


@pytest.fixture
def tenant_a(store):
    return store["tenant_id"]


@pytest.fixture
def booking(store, conn, app_database_url, fulfillment, tenant_a):
    def connect_store(connection):
        with connection.transaction():
            connection.execute("SELECT set_config('app.actor_id', %s, false)", (store["actor"],))
        return connection

    connect_store(conn)
    fulfillment._worker_connection_factory = lambda: connect_store(db.connect(app_database_url))
    case = create_store_case(app_database_url, tenant_id=tenant_a, actor_id=store["actor"])
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case)
    return accepted, approved["task"]["id"]


def confirm(fulfillment, conn, tenant, task):
    return fulfillment.dispatch_booking(conn, tenant_id=tenant, task_id=task, holder="worker",
                                        now="2026-12-01T00:10:00+00:00")


def test_existing_required_condition_keeps_booking_verified(booking, fulfillment, conn, tenant_a):
    accepted, task = booking
    work = accepted["work"]
    with db.tenant_transaction(conn, tenant_a):
        full_v1.queue_notification(conn, tenant_id=tenant_a, notification_id=str(uuid4()),
            work_id=work["id"], contract_version=work["completion_contract_version"],
            condition_id="required", required=True, business_key="required", channel="email",
            external_ref="original")
    result = confirm(fulfillment, conn, tenant_a, task)
    assert result["work"]["status"] == "VERIFYING"
    assert result["task"]["status"] == "DONE"


@pytest.fixture
def delivery(booking, store, tenant_a, conn, fulfillment, app_database_url):
    accepted, task = booking
    actor = store["actor"]
    work = accepted["work"]
    source = dict(connector_account_id=store["account_id"], environment="MOCK", producer="notify-channel")
    with db.tenant_transaction(conn, tenant_a):
        mock = make_mock_connector(tenant_a, store["account_id"], "2025-01-01T00:00:00Z",
                                   contract_version=CONTRACT)
        descriptor = replace(mock.describe_capability("publication.update"), capability_key="notification.send")
        full_v1.record_capability(conn, tenant_id=tenant_a, descriptor=descriptor, contract_version=CONTRACT)
        for kind in ("ACTIVE", "GRANTED"):
            write(conn, tenant_a, kind, subject_id=work["principal"]["actor_id"], **source)
    adapter = Mock()
    adapter.authorize.return_value = True
    voucher = Notice("VOUCHER", "contact", **source, voucher_ref="ticket@7", required=True)
    reminder = Notice("PRE_TRIP", "contact", **source, due_at=datetime.fromisoformat("2090-01-01T06:00+08:00"),
                      time_zone="Asia/Taipei")
    adapter.plan.return_value = [voucher, reminder, Notice("CONFIRMATION", "contact", **source)]
    fulfillment._delivery = adapter
    fulfillment._worker_actor_id = actor
    fulfillment._worker_connection_factory = lambda: db.connect(app_database_url)
    result = confirm(fulfillment, conn, tenant_a, task)
    assert result["work"]["status"] == "VERIFYING"
    scope = dict(tenant_id=tenant_a, work_id=work["id"])
    with db.tenant_transaction(conn, tenant_a):
        notes = {n["slot"]: n["notification_id"] for n in notification_center(conn, **scope)}
    return scope, notes, adapter, source


def test_only_resend_original_then_late_delivery(delivery, conn, fulfillment, app_database_url, store):
    scope, notes, adapter, source = delivery
    args = dict(scope, notification_id=notes["VOUCHER"])
    adapter.send.side_effect = [dict(source=source, source_event_id="f", kind="FAILED"),
                                dict(source=source, source_event_id="a", kind="ACCEPTED")]
    assert fulfillment.send_notification(**args)["status"] == "FAILED"
    fresh = FulfillmentService(fulfillment._connector, delivery=adapter, worker_actor_id=store["actor"],
                               worker_connection_factory=lambda: db.connect(app_database_url))
    assert fresh.send_notification(**args)["status"] == "ACCEPTED"
    assert fresh.send_notification(**args)["next_action"] == "WAIT"
    first, second = [c.kwargs for c in adapter.send.call_args_list]
    assert first["business_key"] == second["business_key"]
    assert first["snapshot"] == second["snapshot"] and first["snapshot"]["voucher_ref"] == "ticket@7"
    assert first["attempt_id"] != second["attempt_id"]
    with db.tenant_transaction(conn, scope["tenant_id"]):
        def receipt(kind):
            return receive(conn, **args, attempt_id=first["attempt_id"], source=source,
                           source_event_id=kind, kind=kind)

        assert receipt("READ")["read"]
        assert work_repository.get_work(conn, **scope)["status"] == "VERIFYING"
        for kind in ("DELIVERED", "DELIVERED", "UNKNOWN"):
            assert receipt(kind)["status"] == "DELIVERED"
        work = work_repository.get_work(conn, **scope)
        assert work["status"] == "COMPLETED" and len(work["completion_record"]["evidence_refs"]) == 2
        assert len(work_repository.list_completion_evidence(conn, **scope)) == 2
        assert conn.execute("""SELECT count(*) FROM execution_attempt a JOIN execution_task t
            ON (t.tenant_id,t.id)=(a.tenant_id,a.task_id) WHERE t.work_id=%s AND t.operation='booking.create'""",
            (scope["work_id"],)).fetchone() == (1,)
    assert fresh.send_notification(**args)["next_action"] == "NONE"
    assert adapter.send.call_count == 2


def test_unknown_and_wrong_source_never_resend(delivery, conn, fulfillment):
    scope, notes, adapter, source = delivery
    args = dict(scope, notification_id=notes["CONFIRMATION"])
    adapter.send.side_effect = TimeoutError()
    assert fulfillment.send_notification(**args)["status"] == "UNKNOWN"
    with db.tenant_transaction(conn, scope["tenant_id"]):
        state = receive(conn, **args, attempt_id=adapter.send.call_args.kwargs["attempt_id"],
                        source=dict(source, producer="other"), source_event_id="x", kind="DELIVERED")
        assert state["unlinked"] and state["status"] == "UNKNOWN"
    assert fulfillment.send_notification(**args)["next_action"] == "RECONCILE"
    adapter.send.assert_called_once()


def test_schedule_and_channel(delivery, booking, conn, fulfillment):
    scope, notes, adapter, source = delivery
    tenant = scope["tenant_id"]
    accepted, _ = booking
    order = accepted["order"]["id"]
    args = dict(scope, order_id=order)
    assert fulfillment.send_notification(**scope, notification_id=notes["PRE_TRIP"])["next_action"] == "SCHEDULED"
    with db.tenant_transaction(conn, tenant):
        assert plan_order(conn, **args, notices=adapter.plan.return_value) == notes
        conn.execute("UPDATE order_record SET revision=2 WHERE id=%s", (order,))
        reminder = replace(adapter.plan.return_value[1], due_at=datetime.fromisoformat("2020-01-02T06:00+08:00"))
        changed = plan_order(conn, **args, notices=[reminder, Notice("CHANGE", "contact", **source)])
        assert changed["PRE_TRIP"] != notes["PRE_TRIP"]
        write(conn, tenant, "INVALID", revision=2, subject_id=accepted["work"]["principal"]["actor_id"], **source)
    def action(note):
        return fulfillment.send_notification(**scope, notification_id=note)["next_action"]
    assert action(notes["PRE_TRIP"]) == "SUPERSEDED"
    assert action(changed["PRE_TRIP"]) == "REVIEW_ALTERNATIVE"
    with db.tenant_transaction(conn, tenant):
        assert work_repository.list_escalations_for_work(conn, **scope)
        conn.execute("UPDATE order_record SET revision=3,status='CANCELLED' WHERE id=%s", (order,))
        plan_order(conn, **args, notices=[Notice("CANCELLATION", "contact", **source)])
    assert action(changed["PRE_TRIP"]) == "SUPERSEDED"
    adapter.send.assert_not_called()


def test_due_and_takeover(delivery, booking, conn, fulfillment, store):
    scope, notes, adapter, source = delivery
    adapter.authorize.return_value = False
    results = fulfillment.dispatch_due_notifications(tenant_id=scope["tenant_id"])
    assert {r["notification_id"] for r in results} == {notes["VOUCHER"], notes["CONFIRMATION"]}
    assert {r["next_action"] for r in results} == {"REVIEW_ALTERNATIVE"}
    with db.tenant_transaction(conn, scope["tenant_id"]):
        full_v1.take_over(conn, **scope, case_id=booking[0]["work"]["case_id"],
                          owner={"actor_kind": "EMPLOYEE", "actor_id": store["actor"]})
    adapter.authorize.return_value = True
    assert fulfillment.send_notification(**scope, notification_id=notes["VOUCHER"])["next_action"] == "REVIEW_ALTERNATIVE"
    adapter.send.assert_not_called()
    with pytest.raises(ValueError):
        fulfillment.send_notification(**dict(scope, work_id=str(uuid4())), notification_id=notes["VOUCHER"])
    with pytest.raises(ValueError):
        fulfillment.send_notification(**dict(scope, tenant_id=store["south_tenant_id"]), notification_id=notes["VOUCHER"])


def test_plan_unavailable_does_not_undo_booking(booking, conn, tenant_a, fulfillment):
    fulfillment._delivery = Mock()
    fulfillment._delivery.plan.side_effect = TimeoutError()
    result = confirm(fulfillment, conn, tenant_a, booking[1])
    assert result["work"]["status"] == "VERIFYING" and result["task"]["status"] == "DONE"
    with db.tenant_transaction(conn, tenant_a):
        scope = dict(tenant_id=tenant_a, work_id=result["work"]["id"])
        assert work_repository.list_escalations_for_work(conn, **scope)[0]["status"] == "OPEN"
        assert work_repository.list_work_events(conn, **scope)[-1]["event_type"] == "notification.plan_pending"
        fulfillment._delivery.plan.side_effect = None
        fulfillment._delivery.plan.return_value = [
            Notice("CONFIRMATION", "contact", str(uuid4()), "MOCK", "notify-channel", required=True)]
        planned = fulfillment.resume_notification_plan(conn, **scope)
        assert set(planned) == {"CONFIRMATION"}
        assert work_repository.get_work(conn, **scope)["status"] == "VERIFYING"
        assert work_repository.list_escalations_for_work(conn, **scope)[0]["status"] == "RESOLVED"
        with pytest.raises(ValueError):
            fulfillment.resume_notification_plan(conn, **scope)


def send_unknown(fulfillment, adapter, args):
    """渠道已收下但回應遺失。原嘗試留在 UNKNOWN，只待原回執補記。"""
    adapter.send.side_effect = TimeoutError()
    assert fulfillment.send_notification(**args)["status"] == "UNKNOWN"
    return adapter.send.call_args.kwargs["attempt_id"]


def completed_events(conn, scope):
    return [e for e in work_repository.list_work_events(conn, **scope) if e["event_type"] == "work.completed"]


@pytest.mark.parametrize("fault", ["missing", "wrong", "unproved"])
def test_late_delivery_keeps_work_open_until_booking_is_proved(delivery, conn, fulfillment, fault):
    scope, notes, adapter, source = delivery
    args = dict(scope, notification_id=notes["VOUCHER"])
    attempt = send_unknown(fulfillment, adapter, args)
    with db.tenant_transaction(conn, scope["tenant_id"]):
        booked = work_repository.get_work(conn, **scope)["completion_conditions"]
        altered = {"missing": [], "wrong": [dict(booked[0], condition_id="other")],
                   "unproved": [*booked, dict(condition_id="other", satisfied=True)]}[fault]
        conn.execute("UPDATE work SET completion_conditions=%s WHERE tenant_id=%s AND id=%s",
                     (Jsonb(altered), scope["tenant_id"], scope["work_id"]))
        for _ in range(2):
            state = receive(conn, **args, attempt_id=attempt, source=source, source_event_id="late", kind="DELIVERED")
            assert state["status"] == "DELIVERED"
        work = work_repository.get_work(conn, **scope)
        assert work["status"] == "VERIFYING" and work["completion_record"] is None
        assert len(work_repository.list_completion_evidence(conn, **scope)) == 2
        assert not completed_events(conn, scope)
    assert fulfillment.send_notification(**args)["next_action"] == "NONE"
    adapter.send.assert_called_once()


def test_receipt_without_event_leaves_original_attempt_for_reconciliation(
        delivery, conn, fulfillment, monkeypatch):
    from services.delivery import service

    scope, notes, adapter, source = delivery
    args = dict(scope, notification_id=notes["VOUCHER"])
    adapter.send.return_value = dict(source=source, source_event_id="lost", kind="DELIVERED")
    with monkeypatch.context() as patch:
        # 寫入交易回報成功卻沒有事件識別，不能當成送達。
        patch.setattr(service, "record_inbound_event", lambda *a, **kw: InboxOutcome(InboxOutcome.CREATED, None))
        with pytest.raises(RuntimeError, match="inbox receipt"):
            fulfillment.send_notification(**args)
    state = fulfillment.send_notification(**args)
    assert state["status"] == "UNKNOWN" and state["next_action"] == "RECONCILE"
    adapter.send.assert_called_once()
    with db.tenant_transaction(conn, scope["tenant_id"]):
        assert work_repository.get_work(conn, **scope)["status"] == "VERIFYING"
        assert len(work_repository.list_completion_evidence(conn, **scope)) == 1
        assert receive(conn, **args, attempt_id=adapter.send.call_args.kwargs["attempt_id"],
                       **adapter.send.return_value)["status"] == "DELIVERED"
        assert work_repository.get_work(conn, **scope)["status"] == "COMPLETED"
    adapter.send.assert_called_once()


@pytest.mark.parametrize("change", [None, "tenant_id", "work_id", "business_key"])
def test_changed_task_identity_is_not_dispatched(delivery, conn, fulfillment, monkeypatch, change):
    from services.delivery import service

    scope, notes, adapter, _ = delivery
    args = dict(scope, notification_id=notes["VOUCHER"])
    original, authorized = service.tasks.get_execution_task, adapter.authorize.call_count

    def reread(*a, **kw):
        task = original(*a, **kw)
        return None if change is None else dict(task, **{change: str(uuid4())})

    with monkeypatch.context() as patch:
        patch.setattr(service.tasks, "get_execution_task", reread)
        with pytest.raises(ValueError, match="delivery task unavailable"):
            fulfillment.send_notification(**args)
    assert adapter.authorize.call_count == authorized
    adapter.send.assert_not_called()
    with db.tenant_transaction(conn, scope["tenant_id"]):
        assert conn.execute("""SELECT t.status, count(a.id) FROM execution_task t LEFT JOIN execution_attempt a
            ON (a.tenant_id,a.task_id)=(t.tenant_id,t.id) WHERE t.tenant_id=%s AND t.business_key=%s
            GROUP BY t.status""", (scope["tenant_id"], f"notification.send:{notes['VOUCHER']}")).fetchall() == [("NEW", 0)]


def test_concurrent_dispatch_and_late_receipts_apply_once(delivery, conn, fulfillment):
    scope, notes, adapter, source = delivery
    args = dict(scope, notification_id=notes["VOUCHER"])
    adapter.send.side_effect = TimeoutError()

    def both(action):
        ready = Barrier(2)

        def run(_):
            ready.wait(timeout=10)
            return action()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(run, range(2)))

    assert {r["status"] for r in both(lambda: fulfillment.send_notification(**args))} == {"UNKNOWN"}
    adapter.send.assert_called_once()
    attempt = adapter.send.call_args.kwargs["attempt_id"]

    def late():
        with fulfillment._worker_transaction(scope["tenant_id"]) as worker:
            return receive(worker, **args, attempt_id=attempt, source=source, source_event_id="late", kind="DELIVERED")

    assert {r["status"] for r in both(late)} == {"DELIVERED"}
    with db.tenant_transaction(conn, scope["tenant_id"]):
        assert work_repository.get_work(conn, **scope)["status"] == "COMPLETED"
        assert len(work_repository.list_completion_evidence(conn, **scope)) == 2
        assert len(completed_events(conn, scope)) == 1
    assert fulfillment.send_notification(**args)["next_action"] == "NONE"
    adapter.send.assert_called_once()
