"""PostgreSQL coverage for formal non-order cost snapshots (synthetic data only)."""
from datetime import date, datetime, time, timedelta, timezone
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


def _record_cost(conn, *, tenant_id, case_id, cost_id, key, status, amount, occurred_at,
                 order_id=None, kind="HUMAN", outcome="UNCONVERTED",
                 currency="TWD", scale="twd-v1"):
    return billing_repository.record_operational_cost(
        conn, tenant_id=tenant_id, cost_id=cost_id, case_id=case_id, order_id=order_id,
        business_key=key, request_hash="c" * 64, cost_kind=kind, outcome=outcome,
        cost_status=status, manual_remediation=True, quantity="1", unit="minute",
        amount_minor_units=amount, currency=None if amount is None else currency,
        currency_scale_ref=None if amount is None else scale, provider_usage_ref=None,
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


def test_converted_cost_correction_uses_its_own_period_without_another_order(stores):
    """Formal repository and calculator agree on a late converted-cost correction."""
    session, north, _ = stores
    day = datetime.now(timezone.utc).date()
    order_at = datetime.combine(day, time(12), timezone.utc)
    final_at = datetime.combine(day + timedelta(days=1), time.min, timezone.utc)
    as_of = datetime.combine(day + timedelta(days=2), time.min, timezone.utc)

    with session.command(session.switch(north["store"])) as ctx:
        case_id = _uid()
        _case(ctx.conn, north["store"], case_id)
        order_id = _create_order_chain(
            ctx.conn, tenant_id=north["store"], case_id=case_id, currency="TWD",
            scale="twd-v1", captured=100, refunded=0, created_at=order_at.isoformat(),
        )
        incomplete = _record_cost(
            ctx.conn, tenant_id=north["store"], case_id=case_id, order_id=order_id,
            cost_id=_uid(), key="converted-human", status="INCOMPLETE", amount=None,
            occurred_at=(order_at + timedelta(minutes=1)).isoformat(), outcome="SUCCEEDED",
        )
        final = _record_cost(
            ctx.conn, tenant_id=north["store"], case_id=case_id, order_id=order_id,
            cost_id=_uid(), key="converted-human", status="ACTUAL", amount=11,
            occurred_at=final_at.isoformat(), outcome="SUCCEEDED",
        )

        source, = build_store_sources_for_context(
            ctx, timezone="UTC", as_of=as_of.isoformat(), version="db-converted-cost-v1",
            required_cost_kinds=("human",), include_kinds=("order",),
        )
        baseline, correction = calculate_periods(
            (source,), tenant_id=north["store"], store_id=north["store"], case_id=case_id,
            boundaries=(day, day + timedelta(days=1), day + timedelta(days=2)), minimum_sample=1,
        )
        baseline_profit = next(row for row in baseline if row["metric_key"] == "known_cost_contribution"
                               and row["numerator"]["currency"] == "TWD")
        assert baseline_profit["denominator"] == {"value": 1, "unit": "orders"}
        assert baseline_profit["coverage"]["missing_costs"] == {"human": 1}
        assert baseline_profit["coverage"]["partial"] is True
        correction_profit = next(row for row in correction if row["metric_key"] == "known_cost_contribution"
                                 and row["numerator"]["currency"] == "TWD")
        assert correction_profit["denominator"] == {"value": 0, "unit": "orders"}
        assert correction_profit["numerator"]["known_cost"] == 11
        assert correction_profit["coverage"]["order_cost_source_ids"] == [final["id"]]
        assert correction_profit["coverage"]["order_cost_corrections"] == [{
            "id": final["id"], "supersedes_cost_id": incomplete["id"],
        }]
        whole = next(row for row in calculate_observations(
            (source,), tenant_id=north["store"], store_id=north["store"], case_id=case_id,
            start=day, end=day + timedelta(days=2), minimum_sample=1,
        ) if row["metric_key"] == "known_cost_contribution"
               and row["numerator"]["currency"] == "TWD")
        assert whole["denominator"] == {"value": 1, "unit": "orders"}
        assert whole["numerator"]["known_cost"] == 11
        assert billing_repository.cost_summary_by_outcome(
            ctx.conn, tenant_id=north["store"], period_start=(day + timedelta(days=1)).isoformat(),
            period_end=(day + timedelta(days=2)).isoformat(),
        )["by_outcome"] == [{
            "outcome": "SUCCEEDED", "cost_status": "ACTUAL", "currency": "TWD",
            "currency_scale_ref": "twd-v1", "amount_minor_units": 11, "record_count": 1,
        }]


def test_unpaid_order_cost_is_visible_before_capture_without_a_sale(stores):
    """Formal order-linked remediation cost does not wait for a positive payment."""
    session, north, _ = stores
    day = datetime.now(timezone.utc).date() - timedelta(days=2)
    order_at = datetime.combine(day, time(9), timezone.utc)
    cost_at = datetime.combine(day, time(10), timezone.utc)
    payment_at = datetime.combine(day + timedelta(days=1), time(9), timezone.utc)
    before_payment_as_of = datetime.combine(day + timedelta(days=1), time.min, timezone.utc)
    after_payment_as_of = datetime.combine(day + timedelta(days=2), time.min, timezone.utc)

    with session.command(session.switch(north["store"])) as ctx:
        case_id = _uid()
        _case(ctx.conn, north["store"], case_id)
        order_id = _create_order_chain(
            ctx.conn, tenant_id=north["store"], case_id=case_id, currency="TWD",
            scale="twd-v1", captured=100, refunded=0, created_at=order_at.isoformat(),
        )
        ctx.conn.execute(
            "UPDATE payment SET created_at=%s WHERE tenant_id=%s AND order_id=%s",
            (payment_at.isoformat(), north["store"], order_id),
        )
        cost = _record_cost(
            ctx.conn, tenant_id=north["store"], case_id=case_id, order_id=order_id,
            cost_id=_uid(), key="unpaid-human", status="ACTUAL", amount=11,
            occurred_at=cost_at.isoformat(), outcome="SUCCEEDED",
        )

        before_payment, = build_store_sources_for_context(
            ctx, timezone="UTC", as_of=before_payment_as_of.isoformat(),
            version="db-unpaid-order-cost-v1", include_kinds=("order",),
        )
        before_profit = next(row for row in calculate_observations(
            (before_payment,), tenant_id=north["store"], store_id=north["store"], case_id=case_id,
            start=day, end=day + timedelta(days=1), minimum_sample=1,
        ) if row["metric_key"] == "known_cost_contribution"
               and row["numerator"]["currency"] == "TWD")
        assert before_profit["denominator"] == {"value": 0, "unit": "orders"}
        assert before_profit["numerator"]["known_cost"] == 11
        assert before_profit["numerator"]["value"] is None
        assert before_profit["coverage"]["non_order_cost_source_ids"] == [cost["id"]]

        after_payment, = build_store_sources_for_context(
            ctx, timezone="UTC", as_of=after_payment_as_of.isoformat(),
            version="db-unpaid-order-cost-v1", include_kinds=("order",),
        )
        after_profit = next(row for row in calculate_observations(
            (after_payment,), tenant_id=north["store"], store_id=north["store"], case_id=case_id,
            start=day, end=day + timedelta(days=1), minimum_sample=1,
        ) if row["metric_key"] == "known_cost_contribution"
               and row["numerator"]["currency"] == "TWD")
        assert after_profit["denominator"] == {"value": 1, "unit": "orders"}
        assert after_profit["numerator"]["known_cost"] == 11
        assert after_profit["coverage"]["order_cost_source_ids"] == [cost["id"]]
        assert billing_repository.cost_summary_by_outcome(
            ctx.conn, tenant_id=north["store"], period_start=day.isoformat(),
            period_end=(day + timedelta(days=1)).isoformat(),
        )["by_outcome"] == [{
            "outcome": "SUCCEEDED", "cost_status": "ACTUAL", "currency": "TWD",
            "currency_scale_ref": "twd-v1", "amount_minor_units": 11, "record_count": 1,
        }]


def test_foreign_unit_order_cost_stays_in_own_unit_before_and_after_payment(stores):
    """Foreign-currency and foreign-scale costs on a TWD order never vanish after payment."""
    session, north, _ = stores
    day = datetime.now(timezone.utc).date() - timedelta(days=2)
    order_at = datetime.combine(day, time(9), timezone.utc)
    cost_at = datetime.combine(day, time(10), timezone.utc)
    payment_at = datetime.combine(day + timedelta(days=1), time(9), timezone.utc)
    before_payment_as_of = datetime.combine(day + timedelta(days=1), time.min, timezone.utc)
    after_payment_as_of = datetime.combine(day + timedelta(days=2), time.min, timezone.utc)

    with session.command(session.switch(north["store"])) as ctx:
        case_id = _uid()
        _case(ctx.conn, north["store"], case_id)
        order_id = _create_order_chain(
            ctx.conn, tenant_id=north["store"], case_id=case_id, currency="TWD",
            scale="twd-v1", captured=100, refunded=0, created_at=order_at.isoformat(),
        )
        ctx.conn.execute(
            "UPDATE payment SET created_at=%s WHERE tenant_id=%s AND order_id=%s",
            (payment_at.isoformat(), north["store"], order_id),
        )
        usd_cost = _record_cost(
            ctx.conn, tenant_id=north["store"], case_id=case_id, order_id=order_id,
            cost_id=_uid(), key="human-usd-v2", status="ACTUAL", amount=11,
            occurred_at=cost_at.isoformat(), outcome="SUCCEEDED",
            currency="USD", scale="usd-v2",
        )
        twd_v2_cost = _record_cost(
            ctx.conn, tenant_id=north["store"], case_id=case_id, order_id=order_id,
            cost_id=_uid(), key="human-twd-v2", status="ACTUAL", amount=13,
            occurred_at=cost_at.isoformat(), outcome="SUCCEEDED",
            currency="TWD", scale="twd-v2",
        )

        def by_unit(rows):
            return {
                (row["numerator"]["currency"], row["numerator"]["currency_scale_ref"]): row
                for row in rows if row["metric_key"] == "known_cost_contribution"
            }

        for date_basis in ("order", "payment"):
            before_src, = build_store_sources_for_context(
                ctx, timezone="UTC", as_of=before_payment_as_of.isoformat(),
                version=f"db-foreign-before-{date_basis}", date_basis=date_basis,
                include_kinds=("order",),
            )
            before_units = by_unit(calculate_observations(
                (before_src,), tenant_id=north["store"], store_id=north["store"],
                case_id=case_id, start=day, end=day + timedelta(days=1), minimum_sample=1,
            ))
            assert set(before_units) == {("USD", "usd-v2"), ("TWD", "twd-v2")}
            for unit, cost_id, amount in (
                (("USD", "usd-v2"), usd_cost["id"], 11),
                (("TWD", "twd-v2"), twd_v2_cost["id"], 13),
            ):
                row = before_units[unit]
                assert row["denominator"] == {"value": 0, "unit": "orders"}
                assert row["numerator"]["known_cost"] == amount
                assert row["numerator"]["value"] is None
                assert row["coverage"]["non_order_cost_source_ids"] == [cost_id]

            after_src, = build_store_sources_for_context(
                ctx, timezone="UTC", as_of=after_payment_as_of.isoformat(),
                version=f"db-foreign-after-{date_basis}", date_basis=date_basis,
                include_kinds=("order",),
            )
            after_units = by_unit(calculate_observations(
                (after_src,), tenant_id=north["store"], store_id=north["store"],
                case_id=case_id, start=day, end=day + timedelta(days=1), minimum_sample=1,
            ))
            for unit, cost_id, amount in (
                (("USD", "usd-v2"), usd_cost["id"], 11),
                (("TWD", "twd-v2"), twd_v2_cost["id"], 13),
            ):
                row = after_units[unit]
                assert row["denominator"] == {"value": 0, "unit": "orders"}
                assert row["numerator"]["known_cost"] == amount
                assert row["numerator"]["value"] is None
                assert row["coverage"]["order_cost_source_ids"] == [cost_id]
                assert row["coverage"]["non_order_cost_source_ids"] == []
            if date_basis == "order":
                assert set(after_units) == {("TWD", "twd-v1"), ("USD", "usd-v2"), ("TWD", "twd-v2")}
                order_row = after_units["TWD", "twd-v1"]
                assert order_row["denominator"] == {"value": 1, "unit": "orders"}
                assert order_row["numerator"]["known_cost"] is None
                assert order_row["coverage"]["missing_costs"] == {"human_currency_mismatch": 1}
                assert order_row["coverage"]["order_cost_source_ids"] == []
                assert order_row["coverage"]["partial"] is True
            else:
                assert set(after_units) == {("USD", "usd-v2"), ("TWD", "twd-v2")}

        summary = billing_repository.cost_summary_by_outcome(
            ctx.conn, tenant_id=north["store"], period_start=day.isoformat(),
            period_end=(day + timedelta(days=1)).isoformat(),
        )["by_outcome"]
        assert sorted(summary, key=lambda row: (row["currency"], row["currency_scale_ref"])) == [
            {
                "outcome": "SUCCEEDED", "cost_status": "ACTUAL", "currency": "TWD",
                "currency_scale_ref": "twd-v2", "amount_minor_units": 13, "record_count": 1,
            },
            {
                "outcome": "SUCCEEDED", "cost_status": "ACTUAL", "currency": "USD",
                "currency_scale_ref": "usd-v2", "amount_minor_units": 11, "record_count": 1,
            },
        ]
