"""以正式 repository 建立合成通知，在 PG 唯讀交易內量測派送及補送。"""
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from db.repository import db, execution_repository
from services.ops.delivery_metrics import measure_delivery_metrics
from tests.db.full_v1_delivery.test_receipt_replay import (
    NOW, _counts, _notification, _receipt, _replay,
)


def _measure(conn, tenant):
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        with db.tenant_transaction(conn, tenant):
            return measure_delivery_metrics(conn, tenant_id=tenant)


def test_resend_duplicate_delivery_and_tenant_isolation(
    conn, tenant_a, tenant_b, case_factory, work_factory
):
    work_a = work_factory(tenant_a, case_factory(tenant_a))
    work_b = work_factory(tenant_b, case_factory(tenant_b))
    note, (first, second) = _notification(conn, tenant_a, work_a, attempts=2)
    _receipt(conn, tenant_a, note, first, "FAILED")
    delivered = (datetime.fromisoformat(NOW) + timedelta(seconds=7)).isoformat()
    for source, expected in (("one", "created"), ("one", "duplicate"), ("two", "created")):
        receipt = _receipt(conn, tenant_a, note, second, "DELIVERED",
                           source=source, delivered_at=delivered)
        assert receipt.outcome == expected
    _notification(conn, tenant_a, work_a)
    other, (attempt,) = _notification(conn, tenant_b, work_b)
    _receipt(conn, tenant_b, other, attempt, "ACCEPTED")

    before = _counts(conn, tenant_a), _counts(conn, tenant_b)
    report = _measure(conn, tenant_a)
    assert report == _measure(conn, tenant_a)
    assert (report.notifications_considered, report.initial_dispatches, report.resends) == (2, 2, 1)
    assert report.valid_delivery_samples == 1
    assert report.average_delivery_latency_seconds == 7
    assert report.exclusions == (("missing_delivery_evidence", 1),)
    assert all(value not in repr(report) for value in (tenant_a, note, first, second, "booking-1"))
    isolated = _measure(conn, tenant_b)
    assert (isolated.notifications_considered, isolated.initial_dispatches, isolated.resends) == (1, 1, 0)
    assert isolated.exclusions == (("accepted_only", 1),)
    with db.tenant_transaction(conn, tenant_a), pytest.raises(ValueError, match="tenant mismatch"):
        measure_delivery_metrics(conn, tenant_id=tenant_b)
    assert before == (_counts(conn, tenant_a), _counts(conn, tenant_b))


def test_unknown_reconciliation_pending_and_missing_dispatch(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    _notification(conn, tenant_a, work, attempts=0)
    _notification(conn, tenant_a, work, attempts=2, omit_dispatch=(2,))
    note, (attempt,) = _notification(conn, tenant_a, work)
    _receipt(conn, tenant_a, note, attempt, "UNKNOWN")
    assert _replay(conn, tenant_a, note).state.next_action == "RECONCILE"
    before = _measure(conn, tenant_a)
    assert (before.notifications_considered, before.initial_dispatches, before.resends) == (3, 1, 0)
    assert before.exclusions == (("missing_delivery_evidence", 2), ("unreadable_replay", 1))
    with db.tenant_transaction(conn, tenant_a):
        task = execution_repository.get_execution_task_by_business_key(
            conn, tenant_id=tenant_a, operation="notification.send",
            business_key=f"notification.send:{note}",
        )
        execution_repository.record_attempt(
            conn, tenant_id=tenant_a, task_id=task["id"], attempt_id=str(uuid4()),
            attempt_no=2, attempt_kind="RECONCILE", fence_token=1,
            request_hash=task["request_hash"], started_at=NOW,
        )
    assert _measure(conn, tenant_a) == before
