"""Regression coverage for non-order costs in the formal improvement source."""
from dataclasses import replace
from datetime import date
from unittest.mock import patch

import pytest

from services.insights.improvement_metrics import NonOrderCost, calculate_observations, calculate_periods
from services.insights.sources import build_store_sources


def _source_data(*, costs, include_order=True, payment_at="2026-02-01T09:05:00Z",
                 extra_payments=()):
    return {
        "orders": ([{"id": "order-1", "case_id": "case-order", "status": "CONFIRMED",
                     "created_at": "2026-02-01T09:00:00Z"}] if include_order else []),
        "payments": ([{"id": "payment-1", "order_id": "order-1", "currency": "TWD",
                       "currency_scale_ref": "twd-v1", "captured_amount_minor_units": 100,
                       "created_at": payment_at}, *extra_payments] if include_order else []),
        "refunds": [], "attributions": [], "settlements": [], "costs": costs,
    }


def _cost(*, cost_id, case_id="case-unconverted", status="ACTUAL", amount=50,
          currency="TWD", scale="twd-v1", supersedes=None, order_id=None,
          occurred_at="2026-02-01T10:00:00Z", kind="HUMAN"):
    if status == "INCOMPLETE":
        amount, currency, scale = None, None, None
    return {
        "id": cost_id, "case_id": case_id, "order_id": order_id, "cost_kind": kind,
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


@pytest.mark.parametrize("date_basis", ("order", "payment"))
def test_unpaid_or_cancelled_order_cost_is_measured_without_a_sale_until_payment(date_basis):
    """An order id is not evidence of revenue; its recorded human cost remains evidence."""
    human = _cost(cost_id="human-11", case_id="case-order", order_id="order-1", amount=11,
                  occurred_at="2026-02-01T10:00:00Z")
    unpaid = _source_data(costs=[human], payment_at="2026-02-02T09:00:00Z")
    unpaid["payments"] = []
    unpaid["orders"][0]["status"] = "CANCELLED"
    paid = _source_data(costs=[human], payment_at="2026-02-02T09:00:00Z")

    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=unpaid):
        before_payment, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=paid):
        after_payment, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )

    before = _profit(before_payment)
    after = _profit(after_payment)
    assert before["denominator"] == {"value": 0, "unit": "orders"}
    assert before["numerator"]["known_cost"] == 11
    assert before["coverage"]["non_order_cost_source_ids"] == ["human-11"]
    assert before["numerator"]["value"] is None
    assert after["numerator"]["known_cost"] == 11
    assert after["coverage"]["order_cost_source_ids"] == ["human-11"]
    assert after["denominator"]["value"] == (1 if date_basis == "order" else 0)


def test_replica_estimate_stays_partial_beside_an_independent_formal_actual():
    """A same-kind ACTUAL has no authority to erase another source's estimate."""
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=_source_data(
            costs=[_cost(cost_id="actual", order_id="order-1", amount=20, kind="MODEL")])):
        billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    pms = replace(
        billing, ref="aaa",
        rows=(replace(billing.rows[0], cost_records=(), costs={}, estimated_costs={"model": 7}),),
    )
    standalone = _profit(pms)
    assert standalone["numerator"]["estimated_cost"] == 7
    assert standalone["coverage"]["complete"] is False
    for ref in ("aaa", "zzz"):
        profit = next(row for row in calculate_periods(
            (billing, replace(pms, ref=ref)), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", boundaries=(date(2026, 2, 1), date(2026, 2, 2)),
            minimum_sample=1,
        )[0] if row["metric_key"] == "known_cost_contribution"
                 and row["numerator"]["currency"] == "TWD")
        assert profit["denominator"] == {"value": 1, "unit": "orders"}
        assert profit["numerator"]["known_cost"] == 20
        assert profit["numerator"]["estimated_cost"] == 7
        assert profit["coverage"]["estimated_costs"] == {"model": 7}
        assert profit["coverage"]["complete"] is False


@pytest.mark.parametrize("date_basis", ("order", "payment"))
def test_unpaid_and_paid_snapshots_share_one_formal_cost_id(date_basis):
    """Capture visibility must not turn one billing cost into two uses."""
    human = _cost(cost_id="human-11", case_id="case-order", order_id="order-1", amount=11,
                  occurred_at="2026-02-01T10:00:00Z")
    unpaid = _source_data(costs=[human], payment_at="2026-02-02T09:00:00Z")
    unpaid["payments"] = []
    paid = _source_data(costs=[human], payment_at="2026-02-02T09:00:00Z")
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=unpaid):
        before_payment, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=paid):
        after_payment, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )

    for sources, source_ids in (((before_payment,), []), ((after_payment,), ["human-11"])):
        profit = _profit_for_period(calculate_periods(
            sources, tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
        )[0])
        assert profit["numerator"]["known_cost"] == 11
        assert profit["coverage"]["order_cost_source_ids"] == source_ids
    for ref in ("aaa", "zzz"):
        merged = _profit_for_period(calculate_periods(
            (after_payment, replace(before_payment, ref=ref)), tenant_id="tenant-a",
            store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
        )[0])
        assert merged["denominator"] == {
            "value": 1 if date_basis == "order" else 0, "unit": "orders",
        }
        assert merged["numerator"]["value"] == (89 if date_basis == "order" else None)
        assert merged["coverage"]["non_order_cost_source_ids"] == []

    conflicting = replace(before_payment, ref="conflict", rows=tuple(
        replace(row, amount_minor_units=12) if isinstance(row, NonOrderCost) else row
        for row in before_payment.rows))
    with pytest.raises(ValueError, match="conflicting formal cost representation"):
        calculate_observations(
            (after_payment, conflicting), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", start=date(2026, 2, 1), end=date(2026, 2, 2),
            minimum_sample=1,
        )


def test_independent_missing_summary_survives_formal_correction_history():
    """A billing correction cannot erase a separate PMS declared gap by kind."""
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=_source_data(
            costs=[_cost(cost_id="plain-final", order_id="order-1", amount=20, kind="MODEL")])):
        plain_billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    pms_only = replace(plain_billing, ref="pms", rows=(replace(
        plain_billing.rows[0], cost_records=(), costs={}, missing_costs=("model",)),))
    standalone = _profit(pms_only)
    assert standalone["coverage"]["missing_costs"] == {"model": 1}
    assert standalone["coverage"]["complete"] is False
    plain_merged = _profit_for_period(calculate_periods(
        (plain_billing, pms_only), tenant_id="tenant-a", store_id="store-a", case_id="case-order",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
    )[0])
    assert plain_merged["coverage"]["missing_costs"] == {"model": 1}
    assert plain_merged["coverage"]["complete"] is False

    costs = [
        _cost(cost_id="old", order_id="order-1", status="INCOMPLETE", kind="MODEL",
              occurred_at="2026-02-01T09:30:00Z"),
        _cost(cost_id="final", order_id="order-1", amount=20, kind="MODEL",
              supersedes="old", occurred_at="2026-02-01T10:00:00Z"),
    ]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs)):
        billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    pms = replace(billing, ref="aaa", rows=(replace(
        billing.rows[0], cost_records=(), costs={}, missing_costs=("model",)),))
    assert _profit(billing)["coverage"]["complete"] is True
    assert _profit(billing)["coverage"]["covered"] == 1
    for ref in ("aaa", "zzz"):
        profit = _profit_for_period(calculate_periods(
            (billing, replace(pms, ref=ref)), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", boundaries=(date(2026, 2, 1), date(2026, 2, 2)),
            minimum_sample=1,
        )[0])
        assert profit["numerator"]["known_cost"] == 20
        assert profit["coverage"]["missing_costs"] == {"model": 1}
        assert profit["coverage"]["partial"] is True
        assert profit["coverage"]["covered"] == 0


def test_independent_missing_is_not_reclassified_by_another_source_formal_summary():
    """A same-name billing summary cannot turn a PMS gap into a correction."""
    costs = [
        _cost(cost_id="final", order_id="order-1", amount=20, kind="MODEL",
              occurred_at="2026-02-01T10:00:00Z"),
        _cost(cost_id="old", order_id="order-1", status="INCOMPLETE", kind="MODEL",
              occurred_at="2026-02-02T09:30:00Z"),
    ]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs)):
        billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    pms = replace(billing, ref="pms", rows=(replace(
        billing.rows[0], cost_records=(), formal_summary_missing_costs=(), costs={},
        missing_costs=("model",)),))
    assert _profit(billing)["coverage"]["complete"] is True
    for ref in ("pms", "aaa"):
        profit = _profit_for_period(calculate_periods(
            (billing, replace(pms, ref=ref)), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", boundaries=(date(2026, 2, 1), date(2026, 2, 2)),
            minimum_sample=1,
        )[0])
        assert profit["numerator"]["known_cost"] == 20
        assert profit["coverage"]["missing_costs"] == {"model": 1}
        assert profit["coverage"]["covered"] == 0
        assert profit["coverage"]["partial"] is True


def test_old_replica_does_not_clear_independent_missing_after_formal_correction():
    """A pre-correction replica remains formal evidence, never PMS provenance."""
    old = _cost(cost_id="old", order_id="order-1", status="INCOMPLETE", kind="MODEL",
                occurred_at="2026-02-01T09:30:00Z")
    final = _cost(cost_id="final", order_id="order-1", amount=20, kind="MODEL",
                  supersedes="old", occurred_at="2026-02-01T10:00:00Z")
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[old, final])):
        billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[old])):
        replica, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-01T09:45:00Z", version="test-v1", include_kinds=("order",),
        )
    pms = replace(billing, ref="pms", rows=(replace(
        billing.rows[0], cost_records=(), formal_summary_missing_costs=(), costs={},
        missing_costs=("model",)),))
    for ref in ("replica", "aaa"):
        profit = _profit_for_period(calculate_periods(
            (billing, pms, replace(replica, ref=ref)), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", boundaries=(date(2026, 2, 1), date(2026, 2, 2)),
            minimum_sample=1,
        )[0])
        assert profit["numerator"]["known_cost"] == 20
        assert profit["coverage"]["missing_costs"] == {"model": 1}
        assert profit["coverage"]["covered"] == 0
        assert profit["coverage"]["partial"] is True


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


def test_late_converted_cost_moves_to_its_occurrence_period_without_another_order():
    costs = [
        _cost(cost_id="human-missing", order_id="order-1", status="INCOMPLETE"),
        _cost(cost_id="human-final", order_id="order-1", amount=11,
              supersedes="human-missing", occurred_at="2026-02-02T00:00:00Z"),
    ]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs)):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", include_kinds=("order",),
        )

    first, second = calculate_periods(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)), minimum_sample=1,
    )
    first_profit = _profit_for_period(first)
    assert first_profit["denominator"]["value"] == 1
    assert first_profit["coverage"]["missing_costs"] == {"human": 1}
    assert first_profit["coverage"]["partial"] is True
    second_profit = _profit_for_period(second)
    assert second_profit["denominator"]["value"] == 0
    assert second_profit["numerator"]["known_cost"] == 11
    assert second_profit["coverage"]["order_cost_source_ids"] == ["human-final"]
    assert second_profit["coverage"]["order_cost_corrections"] == [
        {"id": "human-final", "supersedes_cost_id": "human-missing"},
    ]
    whole_profit = next(row for row in calculate_observations(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        start=date(2026, 2, 1), end=date(2026, 2, 3), minimum_sample=1,
    ) if row["metric_key"] == "known_cost_contribution"
           and row["numerator"]["currency"] == "TWD")
    assert whole_profit["denominator"]["value"] == 1
    assert whole_profit["numerator"]["known_cost"] == 11


@pytest.mark.parametrize(
    ("ref", "current_cost", "known_cost", "missing", "partial"),
    (
        ("aaa", _cost(cost_id="human-1", order_id="order-1", amount=11,
                       occurred_at="2026-02-02T00:00:00Z"), 11, {}, True),
        ("zzz", _cost(cost_id="human-1", order_id="order-1", amount=11,
                       occurred_at="2026-02-02T00:00:00Z"), 11, {}, True),
        ("aaa", _cost(cost_id="human-missing", order_id="order-1", status="INCOMPLETE",
                       occurred_at="2026-02-02T00:00:00Z"), None, {"human": 1}, True),
        ("zzz", _cost(cost_id="human-missing", order_id="order-1", status="INCOMPLETE",
                       occurred_at="2026-02-02T00:00:00Z"), None, {"human": 1}, True),
    ),
)
def test_required_cost_kind_is_rechecked_at_each_period_cutoff(
        ref, current_cost, known_cost, missing, partial):
    """A cost-only carrier must not inherit the earlier snapshot's gaps."""
    costs = [_cost(cost_id="model-1", order_id="order-1", amount=3, kind="MODEL"), current_cost]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs)):
        late_source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", required_cost_kinds=("human",),
            include_kinds=("order",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs[:1])):
        prior_source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-01T23:59:59Z", version="test-v1", required_cost_kinds=("human",),
            include_kinds=("order",),
        )
    prior_profit = _profit(prior_source)
    first, second = calculate_periods(
        (late_source, replace(prior_source, ref=ref)), tenant_id="tenant-a", store_id="store-a",
        case_id="case-observation",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)), minimum_sample=1,
    )
    first_profit = _profit_for_period(first)
    assert prior_profit["coverage"]["missing_costs"] == {"human": 1}
    assert first_profit["coverage"]["missing_costs"] == {"human": 1}
    assert first_profit["numerator"]["known_cost"] == 3
    assert first_profit["coverage"]["partial"] is True
    second_profit = _profit_for_period(second)
    assert second_profit["denominator"]["value"] == 0
    assert second_profit["numerator"]["known_cost"] == known_cost
    assert second_profit["coverage"]["order_cost_source_ids"] == [current_cost["id"]]
    assert second_profit["coverage"]["missing_costs"] == missing
    assert second_profit["coverage"]["partial"] is partial


def test_order_cost_records_survive_replica_deduplication_in_both_source_orders():
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(cost_id="paid", order_id="order-1", amount=11)])):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    replica_rows = tuple(replace(row, cost_records=(), costs={}) if not isinstance(row, NonOrderCost)
                         else row for row in source.rows)
    for ref in ("aaa", "zzz"):
        profit = _profit_for_period(calculate_periods(
            (source, replace(source, ref=ref, rows=replica_rows)), tenant_id="tenant-a",
            store_id="store-a", case_id="case-observation",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
        )[0])
        assert profit["denominator"]["value"] == 1
        assert profit["numerator"]["known_cost"] == 11
        assert profit["coverage"]["order_cost_source_ids"] == ["paid"]


@pytest.mark.parametrize("status", ("ACTUAL", "ESTIMATED"))
def test_formal_cost_events_resolve_stale_summary_conflicts_before_merging(status):
    """Same-period snapshots aggregate formal IDs before comparing summaries."""
    first = _cost(cost_id="first", order_id="order-1", status=status, amount=3,
                  kind="HUMAN", occurred_at="2026-02-01T10:00:00Z")
    second = _cost(cost_id="second", order_id="order-1", status=status, amount=11,
                   kind="HUMAN", occurred_at="2026-02-01T12:00:00Z")
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[first])):
        prior, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-01T11:00:00Z", version="test-v1", include_kinds=("order",),
            required_cost_kinds=("human",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[first, second])):
        late, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
            required_cost_kinds=("human",),
        )

    for ref in ("aaa", "zzz"):
        profit = _profit_for_period(calculate_periods(
            (late, replace(prior, ref=ref)), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", boundaries=(date(2026, 2, 1), date(2026, 2, 2)),
            minimum_sample=1,
        )[0])
        assert profit["denominator"] == {"value": 1, "unit": "orders"}
        assert profit["numerator"]["known_cost"] == (14 if status == "ACTUAL" else None)
        assert profit["numerator"]["estimated_cost"] == (14 if status == "ESTIMATED" else None)
        assert profit["coverage"]["missing_costs"] == {}
        assert profit["coverage"]["covered"] == (1 if status == "ACTUAL" else 0)
        assert profit["coverage"]["order_cost_source_ids"] == ["first", "second"]


def test_required_cost_kind_is_recomputed_from_merged_formal_events():
    """A prior required gap is not independent after a later HUMAN event appears."""
    first = _cost(cost_id="first", order_id="order-1", amount=3, kind="MODEL",
                  occurred_at="2026-02-01T10:00:00Z")
    second = _cost(cost_id="second", order_id="order-1", amount=11, kind="HUMAN",
                   occurred_at="2026-02-01T12:00:00Z")
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[first])):
        prior, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-01T11:00:00Z", version="test-v1", include_kinds=("order",),
            required_cost_kinds=("human",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[first, second])):
        late, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
            required_cost_kinds=("human",),
        )
    assert _profit(prior)["coverage"]["missing_costs"] == {"human": 1}
    for ref in ("aaa", "zzz"):
        profit = _profit_for_period(calculate_periods(
            (late, replace(prior, ref=ref)), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", boundaries=(date(2026, 2, 1), date(2026, 2, 2)),
            minimum_sample=1,
        )[0])
        assert profit["numerator"]["known_cost"] == 14
        assert profit["numerator"]["value"] == 86
        assert profit["coverage"]["missing_costs"] == {}
        assert profit["coverage"]["covered"] == 1
        assert profit["coverage"]["order_cost_source_ids"] == ["first", "second"]


def test_conflicting_summary_without_formal_cost_evidence_is_rejected():
    """A source-order-dependent summary remains invalid without formal IDs."""
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(
                   cost_id="actual", order_id="order-1", amount=3, kind="HUMAN")])):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    first = replace(source.rows[0], cost_records=(), costs={"human": 3})
    second = replace(source.rows[0], cost_records=(), costs={"human": 11})
    with pytest.raises(ValueError, match="conflicting order costs"):
        calculate_observations(
            (replace(source, ref="aaa", rows=(first,)),
             replace(source, ref="zzz", rows=(second,))),
            tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            start=date(2026, 2, 1), end=date(2026, 2, 2), minimum_sample=1,
        )


@pytest.mark.parametrize(
    ("formal_status", "summary_status"),
    (("ACTUAL", "ACTUAL"), ("ESTIMATED", "ESTIMATED")),
)
def test_unlinked_pms_summary_conflicts_even_when_a_formal_event_has_same_kind(
        formal_status, summary_status):
    """A formal ID cannot explain a different, PMS-only summary amount."""
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(
                   cost_id="formal-3", order_id="order-1", status=formal_status,
                   amount=3, kind="HUMAN")])):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )

    def pms(amount):
        summary = ({"costs": {"human": amount}, "estimated_costs": {}}
                   if summary_status == "ACTUAL" else
                   {"costs": {}, "estimated_costs": {"human": amount}})
        row = replace(
            source.rows[0], cost_records=(), **summary,
        )
        return replace(source, ref=f"pms-{amount}", rows=(row,))

    for ref in ("aaa", "zzz"):
        # Two independent summaries must be rejected in either source order;
        # adding the formal source must not turn one into a stale snapshot.
        sources = (replace(source, ref=ref), pms(11), pms(17))
        with pytest.raises(ValueError, match=("conflicting order costs"
                                              if summary_status == "ACTUAL"
                                              else "conflicting estimated order costs")):
            calculate_periods(
                sources, tenant_id="tenant-a", store_id="store-a", case_id="case-order",
                boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
            )
        with pytest.raises(ValueError):
            calculate_periods(
                (pms(11), replace(source, ref=ref)), tenant_id="tenant-a", store_id="store-a",
                case_id="case-order", boundaries=(date(2026, 2, 1), date(2026, 2, 2)),
                minimum_sample=1,
            )


@pytest.mark.parametrize(
    ("formal_status", "summary_status"),
    (("ACTUAL", "ESTIMATED"), ("ESTIMATED", "ACTUAL")),
)
def test_mixed_formal_and_pms_summary_statuses_remain_distinct_in_both_orders(
        formal_status, summary_status):
    """ACTUAL and ESTIMATED are different accounting claims, not conflicts."""
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(
                   cost_id="formal-3", order_id="order-1", status=formal_status,
                   amount=3, kind="HUMAN")])):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    summary = ({"costs": {"human": 11}, "estimated_costs": {}}
               if summary_status == "ACTUAL" else
               {"costs": {}, "estimated_costs": {"human": 11}})
    pms_row = replace(source.rows[0], cost_records=(), **summary)
    for ref in ("aaa", "zzz"):
        profit = _profit_for_period(calculate_periods(
            (replace(source, ref=ref), replace(source, ref="pms", rows=(pms_row,))),
            tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
        )[0])
        assert profit["numerator"]["known_cost"] == (3 if formal_status == "ACTUAL" else 11)
        assert profit["numerator"]["estimated_cost"] == (11 if summary_status == "ESTIMATED" else 3)
        assert profit["coverage"]["partial"] is True


def test_payment_basis_counts_order_cost_only_in_its_occurrence_period():
    """A later payment date must not replay an already measured formal cost."""
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(
                   costs=[_cost(cost_id="paid", order_id="order-1", amount=11)],
                   payment_at="2026-02-02T09:00:00Z")):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis="payment",
            include_kinds=("order",),
        )
    first, second = calculate_periods(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)), minimum_sample=1,
    )
    first_profit = _profit_for_period(first)
    second_profit = _profit_for_period(second)
    whole_profit = next(row for row in calculate_observations(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        start=date(2026, 2, 1), end=date(2026, 2, 3), minimum_sample=1,
    ) if row["metric_key"] == "known_cost_contribution"
           and row["numerator"]["currency"] == "TWD")
    assert first_profit["numerator"]["known_cost"] == 11
    assert first_profit["coverage"]["order_cost_source_ids"] == ["paid"]
    assert first_profit["denominator"]["value"] == 0
    assert second_profit["numerator"]["known_cost"] is None
    assert second_profit["denominator"]["value"] == 1
    assert whole_profit["numerator"]["known_cost"] == 11
    assert whole_profit["denominator"]["value"] == 1


def test_order_cost_correction_is_effective_as_one_chain_in_its_later_period():
    costs = [
        _cost(cost_id="missing", order_id="order-1", status="INCOMPLETE",
              occurred_at="2026-02-02T10:00:00Z"),
        _cost(cost_id="final", order_id="order-1", amount=11, supersedes="missing",
              occurred_at="2026-02-02T11:00:00Z"),
    ]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs)):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    first, second = calculate_periods(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)), minimum_sample=1,
    )
    first_profit = _profit_for_period(first)
    second_profit = _profit_for_period(second)
    assert first_profit["denominator"]["value"] == 1
    assert first_profit["numerator"]["known_cost"] is None
    assert first_profit["coverage"]["missing_costs"] == {"unspecified": 1}
    assert second_profit["denominator"]["value"] == 0
    assert second_profit["numerator"]["known_cost"] == 11
    assert second_profit["coverage"]["order_cost_source_ids"] == ["final"]
    assert second_profit["coverage"]["order_cost_corrections"] == [
        {"id": "final", "supersedes_cost_id": "missing"},
    ]
    assert second_profit["coverage"]["missing_costs"] == {}


def test_split_payment_keeps_unallocated_cost_as_one_formal_cost_carrier():
    second_payment = {
        "id": "payment-2", "order_id": "order-1", "currency": "TWD",
        "currency_scale_ref": "twd-v1", "captured_amount_minor_units": 100,
        "created_at": "2026-02-01T12:00:00Z",
    }
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(
                   costs=[_cost(cost_id="paid", order_id="order-1", amount=11)],
                   extra_payments=(second_payment,))):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis="payment",
            include_kinds=("order",),
        )
    profit = _profit_for_period(calculate_periods(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
    )[0])
    assert profit["denominator"]["value"] == 1
    assert profit["numerator"]["known_cost"] == 11
    assert profit["coverage"]["order_cost_source_ids"] == ["paid"]
    assert profit["coverage"]["missing_costs"] == {"payment_cost_allocation": 2}
    conflicting_rows = tuple(
        row if isinstance(row, NonOrderCost) else replace(
            row, cost_records=tuple(
                replace(cost, amount_minor_units=12) for cost in row.cost_records))
        for row in source.rows)
    with pytest.raises(ValueError, match="conflicting order cost record"):
        calculate_observations(
            (source, replace(source, ref="conflict", rows=conflicting_rows)), tenant_id="tenant-a",
            store_id="store-a", case_id="case-observation", start=date(2026, 2, 1),
            end=date(2026, 2, 2), minimum_sample=1,
        )


def _profits_by_unit(rows):
    return {
        (item["numerator"]["currency"], item["numerator"]["currency_scale_ref"]): item
        for item in rows if item["metric_key"] == "known_cost_contribution"
    }


@pytest.mark.parametrize("date_basis", ("order", "payment"))
@pytest.mark.parametrize(
    ("currency", "scale"),
    (("USD", "usd-v2"), ("TWD", "twd-v2"), ("TWD", "twd-v1")),
)
def test_foreign_unit_order_cost_survives_payment_in_own_unit(date_basis, currency, scale):
    """Payment visibility must never drop a foreign-currency or foreign-scale cost."""
    human = _cost(cost_id="human-11", case_id="case-order", order_id="order-1",
                  amount=11, currency=currency, scale=scale,
                  occurred_at="2026-02-01T10:00:00Z")
    unpaid = _source_data(costs=[human], payment_at="2026-02-02T09:00:00Z")
    unpaid["payments"] = []
    paid = _source_data(costs=[human], payment_at="2026-02-02T09:00:00Z")

    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=unpaid):
        before_payment, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=paid):
        after_payment, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )

    before_units = _profits_by_unit(calculate_observations(
        (before_payment,), tenant_id="tenant-a", store_id="store-a",
        case_id="case-observation", start=date(2026, 2, 1), end=date(2026, 2, 2),
        minimum_sample=1,
    ))
    assert list(before_units) == [(currency, scale)]
    before = before_units[currency, scale]
    assert before["denominator"] == {"value": 0, "unit": "orders"}
    assert before["numerator"]["known_cost"] == 11
    assert before["numerator"]["value"] is None
    assert before["coverage"]["non_order_cost_source_ids"] == ["human-11"]

    after_units = _profits_by_unit(calculate_observations(
        (after_payment,), tenant_id="tenant-a", store_id="store-a",
        case_id="case-observation", start=date(2026, 2, 1), end=date(2026, 2, 2),
        minimum_sample=1,
    ))
    if (currency, scale) == ("TWD", "twd-v1"):
        assert list(after_units) == [("TWD", "twd-v1")]
        same = after_units["TWD", "twd-v1"]
        assert same["numerator"]["known_cost"] == 11
        assert same["coverage"]["order_cost_source_ids"] == ["human-11"]
        assert same["denominator"]["value"] == (1 if date_basis == "order" else 0)
        assert same["numerator"]["value"] == (89 if date_basis == "order" else None)
        return

    own = after_units[currency, scale]
    assert own["denominator"] == {"value": 0, "unit": "orders"}
    assert own["numerator"]["known_cost"] == 11
    assert own["numerator"]["value"] is None
    assert own["coverage"]["order_cost_source_ids"] == ["human-11"]
    assert own["coverage"]["non_order_cost_source_ids"] == []
    assert own["coverage"]["missing_costs"] == {}
    assert own["coverage"]["complete"] is True

    if date_basis == "order":
        assert set(after_units) == {("TWD", "twd-v1"), (currency, scale)}
        order_unit = after_units["TWD", "twd-v1"]
        assert order_unit["denominator"] == {"value": 1, "unit": "orders"}
        assert order_unit["numerator"]["known_cost"] is None
        assert order_unit["numerator"]["value"] is None
        assert order_unit["coverage"]["missing_costs"] == {"human_currency_mismatch": 1}
        assert order_unit["coverage"]["order_cost_source_ids"] == []
        assert order_unit["coverage"]["partial"] is True
        assert order_unit["coverage"]["complete"] is False
        assert order_unit["coverage"]["covered"] == 0
    else:
        assert list(after_units) == [(currency, scale)]
        first, second = calculate_periods(
            (after_payment,), tenant_id="tenant-a", store_id="store-a",
            case_id="case-observation",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)),
            minimum_sample=1,
        )
        assert list(_profits_by_unit(first)) == [(currency, scale)]
        second_units = _profits_by_unit(second)
        assert list(second_units) == [("TWD", "twd-v1")]
        assert second_units["TWD", "twd-v1"]["denominator"] == {"value": 1, "unit": "orders"}
        assert second_units["TWD", "twd-v1"]["numerator"]["known_cost"] is None
        whole_units = _profits_by_unit(calculate_observations(
            (after_payment,), tenant_id="tenant-a", store_id="store-a",
            case_id="case-observation", start=date(2026, 2, 1), end=date(2026, 2, 3),
            minimum_sample=1,
        ))
        assert set(whole_units) == {("TWD", "twd-v1"), (currency, scale)}
        assert whole_units["TWD", "twd-v1"]["denominator"] == {"value": 1, "unit": "orders"}
        assert whole_units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {"human_currency_mismatch": 1}
        assert whole_units["TWD", "twd-v1"]["coverage"]["order_cost_source_ids"] == []
        assert whole_units["TWD", "twd-v1"]["coverage"]["partial"] is True
        assert whole_units[currency, scale]["denominator"] == {"value": 0, "unit": "orders"}
        assert whole_units[currency, scale]["numerator"]["known_cost"] == 11
        assert whole_units[currency, scale]["numerator"]["value"] is None
        assert whole_units[currency, scale]["coverage"]["order_cost_source_ids"] == ["human-11"]


@pytest.mark.parametrize("date_basis", ("order", "payment"))
def test_foreign_unit_unpaid_and_paid_snapshots_deduplicate_and_detect_conflict(date_basis):
    human = _cost(cost_id="human-11", case_id="case-order", order_id="order-1",
                  amount=11, currency="USD", scale="usd-v2",
                  occurred_at="2026-02-01T10:00:00Z")
    unpaid = _source_data(costs=[human], payment_at="2026-02-02T09:00:00Z")
    unpaid["payments"] = []
    paid = _source_data(costs=[human], payment_at="2026-02-02T09:00:00Z")
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=unpaid):
        before_payment, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows", return_value=paid):
        after_payment, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )

    for ref in ("aaa", "zzz"):
        merged = _profits_by_unit(calculate_periods(
            (after_payment, replace(before_payment, ref=ref)), tenant_id="tenant-a",
            store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
        )[0])
        usd = merged["USD", "usd-v2"]
        assert usd["denominator"] == {"value": 0, "unit": "orders"}
        assert usd["numerator"]["known_cost"] == 11
        assert usd["numerator"]["value"] is None
        assert usd["coverage"]["order_cost_source_ids"] == ["human-11"]
        assert usd["coverage"]["non_order_cost_source_ids"] == []
        if date_basis == "order":
            twd = merged["TWD", "twd-v1"]
            assert twd["coverage"]["missing_costs"] == {"human_currency_mismatch": 1}
            assert twd["coverage"]["order_cost_source_ids"] == []
            assert twd["coverage"]["partial"] is True
        else:
            assert list(merged) == [("USD", "usd-v2")]

    conflicting = replace(before_payment, ref="conflict", rows=tuple(
        replace(row, amount_minor_units=12) if isinstance(row, NonOrderCost) else row
        for row in before_payment.rows))
    with pytest.raises(ValueError, match="conflicting formal cost representation"):
        calculate_observations(
            (after_payment, conflicting), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", start=date(2026, 2, 1), end=date(2026, 2, 2),
            minimum_sample=1,
        )


@pytest.mark.parametrize("date_basis", ("order", "payment"))
def test_foreign_unit_estimated_order_cost_keeps_own_unit_and_partial_status(date_basis):
    est = _cost(cost_id="human-est", case_id="case-order", order_id="order-1",
                status="ESTIMATED", amount=11, currency="USD", scale="usd-v2",
                occurred_at="2026-02-01T10:00:00Z")
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[est], payment_at="2026-02-01T09:05:00Z")):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )
    units = _profits_by_unit(calculate_observations(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        start=date(2026, 2, 1), end=date(2026, 2, 2), minimum_sample=1,
    ))
    assert set(units) == {("TWD", "twd-v1"), ("USD", "usd-v2")}
    usd = units["USD", "usd-v2"]
    assert usd["denominator"] == {"value": 0, "unit": "orders"}
    assert usd["numerator"]["known_cost"] is None
    assert usd["numerator"]["estimated_cost"] == 11
    assert usd["numerator"]["value"] is None
    assert usd["coverage"]["estimated_costs"] == {"human": 11}
    assert usd["coverage"]["order_cost_source_ids"] == ["human-est"]
    assert usd["coverage"]["partial"] is True
    assert usd["coverage"]["complete"] is False
    twd = units["TWD", "twd-v1"]
    assert twd["coverage"]["missing_costs"] == {"human_currency_mismatch": 1}
    assert twd["coverage"]["order_cost_source_ids"] == []
    assert twd["coverage"]["partial"] is True
    assert twd["coverage"]["covered"] == 0


def test_cross_period_correction_into_foreign_unit_tracks_lineage_per_period():
    costs = [
        _cost(cost_id="human-missing", case_id="case-order", order_id="order-1",
              status="INCOMPLETE", occurred_at="2026-02-01T10:00:00Z"),
        _cost(cost_id="human-final", case_id="case-order", order_id="order-1",
              status="ACTUAL", amount=11, currency="USD", scale="usd-v2",
              supersedes="human-missing", occurred_at="2026-02-02T10:00:00Z"),
    ]
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=costs)):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    first, second = calculate_periods(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)), minimum_sample=1,
    )
    first_units = _profits_by_unit(first)
    assert list(first_units) == [("TWD", "twd-v1")]
    assert first_units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {"human": 1}
    assert first_units["TWD", "twd-v1"]["coverage"]["order_cost_source_ids"] == ["human-missing"]
    assert first_units["TWD", "twd-v1"]["coverage"]["partial"] is True

    second_units = _profits_by_unit(second)
    assert list(second_units) == [("USD", "usd-v2")]
    usd_second = second_units["USD", "usd-v2"]
    assert usd_second["denominator"] == {"value": 0, "unit": "orders"}
    assert usd_second["numerator"]["known_cost"] == 11
    assert usd_second["numerator"]["value"] is None
    assert usd_second["coverage"]["order_cost_source_ids"] == ["human-final"]
    assert usd_second["coverage"]["order_cost_corrections"] == [
        {"id": "human-final", "supersedes_cost_id": "human-missing"},
    ]
    assert usd_second["coverage"]["missing_costs"] == {}

    whole_units = _profits_by_unit(calculate_observations(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        start=date(2026, 2, 1), end=date(2026, 2, 3), minimum_sample=1,
    ))
    assert set(whole_units) == {("TWD", "twd-v1"), ("USD", "usd-v2")}
    assert whole_units["TWD", "twd-v1"]["denominator"] == {"value": 1, "unit": "orders"}
    assert whole_units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {"human_currency_mismatch": 1}
    assert whole_units["TWD", "twd-v1"]["coverage"]["order_cost_source_ids"] == []
    assert whole_units["TWD", "twd-v1"]["coverage"]["order_cost_corrections"] == []
    assert whole_units["TWD", "twd-v1"]["coverage"]["partial"] is True
    assert whole_units["USD", "usd-v2"]["denominator"] == {"value": 0, "unit": "orders"}
    assert whole_units["USD", "usd-v2"]["numerator"]["known_cost"] == 11
    assert whole_units["USD", "usd-v2"]["numerator"]["value"] is None
    assert whole_units["USD", "usd-v2"]["coverage"]["order_cost_source_ids"] == ["human-final"]
    assert whole_units["USD", "usd-v2"]["coverage"]["order_cost_corrections"] == [
        {"id": "human-final", "supersedes_cost_id": "human-missing"},
    ]


def test_split_payment_with_foreign_unit_cost_keeps_both_units_and_partial_status():
    second_payment = {
        "id": "payment-2", "order_id": "order-1", "currency": "TWD",
        "currency_scale_ref": "twd-v1", "captured_amount_minor_units": 100,
        "created_at": "2026-02-01T12:00:00Z",
    }
    foreign = _cost(cost_id="human-11", case_id="case-order", order_id="order-1",
                    amount=11, currency="USD", scale="usd-v2",
                    occurred_at="2026-02-01T10:00:00Z")
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[foreign], extra_payments=(second_payment,))):
        source, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis="payment",
            include_kinds=("order",),
        )
    obs = calculate_observations(
        (source,), tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        start=date(2026, 2, 1), end=date(2026, 2, 2), minimum_sample=1,
    )
    twd_revenue = next(
        item for item in obs
        if item["metric_key"] == "refund_adjusted_revenue"
        and item["numerator"]["currency"] == "TWD"
    )
    assert twd_revenue["denominator"] == {"value": 1, "unit": "orders"}
    assert twd_revenue["numerator"]["revenue"] == 200
    units = _profits_by_unit(obs)
    assert set(units) == {("TWD", "twd-v1"), ("USD", "usd-v2")}
    twd = units["TWD", "twd-v1"]
    assert twd["denominator"] == {"value": 1, "unit": "orders"}
    assert twd["coverage"]["missing_costs"] == {
        "human_currency_mismatch": 1, "payment_cost_allocation": 2,
    }
    assert twd["coverage"]["order_cost_source_ids"] == []
    assert twd["coverage"]["partial"] is True
    usd = units["USD", "usd-v2"]
    assert usd["denominator"] == {"value": 0, "unit": "orders"}
    assert usd["numerator"]["known_cost"] == 11
    assert usd["numerator"]["value"] is None
    assert usd["coverage"]["order_cost_source_ids"] == ["human-11"]


def test_foreign_unit_human_cost_keeps_manual_remediation_excluded_from_automation():
    from services.insights.sources import summarize_operations_breakdown

    work_rows = [{
        "id": "work-1", "case_id": "case-order", "work_type": "BOOKING",
        "status": "COMPLETED", "principal": {"actor_kind": "AI_AGENT"},
        "completion_record": {"completed_at": "2026-02-01T10:05:00Z"},
        "created_at": "2026-02-01T09:30:00Z", "has_verified_evidence": True,
        "has_human_ownership": False, "has_escalation": False,
        "has_human_cost": True, "has_manual_publication": False,
        "timing_payload": None,
    }]
    foreign = _cost(cost_id="human-11", case_id="case-order", order_id="order-1",
                    amount=11, currency="USD", scale="usd-v2",
                    occurred_at="2026-02-01T10:00:00Z")
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[foreign])), \
         patch("services.insights.sources.repo.read_improvement_work_rows",
               return_value=work_rows):
        sources = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1",
            include_kinds=("order", "work"),
        )
    obs = calculate_observations(
        sources, tenant_id="tenant-a", store_id="store-a", case_id="case-observation",
        start=date(2026, 2, 1), end=date(2026, 2, 2), minimum_sample=1,
    )
    ops_metric = next(item for item in obs if item["metric_key"] == "fully_automated_rate")
    assert ops_metric["denominator"] == {"value": 1, "unit": "eligible_work"}
    assert ops_metric["numerator"]["value"] == 0
    assert summarize_operations_breakdown(work_rows)["manual_recovery_excluded_count"] == 1
    units = _profits_by_unit(obs)
    assert units["USD", "usd-v2"]["numerator"]["known_cost"] == 11
    assert units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {"human_currency_mismatch": 1}


@pytest.mark.parametrize(("currency", "scale"), (("USD", "usd-v2"), ("TWD", "twd-v2")))
@pytest.mark.parametrize("status", ("ACTUAL", "ESTIMATED"))
@pytest.mark.parametrize("date_basis", ("order", "payment"))
def test_foreign_unit_formal_cost_preserves_local_pms_summary_across_units_statuses_and_bases(
        currency, scale, status, date_basis):
    """Foreign-unit formal events must not suppress an independent local PMS summary."""
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(
                   case_id="case-order", order_id="order-1", cost_id="foreign-3",
                   status=status, amount=3, currency=currency, scale=scale, kind="HUMAN")])):
        billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", date_basis=date_basis,
            include_kinds=("order",),
        )
    summary = ({"costs": {"human": 11}, "estimated_costs": {}}
               if status == "ACTUAL" else
               {"costs": {}, "estimated_costs": {"human": 11}})
    pms_row = replace(
        billing.rows[0], cost_records=(), missing_costs=(),
        formal_summary_missing_costs=(), **summary,
    )
    pms = replace(billing, ref="pms", rows=(pms_row,))

    alone = _profits_by_unit(calculate_periods(
        (pms,), tenant_id="tenant-a", store_id="store-a", case_id="case-order",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
    )[0])["TWD", "twd-v1"]
    assert alone["numerator"]["known_cost"] == (11 if status == "ACTUAL" else None)
    assert alone["numerator"]["value"] == (89 if status == "ACTUAL" else None)
    assert alone["numerator"]["estimated_cost"] == (11 if status == "ESTIMATED" else None)

    for ref in ("aaa", "zzz"):
        merged = _profits_by_unit(calculate_periods(
            (replace(billing, ref=ref), pms), tenant_id="tenant-a", store_id="store-a",
            case_id="case-order", boundaries=(date(2026, 2, 1), date(2026, 2, 2)),
            minimum_sample=1,
        )[0])
        assert set(merged) == {("TWD", "twd-v1"), (currency, scale)}
        foreign = merged[currency, scale]
        assert foreign["denominator"] == {"value": 0, "unit": "orders"}
        assert foreign["numerator"]["value"] is None
        assert foreign["numerator"]["known_cost"] == (3 if status == "ACTUAL" else None)
        assert foreign["numerator"]["estimated_cost"] == (3 if status == "ESTIMATED" else None)
        assert foreign["coverage"]["order_cost_source_ids"] == ["foreign-3"]
        assert foreign["coverage"]["complete"] is (status == "ACTUAL")

        local = merged["TWD", "twd-v1"]
        assert local["denominator"] == {"value": 1, "unit": "orders"}
        assert local["numerator"]["known_cost"] == (11 if status == "ACTUAL" else None)
        assert local["numerator"]["value"] == (89 if status == "ACTUAL" else None)
        assert local["numerator"]["estimated_cost"] == (11 if status == "ESTIMATED" else None)
        assert local["coverage"]["estimated_costs"] == (
            {"human": 11} if status == "ESTIMATED" else {}
        )
        assert local["coverage"]["missing_costs"] == {"human_currency_mismatch": 1}
        assert local["coverage"]["order_cost_source_ids"] == []
        assert local["coverage"]["covered"] == 0
        assert local["coverage"]["partial"] is True
        assert local["coverage"]["complete"] is False


@pytest.mark.parametrize("status", ("ACTUAL", "ESTIMATED"))
def test_same_unit_formal_cost_and_pms_summary_deduplicate_and_reject_conflicts(status):
    """Equal same-unit summaries deduplicate; foreign or conflicting summaries do not."""
    summary_key = "costs" if status == "ACTUAL" else "estimated_costs"
    other_key = "estimated_costs" if status == "ACTUAL" else "costs"
    error_match = ("conflicting order costs" if status == "ACTUAL"
                   else "conflicting estimated order costs")

    def pms_source(base, amount, ref="pms"):
        row = replace(
            base.rows[0], cost_records=(), missing_costs=(),
            formal_summary_missing_costs=(),
            **{summary_key: {"human": amount}, other_key: {}},
        )
        return replace(base, ref=ref, rows=(row,))

    # Same-unit equal summary deduplicates in both source orders.
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(
                   case_id="case-order", order_id="order-1", cost_id="local-11",
                   status=status, amount=11, currency="TWD", scale="twd-v1", kind="HUMAN")])):
        same_unit_billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    same_pms = pms_source(same_unit_billing, 11)
    for ref in ("aaa", "zzz"):
        profit = _profits_by_unit(calculate_periods(
            (replace(same_unit_billing, ref=ref), same_pms), tenant_id="tenant-a",
            store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
        )[0])["TWD", "twd-v1"]
        assert profit["denominator"] == {"value": 1, "unit": "orders"}
        assert profit["numerator"]["known_cost"] == (11 if status == "ACTUAL" else None)
        assert profit["numerator"]["estimated_cost"] == (11 if status == "ESTIMATED" else None)
        assert profit["coverage"]["order_cost_source_ids"] == ["local-11"]
        assert profit["coverage"]["covered"] == (1 if status == "ACTUAL" else 0)

    # Mixed same-unit + foreign-unit billing with equal local PMS summary stays deduplicated.
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[
                   _cost(case_id="case-order", order_id="order-1", cost_id="local-5",
                         status=status, amount=5, currency="TWD", scale="twd-v1", kind="HUMAN"),
                   _cost(case_id="case-order", order_id="order-1", cost_id="foreign-3",
                         status=status, amount=3, currency="USD", scale="usd-v2", kind="HUMAN"),
               ])):
        mixed_billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    for ref in ("aaa", "zzz"):
        units = _profits_by_unit(calculate_periods(
            (replace(mixed_billing, ref=ref), pms_source(mixed_billing, 5)),
            tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
        )[0])
        assert units["TWD", "twd-v1"]["numerator"]["known_cost"] == (
            5 if status == "ACTUAL" else None
        )
        assert units["TWD", "twd-v1"]["numerator"]["estimated_cost"] == (
            5 if status == "ESTIMATED" else None
        )
        assert units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {
            "human_currency_mismatch": 1,
        }
        assert units["TWD", "twd-v1"]["coverage"]["order_cost_source_ids"] == ["local-5"]
        assert units["USD", "usd-v2"]["denominator"] == {"value": 0, "unit": "orders"}
        assert units["USD", "usd-v2"]["numerator"]["known_cost"] == (
            3 if status == "ACTUAL" else None
        )
        assert units["USD", "usd-v2"]["numerator"]["estimated_cost"] == (
            3 if status == "ESTIMATED" else None
        )
        assert units["USD", "usd-v2"]["coverage"]["order_cost_source_ids"] == ["foreign-3"]

        # Conflicting local PMS summary must be rejected in both source orders.
        with pytest.raises(ValueError, match=error_match):
            calculate_periods(
                (replace(mixed_billing, ref=ref), pms_source(mixed_billing, 11)),
                tenant_id="tenant-a", store_id="store-a", case_id="case-order",
                boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
            )

    # Foreign-only billing + two conflicting PMS summaries must still be rejected.
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(
                   case_id="case-order", order_id="order-1", cost_id="foreign-3",
                   status=status, amount=3, currency="USD", scale="usd-v2", kind="HUMAN")])):
        foreign_only, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    for ref in ("aaa", "zzz"):
        with pytest.raises(ValueError, match=error_match):
            calculate_periods(
                (replace(foreign_only, ref=ref),
                 pms_source(foreign_only, 11, ref="pms-11"),
                 pms_source(foreign_only, 17, ref="pms-17")),
                tenant_id="tenant-a", store_id="store-a", case_id="case-order",
                boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
            )


def test_foreign_unit_formal_cost_and_local_pms_summary_across_periods():
    """Cross-period foreign-unit formal events keep local PMS summaries isolated per period."""
    # Order basis: order & PMS summary on 2/1, foreign formal event on 2/2.
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[_cost(
                   case_id="case-order", order_id="order-1", cost_id="foreign-3",
                   status="ACTUAL", amount=3, currency="USD", scale="usd-v2",
                   kind="HUMAN", occurred_at="2026-02-02T10:00:00Z")])):
        order_billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis="order",
            include_kinds=("order",),
        )
    order_pms = replace(
        order_billing, ref="pms", rows=(replace(
            order_billing.rows[0], cost_records=(), missing_costs=(),
            formal_summary_missing_costs=(), costs={"human": 11}, estimated_costs={},
        ),),
    )
    for ref in ("aaa", "zzz"):
        first, second = calculate_periods(
            (replace(order_billing, ref=ref), order_pms),
            tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)),
            minimum_sample=1,
        )
        first_units = _profits_by_unit(first)
        assert list(first_units) == [("TWD", "twd-v1")]
        assert first_units["TWD", "twd-v1"]["denominator"] == {"value": 1, "unit": "orders"}
        assert first_units["TWD", "twd-v1"]["numerator"]["known_cost"] == 11
        assert first_units["TWD", "twd-v1"]["numerator"]["value"] == 89
        assert first_units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {}
        assert first_units["TWD", "twd-v1"]["coverage"]["covered"] == 1
        assert first_units["TWD", "twd-v1"]["coverage"]["complete"] is True
        assert first_units["TWD", "twd-v1"]["coverage"]["order_cost_source_ids"] == []

        second_units = _profits_by_unit(second)
        assert list(second_units) == [("USD", "usd-v2")]
        assert second_units["USD", "usd-v2"]["denominator"] == {"value": 0, "unit": "orders"}
        assert second_units["USD", "usd-v2"]["numerator"]["known_cost"] == 3
        assert second_units["USD", "usd-v2"]["numerator"]["value"] is None
        assert second_units["USD", "usd-v2"]["coverage"]["order_cost_source_ids"] == ["foreign-3"]
        assert second_units["USD", "usd-v2"]["coverage"]["complete"] is True

        whole_units = _profits_by_unit(calculate_observations(
            (replace(order_billing, ref=ref), order_pms),
            tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            start=date(2026, 2, 1), end=date(2026, 2, 3), minimum_sample=1,
        ))
        assert set(whole_units) == {("TWD", "twd-v1"), ("USD", "usd-v2")}
        assert whole_units["TWD", "twd-v1"]["denominator"] == {"value": 1, "unit": "orders"}
        assert whole_units["TWD", "twd-v1"]["numerator"]["known_cost"] == 11
        assert whole_units["TWD", "twd-v1"]["numerator"]["value"] == 89
        assert whole_units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {
            "human_currency_mismatch": 1,
        }
        assert whole_units["TWD", "twd-v1"]["coverage"]["partial"] is True
        assert whole_units["USD", "usd-v2"]["denominator"] == {"value": 0, "unit": "orders"}
        assert whole_units["USD", "usd-v2"]["numerator"]["known_cost"] == 3

    # Payment basis: order on 2/1, foreign formal event on 2/1, single payment & PMS on 2/2.
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(
                   costs=[_cost(
                       case_id="case-order", order_id="order-1", cost_id="foreign-3",
                       status="ACTUAL", amount=3, currency="USD", scale="usd-v2",
                       kind="HUMAN", occurred_at="2026-02-01T10:00:00Z")],
                   payment_at="2026-02-02T09:00:00Z")):
        pay_billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-03T00:00:00Z", version="test-v1", date_basis="payment",
            include_kinds=("order",),
        )
    pay_pms = replace(
        pay_billing, ref="pms", rows=(replace(
            pay_billing.rows[0], cost_records=(), missing_costs=(),
            formal_summary_missing_costs=(), costs={"human": 11}, estimated_costs={},
        ),),
    )
    for ref in ("aaa", "zzz"):
        first, second = calculate_periods(
            (replace(pay_billing, ref=ref), pay_pms),
            tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2), date(2026, 2, 3)),
            minimum_sample=1,
        )
        first_units = _profits_by_unit(first)
        assert list(first_units) == [("USD", "usd-v2")]
        assert first_units["USD", "usd-v2"]["denominator"] == {"value": 0, "unit": "orders"}
        assert first_units["USD", "usd-v2"]["numerator"]["known_cost"] == 3
        assert first_units["USD", "usd-v2"]["numerator"]["value"] is None
        assert first_units["USD", "usd-v2"]["coverage"]["order_cost_source_ids"] == ["foreign-3"]

        second_units = _profits_by_unit(second)
        assert list(second_units) == [("TWD", "twd-v1")]
        assert second_units["TWD", "twd-v1"]["denominator"] == {"value": 1, "unit": "orders"}
        assert second_units["TWD", "twd-v1"]["numerator"]["known_cost"] == 11
        assert second_units["TWD", "twd-v1"]["numerator"]["value"] == 89
        assert second_units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {}
        assert second_units["TWD", "twd-v1"]["coverage"]["covered"] == 1
        assert second_units["TWD", "twd-v1"]["coverage"]["complete"] is True

        whole_units = _profits_by_unit(calculate_observations(
            (replace(pay_billing, ref=ref), pay_pms),
            tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            start=date(2026, 2, 1), end=date(2026, 2, 3), minimum_sample=1,
        ))
        assert set(whole_units) == {("TWD", "twd-v1"), ("USD", "usd-v2")}
        assert whole_units["TWD", "twd-v1"]["denominator"] == {"value": 1, "unit": "orders"}
        assert whole_units["TWD", "twd-v1"]["numerator"]["known_cost"] == 11
        assert whole_units["TWD", "twd-v1"]["numerator"]["value"] == 89
        assert whole_units["TWD", "twd-v1"]["coverage"]["missing_costs"] == {
            "human_currency_mismatch": 1,
        }
        assert whole_units["TWD", "twd-v1"]["coverage"]["partial"] is True
        assert whole_units["USD", "usd-v2"]["denominator"] == {"value": 0, "unit": "orders"}
        assert whole_units["USD", "usd-v2"]["numerator"]["known_cost"] == 3


def test_superseded_same_unit_estimate_preserves_independent_pms_estimate():
    """A superseded formal estimate must not erase an independent local PMS estimate."""
    old_est = _cost(
        case_id="case-order", order_id="order-1", cost_id="old-est",
        status="ESTIMATED", amount=5, currency="TWD", scale="twd-v1",
        kind="HUMAN", occurred_at="2026-02-01T09:30:00Z",
    )
    local_final = _cost(
        case_id="case-order", order_id="order-1", cost_id="local-final",
        status="ACTUAL", amount=7, currency="TWD", scale="twd-v1",
        kind="HUMAN", supersedes="old-est", occurred_at="2026-02-01T10:00:00Z",
    )
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[old_est])):
        prior_billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-01T09:45:00Z", version="test-v1", include_kinds=("order",),
        )
    with patch("services.insights.sources.repo.read_improvement_order_rows",
               return_value=_source_data(costs=[old_est, local_final])):
        late_billing, = build_store_sources(
            None, tenant_id="tenant-a", store_id="store-a", timezone="UTC",
            as_of="2026-02-02T00:00:00Z", version="test-v1", include_kinds=("order",),
        )
    pms = replace(
        late_billing, ref="pms", rows=(replace(
            late_billing.rows[0], cost_records=(), missing_costs=(),
            formal_summary_missing_costs=(), costs={}, estimated_costs={"human": 11},
        ),),
    )
    for ref in ("aaa", "zzz"):
        profit = _profits_by_unit(calculate_periods(
            (replace(late_billing, ref=ref), pms),
            tenant_id="tenant-a", store_id="store-a", case_id="case-order",
            boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
        )[0])["TWD", "twd-v1"]
        assert profit["denominator"] == {"value": 1, "unit": "orders"}
        assert profit["numerator"]["known_cost"] == 7
        assert profit["numerator"]["value"] == 93
        assert profit["numerator"]["estimated_cost"] == 11
        assert profit["coverage"]["estimated_costs"] == {"human": 11}
        assert profit["coverage"]["partial"] is True
        assert profit["coverage"]["order_cost_source_ids"] == ["local-final"]

    # Control: without PMS, merging prior (old-est) and late (local-final) still suppresses old-est.
    control = _profits_by_unit(calculate_periods(
        (replace(prior_billing, ref="aaa"), replace(late_billing, ref="zzz")),
        tenant_id="tenant-a", store_id="store-a", case_id="case-order",
        boundaries=(date(2026, 2, 1), date(2026, 2, 2)), minimum_sample=1,
    )[0])["TWD", "twd-v1"]
    assert control["numerator"]["known_cost"] == 7
    assert control["numerator"]["value"] == 93
    assert control["numerator"]["estimated_cost"] is None
    assert control["coverage"]["estimated_costs"] == {}
    assert control["coverage"]["missing_costs"] == {}
    assert control["coverage"]["covered"] == 1
    assert control["coverage"]["stale_sources"] == ["aaa"]
    assert control["coverage"]["partial"] is True
    assert control["coverage"]["order_cost_source_ids"] == ["local-final"]


def _profit_for_period(period):
    return next(item for item in period if item["metric_key"] == "known_cost_contribution"
                and item["numerator"]["currency"] == "TWD")
