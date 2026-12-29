"""Effect review combining execution state and observation window results (UI-15)."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from services.authorization.temporal import parse_timestamp

ATTRIBUTION_LIMIT = "OBSERVED_CHANGE_ONLY_NO_CAUSAL_CLAIM"
_NON_COMPARABLE_CAVEATS = frozenset({
    "period_length_changed",
    "insufficient_sample",
    "partial_data",
    "source_failed",
    "disconnected",
    "empty_data",
    "stale_sources",
})
_RATE_METRICS = frozenset({"fully_automated_rate", "resolution_rate"})


def _iso_or_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _pair_key(row: dict[str, Any]) -> tuple[str, str, str | None, str | None]:
    cov = row["coverage"]
    num = row["numerator"]
    return (
        row["metric_key"],
        cov["timezone"],
        num.get("currency"),
        num.get("currency_scale_ref"),
    )


def _row_caveats(row: dict[str, Any]) -> list[str]:
    cov = row["coverage"]
    caveats: list[str] = []
    if cov.get("insufficient_sample"):
        caveats.append("insufficient_sample")
    if cov.get("promotion"):
        caveats.append("concurrent_promotion")
    if cov.get("partial"):
        caveats.append("partial_data")
    if cov.get("source_failed"):
        caveats.append("source_failed")
    if cov.get("disconnected"):
        caveats.append("disconnected")
    if cov.get("empty"):
        caveats.append("empty_data")
    if cov.get("stale_sources"):
        caveats.append("stale_sources")
    return caveats


def _authorization_mode(
    authorizations: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
) -> str:
    if any(auth.get("grant_refs") for auth in authorizations):
        return "STANDING_POLICY"
    if any(auth.get("approval_refs") for auth in authorizations):
        return "COMMERCIAL_DECISION"
    if any(d.get("status") == "PENDING" for d in decisions):
        return "AWAITING_DECISION"
    return "NONE"


def _parse_effective_timestamp(value: Any) -> tuple[datetime, str] | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        text = value.isoformat()
    elif isinstance(value, str):
        text = value
    else:
        raise ValueError(f"invalid timestamp: {value!r}")
    return parse_timestamp(text), text


def _earliest_timestamp(values: Iterable[Any]) -> str | None:
    parsed = [
        item
        for value in values
        if (item := _parse_effective_timestamp(value)) is not None
    ]
    if not parsed:
        return None
    _, earliest_text = min(parsed, key=lambda item: (item[0], item[1]))
    return earliest_text


def _effective_at(
    work: dict[str, Any],
    evidence: list[dict[str, Any]],
    publications: list[dict[str, Any]],
) -> str | None:
    live = any(pub.get("status") == "LIVE" for pub in publications)
    if work.get("status") not in ("COMPLETED", "PARTIAL") and not live:
        return None
    first_verified = _earliest_timestamp(e.get("verified_at") for e in evidence)
    if first_verified is not None:
        return first_verified
    completion = work.get("completion_record")
    if isinstance(completion, dict):
        completed_at = _earliest_timestamp((completion.get("completed_at"),))
        if completed_at is not None:
            return completed_at
    return _earliest_timestamp(
        pub.get("observed_at")
        for pub in publications
        if pub.get("status") == "LIVE"
    )


def _build_comparisons(
    results: list[dict[str, Any]],
    *,
    partial_execution: bool,
    extended: bool = False,
) -> list[dict[str, Any]]:
    baseline: dict[tuple[str, str, str | None, str | None], dict[str, Any]] = {}
    observation: dict[tuple[str, str, str | None, str | None], dict[str, Any]] = {}
    for row in results:
        period = row.get("coverage", {}).get("period")
        key = _pair_key(row)
        if period == "baseline":
            baseline[key] = row
        elif period == "observation":
            observation[key] = row

    comparisons: list[dict[str, Any]] = []
    # Currency/scale are deliberately nullable for empty periods.  Do not let
    # Python compare None and ISO currency strings while reporting that gap.
    for key in sorted(set(baseline) | set(observation),
                      key=lambda item: (item[0], item[1], item[2] is not None,
                                        item[2] or "", item[3] is not None, item[3] or "")):
        metric_key, tz, currency, scale_ref = key
        base_row = baseline.get(key)
        obs_row = observation.get(key)
        base_val = base_row["numerator"].get("value") if base_row else None
        obs_val = obs_row["numerator"].get("value") if obs_row else None
        base_denominator = base_row["denominator"]["value"] if base_row else None
        obs_denominator = obs_row["denominator"]["value"] if obs_row else None
        count_delta = (obs_val - base_val if type(base_val) is int and type(obs_val) is int else None)
        if metric_key in _RATE_METRICS:
            # Counts are useful context, but the rate change itself must use
            # each period's own denominator (e.g. 8/10 -> 9/20 is -35pp).
            delta = (
                (obs_val / obs_denominator - base_val / base_denominator) * 100
                if count_delta is not None
                and type(base_denominator) is int and base_denominator > 0
                and type(obs_denominator) is int and obs_denominator > 0
                else None
            )
            delta_unit = "percentage_points"
        else:
            delta = count_delta
            delta_unit = "minor_units" if currency is not None else "count"
        caveat_set: set[str] = set()
        if base_row:
            caveat_set.update(_row_caveats(base_row))
        else:
            caveat_set.add("missing_baseline")
        if obs_row:
            caveat_set.update(_row_caveats(obs_row))
        else:
            caveat_set.add("missing_observation")
        if (base_row is not None and type(base_denominator) is int and base_denominator == 0
                or obs_row is not None and type(obs_denominator) is int and obs_denominator == 0):
            caveat_set.add("zero_denominator")
        if extended:
            caveat_set.add("period_length_changed")
            delta, count_delta = None, None
        if partial_execution:
            caveat_set.add("partial_execution")
        caveats = sorted(caveat_set)
        comparable = (
            delta is not None
            and base_row is not None
            and obs_row is not None
            and not _NON_COMPARABLE_CAVEATS.intersection(caveats)
        )
        comparisons.append({
            "metric_key": metric_key,
            "timezone": tz,
            "currency": currency,
            "currency_scale_ref": scale_ref,
            "baseline": (
                {
                    "value": base_val,
                    "denominator": base_row["denominator"]["value"],
                    "period_start": _iso_or_str(base_row["period_start"]),
                    "period_end": _iso_or_str(base_row["period_end"]),
                    "result_hash": base_row.get("result_hash"),
                }
                if base_row else None
            ),
            "observation": (
                {
                    "value": obs_val,
                    "denominator": obs_row["denominator"]["value"],
                    "period_start": _iso_or_str(obs_row["period_start"]),
                    "period_end": _iso_or_str(obs_row["period_end"]),
                    "result_hash": obs_row.get("result_hash"),
                }
                if obs_row else None
            ),
            "delta": delta,
            "delta_unit": delta_unit,
            "count_delta": count_delta if metric_key in _RATE_METRICS else None,
            "comparable": comparable,
            "caveats": caveats,
            "causality": "not_established",
            "attribution_limit": ATTRIBUTION_LIMIT,
        })
    return comparisons


def build_effect_review(
    *,
    proposal: dict[str, Any],
    work: dict[str, Any],
    tasks: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    publications: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    authorizations: list[dict[str, Any]],
    observation_view: dict[str, Any] | None,
    source_channels: list[dict[str, Any]] | None = None,
    verified_proposal_evidence_refs: list[dict[str, Any]] | None = None,
    unverified_proposal_evidence_refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Combine execution evidence and observation results without claiming causality."""
    task_counts = dict(sorted(Counter(t["status"] for t in tasks).items()))
    channels = [
        {
            "publication_id": pub["id"],
            "channel": pub["channel"],
            "status": pub["status"],
            "desired_version": pub["desired_version"],
            "observed_version": pub["observed_version"],
            "failure_reason": pub.get("failure_reason"),
        }
        for pub in publications
    ]
    live_channels = [pub["channel"] for pub in publications if pub["status"] == "LIVE"]
    unfinished_channels = [pub["channel"] for pub in publications if pub["status"] != "LIVE"]
    partial_execution = (
        work.get("status") == "PARTIAL"
        or (bool(live_channels) and bool(unfinished_channels))
    )
    auth_mode = _authorization_mode(authorizations, decisions)
    effective_at = _effective_at(work, evidence, publications)

    obs_state = observation_view["state"] if observation_view is not None else "NOT_SCHEDULED"
    plan = (observation_view or {}).get("plan") or {}
    comparisons = (
        _build_comparisons(observation_view["results"], partial_execution=partial_execution,
                           extended=plan.get("original_end", plan.get("end")) != plan.get("end"))
        if obs_state == "RECORDED" and observation_view is not None
        else []
    )

    if obs_state == "STOPPED":
        summary_state = "OBSERVATION_STOPPED"
    elif obs_state == "DEFERRED":
        summary_state = "DEFERRED"
    elif auth_mode == "AWAITING_DECISION" or work.get("status") == "WAITING_DECISION":
        summary_state = "AWAITING_DECISION"
    elif effective_at is None:
        summary_state = "EXECUTING_NOT_EFFECTIVE"
    elif obs_state != "RECORDED":
        summary_state = "UPDATED_AWAITING_OBSERVATION"
    elif not comparisons or any(not c["comparable"] for c in comparisons):
        summary_state = "OBSERVED_NOT_COMPARABLE"
    elif any("concurrent_promotion" in c["caveats"] or "partial_execution" in c["caveats"] for c in comparisons):
        summary_state = "OBSERVED_WITH_CONFOUNDERS"
    else:
        summary_state = "OBSERVED_CHANGE_ONLY"

    return {
        "proposal_id": proposal["id"],
        "proposal_revision": proposal["revision"],
        "proposal_status": proposal["status"],
        "summary_state": summary_state,
        "execution": {
            "work_id": work["id"],
            "work_status": work["status"],
            "work_revision": work["revision"],
            "effective_at": effective_at,
            "task_counts": task_counts,
            "channels": channels,
            "live_channels": live_channels,
            "unfinished_channels": unfinished_channels,
            "partial_execution": partial_execution,
            "authorization_mode": auth_mode,
            "evidence_refs": [
                {"id": e["id"], "evidence_type": e["evidence_type"], "external_ref": e["external_ref"]}
                for e in evidence
            ],
            "proposal_evidence_refs": (
                list(verified_proposal_evidence_refs)
                if verified_proposal_evidence_refs is not None
                else []
            ),
            "unverified_proposal_evidence_refs": (
                list(unverified_proposal_evidence_refs)
                if unverified_proposal_evidence_refs is not None
                else list(proposal.get("evidence_refs") or [])
            ),
            "source_channels": list(source_channels or []),
        },
        "observation": {
            "state": obs_state,
            "plan": observation_view.get("plan") if observation_view else None,
            "evaluated_at": observation_view.get("evaluated_at") if observation_view else None,
            "comparisons": comparisons,
        },
        "causality": "not_established",
        "attribution_limit": ATTRIBUTION_LIMIT,
    }
