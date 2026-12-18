"""FV1-EXECUTION 的資料庫邊界：派送提交後中斷，重啟只能查核。"""
import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

import pytest
from psycopg.conninfo import make_conninfo

from db.repository import db, execution_repository as tasks, work_repository
from db.repository.errors import VersionConflict

START = "2026-12-01T00:00:00+00:00"
BEFORE_EXPIRY = "2026-12-01T00:00:29+00:00"
EXPIRY = "2026-12-01T00:00:30+00:00"
NEW_EXPIRY = "2026-12-01T00:01:00+00:00"
OPERATION = "supplier.booking.create"
REQUEST_HASH = hashlib.sha256(b'{"party_size":2}').hexdigest()


def _race_dispatch(url, target):
    ready = Barrier(2, timeout=10)
    dsn = make_conninfo(url, connect_timeout=5, options="-c statement_timeout=10000")

    def dispatch(holder):
        with db.connect(dsn) as worker, db.tenant_transaction(worker, target["tenant_id"]):
            assert tasks.get_execution_task(worker, **target)["status"] == "NEW"
            ready.wait()
            claimed = tasks.claim_new_task_for_dispatch(
                worker, **target, holder=holder, now=START, lease_until=EXPIRY,
            )
            if claimed is None:
                return None
            assert claimed["lease_holder"] == holder
            attempt_id = str(uuid.uuid4())
            tasks.record_attempt(
                worker, **target, attempt_id=attempt_id, attempt_no=1,
                attempt_kind="DISPATCH", fence_token=claimed["lease_fence_token"],
                request_hash=claimed["request_hash"], started_at=START,
            )
            return claimed, attempt_id

    # 兩側都離開交易並關閉連線後，才允許重啟讀取。
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(dispatch, ("worker-a", "worker-b"), timeout=30))
    assert results.count(None) == 1
    return next(result for result in results if result is not None)


@pytest.mark.parametrize("status", ["EXECUTING", "UNKNOWN"])
def test_dispatch_once_then_restart_and_fence(
    app_database_url, conn, tenant_a, tenant_b, case_factory, work_factory, status,
):
    task_id = str(uuid.uuid4())
    key = f"booking:{task_id}"
    target = dict(tenant_id=tenant_a, task_id=task_id)
    other = dict(tenant_id=tenant_b, task_id=task_id)
    work_id = work_factory(tenant_a, case_factory(tenant_a))
    other_work_id = work_factory(tenant_b, case_factory(tenant_b))

    # 刻意重用 task ID 與 operation key，讓缺少租戶隔離的讀寫可被觀察。
    for tenant, work in ((tenant_a, work_id), (tenant_b, other_work_id)):
        with db.tenant_transaction(conn, tenant):
            tasks.create_execution_task(
                conn, tenant_id=tenant, task_id=task_id, work_id=work, kind="ACTION",
                operation=OPERATION, business_key=key, request_hash=REQUEST_HASH,
                request_snapshot={"party_size": 2}, postcondition_version="v1", postcondition={},
            )
    with db.tenant_transaction(conn, tenant_b):
        untouched = tasks.get_execution_task(conn, **other)
        assert untouched["status"] == "NEW"

    claimed, attempt_id = _race_dispatch(app_database_url, target)
    old_fence = claimed["lease_fence_token"]
    assert claimed["status"] == "EXECUTING"
    assert claimed["lease_until"] == datetime.fromisoformat(EXPIRY)
    if status == "UNKNOWN":
        with db.connect(app_database_url) as writer, db.tenant_transaction(writer, tenant_a):
            tasks.update_task_status(
                writer, **target, expected_revision=claimed["revision"],
                new_status="UNKNOWN", fence_token=old_fence, next_run_at=EXPIRY,
            )

    lease = dict(holder="reconciler", lease_until=NEW_EXPIRY, allowed_statuses=("EXECUTING", "UNKNOWN"))
    with db.connect(app_database_url) as restarted, db.tenant_transaction(restarted, tenant_a):
        work = work_repository.get_work(restarted, tenant_id=tenant_a, work_id=work_id)
        task = tasks.get_execution_task_by_business_key(
            restarted, tenant_id=tenant_a, operation=OPERATION, business_key=key,
        )
        assert task["work_id"] == work["id"] == work_id
        assert task["id"] == task_id
        assert (task["operation"], task["business_key"], task["status"]) == (OPERATION, key, status)
        assert task["lease_fence_token"] == old_fence
        assert restarted.execute(
            """SELECT id::text, attempt_no, attempt_kind, fence_token, request_hash
               FROM execution_attempt WHERE tenant_id = %s AND task_id = %s""",
            (tenant_a, task_id),
        ).fetchall() == [(attempt_id, 1, "DISPATCH", old_fence, REQUEST_HASH)]

        assert tasks.list_tasks_due_for_reconciliation(restarted, tenant_id=tenant_a, now=BEFORE_EXPIRY) == []
        assert tasks.acquire_lease(restarted, **target, **lease, now=BEFORE_EXPIRY) is None
        assert tasks.list_tasks_due_for_reconciliation(restarted, tenant_id=tenant_a, now=EXPIRY) == [task]
        assert tasks.claim_new_task_for_dispatch(
            restarted, **target, holder="duplicate", now=EXPIRY, lease_until=NEW_EXPIRY,
        ) is None
        current = tasks.acquire_lease(restarted, **target, **lease, now=EXPIRY)
        assert current["lease_holder"] == "reconciler"
        assert current["lease_until"] == datetime.fromisoformat(NEW_EXPIRY)
        assert current["lease_fence_token"] > old_fence

    # 先讀最新 revision，讓舊 fence 成為唯一的拒絕原因。釋放另行提交，避免回滾遮蔽缺陷。
    with db.tenant_transaction(conn, tenant_a):
        latest = tasks.get_execution_task(conn, **target)
        assert latest == current
        change = dict(expected_revision=latest["revision"], new_status="VERIFYING")
        with pytest.raises(VersionConflict):
            tasks.update_task_status(conn, **target, **change, fence_token=old_fence)
    with db.tenant_transaction(conn, tenant_a):
        tasks.release_lease(conn, **target, fence_token=old_fence)
    with db.tenant_transaction(conn, tenant_a):
        assert tasks.get_execution_task(conn, **target) == current
        updated = tasks.update_task_status(conn, **target, **change, fence_token=current["lease_fence_token"])
        assert updated["status"] == "VERIFYING"
        tasks.release_lease(conn, **target, fence_token=current["lease_fence_token"])
        released = tasks.get_execution_task(conn, **target)
        assert released["lease_holder"] is None and released["lease_until"] is None
    with db.tenant_transaction(conn, tenant_b):
        assert tasks.get_execution_task(conn, **other) == untouched
        assert tasks.next_attempt_no(conn, **other) == 1
