"""Unit tests for four-axis overview, option comparison and effect review (UI-13..15)."""
from datetime import date, datetime, timedelta, timezone
from itertools import permutations

import pytest

from services.authorization.temporal import parse_timestamp

from services.insights.currency import FxRate
from services.insights.improvement_metrics import Case, Order, Source, Work, calculate_observations
from services.insights.observation_window import observations
from services.insights.planning import (
    ImprovementOption,
    build_four_axis_overview,
    compare_improvement_options,
)
from services.insights.review import ATTRIBUTION_LIMIT, build_effect_review


def _obs(sources, minimum_sample=1):
    return calculate_observations(
        sources, tenant_id="t", store_id="s", case_id="c",
        start=date(2026, 1, 1), end=date(2026, 1, 2), minimum_sample=minimum_sample,
    )


def test_overview_distinguishes_empty_failed_disconnected_partial_insufficient_and_ready():
    assert build_four_axis_overview([])["axes"]["Revenue"]["state"] == "NO_SOURCE"

    base = Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "UTC", "order")
    order = Order("o1", "2026-01-01T10:00:00Z", "TWD", 1000, 0, {"commission": 100},
                  verified_order_id="v1", currency_scale_ref="twd-v1")
    work = Work("w1", "2026-01-01T10:00:00Z", True, True, True, False, released_minutes=None)
    case = Case("c1", "2026-01-01T10:00:00Z", True)
    unknown_case = Case("c2", "2026-01-01T11:00:00Z", None)

    assert build_four_axis_overview(_obs([base]))["axes"]["Revenue"]["state"] == "EMPTY"
    assert build_four_axis_overview(_obs([Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "UTC", "order", status="failed")]))["axes"]["Revenue"]["state"] == "SOURCE_FAILED"
    assert build_four_axis_overview(_obs([Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "UTC", "order", status="disconnected")]))["axes"]["Revenue"]["state"] == "DISCONNECTED"

    ready_overview = build_four_axis_overview(_obs([
        Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "UTC", "order", (order,)),
        Source("t", "s", "wk", "v1", "2026-01-02T00:00:00Z", "UTC", "work", (work,)),
        Source("t", "s", "cs", "v1", "2026-01-02T00:00:00Z", "UTC", "case", (case, unknown_case)),
    ], minimum_sample=1))
    assert ready_overview["axes"]["Revenue"]["state"] == "READY"
    assert ready_overview["axes"]["Profit"]["metric_label"] == "known_cost_contribution"
    assert ready_overview["axes"]["Operations"]["state"] == "PARTIAL"
    assert any(g["code"] == "MISSING_RELEASED_MINUTES" for g in ready_overview["axes"]["Operations"]["gaps"])
    assert ready_overview["axes"]["Customer"]["state"] == "PARTIAL"
    assert any(g["code"] == "UNKNOWN_CASE_RESOLUTION" for g in ready_overview["axes"]["Customer"]["gaps"])
    assert ready_overview["denominator_separation"] == {
        "orders": 1,
        "eligible_work": 1,
        "cases_with_known_resolution": 1,
        "mixed_allowed": False,
    }
    assert ready_overview["causality"] == "not_established"

    small = build_four_axis_overview(_obs([
        Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "UTC", "order", (order,)),
    ], minimum_sample=3))
    assert small["axes"]["Revenue"]["state"] == "INSUFFICIENT_SAMPLE"


def _fx_overview(*, drop_usd_scale=False, usd_costs=None, **kwargs):
    rows = (
        Order("o1", "2026-01-01T10:00:00Z", "TWD", 1000, 100, {"commission": 100},
              verified_order_id="v1", currency_scale_ref="twd-v1"),
        Order("o2", "2026-01-01T11:00:00Z", "USD", 500, 0, usd_costs or {"commission": 50},
              verified_order_id="v2", currency_scale_ref="usd-v1"),
    )
    obs = _obs([Source("t", "s", "ota", "v1", "2026-01-02T00:00:00Z", "UTC", "order", rows)])
    for item in obs:
        if drop_usd_scale and item["numerator"]["currency"] == "USD":
            item["numerator"]["currency_scale_ref"] = None
    rate = FxRate("USD", "usd-v1", "TWD", "twd-v1", "32.5", "fx:central-bank:2026-01-01",
                  "2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z")
    overview = build_four_axis_overview(
        obs, target_currency="TWD", target_scale_ref="twd-v1", fx_rates=[rate], **kwargs)
    totals = {b["metric_key"]: b["converted_total"] for b in overview["currency_comparison"]["buckets"]}
    return overview, totals["refund_adjusted_revenue"], totals["known_cost_contribution"]


def _gap_codes(overview, axis):
    return [gap["code"] for gap in overview["axes"][axis]["gaps"]]


def test_overview_converts_revenue_and_profit_only_with_a_datable_rate():
    overview, revenue, profit = _fx_overview(as_of="2026-01-02T08:00:00+08:00")
    assert (revenue["value"], revenue["denominator_orders"], revenue["partial"]) == (17150, 2, False)
    assert (profit["value"], profit["denominator_orders"], profit["partial"]) == (15425, 2, False)
    for axis in ("Revenue", "Profit"):
        assert overview["axes"][axis]["state"] == "READY"
        assert overview["axes"][axis]["gaps"] == []

    for as_of, code in ((None, "MISSING_FX_AS_OF"), ("2025-12-31T23:59:59Z", "MISSING_FX_RATE"),
                        ("2026-01-03T00:00:00Z", "MISSING_FX_RATE")):
        overview, revenue, profit = _fx_overview(as_of=as_of)
        assert revenue is None and profit is None
        assert overview["denominator_separation"]["orders"] == 2
        for axis in ("Revenue", "Profit"):
            gap, = overview["axes"][axis]["gaps"]
            assert gap["code"] == code
            assert gap["pairs"] == [{"currency": "USD", "currency_scale_ref": "usd-v1"}]


def test_overview_reports_missing_unit_on_revenue_and_profit_with_original_denominator():
    overview, revenue, profit = _fx_overview(drop_usd_scale=True, as_of="2026-01-02T00:00:00Z")
    assert revenue is None and profit is None
    assert overview["denominator_separation"]["orders"] == 2
    for axis, metric_key in (("Revenue", "refund_adjusted_revenue"), ("Profit", "known_cost_contribution")):
        assert overview["axes"][axis]["state"] == "PARTIAL"
        assert overview["axes"][axis]["gaps"] == [{
            "code": "MISSING_CURRENCY_UNIT",
            "metric_key": metric_key,
            "timezone": "UTC",
            "groups": [{"currency": "USD", "currency_scale_ref": None,
                        "denominator_orders": 1, "covered": 1, "population": 1}],
        }]


def test_overview_keeps_partial_cost_total_unknown_after_valid_conversion():
    overview, revenue, profit = _fx_overview(usd_costs={"commission": None}, as_of="2026-01-02T00:00:00Z")
    assert revenue["value"] == 17150
    assert (profit["value"], profit["denominator_orders"], profit["partial"]) == (None, 2, True)
    assert profit["missing_costs"] == {"commission": 1}
    assert _gap_codes(overview, "Revenue") == []
    assert _gap_codes(overview, "Profit") == ["MISSING_COSTS"]


def test_option_comparison_tradeoffs_and_cash_savings_evidence_guard():
    routine = ImprovementOption(
        option_id="pickup-faq",
        title="Update pickup FAQ",
        summary="Clarify pickup hours per channel",
        target_scope={"channels": ["website", "ota"]},
        steps=("draft diff", "publish"),
        operation="publication.update",
        purpose="CONTENT_UPDATE",
        commercial_commitment_change=False,
        revenue_projection={"is_estimate": True, "direction": "FLAT"},
        profit_projection={"is_estimate": True, "direction": "UP"},
        operations_projection={"is_estimate": True, "workload_direction": "DOWN", "released_capacity_minutes": 45},
        customer_projection={"is_estimate": True, "direction": "UP"},
        shared_resource_impact={"front_desk": "reduced repeat questions"},
        required_capabilities=("publication.update",),
        unknowns=(),
        observation_metrics=("resolution_rate",),
    )
    promo = ImprovementOption(
        option_id="discount-campaign",
        title="Offer 15% discount",
        summary="Discounted package",
        target_scope={"channels": ["ota"]},
        steps=("approve discount", "publish"),
        operation="publication.update",
        purpose="PRICE_CHANGE",
        commercial_commitment_change=True,
        revenue_projection={"is_estimate": True, "direction": "UP"},
        profit_projection={"is_estimate": True, "direction": "DOWN"},
        operations_projection={"is_estimate": True, "workload_direction": "UP",
                               "verified_cash_savings_minor_units": 0,
                               "cash_savings_evidence_ref": "invoice:reduction-1"},
        customer_projection={"is_estimate": True, "direction": "UP"},
        shared_resource_impact={"guide": "higher weekend load"},
        unknowns=("seasonality",),
    )
    report = compare_improvement_options(
        [routine, promo],
        policy_checker=lambda opt: "POLICY_COVERED",
    )
    assert report["causality"] == "not_established"
    first, second = report["options"]
    assert first["authorization_status"] == "POLICY_COVERED"
    assert first["projections"]["Operations"]["released_capacity_note"] == "not_cash_savings"
    assert second["authorization_status"] == "REQUIRES_DECISION"
    assert set(second["tradeoff_warnings"]) == {
        "REVENUE_UP_CONTRIBUTION_DOWN",
        "REVENUE_UP_WORKLOAD_UP",
        "COMMERCIAL_COMMITMENT_DECISION_REQUIRED",
        "UNKNOWNS_PRESENT",
    }

    bad_cash = ImprovementOption(
        **{**routine.__dict__,
           "option_id": "bad-cash",
           "operations_projection": {"is_estimate": True, "verified_cash_savings_minor_units": 5000}},
    )
    with pytest.raises(ValueError, match="CASH_SAVINGS_REQUIRES_EVIDENCE"):
        compare_improvement_options([bad_cash])

    not_estimate = ImprovementOption(
        **{**routine.__dict__,
           "option_id": "not-est",
           "revenue_projection": {"is_estimate": False, "direction": "UP"}},
    )
    with pytest.raises(ValueError, match="is_estimate=True"):
        compare_improvement_options([not_estimate])


def _pair_results(base_val, obs_val, *, base_denominator=10, obs_denominator=10,
                  metric_key="resolution_rate", promotion=False, insufficient=False, partial=False):
    def row(period, val):
        return {
            "metric_key": metric_key,
            "period_start": "2026-01-01T00:00:00+00:00" if period == "baseline" else "2026-01-02T00:00:00+00:00",
            "period_end": "2026-01-02T00:00:00+00:00" if period == "baseline" else "2026-01-03T00:00:00+00:00",
            "numerator": {"value": val},
            "denominator": {"value": base_denominator if period == "baseline" else obs_denominator},
            "coverage": {
                "period": period,
                "timezone": "UTC",
                "promotion": promotion,
                "insufficient_sample": insufficient,
                "partial": partial,
                "source_failed": False,
                "disconnected": False,
                "empty": False,
            },
            "result_hash": f"{period}-hash",
        }
    return [row("baseline", base_val), row("observation", obs_val)]


def test_effect_review_all_summary_states_and_attribution_limit():
    proposal = {"id": "p1", "revision": 1, "status": "APPROVED"}
    ev = [{"id": "e1", "evidence_type": "LIVE_VERIFIED", "external_ref": "ext-1", "verified_at": "2026-01-02T00:00:00Z"}]
    pub_live = [{"id": "pub1", "channel": "OTA", "status": "LIVE", "desired_version": 2, "observed_version": 2}]
    pub_pending = [{"id": "pub2", "channel": "WEB", "status": "PENDING", "desired_version": 2, "observed_version": None}]

    def run(work, *, evidence=(), pubs=(), decisions=(), auths=(), obs=None):
        return build_effect_review(
            proposal=proposal, work=work, tasks=[], evidence=list(evidence),
            publications=list(pubs), decisions=list(decisions), authorizations=list(auths),
            observation_view=obs,
        )

    assert run({"id": "w", "status": "RUNNING", "revision": 1}, obs={"state": "DEFERRED"})["summary_state"] == "DEFERRED"
    assert run({"id": "w", "status": "COMPLETED", "revision": 1}, evidence=ev, pubs=pub_live,
               obs={"state": "STOPPED", "results": []})["summary_state"] == "OBSERVATION_STOPPED"
    assert run({"id": "w", "status": "WAITING_DECISION", "revision": 2}, decisions=[{"status": "PENDING"}])["summary_state"] == "AWAITING_DECISION"
    assert run({"id": "w", "status": "RUNNING", "revision": 1}, auths=[{"grant_refs": [{"id": "g1"}]}])["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
    waiting = run({"id": "w", "status": "COMPLETED", "revision": 2}, evidence=ev, pubs=pub_live, obs={"state": "OBSERVING", "results": []})
    assert waiting["summary_state"] == "UPDATED_AWAITING_OBSERVATION"
    assert waiting["execution"]["effective_at"] == "2026-01-02T00:00:00Z"

    not_comp = run({"id": "w", "status": "COMPLETED", "revision": 2}, evidence=ev, pubs=pub_live,
                   obs={"state": "RECORDED", "results": _pair_results(3, 7, insufficient=True)})
    assert not_comp["summary_state"] == "OBSERVED_NOT_COMPARABLE"
    assert not_comp["observation"]["comparisons"][0]["comparable"] is False

    confounded = run({"id": "w", "status": "COMPLETED", "revision": 2}, evidence=ev, pubs=pub_live + pub_pending,
                     obs={"state": "RECORDED", "results": _pair_results(3, 7, promotion=True)})
    assert confounded["summary_state"] == "OBSERVED_WITH_CONFOUNDERS"
    assert confounded["execution"]["partial_execution"] is True
    assert confounded["execution"]["live_channels"] == ["OTA"]
    assert confounded["execution"]["unfinished_channels"] == ["WEB"]
    comp = confounded["observation"]["comparisons"][0]
    assert comp["delta"] == 40
    assert comp["delta_unit"] == "percentage_points"
    assert comp["count_delta"] == 4
    assert comp["comparable"] is True
    assert "concurrent_promotion" in comp["caveats"]
    assert "partial_execution" in comp["caveats"]
    assert confounded["causality"] == "not_established"
    assert confounded["attribution_limit"] == ATTRIBUTION_LIMIT

    clean = run({"id": "w", "status": "COMPLETED", "revision": 2}, evidence=ev, pubs=pub_live,
                obs={"state": "RECORDED", "results": _pair_results(3, 5)})
    assert clean["summary_state"] == "OBSERVED_CHANGE_ONLY"
    assert clean["causality"] == "not_established"
    assert clean["attribution_limit"] == ATTRIBUTION_LIMIT


def test_effect_review_keeps_blank_currency_periods_and_compares_each_currency_direction():
    proposal = {"id": "p1", "revision": 1, "status": "APPROVED"}
    work = {"id": "w", "status": "COMPLETED", "revision": 1}
    evidence = [{"id": "e", "evidence_type": "LIVE", "external_ref": "ext",
                 "verified_at": "2026-01-01T00:00:00Z"}]
    publications = [{"id": "pub", "channel": "WEB", "status": "LIVE",
                     "desired_version": 1, "observed_version": 1}]

    def review(results):
        return build_effect_review(
            proposal=proposal, work=work, tasks=[], evidence=evidence, publications=publications,
            decisions=[], authorizations=[], observation_view={"state": "RECORDED", "results": results},
        )["observation"]["comparisons"]

    plan = {
        "tenant_id": "t", "case_id": "c", "proposal_id": "p1", "revision": 1, "work_id": "w",
        "start": "2026-01-02", "end": "2026-01-03", "timezone": "UTC", "minimum_sample": 1,
        "sources": [["order", "ota"]],
    }
    blank_baseline = Source(
        "t", "t", "ota", "v1", "2026-01-04T00:00:00Z", "UTC", "order",
        (Order("usd-obs", "2026-01-02T10:00:00Z", "USD", 100, 0, {"model": 20},
               verified_order_id="usd-obs", currency_scale_ref="usd-v1"),),
    )
    comparisons = review(observations(plan, [blank_baseline], "2026-01-04T00:00:00Z"))
    # Empty baseline and USD observation are separate non-comparable facts;
    # neither becomes a fabricated zero nor crashes on None-vs-USD sorting.
    assert len(comparisons) == 4
    assert all(not item["comparable"] for item in comparisons)
    assert {item["currency"] for item in comparisons} == {None, "USD"}

    directional = Source(
        "t", "t", "ota", "v2", "2026-01-04T00:00:00Z", "UTC", "order",
        (
            Order("usd-base", "2026-01-01T10:00:00Z", "USD", 100, 0, {"model": 20}, verified_order_id="ub", currency_scale_ref="usd-v1"),
            Order("twd-base", "2026-01-01T11:00:00Z", "TWD", 500, 0, {"model": 100}, verified_order_id="tb", currency_scale_ref="twd-v1"),
            Order("usd-obs", "2026-01-02T10:00:00Z", "USD", 150, 0, {"model": 30}, verified_order_id="uo", currency_scale_ref="usd-v1"),
            Order("twd-obs", "2026-01-02T11:00:00Z", "TWD", 400, 0, {"model": 80}, verified_order_id="to", currency_scale_ref="twd-v1"),
        ),
    )
    currency_deltas = {
        (item["metric_key"], item["currency"]): item["delta"]
        for item in review(observations(plan, [directional], "2026-01-04T00:00:00Z"))
    }
    assert currency_deltas[("refund_adjusted_revenue", "USD")] == 50
    assert currency_deltas[("refund_adjusted_revenue", "TWD")] == -100


@pytest.mark.parametrize("metric_key", ["resolution_rate", "fully_automated_rate"])
def test_effect_review_rate_delta_uses_each_period_denominator(metric_key):
    results = _pair_results(8, 9, base_denominator=10, obs_denominator=20, metric_key=metric_key)
    comparison = build_effect_review(
        proposal={"id": "p", "revision": 1, "status": "APPROVED"},
        work={"id": "w", "status": "COMPLETED", "revision": 1}, tasks=[],
        evidence=[{"id": "e", "evidence_type": "LIVE", "external_ref": "x", "verified_at": "2026-01-01T00:00:00Z"}],
        publications=[], decisions=[], authorizations=[],
        observation_view={"state": "RECORDED", "results": results},
    )["observation"]["comparisons"][0]
    assert comparison["delta"] == -35
    assert comparison["delta_unit"] == "percentage_points"
    assert comparison["count_delta"] == 1
    assert comparison["baseline"]["denominator"] == 10
    assert comparison["observation"]["denominator"] == 20

    zero = _pair_results(0, 1, base_denominator=0, obs_denominator=1, metric_key=metric_key)
    zero_comparison = build_effect_review(
        proposal={"id": "p", "revision": 1, "status": "APPROVED"},
        work={"id": "w", "status": "COMPLETED", "revision": 1}, tasks=[],
        evidence=[], publications=[], decisions=[], authorizations=[],
        observation_view={"state": "RECORDED", "results": zero},
    )["observation"]["comparisons"][0]
    assert zero_comparison["delta"] is None
    assert "zero_denominator" in zero_comparison["caveats"]


def test_effect_review_marks_extended_period_not_comparable_without_delta():
    review = build_effect_review(
        proposal={"id": "p", "revision": 1, "status": "APPROVED"},
        work={"id": "w", "status": "COMPLETED", "revision": 1}, tasks=[],
        evidence=[{"id": "e", "evidence_type": "LIVE", "external_ref": "x",
                   "verified_at": "2026-01-01T00:00:00Z"}],
        publications=[], decisions=[], authorizations=[],
        observation_view={"state": "RECORDED", "results": _pair_results(3, 7),
                          "plan": {"original_end": "2026-01-03", "end": "2026-01-05"}},
    )
    comparison = review["observation"]["comparisons"][0]
    assert review["summary_state"] == "OBSERVED_NOT_COMPARABLE"
    assert comparison["delta"] is None and comparison["count_delta"] is None
    assert comparison["comparable"] is False
    assert "period_length_changed" in comparison["caveats"]


def _review_with_timestamps(
    *,
    work_status: str = "COMPLETED",
    verified_times=(),
    completed_at=None,
    publications=(),
    obs=None,
):
    proposal = {"id": "p1", "revision": 1, "status": "APPROVED"}
    work = {"id": "w1", "status": work_status, "revision": 1}
    if completed_at is not None:
        work["completion_record"] = {"completed_at": completed_at}
    evidence = [
        {
            "id": f"e{i}",
            "evidence_type": "LIVE_VERIFIED",
            "external_ref": f"ext-{i}",
            "verified_at": ts,
        }
        for i, ts in enumerate(verified_times)
    ]
    return build_effect_review(
        proposal=proposal,
        work=work,
        tasks=[],
        evidence=evidence,
        publications=list(publications),
        decisions=[],
        authorizations=[],
        observation_view=obs,
    )


def _live_pubs(observed_times):
    return [
        {
            "id": f"pub{i}",
            "channel": f"CH{i}",
            "status": "LIVE",
            "desired_version": 1,
            "observed_version": 1,
            "observed_at": ts,
        }
        for i, ts in enumerate(observed_times)
    ]


@pytest.mark.parametrize("source", ["verified_at", "live_observed_at"])
@pytest.mark.parametrize(
    "pair,expected,expected_utc",
    [
        (
            ("2026-01-02T00:10:00+08:00", "2026-01-01T18:00:00Z"),
            "2026-01-02T00:10:00+08:00",
            "2026-01-01T16:10:00Z",
        ),
        (
            ("2025-12-31T23:30:00-05:00", "2026-01-01T03:00:00Z"),
            "2026-01-01T03:00:00Z",
            "2026-01-01T03:00:00Z",
        ),
    ],
)
def test_effect_review_selects_earliest_instant_across_timezones_and_orders(
    source, pair, expected, expected_utc,
):
    for ordered in (pair, pair[::-1]):
        if source == "verified_at":
            review = _review_with_timestamps(verified_times=ordered)
        else:
            review = _review_with_timestamps(publications=_live_pubs(ordered))
        effective_at = review["execution"]["effective_at"]
        assert effective_at == expected
        assert parse_timestamp(effective_at) == parse_timestamp(expected_utc)


@pytest.mark.parametrize("source", ["verified_at", "live_observed_at"])
def test_effect_review_effective_at_handles_datetime_equivalent_offsets_and_subsecond_precision(
    source,
):
    def run(values):
        if source == "verified_at":
            return _review_with_timestamps(verified_times=values)["execution"]["effective_at"]
        return _review_with_timestamps(publications=_live_pubs(values))["execution"]["effective_at"]

    tz_plus_8 = timezone(timedelta(hours=8))
    dt_taipei = datetime(2026, 1, 2, 0, 10, tzinfo=tz_plus_8)
    for ordered in (
        (dt_taipei, "2026-01-01T18:00:00Z"),
        ("2026-01-01T18:00:00Z", dt_taipei),
    ):
        assert run(ordered) == "2026-01-02T00:10:00+08:00"
        assert parse_timestamp(run(ordered)) == parse_timestamp("2026-01-01T16:10:00Z")

    equivalent_values = (
        "2026-01-02T00:10:00+08:00",
        "2026-01-01T16:10:00Z",
        "2026-01-01T16:10:00+00:00",
        "2026-01-01T11:10:00-05:00",
        "2026-01-01T16:10:00.000Z",
        datetime(2026, 1, 1, 16, 10, tzinfo=timezone.utc),
    )
    all_eq_results = {run(ordered) for ordered in permutations(equivalent_values[:4])}
    assert len(all_eq_results) == 1
    assert parse_timestamp(next(iter(all_eq_results))) == parse_timestamp("2026-01-01T16:10:00Z")

    pair_eq_results = {run(ordered) for ordered in permutations(equivalent_values)}
    assert len(pair_eq_results) == 1
    assert parse_timestamp(next(iter(pair_eq_results))) == parse_timestamp("2026-01-01T16:10:00Z")

    subsecond_cases = (
        (("2026-01-01T16:10:00.500Z", "2026-01-01T16:10:00Z"), "2026-01-01T16:10:00Z"),
        (("2026-01-01T16:10:00.1Z", "2026-01-01T16:10:00.050Z"), "2026-01-01T16:10:00.050Z"),
        (
            ("2026-01-02T00:10:00.000001+08:00", "2026-01-01T16:10:00.000002Z"),
            "2026-01-02T00:10:00.000001+08:00",
        ),
    )
    for pair, expected in subsecond_cases:
        assert run(pair) == expected
        assert run(pair[::-1]) == expected

    eq_sub_a = run(("2026-01-01T16:10:00.000Z", "2026-01-01T16:10:00Z"))
    eq_sub_b = run(("2026-01-01T16:10:00Z", "2026-01-01T16:10:00.000Z"))
    assert eq_sub_a == eq_sub_b
    assert parse_timestamp(eq_sub_a) == parse_timestamp("2026-01-01T16:10:00Z")


def test_effect_review_effective_at_preserves_priority_fallbacks_and_summary_states():
    earlier_completed = "2026-01-01T12:00:00Z"
    earlier_live = "2026-01-01T10:00:00Z"
    non_live = [
        {"id": "p1", "channel": "WEB", "status": "PENDING", "desired_version": 1, "observed_version": None, "observed_at": "2026-01-01T08:00:00Z"},
        {"id": "p2", "channel": "APP", "status": "FAILED", "desired_version": 1, "observed_version": None, "observed_at": "2026-01-01T07:00:00Z"},
        {"id": "p3", "channel": "LINE", "status": "DRAFT", "desired_version": 1, "observed_version": None, "observed_at": "2026-01-01T06:00:00Z"},
    ]

    # Priority 1: verified_at wins even when completion_record.completed_at and LIVE observed_at are earlier
    verified_wins = _review_with_timestamps(
        verified_times=("2026-01-02T00:10:00+08:00", "2026-01-01T18:00:00Z"),
        completed_at=earlier_completed,
        publications=_live_pubs((earlier_live,)) + non_live,
    )
    assert verified_wins["execution"]["effective_at"] == "2026-01-02T00:10:00+08:00"

    # Priority 2: completion_record.completed_at fallback (str and datetime) beats earlier LIVE observed_at
    completed_str = _review_with_timestamps(
        verified_times=(None,),
        completed_at=earlier_completed,
        publications=_live_pubs((earlier_live,)) + non_live,
    )
    assert completed_str["execution"]["effective_at"] == earlier_completed

    completed_dt = datetime(2026, 1, 1, 20, 0, tzinfo=timezone(timedelta(hours=8)))
    completed_fallback_dt = _review_with_timestamps(
        verified_times=(),
        completed_at=completed_dt,
        publications=_live_pubs((earlier_live,)),
    )
    assert completed_fallback_dt["execution"]["effective_at"] == "2026-01-01T20:00:00+08:00"

    # Priority 3: earliest LIVE observed_at when no verified_at and no completed_at; ignore earlier non-LIVE
    live_fallback = _review_with_timestamps(
        verified_times=(None,),
        completed_at=None,
        publications=non_live + _live_pubs(("2026-01-01T18:00:00Z", "2026-01-02T00:10:00+08:00")),
    )
    assert live_fallback["execution"]["effective_at"] == "2026-01-02T00:10:00+08:00"

    # Unexecuted RUNNING without LIVE never produces effective_at or fake effect even with RECORDED obs
    recorded_clean = {"state": "RECORDED", "results": _pair_results(3, 5)}
    running_no_live = _review_with_timestamps(
        work_status="RUNNING",
        verified_times=("2026-01-01T16:10:00Z",),
        completed_at=earlier_completed,
        publications=non_live,
        obs=recorded_clean,
    )
    assert running_no_live["execution"]["effective_at"] is None
    assert running_no_live["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
    assert running_no_live["causality"] == "not_established"
    assert running_no_live["attribution_limit"] == ATTRIBUTION_LIMIT

    # COMPLETED with empty/missing timestamp sources never produces effective_at or fake effect
    for pubs in ((), non_live, _live_pubs((None,))):
        empty_review = _review_with_timestamps(
            work_status="COMPLETED",
            verified_times=(),
            completed_at=None,
            publications=pubs,
            obs=recorded_clean,
        )
        assert empty_review["execution"]["effective_at"] is None
        assert empty_review["summary_state"] == "EXECUTING_NOT_EFFECTIVE"

    # Partial execution via PARTIAL status
    partial_work = _review_with_timestamps(
        work_status="PARTIAL",
        verified_times=("2026-01-02T00:10:00+08:00", "2026-01-01T18:00:00Z"),
        obs=recorded_clean,
    )
    assert partial_work["execution"]["effective_at"] == "2026-01-02T00:10:00+08:00"
    assert partial_work["execution"]["partial_execution"] is True
    assert partial_work["summary_state"] == "OBSERVED_WITH_CONFOUNDERS"
    assert "partial_execution" in partial_work["observation"]["comparisons"][0]["caveats"]
    assert partial_work["causality"] == "not_established"
    assert partial_work["attribution_limit"] == ATTRIBUTION_LIMIT

    # Partial execution via RUNNING with one LIVE + one PENDING publication
    running_partial = _review_with_timestamps(
        work_status="RUNNING",
        publications=_live_pubs(("2026-01-02T00:10:00+08:00", "2026-01-01T18:00:00Z")) + non_live[:1],
        obs=recorded_clean,
    )
    assert running_partial["execution"]["effective_at"] == "2026-01-02T00:10:00+08:00"
    assert running_partial["execution"]["partial_execution"] is True
    assert running_partial["summary_state"] == "OBSERVED_WITH_CONFOUNDERS"
    assert "partial_execution" in running_partial["observation"]["comparisons"][0]["caveats"]

    # Insufficient sample stays OBSERVED_NOT_COMPARABLE
    insufficient = _review_with_timestamps(
        verified_times=("2026-01-02T00:10:00+08:00", "2026-01-01T18:00:00Z"),
        obs={"state": "RECORDED", "results": _pair_results(3, 7, insufficient=True)},
    )
    assert insufficient["execution"]["effective_at"] == "2026-01-02T00:10:00+08:00"
    assert insufficient["summary_state"] == "OBSERVED_NOT_COMPARABLE"
    assert insufficient["observation"]["comparisons"][0]["comparable"] is False
    assert "insufficient_sample" in insufficient["observation"]["comparisons"][0]["caveats"]
    assert insufficient["causality"] == "not_established"
    assert insufficient["attribution_limit"] == ATTRIBUTION_LIMIT

    # Clean COMPLETED with cross-timezone timestamps
    clean = _review_with_timestamps(
        verified_times=("2026-01-02T00:10:00+08:00", "2026-01-01T18:00:00Z"),
        publications=_live_pubs(("2026-01-01T19:00:00Z",)),
        obs=recorded_clean,
    )
    assert clean["execution"]["effective_at"] == "2026-01-02T00:10:00+08:00"
    assert clean["summary_state"] == "OBSERVED_CHANGE_ONLY"
    assert clean["observation"]["comparisons"][0]["comparable"] is True
    assert clean["causality"] == "not_established"
    assert clean["attribution_limit"] == ATTRIBUTION_LIMIT


@pytest.mark.parametrize(
    "bad_ts",
    [
        "",
        "   ",
        "not-a-timestamp",
        "2026-01-01T16:10:00",
        datetime(2026, 1, 1, 16, 10),
        12345,
        date(2026, 1, 1),
    ],
)
def test_effect_review_rejects_invalid_effective_timestamps_and_ignores_non_live_invalid(bad_ts):
    valid_ts = "2026-01-01T18:00:00Z"

    for times in ((bad_ts,), (bad_ts, valid_ts), (valid_ts, bad_ts)):
        with pytest.raises(ValueError):
            _review_with_timestamps(verified_times=times)
        with pytest.raises(ValueError):
            _review_with_timestamps(publications=_live_pubs(times))

    with pytest.raises(ValueError):
        _review_with_timestamps(completed_at=bad_ts)

    bad_non_live = [
        {"id": "p1", "channel": "WEB", "status": "PENDING", "desired_version": 1, "observed_version": None, "observed_at": bad_ts},
        {"id": "p2", "channel": "APP", "status": "FAILED", "desired_version": 1, "observed_version": None, "observed_at": "not-a-timestamp"},
    ]
    with_valid_live = _review_with_timestamps(publications=bad_non_live + _live_pubs((valid_ts,)))
    assert with_valid_live["execution"]["effective_at"] == valid_ts

    without_live = _review_with_timestamps(publications=bad_non_live)
    assert without_live["execution"]["effective_at"] is None
    assert without_live["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
