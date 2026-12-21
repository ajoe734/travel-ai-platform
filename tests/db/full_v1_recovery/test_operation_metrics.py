"""以正式 migration、app_role 及唯讀交易驗證業務操作量測。"""
from uuid import uuid4

import pytest

from db.repository import db, execution_repository as execution, ops_repository
from services.ops.operation_metrics import OperationMetrics, measure_operation_metrics


def _seed(conn, tenant, work, operation, *kinds):
    task = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        execution.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=work, kind="ACTION",
            operation=operation, business_key="private-shared-key", request_hash="a" * 64,
            request_snapshot={"note": "private"}, postcondition_version="v1", postcondition={},
        )
        for number, kind in enumerate(kinds, 1):
            attempt = str(uuid4())
            execution.record_attempt(
                conn, tenant_id=tenant, task_id=task, attempt_id=attempt, attempt_no=number,
                attempt_kind=kind, fence_token=number, request_hash="a" * 64,
                request_ref="private-request", started_at=f"2026-01-01T00:0{number}:00Z",
            )
            if number == 1 and kind == "DISPATCH":
                for sequence, outcome in enumerate(("UNKNOWN", "FAILED"), 1):
                    execution.append_observation(
                        conn, tenant_id=tenant, attempt_id=attempt, sequence=sequence,
                        observed_at=f"2026-01-01T00:01:0{sequence}Z", outcome=outcome,
                        transport_result="TIMEOUT" if sequence == 1 else "RESPONSE_RECEIVED",
                        external_ref="private-external", evidence_ref="private-evidence",
                    )
    return task


def test_read_only_tenant_replay(conn, tenant_a, tenant_b, case_factory, work_factory):
    work_a = work_factory(tenant_a, case_factory(tenant_a))
    work_b = work_factory(tenant_b, case_factory(tenant_b))
    create = _seed(conn, tenant_a, work_a, "create", "DISPATCH", "RECONCILE", "VERIFY", "DISPATCH")
    cancel = _seed(conn, tenant_a, work_a, "cancel", "DISPATCH")
    checks = _seed(conn, tenant_a, work_a, "inspect", "RECONCILE", "VERIFY")
    empty = _seed(conn, tenant_a, work_a, "update")
    other = _seed(conn, tenant_b, work_b, "create", "DISPATCH")
    tasks = [create, cancel, create, checks, empty, other, str(uuid4())]

    # PostgreSQL 拒絕所有持久表寫入，涵蓋交易、通知、計費與執行紀錄。
    conn.read_only = True
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
        rows = ops_repository.assemble_trace(conn, tenant_id=tenant_a, task_id=create)["attempt_observations"]
        dispatches = [row for row in rows if row["attempt_kind"] == "DISPATCH"]
        assert [row["observation_sequence"] for row in dispatches] == [1, 2, None]
        assert dispatches[0]["attempt_id"] == dispatches[1]["attempt_id"]
        assert measure_operation_metrics(conn, tenant_id=tenant_a, task_ids=[create]) == (
            OperationMetrics(1, 1, 0, 0)
        )
        for ids in (tasks, reversed(tasks)):
            assert measure_operation_metrics(conn, tenant_id=tenant_a, task_ids=ids) == (
                OperationMetrics(2, 1, 2, 2)
            )
        with pytest.raises(ValueError, match="tenant mismatch"):
            measure_operation_metrics(conn, tenant_id=tenant_b, task_ids=[other])
    with db.tenant_transaction(conn, tenant_b):
        assert measure_operation_metrics(conn, tenant_id=tenant_b, task_ids=[other, create]) == (
            OperationMetrics(1, 0, 1, 0)
        )
