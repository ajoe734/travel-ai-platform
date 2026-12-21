"""只模擬資料庫讀取，經正式 notification replay 驗證派送彙總。"""
from unittest.mock import Mock
from uuid import uuid4

import pytest
from psycopg.pq import TransactionStatus

from services.delivery.receipt_replay import RECEIPT_SCHEMA
from services.ops.delivery_metrics import measure_delivery_metrics


def _measure(*outcomes):
    tenant, note, task, account = (str(uuid4()) for _ in range(4))
    source = dict(connector_account_id=account, environment="MOCK", producer="notify")
    result = dict(transaction_id="booking", voucher_ref="voucher", required=True)
    events = [(1, "RESULT", "v1", result)]
    persisted, receipts = [], []
    for kinds in outcomes:
        attempt = str(uuid4())
        persisted.append((attempt, note))
        dispatch = dict(source, task_id=task, attempt_id=attempt)
        events.append((len(events) + 1, "DISPATCH", "v1", dispatch))
        for kind in kinds:
            payload = dict(schema=RECEIPT_SCHEMA, notification_id=note,
                           attempt_id=attempt, receipt_kind=kind)
            receipts.append((str(uuid4()), "RECEIVED", payload, account, "MOCK", "notify"))

    conn = Mock()
    conn.info.transaction_status = TransactionStatus.INTRANS
    conn.execute.side_effect = [
        Mock(fetchone=lambda: (tenant,)),
        Mock(fetchall=lambda: [(note,)]),
        Mock(fetchall=lambda: events),
        *(Mock(fetchone=lambda: (note, {})) for _ in persisted),
        Mock(fetchall=lambda: persisted),
        Mock(fetchall=lambda: receipts),
    ]
    return measure_delivery_metrics(conn, tenant_id=tenant)


@pytest.mark.parametrize(("outcomes", "initial", "resends", "reason"), [
    ([], 0, 0, "missing_delivery_evidence"),
    ([()], 1, 0, "missing_delivery_evidence"),
    ([("UNKNOWN", "UNKNOWN")], 1, 0, "missing_delivery_evidence"),
    ([("FAILED",), ("ACCEPTED", "ACCEPTED", "READ")], 1, 1, "accepted_only"),
    ([("FAILED",), ("FAILED",), ()], 1, 2, "missing_delivery_evidence"),
    ([("UNKNOWN",), ()], 0, 0, "unreadable_replay"),
])
def test_dispatch_counts_are_independent_of_latency(outcomes, initial, resends, reason):
    report = _measure(*outcomes)
    assert report.exclusions == ((reason, 1),)
    assert report.valid_delivery_samples == 0
    assert report.average_delivery_latency_seconds is None
    assert (report.initial_dispatches, report.resends) == (initial, resends)
