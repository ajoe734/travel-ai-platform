"""FV1-EXECUTION 的純規則：Work 彙整、停止、事件順序、排程重驗、交還重讀。

此模組沒有 I/O，也不保存狀態；`engine.py` 在耐久資料列上呼叫它。
`services/workbench` 與 `services/fulfillment` 共用這裡的彙整規則，不再各自維護狀態機
（docs/sd/work-execution-contract.md §3、§4、§7）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping

TERMINAL = frozenset({"DONE", "FAILED", "CANCELLED"})
UNSENT = frozenset({"NEW", "VALIDATING", "READY"})
SENT_OPEN = frozenset({"EXECUTING", "WAITING", "UNKNOWN", "VERIFYING"})
IN_FLIGHT = SENT_OPEN


LIVE_PUBLICATION_STATES = frozenset(
    {"LIVE_VERIFIED", "LIVE", "ON_SALE", "PUBLISHED_LIVE", "ACTIVE_LISTING"}
)
VALID_EVIDENCE_ENVIRONMENTS = frozenset({"PRODUCTION", "SANDBOX", "MOCK"})
_NON_CONFIRMED_BOOKING_STATES = frozenset(
    {"PENDING", "SUBMITTED", "WAITING", "UNKNOWN", "FAILED", "REJECTED", "CANCELLED", "DRAFT"}
)
_REFUND_TERMINAL_STATES = frozenset({"REFUNDED", "SUCCEEDED", "SETTLED", "COMPLETED"})
DELIVERED_NOTIFICATION_STATES = frozenset({"DELIVERED"})
ACCEPTED_NOTIFICATION_STATES = frozenset({"ACCEPTED", "DELIVERED"})
_INVALID_ID_LITERALS = frozenset(
    {"{}", "[]", "()", "null", "none", "undefined", "true", "false", "nan"}
)


def _strict_str(value: Any) -> str | None:
    """Accept only non-blank str; never stringify objects, containers, booleans, or numbers."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _clean_expected_revision(value: Any) -> str | None:
    """Expected revision from task postcondition/snapshot: accepts non-blank str or non-bool int."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _is_timestamp_present(value: Any) -> bool:
    """Accept psycopg datetime or non-blank ISO string for persisted timestamp columns."""
    if isinstance(value, datetime):
        return True
    return _strict_str(value) is not None


def validate_external_id(value: Any) -> str | None:
    """Strictly validate an external_ref / listing_id (SD §7 & VerifiedEvidence schema).

    Requires a non-blank str without whitespace/control characters, not starting with
    synthetic ``inbox:``, not an empty/placeholder container/bool/null literal, and
    containing at least one alphanumeric character.
    """
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        return None
    lower = stripped.lower()
    if lower.startswith("inbox:") or lower in _INVALID_ID_LITERALS:
        return None
    if not any(ch.isalnum() for ch in stripped):
        return None
    return stripped


def _validate_identifier_str(value: Any) -> str | None:
    """Strict non-placeholder identifier string (used for source_account / source_revision)."""
    cleaned = _strict_str(value)
    if cleaned is None:
        return None
    if cleaned.lower() in _INVALID_ID_LITERALS or not any(ch.isalnum() for ch in cleaned):
        return None
    return cleaned


def normalize_evidence_environment(value: Any) -> str | None:
    """Normalize evidence/connector environment to DB-canonical PRODUCTION/SANDBOX/MOCK."""
    raw = _strict_str(value)
    if raw is None:
        return None
    upper = raw.upper()
    if upper == "TEST":
        return "MOCK"
    if upper in VALID_EVIDENCE_ENVIRONMENTS:
        return upper
    return None


def expected_evidence_type(
    operation: str, postcondition: Mapping[str, Any] | None = None
) -> str | None:
    """Resolve the required CompletionEvidence type for an operation/postcondition."""
    pc = postcondition or {}
    explicit = _strict_str(pc.get("evidence_type"))
    if explicit is not None:
        return explicit
    op = str(operation or "")
    if op.startswith("publication."):
        return "CHANNEL_PUBLICATION_READBACK"
    if op.startswith(("booking.", "supplier.")):
        return "BOOKING_CONFIRMATION_READBACK"
    if op.startswith("refund."):
        return "REFUND_RECEIPT"
    if op.startswith("credit."):
        return "CREDIT_GRANT_VERIFIED"
    if op.startswith("notification."):
        raw_req = pc.get("delivery_requirement")
        if raw_req is None:
            return "NOTIFICATION_DELIVERED"
        req = _strict_str(raw_req)
        if req is None:
            return None
        upper = req.upper()
        if upper == "ACCEPTED":
            return "NOTIFICATION_ACCEPTED"
        if upper == "DELIVERED":
            return "NOTIFICATION_DELIVERED"
        return None
    if op.startswith("service_revision."):
        return "SERVICE_REVISION_VERIFIED"
    return None


@dataclass(frozen=True)
class PostconditionVerification:
    valid: bool
    reasons: tuple[str, ...] = ()
    evidence_type: str | None = None
    source_account: str | None = None
    environment: str | None = None
    external_ref: str | None = None
    source_revision: str | None = None


def _expected_source_revision(
    postcondition: Mapping[str, Any], snapshot: Mapping[str, Any]
) -> str | None:
    for candidate in (
        postcondition.get("expected_source_revision"),
        snapshot.get("service_version"),
        snapshot.get("resource_revision"),
    ):
        cleaned = _clean_expected_revision(candidate)
        if cleaned is not None:
            return cleaned
    return None


def _expected_account_from_snapshot(snapshot: Mapping[str, Any]) -> str | None:
    for key in ("account", "account_id", "source_account_id"):
        raw = snapshot.get(key)
        if raw is None:
            continue
        if isinstance(raw, Mapping):
            cleaned = _validate_identifier_str(raw.get("id"))
        else:
            cleaned = _validate_identifier_str(raw)
        if cleaned is not None:
            return cleaned
    return None


def verify_completion_postcondition(
    *,
    operation: str,
    postcondition: Mapping[str, Any] | None = None,
    request_snapshot: Mapping[str, Any] | None = None,
    evidence_type: str | None = None,
    source_account: Any = None,
    environment: Any = None,
    external_ref: Any = None,
    listing_id: Any = None,
    source_revision: Any = None,
    observed_sales_state: Any = None,
    channel: Any = None,
    observed_payload: Mapping[str, Any] | None = None,
    expected_account_id: Any = None,
    expected_environment: Any = None,
) -> PostconditionVerification:
    """Validate read-back/inbound evidence against the task postcondition (SD §7).

    Never treats bare CONFIRMED/SUCCEEDED or synthetic ``inbox:<id>`` references
    as sufficient proof of completion.
    """
    pc = dict(postcondition or {})
    snap = dict(request_snapshot or {})
    reasons: list[str] = []
    if observed_payload is not None and not isinstance(observed_payload, Mapping):
        reasons.append("INVALID_OBSERVED_PAYLOAD")
        payload: dict[str, Any] = {}
    else:
        payload = dict(observed_payload or {})

    req_ev_type = expected_evidence_type(operation, pc)
    provided_ev_type = _strict_str(evidence_type)
    if req_ev_type is None:
        reasons.append("UNKNOWN_POSTCONDITION_EVIDENCE_TYPE")
    elif provided_ev_type is not None and provided_ev_type != req_ev_type:
        reasons.append("EVIDENCE_TYPE_MISMATCH")

    src_account = _validate_identifier_str(source_account)
    exp_account = _validate_identifier_str(expected_account_id) or _expected_account_from_snapshot(snap)
    if src_account is None:
        reasons.append("MISSING_SOURCE_ACCOUNT")
    elif exp_account is not None and src_account != exp_account:
        reasons.append("SOURCE_ACCOUNT_MISMATCH")

    norm_env = normalize_evidence_environment(environment)
    exp_env_raw = expected_environment if expected_environment is not None else snap.get("environment")
    exp_env = normalize_evidence_environment(exp_env_raw) if exp_env_raw is not None else None
    if norm_env is None:
        reasons.append("MISSING_OR_INVALID_ENVIRONMENT")
    elif exp_env_raw is not None and exp_env is None:
        reasons.append("ENVIRONMENT_MISMATCH")
    elif exp_env is not None and norm_env != exp_env:
        reasons.append("ENVIRONMENT_MISMATCH")

    ext_provided = external_ref is not None
    clean_ext = validate_external_id(external_ref) if ext_provided else None
    if ext_provided and clean_ext is None:
        reasons.append("INVALID_EXTERNAL_REF")

    listing_provided = listing_id is not None
    payload_listing_provided = "listing_id" in payload and payload.get("listing_id") is not None
    clean_listing = validate_external_id(listing_id) if listing_provided else None
    clean_payload_listing = (
        validate_external_id(payload.get("listing_id")) if payload_listing_provided else None
    )
    if (listing_provided and clean_listing is None) or (
        payload_listing_provided and clean_payload_listing is None
    ):
        reasons.append("INVALID_LISTING_ID")
    if clean_listing is not None and clean_payload_listing is not None and clean_listing != clean_payload_listing:
        reasons.append("LISTING_ID_MISMATCH")
    resolved_listing = clean_listing or clean_payload_listing
    if clean_ext is not None and resolved_listing is not None and clean_ext != resolved_listing:
        reasons.append("LISTING_ID_MISMATCH")

    resolved_ref = clean_ext or resolved_listing
    if resolved_ref is None:
        reasons.append("MISSING_EXTERNAL_REF")
    else:
        exp_ref_raw = pc.get("listing_id") if pc.get("listing_id") is not None else pc.get("external_ref")
        if exp_ref_raw is not None:
            exp_ref = validate_external_id(exp_ref_raw)
            if exp_ref is None or resolved_ref != exp_ref:
                reasons.append("EXTERNAL_REF_MISMATCH")

    src_rev = _validate_identifier_str(source_revision)
    exp_rev = _expected_source_revision(pc, snap)
    if src_rev is None:
        reasons.append("MISSING_SOURCE_REVISION")
    elif exp_rev is not None and src_rev != exp_rev:
        reasons.append("SOURCE_REVISION_MISMATCH")

    op = str(operation or "")
    if op.startswith("publication."):
        if observed_sales_state is not None:
            raw_sales = observed_sales_state
        elif "observed_sales_state" in payload and payload.get("observed_sales_state") is not None:
            raw_sales = payload.get("observed_sales_state")
        else:
            raw_sales = payload.get("sales_state")
        sales_state = _strict_str(raw_sales)
        allowed_raw = pc.get("required_sales_states")
        allowed_states = (
            frozenset(s.strip().upper() for s in allowed_raw if isinstance(s, str) and s.strip())
            if isinstance(allowed_raw, (list, tuple, set, frozenset)) and allowed_raw
            else LIVE_PUBLICATION_STATES
        )
        if sales_state is None or sales_state.upper() not in allowed_states:
            reasons.append("MISSING_OR_INVALID_SALES_STATE")

        obs_ch = _strict_str(channel if channel is not None else payload.get("channel"))
        exp_ch = _strict_str(snap.get("channel"))
        if exp_ch is not None and obs_ch is not None and obs_ch.upper() != exp_ch.upper():
            reasons.append("CHANNEL_MISMATCH")
    elif op.startswith(("booking.", "supplier.")):
        raw_status = _strict_str(
            payload.get("booking_status")
            if "booking_status" in payload and payload.get("booking_status") is not None
            else payload.get("status")
        )
        req_status = _strict_str(pc.get("required_status"))
        if req_status is not None and (raw_status is None or raw_status.upper() != req_status.upper()):
            reasons.append("BOOKING_STATUS_MISMATCH")
        elif raw_status is not None and raw_status.upper() in _NON_CONFIRMED_BOOKING_STATES:
            reasons.append("BOOKING_STATUS_NOT_CONFIRMED")
    elif op.startswith("refund."):
        raw_status = _strict_str(
            payload.get("refund_status")
            if "refund_status" in payload and payload.get("refund_status") is not None
            else payload.get("status")
        )
        if raw_status is not None and raw_status.upper() not in _REFUND_TERMINAL_STATES:
            reasons.append("REFUND_STATUS_NOT_FINAL")
        for key in ("payment_id", "amount", "currency"):
            if key in pc and pc[key] is not None and payload.get(key) != pc[key]:
                reasons.append(f"REFUND_{key.upper()}_MISMATCH")
    elif op.startswith("notification."):
        raw_delivery = (
            payload.get("delivery_status")
            if "delivery_status" in payload and payload.get("delivery_status") is not None
            else payload.get("status")
        )
        delivery_status = _strict_str(raw_delivery)
        if req_ev_type == "NOTIFICATION_DELIVERED":
            if delivery_status is None or delivery_status.upper() not in DELIVERED_NOTIFICATION_STATES:
                reasons.append("NOTIFICATION_NOT_DELIVERED")
        elif req_ev_type == "NOTIFICATION_ACCEPTED":
            if delivery_status is None or delivery_status.upper() not in ACCEPTED_NOTIFICATION_STATES:
                reasons.append("NOTIFICATION_NOT_ACCEPTED")

    return PostconditionVerification(
        valid=not reasons,
        reasons=tuple(reasons),
        evidence_type=req_ev_type,
        source_account=src_account,
        environment=norm_env,
        external_ref=resolved_ref if not reasons else None,
        source_revision=src_rev,
    )


def verify_stored_completion_evidence(
    *,
    task: Mapping[str, Any],
    evidence: Mapping[str, Any],
    expected_account_id: Any = None,
    expected_environment: Any = None,
) -> tuple[bool, tuple[str, ...]]:
    """Verify a persisted CompletionEvidence row satisfies its task postcondition."""
    pc = task.get("postcondition") or {}
    snap = task.get("request_snapshot") or {}
    reasons: list[str] = []

    req_ev_type = expected_evidence_type(str(task.get("operation") or ""), pc)
    ev_type = _strict_str(evidence.get("evidence_type"))
    if req_ev_type is None or ev_type != req_ev_type:
        reasons.append("EVIDENCE_TYPE_MISMATCH")

    src_account = _validate_identifier_str(evidence.get("source_account"))
    exp_account = _validate_identifier_str(expected_account_id) or _expected_account_from_snapshot(snap)
    if src_account is None:
        reasons.append("MISSING_SOURCE_ACCOUNT")
    elif exp_account is not None and src_account != exp_account:
        reasons.append("SOURCE_ACCOUNT_MISMATCH")

    norm_env = normalize_evidence_environment(evidence.get("environment"))
    exp_env_raw = expected_environment if expected_environment is not None else snap.get("environment")
    exp_env = normalize_evidence_environment(exp_env_raw) if exp_env_raw is not None else None
    if norm_env is None:
        reasons.append("MISSING_OR_INVALID_ENVIRONMENT")
    elif exp_env_raw is not None and exp_env is None:
        reasons.append("ENVIRONMENT_MISMATCH")
    elif exp_env is not None and norm_env != exp_env:
        reasons.append("ENVIRONMENT_MISMATCH")

    ext_ref = validate_external_id(evidence.get("external_ref"))
    if ext_ref is None:
        reasons.append("MISSING_EXTERNAL_REF")
    else:
        exp_ref_raw = pc.get("listing_id") if pc.get("listing_id") is not None else pc.get("external_ref")
        if exp_ref_raw is not None:
            exp_ref = validate_external_id(exp_ref_raw)
            if exp_ref is None or ext_ref != exp_ref:
                reasons.append("EXTERNAL_REF_MISMATCH")

    src_rev = _validate_identifier_str(evidence.get("source_revision"))
    exp_rev = _expected_source_revision(pc, snap)
    if src_rev is None:
        reasons.append("MISSING_SOURCE_REVISION")
    elif exp_rev is not None and src_rev != exp_rev:
        reasons.append("SOURCE_REVISION_MISMATCH")

    if not _is_timestamp_present(evidence.get("verified_at")):
        reasons.append("MISSING_VERIFIED_AT")
    if not _strict_str(evidence.get("payload_hash")):
        reasons.append("MISSING_PAYLOAD_HASH")
    if not _strict_str(evidence.get("verifier_version")):
        reasons.append("MISSING_VERIFIER_VERSION")

    return (not reasons, tuple(reasons))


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
        if not (statuses & UNSENT) and all(c["status"] == "VERIFYING" for c in in_flight):
            return Aggregate("VERIFYING", "VERIFYING", completed=done, incomplete=open_items)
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
