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


def test_prior_manual_flag_excludes_only_its_case_across_scales(conn, tenant_a, case_factory):
    manual, automatic = case_factory(tenant_a), case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        for key, case, scale, occurred_at, remedied in (
            ("prior", manual, "scale-0", "2026-11-30T23:59:59Z", True),
            ("assisted", manual, "scale-0", START, False),
            ("first", automatic, "scale-0", START, False),
            ("second", automatic, "scale-2", START, False),
            ("future", automatic, "scale-2", END, True),
        ):
            billing.record_operational_cost(
                conn, tenant_id=tenant_a, case_id=case, order_id=None,
                cost_id=str(uuid4()), business_key=key, request_hash="b" * 64,
                cost_kind="MODEL", outcome="SUCCEEDED", cost_status="ACTUAL",
                manual_remediation=remedied, quantity="1", unit="token", evidence={},
                amount_minor_units=7, currency="TWD", currency_scale_ref=scale,
                provider_usage_ref=key, occurred_at=occurred_at,
            )
        summary = _summary(conn, tenant_a)
    assert summary["automatic_success_case_count"] == 1
    assert [(g["currency_scale_ref"], g["amount_minor_units"], g["record_count"])
            for g in summary["by_outcome"]] == [("scale-0", 14, 2), ("scale-2", 7, 1)]
