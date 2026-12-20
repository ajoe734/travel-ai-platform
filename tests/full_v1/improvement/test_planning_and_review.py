"""Unit tests for four-axis overview, option comparison and effect review (UI-13..15)."""
from datetime import date

import pytest

from services.insights.improvement_metrics import Case, Order, Source, Work, calculate_observations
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


def _pair_results(base_val, obs_val, *, promotion=False, insufficient=False, partial=False):
    def row(period, val):
        return {
            "metric_key": "resolution_rate",
            "period_start": "2026-01-01T00:00:00+00:00" if period == "baseline" else "2026-01-02T00:00:00+00:00",
            "period_end": "2026-01-02T00:00:00+00:00" if period == "baseline" else "2026-01-03T00:00:00+00:00",
            "numerator": {"value": val},
            "denominator": {"value": 10},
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
    assert comp["delta"] == 4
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
