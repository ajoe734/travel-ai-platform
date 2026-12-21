"""以正式 PostgreSQL 的任務識別碼驗證唯讀量測與租戶隔離。"""
from uuid import uuid4

import psycopg
import pytest

from db.repository import db, ops_repository
from services.ops.operation_metrics import OperationMetrics, measure_operation_metrics
from tests.db.full_v1_recovery.test_operation_metrics import _seed


def _aliases(task):
    return [task, task.upper(), task.replace("-", ""), task]


def _check_replay(conn, tenant, tasks, expected):
    aliases = [alias for task in tasks for alias in _aliases(task)]
    for ids in (tasks, [t.upper() for t in tasks], [t.replace("-", "") for t in tasks],
                aliases, reversed(aliases), aliases):
        assert measure_operation_metrics(conn, tenant_id=tenant, task_ids=ids) == expected


@pytest.mark.parametrize("scenario", ["empty", "foreign", "missing", "dispatch"])
def test_task_identity(conn, tenant_a, tenant_b, case_factory, work_factory, scenario):
    owner = tenant_b if scenario == "foreign" else tenant_a
    if scenario == "missing":
        task = str(uuid4())
    else:
        work = work_factory(owner, case_factory(owner))
        kinds = () if scenario == "empty" else ("DISPATCH", "VERIFY", "DISPATCH")
        task = _seed(conn, owner, work, "create", *kinds)

    conn.read_only = True
    with db.tenant_transaction(conn, owner):
        assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert conn.execute("SELECT current_user").fetchone() == ("app_role",)
        for alias in _aliases(task):
            assert conn.execute("SELECT %s::uuid = %s::uuid", (task, alias)).fetchone() == (True,)
            trace = ops_repository.assemble_trace(conn, tenant_id=owner, task_id=alias)
            if scenario == "missing":
                assert trace is None
            else:
                assert trace["task_id"] == task
        if scenario in ("dispatch", "foreign"):
            _check_replay(conn, owner, [task], OperationMetrics(1, 1, 0, 0))

    with db.tenant_transaction(conn, tenant_a):
        if scenario in ("foreign", "missing"):
            _check_replay(conn, tenant_a, [task], OperationMetrics(0, 0, 1, 0))
        elif scenario == "empty":
            _check_replay(conn, tenant_a, [task], OperationMetrics(0, 0, 0, 1))


def test_distinct_tasks(conn, tenant_a, case_factory, work_factory):
    work = work_factory(tenant_a, case_factory(tenant_a))
    tasks = [
        _seed(conn, tenant_a, work, "create", "DISPATCH", "DISPATCH"),
        _seed(conn, tenant_a, work, "cancel", "DISPATCH"),
        _seed(conn, tenant_a, work, "inspect", "VERIFY"),
        _seed(conn, tenant_a, work, "update"),
        str(uuid4()), str(uuid4()),
    ]
    conn.read_only = True
    with db.tenant_transaction(conn, tenant_a):
        _check_replay(conn, tenant_a, tasks, OperationMetrics(2, 1, 2, 2))


@pytest.mark.parametrize("invalid", ["", "not-a-uuid", "urn:uuid:" + "a" * 32, "a-" + "b" * 31])
def test_reject_invalid_postgres_uuid(conn, tenant_a, invalid):
    conn.read_only = True
    with pytest.raises(psycopg.errors.InvalidTextRepresentation):
        with db.tenant_transaction(conn, tenant_a):
            measure_operation_metrics(conn, tenant_id=tenant_a, task_ids=[str(uuid4()), invalid])
