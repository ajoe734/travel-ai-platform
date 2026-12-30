"""Effect review combining execution state and observation window results (UI-15)."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from services.authorization.canonical_json import payload_hash
from services.authorization.temporal import parse_timestamp
from services.execution.policy import (
    extract_task_correlation_context,
    normalize_evidence_environment,
    verify_stored_completion_evidence,
)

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


def _review_authority(
    work: dict[str, Any], tasks: list[dict[str, Any]],
    authorizations: list[dict[str, Any]], decisions: list[dict[str, Any]],
) -> tuple[str, dict[str, Any] | None]:
    """受管批次只看 Work 指定的那筆。未綁定授權的舊流程保留原模式。"""
    context = work.get("authority_context")
    ref = context.get("execution_authorization_id") if isinstance(context, dict) else None
    original = None
    managed = work.get("work_type") == "IMPROVEMENT" and any(
        t.get("postcondition_version") == "service-revision-publication-v1" for t in tasks
    )
    if ref is not None or managed:
        matches = [
            a for a in authorizations
            if a.get("id") and ref == {"tenant_id": work.get("tenant_id"), "id": a["id"]}
            and a.get("tenant_id") == work.get("tenant_id") and a.get("work_id") == work["id"]
        ]
        if len(matches) == 1:
            original = matches[0]
        authorizations = [original] if original else []
    if any(a.get("grant_refs") for a in authorizations):
        return "STANDING_POLICY", original
    if any(a.get("approval_refs") for a in authorizations):
        return "COMMERCIAL_DECISION", original
    if any(d.get("status") == "PENDING" for d in decisions):
        return "AWAITING_DECISION", None
    return "NONE", None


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


def _item_read_back(
    action: dict[str, Any], condition: dict[str, Any], proofs: dict[str, dict[str, Any]],
    binding: dict[str, Any], environment: str,
) -> bool:
    """分項只能引用本身的派送綁定與完成證據，沿用執行層的外部參照比對。"""
    item = action["request_snapshot"]
    key = item["item_id"]
    receipt = (binding["items"] or {}).get(key)
    proof = proofs.get(condition.get("evidence_ref"))
    if (action["status"] != "DONE" or action.get("manifest_item_id") != key
            or action.get("authorization_use_id") != binding["use_id"]
            or receipt != {"task": {"tenant_id": action["tenant_id"], "id": action["id"]},
                            "request_hash": action["request_hash"]}
            or condition["satisfied"] is not True or not proof or proof["task_id"] != action["id"]):
        return False
    corr = extract_task_correlation_context(
        target_task_id=action["id"], events=binding.get("events", ()),
        trusted_obs_refs=binding.get("trusted_refs"), evidence_rows=proofs.values(),
    )
    if (corr.get("bound_account_id", item["account"]) != item["account"]
            or normalize_evidence_environment(corr.get("bound_environment", environment)) != environment):
        return False
    valid, _ = verify_stored_completion_evidence(
        task=action, evidence=proof, expected_account_id=item["account"], expected_environment=environment,
        expected_external_ref=corr["external_reference"], other_task_external_refs=corr["other_task_external_refs"],
        allowed_mapped_external_refs=corr["allowed_mapped_external_refs"],
    )
    return valid


def _managed_channel_progress(
    proposal: dict[str, Any], work: dict[str, Any], tasks: list[dict[str, Any]],
    evidence: list[dict[str, Any]], auth: dict[str, Any], binding: dict[str, Any],
) -> tuple[list[str], list[str], bool]:
    """依原交辦的完整 manifest 分組。商業決定的 GROUP 沒有 proposal_id。"""
    from services.workbench.repository import parse_managed_publication_item_id

    tenant, wid = work["tenant_id"], work["id"]
    environment = normalize_evidence_environment(binding["environment"])
    basis = auth.get("grant_refs") or auth.get("approval_refs")
    if (not environment or not basis or any(r.get("tenant_id") != tenant or not r.get("id") for r in basis)
            or proposal["revision"] != binding["proposal_revision"]
            or proposal["id"] != binding["proposal_id"] or proposal["status"] != "DISCUSSING"
            or work["work_type"] != "IMPROVEMENT" or proposal["tenant_id"] != tenant
            or proposal["case_id"] != work["case_id"] or proposal["work_id"] != wid
            or binding["authorization_id"] != auth["id"] or not binding["use_id"]
            or auth["capabilities"] != ["publication.update"]):
        return [], [], False

    def managed(task):
        return (task["tenant_id"] == tenant and task["work_id"] == wid
                and task["operation"] == "publication.update"
                and task["postcondition_version"] == "service-revision-publication-v1")

    group, = [t for t in tasks if t["id"] == binding["root_task_id"]]
    if (not managed(group) or group["kind"] != "GROUP" or group.get("parent_task_id")
            or group["authorization_use_id"] != binding["use_id"] or group.get("manifest_item_id") is not None
            or group["business_key"] != auth["root_business_key"] or group["request_hash"] != binding["request_hash"]):
        return [], [], False
    snapshot = group["request_snapshot"]
    items = snapshot["manifest_items"]
    if (not items or payload_hash(snapshot) != group["request_hash"] or payload_hash(items) != auth["manifest_hash"]
            or snapshot["tenant_id"] != tenant or snapshot["work_id"] != {"tenant_id": tenant, "id": wid}
            or auth["policy_versions"] != [snapshot["service_or_policy_version"]]
            or snapshot["operation"] != group["operation"] or snapshot["owner_revision"] != group["owner_revision"]
            or snapshot["root_business_key"] != group["business_key"]
            or any(snapshot[k] != proposal[k] for k in ("content_diff", "cost_impact", "shared_resource_impact"))):
        return [], [], False

    policy = bool(auth.get("grant_refs"))
    expected_group = ({"proposal_id": proposal["id"], "item_count": len(items)} if policy
                      else {"all_channels_done": True})
    children = [t for t in tasks if t.get("parent_task_id") == group["id"]]
    by_item = {t["postcondition"]["item_id"]: t for t in children}
    if (group["postcondition"] != expected_group or len(children) != len(items)
            or len({t["id"] for t in children}) != len(items)
            or [i["item_id"] for i in items] != sorted(by_item)):
        return [], [], False
    conditions = {c["condition_id"]: c for c in work["completion_conditions"]}
    if len(conditions) != len(work["completion_conditions"]):
        return [], [], False
    proofs = {e["id"]: e for e in evidence if e["tenant_id"] == tenant and e["work_id"] == wid}
    record = work.get("completion_record")
    if record:
        completed_ids = {r["id"] for r in record["evidence_refs"] if r["tenant_id"] == tenant}
        proofs = {key: proof for key, proof in proofs.items() if key in completed_ids}
    results: dict[str, list[bool]] = {}
    for item in items:
        key, channel, account = item["item_id"], item["channel"], item["account"]
        parse_managed_publication_item_id(key, channel=channel, account=account)
        action = by_item[key]
        postcondition = {"item_id": key, "channel": channel, "channel_live_with_evidence": True}
        if policy:
            postcondition["proposal_id"] = proposal["id"]
        if item.get("listing_id") is not None:
            postcondition["listing_id"] = item["listing_id"]
        if (not managed(action) or action["kind"] != "ACTION" or action["postcondition"] != postcondition
                or action["business_key"] != group["business_key"] + ":" + key
                or action["owner_revision"] != group["owner_revision"] or item["operation"] != group["operation"]
                or item["resource_ref"]["tenant_id"] != tenant or item["resource_ref"] != snapshot["target_id"]
                or item["resource_revision"] != snapshot["target_revision"]
                or action["postcondition"]["channel_live_with_evidence"] is not True
                or action["request_hash"] != payload_hash(action["request_snapshot"])
                or action["request_hash"] != payload_hash(item)):
            return [], [], False
        live = _item_read_back(action, conditions["item:" + key], proofs, binding, environment)
        results.setdefault(channel, []).append(live)

    live = sorted(channel for channel, states in results.items() if all(states))
    pending = sorted(channel for channel, states in results.items() if not all(states))
    return live, pending, bool(pending) and any(any(states) for states in results.values())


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
    publication_binding: dict[str, Any] | None = None,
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
    auth_mode, original = _review_authority(work, tasks, authorizations, decisions)
    # 部分執行同時影響渠道進度與觀察註記，生效時間仍由工作聚合與正式發布決定。
    if not publications and publication_binding and original:
        try:
            live_channels, unfinished_channels, mixed = _managed_channel_progress(
                proposal, work, tasks, evidence, original, publication_binding)
            partial_execution = partial_execution or mixed
        except (KeyError, ValueError, TypeError, AttributeError):
            # 舊版或缺少關聯的資料不能歸入本次發布，保留原本的成效查詢。
            pass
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
