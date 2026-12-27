"""Four-axis operating overview and improvement option comparison (UI-13, UI-14)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .currency import FxRate, summarize_currency_comparison

_AXES = ("Revenue", "Profit", "Operations", "Customer")


def _axis_state(items: list[dict[str, Any]], gaps: list[dict[str, Any]]) -> str:
    if not items:
        return "NO_SOURCE"
    coverages = [item["coverage"] for item in items]
    has_rows = any(
        (item["denominator"]["value"] or 0) > 0 or (cov.get("population") or 0) > 0
        for item, cov in zip(items, coverages)
    )
    if not has_rows and all(cov.get("disconnected") for cov in coverages):
        return "DISCONNECTED"
    if not has_rows and all(cov.get("source_failed") for cov in coverages):
        return "SOURCE_FAILED"
    if all(cov.get("empty") for cov in coverages):
        return "EMPTY"
    if any(
        cov.get("partial") or cov.get("source_failed") or cov.get("disconnected")
        for cov in coverages
    ) or any(gap["code"] == "MISSING_CURRENCY_UNIT" for gap in gaps):
        return "PARTIAL"
    if any(cov.get("insufficient_sample") for cov in coverages):
        return "INSUFFICIENT_SAMPLE"
    return "READY"


def _axis_gaps(axis: str, items: list[dict[str, Any]], currency_buckets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    for item in items:
        cov = item["coverage"]
        metric_key = item["metric_key"]
        if cov.get("source_failed"):
            gaps.append({"code": "SOURCE_FAILED", "metric_key": metric_key, "timezone": cov["timezone"]})
        if cov.get("disconnected"):
            gaps.append({"code": "DISCONNECTED", "metric_key": metric_key, "timezone": cov["timezone"]})
        if cov.get("stale_sources"):
            gaps.append({
                "code": "STALE_SOURCES",
                "metric_key": metric_key,
                "timezone": cov["timezone"],
                "sources": list(cov["stale_sources"]),
            })
        if cov.get("insufficient_sample"):
            gaps.append({
                "code": "INSUFFICIENT_SAMPLE",
                "metric_key": metric_key,
                "timezone": cov["timezone"],
                "denominator": item["denominator"]["value"],
                "minimum_sample": cov.get("minimum_sample"),
            })
        if cov.get("missing_costs"):
            gaps.append({
                "code": "MISSING_COSTS",
                "metric_key": metric_key,
                "timezone": cov["timezone"],
                "missing_costs": dict(cov["missing_costs"]),
            })
        if cov.get("unlinked_orders"):
            gaps.append({
                "code": "UNLINKED_ORDERS",
                "metric_key": metric_key,
                "timezone": cov["timezone"],
                "count": cov["unlinked_orders"],
            })
        if axis == "Operations":
            minutes_covered = cov.get("minutes_covered")
            denom = item["denominator"]["value"]
            if minutes_covered is not None and minutes_covered < denom:
                gaps.append({
                    "code": "MISSING_RELEASED_MINUTES",
                    "metric_key": metric_key,
                    "timezone": cov["timezone"],
                    "covered": minutes_covered,
                    "population": denom,
                })
        if axis == "Customer":
            total = cov.get("total_cases")
            known = item["denominator"]["value"]
            if total is not None and known < total:
                gaps.append({
                    "code": "UNKNOWN_CASE_RESOLUTION",
                    "metric_key": metric_key,
                    "timezone": cov["timezone"],
                    "known": known,
                    "total_cases": total,
                })
        if cov.get("promotion"):
            gaps.append({
                "code": "CONCURRENT_PROMOTION",
                "metric_key": metric_key,
                "timezone": cov["timezone"],
            })
    if axis in ("Revenue", "Profit"):
        target_metrics = {"refund_adjusted_revenue"} if axis == "Revenue" else {"known_cost_contribution"}
        for bucket in currency_buckets:
            if bucket["metric_key"] not in target_metrics:
                continue
            if bucket["missing_fx_pairs"]:
                gaps.append({
                    "code": "MISSING_FX_RATE",
                    "metric_key": bucket["metric_key"],
                    "timezone": bucket["timezone"],
                    "pairs": bucket["missing_fx_pairs"],
                })
            if bucket["ambiguous_fx_pairs"]:
                gaps.append({
                    "code": "AMBIGUOUS_FX_RATE",
                    "metric_key": bucket["metric_key"],
                    "timezone": bucket["timezone"],
                    "pairs": bucket["ambiguous_fx_pairs"],
                })
            if bucket["missing_as_of_fx_pairs"]:
                gaps.append({
                    "code": "MISSING_FX_AS_OF",
                    "metric_key": bucket["metric_key"],
                    "timezone": bucket["timezone"],
                    "pairs": bucket["missing_as_of_fx_pairs"],
                })
            if bucket["missing_unit_groups"]:
                gaps.append({
                    "code": "MISSING_CURRENCY_UNIT",
                    "metric_key": bucket["metric_key"],
                    "timezone": bucket["timezone"],
                    "groups": bucket["missing_unit_groups"],
                })
    return gaps


def build_four_axis_overview(
    observations: Iterable[dict[str, Any]],
    *,
    target_currency: str | None = None,
    target_scale_ref: str | None = None,
    fx_rates: Iterable[FxRate] = (),
    as_of: str | None = None,
) -> dict[str, Any]:
    """Build a structured four-axis overview preserving gaps and separate denominators."""
    obs_list = list(observations)
    currency_comparison = summarize_currency_comparison(
        obs_list,
        target_currency=target_currency,
        target_scale_ref=target_scale_ref,
        fx_rates=fx_rates,
        as_of=as_of,
    )
    by_axis: dict[str, list[dict[str, Any]]] = {axis: [] for axis in _AXES}
    for item in obs_list:
        axis = item.get("coverage", {}).get("axis")
        if axis in by_axis:
            by_axis[axis].append(item)

    axes: dict[str, dict[str, Any]] = {}
    for axis in _AXES:
        items = by_axis[axis]
        gaps = _axis_gaps(axis, items, currency_comparison["buckets"])
        axes[axis] = {
            "state": _axis_state(items, gaps),
            "metric_label": "known_cost_contribution" if axis == "Profit" else None,
            "observations": items,
            "gaps": gaps,
            "causality": "not_established",
        }

    order_denoms = [
        item["denominator"]["value"]
        for item in by_axis["Revenue"]
    ]
    work_denoms = [
        item["denominator"]["value"]
        for item in by_axis["Operations"]
    ]
    case_denoms = [
        item["denominator"]["value"]
        for item in by_axis["Customer"]
    ]
    return {
        "axes": axes,
        "denominator_separation": {
            "orders": sum(order_denoms) if order_denoms else None,
            "eligible_work": sum(work_denoms) if work_denoms else None,
            "cases_with_known_resolution": sum(case_denoms) if case_denoms else None,
            "mixed_allowed": False,
        },
        "currency_comparison": currency_comparison,
        "causality": "not_established",
    }


def validate_cash_savings_claim(payload: dict[str, Any]) -> None:
    """Reject cash-savings claims lacking an explicit expenditure-reduction evidence ref."""
    if not isinstance(payload, dict):
        return
    cash_value = payload.get("verified_cash_savings_minor_units")
    if cash_value is not None:
        if type(cash_value) is not int or cash_value < 0:
            raise ValueError("verified_cash_savings_minor_units must be a nonnegative integer")
        evidence_ref = payload.get("cash_savings_evidence_ref")
        if not isinstance(evidence_ref, str) or not evidence_ref.strip():
            raise ValueError("CASH_SAVINGS_REQUIRES_EVIDENCE")


@dataclass(frozen=True)
class ImprovementOption:
    option_id: str
    title: str
    summary: str
    target_scope: dict[str, Any]
    steps: tuple[str, ...]
    operation: str
    purpose: str
    commercial_commitment_change: bool
    revenue_projection: dict[str, Any]
    profit_projection: dict[str, Any]
    operations_projection: dict[str, Any]
    customer_projection: dict[str, Any]
    shared_resource_impact: dict[str, Any]
    required_capabilities: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()
    observation_metrics: tuple[str, ...] = ()


def _validate_projection(name: str, projection: dict[str, Any]) -> None:
    if not isinstance(projection, dict) or not projection:
        raise ValueError(f"{name} must be a non-empty dict")
    if projection.get("is_estimate") is not True:
        raise ValueError(f"{name} must explicitly declare is_estimate=True")


def compare_improvement_options(
    options: Iterable[ImprovementOption],
    *,
    policy_checker: Callable[[ImprovementOption], str] | None = None,
) -> dict[str, Any]:
    """Compare candidate improvement options across all four axes with trade-off warnings."""
    option_list = list(options)
    if not option_list:
        raise ValueError("at least one improvement option is required")

    seen_ids: set[str] = set()
    compared: list[dict[str, Any]] = []
    for option in option_list:
        if not isinstance(option.option_id, str) or not option.option_id.strip():
            raise ValueError("option_id must be a non-empty string")
        if option.option_id in seen_ids:
            raise ValueError(f"duplicate option_id: {option.option_id!r}")
        seen_ids.add(option.option_id)
        if type(option.commercial_commitment_change) is not bool:
            raise ValueError("commercial_commitment_change must be explicit bool")
        if not isinstance(option.shared_resource_impact, dict) or not option.shared_resource_impact:
            raise ValueError("shared_resource_impact is required")
        _validate_projection("revenue_projection", option.revenue_projection)
        _validate_projection("profit_projection", option.profit_projection)
        _validate_projection("operations_projection", option.operations_projection)
        _validate_projection("customer_projection", option.customer_projection)
        validate_cash_savings_claim(option.operations_projection)

        warnings: list[str] = []
        rev_dir = option.revenue_projection.get("direction")
        prof_dir = option.profit_projection.get("direction")
        ops_workload = option.operations_projection.get("workload_direction")
        if rev_dir == "UP" and prof_dir == "DOWN":
            warnings.append("REVENUE_UP_CONTRIBUTION_DOWN")
        if rev_dir == "UP" and ops_workload == "UP":
            warnings.append("REVENUE_UP_WORKLOAD_UP")
        if option.commercial_commitment_change:
            warnings.append("COMMERCIAL_COMMITMENT_DECISION_REQUIRED")
        if option.unknowns:
            warnings.append("UNKNOWNS_PRESENT")

        if option.commercial_commitment_change:
            auth_status = "REQUIRES_DECISION"
        elif policy_checker is not None:
            auth_status = policy_checker(option)
        else:
            auth_status = "UNKNOWN_POLICY"

        ops_summary = dict(option.operations_projection)
        if ops_summary.get("released_capacity_minutes") is not None:
            ops_summary.setdefault("released_capacity_note", "not_cash_savings")

        compared.append({
            "option_id": option.option_id,
            "title": option.title,
            "summary": option.summary,
            "target_scope": dict(option.target_scope),
            "steps": list(option.steps),
            "operation": option.operation,
            "purpose": option.purpose,
            "commercial_commitment_change": option.commercial_commitment_change,
            "authorization_status": auth_status,
            "projections": {
                "Revenue": dict(option.revenue_projection),
                "Profit": dict(option.profit_projection),
                "Operations": ops_summary,
                "Customer": dict(option.customer_projection),
            },
            "shared_resource_impact": dict(option.shared_resource_impact),
            "required_capabilities": list(option.required_capabilities),
            "unknowns": list(option.unknowns),
            "observation_metrics": list(option.observation_metrics),
            "tradeoff_warnings": warnings,
            "causality": "not_established",
        })

    return {
        "options": compared,
        "comparison_axes": list(_AXES),
        "causality": "not_established",
    }
