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
TRUSTED_CORRELATION_EVENTS = frozenset({
    "execution.dispatch_started",
    "execution.correlation_verified",
    "execution.waiting_external",
    "execution.result_unknown",
    "execution.verified",
})
_BOUND_CONTEXT_KEYS = (
    "bound_account_id",
    "bound_environment",
    "bound_contract_version",
    "bound_api_product_version",
)


def extract_task_correlation_context(
    *,
    target_task_id: str,
    events: Iterable[Mapping[str, Any]],
    trusted_obs_refs: Mapping[str, Iterable[str]] | None = None,
    evidence_rows: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Derive a task's correlation anchors from trusted events, observations, and evidence.

    Runs two chronological passes:
    1. Establish authoritative anchors first from ``execution.dispatch_started`` (token),
       ``execution.correlation_verified`` (repaired token/ref and superseded refs),
       ``execution.verified`` (verified ref/submission_ref/token), and verified
       ``execution.waiting_external`` flags (``ref_verified`` / ``reconciliation_token_verified``).
       First non-conflicting authoritative owner wins, so legacy polluted or later forged
       events can never hijack an authoritative anchor.
    2. Replay all trusted events chronologically for fallback anchors (for legacy records),
       waiting/bound context, and ``allowed_mapped_external_refs``. Conflicting or superseded
       refs/tokens are skipped and never poison sibling ``other_task_*`` sets.
    """
    events_list = list(events)
    target_tid = str(target_task_id)
    anchor_ref_by_task: dict[str, str] = {}
    anchor_token_by_task: dict[str, str] = {}
    ref_owner: dict[str, str] = {}
    token_owner: dict[str, str] = {}
    verified_ref_tasks: set[str] = set()
    verified_token_tasks: set[str] = set()
    polluted_refs_by_task: dict[str, set[str]] = {}
    other_refs: set[str] = set()
    other_tokens: set[str] = set()
    allowed_mapped: set[str] = set()
    waiting_on: Any = None
    bound_fields: dict[str, Any] = {}

    # Pass 1: authoritative anchors only.
    for ev in events_list:
        ev_type = ev.get("event_type")
        p = ev.get("payload") or {}
        ev_tid = str(p.get("task_id") or "")
        if not ev_tid:
            continue
        if ev_type == "execution.dispatch_started":
            clean_tok = _strict_str(p.get("reconciliation_token"))
            if (
                clean_tok is not None
                and ev_tid not in anchor_token_by_task
                and (clean_tok not in token_owner or token_owner[clean_tok] == ev_tid)
            ):
                anchor_token_by_task[ev_tid] = clean_tok
                token_owner[clean_tok] = ev_tid
                verified_token_tasks.add(ev_tid)
        elif ev_type == "execution.correlation_verified":
            clean_tok = _strict_str(p.get("reconciliation_token"))
            clean_ref = validate_external_id(p.get("external_reference"))
            sup_ref = validate_external_id(p.get("superseded_external_reference"))
            raw_mapped = p.get("mapped_external_references")
            mapped_refs = (
                tuple(
                    dict.fromkeys(
                        m for m in (validate_external_id(x) for x in raw_mapped) if m is not None
                    )
                )
                if isinstance(raw_mapped, (list, tuple))
                else ()
            )
            tok_conflict = clean_tok is not None and (
                (ev_tid in anchor_token_by_task and anchor_token_by_task[ev_tid] != clean_tok)
                or (clean_tok in token_owner and token_owner[clean_tok] != ev_tid)
            )
            ref_conflict = clean_ref is not None and (
                (ev_tid in anchor_ref_by_task and anchor_ref_by_task[ev_tid] != clean_ref)
                or (clean_ref in ref_owner and ref_owner[clean_ref] != ev_tid)
            )
            if not ref_conflict:
                for m_ref in mapped_refs:
                    if m_ref in ref_owner and ref_owner[m_ref] != ev_tid:
                        ref_conflict = True
                        break
            if tok_conflict or ref_conflict:
                continue
            if clean_tok is not None and ev_tid not in anchor_token_by_task:
                anchor_token_by_task[ev_tid] = clean_tok
                token_owner[clean_tok] = ev_tid
                verified_token_tasks.add(ev_tid)
            if clean_ref is not None and ev_tid not in anchor_ref_by_task:
                anchor_ref_by_task[ev_tid] = clean_ref
                ref_owner[clean_ref] = ev_tid
                verified_ref_tasks.add(ev_tid)
            for m_ref in mapped_refs:
                if m_ref not in ref_owner:
                    ref_owner[m_ref] = ev_tid
            if sup_ref is not None and sup_ref != anchor_ref_by_task.get(ev_tid):
                polluted_refs_by_task.setdefault(ev_tid, set()).add(sup_ref)
        elif ev_type == "execution.verified":
            clean_tok = _strict_str(p.get("reconciliation_token"))
            clean_ref = validate_external_id(p.get("external_reference"))
            sub_ref = validate_external_id(p.get("submission_ref"))
            anchor_candidate = sub_ref if sub_ref is not None else clean_ref
            tok_conflict = clean_tok is not None and (
                (ev_tid in anchor_token_by_task and anchor_token_by_task[ev_tid] != clean_tok)
                or (clean_tok in token_owner and token_owner[clean_tok] != ev_tid)
            )
            ref_conflict = False
            if anchor_candidate is not None and (
                (ev_tid in anchor_ref_by_task and anchor_ref_by_task[ev_tid] != anchor_candidate)
                or (anchor_candidate in ref_owner and ref_owner[anchor_candidate] != ev_tid)
            ):
                ref_conflict = True
            if clean_ref is not None and clean_ref in ref_owner and ref_owner[clean_ref] != ev_tid:
                ref_conflict = True
            if tok_conflict or ref_conflict:
                continue
            if clean_tok is not None and ev_tid not in anchor_token_by_task:
                anchor_token_by_task[ev_tid] = clean_tok
                token_owner[clean_tok] = ev_tid
                verified_token_tasks.add(ev_tid)
            if anchor_candidate is not None and ev_tid not in anchor_ref_by_task:
                anchor_ref_by_task[ev_tid] = anchor_candidate
                ref_owner[anchor_candidate] = ev_tid
                verified_ref_tasks.add(ev_tid)
            if clean_ref is not None and clean_ref not in ref_owner:
                ref_owner[clean_ref] = ev_tid
        elif ev_type == "execution.waiting_external" and (
            p.get("ref_verified") is True or p.get("reconciliation_token_verified") is True
        ):
            clean_tok = _strict_str(p.get("reconciliation_token"))
            clean_ref = validate_external_id(p.get("external_reference"))
            tok_conflict = clean_tok is not None and (
                (ev_tid in anchor_token_by_task and anchor_token_by_task[ev_tid] != clean_tok)
                or (clean_tok in token_owner and token_owner[clean_tok] != ev_tid)
            )
            ref_conflict = clean_ref is not None and (
                (ev_tid in anchor_ref_by_task and anchor_ref_by_task[ev_tid] != clean_ref)
                or (clean_ref in ref_owner and ref_owner[clean_ref] != ev_tid)
            )
            if tok_conflict or ref_conflict:
                continue
            if p.get("reconciliation_token_verified") is True and clean_tok is not None and ev_tid not in anchor_token_by_task:
                anchor_token_by_task[ev_tid] = clean_tok
                token_owner[clean_tok] = ev_tid
                verified_token_tasks.add(ev_tid)
            if p.get("ref_verified") is True and clean_ref is not None and ev_tid not in anchor_ref_by_task:
                anchor_ref_by_task[ev_tid] = clean_ref
                ref_owner[clean_ref] = ev_tid
                verified_ref_tasks.add(ev_tid)
        elif ev_type == "execution.inbound_event_applied" and p.get("outcome") == "SUCCEEDED":
            clean_ref = validate_external_id(p.get("external_ref"))
            sub_ref = validate_external_id(p.get("submission_ref"))
            anchor_candidate = sub_ref if sub_ref is not None else clean_ref
            ref_conflict = False
            if anchor_candidate is not None and (
                (ev_tid in anchor_ref_by_task and anchor_ref_by_task[ev_tid] != anchor_candidate)
                or (anchor_candidate in ref_owner and ref_owner[anchor_candidate] != ev_tid)
            ):
                ref_conflict = True
            if clean_ref is not None and clean_ref in ref_owner and ref_owner[clean_ref] != ev_tid:
                ref_conflict = True
            if ref_conflict:
                continue
            if anchor_candidate is not None and ev_tid not in anchor_ref_by_task:
                anchor_ref_by_task[ev_tid] = anchor_candidate
                ref_owner[anchor_candidate] = ev_tid
                verified_ref_tasks.add(ev_tid)
            if clean_ref is not None and clean_ref not in ref_owner:
                ref_owner[clean_ref] = ev_tid

    # Pass 2: chronological replay for fallback anchors, bound context, and mapped refs.
    for ev in events_list:
        ev_type = ev.get("event_type")
        p = ev.get("payload") or {}
        ev_tid = str(p.get("task_id") or "")
        if not ev_tid:
            continue
        if ev_type in TRUSTED_CORRELATION_EVENTS:
            clean_ref = validate_external_id(p.get("external_reference"))
            clean_tok = _strict_str(p.get("reconciliation_token"))
            tok_conflict = clean_tok is not None and (
                (ev_tid in anchor_token_by_task and anchor_token_by_task[ev_tid] != clean_tok)
                or (clean_tok in token_owner and token_owner[clean_tok] != ev_tid)
            )
            ref_conflict = False
            if clean_ref is not None:
                if clean_ref in ref_owner and ref_owner[clean_ref] != ev_tid:
                    ref_conflict = True
                elif (
                    ev_type != "execution.verified"
                    and ev_tid in anchor_ref_by_task
                    and anchor_ref_by_task[ev_tid] != clean_ref
                ):
                    ref_conflict = True
            if ev_type == "execution.verified":
                sub_ref = validate_external_id(p.get("submission_ref"))
                if sub_ref is not None and (
                    (sub_ref in ref_owner and ref_owner[sub_ref] != ev_tid)
                    or (ev_tid in anchor_ref_by_task and anchor_ref_by_task[ev_tid] != sub_ref)
                ):
                    ref_conflict = True

            if tok_conflict or ref_conflict:
                if clean_ref is not None and anchor_ref_by_task.get(ev_tid) != clean_ref:
                    polluted_refs_by_task.setdefault(ev_tid, set()).add(clean_ref)
                continue

            if clean_ref is not None:
                if ev_tid not in anchor_ref_by_task:
                    anchor_ref_by_task[ev_tid] = clean_ref
                    ref_owner[clean_ref] = ev_tid
                if ev_tid == target_tid:
                    if ev_type == "execution.verified":
                        allowed_mapped.add(clean_ref)
                else:
                    other_refs.add(clean_ref)
            if ev_type == "execution.correlation_verified" and ev_tid != target_tid:
                raw_mapped = p.get("mapped_external_references")
                if isinstance(raw_mapped, (list, tuple)):
                    for m_raw in raw_mapped:
                        m_ref = validate_external_id(m_raw)
                        if m_ref is not None and ref_owner.get(m_ref) != target_tid:
                            other_refs.add(m_ref)
            if clean_tok is not None:
                if ev_tid not in anchor_token_by_task:
                    anchor_token_by_task[ev_tid] = clean_tok
                    token_owner[clean_tok] = ev_tid
                if ev_tid != target_tid:
                    other_tokens.add(clean_tok)
            if ev_tid == target_tid:
                if p.get("waiting_on") is not None:
                    waiting_on = p["waiting_on"]
                for key in _BOUND_CONTEXT_KEYS:
                    if p.get(key) is not None and key not in bound_fields:
                        bound_fields[key] = p[key]
        elif ev_type == "execution.inbound_event_applied" and p.get("outcome") == "SUCCEEDED":
            clean_applied = validate_external_id(p.get("external_ref"))
            clean_sub = validate_external_id(p.get("submission_ref"))
            if clean_applied is not None:
                if ev_tid == target_tid:
                    allowed_mapped.add(clean_applied)
                elif ref_owner.get(clean_applied) != target_tid:
                    other_refs.add(clean_applied)
            if clean_sub is not None and ev_tid != target_tid and ref_owner.get(clean_sub) != target_tid:
                other_refs.add(clean_sub)

    for obs_tid_raw, refs in (trusted_obs_refs or {}).items():
        obs_tid = str(obs_tid_raw)
        polluted = polluted_refs_by_task.get(obs_tid, ())
        for raw in refs:
            clean = validate_external_id(raw)
            if clean is None or clean in polluted:
                continue
            if obs_tid == target_tid:
                if target_tid not in anchor_ref_by_task and (
                    clean not in ref_owner or ref_owner[clean] == target_tid
                ):
                    anchor_ref_by_task[target_tid] = clean
                    ref_owner[clean] = target_tid
            elif ref_owner.get(clean) != target_tid:
                other_refs.add(clean)

    for row in evidence_rows:
        tid_ref = row.get("task_id")
        if tid_ref is None:
            continue
        row_tid = str(tid_ref["id"] if isinstance(tid_ref, Mapping) else tid_ref)
        if row_tid and row_tid != target_tid:
            clean = validate_external_id(row.get("external_ref"))
            if clean is not None and ref_owner.get(clean) != target_tid:
                other_refs.add(clean)

    for tid, ref in anchor_ref_by_task.items():
        if tid != target_tid:
            other_refs.add(ref)
    for tid, tok in anchor_token_by_task.items():
        if tid != target_tid:
            other_tokens.add(tok)

    result: dict[str, Any] = {
        "external_reference": anchor_ref_by_task.get(target_tid),
        "reconciliation_token": anchor_token_by_task.get(target_tid),
        "other_task_external_refs": tuple(sorted(other_refs)),
        "other_task_reconciliation_tokens": tuple(sorted(other_tokens)),
        "allowed_mapped_external_refs": tuple(sorted(allowed_mapped)),
        "external_reference_verified": target_tid in verified_ref_tasks,
        "reconciliation_token_verified": target_tid in verified_token_tasks,
        "external_ref_owners": dict(ref_owner),
        "verified_external_ref_tasks": tuple(sorted(verified_ref_tasks)),
    }
    if waiting_on is not None:
        result["waiting_on"] = waiting_on
    result.update(bound_fields)
    return result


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


def extract_submission_ref(
    payload: Mapping[str, Any] | None, *, submission_ref: Any = None
) -> str | None:
    """Extract a single consistent submission/operation/dispatch ref from explicit args/payload."""
    candidates: list[str] = []
    if submission_ref is not None:
        clean_sub = validate_external_id(submission_ref)
        if clean_sub is None:
            return None
        candidates.append(clean_sub)
    if isinstance(payload, Mapping):
        for key in ("submission_ref", "operation_ref", "dispatch_ref"):
            if key in payload and payload.get(key) is not None:
                clean_p_sub = validate_external_id(payload.get(key))
                if clean_p_sub is None:
                    return None
                candidates.append(clean_p_sub)
    if len(set(candidates)) > 1:
        return None
    return candidates[0] if candidates else None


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


def _canonical_evidence_type_for_operation(
    operation: str, postcondition: Mapping[str, Any] | None = None
) -> tuple[str | None, bool]:
    """Return ``(canonical_evidence_type, is_known_operation)``.

    The operation family (and notification ``delivery_requirement``) is authoritative;
    caller-supplied ``postcondition["evidence_type"]`` can never override or downgrade it.
    """
    pc = postcondition or {}
    op = str(operation or "")
    if op.startswith("publication."):
        return "CHANNEL_PUBLICATION_READBACK", True
    if op.startswith(("booking.", "supplier.")):
        return "BOOKING_CONFIRMATION_READBACK", True
    if op.startswith("refund."):
        return "REFUND_RECEIPT", True
    if op.startswith("credit."):
        return "CREDIT_GRANT_VERIFIED", True
    if op.startswith("notification."):
        raw_req = pc.get("delivery_requirement")
        if raw_req is None:
            return "NOTIFICATION_DELIVERED", True
        req = _strict_str(raw_req)
        if req is None:
            return None, True
        upper = req.upper()
        if upper == "ACCEPTED":
            return "NOTIFICATION_ACCEPTED", True
        if upper == "DELIVERED":
            return "NOTIFICATION_DELIVERED", True
        return None, True
    if op.startswith("service_revision."):
        return "SERVICE_REVISION_VERIFIED", True
    return None, False


def _has_postcondition_evidence_type_conflict(
    operation: str, postcondition: Mapping[str, Any] | None = None
) -> bool:
    pc = postcondition or {}
    if "evidence_type" not in pc or pc.get("evidence_type") is None:
        return False
    explicit = _strict_str(pc.get("evidence_type"))
    if explicit is None:
        return True
    canonical, is_known = _canonical_evidence_type_for_operation(operation, pc)
    if is_known:
        return canonical is None or explicit != canonical
    return False


def expected_evidence_type(
    operation: str, postcondition: Mapping[str, Any] | None = None
) -> str | None:
    """Resolve the required CompletionEvidence type for an operation/postcondition.

    For known operations, ``operation`` and ``delivery_requirement`` decide the required
    type; a conflicting ``postcondition["evidence_type"]`` returns ``None`` (fail-closed).
    """
    pc = postcondition or {}
    canonical, is_known = _canonical_evidence_type_for_operation(operation, pc)
    if "evidence_type" in pc and pc.get("evidence_type") is not None:
        explicit = _strict_str(pc.get("evidence_type"))
        if explicit is None:
            return None
        if is_known:
            return canonical if (canonical is not None and explicit == canonical) else None
        return explicit
    return canonical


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


def _verify_channel_binding(
    *,
    postcondition: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    channel: Any,
    payload: Mapping[str, Any],
    require_channel: bool,
) -> list[str]:
    """Verify publication channel without letting outer channel mask inner payload."""
    reasons: list[str] = []
    outer_provided = channel is not None
    payload_provided = "channel" in payload and payload.get("channel") is not None
    clean_outer = _strict_str(channel) if outer_provided else None
    clean_payload = _strict_str(payload.get("channel")) if payload_provided else None
    if (outer_provided and clean_outer is None) or (payload_provided and clean_payload is None):
        reasons.append("CHANNEL_MISMATCH")
    if clean_outer is not None and clean_payload is not None and clean_outer.upper() != clean_payload.upper():
        reasons.append("CHANNEL_MISMATCH")

    obs_ch = clean_outer or clean_payload

    snap_ch_provided = "channel" in snapshot and snapshot.get("channel") is not None
    pc_ch_provided = "channel" in postcondition and postcondition.get("channel") is not None
    snap_ch = _strict_str(snapshot.get("channel")) if snap_ch_provided else None
    pc_ch = _strict_str(postcondition.get("channel")) if pc_ch_provided else None
    if (snap_ch_provided and snap_ch is None) or (pc_ch_provided and pc_ch is None):
        reasons.append("CHANNEL_MISMATCH")
    if snap_ch is not None and pc_ch is not None and snap_ch.upper() != pc_ch.upper():
        reasons.append("CHANNEL_MISMATCH")
    exp_ch = pc_ch or snap_ch

    if exp_ch is not None:
        if obs_ch is None:
            if require_channel:
                reasons.append("MISSING_CHANNEL")
        elif obs_ch.upper() != exp_ch.upper():
            reasons.append("CHANNEL_MISMATCH")
    return reasons


def _verify_operation_correlation(
    *,
    external_ref: Any = None,
    listing_id: Any = None,
    submission_ref: Any = None,
    reconciliation_token: Any = None,
    business_key: Any = None,
    payload: Mapping[str, Any],
    expected_external_ref: Any = None,
    expected_reconciliation_token: Any = None,
    expected_business_key: Any = None,
    other_task_external_refs: Iterable[str] = (),
    other_task_reconciliation_tokens: Iterable[str] = (),
    require_ref: bool,
    require_correlation_when_bound: bool,
) -> tuple[list[str], str | None, str | None, str | None]:
    """Validate external identifiers & operation correlation (SD connector-result §5).

    Returns ``(reasons, resolved_ref, clean_ext, resolved_listing)``.
    Preserves legal ``submission_ref -> listing_id`` mapping when ``external_ref``
    matches the persisted ``expected_external_ref`` (or when ``submission_ref`` /
    ``reconciliation_token`` / ``business_key`` correlates to the persisted task).
    """
    reasons: list[str] = []

    exp_dispatch_ref = validate_external_id(expected_external_ref) if expected_external_ref is not None else None
    exp_recon = _strict_str(expected_reconciliation_token) if expected_reconciliation_token is not None else None
    exp_bkey = _strict_str(expected_business_key) if expected_business_key is not None else None
    other_refs = {
        r for r in (validate_external_id(x) for x in other_task_external_refs) if r is not None
    }
    other_tokens = {
        t for t in (_strict_str(x) for x in other_task_reconciliation_tokens) if t is not None
    }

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

    sub_candidates: list[str] = []
    if submission_ref is not None:
        clean_sub = validate_external_id(submission_ref)
        if clean_sub is None:
            reasons.append("INVALID_OPERATION_CORRELATION")
        else:
            sub_candidates.append(clean_sub)
    for key in ("submission_ref", "operation_ref", "dispatch_ref"):
        if key in payload and payload.get(key) is not None:
            clean_p_sub = validate_external_id(payload.get(key))
            if clean_p_sub is None:
                reasons.append("INVALID_OPERATION_CORRELATION")
            else:
                sub_candidates.append(clean_p_sub)
    if len(set(sub_candidates)) > 1:
        reasons.append("OPERATION_CORRELATION_MISMATCH")
    obs_submission_ref = sub_candidates[0] if sub_candidates else None

    recon_candidates: list[str] = []
    if reconciliation_token is not None:
        clean_recon = _strict_str(reconciliation_token)
        if clean_recon is None:
            reasons.append("INVALID_OPERATION_CORRELATION")
        else:
            recon_candidates.append(clean_recon)
    if "reconciliation_token" in payload and payload.get("reconciliation_token") is not None:
        clean_p_recon = _strict_str(payload.get("reconciliation_token"))
        if clean_p_recon is None:
            reasons.append("INVALID_OPERATION_CORRELATION")
        else:
            recon_candidates.append(clean_p_recon)
    if len(set(recon_candidates)) > 1:
        reasons.append("RECONCILIATION_TOKEN_MISMATCH")
        reasons.append("OPERATION_CORRELATION_MISMATCH")
    obs_recon_token = recon_candidates[0] if recon_candidates else None

    bkey_candidates: list[str] = []
    if business_key is not None:
        clean_bkey = _strict_str(business_key)
        if clean_bkey is None:
            reasons.append("INVALID_OPERATION_CORRELATION")
        else:
            bkey_candidates.append(clean_bkey)
    if "business_key" in payload and payload.get("business_key") is not None:
        clean_p_bkey = _strict_str(payload.get("business_key"))
        if clean_p_bkey is None:
            reasons.append("INVALID_OPERATION_CORRELATION")
        else:
            bkey_candidates.append(clean_p_bkey)
    if len(set(bkey_candidates)) > 1:
        reasons.append("OPERATION_CORRELATION_MISMATCH")
    obs_business_key = bkey_candidates[0] if bkey_candidates else None

    # Cross-task external ref rejection
    if (clean_ext is not None and clean_ext in other_refs) or (
        resolved_listing is not None and resolved_listing in other_refs
    ):
        reasons.append("EXTERNAL_REF_MISMATCH")
        reasons.append("OPERATION_CORRELATION_MISMATCH")
    if obs_submission_ref is not None and obs_submission_ref in other_refs:
        reasons.append("OPERATION_CORRELATION_MISMATCH")

    # Explicit correlation mismatches against persisted task context
    if obs_submission_ref is not None and exp_dispatch_ref is not None and obs_submission_ref != exp_dispatch_ref:
        reasons.append("OPERATION_CORRELATION_MISMATCH")
    for tok_candidate in recon_candidates:
        if tok_candidate in other_tokens or (exp_recon is not None and tok_candidate != exp_recon):
            reasons.append("RECONCILIATION_TOKEN_MISMATCH")
            reasons.append("OPERATION_CORRELATION_MISMATCH")
    if obs_business_key is not None and exp_bkey is not None and obs_business_key != exp_bkey:
        reasons.append("OPERATION_CORRELATION_MISMATCH")

    # Legal submission -> listing mapping:
    # external_ref == persisted dispatch/submission ref, while listing_id is the new channel listing ID.
    submission_to_listing = False
    if clean_ext is not None and resolved_listing is not None and clean_ext != resolved_listing:
        if exp_dispatch_ref is not None and clean_ext == exp_dispatch_ref:
            if obs_submission_ref is not None and obs_submission_ref != clean_ext:
                reasons.append("OPERATION_CORRELATION_MISMATCH")
            else:
                submission_to_listing = True
        else:
            reasons.append("LISTING_ID_MISMATCH")

    resolved_ref = resolved_listing if submission_to_listing else (clean_ext or resolved_listing)
    if require_ref and resolved_ref is None:
        reasons.append("MISSING_EXTERNAL_REF")

    has_bound_correlation = (exp_dispatch_ref is not None) or (exp_recon is not None)
    if has_bound_correlation:
        provided_any_corr = any(
            v is not None
            for v in (clean_ext, resolved_listing, obs_submission_ref, obs_recon_token, obs_business_key)
        )
        matched_dispatch_ref = (
            exp_dispatch_ref is not None
            and (
                clean_ext == exp_dispatch_ref
                or resolved_listing == exp_dispatch_ref
                or obs_submission_ref == exp_dispatch_ref
            )
        )
        matched_recon = exp_recon is not None and obs_recon_token == exp_recon
        matched_bkey = exp_bkey is not None and obs_business_key == exp_bkey
        correlated = matched_dispatch_ref or matched_recon or matched_bkey

        if not provided_any_corr:
            if require_correlation_when_bound:
                reasons.append("MISSING_OPERATION_CORRELATION")
        elif not correlated:
            reasons.append("OPERATION_CORRELATION_MISMATCH")
            if exp_dispatch_ref is not None and clean_ext is not None and clean_ext != exp_dispatch_ref:
                reasons.append("EXTERNAL_REF_MISMATCH")

    return list(dict.fromkeys(reasons)), resolved_ref, clean_ext, resolved_listing


def verify_inbound_source_and_correlation(
    *,
    operation: str,
    postcondition: Mapping[str, Any] | None = None,
    request_snapshot: Mapping[str, Any] | None = None,
    source_account: Any = None,
    environment: Any = None,
    external_ref: Any = None,
    listing_id: Any = None,
    submission_ref: Any = None,
    reconciliation_token: Any = None,
    business_key: Any = None,
    channel: Any = None,
    observed_payload: Mapping[str, Any] | None = None,
    expected_account_id: Any = None,
    expected_environment: Any = None,
    expected_external_ref: Any = None,
    expected_reconciliation_token: Any = None,
    expected_business_key: Any = None,
    other_task_external_refs: Iterable[str] = (),
    other_task_reconciliation_tokens: Iterable[str] = (),
) -> tuple[str, ...]:
    """Fail-closed source & operation correlation check for non-SUCCEEDED inbound events.

    Prevents unauthenticated/unattributed FAILED/CANCELLED/PENDING/UNKNOWN events
    (e.g. NULL connector_account_id or missing external correlation) from changing
    task state or advancing ``source_sequence``.
    """
    pc = dict(postcondition or {})
    snap = dict(request_snapshot or {})
    reasons: list[str] = []
    if observed_payload is not None and not isinstance(observed_payload, Mapping):
        reasons.append("INVALID_OBSERVED_PAYLOAD")
        payload: dict[str, Any] = {}
    else:
        payload = dict(observed_payload or {})

    exp_account = _validate_identifier_str(expected_account_id) or _expected_account_from_snapshot(snap)
    src_provided = source_account is not None
    src_account = _validate_identifier_str(source_account) if src_provided else None
    if exp_account is not None:
        if not src_provided:
            reasons.append("MISSING_SOURCE_ACCOUNT")
        elif src_account is None or src_account != exp_account:
            reasons.append("SOURCE_ACCOUNT_MISMATCH")
    elif src_provided and src_account is None:
        reasons.append("SOURCE_ACCOUNT_MISMATCH")

    norm_env = normalize_evidence_environment(environment)
    exp_env_raw = expected_environment if expected_environment is not None else snap.get("environment")
    exp_env = normalize_evidence_environment(exp_env_raw) if exp_env_raw is not None else None
    if exp_env_raw is not None:
        if norm_env is None or exp_env is None or norm_env != exp_env:
            reasons.append("ENVIRONMENT_MISMATCH")
    elif environment is not None and norm_env is None:
        reasons.append("ENVIRONMENT_MISMATCH")

    corr_reasons, _resolved_ref, _clean_ext, _resolved_listing = _verify_operation_correlation(
        external_ref=external_ref,
        listing_id=listing_id,
        submission_ref=submission_ref,
        reconciliation_token=reconciliation_token,
        business_key=business_key,
        payload=payload,
        expected_external_ref=expected_external_ref,
        expected_reconciliation_token=expected_reconciliation_token,
        expected_business_key=expected_business_key,
        other_task_external_refs=other_task_external_refs,
        other_task_reconciliation_tokens=other_task_reconciliation_tokens,
        require_ref=False,
        require_correlation_when_bound=True,
    )
    reasons.extend(corr_reasons)

    if str(operation or "").startswith("publication."):
        reasons.extend(
            _verify_channel_binding(
                postcondition=pc,
                snapshot=snap,
                channel=channel,
                payload=payload,
                require_channel=False,
            )
        )

    return tuple(dict.fromkeys(reasons))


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
    submission_ref: Any = None,
    reconciliation_token: Any = None,
    business_key: Any = None,
    expected_external_ref: Any = None,
    expected_reconciliation_token: Any = None,
    expected_business_key: Any = None,
    other_task_external_refs: Iterable[str] = (),
    other_task_reconciliation_tokens: Iterable[str] = (),
) -> PostconditionVerification:
    """Validate read-back/inbound evidence against the task postcondition (SD §7).

    Never treats bare CONFIRMED/SUCCEEDED, synthetic ``inbox:<id>`` references,
    cross-channel/uncorrelated receipts, or conflicting ``postcondition.evidence_type``
    overrides as sufficient proof of completion.
    """
    pc = dict(postcondition or {})
    snap = dict(request_snapshot or {})
    reasons: list[str] = []
    if observed_payload is not None and not isinstance(observed_payload, Mapping):
        reasons.append("INVALID_OBSERVED_PAYLOAD")
        payload: dict[str, Any] = {}
    else:
        payload = dict(observed_payload or {})

    canonical_ev_type, _is_known_op = _canonical_evidence_type_for_operation(operation, pc)
    has_pc_conflict = _has_postcondition_evidence_type_conflict(operation, pc)
    if has_pc_conflict:
        reasons.append("POSTCONDITION_EVIDENCE_TYPE_CONFLICT")

    req_ev_type = expected_evidence_type(operation, pc)
    ev_type_provided = evidence_type is not None
    provided_ev_type = _strict_str(evidence_type) if ev_type_provided else None
    if req_ev_type is None:
        if not has_pc_conflict:
            reasons.append("UNKNOWN_POSTCONDITION_EVIDENCE_TYPE")
    elif ev_type_provided and (provided_ev_type is None or provided_ev_type != req_ev_type):
        reasons.append("EVIDENCE_TYPE_MISMATCH")
    if (
        ev_type_provided
        and canonical_ev_type is not None
        and provided_ev_type is not None
        and provided_ev_type != canonical_ev_type
    ):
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

    corr_reasons, resolved_ref, _clean_ext, _resolved_listing = _verify_operation_correlation(
        external_ref=external_ref,
        listing_id=listing_id,
        submission_ref=submission_ref,
        reconciliation_token=reconciliation_token,
        business_key=business_key,
        payload=payload,
        expected_external_ref=expected_external_ref,
        expected_reconciliation_token=expected_reconciliation_token,
        expected_business_key=expected_business_key,
        other_task_external_refs=other_task_external_refs,
        other_task_reconciliation_tokens=other_task_reconciliation_tokens,
        require_ref=True,
        require_correlation_when_bound=True,
    )
    reasons.extend(corr_reasons)

    if resolved_ref is not None:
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
        sales_candidates: list[str] = []
        sales_invalid = False
        for raw_val in (
            observed_sales_state,
            payload.get("observed_sales_state") if "observed_sales_state" in payload else None,
            payload.get("sales_state") if "sales_state" in payload else None,
        ):
            if raw_val is None:
                continue
            cleaned_sales = _strict_str(raw_val)
            if cleaned_sales is None:
                sales_invalid = True
            else:
                sales_candidates.append(cleaned_sales.upper())
        allowed_raw = pc.get("required_sales_states")
        allowed_states = (
            frozenset(s.strip().upper() for s in allowed_raw if isinstance(s, str) and s.strip())
            if isinstance(allowed_raw, (list, tuple, set, frozenset)) and allowed_raw
            else LIVE_PUBLICATION_STATES
        )
        if (
            sales_invalid
            or not sales_candidates
            or len(set(sales_candidates)) > 1
            or sales_candidates[0] not in allowed_states
        ):
            reasons.append("MISSING_OR_INVALID_SALES_STATE")

        reasons.extend(
            _verify_channel_binding(
                postcondition=pc,
                snapshot=snap,
                channel=channel,
                payload=payload,
                require_channel=True,
            )
        )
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
        raw_req = pc.get("delivery_requirement")
        if raw_req is None:
            req_norm = "DELIVERED"
        else:
            cleaned_req = _strict_str(raw_req)
            req_norm = cleaned_req.upper() if cleaned_req is not None else ""
        if req_norm == "DELIVERED":
            if delivery_status is None or delivery_status.upper() not in DELIVERED_NOTIFICATION_STATES:
                reasons.append("NOTIFICATION_NOT_DELIVERED")
        elif req_norm == "ACCEPTED":
            if delivery_status is None or delivery_status.upper() not in ACCEPTED_NOTIFICATION_STATES:
                reasons.append("NOTIFICATION_NOT_ACCEPTED")
        else:
            if not has_pc_conflict:
                reasons.append("UNKNOWN_POSTCONDITION_EVIDENCE_TYPE")

    unique_reasons = tuple(dict.fromkeys(reasons))
    return PostconditionVerification(
        valid=not unique_reasons,
        reasons=unique_reasons,
        evidence_type=req_ev_type,
        source_account=src_account,
        environment=norm_env,
        external_ref=resolved_ref if not unique_reasons else None,
        source_revision=src_rev,
    )


def verify_stored_completion_evidence(
    *,
    task: Mapping[str, Any],
    evidence: Mapping[str, Any],
    expected_account_id: Any = None,
    expected_environment: Any = None,
    expected_external_ref: Any = None,
    other_task_external_refs: Iterable[str] = (),
    allowed_mapped_external_refs: Iterable[str] = (),
) -> tuple[bool, tuple[str, ...]]:
    """Verify a persisted CompletionEvidence row satisfies its task postcondition."""
    pc = task.get("postcondition") or {}
    snap = task.get("request_snapshot") or {}
    op = str(task.get("operation") or "")
    reasons: list[str] = []

    if _has_postcondition_evidence_type_conflict(op, pc):
        reasons.append("POSTCONDITION_EVIDENCE_TYPE_CONFLICT")

    req_ev_type = expected_evidence_type(op, pc)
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
        exp_dispatch_ref = validate_external_id(expected_external_ref) if expected_external_ref is not None else None
        other_refs = {
            r for r in (validate_external_id(x) for x in other_task_external_refs) if r is not None
        }
        allowed_mapped = {
            r for r in (validate_external_id(x) for x in allowed_mapped_external_refs) if r is not None
        }
        if ext_ref in other_refs:
            reasons.append("EXTERNAL_REF_MISMATCH")
        if exp_dispatch_ref is not None and ext_ref != exp_dispatch_ref and ext_ref not in allowed_mapped:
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

    unique_reasons = tuple(dict.fromkeys(reasons))
    return (not unique_reasons, unique_reasons)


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
