"""FV1-RECOVERY-CANARY 在正式 migration 與 app_role 下驗證唯讀量測。"""
from dataclasses import asdict
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

from db.repository import db, execution_repository as execution
from services.ops.reconciliation_metrics import measure_reconciliation

NOW = datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc)


def _seed(conn, tenant, work, attempts):
    task = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        execution.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=work, kind="ACTION",
            operation="supplier.booking.create", business_key=f"booking:{task}",
            request_hash="a" * 64, request_snapshot={"note": "private-request"},
            postcondition_version="v1", postcondition={})
        for number, observations in enumerate(attempts, 1):
            attempt = str(uuid4())
            execution.record_attempt(
                conn, tenant_id=tenant, task_id=task, attempt_id=attempt, attempt_no=number,
                attempt_kind="DISPATCH" if number == 1 else "RECONCILE",
                fence_token=number, request_hash="a" * 64, request_ref="private-ref",
                started_at="2026-01-01T00:00:00Z")
            for sequence, (second, outcome) in enumerate(observations, 1):
                execution.append_observation(
                    conn, tenant_id=tenant, attempt_id=attempt, sequence=sequence,
                    observed_at=f"2026-01-01T00:00:{second:02d}Z", outcome=outcome,
                    transport_result="TIMEOUT" if outcome == "UNKNOWN" else "RESPONSE_RECEIVED",
                    external_ref="private-external", evidence_ref="private-evidence")
    return task


def _counts(conn):
    return conn.execute("""SELECT (SELECT count(*) FROM execution_task),
                                  (SELECT count(*) FROM execution_attempt),
                                  (SELECT count(*) FROM execution_attempt_observation)""").fetchone()


def test_tenant_trace_and_read_only_replay(conn, tenant_a, tenant_b, case_factory, work_factory):
    task = _seed(conn, tenant_a, work_factory(tenant_a, case_factory(tenant_a)), [
        [(1, "UNKNOWN")], [(6, "UNKNOWN"), (16, "PENDING")],
        [(20, "UNKNOWN")], [(32, "SUCCEEDED")],
    ])
    other = _seed(conn, tenant_b, work_factory(tenant_b, case_factory(tenant_b)), [
        [(8, "UNKNOWN")], [(45, "UNKNOWN")],
    ])
    with db.tenant_transaction(conn, tenant_a):
        before = _counts(conn)
        assert before == (1, 4, 5)
        report = measure_reconciliation(conn, tenant_id=tenant_a, task_id=task, now=NOW)
        assert asdict(report) == {
            "resolved": ({"outcome": "PENDING", "wait_seconds": 15},
                         {"outcome": "SUCCEEDED", "wait_seconds": 12}),
            "open_wait_seconds": None, "unreadable_reason": None,
        }
        assert report.sample_count == 2
        with patch("socket.socket.connect", side_effect=AssertionError("unexpected network call")) as connect:
            assert measure_reconciliation(conn, tenant_id=tenant_a, task_id=task, now=NOW) == report
            connect.assert_not_called()
        assert measure_reconciliation(conn, tenant_id=tenant_a, task_id=other, now=NOW) is None
        assert measure_reconciliation(conn, tenant_id=tenant_b, task_id=other, now=NOW) is None
        assert _counts(conn) == before
    with db.tenant_transaction(conn, tenant_b):
        report = measure_reconciliation(conn, tenant_id=tenant_b, task_id=other, now=NOW)
        assert report.open_wait_seconds == 52 and report.sample_count == 1
        assert not report.resolved


def test_left_join_without_observation_is_unreadable(conn, tenant_a, case_factory, work_factory):
    task = _seed(conn, tenant_a, work_factory(tenant_a, case_factory(tenant_a)), [
        [(1, "UNKNOWN")], [],
    ])
    with db.tenant_transaction(conn, tenant_a):
        report = measure_reconciliation(conn, tenant_id=tenant_a, task_id=task, now=NOW)
        assert report.unreadable_reason == "missing_sequence"
        assert report.sample_count == 0 and report.open_wait_seconds is None


def test_same_instant_is_a_measured_zero(conn, tenant_a, case_factory, work_factory):
    task = _seed(conn, tenant_a, work_factory(tenant_a, case_factory(tenant_a)), [
        [(8, "UNKNOWN")],
    ])
    with db.tenant_transaction(conn, tenant_a):
        report = measure_reconciliation(
            conn, tenant_id=tenant_a, task_id=task,
            now=datetime.fromisoformat("2026-01-01T08:00:08+08:00"),
        )
        assert report.unreadable_reason is None
        assert report.sample_count == 1 and report.open_wait_seconds == 0
        assert not report.resolved
