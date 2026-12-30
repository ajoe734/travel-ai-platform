"""正式訂位及通知重播，僅以替身承接外部副作用。"""
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from psycopg.types.json import Jsonb

from connectors.idempotency import request_hash
from db.repository import db, execution_repository, work_repository
from services.fulfillment.errors import TaskLeaseContendedError, WorkPhaseMismatchError
from tests.db.test_fulfillment_workflow import _accept_and_approve, connector, fulfillment

NOW = "2026-12-01T00:15:00+00:00"


@pytest.fixture()
def booked(fulfillment, conn, tenant_a, case_factory):
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        result = fulfillment.dispatch_booking(
            conn, tenant_id=tenant_a, task_id=approved["task"]["id"], holder="worker",
            now="2026-12-01T00:10:00+00:00",
        )
        assert result["outcome"] == "SUCCEEDED"
    return accepted["work"]["id"], str(accepted["order"]["id"])


def counts(conn, tenant):
    return conn.execute("""
        SELECT count(DISTINCT t.id), count(a.id)
        FROM execution_task t LEFT JOIN execution_attempt a
          ON (a.tenant_id, a.task_id) = (t.tenant_id, t.id)
        WHERE t.tenant_id = %s AND t.operation = 'notification.send'
    """, (tenant,)).fetchone()


def test_success_replay(fulfillment, conn, tenant_a, booked):
    work, order = booked
    notifier = Mock(return_value=True)
    tasks = []
    for value in (UUID(order), order, order.upper()):
        with db.tenant_transaction(conn, tenant_a):
            tasks.append(fulfillment.send_notification(
                conn, tenant_id=tenant_a, work_id=work, order_id=value,
                channel="SMS", now=NOW, notifier=notifier,
            ))
            observed = (*counts(conn, tenant_a), notifier.call_count)
    assert observed == (1, 1, 1)
    assert {task["id"] for task in tasks} == {tasks[0]["id"]}
    assert {task["business_key"] for task in tasks} == {f"notification.send:{order}:SMS"}
    assert all(task["request_snapshot"] == {"order_id": order, "channel": "SMS"} for task in tasks)


def booking_state(conn, tenant, work):
    return conn.execute("""
        SELECT t, a, o, e, w.completion_record FROM execution_task t
        JOIN execution_attempt a ON (a.tenant_id, a.task_id) = (t.tenant_id, t.id)
        JOIN execution_attempt_observation o ON (o.tenant_id, o.attempt_id) = (a.tenant_id, a.id)
        JOIN completion_evidence e ON (e.tenant_id, e.task_id) = (t.tenant_id, t.id)
        JOIN work w ON (w.tenant_id, w.id) = (t.tenant_id, t.work_id)
        WHERE t.tenant_id = %s AND t.work_id = %s AND t.operation = 'booking.create'
        ORDER BY a.attempt_no, o.sequence, e.id
    """, (tenant, work)).fetchall()


def test_retry_only_explicit_failure(fulfillment, conn, tenant_a, booked):
    work, order = booked
    notifier = Mock(side_effect=[False, True])
    tasks = []
    with db.tenant_transaction(conn, tenant_a):
        before = booking_state(conn, tenant_a, work)
        assert before
    for value in (order.upper(), UUID(order), order):
        with db.tenant_transaction(conn, tenant_a):
            tasks.append(fulfillment.send_notification(
                conn, tenant_id=tenant_a, work_id=work, order_id=value,
                channel="SMS", now=NOW, notifier=notifier,
            ))
            assert booking_state(conn, tenant_a, work) == before
            observed = (*counts(conn, tenant_a), notifier.call_count)
    assert [t["status"] for t in tasks] == ["FAILED", "DONE", "DONE"]
    assert len({t["id"] for t in tasks}) == 1
    assert observed == (1, 2, 2)


def test_scope_and_invalid_id(fulfillment, conn, tenant_a, tenant_b, booked, case_factory, work_factory):
    work, order = booked
    other, _ = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    notifier = Mock(return_value=True)

    def send(tenant, work_id, value, channel="SMS"):
        with db.tenant_transaction(conn, tenant):
            return fulfillment.send_notification(
                conn, tenant_id=tenant, work_id=work_id, order_id=value,
                channel=channel, now=NOW, notifier=notifier,
            )

    for invalid in (None, 12, "", "bad", order + " ", "-" + order):
        with pytest.raises(ValueError):
            send(tenant_a, work, invalid)
    with pytest.raises(WorkPhaseMismatchError):
        send(tenant_a, work, other["order"]["id"])
    with pytest.raises(WorkPhaseMismatchError):
        send(tenant_b, work_factory(tenant_b, case_factory(tenant_b)), order)
    notifier.assert_not_called()
    with db.tenant_transaction(conn, tenant_a):
        assert counts(conn, tenant_a) == (0, 0)
    assert len({send(tenant_a, work, order)["id"], send(tenant_a, work, order, "EMAIL")["id"],
                send(tenant_a, other["work"]["id"], other["order"]["id"])["id"]}) == 3
    assert notifier.call_count == 3


def legacy(conn, tenant, work, raw, status, outcome):
    snapshot = {"order_id": raw, "channel": "SMS"}
    task = execution_repository.create_execution_task(
        conn, tenant_id=tenant, task_id=str(uuid4()), work_id=work, kind="ACTION",
        operation="notification.send", business_key=f"notification.send:{raw}:SMS",
        request_hash=request_hash(snapshot), request_snapshot=snapshot,
        postcondition_version="notification-v1", postcondition={"delivered_or_accepted": True},
    )
    task = execution_repository.claim_new_task_for_dispatch(
        conn, tenant_id=tenant, task_id=task["id"], holder="old", now=NOW,
        lease_until="2026-12-01T00:15:30+00:00",
    )
    fence = task["lease_fence_token"]
    attempt = str(uuid4())
    execution_repository.record_attempt(
        conn, tenant_id=tenant, attempt_id=attempt, task_id=task["id"], attempt_no=1,
        attempt_kind="DISPATCH", fence_token=fence, request_hash=task["request_hash"], started_at=NOW,
    )
    execution_repository.append_observation(
        conn, tenant_id=tenant, attempt_id=attempt, sequence=1, observed_at=NOW, outcome=outcome,
        transport_result="TIMEOUT" if outcome == "UNKNOWN" else "RESPONSE_RECEIVED",
        evidence_ref=f"notifier:{task['business_key']}" if outcome == "SUCCEEDED" else None,
    )
    execution_repository.update_task_status(
        conn, tenant_id=tenant, task_id=task["id"], expected_revision=task["revision"],
        new_status=status, fence_token=fence,
    )
    execution_repository.release_lease(conn, tenant_id=tenant, task_id=task["id"], fence_token=fence)
    return task


@pytest.mark.parametrize("status,outcome,calls", [("DONE", "SUCCEEDED", 0), ("FAILED", "FAILED", 1)])
def test_unique_legacy_key(fulfillment, conn, tenant_a, booked, status, outcome, calls):
    work, order = booked
    notifier = Mock(return_value=True)
    with db.tenant_transaction(conn, tenant_a):
        old = legacy(conn, tenant_a, work, order.upper(), status, outcome)
    for value in (order, UUID(order)):
        with db.tenant_transaction(conn, tenant_a):
            task = fulfillment.send_notification(
                conn, tenant_id=tenant_a, work_id=work, order_id=value,
                channel="SMS", now=NOW, notifier=notifier,
            )
            assert task["status"] == "DONE"
            for key in ("id", "business_key", "request_snapshot", "request_hash"):
                assert task[key] == old[key]
            assert counts(conn, tenant_a) == (1, 1 + calls)
    assert notifier.call_count == calls


@pytest.mark.parametrize("status,outcome,duplicate", [
    ("UNKNOWN", "UNKNOWN", False), ("FAILED", "SUCCEEDED", False),
    ("FAILED", "UNKNOWN", False), ("DONE", "FAILED", False), ("DONE", "SUCCEEDED", True),
])
def test_stop_for_reconciliation(fulfillment, conn, tenant_a, booked, status, outcome, duplicate):
    work, order = booked
    notifier = Mock(return_value=True)
    with db.tenant_transaction(conn, tenant_a):
        old = legacy(conn, tenant_a, work, order.upper(), status, outcome)
        if duplicate:
            legacy(conn, tenant_a, work, order, "FAILED", "FAILED")
        before = counts(conn, tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(TaskLeaseContendedError):
            fulfillment.send_notification(
                conn, tenant_id=tenant_a, work_id=work, order_id=order,
                channel="SMS", now=NOW, notifier=notifier,
            )
        assert counts(conn, tenant_a) == before
        assert execution_repository.get_execution_task(
            conn, tenant_id=tenant_a, task_id=old["id"],
        )["status"] == status
    notifier.assert_not_called()


def test_concurrent_aliases(fulfillment, conn, tenant_a, booked, app_database_url):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    work, order = booked
    notifier = Mock(return_value=True)
    ready = Barrier(2)

    def send(value):
        with db.connect(app_database_url) as worker, db.tenant_transaction(worker, tenant_a):
            ready.wait(timeout=10)
            return fulfillment.send_notification(
                worker, tenant_id=tenant_a, work_id=work, order_id=value,
                channel="SMS", now=NOW, notifier=notifier,
            )["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(send, (order.upper(), UUID(order)))
    assert first == second
    notifier.assert_called_once_with()
    with db.tenant_transaction(conn, tenant_a):
        assert counts(conn, tenant_a) == (1, 1)


@pytest.mark.parametrize("result", [TimeoutError(), ConnectionResetError(), None])
def test_uncertain_dispatch_is_not_retried(fulfillment, conn, tenant_a, booked, result):
    work, order = booked
    notifier = Mock(side_effect=[result])
    with db.tenant_transaction(conn, tenant_a):
        task = fulfillment.send_notification(
            conn, tenant_id=tenant_a, work_id=work, order_id=order.upper(),
            channel="SMS", now=NOW, notifier=notifier,
        )
        assert task["status"] == "UNKNOWN"
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(TaskLeaseContendedError):
            fulfillment.send_notification(
                conn, tenant_id=tenant_a, work_id=work, order_id=UUID(order),
                channel="SMS", now=NOW, notifier=notifier,
            )
        assert counts(conn, tenant_a) == (1, 1)
        assert conn.execute(
            "SELECT status FROM escalation WHERE tenant_id = %s AND task_id = %s",
            (tenant_a, task["id"]),
        ).fetchall() == [("OPEN",)]
    notifier.assert_called_once_with()


def test_missing_task_keeps_history_for_reconciliation(fulfillment, conn, tenant_a, booked, monkeypatch):
    work, order = booked
    notifier = Mock(return_value=True)

    def send():
        with db.tenant_transaction(conn, tenant_a):
            return fulfillment.send_notification(
                conn, tenant_id=tenant_a, work_id=work, order_id=order, channel="SMS", now=NOW, notifier=notifier)

    sent = send()
    with monkeypatch.context() as patch:
        patch.setattr(execution_repository, "get_execution_task", Mock(return_value=None))
        with pytest.raises(TaskLeaseContendedError, match="requires reconciliation"):
            send()
    with db.tenant_transaction(conn, tenant_a):
        assert counts(conn, tenant_a) == (1, 1)
    assert send()["id"] == sent["id"]
    notifier.assert_called_once_with()


@pytest.mark.parametrize("conditions", [
    [], [{"condition_id": "other", "satisfied": True}],
    [{"condition_id": "booking_confirmed", "satisfied": False}, {"condition_id": "other", "satisfied": True}],
])
def test_supplier_success_without_proved_conditions_stays_verifying(
        fulfillment, connector, conn, tenant_a, case_factory, conditions):
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    scope = dict(tenant_id=tenant_a, work_id=accepted["work"]["id"])
    args = dict(tenant_id=tenant_a, task_id=approved["task"]["id"], holder="worker", now="2026-12-01T00:10:00+00:00")
    with db.tenant_transaction(conn, tenant_a):
        conn.execute("UPDATE work SET completion_conditions=%s WHERE tenant_id=%s AND id=%s",
                     (Jsonb(conditions), tenant_a, scope["work_id"]))
    result = fulfillment.dispatch_booking(conn, **args)
    assert result["outcome"] == "SUCCEEDED" and result["task"]["status"] == "DONE"
    assert fulfillment.reconcile_booking(conn, **args)["outcome"] == "ALREADY_TERMINAL_NO_OP"
    with db.tenant_transaction(conn, tenant_a):
        work = work_repository.get_work(conn, **scope)
        assert work["status"] == "VERIFYING" and work["completion_record"] is None
        assert len(work_repository.list_completion_evidence(conn, **scope)) == 1
        assert conn.execute("SELECT supplier_booking_status FROM order_record WHERE tenant_id=%s AND id=%s",
                            (tenant_a, accepted["order"]["id"])).fetchone() == ("CONFIRMED",)
