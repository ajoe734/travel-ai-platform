"""人工接手與交還判定。純函式，不保存狀態；權威狀態與版本由呼叫端自持久層讀入並以條件更新寫回。"""
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum
from typing import Literal

from services.conversations.identity_resolution import CaseView


def _required(*values: str) -> None:
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("識別不可空白")


def _require_identifiers(values: frozenset[str], label: str) -> None:
    if type(values) is not frozenset:
        raise ValueError(f"{label}必須為 frozenset")
    _required(*values)


def _require_version(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("版本必須為非負整數")


Mode = Literal["AI", "HUMAN"]


@dataclass(frozen=True)
class HandoffState:
    """某租戶某案的權威接手狀態。version 於每次實際轉移加一；applied_event_ids 供重播辨識。"""
    tenant_id: str
    case_id: str
    mode: Mode = "AI"
    version: int = 0
    applied_event_ids: frozenset[str] = frozenset()

    def __post_init__(self):
        _required(self.tenant_id, self.case_id)
        _require_version(self.version)
        _require_identifiers(self.applied_event_ids, "已套用事件識別")
        if self.mode not in ("AI", "HUMAN"):
            raise ValueError("接手狀態不合法")


@dataclass(frozen=True)
class HandoffEvent:
    """base_version 是事件產生時所見狀態版本；晚到的舊事件因此可被辨識。"""
    tenant_id: str
    case_id: str
    event_id: str
    kind: Literal["TAKEOVER", "RETURN"]
    base_version: int

    def __post_init__(self):
        _required(self.tenant_id, self.case_id, self.event_id)
        if self.kind not in ("TAKEOVER", "RETURN"):
            raise ValueError("事件種類不合法")
        _require_version(self.base_version)


@dataclass(frozen=True)
class Transition:
    outcome: Literal["APPLIED", "DUPLICATE", "STALE", "NO_CHANGE", "REJECTED"]
    state: HandoffState  # 非 APPLIED 時為原狀態，呼叫端不寫回


def apply_event(state: HandoffState, event: HandoffEvent) -> Transition:
    """判定事件能否轉移。重播與晚到舊版本都不改變狀態，也不能恢復 AI。"""
    if (event.tenant_id, event.case_id) != (state.tenant_id, state.case_id):
        return Transition("REJECTED", state)
    if event.event_id in state.applied_event_ids:
        return Transition("DUPLICATE", state)
    if event.base_version < state.version:
        return Transition("STALE", state)
    if event.base_version > state.version:
        return Transition("REJECTED", state)
    target: Mode = "HUMAN" if event.kind == "TAKEOVER" else "AI"
    if target == state.mode:
        return Transition("NO_CHANGE", state)
    return Transition("APPLIED", replace(
        state, mode=target, version=state.version + 1,
        applied_event_ids=state.applied_event_ids | {event.event_id}))


@dataclass(frozen=True)
class AiOutput:
    """AI 擬稿（REPLY）或擬定操作（ACTION）。state_version 是產生時讀到的接手版本。
    operation_key 為 ACTION 的穩定商業操作鍵，REPLY 送出時必須為 None。"""
    tenant_id: str
    case_id: str
    kind: Literal["REPLY", "ACTION"]
    turn_id: str
    state_version: int
    operation_key: str | None = None

    def __post_init__(self):
        _required(self.tenant_id, self.case_id, self.turn_id)
        if self.kind not in ("REPLY", "ACTION"):
            raise ValueError("輸出種類不合法")
        if self.kind == "ACTION":
            _required(self.operation_key or "")
        _require_version(self.state_version)

    @property
    def is_plain_reply(self) -> bool:
        return self.kind == "REPLY" and self.operation_key is None


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: Literal[
        "OK", "TENANT_MISMATCH", "HUMAN_HANDLING", "STALE_VERSION", "CHECK_REQUIRED",
        "EVIDENCE_REQUIRED", "REPLY_HAS_OPERATION_KEY",
    ]


class _Evidence(Enum):
    OMITTED = "omitted"


def decide_output(
    state: HandoffState, output: AiOutput,
    unknown_operations: frozenset[str] | Literal[_Evidence.OMITTED] = _Evidence.OMITTED,
) -> Verdict:
    """送出前（含擬稿後、人員先接手的情況）以當下權威狀態重判；不信任輸出自帶的授權。
    unknown_operations 由呼叫端自執行層讀入結果未知的 operation key。ACTION 未取得清單時禁止送出。"""
    if (output.tenant_id, output.case_id) != (state.tenant_id, state.case_id):
        return Verdict(False, "TENANT_MISMATCH")
    if state.mode == "HUMAN":
        return Verdict(False, "HUMAN_HANDLING")
    if output.state_version != state.version:
        return Verdict(False, "STALE_VERSION")
    if unknown_operations is not _Evidence.OMITTED:
        _require_identifiers(unknown_operations, "未知操作識別")
    if output.is_plain_reply:
        return Verdict(True, "OK")
    if output.kind == "REPLY":
        return Verdict(False, "REPLY_HAS_OPERATION_KEY")
    if unknown_operations is _Evidence.OMITTED:
        return Verdict(False, "EVIDENCE_REQUIRED")
    if output.operation_key in unknown_operations:
        return Verdict(False, "CHECK_REQUIRED")
    return Verdict(True, "OK")


@dataclass(frozen=True)
class ContextItem:
    ref: str
    kind: Literal["ORDER", "WORK", "NOTE"]
    confirmed: bool

    def __post_init__(self):
        _required(self.ref)
        if self.kind not in ("ORDER", "WORK", "NOTE"):
            raise ValueError("上下文種類不合法")
        if type(self.confirmed) is not bool:
            raise ValueError("確認值必須為布林值")


@dataclass(frozen=True)
class ResumePlan:
    """交還後的接續內容。原訊息不改寫；pending_checks 是仍須先查核的未知操作。"""
    context: tuple[ContextItem, ...]
    pending_checks: tuple[str, ...]


def resume_plan(
    state: HandoffState,
    items: tuple[ContextItem, ...],
    unknown_operations: frozenset[str],
    visible_view: Callable[[], CaseView | None],
) -> ResumePlan | None:
    """交還（mode 為 AI）後，只留已確認且 visible_view（如 IdentityResolver.current_view）
    當下仍可見的訂單與工作；NOTE 僅保留已確認者。仍為人員處理或不可見案件回傳 None。"""
    if state.mode != "AI" or state.version == 0:
        return None
    view = visible_view()
    if type(view) is not CaseView or (view.tenant_id, view.case_id) != (state.tenant_id, state.case_id):
        return None
    _require_identifiers(unknown_operations, "未知操作識別")
    visible = {"ORDER": view.order_ids, "WORK": view.work_ids}
    kept = tuple(
        item for item in items
        if item.confirmed is True and (item.kind == "NOTE" or item.ref in visible[item.kind]))
    return ResumePlan(kept, tuple(sorted(unknown_operations)))
