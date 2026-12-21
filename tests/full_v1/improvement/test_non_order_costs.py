"""Regression coverage for non-order costs in the formal improvement source."""
from datetime import date
from unittest.mock import patch

from services.insights.improvement_metrics import NonOrderCost, calculate_observations, calculate_periods
from services.insights.sources import build_store_sources


def _source_data(*, costs, include_order=True):
    return {
        "orders": ([{"id": "order-1", "case_id": "case-order", "status": "CONFIRMED",
                     "created_at": "2026-02-01T09:00:00Z"}] if include_order else []),
        "payments": ([{"id": "payment-1", "order_id": "order-1", "currency": "TWD",
                       "currency_scale_ref": "twd-v1", "captured_amount_minor_units": 100,
                       "created_at": "2026-02-01T09:05:00Z"}] if include_order else []),
        "refunds": [], "attributions": [], "settlements": [], "costs": costs,
    }


def _cost(*, cost_id, case_id="case-unconverted", status="ACTUAL", amount=50,
          currency="TWD", scale="twd-v1", supersedes=None, order_id=None,
          occurred_at="2026-02-01T10:00:00Z"):
    if status == "INCOMPLETE":
        amount, currency, scale = None, None, None
    return {
        "id": cost_id, "case_id": case_id, "order_id": order_id, "cost_kind": "HUMAN",
        "cost_status": status, "outcome": "UNCONVERTED", "manual_remediation": True,
        "amount_minor_units": amount, "currency": currency, "currency_scale_ref": scale,
        "occurred_at": occurred_at, "supersedes_cost_id": supersedes,
    }


def _profit(source):
    return next(item for item in calculate_observations(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        start=date(2026, 2, 1), end=date(2026, 2, 2), minimum_sample=1,
    ) if item["metric_key"] == "known_cost_contribution"
           and item["numerator"]["currency"] == "TWD")


def test_formal_builder_includes_unconverted_manual_cost_without_inflating_order_denominator():
    # The pre-fix builder filtered this record solely because order_id was NULL.
    costs = [_cost(cost_id="human-1"), _cost(cost_id="corrected-1", amount=7,
                                               supersedes="incomplete-1")]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs)):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )

    non_order = [row for row in source.rows if isinstance(row, NonOrderCost)]
    assert [(row.id, row.amount_minor_units, row.supersedes_cost_id) for row in non_order] == [
        ("human-1", 50, None), ("corrected-1", 7, "incomplete-1"),
    ]
    profit = _profit(source)
    assert profit["denominator"] == {"value": 1, "unit": "orders"}
    assert profit["numerator"]["known_cost"] == 57
    assert profit["numerator"]["value"] == 43
    assert profit["coverage"]["non_order_cost_source_ids"] == ["human-1", "corrected-1"]
    assert profit["coverage"]["non_order_cost_corrections"] == [
        {"id": "corrected-1", "supersedes_cost_id": "incomplete-1"},
    ]


def test_incomplete_non_order_cost_stays_missing_and_blocks_complete_profit_claim():
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(cost_id="missing-1", status="INCOMPLETE")])):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )

    profit = _profit(source)
    assert profit["denominator"]["value"] == 1
    assert profit["numerator"]["known_cost"] is None
    assert profit["numerator"]["value"] is None
    assert profit["coverage"]["complete"] is False
    assert profit["coverage"]["missing_costs"] == {
        "non_order_currency_unknown": 1, "unspecified": 1,
    }
    assert profit["coverage"]["unpriced_non_order_cost_source_ids"] == ["missing-1"]


def test_period_cutoff_preserves_prior_missing_cost_and_paid_cost_lineage():
    """A 2/2 correction cannot make the closed 2/1 view claim completeness."""
    costs = [
        _cost(cost_id="paid-incomplete", order_id="order-1", status="INCOMPLETE"),
        _cost(cost_id="paid-final", order_id="order-1", amount=11,
              supersedes="paid-incomplete"),
        _cost(cost_id="missing-1", status="INCOMPLETE"),
        _cost(cost_id="final-1", amount=7, supersedes="missing-1",
              occurred_at="2026-02-02T00:00:00Z"),
    ]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs)):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", include_kinds=("order",),
        )

    order, = [row for row in source.rows if not isinstance(row, NonOrderCost)]
    assert [(cost.id, cost.supersedes_cost_id) for cost in order.cost_records] == [
        ("paid-incomplete", None), ("paid-final", "paid-incomplete"),
    ]
    first, second = calculate_periods(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)), minimum_sample=1,
    )
    first_profit = _profit_for_period(first)
    assert first_profit["denominator"] == {"value": 1, "unit": "orders"}
    assert first_profit["numerator"]["known_cost"] == 11
    assert first_profit["coverage"]["complete"] is False
    assert first_profit["coverage"]["missing_costs"] == {"non_order_currency_unknown": 1}
    assert first_profit["coverage"]["order_cost_source_ids"] == ["paid-final"]
    assert first_profit["coverage"]["order_cost_corrections"] == [
        {"id": "paid-final", "supersedes_cost_id": "paid-incomplete"},
    ]

    second_profit = _profit_for_period(second)
    assert second_profit["denominator"] == {"value": 0, "unit": "orders"}
    assert second_profit["numerator"]["known_cost"] == 7
    assert second_profit["coverage"]["non_order_cost_source_ids"] == ["final-1"]


def test_pure_non_order_estimate_keeps_currency_scale_and_never_creates_order():
    costs = [
        _cost(cost_id="actual-twd", amount=7),
        _cost(cost_id="estimate-usd", status="ESTIMATED", amount=3,
              currency="USD", scale="usd-v2"),
    ]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs, include_order=False)):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    results = calculate_observations(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        start=date(2026, 2, 1), end=date(2026, 2, 2), minimum_sample=1,
    )
    profit = {item["numerator"]["currency"]: item for item in results
              if item["metric_key"] == "known_cost_contribution"}
    assert profit["TWD"]["denominator"] == {"value": 0, "unit": "orders"}
    assert profit["TWD"]["numerator"]["known_cost"] == 7
    assert profit["USD"]["numerator"]["estimated_cost"] == 3
    assert profit["USD"]["numerator"]["currency_scale_ref"] == "usd-v2"
    assert profit["USD"]["coverage"]["partial"] is True


def _profit_for_period(period):
    return next(item for item in period if item["metric_key"] == "known_cost_contribution"
                and item["numerator"]["currency"] == "TWD")
