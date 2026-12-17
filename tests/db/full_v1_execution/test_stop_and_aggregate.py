"""FV1-EXECUTION 停止與彙整的資料庫邊界（需 PostgreSQL；本 VM 未執行）。"""
import hashlib
import uuid

from db.repository import db, execution_repository as tasks, work_repository
from services.execution import engine

NOW = "2026-12-01T00:00:00+00:00"
HASH = hashlib.sha256(b"{}").hexdigest()


def _task(conn, tenant, work_id, key):
    task_id = str(uuid.uuid4())
    tasks.create_execution_task(
        conn, tenant_id=tenant, task_id=task_id, work_id=work_id, kind="ACTION",
        operation="supplier.booking.create", business_key=key, request_hash=HASH,
        request_snapshot={}, postcondition_version="v1", postcondition={},
    )
    return task_id


def test_stop_cancels_unsent_only_and_keeps_dispatched_for_reconcile(
    conn, tenant_a, case_factory, work_factory,
):
    work_id = work_factory(tenant_a, case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        unsent, sent = _task(conn, tenant_a, work_id, "k:unsent"), _task(conn, tenant_a, work_id, "k:sent")
        claimed = tasks.claim_new_task_for_dispatch(
            conn, tenant_id=tenant_a, task_id=sent, holder="w", now=NOW, lease_until="2026-12-01T00:00:30+00:00",
        )
        assert claimed["status"] == "EXECUTING"
    with db.tenant_transaction(conn, tenant_a):
        result = engine.stop_work(conn, tenant_id=tenant_a, work_id=work_id, reason="商家停止", now=NOW)
    assert result["cancelled"] == [unsent] and result["reconcile"] == [sent]
    with db.tenant_transaction(conn, tenant_a):
        assert tasks.get_execution_task(conn, tenant_id=tenant_a, task_id=unsent)["status"] == "CANCELLED"
        assert tasks.get_execution_task(conn, tenant_id=tenant_a, task_id=sent)["status"] == "EXECUTING"
        assert tasks.cancel_unsent_task(conn, tenant_id=tenant_a, task_id=sent) is None
        assert work_repository.get_work(conn, tenant_id=tenant_a, work_id=work_id)["status"] == "WAITING_EXTERNAL"
