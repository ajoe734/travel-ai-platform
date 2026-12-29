"""Unit tests for source snapshot builders and workflow validation guards."""
from dataclasses import replace
from unittest.mock import MagicMock, Mock, patch

import pytest

from services.insights import InsightError, InsightService
from services.insights.sources import (
    _build_order_rows, build_store_sources,
    summarize_customer_breakdown,
    summarize_operations_breakdown,
)
from services.insights.improvement_metrics import Order, Source, calculate_observations, calculate_periods
from datetime import date


def _mock_order_data():
    return {
        "orders": [
            {"id": "ord-1", "case_id": "c1", "status": "CONFIRMED", "created_at": "2026-01-01T10:00:00Z"},
            {"id": "ord-2", "case_id": "c2", "status": "PENDING", "created_at": "2026-01-01T11:00:00Z"},
        ],
        "payments": [
            {"id": "p1", "order_id": "ord-1", "currency": "TWD", "currency_scale_ref": "twd-v1",
             "captured_amount_minor_units": 1200, "created_at": "2026-01-01T10:05:00Z"},
        ],
        "refunds": [
            {"id": "r1", "order_id": "ord-1", "amount_minor_units": 200,
             "currency": "TWD", "currency_scale_ref": "twd-v1", "updated_at": "2026-01-01T12:00:00Z"},
        ],
        "attributions": [
            {"order_id": "ord-1", "attribution_kind": "CHANNEL_CUSTOMER", "source_channel": "ota"},
        ],
        "settlements": [
            {"id": "s1", "order_id": "ord-1", "entry_kind": "CHANNEL_COMMISSION",
             "amount_minor_units": 100, "currency": "TWD", "currency_scale_ref": "twd-v1",
             "reversal_of": None, "occurred_at": "2026-01-01T10:05:00Z"},
            {"id": "s2", "order_id": "ord-1", "entry_kind": "CHANNEL_COMMISSION",
             "amount_minor_units": -20, "currency": "TWD", "currency_scale_ref": "twd-v1",
             "reversal_of": "s1", "occurred_at": "2026-01-01T12:00:00Z"},
        ],
        "costs": [
            {"id": "k1", "case_id": "c1", "order_id": "ord-1", "cost_kind": "MODEL",
             "cost_status": "INCOMPLETE", "manual_remediation": False,
             "amount_minor_units": None, "currency": None, "currency_scale_ref": None,
             "occurred_at": "2026-01-01T10:10:00Z"},
            {"id": "k2", "case_id": "c1", "order_id": "ord-1", "cost_kind": "VOICE",
             "cost_status": "ACTUAL", "manual_remediation": False,
             "amount_minor_units": 5, "currency": "USD", "currency_scale_ref": "usd-v1",
             "occurred_at": "2026-01-01T10:15:00Z"},
        ],
    }


def _mock_work_rows():
    return [
        {"id": "w-auto", "case_id": "c1", "work_type": "BOOKING", "status": "COMPLETED",
         "principal": {"actor_kind": "AI_AGENT"}, "completion_record": {"completed_at": "2026-01-01T10:05:00Z"},
         "created_at": "2026-01-01T10:00:00Z", "has_verified_evidence": True,
         "has_human_ownership": False, "has_escalation": False, "has_human_cost": False,
         "has_manual_publication": False,
         "timing_payload": {"ai_processing_minutes": 2, "external_wait_minutes": 30, "released_minutes": 15}},
        {"id": "w-rescued", "case_id": "c2", "work_type": "REFUND", "status": "COMPLETED",
         "principal": {"actor_kind": "AI_AGENT"}, "completion_record": {"completed_at": "2026-01-01T11:05:00Z"},
         "created_at": "2026-01-01T11:00:00Z", "has_verified_evidence": True,
         "has_human_ownership": True, "has_escalation": True, "has_human_cost": True,
         "has_manual_publication": False,
         "timing_payload": {"human_handling_minutes": 10}},
        {"id": "w-draft", "case_id": "c3", "work_type": "IMPROVEMENT", "status": "DRAFT",
         "principal": {"actor_kind": "AI_AGENT"}, "completion_record": None,
         "created_at": "2026-01-01T12:00:00Z", "has_verified_evidence": False,
         "has_human_ownership": False, "has_escalation": False, "has_human_cost": False,
         "has_manual_publication": False, "timing_payload": None},
    ]


def _mock_case_rows():
    return [
        {"id": "c1", "case_type": "BOOKING", "status": "ARCHIVED", "next_step": {"topic": "pickup"},
         "created_at": "2026-01-01T10:00:00Z", "complaints": [], "has_verified_completed_work": True},
        {"id": "c2", "case_type": "COMPLAINT", "status": "OPEN", "next_step": {"topic": "refund"},
         "created_at": "2026-01-01T11:00:00Z",
         "complaints": [{"id": "cp1", "status": "REOPENED", "resolution": None}],
         "has_verified_completed_work": True},
        {"id": "c3", "case_type": "INQUIRY", "status": "OPEN", "next_step": {"topic": "pickup"},
         "created_at": "2026-01-01T12:00:00Z", "complaints": [], "has_verified_completed_work": False},
    ]


def test_build_store_sources_and_breakdowns():
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=_mock_order_data()), \
         patch("services.insights.sources.repo.read_improvement_work_rows", return_value=_mock_work_rows()), \
         patch("services.insights.sources.repo.read_improvement_case_rows", return_value=_mock_case_rows()):
        sources = build_store_sources(
            None, tenant_id="t", store_id="t", timezone="Asia/Taipei",
            as_of="2026-01-02T00:00:00Z", version="snap-1",
            required_cost_kinds=("fulfillment",),
        )
    by_kind = {s.kind: s for s in sources}
    order, = by_kind["order"].rows
    assert order.verified_order_id == "ord-1"
    assert order.revenue == 1200 and order.refund == 200
    assert order.costs == {
        "commission": 80,
    }
    assert order.missing_costs == ("fulfillment", "model", "voice_currency_mismatch")

    ops = summarize_operations_breakdown(_mock_work_rows())
    assert ops["eligible_count"] == 2
    assert ops["excluded_draft_count"] == 1
    assert ops["automated_verified_count"] == 1
    assert ops["manual_recovery_excluded_count"] == 1
    assert ops["timings"] == {
        "ai_processing_minutes": 2,
        "external_wait_minutes": 30,
        "human_handling_minutes": 10,
        "released_capacity_minutes": 15,
    }
    assert ops["capacity_note"] == "released_capacity_minutes_is_not_cash_savings"

    cust = summarize_customer_breakdown(_mock_case_rows())
    assert cust["case_denominator"] == 3
    assert cust["known_resolution_denominator"] == 2
    assert cust["resolved_count"] == 1
    assert cust["unresolved_count"] == 1  # reopened complaint stays unresolved
    assert cust["unknown_outcome_count"] == 1  # silent case stays unknown
    assert cust["topic_counts"] == {"pickup": 2, "refund": 1}


def test_order_cost_status_keeps_actual_components_and_marks_incomplete_or_estimated_gaps():
    data = _mock_order_data()
    data["payments"][0]["captured_amount_minor_units"] = 100
    data["refunds"] = []
    data["attributions"] = []
    data["settlements"] = []
    incomplete = {"id": "k-incomplete", "case_id": "c1", "order_id": "ord-1", "cost_kind": "MODEL",
                  "cost_status": "INCOMPLETE", "manual_remediation": False, "amount_minor_units": None,
                  "currency": None, "currency_scale_ref": None, "occurred_at": "2026-01-01T10:10:00Z"}
    actual = {**incomplete, "id": "k-actual", "cost_status": "ACTUAL", "amount_minor_units": 20,
              "currency": "TWD", "currency_scale_ref": "twd-v1"}

    def profit(cost_rows):
        order, = _build_order_rows({**data, "costs": cost_rows}, date_basis="order", required_cost_kinds=())
        source = Source("t", "t", "billing", "v1", "2026-01-02T00:00:00Z", "UTC", "order", (order,))
        return next(item for item in calculate_observations(
            [source], tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 1),
            end=date(2026, 1, 2), minimum_sample=1,
        ) if item["metric_key"] == "known_cost_contribution")

    partial = profit([actual, incomplete])
    assert partial["numerator"]["known_cost"] == 20
    assert partial["numerator"]["value"] == 80
    assert partial["coverage"]["missing_costs"] == {"model": 1}
    assert partial["coverage"]["complete"] is False

    estimated = profit([{**actual, "cost_status": "ESTIMATED"}])
    assert estimated["numerator"]["known_cost"] is None
    assert estimated["numerator"]["estimated_cost"] == 20
    assert estimated["numerator"]["value"] is None
    assert estimated["coverage"]["complete"] is False

    finalized = profit([actual])
    assert finalized["numerator"]["known_cost"] == 20
    assert finalized["numerator"]["value"] == 80
    assert finalized["coverage"]["complete"] is True

    foreign = profit([actual, {**actual, "id": "k-usd", "amount_minor_units": 20,
                               "currency": "USD", "currency_scale_ref": "usd-v1"}])
    assert foreign["numerator"]["known_cost"] == 20
    assert foreign["coverage"]["missing_costs"] == {"model_currency_mismatch": 1}


def test_deduplicated_snapshots_keep_independent_estimate_unless_formally_superseded():
    """An ACTUAL MODEL cost does not silently settle a different estimate."""
    data = _mock_order_data()
    data["orders"][0]["created_at"] = "2026-01-01T10:00:00Z"
    data["payments"][0]["captured_amount_minor_units"] = 100
    data["payments"][0]["created_at"] = "2026-01-02T10:00:00Z"
    data["refunds"] = []
    data["attributions"] = []
    data["settlements"] = []
    actual = {"id": "actual", "case_id": "c1", "order_id": "ord-1", "cost_kind": "MODEL",
              "cost_status": "ACTUAL", "manual_remediation": False, "amount_minor_units": 20,
              "currency": "TWD", "currency_scale_ref": "twd-v1", "occurred_at": "2026-01-02T10:01:00Z"}
    estimate = {**actual, "id": "estimate", "cost_status": "ESTIMATED", "amount_minor_units": 7}
    data["costs"] = [actual, estimate]

    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=data):
        billing, = build_store_sources(
            None, tenant_id="t", store_id="t", timezone="UTC", version="v1",
            as_of="2026-01-03T00:00:00Z", include_kinds=("order",), date_basis="payment",
        )
    pms = replace(billing, ref="pms", rows=(replace(billing.rows[0], costs={}, estimated_costs={}),))

    for sources in ((billing, pms), (pms, billing)):
        profit = next(item for item in calculate_observations(
            sources, tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 2),
            end=date(2026, 1, 3), minimum_sample=1,
        ) if item["metric_key"] == "known_cost_contribution")
        assert profit["denominator"]["value"] == 1
        assert profit["numerator"] == {
            "value": 80, "known_cost": 20, "estimated_cost": 7,
            "currency": "TWD", "currency_scale_ref": "twd-v1", "unit": "minor",
        }
        assert profit["coverage"]["complete"] is False
        assert profit["coverage"]["date_basis"] == "payment"

    # Only the formal pointer removes an incomplete predecessor; unrelated
    # same-kind entries above deliberately remain independent.
    finalized = {**actual, "id": "final", "supersedes_cost_id": "incomplete"}
    incomplete = {**actual, "id": "incomplete", "cost_status": "INCOMPLETE",
                  "amount_minor_units": None, "currency": None, "currency_scale_ref": None}
    order, = _build_order_rows({**data, "costs": [incomplete, finalized]},
                               date_basis="payment", required_cost_kinds=())
    assert order.costs == {"model": 20}
    assert order.missing_costs == ()


def test_payment_date_basis_drives_cross_day_revenue_and_profit_coverage():
    data = _mock_order_data()
    data["orders"][0]["created_at"] = "2026-01-01T10:00:00Z"
    data["payments"][0]["captured_amount_minor_units"] = 100
    data["payments"][0]["created_at"] = "2026-01-02T10:00:00Z"
    data["refunds"] = []
    data["attributions"] = []
    data["settlements"] = []
    data["costs"] = []
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=data):
        source, = build_store_sources(
            None, tenant_id="t", store_id="t", timezone="UTC", version="v1",
            as_of="2026-01-03T00:00:00Z", include_kinds=("order",), date_basis="payment",
        )
    first_period, payment_period = calculate_periods(
        (source,), tenant_id="t", store_id="t", case_id="c",
        boundaries=(date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)), minimum_sample=1,
    )
    observations = [*first_period, *payment_period]
    for item in observations:
        assert item["coverage"]["date_basis"] == "payment"
    for metric_key in ("refund_adjusted_revenue", "known_cost_contribution"):
        first, payment_day = [item for item in observations if item["metric_key"] == metric_key]
        assert first["period_start"] == "2026-01-01T00:00:00+00:00"
        assert first["numerator"]["value"] is None
        assert payment_day["period_start"] == "2026-01-02T00:00:00+00:00"
        assert payment_day["numerator"]["value"] == (100 if metric_key == "refund_adjusted_revenue" else None)


def test_payment_basis_splits_captures_without_early_amount_or_unfounded_cost_refund_allocation():
    """Payment periods use formal captures; order totals retain the order view."""
    data = _mock_order_data()
    data["payments"] = [
        {**data["payments"][0], "id": "p1", "captured_amount_minor_units": 40,
         "created_at": "2026-01-01T10:05:00Z"},
        {**data["payments"][0], "id": "p2", "captured_amount_minor_units": 60,
         "created_at": "2026-01-02T10:05:00Z"},
    ]
    data["refunds"] = []
    data["attributions"] = []
    data["settlements"] = []
    data["costs"] = []
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=data):
        payment_source, = build_store_sources(
            None, tenant_id="t", store_id="t", timezone="UTC", version="v1",
            as_of="2026-01-03T00:00:00Z", include_kinds=("order",), date_basis="payment",
        )
        order_source, = build_store_sources(
            None, tenant_id="t", store_id="t", timezone="UTC", version="v1",
            as_of="2026-01-03T00:00:00Z", include_kinds=("order",), date_basis="order",
        )
    assert [(row.id, row.revenue, row.allocation_id) for row in payment_source.rows] == [
        ("p1", 40, "p1"), ("p2", 60, "p2"),
    ]
    assert [(row.id, row.revenue) for row in order_source.rows] == [("ord-1", 100)]

    periods = calculate_periods(
        (payment_source,), tenant_id="t", store_id="t", case_id="c",
        boundaries=(date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)), minimum_sample=1,
    )
    revenue = [[item for item in period if item["metric_key"] == "refund_adjusted_revenue"][0]
               for period in periods]
    assert [item["numerator"]["value"] for item in revenue] == [40, 60]
    assert [item["denominator"]["value"] for item in revenue] == [1, 1]
    assert all(item["coverage"]["complete"] for item in revenue)

    # The same formal allocation copied by PMS deduplicates across periods.
    pms = replace(payment_source, ref="pms", rows=payment_source.rows)
    total = calculate_observations(
        (payment_source, pms), tenant_id="t", store_id="t", case_id="c",
        start=date(2026, 1, 1), end=date(2026, 1, 3), minimum_sample=1,
    )
    total_revenue = next(item for item in total if item["metric_key"] == "refund_adjusted_revenue")
    assert total_revenue["numerator"]["value"] == 100
    assert total_revenue["denominator"]["value"] == 1

    same_day = replace(payment_source, rows=(
        payment_source.rows[0], replace(payment_source.rows[1], at="2026-01-01T11:05:00Z"),
    ))
    same_day_revenue = next(item for item in calculate_observations(
        (same_day,), tenant_id="t", store_id="t", case_id="c",
        start=date(2026, 1, 1), end=date(2026, 1, 2), minimum_sample=1,
    ) if item["metric_key"] == "refund_adjusted_revenue")
    assert (same_day_revenue["numerator"]["value"], same_day_revenue["denominator"]["value"]) == (100, 1)

    # Refunds lacking a formal payment link and order-scoped costs are gaps,
    # never repeated on both days or assigned to the first capture.
    data["refunds"] = [{"id": "r1", "order_id": "ord-1", "amount_minor_units": 10,
                        "currency": "TWD", "currency_scale_ref": "twd-v1",
                        "updated_at": "2026-01-02T11:00:00Z"}]
    data["costs"] = [{"id": "cost", "order_id": "ord-1", "cost_kind": "MODEL",
                      "cost_status": "ACTUAL", "amount_minor_units": 20,
                      "currency": "TWD", "currency_scale_ref": "twd-v1"}]
    split = _build_order_rows(data, date_basis="payment", required_cost_kinds=())
    assert all(row.refund == 0 and row.missing_refund_allocation is True for row in split)
    assert all(row.costs == {} and row.missing_costs == ("payment_cost_allocation",) for row in split)
    uncertain_refunds = calculate_periods(
        (replace(payment_source, rows=split),), tenant_id="t", store_id="t", case_id="c",
        boundaries=(date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)), minimum_sample=1,
    )
    uncertain_revenue = [next(item for item in period if item["metric_key"] == "refund_adjusted_revenue")
                         for period in uncertain_refunds]
    assert all(item["numerator"]["value"] is None and item["coverage"]["partial"]
               for item in uncertain_revenue)


def test_payment_allocations_reconcile_whole_order_and_subset_pms_snapshots():
    """A PMS whole-order or single-slice replica cannot become another order."""
    data = _mock_order_data()
    data["payments"] = [
        {**data["payments"][0], "id": "p1", "captured_amount_minor_units": 40,
         "created_at": "2026-01-01T10:05:00Z"},
        {**data["payments"][0], "id": "p2", "captured_amount_minor_units": 60,
         "created_at": "2026-01-01T11:05:00Z"},
    ]
    data["refunds"] = []
    data["attributions"] = []
    data["settlements"] = []
    data["costs"] = []
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=data):
        platform, = build_store_sources(
            None, tenant_id="t", store_id="t", timezone="UTC", version="v1",
            as_of="2026-01-03T00:00:00Z", include_kinds=("order",), date_basis="payment",
        )

    aggregate = replace(platform.rows[0], id="pms-order", revenue=100, allocation_id=None)
    subset = replace(platform.rows[0], id="pms-p1", allocation_id=None)
    for pms_rows in ((aggregate,), (subset,)):
        pms = replace(platform, ref="pms", rows=pms_rows)
        for sources in ((platform, pms), (pms, platform)):
            revenue = next(item for item in calculate_observations(
                sources, tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 1),
                end=date(2026, 1, 2), minimum_sample=2,
            ) if item["metric_key"] == "refund_adjusted_revenue")
            assert revenue["numerator"]["value"] == 100
            assert revenue["denominator"]["value"] == 1
            assert revenue["coverage"]["insufficient_sample"] is True
            assert revenue["coverage"]["complete"] is True

    # A whole-order view that cannot be matched to all slices or one
    # same-time slice is not added; the formal allocations stay usable and
    # the conflict remains visible to the merchant.
    conflict = replace(aggregate, revenue=99)
    revenue = next(item for item in calculate_observations(
        (platform, replace(platform, ref="pms", rows=(conflict,))), tenant_id="t", store_id="t",
        case_id="c", start=date(2026, 1, 1), end=date(2026, 1, 2), minimum_sample=1,
    ) if item["metric_key"] == "refund_adjusted_revenue")
    assert revenue["numerator"]["value"] == 100
    assert revenue["denominator"]["value"] == 1
    assert revenue["coverage"]["unreconciled_order_snapshots"] == 2
    assert revenue["coverage"]["partial"] is True

    # A PMS refund or cost without a formal payment allocation is likewise a
    # gap, not a reason to repeat it on every capture or treat it as zero.
    unresolved_financials = replace(aggregate, refund=10, costs={"model": 20},
                                    missing_costs=())
    results = calculate_observations(
        (platform, replace(platform, ref="pms", rows=(unresolved_financials,))),
        tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 1),
        end=date(2026, 1, 2), minimum_sample=1,
    )
    revenue = next(item for item in results if item["metric_key"] == "refund_adjusted_revenue")
    profit = next(item for item in results if item["metric_key"] == "known_cost_contribution")
    assert revenue["numerator"]["value"] == 100
    assert revenue["coverage"]["partial"] is True
    assert profit["numerator"]["known_cost"] is None
    assert profit["coverage"]["partial"] is True

    # The full-order replica also stays out of the first day when captures
    # cross days; existing refund/cost allocation gaps still remain explicit.
    cross_day = replace(platform, rows=(
        platform.rows[0], replace(platform.rows[1], at="2026-01-02T11:05:00Z"),
    ))
    pms = replace(cross_day, ref="pms", rows=(replace(cross_day.rows[0], id="pms-order",
                                                        revenue=100, allocation_id=None),))
    periods = calculate_periods(
        (cross_day, pms), tenant_id="t", store_id="t", case_id="c",
        boundaries=(date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)), minimum_sample=1,
    )
    assert [next(item for item in period if item["metric_key"] == "refund_adjusted_revenue")
            ["numerator"]["value"] for period in periods] == [40, 60]


def test_payment_reconciliation_precedes_window_and_profit_coverage_is_per_order():
    """A narrow window cannot turn a whole-order replica into a sale."""
    p1 = Order(id="p1", at="2026-01-01T10:00:00Z", currency="TWD",
               currency_scale_ref="twd-v1", revenue=40, refund=0, costs={"model": 5},
               verified_order_id="o", allocation_id="p1")
    p2 = Order(id="p2", at="2026-01-02T11:00:00Z", currency="TWD",
               currency_scale_ref="twd-v1", revenue=60, refund=0, costs={"model": None},
               verified_order_id="o", allocation_id="p2")
    aggregate = Order(id="pms-o", at="2026-01-03T09:00:00Z", currency="TWD",
                      currency_scale_ref="twd-v1", revenue=100, refund=0, costs={},
                      verified_order_id="o")
    source = Source(tenant_id="t", store_id="t", ref="platform", version="v1",
                    updated_at="2026-01-04T00:00:00Z", timezone="UTC", kind="order",
                    date_basis="payment", rows=(p1, p2))
    pms = replace(source, ref="pms", rows=(aggregate,))

    for sources in ((source, pms), (pms, source)):
        periods = calculate_periods(
            sources, tenant_id="t", store_id="t", case_id="c",
            boundaries=(date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3),
                        date(2026, 1, 4)), minimum_sample=1,
        )
        revenue = [next(item for item in period if item["metric_key"] == "refund_adjusted_revenue")
                   for period in periods]
        assert [(item["numerator"]["value"], item["denominator"]["value"])
                for item in revenue] == [(40, 1), (60, 1), (None, 0)]
        narrow = next(item for item in calculate_observations(
            sources, tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 3),
            end=date(2026, 1, 4), minimum_sample=1,
        ) if item["metric_key"] == "refund_adjusted_revenue")
        assert (narrow["numerator"]["value"], narrow["denominator"]["value"],
                narrow["coverage"]["complete"]) == (None, 0, True)

    profit = next(item for item in calculate_observations(
        (source,), tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 1),
        end=date(2026, 1, 3), minimum_sample=1,
    ) if item["metric_key"] == "known_cost_contribution")
    assert profit["numerator"]["value"] == 95
    assert profit["coverage"]["missing_costs"] == {"model": 1}
    assert (profit["coverage"]["covered"], profit["coverage"]["population"],
            profit["coverage"]["partial"]) == (0, 1, True)

    complete = replace(source, rows=(p1, replace(p2, costs={"model": 5})))
    complete_profit = next(item for item in calculate_observations(
        (complete,), tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 1),
        end=date(2026, 1, 3), minimum_sample=1,
    ) if item["metric_key"] == "known_cost_contribution")
    assert (complete_profit["numerator"]["known_cost"], complete_profit["coverage"]["covered"],
            complete_profit["coverage"]["population"], complete_profit["coverage"]["complete"]) == (
                10, 1, 1, True)

    estimated = replace(source, rows=(p1, replace(p2, costs={}, estimated_costs={"model": 5})))
    estimated_profit = next(item for item in calculate_observations(
        (estimated,), tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 1),
        end=date(2026, 1, 3), minimum_sample=1,
    ) if item["metric_key"] == "known_cost_contribution")
    assert (estimated_profit["numerator"]["known_cost"],
            estimated_profit["numerator"]["estimated_cost"],
            estimated_profit["coverage"]["covered"], estimated_profit["coverage"]["partial"]) == (
                5, 5, 0, True)

    independent = replace(complete, rows=(*complete.rows, Order(
        id="independent", at="2026-01-03T10:00:00Z", currency="TWD",
        currency_scale_ref="twd-v1", revenue=30, refund=0, costs={"model": 3},
        verified_order_id="other", allocation_id="p3")))
    independent_revenue = next(item for item in calculate_observations(
        (independent,), tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 1),
        end=date(2026, 1, 4), minimum_sample=1,
    ) if item["metric_key"] == "refund_adjusted_revenue")
    assert (independent_revenue["numerator"]["value"], independent_revenue["denominator"]["value"]) == (
        130, 2)


def test_early_pms_aggregate_uses_later_payment_snapshot_only_for_reconciliation():
    """A narrow payment day cannot count an early aggregate before its slices."""
    aggregate = Order(id="pms-o", at="2026-01-01T10:00:00Z", currency="TWD",
                      currency_scale_ref="twd-v1", revenue=100, refund=0, costs={},
                      verified_order_id="o")
    p1 = Order(id="p1", at="2026-01-02T10:00:00Z", currency="TWD",
               currency_scale_ref="twd-v1", revenue=40, refund=0, costs={},
               verified_order_id="o", allocation_id="p1")
    p2 = Order(id="p2", at="2026-01-03T10:00:00Z", currency="TWD",
               currency_scale_ref="twd-v1", revenue=60, refund=0, costs={},
               verified_order_id="o", allocation_id="p2")
    independent = Order(id="independent", at="2026-01-03T11:00:00Z", currency="TWD",
                        currency_scale_ref="twd-v1", revenue=30, refund=0, costs={},
                        verified_order_id="independent", allocation_id="p3")
    platform = Source("t", "t", "platform", "v1", "2026-01-04T00:00:00Z", "UTC", "order",
                      rows=(p1, p2), date_basis="payment")
    pms = replace(platform, ref="pms", rows=(aggregate,))

    def revenue(sources, boundaries):
        return [next(item for item in period if item["metric_key"] == "refund_adjusted_revenue")
                for period in calculate_periods(
                    sources, tenant_id="t", store_id="t", case_id="c", boundaries=boundaries,
                    minimum_sample=1,
                )]

    for sources in ((platform, pms), (pms, platform)):
        # Separate daily requests must agree with the same days in one broad
        # request.  The later payment records identify the PMS row as a
        # replica, but are not themselves included in the earlier day.
        daily = [revenue(sources, (date(2026, 1, day), date(2026, 1, day + 1)))[0]
                 for day in (1, 2, 3)]
        broad = revenue(sources, (date(2026, 1, 1), date(2026, 1, 2),
                                  date(2026, 1, 3), date(2026, 1, 4)))
        assert [(item["numerator"]["value"], item["denominator"]["value"],
                 item["coverage"]["complete"]) for item in daily] == [
                     (None, 0, True), (40, 1, True), (60, 1, True)]
        assert [(item["numerator"]["value"], item["denominator"]["value"],
                 item["coverage"]["complete"]) for item in broad] == [
                     (None, 0, True), (40, 1, True), (60, 1, True)]

    # A whole-order snapshot can be a replica by amount while still reporting
    # an unallocated refund or an unresolved reconciliation.  Every narrow
    # payment-day request must retain that fact after it uses the aggregate as
    # reconciliation context, just as a broad request does.
    for gap_field, coverage_key, refund_value in (
            ("missing_refund_allocation", "missing_refund_allocations", None),
            ("unreconciled_order_snapshot", "unreconciled_order_snapshots", "amount"),
    ):
        flagged_pms = replace(pms, rows=(replace(aggregate, **{gap_field: True}),))
        for sources in ((platform, flagged_pms), (flagged_pms, platform)):
            daily = [
                calculate_periods(
                    sources, tenant_id="t", store_id="t", case_id="c",
                    boundaries=(date(2026, 1, day), date(2026, 1, day + 1)),
                    minimum_sample=1,
                )[0]
                for day in (2, 3)
            ]
            broad = calculate_periods(
                sources, tenant_id="t", store_id="t", case_id="c",
                boundaries=(date(2026, 1, 1), date(2026, 1, 2),
                            date(2026, 1, 3), date(2026, 1, 4)), minimum_sample=1,
            )[1:]
            for narrow_period, broad_period, amount in zip(daily, broad, (40, 60)):
                for metric_key, expected_value in (
                    ("refund_adjusted_revenue",
                     amount if refund_value == "amount" else refund_value),
                    ("known_cost_contribution", None),
                ):
                    narrow = next(item for item in narrow_period if item["metric_key"] == metric_key)
                    wide = next(item for item in broad_period if item["metric_key"] == metric_key)
                    assert [(item["numerator"]["value"], item["denominator"]["value"],
                             item["coverage"]["complete"], item["coverage"][coverage_key])
                            for item in (narrow, wide)] == [
                                (expected_value, 1, False, 1),
                                (expected_value, 1, False, 1)]

    # A genuine, unrelated order in the later window remains measurable and
    # does not make the early PMS aggregate reappear.
    with_independent = replace(platform, rows=(*platform.rows, independent))
    for sources in ((with_independent, pms), (pms, with_independent)):
        daily = [revenue(sources, (date(2026, 1, day), date(2026, 1, day + 1)))[0]
                 for day in (1, 2, 3)]
        broad = revenue(sources, (date(2026, 1, 1), date(2026, 1, 2),
                                  date(2026, 1, 3), date(2026, 1, 4)))
        assert [(item["numerator"]["value"], item["denominator"]["value"],
                 item["coverage"]["complete"]) for item in daily] == [
                     (None, 0, True), (40, 1, True), (90, 2, True)]
        assert [(item["numerator"]["value"], item["denominator"]["value"],
                 item["coverage"]["complete"]) for item in broad] == [
                     (None, 0, True), (40, 1, True), (90, 2, True)]


def test_refund_and_snapshot_gaps_survive_dedupe_in_both_source_orders():
    """Replica reconciliation never turns refund/snapshot uncertainty into completeness."""
    p1 = Order(id="p1", at="2026-01-01T10:00:00Z", currency="TWD",
               currency_scale_ref="twd-v1", revenue=40, refund=0, costs={"model": 5},
               verified_order_id="o", allocation_id="p1")
    p2 = Order(id="p2", at="2026-01-01T11:00:00Z", currency="TWD",
               currency_scale_ref="twd-v1", revenue=60, refund=0, costs={"model": 5},
               verified_order_id="o", allocation_id="p2")
    platform = Source(tenant_id="t", store_id="t", ref="platform", version="v1",
                      updated_at="2026-01-04T00:00:00Z", timezone="UTC", kind="order",
                      date_basis="payment", rows=(p1, p2))

    def metrics(sources):
        return {item["metric_key"]: item for item in calculate_observations(
            sources, tenant_id="t", store_id="t", case_id="c", start=date(2026, 1, 1),
            end=date(2026, 1, 2), minimum_sample=1,
        )}

    # A direct allocation gap leaves known actual cost visible but makes both
    # adjusted revenue and post-known-cost contribution unknown.
    direct = metrics((replace(platform, rows=(replace(p1, missing_refund_allocation=True),)),))
    assert direct["refund_adjusted_revenue"]["numerator"]["value"] is None
    assert (direct["known_cost_contribution"]["numerator"]["value"],
            direct["known_cost_contribution"]["numerator"]["known_cost"],
            direct["known_cost_contribution"]["coverage"]["missing_refund_allocations"],
            direct["known_cost_contribution"]["coverage"]["partial"]) == (None, 5, 1, True)

    # A whole-order replica must stay out of the amount/count, while its
    # unallocated refund remains a gap on the authoritative payment slices.
    aggregate = replace(p1, id="pms-o", revenue=100, allocation_id=None, costs={},
                        missing_refund_allocation=True)
    combined = metrics((platform, replace(platform, ref="pms", rows=(aggregate,))))
    assert combined["refund_adjusted_revenue"]["numerator"]["value"] is None
    assert (combined["refund_adjusted_revenue"]["denominator"]["value"],
            combined["known_cost_contribution"]["numerator"]["known_cost"],
            combined["known_cost_contribution"]["coverage"]["partial"]) == (1, 10, True)

    # Even an amount-matching whole-order or single-slice replica can state
    # that reconciliation is unresolved.  It does not add another sale, but
    # it makes both financial axes partial.  A clean matching replica remains
    # complete so this does not turn normal cross-channel dedupe into a gap.
    clean = metrics((platform, replace(platform, ref="pms", rows=(replace(
        aggregate, missing_refund_allocation=False),))))
    assert (clean["refund_adjusted_revenue"]["numerator"]["value"],
            clean["refund_adjusted_revenue"]["denominator"]["value"],
            clean["known_cost_contribution"]["numerator"]["value"],
            clean["refund_adjusted_revenue"]["coverage"]["complete"],
            clean["known_cost_contribution"]["coverage"]["complete"]) == (100, 1, 90, True, True)
    for replica in (
        replace(aggregate, missing_refund_allocation=False, unreconciled_order_snapshot=True),
        replace(p1, id="pms-p1", allocation_id=None, costs={},
                unreconciled_order_snapshot=True),
    ):
        flagged_replica = metrics((platform, replace(platform, ref="pms", rows=(replica,))))
        assert (flagged_replica["refund_adjusted_revenue"]["numerator"]["value"],
                flagged_replica["refund_adjusted_revenue"]["denominator"]["value"],
                flagged_replica["known_cost_contribution"]["numerator"]["value"],
                flagged_replica["known_cost_contribution"]["coverage"]["partial"]) == (100, 1, 90, True)
        assert all(item["coverage"]["unreconciled_order_snapshots"] == 2
                   and item["coverage"]["complete"] is False
                   for item in flagged_replica.values())

    # Same-allocation replicas retain their explicit reconciliation flag no
    # matter whether that source sorts before or after the formal source.
    for ref in ("aaa", "zzz"):
        flagged = replace(platform, ref=ref, rows=(replace(
            p1, unreconciled_order_snapshot=True),))
        for item in metrics((platform, flagged)).values():
            assert item["coverage"]["unreconciled_order_snapshots"] == 1
            assert item["coverage"]["partial"] is True

    # An unlinked local row must never share the formal allocation key space.
    # This catches the accidental collision between local ("o", "p1") and
    # formal verified_order_id="o", allocation_id="p1".
    unlinked = replace(p1, verified_order_id=None, allocation_id=None)
    for ref in ("o", "other"):
        local = metrics((platform, replace(platform, ref=ref, rows=(unlinked,))))
        assert (local["refund_adjusted_revenue"]["numerator"]["value"],
                local["known_cost_contribution"]["numerator"]["value"],
                local["refund_adjusted_revenue"]["denominator"]["value"],
                local["refund_adjusted_revenue"]["coverage"]["unlinked_orders"]) == (140, 125, 2, 1)

    clean = metrics((platform, replace(platform, ref="pms", rows=(replace(
        p1, id="pms-o", revenue=100, allocation_id=None, costs={}),))))
    assert all(item["coverage"]["complete"] is True for item in clean.values())
    assert all(item["coverage"]["missing_refund_allocations"] == 0 for item in clean.values())
    assert all(item["coverage"]["unreconciled_order_snapshots"] == 0 for item in clean.values())


@pytest.mark.parametrize("commercial", (False, True))
def test_improvement_card_binds_the_revision_after_waiting_and_approval(monkeypatch, commercial):
    from uuid import uuid4

    from services.insights import StoreImprovementAuthority, workflow
    from services.workbench.repository import _work_to_wire
    from services.workbench.schema_validation import validate_work

    db = MagicMock()
    db.execute.return_value.fetchone.return_value = (4,)
    authority = StoreImprovementAuthority()
    recorded_revisions = []
    orig_register = authority.register_payload

    def spy_register(tenant_id, work_id, root_business_key, payload):
        recorded_revisions.append(payload["work_revision"])
        return orig_register(tenant_id, work_id, root_business_key, payload)

    monkeypatch.setattr(authority, "register_payload", spy_register)
    auth = Mock()
    auth.try_issue_policy_covered_authorization.return_value = None
    store, case, decision = str(uuid4()), str(uuid4()), str(uuid4())
    auth.create_decision.return_value = (dict(id=decision, revision=1), "nonce")
    monkeypatch.setattr(workflow.repo, "lock_launch_idempotency", Mock(return_value=None))
    monkeypatch.setattr(workflow.repo, "record_launch_idempotency", Mock())
    monkeypatch.setattr(workflow.repo, "verify_proposal_evidence_refs", Mock())
    for method in ("create_work_plan", "create_work_context", "append_work_event"):
        monkeypatch.setattr(workflow.work_repository, method, Mock())
    monkeypatch.setattr(workflow.work_repository, "create_work", Mock(return_value=dict(revision=1)))
    monkeypatch.setattr(workflow.work_repository, "update_work_status", Mock(return_value=dict(revision=2)))
    svc = InsightService()
    monkeypatch.setattr(svc, "propose_change", Mock(return_value=dict(id="proposal", revision=1)))
    target = dict(tenant_id=store, id=str(uuid4()))
    expiry = "2027-01-01T00:00:00Z"
    result = svc.launch_improvement_work(
        db, tenant_id=store, case_id=case, business_key="plan", objective="說明上車地點",
        insight_id=None, evidence_refs=[dict(ref="pickup")], hypothesis_refs=[], required_material=[],
        content_diff=dict(description="北門"), cost_impact=dict(estimate="unknown"),
        shared_resource_impact=dict(guide="共同集合"), principal=dict(actor_kind="AI_AGENT", actor_id=str(uuid4())),
        operation="publication.update", purpose="CONTENT_UPDATE", data_purpose="channel_update",
        target_type="SERVICE", target_id=target, target_revision=1, service_or_policy_version="v1",
        manifest_items=[dict(item_id="route", operation="publication.update", purpose="CONTENT_UPDATE",
            resource_ref=target, resource_revision=1, expires_at=expiry)],
        expires_at=expiry, now="2026-12-01T00:00:00Z", customer_impact="提醒集合地點",
        commercial_commitment_change=commercial, authorization_service=auth, authority=authority)
    payload = auth.create_decision.call_args.kwargs["display_payload"]
    assert payload["work_revision"] == result["work"]["revision"] + 1 == 3
    assert payload["owner_revision"] == 4
    assert recorded_revisions == ([3] if commercial else [1, 3])
    assert authority.current(store, payload["work_id"]["id"], "plan") == payload
    created = workflow.work_repository.create_work.call_args.kwargs
    waiting = workflow.work_repository.update_work_status.call_args.kwargs["waiting_decision"]
    wire = _work_to_wire(dict(created, id=created["work_id"], revision=2, status="WAITING_DECISION",
                              waiting_decision=waiting, created_at=expiry, updated_at=expiry))
    validate_work(wire)
    assert wire["completion_conditions"] == [
        {"condition_id": "execution_verified", "description": "各分項具有已驗證的執行證據", "satisfied": False},
    ]
    assert wire["waiting_decision"]["decision_ref"] == {"tenant_id": store, "id": decision}
    assert workflow.work_repository.append_work_event.call_count == 1
    ev_kwargs = workflow.work_repository.append_work_event.call_args.kwargs
    assert ev_kwargs["event_type"] == "improvement.decision_requested"
    assert ev_kwargs["payload"] == {
        "proposal_id": "proposal",
        "decision_id": decision,
        "reason": "COMMERCIAL_COMMITMENT_CHANGE" if commercial else "OUTSIDE_STANDING_POLICY",
        "decision_revision": 1,
        "requested_role": "EMPLOYEE",
        "expires_at": expiry,
        "proposal_revision": 1,
        "missing_material_count": 0,
        "cost_impact": dict(estimate="unknown"),
        "shared_resource_impact": dict(guide="共同集合"),
    }
    assert not result["execution_tasks"] and result["confirmation_nonce"] == "nonce"
    assert auth.try_issue_policy_covered_authorization.call_count == (0 if commercial else 1)


def test_improvement_direct_policy_authorization_keeps_original_revision_and_valid_work_schema(monkeypatch):
    from uuid import uuid4

    from services.authorization import canonical_json
    from services.insights import StoreImprovementAuthority, workflow
    from services.workbench.repository import _work_to_wire
    from services.workbench.schema_validation import validate_work

    db = MagicMock()
    db.execute.return_value.fetchone.return_value = (4,)
    store, case, auth_id, use_id, task_id = (str(uuid4()) for _ in range(5))
    authority = StoreImprovementAuthority()
    recorded_revisions = []
    orig_register = authority.register_payload

    def spy_register(tenant_id, work_id, root_business_key, payload):
        recorded_revisions.append(payload["work_revision"])
        return orig_register(tenant_id, work_id, root_business_key, payload)

    monkeypatch.setattr(authority, "register_payload", spy_register)
    auth = Mock()
    auth.try_issue_policy_covered_authorization.return_value = {
        "id": auth_id,
        "grant_refs": [{"tenant_id": store, "id": str(uuid4())}],
    }
    auth.consume_authorization_use.return_value = {"id": use_id}
    monkeypatch.setattr(workflow.repo, "lock_launch_idempotency", Mock(return_value=None))
    monkeypatch.setattr(workflow.repo, "record_launch_idempotency", Mock())
    monkeypatch.setattr(workflow.repo, "verify_proposal_evidence_refs", Mock())
    for method in ("create_work_plan", "create_work_context", "append_work_event"):
        monkeypatch.setattr(workflow.work_repository, method, Mock())
    monkeypatch.setattr(workflow.work_repository, "create_work", Mock(return_value=dict(revision=1, status="RUNNING")))
    created_task = {"id": task_id, "authorization_use_id": use_id}
    monkeypatch.setattr(workflow.execution_repository, "create_execution_task", Mock(return_value={"id": task_id}))
    monkeypatch.setattr(workflow.execution_repository, "list_tasks_for_work", Mock(return_value=[created_task]))
    svc = InsightService()
    monkeypatch.setattr(svc, "propose_change", Mock(return_value=dict(id="proposal", revision=1)))
    target = dict(tenant_id=store, id=str(uuid4()))
    expiry = "2027-01-01T00:00:00Z"
    result = svc.launch_improvement_work(
        db, tenant_id=store, case_id=case, business_key="plan", objective="說明上車地點",
        insight_id=None, evidence_refs=[dict(ref="pickup")], hypothesis_refs=[], required_material=[],
        content_diff=dict(description="北門"), cost_impact=dict(estimate="unknown"),
        shared_resource_impact=dict(guide="共同集合"), principal=dict(actor_kind="AI_AGENT", actor_id=str(uuid4())),
        operation="publication.update", purpose="CONTENT_UPDATE", data_purpose="channel_update",
        target_type="SERVICE", target_id=target, target_revision=1, service_or_policy_version="v1",
        manifest_items=[dict(item_id="route", operation="publication.update", purpose="CONTENT_UPDATE",
            resource_ref=target, resource_revision=1, expires_at=expiry)],
        expires_at=expiry, now="2026-12-01T00:00:00Z", customer_impact="提醒集合地點",
        commercial_commitment_change=False, authorization_service=auth, authority=authority,
    )
    assert result["mode"] == "POLICY_AUTHORIZED"
    assert result["work"]["revision"] == 1
    assert recorded_revisions == [1]
    task_kwargs = workflow.execution_repository.create_execution_task.call_args.kwargs
    snapshot = task_kwargs["request_snapshot"]
    assert snapshot["work_revision"] == 1
    assert task_kwargs["request_hash"] == canonical_json.payload_hash(snapshot)
    assert authority.current(store, snapshot["work_id"]["id"], "plan") == snapshot
    created = workflow.work_repository.create_work.call_args.kwargs
    wire = _work_to_wire(dict(created, id=created["work_id"], revision=1, status="RUNNING",
                              created_at=expiry, updated_at=expiry))
    validate_work(wire)
    assert "waiting_decision" not in wire
    assert auth.create_decision.call_count == 0
    assert workflow.work_repository.append_work_event.call_args.kwargs["event_type"] == "improvement.policy_authorized"


def test_improvement_missing_material_and_no_auth_service_bind_post_approval_revision(monkeypatch):
    from uuid import uuid4

    from services.authorization import canonical_json
    from services.insights import StoreImprovementAuthority, workflow
    from services.workbench.repository import _work_to_wire
    from services.workbench.schema_validation import validate_work

    store, case, target_uuid = str(uuid4()), str(uuid4()), str(uuid4())
    target = dict(tenant_id=store, id=target_uuid)
    expiry = "2027-01-01T00:00:00Z"

    def _base_kwargs(authority, auth_svc, required_material):
        return dict(
            tenant_id=store, case_id=case, business_key="plan", objective="說明上車地點",
            insight_id=None, evidence_refs=[dict(ref="pickup")], hypothesis_refs=[],
            required_material=required_material,
            content_diff=dict(description="北門"), cost_impact=dict(estimate="unknown"),
            shared_resource_impact=dict(guide="共同集合"),
            principal=dict(actor_kind="AI_AGENT", actor_id=str(uuid4())),
            operation="publication.update", purpose="CONTENT_UPDATE", data_purpose="channel_update",
            target_type="SERVICE", target_id=target, target_revision=1, service_or_policy_version="v1",
            manifest_items=[dict(item_id="route", operation="publication.update", purpose="CONTENT_UPDATE",
                resource_ref=target, resource_revision=1, expires_at=expiry)],
            expires_at=expiry, now="2026-12-01T00:00:00Z", customer_impact="提醒集合地點",
            commercial_commitment_change=False, authorization_service=auth_svc, authority=authority,
        )

    # Case A: missing material skips standing-policy check and registers only revision 3.
    db_a = MagicMock()
    db_a.execute.return_value.fetchone.return_value = (4,)
    authority_a = StoreImprovementAuthority()
    revs_a = []
    orig_reg_a = authority_a.register_payload
    monkeypatch.setattr(
        authority_a, "register_payload",
        lambda t, w, b, p: (revs_a.append(p["work_revision"]), orig_reg_a(t, w, b, p))[1],
    )
    decision_a = str(uuid4())
    auth_a = Mock()
    auth_a.create_decision.return_value = (dict(id=decision_a, revision=1), "nonce-a")
    monkeypatch.setattr(workflow.repo, "lock_launch_idempotency", Mock(return_value=None))
    monkeypatch.setattr(workflow.repo, "record_launch_idempotency", Mock())
    monkeypatch.setattr(workflow.repo, "verify_proposal_evidence_refs", Mock())
    monkeypatch.setattr(workflow.repo, "find_usable_assets", Mock(return_value=[]))
    for method in ("create_work_plan", "create_work_context", "append_work_event"):
        monkeypatch.setattr(workflow.work_repository, method, Mock())
    monkeypatch.setattr(workflow.work_repository, "create_work", Mock(return_value=dict(revision=1)))
    monkeypatch.setattr(workflow.work_repository, "update_work_status", Mock(return_value=dict(revision=2)))
    svc_a = InsightService()
    monkeypatch.setattr(svc_a, "propose_change", Mock(return_value=dict(id="prop-a", revision=1)))
    req_mat = [{"requirement_id": "banner", "purpose": "MARKETING", "channel": "OTA", "language": "zh"}]
    res_a = svc_a.launch_improvement_work(db_a, **_base_kwargs(authority_a, auth_a, req_mat))
    payload_a = auth_a.create_decision.call_args.kwargs["display_payload"]
    assert auth_a.try_issue_policy_covered_authorization.call_count == 0
    assert revs_a == [3]
    assert res_a["mode"] == "REQUIRES_DECISION"
    assert res_a["decision_reason"] == "MISSING_MATERIAL_RIGHTS"
    assert payload_a["work_revision"] == 3
    assert authority_a.current(store, payload_a["work_id"]["id"], "plan") == payload_a
    created_a = workflow.work_repository.create_work.call_args.kwargs
    waiting_a = workflow.work_repository.update_work_status.call_args.kwargs["waiting_decision"]
    validate_work(_work_to_wire(dict(created_a, id=created_a["work_id"], revision=2,
                                     status="WAITING_DECISION", waiting_decision=waiting_a,
                                     created_at=expiry, updated_at=expiry)))
    assert workflow.work_repository.append_work_event.call_args.kwargs["payload"]["missing_material_count"] == 1

    # Case B: authorization_service=None still binds revision 3 and hashes the exact payload.
    db_b = MagicMock()
    db_b.execute.return_value.fetchone.return_value = (4,)
    authority_b = StoreImprovementAuthority()
    revs_b = []
    orig_reg_b = authority_b.register_payload
    monkeypatch.setattr(
        authority_b, "register_payload",
        lambda t, w, b, p: (revs_b.append(p["work_revision"]), orig_reg_b(t, w, b, p))[1],
    )
    captured_decision = {}

    def fake_create_decision_request(conn, **kwargs):
        captured_decision.update(kwargs)

    monkeypatch.setattr(workflow.approval_repository, "create_decision_request", fake_create_decision_request)
    monkeypatch.setattr(
        workflow.approval_repository, "get_decision_request",
        lambda conn, *, tenant_id, decision_id, revision: {
            "id": decision_id, "revision": revision, "display_payload": captured_decision["display_payload"],
        },
    )
    monkeypatch.setattr(workflow.work_repository, "create_work", Mock(return_value=dict(revision=1)))
    monkeypatch.setattr(workflow.work_repository, "update_work_status", Mock(return_value=dict(revision=2)))
    monkeypatch.setattr(workflow.work_repository, "append_work_event", Mock())
    svc_b = InsightService()
    monkeypatch.setattr(svc_b, "propose_change", Mock(return_value=dict(id="prop-b", revision=1)))
    res_b = svc_b.launch_improvement_work(db_b, **_base_kwargs(authority_b, None, []))
    assert res_b["mode"] == "REQUIRES_DECISION"
    assert revs_b == [3]
    payload_b = captured_decision["display_payload"]
    assert payload_b["work_revision"] == 3
    assert captured_decision["payload_hash"] == canonical_json.payload_hash(payload_b)
    assert authority_b.current(store, payload_b["work_id"]["id"], "plan") == payload_b
    created_b = workflow.work_repository.create_work.call_args.kwargs
    waiting_b = workflow.work_repository.update_work_status.call_args.kwargs["waiting_decision"]
    validate_work(_work_to_wire(dict(created_b, id=created_b["work_id"], revision=2,
                                     status="WAITING_DECISION", waiting_decision=waiting_b,
                                     created_at=expiry, updated_at=expiry)))


@pytest.mark.parametrize("bad_revision", (1, 3))
def test_improvement_rejects_unexpected_work_transition_count_and_missing_decision(monkeypatch, bad_revision):
    from uuid import uuid4

    from services.insights import StoreImprovementAuthority, workflow

    store, case, decision = str(uuid4()), str(uuid4()), str(uuid4())
    target = dict(tenant_id=store, id=str(uuid4()))
    expiry = "2027-01-01T00:00:00Z"
    kwargs = dict(
        tenant_id=store, case_id=case, business_key="plan", objective="說明上車地點",
        insight_id=None, evidence_refs=[dict(ref="pickup")], hypothesis_refs=[], required_material=[],
        content_diff=dict(description="北門"), cost_impact=dict(estimate="unknown"),
        shared_resource_impact=dict(guide="共同集合"), principal=dict(actor_kind="AI_AGENT", actor_id=str(uuid4())),
        operation="publication.update", purpose="CONTENT_UPDATE", data_purpose="channel_update",
        target_type="SERVICE", target_id=target, target_revision=1, service_or_policy_version="v1",
        manifest_items=[dict(item_id="route", operation="publication.update", purpose="CONTENT_UPDATE",
            resource_ref=target, resource_revision=1, expires_at=expiry)],
        expires_at=expiry, now="2026-12-01T00:00:00Z", customer_impact="提醒集合地點",
        commercial_commitment_change=True,
    )

    db = MagicMock()
    db.execute.return_value.fetchone.return_value = (4,)
    auth = Mock()
    auth.create_decision.return_value = (dict(id=decision, revision=1), "nonce")
    record_idem = Mock()
    append_event = Mock()
    monkeypatch.setattr(workflow.repo, "lock_launch_idempotency", Mock(return_value=None))
    monkeypatch.setattr(workflow.repo, "record_launch_idempotency", record_idem)
    monkeypatch.setattr(workflow.repo, "verify_proposal_evidence_refs", Mock())
    monkeypatch.setattr(workflow.work_repository, "create_work_plan", Mock())
    monkeypatch.setattr(workflow.work_repository, "create_work_context", Mock())
    monkeypatch.setattr(workflow.work_repository, "append_work_event", append_event)
    monkeypatch.setattr(workflow.work_repository, "create_work", Mock(return_value=dict(revision=1)))
    monkeypatch.setattr(workflow.work_repository, "update_work_status", Mock(return_value=dict(revision=bad_revision)))
    svc = InsightService()
    monkeypatch.setattr(svc, "propose_change", Mock(return_value=dict(id="proposal", revision=1)))
    with pytest.raises(InsightError, match="IMPROVEMENT_WORK_REVISION_MISMATCH"):
        svc.launch_improvement_work(db, authorization_service=auth, authority=StoreImprovementAuthority(), **kwargs)
    assert record_idem.call_count == 0
    assert append_event.call_count == 0

    auth.create_decision.return_value = (None, None)
    update_status = Mock()
    monkeypatch.setattr(workflow.work_repository, "update_work_status", update_status)
    with pytest.raises(InsightError, match="IMPROVEMENT_STATE_MISSING"):
        svc.launch_improvement_work(db, authorization_service=auth, authority=StoreImprovementAuthority(), **kwargs)
    assert update_status.call_count == 0
    assert record_idem.call_count == 0


def test_workflow_validation_guards_fail_before_db_access():
    svc = InsightService()
    with pytest.raises(InsightError, match="CASH_SAVINGS_REQUIRES_EVIDENCE"):
        svc.launch_improvement_work(
            None, tenant_id="t", case_id="c", business_key="bk", objective="obj",
            insight_id=None, evidence_refs=[{"ref": "r"}], hypothesis_refs=[],
            content_diff={"description": "x"},
            cost_impact={"verified_cash_savings_minor_units": 100},
            shared_resource_impact={"guide": "shared"},
            required_material=[], principal={"actor_kind": "AI_AGENT"},
            operation="publication.update", purpose="CONTENT_UPDATE",
            data_purpose="channel_update", target_type="SERVICE",
            target_id={"tenant_id": "t", "id": "svc-1"}, target_revision=1,
            service_or_policy_version="v1",
            manifest_items=[{
                "item_id": "i1", "operation": "publication.update", "purpose": "CONTENT_UPDATE",
                "resource_ref": {"tenant_id": "t", "id": "svc-1"}, "resource_revision": 1,
                "expires_at": "2027-01-01T00:00:00Z",
            }],
            expires_at="2027-01-01T00:00:00Z", now="2026-01-01T00:00:00Z",
            customer_impact="clearer info",
        )

    with pytest.raises(InsightError, match="OBSERVED_FACT_SOURCE_REQUIRED"):
        svc.record_followup_answer(
            None, tenant_id="t", proposal_id="p", expected_revision=1,
            answer_facts=[{"text": "no source"}], analysis_scope={"store": "t"},
        )

    with pytest.raises(InsightError, match="HYPOTHESIS_MUST_NOT_MASQUERADE_AS_FACT"):
        svc.record_followup_answer(
            None, tenant_id="t", proposal_id="p", expected_revision=1,
            answer_facts=[{"source_ref": "insight:1", "value": 1}],
            hypotheses=[{"source_ref": "bad"}],
            analysis_scope={"store": "t"},
        )

    with pytest.raises(InsightError, match="FOLLOWUP_SCOPE_REQUIRED"):
        svc.record_followup_question(
            None, tenant_id="t", proposal_id="p", expected_revision=1,
            question="Where is the missing cost?", analysis_scope={},
        )
