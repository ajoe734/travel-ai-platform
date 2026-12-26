from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Mapping

from .models import TaskRecord

CONTINUATION_AUTO_CREATED_BY = "supervisor-bounded-continuation"
VALID_GAP_STATUSES = frozenset({"open", "done"})
TERMINAL_TASK_STATUSES = frozenset({"done", "superseded"})
_OPTIONAL_STR_FIELDS = ("summary_zh", "owner", "reviewer", "phase")
_OPTIONAL_LIST_FIELDS = ("write_scopes", "acceptance", "artifacts")


def continuation_task_id(parent_id: str, gap_id: str) -> str:
    """Return a deterministic, collision-free continuation task ID."""
    parent = str(parent_id or "").strip()
    raw_gap = str(gap_id or "").strip()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", raw_gap).strip("-").upper()[:24] or "GAP"
    digest = hashlib.sha256(raw_gap.encode("utf-8")).hexdigest()[:6].upper()
    return f"{parent}-CONT-{slug}-{digest}"


@dataclass(frozen=True)
class ContinuationGap:
    id: str
    title: str
    status: str
    requires_external: bool
    summary_zh: str | None = None
    write_scopes: tuple[str, ...] = ()
    acceptance: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    owner: str | None = None
    reviewer: str | None = None
    phase: str | None = None


@dataclass(frozen=True)
class ContinuationCandidate:
    parent_id: str
    gap: ContinuationGap
    task_id: str
    consecutive_count: int
    max_consecutive_tasks: int


@dataclass(frozen=True)
class ParentContinuationAssessment:
    parent_id: str
    decision: str
    reason: str
    gap_id: str | None = None
    task_id: str | None = None
    consecutive_count: int | None = None
    max_consecutive_tasks: int | None = None

    def to_mapping(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "parent_id": self.parent_id,
            "decision": self.decision,
            "reason": self.reason,
        }
        if self.gap_id is not None:
            payload["gap_id"] = self.gap_id
        if self.task_id is not None:
            payload["task_id"] = self.task_id
        if self.consecutive_count is not None:
            payload["consecutive_count"] = self.consecutive_count
        if self.max_consecutive_tasks is not None:
            payload["max_consecutive_tasks"] = self.max_consecutive_tasks
        return payload


@dataclass(frozen=True)
class BoundedContinuationPlan:
    candidate: ContinuationCandidate | None
    assessments: tuple[ParentContinuationAssessment, ...]


def _raw_task(entry: TaskRecord | Mapping[str, Any]) -> Mapping[str, Any]:
    return entry.raw if isinstance(entry, TaskRecord) else entry


def _clean_optional_str(value: Any, *, field: str, index: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"continuation_gaps[{index}].{field} must be a string")
    stripped = value.strip()
    return stripped or None


def _clean_optional_str_list(value: Any, *, field: str, index: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"continuation_gaps[{index}].{field} must be a list of non-empty strings")
    return tuple(item.strip() for item in value)


def _parse_gap_item(item: Any, index: int) -> ContinuationGap:
    if not isinstance(item, Mapping):
        raise ValueError(f"continuation_gaps[{index}] must be an object")
    gap_id = item.get("id")
    if not isinstance(gap_id, str) or not gap_id.strip():
        raise ValueError(f"continuation_gaps[{index}].id must be a non-empty string")
    title = item.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError(f"continuation_gaps[{index}].title must be a non-empty string")
    status = item.get("status")
    if not isinstance(status, str) or status.strip().lower() not in VALID_GAP_STATUSES:
        raise ValueError(f"continuation_gaps[{index}].status must be one of {sorted(VALID_GAP_STATUSES)}")
    requires_external = item.get("requires_external")
    if not isinstance(requires_external, bool):
        raise ValueError(f"continuation_gaps[{index}].requires_external must be a boolean")
    optional_str = {
        field: _clean_optional_str(item.get(field), field=field, index=index)
        for field in _OPTIONAL_STR_FIELDS
    }
    optional_list = {
        field: _clean_optional_str_list(item.get(field), field=field, index=index)
        for field in _OPTIONAL_LIST_FIELDS
    }
    return ContinuationGap(
        id=gap_id.strip(),
        title=title.strip(),
        status=status.strip().lower(),
        requires_external=requires_external,
        summary_zh=optional_str["summary_zh"],
        owner=optional_str["owner"],
        reviewer=optional_str["reviewer"],
        phase=optional_str["phase"],
        write_scopes=optional_list["write_scopes"],
        acceptance=optional_list["acceptance"],
        artifacts=optional_list["artifacts"],
    )


def validate_continuation_gaps(task: Mapping[str, Any]) -> None:
    """Validate optional structured continuation_gaps field strictly."""
    if "continuation_gaps" not in task or task.get("continuation_gaps") is None:
        return
    raw_gaps = task.get("continuation_gaps")
    if not isinstance(raw_gaps, list):
        raise ValueError("continuation_gaps must be a list of structured gap objects")
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_gaps):
        gap = _parse_gap_item(item, index)
        if gap.id in seen_ids:
            raise ValueError(f"Duplicate continuation_gaps id: {gap.id}")
        seen_ids.add(gap.id)


def validate_continuation_metadata(task: Mapping[str, Any]) -> None:
    """Validate continuation_parent / continuation_gap_id pairing and auto_generated flag."""
    has_parent = task.get("continuation_parent") is not None
    has_gap = task.get("continuation_gap_id") is not None
    if not has_parent and not has_gap:
        return
    parent_id = task.get("continuation_parent")
    gap_id = task.get("continuation_gap_id")
    if not isinstance(parent_id, str) or not parent_id.strip():
        raise ValueError("continuation_parent must be a non-empty string when continuation metadata is set")
    if not isinstance(gap_id, str) or not gap_id.strip():
        raise ValueError("continuation_gap_id must be a non-empty string when continuation metadata is set")
    task_id = str(task.get("id") or "").strip()
    if task_id and parent_id.strip() == task_id:
        raise ValueError("continuation_parent cannot equal task id")
    if "auto_generated" in task and not isinstance(task.get("auto_generated"), bool):
        raise ValueError("auto_generated must be a boolean")


def parse_structured_gaps(task: Mapping[str, Any]) -> tuple[tuple[ContinuationGap, ...], bool]:
    """Fail-closed parser for continuation_gaps; never parses free text.

    Any malformed entry or duplicate gap id invalidates the whole field so
    ambiguous or conflicting gap definitions can never produce a candidate.
    """
    raw_gaps = task.get("continuation_gaps")
    if raw_gaps is None:
        return (), False
    if not isinstance(raw_gaps, list):
        return (), True
    parsed: list[ContinuationGap] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_gaps):
        try:
            gap = _parse_gap_item(item, index)
        except ValueError:
            return (), True
        if gap.id in seen_ids:
            return (), True
        seen_ids.add(gap.id)
        parsed.append(gap)
    return tuple(parsed), False


def _is_auto_generated_parent(raw: Mapping[str, Any]) -> bool:
    if raw.get("auto_generated"):
        return True
    if str(raw.get("continuation_parent") or "").strip():
        return True
    if str(raw.get("helper_parent") or "").strip():
        return True
    return False


def _assess_parent(
    parent_id: str,
    parent_raw: Mapping[str, Any],
    tasks: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    tasks_by_id: Mapping[str, TaskRecord | Mapping[str, Any]],
    *,
    archived_task_ids: set[str],
    persisted_parent: Mapping[str, Any],
    effective_cap: int,
) -> tuple[ContinuationCandidate | None, ParentContinuationAssessment]:
    # 1. Recursion guard
    if _is_auto_generated_parent(parent_raw):
        return None, ParentContinuationAssessment(
            parent_id=parent_id,
            decision="stop",
            reason="auto_generated_parent_disallowed",
        )

    # 2. Collect continuation lineage across live board, archive, and persisted history
    prefix = f"{parent_id}-CONT-"
    live_children: list[Mapping[str, Any]] = []
    for entry in tasks:
        raw = _raw_task(entry)
        child_id = str(raw.get("id") or "").strip()
        if not child_id or child_id == parent_id:
            continue
        if str(raw.get("continuation_parent") or "").strip() == parent_id or child_id.startswith(prefix):
            live_children.append(raw)

    open_children = [
        child for child in live_children
        if str(child.get("status") or "").strip().lower() not in TERMINAL_TASK_STATUSES
    ]
    archived_children_ids = {cid for cid in archived_task_ids if cid.startswith(prefix)}

    raw_created = persisted_parent.get("created_task_ids")
    persisted_created_ids = {
        str(item).strip() for item in raw_created if isinstance(item, str) and item.strip()
    } if isinstance(raw_created, (list, tuple, set)) else set()

    raw_gap_map = persisted_parent.get("gaps")
    persisted_gap_to_task = {
        str(gid).strip(): str(tid).strip()
        for gid, tid in raw_gap_map.items()
        if isinstance(gid, str) and gid.strip() and isinstance(tid, str) and tid.strip()
    } if isinstance(raw_gap_map, Mapping) else {}

    last_task_id = str(persisted_parent.get("last_task_id") or "").strip()
    last_gap_id = str(persisted_parent.get("last_gap_id") or "").strip()

    observed_auto_ids = (
        {str(child.get("id") or "").strip() for child in live_children if str(child.get("id") or "").strip()}
        | archived_children_ids
        | persisted_created_ids
        | set(persisted_gap_to_task.values())
        | ({last_task_id} if last_task_id else set())
    )
    consecutive_count = len(observed_auto_ids)

    # 3. Single open continuation guard
    if open_children:
        first_open_id = str(open_children[0].get("id") or "").strip() or None
        return None, ParentContinuationAssessment(
            parent_id=parent_id,
            decision="stop",
            reason="open_continuation_exists",
            task_id=first_open_id,
            consecutive_count=consecutive_count,
            max_consecutive_tasks=effective_cap,
        )

    # 4. Structured gaps guard
    gaps, had_invalid = parse_structured_gaps(parent_raw)
    if had_invalid or not gaps:
        return None, ParentContinuationAssessment(
            parent_id=parent_id,
            decision="stop",
            reason="no_structured_gaps",
            consecutive_count=consecutive_count,
            max_consecutive_tasks=effective_cap,
        )

    open_gaps = [gap for gap in gaps if gap.status == "open"]
    if not open_gaps:
        return None, ParentContinuationAssessment(
            parent_id=parent_id,
            decision="stop",
            reason="all_gaps_done",
            consecutive_count=consecutive_count,
            max_consecutive_tasks=effective_cap,
        )

    # 5. No-progress guard (must run BEFORE selecting the next gap)
    # Require explicit status=="done" evidence on the parent for every prior
    # continuation record (live terminal including superseded, archived, and
    # persisted history). Removing a gap or superseding a child is not progress.
    done_gap_ids = {gap.id for gap in gaps if gap.status == "done"}
    done_gap_task_ids = {continuation_task_id(parent_id, gap_id) for gap_id in done_gap_ids}
    all_gaps_by_task_id = {continuation_task_id(parent_id, gap.id): gap.id for gap in gaps}
    verified_done_task_ids: set[str] = set(done_gap_task_ids)

    for child in sorted(live_children, key=lambda item: str(item.get("id") or "").strip()):
        cid = str(child.get("id") or "").strip()
        gid = str(child.get("continuation_gap_id") or "").strip() or all_gaps_by_task_id.get(cid, "")
        if gid:
            if gid not in done_gap_ids:
                return None, ParentContinuationAssessment(
                    parent_id=parent_id,
                    decision="stop",
                    reason="gap_no_progress",
                    gap_id=gid,
                    task_id=cid or None,
                    consecutive_count=consecutive_count,
                    max_consecutive_tasks=effective_cap,
                )
            if cid:
                verified_done_task_ids.add(cid)
        elif cid and cid not in verified_done_task_ids:
            return None, ParentContinuationAssessment(
                parent_id=parent_id,
                decision="stop",
                reason="gap_no_progress",
                gap_id=None,
                task_id=cid,
                consecutive_count=consecutive_count,
                max_consecutive_tasks=effective_cap,
            )

    for gid, tid in sorted(persisted_gap_to_task.items()):
        if gid not in done_gap_ids:
            return None, ParentContinuationAssessment(
                parent_id=parent_id,
                decision="stop",
                reason="gap_no_progress",
                gap_id=gid,
                task_id=tid,
                consecutive_count=consecutive_count,
                max_consecutive_tasks=effective_cap,
            )
        verified_done_task_ids.add(tid)

    if last_gap_id:
        if last_gap_id not in done_gap_ids:
            return None, ParentContinuationAssessment(
                parent_id=parent_id,
                decision="stop",
                reason="gap_no_progress",
                gap_id=last_gap_id,
                task_id=last_task_id or None,
                consecutive_count=consecutive_count,
                max_consecutive_tasks=effective_cap,
            )
        if last_task_id:
            verified_done_task_ids.add(last_task_id)
    elif last_task_id and last_task_id not in verified_done_task_ids:
        return None, ParentContinuationAssessment(
            parent_id=parent_id,
            decision="stop",
            reason="gap_no_progress",
            gap_id=all_gaps_by_task_id.get(last_task_id),
            task_id=last_task_id,
            consecutive_count=consecutive_count,
            max_consecutive_tasks=effective_cap,
        )

    for tid in sorted(archived_children_ids | persisted_created_ids):
        if tid not in verified_done_task_ids:
            return None, ParentContinuationAssessment(
                parent_id=parent_id,
                decision="stop",
                reason="gap_no_progress",
                gap_id=all_gaps_by_task_id.get(tid),
                task_id=tid,
                consecutive_count=consecutive_count,
                max_consecutive_tasks=effective_cap,
            )

    # 6. Self-completable filter
    self_completable = [gap for gap in open_gaps if gap.requires_external is False]
    if not self_completable:
        return None, ParentContinuationAssessment(
            parent_id=parent_id,
            decision="stop",
            reason="only_external_gaps_remaining",
            consecutive_count=consecutive_count,
            max_consecutive_tasks=effective_cap,
        )

    # 7. Consecutive cap guard
    if consecutive_count >= effective_cap:
        return None, ParentContinuationAssessment(
            parent_id=parent_id,
            decision="stop",
            reason="consecutive_limit_reached",
            consecutive_count=consecutive_count,
            max_consecutive_tasks=effective_cap,
        )

    # 8. Duplicate gap guard
    live_attempted_gaps = {
        str(child.get("continuation_gap_id") or "").strip()
        for child in live_children
        if str(child.get("continuation_gap_id") or "").strip()
    }
    for gap in self_completable:
        expected_id = continuation_task_id(parent_id, gap.id)
        if expected_id in tasks_by_id:
            continue
        if expected_id in archived_task_ids:
            continue
        if gap.id in live_attempted_gaps:
            continue
        if gap.id in persisted_gap_to_task:
            continue
        candidate = ContinuationCandidate(
            parent_id=parent_id,
            gap=gap,
            task_id=expected_id,
            consecutive_count=consecutive_count,
            max_consecutive_tasks=effective_cap,
        )
        assessment = ParentContinuationAssessment(
            parent_id=parent_id,
            decision="continue",
            reason="eligible_gap",
            gap_id=gap.id,
            task_id=expected_id,
            consecutive_count=consecutive_count,
            max_consecutive_tasks=effective_cap,
        )
        return candidate, assessment

    return None, ParentContinuationAssessment(
        parent_id=parent_id,
        decision="stop",
        reason="duplicate_gap_already_attempted",
        consecutive_count=consecutive_count,
        max_consecutive_tasks=effective_cap,
    )


def plan_bounded_continuation(
    idle_summary: Mapping[str, Any] | None,
    tasks: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    tasks_by_id: Mapping[str, TaskRecord | Mapping[str, Any]],
    *,
    archived_task_ids: set[str] | frozenset[str] = frozenset(),
    persisted_history: Mapping[str, Any] | None = None,
    max_consecutive_tasks: int = 3,
) -> BoundedContinuationPlan:
    """Decide whether at most one continuation task may be created for an idle held board."""
    if idle_summary is None:
        return BoundedContinuationPlan(candidate=None, assessments=())

    effective_cap = (
        max_consecutive_tasks
        if isinstance(max_consecutive_tasks, int)
        and not isinstance(max_consecutive_tasks, bool)
        and max_consecutive_tasks > 0
        else 0
    )
    archived = {str(task_id).strip() for task_id in archived_task_ids if str(task_id).strip()}
    history = persisted_history if isinstance(persisted_history, Mapping) else {}
    assessments: list[ParentContinuationAssessment] = []

    for item in idle_summary.get("affected_tasks") or ():
        if not isinstance(item, Mapping):
            continue
        parent_id = str(item.get("id") or "").strip()
        if not parent_id:
            continue
        parent_entry = tasks_by_id.get(parent_id)
        if parent_entry is None:
            continue
        parent_raw = _raw_task(parent_entry)
        persisted_parent_raw = history.get(parent_id)
        persisted_parent = persisted_parent_raw if isinstance(persisted_parent_raw, Mapping) else {}
        candidate, assessment = _assess_parent(
            parent_id,
            parent_raw,
            tasks,
            tasks_by_id,
            archived_task_ids=archived,
            persisted_parent=persisted_parent,
            effective_cap=effective_cap,
        )
        assessments.append(assessment)
        if candidate is not None:
            return BoundedContinuationPlan(candidate=candidate, assessments=tuple(assessments))

    return BoundedContinuationPlan(candidate=None, assessments=tuple(assessments))


def build_continuation_task_spec(
    parent: Mapping[str, Any],
    candidate: ContinuationCandidate,
) -> dict[str, Any]:
    """Build the canonical assign payload for a single auto-generated continuation task."""
    gap = candidate.gap
    parent_write_scopes = parent.get("write_scopes")
    if gap.write_scopes:
        write_scopes = list(gap.write_scopes)
    elif (
        isinstance(parent_write_scopes, list)
        and all(isinstance(item, str) and item.strip() for item in parent_write_scopes)
    ):
        write_scopes = [item.strip() for item in parent_write_scopes]
    else:
        write_scopes = []

    acceptance = list(gap.acceptance) if gap.acceptance else [
        f"Close structured gap {gap.id} ({gap.title}) on parent {candidate.parent_id}",
        f"Mark continuation_gaps entry {gap.id} as done on {candidate.parent_id} once verified",
        "Complete independent same-SHA review and CI before merging to dev",
    ]
    summary_zh = gap.summary_zh or (
        f"自動續做卡（來源母卡 {candidate.parent_id}，缺口 {gap.id}）：{gap.title}。"
        "此缺口已在母卡結構化欄位標明 requires_external=false；完成後須通過獨立審查與 CI，"
        "並將母卡對應缺口標為 done。"
    )
    metadata: dict[str, Any] = {
        "task_class": "implementation",
        "auto_generated": True,
        "auto_created_by": CONTINUATION_AUTO_CREATED_BY,
        "continuation_parent": candidate.parent_id,
        "continuation_gap_id": gap.id,
        "continuation_gap_title": gap.title,
        "mutates_canonical": True,
        "external_gate": False,
    }
    if write_scopes:
        metadata["write_scopes"] = write_scopes

    return {
        "task_id": candidate.task_id,
        "title": f"[{candidate.parent_id}] 續做缺口 {gap.id}: {gap.title}",
        "summary_zh": summary_zh,
        "phase": gap.phase or str(parent.get("phase") or "Bounded Continuation"),
        "depends_on": [],
        "artifacts": list(gap.artifacts),
        "acceptance": acceptance,
        "metadata": metadata,
    }
