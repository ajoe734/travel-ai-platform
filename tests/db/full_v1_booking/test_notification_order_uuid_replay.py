"""正式訂位及通知重播，僅以替身承接外部副作用。"""
from unittest.mock import Mock
from uuid import UUID

import pytest

from db.repository import db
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
    for value in (order, order.upper()):
        with db.tenant_transaction(conn, tenant_a):
            tasks.append(fulfillment.send_notification(
                conn, tenant_id=tenant_a, work_id=work, order_id=value,
                channel="SMS", now=NOW, notifier=notifier,
            ))
            observed = (*counts(conn, tenant_a), notifier.call_count)
    assert observed == (1, 1, 1)
    assert {task["id"] for task in tasks} == {tasks[0]["id"]}
    assert {task["business_key"] for task in tasks} == {f"notification.send:{order}:SMS"}
