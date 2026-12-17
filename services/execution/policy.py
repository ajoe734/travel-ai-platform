"""FV1-EXECUTION 的純規則：Work 彙整、停止、事件順序、排程重驗、交還重讀。

此模組沒有 I/O，也不保存狀態；`engine.py` 在耐久資料列上呼叫它。
`services/workbench` 與 `services/fulfillment` 共用這裡的彙整規則，不再各自維護狀態機
（docs/sd/work-execution-contract.md §3、§4、§7）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

TERMINAL = frozenset({"DONE", "FAILED", "CANCELLED"})
UNSENT = frozenset({"NEW", "VALIDATING", "READY"})
SENT_OPEN = frozenset({"EXECUTING", "WAITING", "UNKNOWN", "VERIFYING"})
IN_FLIGHT = SENT_OPEN


@dataclass(frozen=True)
class Aggregate:
    work_status: str
    group_status: str
    waiting_reason: str | None = None
    waiting_task_ids: tuple[str, ...] = ()
    completed: tuple[str, ...] = ()
    incomplete: tuple[tuple[str, str], ...] = ()  # (item, reason)
    can_complete: bool = False


def aggregate_children(
    children: Iterable[Mapping[str, Any]],
    *,
    outstanding_obligations: Iterable[Mapping[str, Any]] = (),
    stopped: bool = False,
) -> Aggregate:
    """彙整同一 Work 的子 ACTION 與尚未履行的責任（如必要通知或供應項目）。

    每個 child 需有 `id`、`status`；選填 `label`、`required`（預設 True）、`reason`。
    只有全部必要項為 DONE 且沒有未履行必要責任時，才可 COMPLETED。
    當 `stopped=True` 時，任何已送出而未判定的項目（含 EXECUTING/VERIFYING）皆須保留等待查核。
    """
    rows = [dict(c, _is_task=True) for c in children]
    for ob in outstanding_obligations:
        raw_status = str(ob.get("status") or "WAITING").upper()
        mapped = "FAILED" if raw_status == "FAILED" else ("UNKNOWN" if raw_status == "UNKNOWN" else "WAITING")
        rows.append({
            "id": str(ob["id"]),
            "status": mapped,
            "label": str(ob.get("label") or ob["id"]),
            "required": ob.get("required", True),
            "reason": str(ob.get("reason") or raw_status),
            "_is_task": False,
        })
    required = [c for c in rows if c.get("required", True)]
    label = lambda c: str(c.get("label") or c["id"])
    done = tuple(label(c) for c in required if c["status"] == "DONE")
    open_items = tuple(
        (label(c), str(c.get("reason") or c["status"])) for c in required if c["status"] != "DONE"
    )
    if not required:
        return Aggregate("RUNNING", "EXECUTING")
    statuses = {c["status"] for c in required}
    if statuses == {"DONE"}:
        return Aggregate("COMPLETED", "DONE", completed=done, can_complete=True)

    in_flight = [c for c in required if c["status"] in IN_FLIGHT]
    if in_flight:
        if stopped:
            waiting = tuple(c["id"] for c in in_flight)
            unknown = any(c["status"] in {"UNKNOWN", "EXECUTING"} for c in in_flight)
            return Aggregate(
                "WAITING_EXTERNAL", "EXECUTING",
                "RESULT_UNKNOWN" if unknown else "KNOWN_PENDING", waiting, done, open_items,
            )
        unknown = any(c["status"] == "UNKNOWN" for c in in_flight)
        waiting = tuple(c["id"] for c in in_flight if c["status"] in {"WAITING", "UNKNOWN"})
        if waiting:
            return Aggregate(
                "WAITING_EXTERNAL", "EXECUTING",
                "RESULT_UNKNOWN" if unknown else "KNOWN_PENDING", waiting, done, open_items,
            )
        return Aggregate("RUNNING", "EXECUTING", completed=done, incomplete=open_items)
    if statuses & UNSENT:
        return Aggregate("RUNNING", "EXECUTING", completed=done, incomplete=open_items)

    # 只剩終態：沒有任何已送出而未判定的項目。
    if done:
        return Aggregate("PARTIAL", "PARTIAL", completed=done, incomplete=open_items)
    if "FAILED" in statuses:
        return Aggregate("FAILED", "FAILED", incomplete=open_items)
    return Aggregate("CANCELLED", "CANCELLED", incomplete=open_items)


# -- 停止 ---------------------------------------------------------------

@dataclass(frozen=True)
class StopPlan:
    cancel: tuple[str, ...] = ()      # 尚未送出：以條件式寫入取消
    reconcile: tuple[str, ...] = ()   # 已送出：不取消，只查核結果
    untouched: tuple[str, ...] = ()   # 已是終態


def plan_stop(tasks: Iterable[Mapping[str, Any]]) -> StopPlan:
    cancel, reconcile, untouched = [], [], []
    for task in tasks:
        if task.get("kind") == "GROUP":
            continue
        status = task["status"]
        if status in UNSENT:
            cancel.append(task["id"])
        elif status in SENT_OPEN:
            reconcile.append(task["id"])
        else:
            untouched.append(task["id"])
    return StopPlan(tuple(cancel), tuple(reconcile), tuple(untouched))


def work_status_after_stop(tasks_after: Iterable[Mapping[str, Any]]) -> str:
    """停止後的 Work 狀態：仍有已送出未定項就保持等待外部，不能直接 CANCELLED。"""
    agg = aggregate_children((c for c in tasks_after if c.get("kind") != "GROUP"), stopped=True)
    return agg.work_status


# -- 任務下一步 -----------------------------------------------------------

def next_step(task_status: str, *, has_external_ref: bool = False) -> str:
    """UNKNOWN／WAITING 只能查核；未送出才可派送；終態不重做。"""
    if task_status in TERMINAL:
        return "NONE"
    if task_status in {"UNKNOWN", "WAITING", "EXECUTING", "VERIFYING"}:
        return "RECONCILE"
    return "DISPATCH"


# -- 事件順序 -------------------------------------------------------------

def classify_event(
    task_status: str, *, event_outcome: str, event_sequence: int | None, last_sequence: int | None
) -> str:
    """回傳 APPLY／STALE／CONTRADICTION。重複 source_event_id 由 inbox 先去重。

    - 序號不新於已套用者：STALE，不重做。
    - 任務已終態：同結果 STALE；PENDING 等回退性事件 STALE；與終態矛盾的終態事件
      CONTRADICTION，需來源核對，不覆寫已有證據。
    """
    if event_sequence is not None and last_sequence is not None and event_sequence <= last_sequence:
        return "STALE"
    if task_status in TERMINAL:
        if event_outcome in {"PENDING", "UNKNOWN"}:
            return "STALE"
        mapped = {"SUCCEEDED": "DONE", "FAILED": "FAILED", "CANCELLED": "CANCELLED"}.get(event_outcome)
        return "STALE" if mapped == task_status else "CONTRADICTION"
    return "APPLY"


# -- 排程重驗 -------------------------------------------------------------

@dataclass(frozen=True)
class ScheduleDecision:
    action: str  # RECONCILE／DISPATCH／REASSESS／BLOCK
    reasons: tuple[str, ...] = ()


def revalidate_schedule(
    *,
    task_status: str,
    schedule_state: str,
    authorization_valid: bool,
    approval_hash_matches: bool,
    source_revision_current: bool,
    owner_revision_matches: bool,
    capability_available: bool = True,
) -> ScheduleDecision:
    """排程到點時重新驗證，授權、能力或版本任一不成立就不派送。

    已送出／未知／等待的項目永遠先查核（查核唯讀，不需新派送權限）。
    """
    if task_status in TERMINAL:
        return ScheduleDecision("NONE")
    if schedule_state != "SCHEDULED" or task_status in SENT_OPEN:
        return ScheduleDecision("RECONCILE")
    reasons = []
    if not authorization_valid:
        reasons.append("AUTHORIZATION_INVALID")
    if not approval_hash_matches:
        reasons.append("APPROVAL_CONTENT_CHANGED")
    if not owner_revision_matches:
        reasons.append("OWNER_REVISION_STALE")
    if not capability_available:
        reasons.append("CAPABILITY_UNAVAILABLE")
    if reasons:
        return ScheduleDecision("BLOCK", tuple(reasons))
    if not source_revision_current:
        return ScheduleDecision("REASSESS", ("SOURCE_VERSION_CHANGED",))
    return ScheduleDecision("DISPATCH")


# -- 交還重讀 -------------------------------------------------------------

@dataclass(frozen=True)
class ReturnPlan:
    merged: dict[str, Any]
    conflicts: tuple[str, ...] = field(default_factory=tuple)
    reread_required: bool = False


def plan_return_to_ai(
    *, at_takeover: Mapping[str, Any], human_current: Mapping[str, Any], ai_proposal: Mapping[str, Any]
) -> ReturnPlan:
    """交還：以人工當前成果為底，AI 只可補人工沒動過的欄位。

    `at_takeover` 是接手當下來源快照；`human_current` 是交還時重新讀到的來源。
    人工改過的欄位（與接手時不同）一律保留；AI 提案與其不同者列為衝突，不覆蓋。
    """
    merged = dict(human_current)
    conflicts = []
    for key, proposed in ai_proposal.items():
        human_changed = human_current.get(key) != at_takeover.get(key)
        if human_changed:
            if proposed != human_current.get(key):
                conflicts.append(key)
            continue
        merged[key] = proposed
    changed = any(human_current.get(k) != at_takeover.get(k) for k in set(human_current) | set(at_takeover))
    return ReturnPlan(merged, tuple(sorted(conflicts)), reread_required=changed)


def may_emit_reply(*, case_owner_revision: int, request_owner_revision: int) -> bool:
    """舊 AI 回合帶的 owner_revision 落後即不得送出（SD-W-05）。"""
    return request_owner_revision == case_owner_revision
