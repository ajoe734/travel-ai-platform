from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, Mapping

from common import parse_iso_utc
from .task_records import task_is_dispatch_eligible_for_agent
from .unblock_resolution import MERGED_RUNTIME_ACCEPTANCE_READY


# Explicit Chair-only resume basis: the original review candidate's own CI has
# recovered at the exact same SHA/generation. Never inferred from CI polling.
CANDIDATE_CI_RECOVERED = "candidate_ci_recovered"
# 用途只決定可用的證據。退修仍由管理器的 resume=true 交易決定。
CANDIDATE_CI_REPAIR = "candidate_ci_repair"
CANCELLED_CI_RETRY = "cancelled_ci_retry"
HANDOFF_KEYS = ("owner", "reviewer", "candidate_sha", "candidate_branch", "candidate_generation")
CANDIDATE_CI_RECOVERY_IDENTITY_KEYS = (*HANDOFF_KEYS, "pr_url")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_PR_URL = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/pull/[1-9][0-9]*")


CHAIR_REVIEW_OUTPUT_KEYS = frozenset(
    {
        "version",
        "decision",
        "approval_ttl_minutes",
        "reason",
        "blocked_by",
        "approval_actions",
        "reassignment_actions",
        "task_actions",
        "provider_actions",
        "recommended_focus",
    }
)


def open_blocker_fingerprint(blockers: Iterable[Any] | None, task_id: str) -> tuple[str, int]:
    """Digest the exact open blocker records of one task, order-independently.

    Compares whole structured records (not task.next or any free text), so an
    added, removed, or edited open blocker changes the fingerprint.
    """
    rows = sorted(
        json.dumps(blocker, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        for blocker in blockers or []
        if isinstance(blocker, dict)
        and blocker.get("task_id") == task_id
        and str(blocker.get("status") or "").lower() == "open"
    )
    digest = hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()
    return digest, len(rows)


def _receipt_matches(task: Mapping[str, Any], row: Any, command: str, role: str) -> bool:
    return (isinstance(row, dict) and row.get("command") == command
            and row.get("outcome") == ("blocked" if command == "blocker" else "advanced")
            and row.get("role") == role and row.get("agent") == task[role]
            and row.get("candidate_sha") == task["candidate_sha"]
            and row.get("candidate_generation") == task["candidate_generation"]
            and all(row.get(k, task.get(k)) == task.get(k) for k in (*HANDOFF_KEYS, "pr_url")))


def candidate_handoff_identity(
    task: Mapping[str, Any], *, purpose: str = CANDIDATE_CI_RECOVERED, legacy: bool = False,
) -> dict[str, str] | None:
    """未審恢復、已審取消重查與退修共用交接比對，只有退修能用同代歷史重建。"""
    identity = {key: task.get(key) for key in HANDOFF_KEYS}
    if any(not isinstance(value, str) or not value.strip() for value in identity.values()):
        return None
    if identity["owner"].casefold() == identity["reviewer"].casefold():
        return None
    retained = task.get("candidate_review_handoff")
    receipts = task.get("worker_outcomes")
    if purpose == CANDIDATE_CI_RECOVERED:
        if _has_review_evidence(task):
            return None
        # 舊版未寫此欄才可使用 owner 回執。start 的 null 一律不得恢復送審。
        if legacy and "candidate_review_handoff" not in task and isinstance(receipts, dict):
            return identity if any(_receipt_matches(task, r, "handoff", "owner") for r in receipts.values()) else None
        return identity if retained == identity else None
    sha = identity["candidate_sha"]
    if (task.get("reviewed_sha") != sha or task.get("ci_sha") != sha or task.get("ci_status") != "failure"
            or task.get("merge_sha") or task.get("mutates_canonical") is False or task.get(CANDIDATE_CI_REPAIR)):
        return None
    if purpose == CANCELLED_CI_RETRY:
        return identity if retained == identity else None
    if purpose != CANDIDATE_CI_REPAIR or retained not in (None, identity) or not isinstance(receipts, dict):
        return None
    # 交易內回執才是同代事實。activity log、next 和 reviewed_sha 單獨均不能證明批准歸屬。
    chronology = []
    for command, role in (("handoff", "owner"), ("approve", "reviewer")):
        rows = [r for r in receipts.values() if isinstance(r, dict) and r.get("command") == command
                and r.get("candidate_generation") == identity["candidate_generation"]]
        if len(rows) != 1 or not _receipt_matches(task, rows[0], command, role):
            return None
        stamp = parse_iso_utc(rows[0].get("at"))
        if not stamp or (chronology and stamp < chronology[-1]):
            return None
        chronology.append(stamp)
    return identity


def candidate_ci_recovery_identity(
    task: Mapping[str, Any], *, purpose: str = CANDIDATE_CI_RECOVERED,
) -> dict[str, str] | None:
    handoff = candidate_handoff_identity(task, purpose=purpose)
    url = task.get("pr_url")
    if (not handoff or not _FULL_SHA.fullmatch(handoff["candidate_sha"]) or task.get("merge_sha")
            or not isinstance(url, str) or not url.strip()):
        return None
    return {**handoff, "pr_url": url}


def _has_review_evidence(task: Mapping[str, Any]) -> bool:
    """同代核准回執仍在時，不得以缺少 reviewed_sha 降為一般解阻或恢復待審。"""
    receipts = task.get("worker_outcomes")
    return bool(task.get("reviewed_sha") or (task.get("candidate_generation") and isinstance(receipts, dict) and any(
        isinstance(row, dict) and row.get("command") == "approve" and row.get("outcome") == "advanced"
        and row.get("candidate_generation") == task["candidate_generation"] for row in receipts.values()
    )))


def blocked_reviewed_candidate(task: Mapping[str, Any]) -> bool:
    return bool(task.get("status") == "blocked" and not task.get("merge_sha")
                and (task.get("candidate_generation") or task.get("ci_status") or task.get("pr_url"))
                and _has_review_evidence(task))


def repair_held(row: Mapping[str, Any]) -> bool:
    if row.get("human_continuation_approval") is not None or str(row.get("gate_status") or "").startswith("pending_human"):
        return True
    return any(row.get(key) for key in (
        "external_gate", "human_hold", "human_gate", "human_required_roles", "requires_human_approval",
        "operator_hold", "operator_pause", "operator_authorization_required", "manual_hold", "manual_pause",
        "manual_approval_required", "paused",
        "non_dispatchable", "dispatch_hold_reason", "credential_gate", "credentials_gate", "production_gate",
        "deployment_gate", "external_data_gate", "review_binding", "approval_binding", "delivery_binding",
        "pending_review_decision", "review_decision_intent", "acceptance_review_request", "worker_recovery",
        "review_churn_escalated_at", "review_churn_escalated_at_count", "approved_head", "active_lease", "worker_lease",
    )) or any(
        isinstance(track, dict) and track.get("status") == "external_wait"
        for track in (row.get("completion_tracks") or {}).values()
    )


def repair_dispatch_current(task: Mapping[str, Any]) -> bool:
    """只有尚未換版的原作者可接回這次工程退修。"""
    repair = task.get(CANDIDATE_CI_REPAIR)
    return (isinstance(repair, dict) and task.get("status") == "in_progress"
            and bool(repair.get("failed_job")) and bool(repair.get("blocker_fingerprint"))
            and not task.get("waiting_for") and not task.get("merge_sha") and not repair_held(task)
            and task["id"] == repair.get("task_id") and task.get("execution_branch") == repair.get("candidate_branch")
            and task.get("ci_status") == "failure" and task.get("ci_sha") == task.get("reviewed_sha") == task.get("candidate_sha")
            and (task.get("depends_on") or []) == repair.get("depends_on")
            and all(task.get(k) == repair.get(k) for k in (
                *CANDIDATE_CI_RECOVERY_IDENTITY_KEYS, "ci_run_url", "reviewed_sha", "ci_sha", "ci_status"
            )))


def candidate_repair_in_flight(board: Mapping[str, Any], key: str) -> bool:
    return (any(h.get("task_id") == key and h.get("status") != "done" for h in board.get("handoffs", []))
            or any(key in (t.get("helper_parent"), t.get("development_for"))
                   and t.get("status") not in ("done", "superseded", "cancelled") for t in board.get("tasks", [])))


def candidate_ci_repair_context(board: Mapping[str, Any], task: Mapping[str, Any]) -> dict[str, Any] | None:
    """管理器與鎖內 writer 用同一份原卡、送審、核准和唯一阻塞快照。"""
    identity = candidate_ci_recovery_identity(task, purpose=CANDIDATE_CI_REPAIR)
    key = task.get("id")
    if (not identity or not key or task.get("status") != "blocked" or task.get("mutates_canonical") is not True
            or task.get("task_class") not in ("implementation", "unblock") or repair_held(task)
            or not _PR_URL.fullmatch(identity["pr_url"]) or not task.get("ci_run_url")
            or task.get("execution_branch") not in (None, "", identity["candidate_branch"])
            or identity["reviewer"].casefold() in {str(o).casefold() for o in task.get("previous_owners") or []}
            or not task_is_dispatch_eligible_for_agent(task, identity["reviewer"], "reviewer")
            or not task_is_dispatch_eligible_for_agent(task, identity["owner"], "owner")):
        return None
    if candidate_repair_in_flight(board, key):
        return None
    blockers = [b for b in board.get("blockers", []) if b.get("task_id") == key
                and b.get("status") not in ("resolved", "done", "closed")]
    if len(blockers) != 1:
        return None
    hold = blockers[0]
    if (hold.get("status") != "open" or hold.get("owner") != identity["owner"] or repair_held(hold)
            or not task.get("waiting_for") or hold.get("waiting_for") != task["waiting_for"]
            or hold.get("kind") not in (None, "general", "candidate_ci")
            or (hold.get("kind") == "candidate_ci" and "candidate_ci_identity" not in hold)
            or any(hold.get(k) for k in ("blocker_kind", "dependency_id", "scope_path"))
            or hold.get("candidate_ci_identity", identity) != identity):
        return None
    # 原生 blocker 回執的 summary 是 waiting_for，不能把訊息文字當授權。
    receipts = task["worker_outcomes"].values()
    approved = next(r for r in receipts if _receipt_matches(task, r, "approve", "reviewer"))
    blocked = parse_iso_utc(hold.get("created_at"))
    if (not blocked or blocked < parse_iso_utc(approved["at"])
            or not any(_receipt_matches(task, r, "blocker", "owner") and r.get("at") == hold["created_at"]
                       and r.get("summary") == task["waiting_for"] for r in receipts)):
        return None
    return {**identity, "task_id": key, "ci_run_url": task["ci_run_url"],
            "blocker_fingerprint": open_blocker_fingerprint(blockers, key)[0],
            "depends_on": list(task.get("depends_on") or []), "restored": task.get("candidate_review_handoff") is None}


MERGED_ACCEPTANCE_RESUME_ACTION_KEYS = frozenset(
    {
        "task_id", "action", "reason", "resume_basis", "resume_status",
        "candidate_sha", "candidate_generation", "merge_sha", "blocker_fingerprint",
        "candidate_branch", "owner", "reviewer", "required_acceptance", "depends_on",
    }
)


def _merged_acceptance_resume_error(action: Mapping[str, Any]) -> str | None:
    """Exact shape of the Chair's merged-acceptance resume; the Supervisor
    re-binds every observed value (including the identity and dependency
    fields the gateway recomputes on its own reread) to the locked board
    before any write."""
    if "helper_task_id" in action:
        return "merged acceptance resume must not name an unblock helper"
    extra = sorted(str(key) for key in action if key not in MERGED_ACCEPTANCE_RESUME_ACTION_KEYS)
    if extra:
        return f"merged acceptance resume has unexpected fields: {', '.join(extra)}"
    if action.get("resume_status") != "acceptance":
        return "merged acceptance resume only resumes acceptance"
    if not isinstance(action.get("candidate_sha"), str) or not _FULL_SHA.fullmatch(action["candidate_sha"]):
        return "merged acceptance resume requires a full candidate_sha"
    if not isinstance(action.get("candidate_generation"), str) or not action["candidate_generation"].strip():
        return "merged acceptance resume requires candidate_generation"
    if not isinstance(action.get("merge_sha"), str) or not _FULL_SHA.fullmatch(action["merge_sha"]):
        return "merged acceptance resume requires a full merge_sha"
    if not isinstance(action.get("blocker_fingerprint"), str) or not _FINGERPRINT.fullmatch(action["blocker_fingerprint"]):
        return "merged acceptance resume requires the observed blocker_fingerprint"
    if not isinstance(action.get("candidate_branch"), str) or not action["candidate_branch"].strip():
        return "merged acceptance resume requires the observed candidate_branch"
    if not isinstance(action.get("owner"), str) or not action["owner"].strip():
        return "merged acceptance resume requires the observed owner"
    if not isinstance(action.get("reviewer"), str) or not action["reviewer"].strip():
        return "merged acceptance resume requires the observed reviewer"
    if not validate_string_list(action.get("required_acceptance")) or not action.get("required_acceptance"):
        return "merged acceptance resume requires the observed required_acceptance list"
    if not validate_string_list(action.get("depends_on")):
        return "merged acceptance resume requires the observed depends_on list"
    return None


def validate_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def normalize_review_defaults(
    payload: Any, settings: Mapping[str, Any]
) -> Any:
    if not isinstance(payload, dict):
        return payload
    normalized = dict(payload)
    if normalized.get("approval_ttl_minutes") is None:
        normalized["approval_ttl_minutes"] = int(
            settings.get("default_approval_ttl_minutes", 45)
        )
    return normalized


def validate_review_payload(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return "payload must be an object"
    missing = [key for key in CHAIR_REVIEW_OUTPUT_KEYS if key not in payload]
    if missing:
        return f"missing keys: {', '.join(sorted(missing))}"
    if payload.get("version") != 1:
        return "version must be 1"
    if not isinstance(payload.get("decision"), str):
        return "decision must be a string"
    approval_ttl = payload.get("approval_ttl_minutes")
    if approval_ttl is not None and not isinstance(approval_ttl, int):
        return "approval_ttl_minutes must be an integer or null"
    if not isinstance(payload.get("reason"), str):
        return "reason must be a string"
    if not validate_string_list(payload.get("blocked_by")):
        return "blocked_by must be a string list"
    for key in (
        "approval_actions",
        "reassignment_actions",
        "task_actions",
        "provider_actions",
    ):
        if not isinstance(payload.get(key), list):
            return f"{key} must be a list"
    if not validate_string_list(payload.get("recommended_focus")):
        return "recommended_focus must be a string list"

    for raw in payload.get("approval_actions", []):
        if not isinstance(raw, dict):
            return "approval_actions items must be objects"
        action = raw
        if action.get("decision") not in {"allow", "deny"}:
            return "approval_actions decision must be allow or deny"
        if not isinstance(action.get("approval_id"), str) or not isinstance(
            action.get("reason"), str
        ):
            return "approval_actions require approval_id and reason strings"
        if "remember" in action and not isinstance(action.get("remember"), bool):
            return "approval_actions remember must be a boolean"

    for raw in payload.get("reassignment_actions", []):
        if not isinstance(raw, dict):
            return "reassignment_actions items must be objects"
        action = raw
        if action.get("role") not in {"owner", "reviewer"}:
            return "reassignment_actions role must be owner or reviewer"
        if any(
            not isinstance(action.get(key), str)
            or not str(action.get(key)).strip()
            for key in ("task_id", "from", "to", "reason")
        ):
            return "reassignment_actions require task_id/from/to/reason strings"

    for action in payload.get("task_actions", []):
        if not isinstance(action, dict):
            return "task_actions items must be objects"
        if action.get("action") not in {
            "dispatch_now",
            "create_unblock_task",
            "resume_parent_task",
        }:
            return "task_actions action must be dispatch_now, create_unblock_task, or resume_parent_task"
        if any(
            not isinstance(action.get(key), str)
            or not str(action.get(key)).strip()
            for key in ("task_id", "reason")
        ):
            return "task_actions require task_id/reason strings"
        for key in ("target_agent", "reviewer", "unblock_kind"):
            if key in action and (
                not isinstance(action.get(key), str)
                or not str(action.get(key)).strip()
            ):
                return f"task_actions {key} must be a non-empty string when provided"
        resume_basis = action.get("resume_basis")
        merged_acceptance = resume_basis == MERGED_RUNTIME_ACCEPTANCE_READY
        if "resume_status" in action and not merged_acceptance and str(
            action.get("resume_status") or ""
        ).strip().lower() not in {"backlog", "todo", "in_progress"}:
            return "task_actions resume_status must be backlog, todo, or in_progress when provided"
        if "resume_basis" in action and (
            action.get("action") != "resume_parent_task"
            or not isinstance(resume_basis, str)
            or resume_basis not in {CANDIDATE_CI_RECOVERED, MERGED_RUNTIME_ACCEPTANCE_READY}
        ):
            return (
                f"task_actions resume_basis is only {CANDIDATE_CI_RECOVERED} or "
                f"{MERGED_RUNTIME_ACCEPTANCE_READY} for resume_parent_task"
            )
        if merged_acceptance:
            error = _merged_acceptance_resume_error(action)
            if error:
                return error
        elif "resume_basis" in action:
            if "helper_task_id" in action:
                return "candidate CI recovery must not name an unblock helper"
            if str(action.get("resume_status") or "in_progress").strip().lower() != "in_progress":
                return "candidate CI recovery resumes in_progress before restoring review"
            if not isinstance(action.get("candidate_sha"), str) or not _FULL_SHA.fullmatch(action["candidate_sha"]):
                return "candidate CI recovery requires a full candidate_sha"
            if not isinstance(action.get("candidate_generation"), str) or not action["candidate_generation"].strip():
                return "candidate CI recovery requires candidate_generation"
            if not isinstance(action.get("blocker_fingerprint"), str) or not _FINGERPRINT.fullmatch(action["blocker_fingerprint"]):
                return "candidate CI recovery requires the observed blocker_fingerprint"
            if not isinstance(action.get("pr_url"), str) or not _PR_URL.fullmatch(action["pr_url"]):
                return "candidate CI recovery requires the observed candidate pr_url"

    for action in payload.get("provider_actions", []):
        if not isinstance(action, dict):
            return "provider_actions items must be objects"
        if action.get("action") not in {"pause", "clear_pause"}:
            return "provider_actions action must be pause or clear_pause"
        if not isinstance(action.get("agent"), str) or not str(
            action.get("agent")
        ).strip():
            return "provider_actions require agent string"
        if action.get("action") == "pause":
            if action.get("kind") not in {"auth", "quota", "capacity", "manual"}:
                return "provider_actions pause kind must be auth, quota, capacity, or manual"
            if not isinstance(action.get("reason"), str) or not str(
                action.get("reason")
            ).strip():
                return "provider_actions pause requires reason string"
            if (
                "reset_seconds" in action
                and action.get("reset_seconds") is not None
                and not isinstance(action.get("reset_seconds"), int)
            ):
                return "provider_actions reset_seconds must be an integer or null"
        if (
            action.get("action") == "clear_pause"
            and "reason" in action
            and not isinstance(action.get("reason"), str)
        ):
            return "provider_actions clear_pause reason must be a string when provided"
    return None
