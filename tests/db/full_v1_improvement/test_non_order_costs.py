"""PostgreSQL coverage for formal non-order cost snapshots (synthetic data only)."""
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from db.repository import billing_repository, case_repository
from services.insights import build_store_sources_for_context
from services.insights.improvement_metrics import NonOrderCost, calculate_observations, calculate_periods
from tests.db.full_v1_improvement.test_improvement_end_to_end import _create_order_chain
from tests.db.full_v1_source_context.test_context import stores  # noqa: F401


def _uid():
    return str(uuid4())


def _case(conn, tenant_id, case_id):
    case_repository.create_case(
        conn, tenant_id=tenant_id, case_id=case_id, case_type="BOOKING",
        demand_revision=1, current_owner={"actor_kind": "AI_AGENT"}, next_step={},
    )


def _record_cost(conn, *, tenant_id, case_id, cost_id, key, status, amount, occurred_at):
    return billing_repository.record_operational_cost(
        conn, tenant_id=tenant_id, cost_id=cost_id, case_id=case_id, order_id=None,
        business_key=key, request_hash="c" * 64, cost_kind="HUMAN", outcome="UNCONVERTED",
        cost_status=status, manual_remediation=True, quantity="1", unit="minute",
        amount_minor_units=amount, currency=None if amount is None else "TWD",
        currency_scale_ref=None if amount is None else "twd-v1", provider_usage_ref=None,
        occurred_at=occurred_at, evidence={"synthetic": True},
    )


def test_non_order_costs_are_tenant_scoped_correctable_and_do_not_add_orders(stores):
    session, north, south = stores
    now = datetime.now(timezone.utc)
    occurred_at = now.isoformat()
    missing_at = (now - timedelta(days=1)).isoformat()
    as_of = (now + timedelta(minutes=5)).isoformat()
    day = now.date()

    with session.command(session.switch(north["store"])) as ctx:
        conn = ctx.conn
        converted_case, unconverted_case = _uid(), _uid()
        _case(conn, north["store"], converted_case)
        _case(conn, north["store"], unconverted_case)
        _create_order_chain(
            conn, tenant_id=north["store"], case_id=converted_case, currency="TWD",
            scale="twd-v1", captured=100, refunded=0, created_at=occurred_at,
        )
        # An original unknown price is immutable; the later ACTUAL record
        # formally supersedes it rather than creating a second cost.
        _record_cost(conn, tenant_id=north["store"], case_id=unconverted_case,
                     cost_id=_uid(), key="human-price", status="INCOMPLETE", amount=None,
                     occurred_at=missing_at)
        final = _record_cost(conn, tenant_id=north["store"], case_id=unconverted_case,
                             cost_id=_uid(), key="human-price", status="ACTUAL", amount=7,
                             occurred_at=occurred_at)
        manual = _record_cost(conn, tenant_id=north["store"], case_id=unconverted_case,
                              cost_id=_uid(), key="human-handling", status="ACTUAL", amount=50,
                              occurred_at=occurred_at)

        source, = build_store_sources_for_context(
            ctx, timezone="UTC", as_of=as_of, version="db-non-order-v1", include_kinds=("order",),
        )
        costs = [row for row in source.rows if isinstance(row, NonOrderCost)]
        assert {(row.id, row.amount_minor_units, row.supersedes_cost_id) for row in costs} == {
            (final["id"], 7, final["supersedes_cost_id"]), (manual["id"], 50, None),
            (final["supersedes_cost_id"], None, None),
        }
        # The formal reader preserves the immutable predecessor.  Per-period
        # calculation, rather than a later source snapshot, chooses when the
        # final amount replaces it.
        previous, current = calculate_periods(
            (source,), tenant_id=north["store"], store_id=north["store"], case_id=converted_case,
            boundaries=(day - timedelta(days=1), day, day + timedelta(days=1)), minimum_sample=1,
        )
        previous_profit = next(row for row in previous if row["metric_key"] == "known_cost_contribution")
        assert previous_profit["denominator"] == {"value": 0, "unit": "orders"}
        assert previous_profit["coverage"]["complete"] is False
        assert previous_profit["coverage"]["unpriced_non_order_cost_source_ids"] == [
            final["supersedes_cost_id"],
        ]
        current_profit = next(row for row in current if row["metric_key"] == "known_cost_contribution"
                              and row["numerator"]["currency"] == "TWD")
        assert current_profit["numerator"]["known_cost"] == 57
        profit = next(row for row in calculate_observations(
            (source,), tenant_id=north["store"], store_id=north["store"], case_id=converted_case,
            start=day, end=day + timedelta(days=1), minimum_sample=1,
        ) if row["metric_key"] == "known_cost_contribution"
               and row["numerator"]["currency"] == "TWD")
        assert profit["denominator"] == {"value": 1, "unit": "orders"}
        assert profit["numerator"]["known_cost"] == 57
        assert set(profit["coverage"]["non_order_cost_source_ids"]) == {final["id"], manual["id"]}

        summary = billing_repository.cost_summary_by_outcome(
            conn, tenant_id=north["store"], period_start=day.isoformat(),
            period_end=(day + timedelta(days=1)).isoformat(),
        )
        assert summary["by_outcome"] == [{
            "outcome": "UNCONVERTED", "cost_status": "ACTUAL", "currency": "TWD",
            "currency_scale_ref": "twd-v1", "amount_minor_units": 57, "record_count": 2,
        }]
        assert summary["automatic_success_case_count"] == 0

    with session.command(session.switch(south["store"])) as ctx:
        other_case = _uid()
        _case(ctx.conn, south["store"], other_case)
        _record_cost(ctx.conn, tenant_id=south["store"], case_id=other_case,
                     cost_id=_uid(), key="south-human", status="ACTUAL", amount=99,
                     occurred_at=occurred_at)
        source, = build_store_sources_for_context(
            ctx, timezone="UTC", as_of=as_of, version="db-non-order-v1", include_kinds=("order",),
        )
        assert all(row.case_id != unconverted_case for row in source.rows if isinstance(row, NonOrderCost))
