"""Regression coverage for non-order costs in the formal improvement source."""
from datetime import date
from unittest.mock import patch

from services.insights.improvement_metrics import NonOrderCost, calculate_observations
from services.insights.sources import build_store_sources


def _source_data(*, costs):
    return {
        "orders": [{"id": "order-1", "case_id": "case-order", "status": "CONFIRMED",
                    "created_at": "2026-02-01T09:00:00Z"}],
        "payments": [{"id": "payment-1", "order_id": "order-1", "currency": "TWD",
                      "currency_scale_ref": "twd-v1", "captured_amount_minor_units": 100,
                      "created_at": "2026-02-01T09:05:00Z"}],
        "refunds": [], "attributions": [], "settlements": [], "costs": costs,
    }


def _cost(*, cost_id, case_id="case-unconverted", status="ACTUAL", amount=50,
          currency="TWD", scale="twd-v1", supersedes=None):
    if status == "INCOMPLETE":
        amount, currency, scale = None, None, None
    return {
        "id": cost_id, "case_id": case_id, "order_id": None, "cost_kind": "HUMAN",
        "cost_status": status, "outcome": "UNCONVERTED", "manual_remediation": True,
        "amount_minor_units": amount, "currency": currency, "currency_scale_ref": scale,
        "occurred_at": "2026-02-01T10:00:00Z", "supersedes_cost_id": supersedes,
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
