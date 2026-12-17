"""以同一期間的合成 MODEL 明細逐組核對成本摘要。"""
from uuid import uuid4

from test_export import END, START, organization_schema, stores  # noqa: F401

from db.repository import billing_repository as billing
from services.billing.reconciliation import reconcile


def test_cost_summary_separates_scales_and_tenants(stores):
    manager, north, south, _ = stores
    for store, entries in (
        (north, [("scale-2", 7), ("scale-0", 11), ("scale-2", 5)]),
        (south, [("scale-2", 99)]),
    ):
        with manager.command(manager.switch(store["store"])) as ctx:
            for index, (scale, amount) in enumerate(entries):
                key = f"model-{index}"
                billing.record_operational_cost(
                    ctx.conn, tenant_id=ctx.tenant, case_id=store["case"], order_id=None,
                    cost_id=str(uuid4()), business_key=key, request_hash="a" * 64,
                    cost_kind="MODEL", outcome="SUCCEEDED", cost_status="ACTUAL",
                    manual_remediation=False, quantity="1", unit="token", evidence={},
                    amount_minor_units=amount, currency="TWD", currency_scale_ref=scale,
                    provider_usage_ref=key, occurred_at=START,
                )

    for store, expected in (
        (north, [("scale-0", 11, 1), ("scale-2", 12, 2)]),
        (south, [("scale-2", 99, 1)]),
    ):
        with manager.command(manager.switch(store["store"])) as ctx:
            summary = billing.cost_summary_by_outcome(
                ctx.conn, tenant_id=ctx.tenant, period_start=START, period_end=END.isoformat())
            # 新租戶所有成本都發生在 START，故 END 前快照涵蓋相同期間。
            _, costs = billing.read_reconciliation_rows(ctx, before=END)
        groups = reconcile([], costs)[store["store"]]["groups"]
        assert summary["by_outcome"] == [
            {"outcome": "SUCCEEDED", "cost_status": "ACTUAL", "currency": "TWD",
             "currency_scale_ref": scale, "amount_minor_units": amount, "record_count": count}
            for scale, amount, count in expected
        ]
        assert summary["automatic_success_case_count"] == 1
        assert len(groups) == len(expected)
        for row in summary["by_outcome"]:
            metric = groups[row["currency"], row["currency_scale_ref"]]["AI_COST"]
            assert row["amount_minor_units"] == metric["amount_minor_units"]
            assert row["record_count"] == len(metric["source_ids"])
