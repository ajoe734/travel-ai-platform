"""統一對話工作台唯讀事件投影（FV1-INTERACTION-TIMELINE-DEV）。

本模組是服務端的無狀態、純函式唯讀投影入口，以正式 ``ConversationThread``
（``specs/full_v1/shared/conversation-event.schema.json``）與既有
``specs.full_v1.shared.validation.validate`` 為唯一事件驗證基準：

- 只接受已驗證事件紀錄與服務端提供的可信可見性／保存／錄音／接通條件；
- 不擴充正式權限、不另建事件來源、不讀寫瀏覽器儲存、不執行外部 I/O；
- 缺少證據或欄位時明確保留 ``None``／``"UNKNOWN"``，不推定授權、送達、接通或交易結果；
- 所有投影輸出皆帶 ``read_only=True`` 與 ``authorizes_execution=False``。

母卡 ``FV1-INTERACTION-TIMELINE`` 在前置完成後，將由正式 HTTP 與工作台入口呼叫
``project_workbench_timeline``。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Literal

from specs.full_v1.shared.thread_scope import _time, _validate
from specs.full_v1.shared.validation import validate


Visibility = Literal["traveler_visible", "internal", "restricted"]
ViewerKind = Literal["EMPLOYEE", "CUSTOMER", "SYSTEM"]
RetentionState = Literal["RETAINED", "METADATA_ONLY", "EXPIRED", "REDACTED"]
RecordingStatus = Literal["NOT_REQUESTED", "NOTICE_GIVEN", "DECLINED", "RECORDING", "REDACTED"]

_ALLOWED_VISIBILITIES = frozenset({"traveler_visible", "internal", "restricted"})
_ALLOWED_VIEWER_KINDS = frozenset({"EMPLOYEE", "CUSTOMER", "SYSTEM"})
_ALLOWED_RETENTION_STATES = frozenset({"RETAINED", "METADATA_ONLY", "EXPIRED", "REDACTED"})
_ALLOWED_RECORDING_STATUSES = frozenset({"NOT_REQUESTED", "NOTICE_GIVEN", "DECLINED", "RECORDING", "REDACTED"})
_RECORDING_POLICY_KEYS = frozenset({"recording", "notice_version"})
_AUDIO_STATUS_SEVERITY: dict[str, int] = {
    "NOT_RECORDED": 0,
    "REDACTED": 1,
    "EXPIRED": 2,
    "METADATA_ONLY": 3,
    "CONSENT_REQUIRED": 4,
    "DENIED": 5,
    "UNAVAILABLE": 6,
    "UNKNOWN": 7,
    "PLAYABLE": 8,
}
_CONTENT_RETENTION_SEVERITY: dict[str, int] = {
    "REDACTED": 0,
    "EXPIRED": 1,
    "METADATA_ONLY": 2,
    "RETAINED": 3,
}
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class TimelineAccessError(PermissionError):
    """工作台投影因租戶不符、撤權、逾期或角色越權而拒絕存取。"""


def _require_bool(value: Any, name: str) -> None:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a bool")


def _require_nonblank(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-blank string")
    return value


def _require_uuid(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value):
        raise ValueError(f"{name} must be a lowercase UUID string")
    return value


def _require_optional_timestamp(value: Any, name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a timestamp string or None")
    return _time(value)


def _require_frozenset_of_str(value: Any, name: str, *, allowed: frozenset[str] | None = None,
                               uuid_items: bool = False) -> None:
    if type(value) is not frozenset:
        raise ValueError(f"{name} must be a frozenset")
    for item in value:
        if uuid_items:
            _require_uuid(item, f"{name} item")
        else:
            _require_nonblank(item, f"{name} item")
        if allowed is not None and item not in allowed:
            raise ValueError(f"unsupported value in {name}: {item!r}")


def _validate_scoped_ref(ref: Any, tenant_id: str, name: str) -> dict[str, Any]:
    if not isinstance(ref, Mapping):
        raise ValueError(f"{name} must be a mapping")
    copied = deepcopy(dict(ref))
    if copied.get("tenant_id") != tenant_id:
        raise TimelineAccessError(f"{name} tenant_id mismatch")
    _validate("TenantScopedRef", copied, tenant_id)
    return copied


@dataclass(frozen=True, kw_only=True)
class ViewerAccess:
    """服務端依當前有效身分與權限計算出的唯讀檢視條件。"""

    tenant_id: str
    viewer_id: str
    viewer_kind: ViewerKind = "EMPLOYEE"
    can_read: bool = True
    allowed_visibilities: frozenset[str] = frozenset({"traveler_visible"})
    can_view_internal_notes: bool = False
    can_view_pii: bool = False
    can_view_transcript: bool = False
    can_play_audio: bool = False
    audio_access_purpose: str | None = None
    allowed_case_ids: frozenset[str] | None = None
    issued_at: str | None = None
    expires_at: str | None = None
    revoked: bool = False
    revoked_at: str | None = None

    def __post_init__(self) -> None:
        _require_uuid(self.tenant_id, "viewer.tenant_id")
        _require_nonblank(self.viewer_id, "viewer.viewer_id")
        if self.viewer_kind not in _ALLOWED_VIEWER_KINDS:
            raise ValueError(f"unsupported viewer_kind: {self.viewer_kind!r}")
        for flag_name in (
            "can_read",
            "can_view_internal_notes",
            "can_view_pii",
            "can_view_transcript",
            "can_play_audio",
            "revoked",
        ):
            _require_bool(getattr(self, flag_name), f"viewer.{flag_name}")
        _require_frozenset_of_str(
            self.allowed_visibilities, "viewer.allowed_visibilities", allowed=_ALLOWED_VISIBILITIES,
        )
        if self.audio_access_purpose is not None:
            _require_nonblank(self.audio_access_purpose, "viewer.audio_access_purpose")
        if self.allowed_case_ids is not None:
            _require_frozenset_of_str(
                self.allowed_case_ids, "viewer.allowed_case_ids", uuid_items=True,
            )
        issued_dt = _require_optional_timestamp(self.issued_at, "viewer.issued_at")
        expires_dt = _require_optional_timestamp(self.expires_at, "viewer.expires_at")
        _require_optional_timestamp(self.revoked_at, "viewer.revoked_at")
        if issued_dt is not None and expires_dt is not None and issued_dt >= expires_dt:
            raise ValueError("viewer.issued_at must be earlier than viewer.expires_at")


@dataclass(frozen=True, kw_only=True)
class ContentRetention:
    """服務端保存期限與個資標記條件（只會收緊可見性，不能恢復已清除內容）。"""

    tenant_id: str
    event_id: str
    retention: RetentionState = "RETAINED"
    expires_at: str | None = None
    contains_pii: bool = False

    def __post_init__(self) -> None:
        _require_uuid(self.tenant_id, "content_retention.tenant_id")
        _require_uuid(self.event_id, "content_retention.event_id")
        if self.retention not in _ALLOWED_RETENTION_STATES:
            raise ValueError(f"unsupported content_retention.retention: {self.retention!r}")
        _require_optional_timestamp(self.expires_at, "content_retention.expires_at")
        _require_bool(self.contains_pii, "content_retention.contains_pii")


@dataclass(frozen=True, kw_only=True)
class RecordingAccess:
    """服務端提供的語音錄音政策、同意、用途與保存狀態。"""

    tenant_id: str
    session_id: str
    recording_status: RecordingStatus
    recording_policy: Mapping[str, Any]
    recording_consent_ref: Mapping[str, Any] | None = None
    consent_revoked: bool = False
    audio_ref: Mapping[str, Any] | None = None
    allowed_purposes: frozenset[str] = frozenset()
    retention: RetentionState = "RETAINED"
    expires_at: str | None = None
    event_id: str | None = None

    def __post_init__(self) -> None:
        _require_uuid(self.tenant_id, "recording_access.tenant_id")
        _require_uuid(self.session_id, "recording_access.session_id")
        if self.recording_status not in _ALLOWED_RECORDING_STATUSES:
            raise ValueError(f"unsupported recording_status: {self.recording_status!r}")
        if not isinstance(self.recording_policy, Mapping):
            raise ValueError("recording_access.recording_policy must be a mapping")
        _require_bool(self.consent_revoked, "recording_access.consent_revoked")
        _require_frozenset_of_str(self.allowed_purposes, "recording_access.allowed_purposes")
        if self.retention not in _ALLOWED_RETENTION_STATES:
            raise ValueError(f"unsupported recording_access.retention: {self.retention!r}")
        _require_optional_timestamp(self.expires_at, "recording_access.expires_at")
        if self.event_id is not None:
            _require_uuid(self.event_id, "recording_access.event_id")
        if self.recording_consent_ref is not None and not isinstance(self.recording_consent_ref, Mapping):
            raise ValueError("recording_access.recording_consent_ref must be a mapping or None")
        if self.audio_ref is not None and not isinstance(self.audio_ref, Mapping):
            raise ValueError("recording_access.audio_ref must be a mapping or None")


@dataclass(frozen=True, kw_only=True)
class ConnectionEvidence:
    """服務端已查核的會話實際接通證據。"""

    tenant_id: str
    session_id: str
    evidence_ref: Mapping[str, Any] | None = None
    provider_result_ref: str | None = None
    connected_at: str | None = None
    verified: bool = False

    def __post_init__(self) -> None:
        _require_uuid(self.tenant_id, "connection_evidence.tenant_id")
        _require_uuid(self.session_id, "connection_evidence.session_id")
        if self.evidence_ref is not None and not isinstance(self.evidence_ref, Mapping):
            raise ValueError("connection_evidence.evidence_ref must be a mapping or None")
        if self.provider_result_ref is not None and not isinstance(self.provider_result_ref, str):
            raise ValueError("connection_evidence.provider_result_ref must be a string or None")
        _require_optional_timestamp(self.connected_at, "connection_evidence.connected_at")
        _require_bool(self.verified, "connection_evidence.verified")


@dataclass(frozen=True, kw_only=True)
class _TransferHistory(ConnectionEvidence):
    """僅由逐筆讀取入口建立，不能用於即時連線判斷。"""

    case_id: str
    provider_session_ref: str


def _check_viewer_access(viewer: ViewerAccess, now_dt: datetime) -> None:
    if not viewer.can_read or viewer.revoked or viewer.revoked_at is not None:
        raise TimelineAccessError("viewer access revoked or read denied")
    if viewer.issued_at is not None and _time(viewer.issued_at) > now_dt:
        raise TimelineAccessError("viewer access not yet valid")
    if viewer.expires_at is not None and _time(viewer.expires_at) <= now_dt:
        raise TimelineAccessError("viewer access expired")
    if viewer.viewer_kind == "CUSTOMER" and (
        any(v != "traveler_visible" for v in viewer.allowed_visibilities)
        or viewer.can_view_internal_notes
        or viewer.can_play_audio
    ):
        raise TimelineAccessError("customer viewer cannot access restricted or internal scopes")


def _recording_policy_permitted(policy: Mapping[str, Any]) -> bool:
    if not isinstance(policy, Mapping):
        return False
    if set(policy.keys()) - _RECORDING_POLICY_KEYS:
        return False
    if type(policy.get("recording")) is not bool or policy.get("recording") is not True:
        return False
    if "notice_version" in policy:
        notice_version = policy["notice_version"]
        if not isinstance(notice_version, str) or not notice_version.strip():
            return False
    return True


def _normalize_recording_snapshot(entry: RecordingAccess, tenant_id: str) -> dict[str, Any]:
    consent_ref = (
        _validate_scoped_ref(entry.recording_consent_ref, tenant_id, "recording_access.recording_consent_ref")
        if entry.recording_consent_ref is not None else None
    )
    audio_ref = (
        _validate_scoped_ref(entry.audio_ref, tenant_id, "recording_access.audio_ref")
        if entry.audio_ref is not None else None
    )
    return {
        "tenant_id": entry.tenant_id,
        "session_id": entry.session_id,
        "event_id": entry.event_id,
        "recording_status": entry.recording_status,
        "recording_policy": deepcopy(dict(entry.recording_policy)),
        "recording_consent_ref": consent_ref,
        "consent_revoked": entry.consent_revoked,
        "audio_ref": audio_ref,
        "allowed_purposes": frozenset(entry.allowed_purposes),
        "retention": entry.retention,
        "expires_at": entry.expires_at,
    }


def _normalize_connection_snapshot(entry: ConnectionEvidence, tenant_id: str) -> dict[str, Any]:
    evidence_ref = (
        _validate_scoped_ref(entry.evidence_ref, tenant_id, "connection_evidence.evidence_ref")
        if entry.evidence_ref is not None else None
    )
    return {
        "tenant_id": entry.tenant_id,
        "session_id": entry.session_id,
        "evidence_ref": evidence_ref,
        "provider_result_ref": entry.provider_result_ref,
        "connected_at": entry.connected_at,
        "verified": entry.verified,
        "history_scope": (entry.case_id, entry.provider_session_ref)
        if isinstance(entry, _TransferHistory) else None,
    }


def _evaluate_audio_access(
    record: dict[str, Any] | None,
    viewer: ViewerAccess,
    now_dt: datetime,
    *,
    revoked_consent_ids: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    if record is None:
        return {"playable": False, "audio_ref": None, "access_status": "UNKNOWN"}
    status = record["recording_status"]
    if status in ("NOT_REQUESTED", "NOTICE_GIVEN", "DECLINED"):
        return {"playable": False, "audio_ref": None, "access_status": "NOT_RECORDED"}
    retention = record["retention"]
    if status == "REDACTED" or retention == "REDACTED":
        return {"playable": False, "audio_ref": None, "access_status": "REDACTED"}
    if retention == "EXPIRED" or (record["expires_at"] is not None and _time(record["expires_at"]) <= now_dt):
        return {"playable": False, "audio_ref": None, "access_status": "EXPIRED"}
    if retention == "METADATA_ONLY":
        return {"playable": False, "audio_ref": None, "access_status": "METADATA_ONLY"}
    consent_ref = record["recording_consent_ref"]
    consent_revoked = record["consent_revoked"] or (
        consent_ref is not None and consent_ref["id"] in revoked_consent_ids
    )
    if (
        not _recording_policy_permitted(record["recording_policy"])
        or consent_ref is None
        or consent_revoked
    ):
        return {"playable": False, "audio_ref": None, "access_status": "CONSENT_REQUIRED"}
    if (
        not viewer.can_play_audio
        or viewer.viewer_kind == "CUSTOMER"
        or "restricted" not in viewer.allowed_visibilities
        or not (
            isinstance(viewer.audio_access_purpose, str)
            and viewer.audio_access_purpose.strip()
            and viewer.audio_access_purpose in record["allowed_purposes"]
        )
    ):
        return {"playable": False, "audio_ref": None, "access_status": "DENIED"}
    if record["audio_ref"] is None:
        return {"playable": False, "audio_ref": None, "access_status": "UNAVAILABLE"}
    return {
        "playable": True,
        "audio_ref": deepcopy(record["audio_ref"]),
        "access_status": "PLAYABLE",
    }


def _resolve_audio_access(
    *,
    session_id: str,
    event_id: str | None,
    recording_by_key: Mapping[tuple[str, str | None], dict[str, Any]],
    recordings_by_session: Mapping[str, list[dict[str, Any]]],
    recordings_by_audio_id: Mapping[str, list[dict[str, Any]]],
    revoked_consent_ids: frozenset[str],
    viewer: ViewerAccess,
    now_dt: datetime,
) -> dict[str, Any]:
    if event_id is None:
        primary = recording_by_key.get((session_id, None))
    else:
        primary = recording_by_key.get((session_id, event_id)) or recording_by_key.get((session_id, None))
    if primary is None:
        return {"playable": False, "audio_ref": None, "access_status": "UNKNOWN"}

    governing: dict[tuple[str, str | None], dict[str, Any]] = {
        (primary["session_id"], primary["event_id"]): primary,
    }
    expanded_sessions: set[str] = set()
    expanded_session_consents: set[tuple[str, str]] = set()
    expanded_audio_ids: set[str] = set()
    while True:
        added = False
        for rec in list(governing.values()):
            if rec["event_id"] is not None:
                sess_key = (rec["session_id"], None)
                rec_sess = recording_by_key.get(sess_key)
                if rec_sess is not None and sess_key not in governing:
                    governing[sess_key] = rec_sess
                    added = True
        session_anchors = [
            rec
            for rec in list(governing.values())
            if rec["event_id"] is None and rec["session_id"] not in expanded_sessions
        ]
        for anchor in session_anchors:
            anchor_session_id = anchor["session_id"]
            expanded_sessions.add(anchor_session_id)
            for rec in recordings_by_session.get(anchor_session_id, ()):
                if (
                    rec["audio_ref"] is None
                    or anchor["audio_ref"] is None
                    or rec["audio_ref"] == anchor["audio_ref"]
                ):
                    rec_key = (rec["session_id"], rec["event_id"])
                    if rec_key not in governing:
                        governing[rec_key] = rec
                        added = True
        new_session_consents = {
            (rec["session_id"], rec["recording_consent_ref"]["id"])
            for rec in governing.values()
            if rec["recording_consent_ref"] is not None
            and (rec["session_id"], rec["recording_consent_ref"]["id"]) not in expanded_session_consents
        }
        for consent_session_id, consent_id in new_session_consents:
            expanded_session_consents.add((consent_session_id, consent_id))
            for rec in recordings_by_session.get(consent_session_id, ()):
                same_consent_restricted = (
                    rec["recording_consent_ref"] is not None
                    and rec["recording_consent_ref"]["id"] == consent_id
                    and (
                        rec["consent_revoked"]
                        or not _recording_policy_permitted(rec["recording_policy"])
                        or rec["recording_status"] in ("NOT_REQUESTED", "NOTICE_GIVEN", "DECLINED", "REDACTED")
                        or rec["retention"] == "REDACTED"
                    )
                )
                if same_consent_restricted:
                    rec_key = (rec["session_id"], rec["event_id"])
                    if rec_key not in governing:
                        governing[rec_key] = rec
                        added = True
        new_audio_ids = {
            rec["audio_ref"]["id"]
            for rec in governing.values()
            if rec["audio_ref"] is not None and rec["audio_ref"]["id"] not in expanded_audio_ids
        }
        for audio_id in new_audio_ids:
            expanded_audio_ids.add(audio_id)
            for rec in recordings_by_audio_id.get(audio_id, ()):
                rec_key = (rec["session_id"], rec["event_id"])
                if rec_key not in governing:
                    governing[rec_key] = rec
                    added = True
        if not added:
            break

    results = [
        _evaluate_audio_access(rec, viewer, now_dt, revoked_consent_ids=revoked_consent_ids)
        for rec in governing.values()
    ]
    strictest = min(results, key=lambda item: _AUDIO_STATUS_SEVERITY[item["access_status"]])
    if strictest["access_status"] != "PLAYABLE":
        return strictest
    return _evaluate_audio_access(primary, viewer, now_dt, revoked_consent_ids=revoked_consent_ids)


def _project_ownership(lease: Mapping[str, Any] | None, validated: dict[str, Any],
                       tenant_id: str, now_dt: datetime) -> tuple[dict[str, Any], int | None]:
    if lease is None:
        return (
            {
                "state": "UNKNOWN",
                "owner": None,
                "owner_epoch": None,
                "expires_at": None,
                "lease_active": False,
                "human_connected": False,
                "handoff_attempt": None,
                "accepted_evidence": None,
                "connected_evidence": None,
                "authorizes_execution": False,
            },
            None,
        )
    if not isinstance(lease, Mapping):
        raise ValueError("lease must be a mapping or None")
    copied = deepcopy(dict(lease))
    if copied.get("tenant_id") != tenant_id:
        raise TimelineAccessError("lease tenant_id mismatch")
    _validate("OwnerLease", copied, tenant_id)
    if copied["thread"] != validated["thread"]:
        raise ValueError("lease thread mismatch")
    state = copied["state"]
    if state.startswith("HUMAN_") and not copied["handoff_attempt"]:
        raise ValueError("handoff_attempt")
    if state == "HUMAN_ACTIVE" and not (copied["accepted_evidence"] and copied["connected_evidence"]):
        raise ValueError("handoff evidence")
    if state in ("HUMAN_REQUESTED", "HUMAN_QUEUED") and copied["connected_evidence"]:
        raise ValueError("queued")
    current_epoch = copied["owner_epoch"]
    for event in validated["events"]:
        if "owner_epoch" in event and event["owner_epoch"] > current_epoch:
            raise ValueError("event owner_epoch exceeds current lease")
    lease_expired = _time(copied["expires_at"]) <= now_dt
    effective_state = "EXPIRED" if (lease_expired and state not in ("CLOSED", "SUSPENDED")) else state
    lease_active = (not lease_expired) and (state not in ("CLOSED", "SUSPENDED"))
    human_connected = (
        (not lease_expired)
        and (state == "HUMAN_ACTIVE")
        and bool(copied["accepted_evidence"])
        and bool(copied["connected_evidence"])
    )
    return (
        {
            "state": effective_state,
            "owner": deepcopy(copied["owner"]),
            "owner_epoch": current_epoch,
            "expires_at": copied["expires_at"],
            "lease_active": lease_active,
            "human_connected": human_connected,
            "handoff_attempt": deepcopy(copied["handoff_attempt"]),
            "accepted_evidence": deepcopy(copied["accepted_evidence"]),
            "connected_evidence": deepcopy(copied["connected_evidence"]),
            "authorizes_execution": False,
        },
        current_epoch,
    )


def _can_view_internal_work(viewer: ViewerAccess) -> bool:
    return (
        viewer.viewer_kind != "CUSTOMER"
        and "internal" in viewer.allowed_visibilities
        and viewer.can_view_internal_notes
    )


def _work_case_ids_allowed(case_ids: set[str | None], allowed_case_ids: frozenset[str] | None) -> bool:
    if allowed_case_ids is None:
        return True
    return bool(case_ids) and None not in case_ids and all(cid in allowed_case_ids for cid in case_ids)


def _project_identity(identity_link: Mapping[str, Any] | None, validated: dict[str, Any],
                      viewer: ViewerAccess, tenant_id: str, now_dt: datetime) -> tuple[dict[str, Any], bool]:
    unknown_identity = {
        "status": "UNKNOWN",
        "verified": False,
        "method": None,
        "subject": None,
        "active_identity_grant": None,
        "authorizes_execution": False,
    }
    if identity_link is None:
        return unknown_identity, False
    if not isinstance(identity_link, Mapping):
        raise ValueError("identity_link must be a mapping or None")
    copied = deepcopy(dict(identity_link))
    if copied.get("tenant_id") != tenant_id:
        raise TimelineAccessError("identity_link tenant_id mismatch")
    _validate("ChannelIdentityLink", copied, tenant_id)
    conversation_ids = {row["conversation"]["id"] for row in validated["conversations"]}
    identity = copied["identity"]
    challenge = copied["challenge"]
    if identity["conversation"]["id"] not in conversation_ids:
        raise ValueError("identity_link conversation not in thread")
    if copied["case"] not in validated["cases"]:
        raise ValueError("identity_link case not in thread")
    for key in ("conversation", "channel_identity", "subject"):
        if challenge[key] != identity[key]:
            raise ValueError(f"identity_link {key} mismatch")

    if viewer.allowed_case_ids is not None and copied["case"]["id"] not in viewer.allowed_case_ids:
        return unknown_identity, True

    if identity["status"] == "REVOKED" or copied["revoked_at"] is not None:
        status = "REVOKED"
    elif _time(copied["expires_at"]) <= now_dt or _time(challenge["expires_at"]) <= now_dt:
        status = "EXPIRED"
    elif (
        identity["status"] == "VERIFIED"
        and challenge["verified_at"] is not None
        and challenge["evidence_ref"] is not None
        and identity.get("proof") == challenge["evidence_ref"]
        and _time(challenge["issued_at"]) <= _time(challenge["verified_at"]) < _time(challenge["expires_at"])
        and _time(challenge["verified_at"]) <= now_dt < _time(copied["expires_at"])
    ):
        status = "VERIFIED"
    else:
        status = "UNVERIFIED"
    verified = status == "VERIFIED"
    can_expose_identity_pii = viewer.can_view_pii and "restricted" in viewer.allowed_visibilities
    omitted = verified and not can_expose_identity_pii
    return (
        {
            "status": status,
            "verified": verified,
            "method": challenge["method"] if verified else None,
            "subject": deepcopy(identity["subject"]) if (verified and can_expose_identity_pii) else None,
            "active_identity_grant": deepcopy(copied["identity_grant"]) if (verified and can_expose_identity_pii) else None,
            "authorizes_execution": False,
        },
        omitted,
    )


@dataclass(frozen=True, kw_only=True)
class _ContentPolicy:
    retention: RetentionState = "RETAINED"
    contains_pii: bool = False
    requires_internal: bool = False
    requires_restricted: bool = False
    requires_transcript: bool = False


def _content_ref_key(event: Mapping[str, Any]) -> tuple[str, str] | None:
    content_ref = event.get("content_ref")
    if content_ref is None:
        return None
    return (content_ref["tenant_id"], content_ref["id"])


def _effective_override_retention(
    override: ContentRetention | None, now_dt: datetime,
) -> RetentionState:
    if override is None:
        return "RETAINED"
    if override.retention == "REDACTED":
        return "REDACTED"
    if override.retention == "EXPIRED" or (
        override.expires_at is not None and _time(override.expires_at) <= now_dt
    ):
        return "EXPIRED"
    if override.retention == "METADATA_ONLY":
        return "METADATA_ONLY"
    return "RETAINED"


def _build_shared_content_policies(
    events: Iterable[Mapping[str, Any]],
    retention_by_event: Mapping[str, ContentRetention],
    now_dt: datetime,
) -> dict[tuple[str, str], _ContentPolicy]:
    policies: dict[tuple[str, str], _ContentPolicy] = {}
    for event in events:
        key = _content_ref_key(event)
        if key is None:
            continue
        override = retention_by_event.get(event["event_id"])
        ev_retention = _effective_override_retention(override, now_dt)
        ev_contains_pii = (
            (override is not None and override.contains_pii)
            or (event["visibility"] == "restricted" and event["event_type"] != "TRANSCRIPT")
        )
        ev_requires_internal = event["visibility"] == "internal"
        ev_requires_restricted = event["visibility"] == "restricted"
        ev_requires_transcript = event["event_type"] == "TRANSCRIPT"

        prev = policies.get(key)
        if prev is None:
            policies[key] = _ContentPolicy(
                retention=ev_retention,
                contains_pii=ev_contains_pii,
                requires_internal=ev_requires_internal,
                requires_restricted=ev_requires_restricted,
                requires_transcript=ev_requires_transcript,
            )
        else:
            strictest_retention = (
                ev_retention
                if _CONTENT_RETENTION_SEVERITY[ev_retention] < _CONTENT_RETENTION_SEVERITY[prev.retention]
                else prev.retention
            )
            policies[key] = _ContentPolicy(
                retention=strictest_retention,
                contains_pii=prev.contains_pii or ev_contains_pii,
                requires_internal=prev.requires_internal or ev_requires_internal,
                requires_restricted=prev.requires_restricted or ev_requires_restricted,
                requires_transcript=prev.requires_transcript or ev_requires_transcript,
            )
    return policies


def _event_visible(event: dict[str, Any], viewer: ViewerAccess,
                   retention_override: ContentRetention | None,
                   shared_policy: _ContentPolicy | None = None) -> bool:
    if (
        viewer.allowed_case_ids is not None
        and event["case"] is not None
        and event["case"]["id"] not in viewer.allowed_case_ids
    ):
        return False
    contains_pii = (
        (retention_override is not None and retention_override.contains_pii)
        or (shared_policy is not None and shared_policy.contains_pii)
    )
    if contains_pii and not viewer.can_view_pii:
        return False
    visibility = event["visibility"]
    if visibility == "traveler_visible":
        if "traveler_visible" not in viewer.allowed_visibilities:
            return False
    elif visibility == "internal":
        if "internal" not in viewer.allowed_visibilities or not viewer.can_view_internal_notes:
            return False
    elif visibility == "restricted":
        if "restricted" not in viewer.allowed_visibilities:
            return False
        if event["event_type"] == "TRANSCRIPT":
            if not viewer.can_view_transcript:
                return False
        else:
            if not viewer.can_view_pii:
                return False
    else:
        return False
    if event["event_type"] == "TRANSCRIPT" and not viewer.can_view_transcript:
        return False
    if shared_policy is not None:
        if shared_policy.requires_internal and (
            "internal" not in viewer.allowed_visibilities or not viewer.can_view_internal_notes
        ):
            return False
        if shared_policy.requires_restricted and "restricted" not in viewer.allowed_visibilities:
            return False
        if shared_policy.requires_transcript and not viewer.can_view_transcript:
            return False
    return True


def _evidence_link_visible(link: dict[str, Any], viewer: ViewerAccess) -> bool:
    visibility = link["visibility"]
    if visibility == "traveler_visible":
        return "traveler_visible" in viewer.allowed_visibilities
    if visibility == "internal":
        return "internal" in viewer.allowed_visibilities and viewer.can_view_internal_notes
    if visibility == "restricted":
        return "restricted" in viewer.allowed_visibilities and viewer.can_view_pii
    return False


def _resolve_content_retention(
    event: dict[str, Any],
    override: ContentRetention | None,
    now_dt: datetime,
    shared_policy: _ContentPolicy | None = None,
) -> tuple[str, bool, dict[str, Any] | None]:
    # Schema 的 METADATA_ONLY 永遠不能被覆寫回 RETAINED。
    if event["retention"] == "METADATA_ONLY" or event["content_ref"] is None:
        override_state = _effective_override_retention(override, now_dt)
        if override_state in ("EXPIRED", "REDACTED"):
            return override_state, False, None
        return "METADATA_ONLY", False, None
    effective_state = (
        shared_policy.retention
        if shared_policy is not None
        else _effective_override_retention(override, now_dt)
    )
    if effective_state == "RETAINED":
        return "RETAINED", True, deepcopy(event["content_ref"])
    return effective_state, False, None


def _build_delivery_summaries(visible_deliveries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, dict[tuple[str, int], dict[str, Any]]] = {}
    latest_status: dict[str, str] = {}
    for event in visible_deliveries:
        cause_id = event["causation_id"]
        delivery = event["delivery"]
        session_id = event["session"]["id"]
        attempt = delivery["attempt"]
        status = delivery["status"]
        external_ref = delivery.get("external_ref")
        attempts_map = grouped.setdefault(cause_id, {})
        attempts_map[(session_id, attempt)] = {
            "session_id": session_id,
            "attempt": attempt,
            "status": status,
            "external_ref": external_ref,
            "event_id": event["event_id"],
        }
        latest_status[cause_id] = status
    summaries: dict[str, dict[str, Any]] = {}
    for cause_id, attempts_map in grouped.items():
        attempts = [attempts_map[key] for key in sorted(attempts_map)]
        confirmed = any(a["status"] == "DELIVERED" and bool(a["external_ref"]) for a in attempts)
        summaries[cause_id] = {
            "status": "DELIVERED" if confirmed else latest_status[cause_id],
            "confirmed": confirmed,
            "work_notification_verified": False,
            "attempts": attempts,
        }
    return summaries


def project_workbench_timeline(
    thread: Mapping[str, Any],
    *,
    viewer: ViewerAccess,
    environment: str,
    now: str,
    previous_thread: Mapping[str, Any] | None = None,
    lease: Mapping[str, Any] | None = None,
    identity_link: Mapping[str, Any] | None = None,
    active_case: Mapping[str, Any] | None = None,
    active_work: Mapping[str, Any] | None = None,
    active_work_case: Mapping[str, Any] | None = None,
    content_retentions: Iterable[ContentRetention] = (),
    recording_access: Iterable[RecordingAccess] = (),
    connection_evidences: Iterable[ConnectionEvidence] = (),
) -> dict[str, Any]:
    """以正式 ``ConversationThread`` 與可信條件重建工作台唯讀時間線投影。"""
    if not isinstance(viewer, ViewerAccess):
        raise ValueError("viewer must be a ViewerAccess instance")
    _require_nonblank(environment, "environment")
    now_dt = _time(now)
    _check_viewer_access(viewer, now_dt)

    tenant_id = viewer.tenant_id
    if not isinstance(thread, Mapping) or thread.get("tenant_id") != tenant_id:
        raise TimelineAccessError("thread tenant_id mismatch")
    if previous_thread is not None:
        if not isinstance(previous_thread, Mapping) or previous_thread.get("tenant_id") != tenant_id:
            raise TimelineAccessError("previous_thread tenant_id mismatch")

    validated = validate(
        deepcopy(dict(thread)),
        tenant_id=tenant_id,
        environment=environment,
        previous_thread=deepcopy(dict(previous_thread)) if previous_thread is not None else None,
    )

    has_omitted_items = False
    can_expose_identity_pii = viewer.can_view_pii and "restricted" in viewer.allowed_visibilities
    can_view_work = _can_view_internal_work(viewer)

    ownership_header, current_epoch = _project_ownership(lease, validated, tenant_id, now_dt)
    identity_header, identity_omitted = _project_identity(identity_link, validated, viewer, tenant_id, now_dt)
    if identity_omitted:
        has_omitted_items = True

    active_case_out: dict[str, Any] | None = None
    active_case_status = "UNKNOWN"
    if active_case is not None:
        validated_active_case = _validate_scoped_ref(active_case, tenant_id, "active_case")
        if validated_active_case not in validated["cases"]:
            raise ValueError("active_case not in thread cases")
        if viewer.allowed_case_ids is None or validated_active_case["id"] in viewer.allowed_case_ids:
            active_case_out = validated_active_case
            active_case_status = "KNOWN"
        else:
            has_omitted_items = True

    work_cases_from_events: dict[str, set[str | None]] = {}
    session_event_cases: dict[str, set[str | None]] = {}
    for event in validated["events"]:
        case_id = event["case"]["id"] if event["case"] is not None else None
        session_event_cases.setdefault(event["session"]["id"], set()).add(case_id)
        if event["event_type"] == "TOOL_RECEIPT":
            work_cases_from_events.setdefault(event["work"]["id"], set()).add(case_id)

    active_work_out: dict[str, Any] | None = None
    active_work_status = "UNKNOWN"
    if active_work is None:
        if active_work_case is not None:
            raise ValueError("active_work_case requires active_work")
    else:
        validated_active_work = _validate_scoped_ref(active_work, tenant_id, "active_work")
        trusted_cases: set[str | None] = set(work_cases_from_events.get(validated_active_work["id"], set()))
        if active_work_case is not None:
            validated_work_case = _validate_scoped_ref(active_work_case, tenant_id, "active_work_case")
            if validated_work_case not in validated["cases"]:
                raise ValueError("active_work_case not in thread cases")
            non_null_event_cases = {cid for cid in trusted_cases if cid is not None}
            if non_null_event_cases and any(cid != validated_work_case["id"] for cid in non_null_event_cases):
                raise ValueError("active_work_case conflicts with thread TOOL_RECEIPT")
            trusted_cases = {validated_work_case["id"]}
        if can_view_work and _work_case_ids_allowed(trusted_cases, viewer.allowed_case_ids):
            active_work_out = validated_active_work
            active_work_status = "KNOWN"
        else:
            has_omitted_items = True

    conversations_by_id = {row["conversation"]["id"]: row for row in validated["conversations"]}
    sessions_by_id = {row["session"]["id"]: row for row in validated["sessions"]}
    events_by_id = {row["event_id"]: row for row in validated["events"]}

    retention_by_event: dict[str, ContentRetention] = {}
    for entry in content_retentions:
        if not isinstance(entry, ContentRetention):
            raise ValueError("content_retentions items must be ContentRetention instances")
        if entry.tenant_id != tenant_id:
            raise TimelineAccessError("content_retention tenant_id mismatch")
        if entry.event_id not in events_by_id:
            raise ValueError("content_retention event_id not in thread")
        if retention_by_event.setdefault(entry.event_id, entry) != entry:
            raise ValueError("conflicting content_retention entry")

    shared_content_policies = _build_shared_content_policies(
        validated["events"], retention_by_event, now_dt,
    )

    recording_by_key: dict[tuple[str, str | None], dict[str, Any]] = {}
    recordings_by_session: dict[str, list[dict[str, Any]]] = {}
    recordings_by_audio_id: dict[str, list[dict[str, Any]]] = {}
    revoked_consent_ids_mut: set[str] = set()
    for entry in recording_access:
        if not isinstance(entry, RecordingAccess):
            raise ValueError("recording_access items must be RecordingAccess instances")
        if entry.tenant_id != tenant_id:
            raise TimelineAccessError("recording_access tenant_id mismatch")
        session = sessions_by_id.get(entry.session_id)
        if not session:
            raise ValueError("recording_access session_id not in thread")
        if conversations_by_id[session["conversation"]["id"]]["channel_type"] != "VOICE":
            raise ValueError("recording_access session must be VOICE")
        if entry.event_id is not None:
            target = events_by_id.get(entry.event_id)
            if not target or target["event_type"] != "TRANSCRIPT" or target["session"]["id"] != entry.session_id:
                raise ValueError("recording_access event_id must reference a TRANSCRIPT in the same session")
        normalized = _normalize_recording_snapshot(entry, tenant_id)
        key = (entry.session_id, entry.event_id)
        if key in recording_by_key:
            if recording_by_key[key] != normalized:
                raise ValueError("conflicting recording_access entry")
        else:
            recording_by_key[key] = normalized
            recordings_by_session.setdefault(entry.session_id, []).append(normalized)
            if normalized["audio_ref"] is not None:
                recordings_by_audio_id.setdefault(normalized["audio_ref"]["id"], []).append(normalized)
            if normalized["consent_revoked"] and normalized["recording_consent_ref"] is not None:
                revoked_consent_ids_mut.add(normalized["recording_consent_ref"]["id"])
    revoked_consent_ids = frozenset(revoked_consent_ids_mut)

    connection_by_session: dict[str, dict[str, Any]] = {}
    for entry in connection_evidences:
        if not isinstance(entry, ConnectionEvidence):
            raise ValueError("connection_evidences items must be ConnectionEvidence instances")
        if entry.tenant_id != tenant_id:
            raise TimelineAccessError("connection_evidence tenant_id mismatch")
        if entry.session_id not in sessions_by_id:
            raise ValueError("connection_evidence session_id not in thread")
        normalized = _normalize_connection_snapshot(entry, tenant_id)
        if connection_by_session.setdefault(entry.session_id, normalized) != normalized:
            raise ValueError("conflicting connection_evidence entry")

    # 第一趟：先判定非 DELIVERY 事件的可見性，避免洩漏隱藏回覆的送達狀態。
    visible_non_delivery_ids: set[str] = set()
    visible_events: list[dict[str, Any]] = []
    visible_deliveries: list[dict[str, Any]] = []

    for event in validated["events"]:
        if event["event_type"] == "DELIVERY":
            continue
        content_key = _content_ref_key(event)
        shared_policy = shared_content_policies.get(content_key) if content_key is not None else None
        if _event_visible(event, viewer, retention_by_event.get(event["event_id"]), shared_policy):
            visible_non_delivery_ids.add(event["event_id"])

    for event in validated["events"]:
        override = retention_by_event.get(event["event_id"])
        content_key = _content_ref_key(event)
        shared_policy = shared_content_policies.get(content_key) if content_key is not None else None
        if event["event_type"] == "DELIVERY":
            if (
                event["causation_id"] in visible_non_delivery_ids
                and _event_visible(event, viewer, override, shared_policy)
            ):
                visible_events.append(event)
                visible_deliveries.append(event)
            else:
                has_omitted_items = True
        else:
            if event["event_id"] in visible_non_delivery_ids:
                visible_events.append(event)
            else:
                has_omitted_items = True

    delivery_summaries = _build_delivery_summaries(visible_deliveries)

    projected_events: list[dict[str, Any]] = []
    operations_map: dict[tuple[str, str], dict[str, Any]] = {}
    visible_works: dict[str, dict[str, Any]] = {}

    if active_work_out is not None:
        visible_works[active_work_out["id"]] = deepcopy(active_work_out)

    for event in visible_events:
        event_id = event["event_id"]
        session_id = event["session"]["id"]
        session = sessions_by_id[session_id]
        conversation = conversations_by_id[session["conversation"]["id"]]
        override = retention_by_event.get(event_id)
        content_key = _content_ref_key(event)
        shared_policy = shared_content_policies.get(content_key) if content_key is not None else None

        effective_retention, content_available, content_ref = _resolve_content_retention(
            event, override, now_dt, shared_policy=shared_policy,
        )

        visible_links: list[dict[str, Any]] = []
        for link in event.get("evidence_links", ()):
            if _evidence_link_visible(link, viewer):
                visible_links.append(
                    {
                        **deepcopy(link),
                        "evidence_ref": deepcopy(link.get("evidence_ref")),
                        "authorizes_execution": False,
                    }
                )
            else:
                has_omitted_items = True

        event_epoch = event.get("owner_epoch")
        if event_epoch is None or current_epoch is None:
            owner_epoch_status = "UNKNOWN"
        elif event_epoch < current_epoch:
            owner_epoch_status = "STALE"
        else:
            owner_epoch_status = "CURRENT"

        kind = event["event_type"]
        delivery_summary: dict[str, Any] | None = None
        if kind in ("AI_RESPONSE", "HUMAN_RESPONSE"):
            delivery_summary = deepcopy(
                delivery_summaries.get(
                    event_id,
                    {
                        "status": "UNKNOWN",
                        "confirmed": False,
                        "work_notification_verified": False,
                        "attempts": [],
                    },
                )
            )

        audio: dict[str, Any] | None = None
        if kind == "TRANSCRIPT":
            audio = _resolve_audio_access(
                session_id=session_id,
                event_id=event_id,
                recording_by_key=recording_by_key,
                recordings_by_session=recordings_by_session,
                recordings_by_audio_id=recordings_by_audio_id,
                revoked_consent_ids=revoked_consent_ids,
                viewer=viewer,
                now_dt=now_dt,
            )

        projected_work: dict[str, Any] | None = None
        projected_task: dict[str, Any] | None = None
        projected_operation: str | None = None
        projected_business_key: str | None = None
        projected_request_hash: str | None = None
        if kind == "TOOL_RECEIPT":
            work_ref = event["work"]
            work_case_ids = work_cases_from_events.get(work_ref["id"], set())
            can_expose_event_work = (
                can_view_work and _work_case_ids_allowed(work_case_ids, viewer.allowed_case_ids)
            )
            if can_expose_event_work:
                visible_works[work_ref["id"]] = deepcopy(work_ref)
                op_key = (event["operation"], event["business_key"])
                if op_key not in operations_map:
                    operations_map[op_key] = {
                        "operation": event["operation"],
                        "business_key": event["business_key"],
                        "task_id": event["task"]["id"],
                        "work_id": work_ref["id"],
                        "case_id": event["case"]["id"] if event["case"] is not None else None,
                        "request_hash": event["request_hash"],
                        "transaction_status": "UNKNOWN",
                        "authorizes_execution": False,
                    }
                projected_work = deepcopy(work_ref)
                projected_task = deepcopy(event["task"])
                projected_operation = event["operation"]
                projected_business_key = event["business_key"]
                projected_request_hash = event["request_hash"]
            else:
                has_omitted_items = True

        raw_identity_grant = event.get("identity_grant")
        if raw_identity_grant is not None and not can_expose_identity_pii:
            has_omitted_items = True
        projected_identity_grant = deepcopy(raw_identity_grant) if can_expose_identity_pii else None

        raw_approval = event.get("approval")
        if raw_approval is not None and not can_view_work:
            has_omitted_items = True
        projected_approval = deepcopy(raw_approval) if can_view_work else None

        raw_proposal = event.get("proposal")
        raw_proposal_revision = event.get("proposal_revision")
        if (raw_proposal is not None or raw_proposal_revision is not None) and not can_view_work:
            has_omitted_items = True
        projected_proposal = deepcopy(raw_proposal) if can_view_work else None
        projected_proposal_revision = raw_proposal_revision if can_view_work else None

        projected_events.append(
            {
                "event_id": event_id,
                "schema_version": event["schema_version"],
                "event_type": kind,
                "sequence": event["sequence"],
                "aggregate_version": event["aggregate_version"],
                "channel_sequence": event["channel_sequence"],
                "channel_type": conversation["channel_type"],
                "conversation": deepcopy(conversation["conversation"]),
                "account": deepcopy(conversation["account"]),
                "session": deepcopy(event["session"]),
                "case": deepcopy(event["case"]),
                "occurred_at": event["occurred_at"],
                "received_at": event["received_at"],
                "causation_id": event["causation_id"],
                "correlation_id": event["correlation_id"],
                "actor": deepcopy(event["actor"]),
                "visibility": event["visibility"],
                "retention": effective_retention,
                "content_available": content_available,
                "content_ref": content_ref,
                "content_hash": event["content_hash"],
                "producer": event.get("producer"),
                "source_event_id": event.get("source_event_id"),
                "segment": deepcopy(event.get("segment")),
                "delivery": deepcopy(event.get("delivery")),
                "delivery_summary": delivery_summary,
                "audio": audio,
                "evidence_links": visible_links,
                "identity_grant": projected_identity_grant,
                "consent": deepcopy(event.get("consent")),
                "approval": projected_approval,
                "owner_revision": event.get("owner_revision"),
                "owner_epoch": event_epoch,
                "owner_epoch_status": owner_epoch_status,
                "proposal": projected_proposal,
                "proposal_revision": projected_proposal_revision,
                "work": projected_work,
                "task": projected_task,
                "operation": projected_operation,
                "business_key": projected_business_key,
                "request_hash": projected_request_hash,
                "authorizes_execution": False,
            }
        )

    projected_sessions: list[dict[str, Any]] = []
    for session_id in sorted(sessions_by_id):
        session = sessions_by_id[session_id]
        session_case = session.get("case")
        if viewer.allowed_case_ids is not None:
            if session_case is not None and session_case["id"] not in viewer.allowed_case_ids:
                has_omitted_items = True
                continue
            if session_case is None:
                ev_cases = session_event_cases.get(session_id, set())
                if ev_cases and None not in ev_cases and not (ev_cases & viewer.allowed_case_ids):
                    has_omitted_items = True
                    continue
        conversation = conversations_by_id[session["conversation"]["id"]]
        raw_status = session["status"]
        conn_ev = connection_by_session.get(session_id)
        has_connection_evidence = (
            conn_ev is not None
            and conn_ev["verified"] is True
            and conn_ev["evidence_ref"] is not None
            and isinstance(conn_ev["provider_result_ref"], str)
            and bool(conn_ev["provider_result_ref"].strip())
            and conn_ev["connected_at"] is not None
            and _time(conn_ev["connected_at"]) <= now_dt
        )
        # 交還後同一 session 回到 ACTIVE。舊轉接收據只證明歷史接通。
        history_scope = conn_ev["history_scope"] if conn_ev else None
        connected_confirmed = raw_status == "ACTIVE" and has_connection_evidence and history_scope is None
        trusted_history = (
            has_connection_evidence and raw_status in ("CLOSED", "ACTIVE")
            and conversation["channel_type"] == "VOICE" and session_case is not None
            and history_scope == (session_case["id"], session["provider_session_ref"])
        )
        connection_status = (
            "CONNECTED" if connected_confirmed else (raw_status if raw_status != "ACTIVE" else "UNKNOWN")
        )
        show_connection_evidence = connected_confirmed or trusted_history
        session_projection: dict[str, Any] = {
            "session_id": session_id,
            "conversation_id": conversation["conversation"]["id"],
            "channel_type": conversation["channel_type"],
            "account": deepcopy(conversation["account"]),
            "provider_session_ref": session["provider_session_ref"],
            "case": deepcopy(session_case),
            "consent": deepcopy(session.get("consent")),
            "raw_status": raw_status,
            "connection_status": connection_status,
            "connected_confirmed": connected_confirmed,
            "connected_evidence_ref": deepcopy(conn_ev["evidence_ref"]) if show_connection_evidence else None,
            "provider_result_ref": conn_ev["provider_result_ref"] if show_connection_evidence else None,
            "connected_at": conn_ev["connected_at"] if show_connection_evidence else None,
        }
        if conversation["channel_type"] == "VOICE":
            session_projection["audio"] = _resolve_audio_access(
                session_id=session_id,
                event_id=None,
                recording_by_key=recording_by_key,
                recordings_by_session=recordings_by_session,
                recordings_by_audio_id=recordings_by_audio_id,
                revoked_consent_ids=revoked_consent_ids,
                viewer=viewer,
                now_dt=now_dt,
            )
        projected_sessions.append(session_projection)

    header_cases = [
        deepcopy(case_ref)
        for case_ref in sorted(validated["cases"], key=lambda row: row["id"])
        if viewer.allowed_case_ids is None or case_ref["id"] in viewer.allowed_case_ids
    ]
    header_works = [visible_works[work_id] for work_id in sorted(visible_works)]

    if not projected_events:
        view_state = "EMPTY"
    elif has_omitted_items:
        view_state = "PARTIAL"
    else:
        view_state = "READY"

    return deepcopy(
        {
            "schema_version": validated["schema_version"],
            "view_state": view_state,
            "has_omitted_items": has_omitted_items,
            "header": {
                "tenant_id": validated["tenant_id"],
                "thread": deepcopy(validated["thread"]),
                "revision": validated["revision"],
                "schema_version": validated["schema_version"],
                "environment": validated["environment"],
                "identity": identity_header,
                "ownership": ownership_header,
                "cases": header_cases,
                "works": header_works,
                "active_case": active_case_out,
                "active_case_status": active_case_status,
                "active_work": active_work_out,
                "active_work_status": active_work_status,
                "source_of_truth": "SERVER_EVENT_LOG",
                "uses_browser_storage": False,
                "authorizes_execution": False,
            },
            "sessions": projected_sessions,
            "events": projected_events,
            "operations": list(operations_map.values()),
            "authorizes_execution": False,
            "read_only": True,
        }
    )
