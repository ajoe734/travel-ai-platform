"""正式訂位及通知重播，僅以替身承接外部副作用。"""
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from connectors.idempotency import request_hash
from db.repository import db, execution_repository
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


def test_scope_and_invalid_id(fulfillment, conn, tenant_a, tenant_b, booked, case_factory):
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
        send(tenant_b, work, order)
    notifier.assert_not_called()
    with db.tenant_transaction(conn, tenant_a):
        assert counts(conn, tenant_a) == (0, 0)
    assert len({send(tenant_a, work, order)["id"], send(tenant_a, work, order, "EMAIL")["id"],
                send(tenant_a, other["work"]["id"], other["order"]["id"])["id"]}) == 3
    assert notifier.call_count == 3
