"""只模擬資料庫回傳列，經正式 assemble_trace 正規化 UUID。"""
from dataclasses import asdict
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from psycopg.pq import TransactionStatus

from services.ops.operation_metrics import OperationMetrics, measure_operation_metrics


def _connection(tenant, traces, task_keys=()):
    conn = Mock()
    conn.info.transaction_status = TransactionStatus.INTRANS
    results = [Mock(fetchone=lambda: (tenant,))]
    if task_keys:
        results.append(Mock(fetchone=lambda: ([UUID(key) for key in task_keys],)))
    for task, operation, key, rows in traces:
        if operation is None:
            results.append(Mock(fetchone=lambda: None))
            continue
        root = (uuid4(), uuid4(), task, operation, key, "EXECUTING")
        results.extend([Mock(fetchone=Mock(return_value=root)), Mock(fetchall=Mock(return_value=rows))])
        results.extend(Mock(fetchall=lambda: []) for _ in range(3))
    conn.execute.side_effect = results
    return conn


def _row(attempt, number=1, kind="DISPATCH", sequence=None):
    return (attempt, number, kind, "private-request", sequence,
            "UNKNOWN" if sequence else None, None, None, None)


def test_two_observations():
    tenant, task, attempt = (str(uuid4()) for _ in range(3))
    rows = [_row(attempt, sequence=i) for i in (1, 2)]
    conn = _connection(tenant, [(task, "create", "private-key", rows)], [task, task])
    assert measure_operation_metrics(conn, tenant_id=tenant, task_ids=[task, task]) == (
        OperationMetrics(1, 0, 0, 0)
    )


@pytest.mark.parametrize("reverse", [True, False])
def test_replay_and_unobserved_dispatch(reverse):
    tenant, task = str(uuid4()), str(uuid4())
    cancel, other, empty, check, missing = (str(uuid4()) for _ in range(5))
    keys = [task, cancel, other, empty, check, missing, missing, task]
    first = uuid4()
    rows = [_row(first, sequence=2), _row(uuid4(), 4), _row(first, sequence=1),
            _row(uuid4(), 2, "RECONCILE"), _row(uuid4(), 3, "VERIFY")]
    rows += rows
    conn = _connection(tenant, [
        (task, "create", "secret", rows[::-1] if reverse else rows),
        (cancel, "cancel", "secret", [_row(uuid4())]),
        (other, "create", "other", [_row(uuid4())]),
        (empty, "create", "empty", []),
        (check, "create", "check", [_row(uuid4(), kind="VERIFY")]),
        (missing, None, None, []),
    ], keys)
    ids = [*keys[:-2], missing.upper(), task.replace("-", "")]
    report = measure_operation_metrics(conn, tenant_id=tenant, task_ids=iter(ids))
    assert conn.execute.call_args_list[1].args[1] == (ids,)
    assert asdict(report) == dict(initial_dispatches=3, additional_dispatches=1,
                                  unavailable_tasks=1, tasks_without_dispatch=2)


def test_requires_matching_transaction_before_reading():
    tenant = str(uuid4())
    conn = _connection(tenant, [])
    conn.info.transaction_status = TransactionStatus.IDLE
    with pytest.raises(ValueError, match="transaction"):
        measure_operation_metrics(conn, tenant_id=tenant, task_ids=[])
    conn.execute.assert_not_called()
    conn.info.transaction_status = TransactionStatus.INTRANS
    with pytest.raises(ValueError, match="tenant mismatch"):
        measure_operation_metrics(conn, tenant_id=str(uuid4()), task_ids=[str(uuid4())])
    assert conn.execute.call_count == 1


def test_empty_and_null_tasks_do_not_read_traces():
    tenant = str(uuid4())
    conn = _connection(tenant, [])
    assert measure_operation_metrics(conn, tenant_id=tenant, task_ids=[]) == OperationMetrics(0, 0, 0, 0)
    assert conn.execute.call_count == 1
    conn = _connection(tenant, [])
    with pytest.raises(ValueError, match="task_id"):
        measure_operation_metrics(conn, tenant_id=tenant, task_ids=[None])
    assert conn.execute.call_count == 1
