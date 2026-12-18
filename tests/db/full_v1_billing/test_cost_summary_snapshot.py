"""首個摘要查詢完成後才允許另一連線提交首筆成功成本。"""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import uuid4

from db.repository import billing_repository as billing, db

START = "2026-12-01T00:00:00Z"
END = "2027-01-01T00:00:00Z"


def _summary(conn, tenant):
    return billing.cost_summary_by_outcome(
        conn, tenant_id=tenant, period_start=START, period_end=END,
    )


def test_first_success_committed_between_summary_reads(
    conn, app_database_url, tenant_a, case_factory, monkeypatch,
):
    case_id = case_factory(tenant_a)
    first_read = Event()

    def commit_first_success():
        with db.connect(app_database_url) as writer:
            assert first_read.wait(timeout=15)
            with db.tenant_transaction(writer, tenant_a):
                billing.record_operational_cost(
                    writer, tenant_id=tenant_a, case_id=case_id, order_id=None,
                    cost_id=str(uuid4()), business_key="first", request_hash="a" * 64,
                    cost_kind="MODEL", outcome="SUCCEEDED", cost_status="ACTUAL",
                    manual_remediation=False, quantity="1", unit="token", evidence={},
                    amount_minor_units=7, currency="TWD", currency_scale_ref="scale-2",
                    provider_usage_ref="first", occurred_at=START,
                )

    with db.tenant_transaction(conn, tenant_a):
        isolation = conn.execute("SHOW transaction_isolation").fetchone()[0]
        assert isolation == "read committed"
        execute = conn.execute
        reads = 0

        def execute_then_release(*args, **kwargs):
            nonlocal reads
            cursor = execute(*args, **kwargs)
            reads += 1
            if reads == 1:
                first_read.set()
                committed.result(timeout=20)
            return cursor

        with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
            committed = pool.submit(commit_first_success)
            patch.setattr(conn, "execute", execute_then_release)
            before = _summary(conn, tenant_a)

        after = _summary(conn, tenant_a)

    assert before == {
        "period_start": START, "period_end": END,
        "by_outcome": [], "automatic_success_case_count": 0,
    }, (isolation, reads, before)
    assert reads == 1
    assert after == {
        "period_start": START, "period_end": END,
        "by_outcome": [{"outcome": "SUCCEEDED", "cost_status": "ACTUAL", "currency": "TWD",
                        "currency_scale_ref": "scale-2", "amount_minor_units": Decimal(7),
                        "record_count": 1}],
        "automatic_success_case_count": 1,
    }
    assert isinstance(after["by_outcome"][0]["amount_minor_units"], Decimal)
