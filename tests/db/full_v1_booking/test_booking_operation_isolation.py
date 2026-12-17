"""訂位入口不得承接已提交的通知逾時。"""
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from db.repository import db
from services.fulfillment.errors import TaskLeaseContendedError, TaskNotFoundError, WorkPhaseMismatchError
from tests.db.full_v1_booking.test_notification_order_uuid_replay import (
    NOW, booked, booking_state, connector, fulfillment,
)


def state(conn, tenant, work, order, task):
    with db.tenant_transaction(conn, tenant):
        rows = conn.execute("""
            SELECT t.status, t.lease_fence_token, t, a, o, w, r, e, s
            FROM execution_task t
            JOIN work w ON (w.tenant_id, w.id) = (t.tenant_id, t.work_id)
            JOIN order_record r ON r.tenant_id = t.tenant_id AND r.id = %s
            LEFT JOIN execution_attempt a ON (a.tenant_id, a.task_id) = (t.tenant_id, t.id)
            LEFT JOIN execution_attempt_observation o ON (o.tenant_id, o.attempt_id) = (a.tenant_id, a.id)
            LEFT JOIN completion_evidence e ON (e.tenant_id, e.task_id) = (t.tenant_id, t.id)
            LEFT JOIN escalation s ON (s.tenant_id, s.task_id) = (t.tenant_id, t.id)
            WHERE t.tenant_id = %s AND t.id = %s
            ORDER BY a.attempt_no, o.sequence
        """, (order, tenant, task)).fetchall()
        return rows, booking_state(conn, tenant, work)


@pytest.mark.parametrize("route", ["lookup", "CONFIRMED", "REJECTED"])
def test_timeout_isolated(fulfillment, connector, conn, tenant_a, tenant_b, booked, app_database_url, route):
    work, order = booked
    notifier = Mock(side_effect=TimeoutError())
    args = dict(tenant_id=tenant_a, work_id=work, order_id=order, channel="SMS", now=NOW, notifier=notifier)
    with db.tenant_transaction(conn, tenant_a):
        task = fulfillment.send_notification(conn, **args)["id"]

    before = state(conn, tenant_a, work, order, task)
    assert len(before[0]) == 1 and before[0][0][0] == "UNKNOWN" and before[1]
    source = str(uuid4())

    def deliver(worker, tenant, ref):
        with db.tenant_transaction(worker, tenant):
            return fulfillment.process_booking_webhook(
                worker, tenant_id=tenant, task_id=task, event_id=str(uuid4()), source_event_id=source,
                producer="experience-mock", outcome=route, external_ref=ref, now=NOW,
            )

    with db.connect(app_database_url) as worker, patch.object(
        connector, "lookup_booking", wraps=connector.lookup_booking,
    ) as lookup:
        try:
            if route == "lookup":
                for tenant, error in [(tenant_b, TaskNotFoundError), (tenant_a, WorkPhaseMismatchError)]:
                    with pytest.raises(error):
                        fulfillment.reconcile_booking(worker, tenant_id=tenant, task_id=task, holder="check", now=NOW)
            else:
                with pytest.raises(WorkPhaseMismatchError, match="connector account mismatch"):
                    deliver(worker, tenant_b, "original")
                first = deliver(worker, tenant_a, "original")
                assert first["inbox_outcome"] == "created" and first["applied"] is False
                assert deliver(worker, tenant_a, "original") == {"inbox_outcome": "duplicate", "applied": False}
                assert deliver(worker, tenant_a, "changed") == {"inbox_outcome": "conflict", "applied": False}
                with db.tenant_transaction(worker, tenant_a):
                    audit = worker.execute("""
                        SELECT i.processing_status, i.raw_payload, c.conflicting_payload FROM inbox_event i
                        LEFT JOIN inbox_event_conflict c ON (c.tenant_id, c.inbox_event_id) = (i.tenant_id, i.id)
                        WHERE i.tenant_id = %s AND i.source_event_id = %s
                    """, (tenant_a, source)).fetchall()
                    payload = dict(task_id=task, outcome=route, external_ref="original")
                    assert audit == [("QUARANTINED", payload, dict(payload, external_ref="changed"))]
        finally:
            after = state(conn, tenant_a, work, order, task)
            print(route, "lookups", lookup.call_count, "status/fence/rows",
                  [(rows[0][:2], len(rows)) for rows, _ in (before, after)],
                  "booking unchanged", before[1] == after[1], "all unchanged", before == after)
        lookup.assert_not_called()
        assert before == after
        with db.tenant_transaction(worker, tenant_a), pytest.raises(TaskLeaseContendedError):
            fulfillment.send_notification(worker, **args)
        notifier.assert_called_once_with()
        assert state(conn, tenant_a, work, order, task) == before


def test_terminal_replay_requires_booking_root(fulfillment, connector, conn, tenant_a, booked):
    work, order = booked
    with db.tenant_transaction(conn, tenant_a):
        booking_id, = conn.execute("""
            SELECT id FROM execution_task WHERE tenant_id = %s AND work_id = %s AND operation = 'booking.create'
        """, (tenant_a, work)).fetchone()
        sent = fulfillment.send_notification(
            conn, tenant_id=tenant_a, work_id=work, order_id=order, channel="SMS", now=NOW, notifier=lambda: True,
        )
        assert sent["status"] == "DONE"
    with patch.object(connector, "lookup_booking", wraps=connector.lookup_booking) as lookup:
        args = dict(tenant_id=tenant_a, holder="replay", now=NOW)
        result = fulfillment.reconcile_booking(conn, task_id=str(booking_id), **args)
        assert result["outcome"] == "ALREADY_TERMINAL_NO_OP"
        with pytest.raises(WorkPhaseMismatchError):
            fulfillment.reconcile_booking(conn, task_id=sent["id"], **args)
        lookup.assert_not_called()
