"""Domain-neutral data contracts for the pinned DRTS Voice Gateway boundary.

Pinned read-only upstream reference:
  ajoe734/drts-fleet-platform @ 5dc60feff7d3b0c087433b3a985906cf35c091de

This module intentionally carries NO taxi/ride/fleet domain schemas, NO hardcoded
tool names, and NO database or network I/O.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import re
from typing import Any, Callable
from uuid import UUID

PINNED_DRTS_SHA = "5dc60feff7d3b0c087433b3a985906cf35c091de"
GATEWAY_SCHEMA_VERSION = "1.0"
GATEWAY_CONTRACT_VERSION = "2026-12-21.v1"
MEDIA_EVENT_VERSION = "1.0"

_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,99}$")
_SCHEMA_VER_RE = re.compile(r"^[0-9]+\.[0-9]+$")
_BIZ_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]*:[A-Za-z0-9_.:-]+$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_TS_RE = re.compile(
    r"^\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)$"
)


class VerificationTier(str, Enum):
    """Explicitly separates contract tests, loopback simulation, and real media."""

    CONTRACT_UNIT = "CONTRACT_UNIT"
    LOOPBACK_SIMULATION = "LOOPBACK_SIMULATION"
    REAL_MEDIA_CARRIER = "REAL_MEDIA_CARRIER"


class TransportKind(str, Enum):
    PBX_ARI_EXTERNAL_MEDIA = "PBX_ARI_EXTERNAL_MEDIA"
    SIP_TRUNK = "SIP_TRUNK"
    WEBRTC = "WEBRTC"


class ControlOwner(str, Enum):
    AI = "AI"
    COORDINATOR = "COORDINATOR"
    HUMAN = "HUMAN"


class SessionState(str, Enum):
    ADMITTED = "ADMITTED"
    ACTIVE = "ACTIVE"
    TRANSFERRING = "TRANSFERRING"
    HUMAN_CONTROLLED = "HUMAN_CONTROLLED"
    DISCONNECTED = "DISCONNECTED"
    CLOSED = "CLOSED"


class ToolSideEffect(str, Enum):
    READ = "READ"
    PREPARE = "PREPARE"
    MUTATE = "MUTATE"
    HANDOFF = "HANDOFF"


class ToolOutcome(str, Enum):
    OK = "ok"
    NEEDS_INPUT = "needs_input"
    NEEDS_IDENTITY = "needs_identity"
    NEEDS_CONFIRMATION = "needs_confirmation"
    PENDING = "pending"
    UNKNOWN = "unknown"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"


class RecordingDecision(str, Enum):
    NOT_REQUESTED = "NOT_REQUESTED"
    NOTICE_GIVEN = "NOTICE_GIVEN"
    GRANTED = "GRANTED"
    DECLINED = "DECLINED"
    REVOKED = "REVOKED"


class RecordingProofKind(str, Enum):
    DTMF = "DTMF"
    SPOKEN_ATTESTATION = "SPOKEN_ATTESTATION"
    POLICY_DISABLED = "POLICY_DISABLED"
    NONE = "NONE"


class TransferState(str, Enum):
    REQUESTED = "REQUESTED"
    RESERVED = "RESERVED"
    RINGING = "RINGING"
    BRIDGED_CONNECTED = "BRIDGED_CONNECTED"
    FAILED_NO_AGENT = "FAILED_NO_AGENT"
    CANCELLED = "CANCELLED"


def _require_nonblank(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-blank string")


def _require_optional_nonblank(value: Any, name: str) -> None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} must be None or a non-blank string")


def _require_uuid(value: str, name: str) -> None:
    _require_nonblank(value, name)
    parsed = UUID(value)
    if str(parsed) != value:
        raise ValueError(f"{name} must be a canonical lowercase UUID")


def _require_timestamp(value: str, name: str) -> None:
    if not isinstance(value, str) or not _ISO_TS_RE.fullmatch(value):
        raise ValueError(f"{name} must be a timezone-aware ISO-8601 timestamp")
    datetime.fromisoformat(value.upper().replace("Z", "+00:00"))


def _require_nonneg_int(value: int, name: str) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _require_pos_int(value: int, name: str) -> None:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def validate_business_operation_key(value: Any) -> None:
    if value is not None and (
        not isinstance(value, str) or len(value) > 200 or not _BIZ_KEY_RE.fullmatch(value)
    ):
        raise ValueError("invalid business_operation_key format")


def validate_deadline_ms(value: Any) -> None:
    if type(value) is not int or not (1 <= value <= 30_000):
        raise ValueError("deadline_ms must be between 1 and 30000")


def _deep_snapshot_json_value(value: Any, _active: set[int]) -> Any:
    """Recursively validate and clone a strictly JSON-representable value.

    - Permits None, bool, int, finite float, str, list, and dict with str keys.
    - Rejects circular references by tracking containers on the active recursion stack.
    - Permits legitimate DAG-shared (non-circular) nested dicts/lists, cloning each
      occurrence independently so downstream mutation never aliases across branches.
    - Rejects non-finite floats (NaN/Inf), non-str dict keys, and non-JSON types
      (bytes, set, tuple, Lock, custom objects, non-plain dict/list/scalar subclasses).
    """
    if value is None:
        return None
    vtype = type(value)
    if vtype is bool or vtype is int or vtype is str:
        return value
    if vtype is float:
        if not math.isfinite(value):
            raise ValueError("non-finite float is not JSON-representable")
        return value
    if vtype is dict:
        obj_id = id(value)
        if obj_id in _active:
            raise ValueError("circular reference detected")
        _active.add(obj_id)
        try:
            out: dict[str, Any] = {}
            for k, v in value.items():
                if type(k) is not str:
                    raise ValueError("JSON object keys must be strings")
                out[k] = _deep_snapshot_json_value(v, _active)
            return out
        finally:
            _active.remove(obj_id)
    if vtype is list:
        obj_id = id(value)
        if obj_id in _active:
            raise ValueError("circular reference detected")
        _active.add(obj_id)
        try:
            return [_deep_snapshot_json_value(item, _active) for item in value]
        finally:
            _active.remove(obj_id)
    raise ValueError("value is not JSON-representable")


def deep_snapshot_dict(mapping: dict[str, Any]) -> dict[str, Any]:
    """Return an independent plain dict deep copy of a strictly JSON-representable mapping."""
    if type(mapping) is not dict:
        raise ValueError("value must be a plain JSON object dict")
    try:
        return _deep_snapshot_json_value(mapping, set())
    except RecursionError as exc:
        raise ValueError("maximum nesting depth exceeded") from exc


def canonical_json_hash(snapshot: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of an already-snapshotted JSON object dict.

    Canonicalization rule: UTF-8 JSON with sort_keys=True, separators=(',', ':'),
    ensure_ascii=True, allow_nan=False. Identical to connectors.idempotency.request_hash
    for all strictly JSON-representable objects.
    """
    canonical = json.dumps(
        snapshot,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def media_event_payload_hash(payload: dict[str, Any]) -> str:
    """Validate JSON-representability and compute canonical SHA-256 payload_hash."""
    return canonical_json_hash(deep_snapshot_dict(payload))


@dataclass(frozen=True)
class ToolDefinition:
    """Domain-neutral declaration of a single injectable tool."""

    name: str
    description: str
    side_effect: ToolSideEffect
    required_params: tuple[str, ...] = ()
    optional_params: tuple[str, ...] = ()
    allowed_owners: tuple[ControlOwner, ...] = (ControlOwner.AI,)
    schema_version: str = "1.0"

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _TOOL_NAME_RE.fullmatch(self.name):
            raise ValueError(f"invalid tool name: {self.name!r}")
        _require_nonblank(self.description, "description")
        if not _SCHEMA_VER_RE.fullmatch(self.schema_version):
            raise ValueError(f"invalid tool schema_version: {self.schema_version!r}")
        if not self.allowed_owners:
            raise ValueError("allowed_owners must be non-empty")
        for param in self.required_params + self.optional_params:
            _require_nonblank(param, "param")
        if set(self.required_params) & set(self.optional_params):
            raise ValueError(f"tool {self.name} has overlapping required and optional params")

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "side_effect": self.side_effect.value,
            "required_params": list(self.required_params),
            "optional_params": list(self.optional_params),
            "allowed_owners": [owner.value for owner in self.allowed_owners],
            "schema_version": self.schema_version,
        }


@dataclass(frozen=True)
class TrustedExecutionContext:
    tenant_id: str
    catalog_id: str
    voice_session_id: str
    conversation_thread_id: str
    case_id: str
    principal_grant_ref: str
    control_owner: ControlOwner
    owner_epoch: int
    session_version: int
    connection_generation: int
    provider_response_id: str
    provider_call_id: str
    execution_ref: str
    business_operation_key: str | None
    source_utterance_refs: tuple[str, ...]
    input_epoch: int
    last_processed_input_sequence: int
    playback_generation: int
    playback_sequence: int
    confirmation_evidence_ref: str | None = None

    def __post_init__(self) -> None:
        _require_uuid(self.tenant_id, "tenant_id")
        _require_nonblank(self.catalog_id, "catalog_id")
        _require_nonblank(self.voice_session_id, "voice_session_id")
        _require_uuid(self.conversation_thread_id, "conversation_thread_id")
        _require_uuid(self.case_id, "case_id")
        _require_nonblank(self.principal_grant_ref, "principal_grant_ref")
        _require_nonneg_int(self.owner_epoch, "owner_epoch")
        _require_pos_int(self.session_version, "session_version")
        _require_pos_int(self.connection_generation, "connection_generation")
        _require_nonblank(self.provider_response_id, "provider_response_id")
        _require_nonblank(self.provider_call_id, "provider_call_id")
        _require_nonblank(self.execution_ref, "execution_ref")
        validate_business_operation_key(self.business_operation_key)
        _require_nonneg_int(self.input_epoch, "input_epoch")
        _require_nonneg_int(self.last_processed_input_sequence, "last_processed_input_sequence")
        _require_pos_int(self.playback_generation, "playback_generation")
        _require_nonneg_int(self.playback_sequence, "playback_sequence")

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "catalog_id": self.catalog_id,
            "voice_session_id": self.voice_session_id,
            "conversation_thread_id": self.conversation_thread_id,
            "case_id": self.case_id,
            "principal_grant_ref": self.principal_grant_ref,
            "control_owner": self.control_owner.value,
            "owner_epoch": self.owner_epoch,
            "session_version": self.session_version,
            "connection_generation": self.connection_generation,
            "provider_response_id": self.provider_response_id,
            "provider_call_id": self.provider_call_id,
            "execution_ref": self.execution_ref,
            "business_operation_key": self.business_operation_key,
            "source_utterance_refs": list(self.source_utterance_refs),
            "input_epoch": self.input_epoch,
            "last_processed_input_sequence": self.last_processed_input_sequence,
            "playback_generation": self.playback_generation,
            "playback_sequence": self.playback_sequence,
            "confirmation_evidence_ref": self.confirmation_evidence_ref,
        }


@dataclass(frozen=True)
class ToolExecutionRequest:
    tool_name: str
    arguments: dict[str, Any]
    trusted_context: TrustedExecutionContext
    deadline_ms: int = 5000
    schema_version: str = GATEWAY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.schema_version, str) or self.schema_version != GATEWAY_SCHEMA_VERSION:
            raise ValueError(f"schema_version must equal {GATEWAY_SCHEMA_VERSION!r}")
        if not isinstance(self.tool_name, str) or not _TOOL_NAME_RE.fullmatch(self.tool_name):
            raise ValueError("invalid tool_name")
        if type(self.arguments) is not dict or not all(type(k) is str for k in self.arguments):
            raise ValueError("arguments must be a dict with string keys")
        try:
            args_snapshot = deep_snapshot_dict(self.arguments)
        except Exception as exc:
            raise ValueError("arguments must be JSON-representable without circular references") from exc
        object.__setattr__(self, "arguments", args_snapshot)
        validate_deadline_ms(self.deadline_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tool_name": self.tool_name,
            "arguments": deep_snapshot_dict(self.arguments),
            "trusted_context": self.trusted_context.to_dict(),
            "deadline_ms": self.deadline_ms,
        }


@dataclass(frozen=True)
class ToolExecutionResult:
    tool_name: str
    outcome: ToolOutcome
    correlation_ref: str
    operation_ref: str | None
    business_operation_key: str | None
    reconciliation_token: str | None
    data: dict[str, Any]
    error_code: str | None
    error_message: str | None
    retryable: bool
    evidence_refs: tuple[str, ...]
    source_connection_generation: int
    schema_version: str = GATEWAY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.schema_version, str) or self.schema_version != GATEWAY_SCHEMA_VERSION:
            raise ValueError(f"schema_version must equal {GATEWAY_SCHEMA_VERSION!r}")
        if not isinstance(self.tool_name, str) or not _TOOL_NAME_RE.fullmatch(self.tool_name):
            raise ValueError("invalid tool_name")
        if not isinstance(self.outcome, ToolOutcome):
            raise ValueError("outcome must be a ToolOutcome")
        _require_nonblank(self.correlation_ref, "correlation_ref")
        _require_optional_nonblank(self.operation_ref, "operation_ref")
        validate_business_operation_key(self.business_operation_key)
        _require_optional_nonblank(self.reconciliation_token, "reconciliation_token")
        if type(self.data) is not dict or not all(type(k) is str for k in self.data):
            raise ValueError("data must be a dict with string keys")
        try:
            data_snapshot = deep_snapshot_dict(self.data)
        except Exception as exc:
            raise ValueError("data must be JSON-representable without circular references") from exc
        object.__setattr__(self, "data", data_snapshot)
        _require_optional_nonblank(self.error_code, "error_code")
        if self.error_message is not None and (
            not isinstance(self.error_message, str) or len(self.error_message) > 1000
        ):
            raise ValueError("error_message must be None or a string of at most 1000 characters")
        if not isinstance(self.retryable, bool):
            raise ValueError("retryable must be a boolean")
        if not isinstance(self.evidence_refs, tuple) or not all(
            isinstance(ref, str) and bool(ref.strip()) for ref in self.evidence_refs
        ):
            raise ValueError("evidence_refs must be a tuple of non-blank strings")
        _require_pos_int(self.source_connection_generation, "source_connection_generation")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tool_name": self.tool_name,
            "outcome": self.outcome.value,
            "correlation_ref": self.correlation_ref,
            "operation_ref": self.operation_ref,
            "business_operation_key": self.business_operation_key,
            "reconciliation_token": self.reconciliation_token,
            "data": deep_snapshot_dict(self.data),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "retryable": self.retryable,
            "evidence_refs": list(self.evidence_refs),
            "source_connection_generation": self.source_connection_generation,
        }


ToolExecutor = Callable[[ToolExecutionRequest], ToolExecutionResult]


@dataclass(frozen=True)
class CatalogRegistration:
    """Isolated domain catalog injected into a shared VoiceGatewayBoundary."""

    catalog_id: str
    domain_namespace: str
    allowed_tenant_ids: tuple[str, ...]
    callback_endpoint_ref: str
    recording_policy_namespace: str
    transfer_queue_namespace: str
    tools: tuple[ToolDefinition, ...]
    executor: ToolExecutor = field(repr=False)
    schema_version: str = GATEWAY_SCHEMA_VERSION
    contract_version: str = GATEWAY_CONTRACT_VERSION
    pinned_drts_sha: str = PINNED_DRTS_SHA

    def __post_init__(self) -> None:
        _require_nonblank(self.catalog_id, "catalog_id")
        _require_nonblank(self.domain_namespace, "domain_namespace")
        if not self.allowed_tenant_ids:
            raise ValueError("allowed_tenant_ids must be non-empty")
        for tid in self.allowed_tenant_ids:
            _require_uuid(tid, "allowed_tenant_ids[]")
        if len(set(self.allowed_tenant_ids)) != len(self.allowed_tenant_ids):
            raise ValueError("allowed_tenant_ids must be unique")
        _require_nonblank(self.callback_endpoint_ref, "callback_endpoint_ref")
        _require_nonblank(self.recording_policy_namespace, "recording_policy_namespace")
        _require_nonblank(self.transfer_queue_namespace, "transfer_queue_namespace")
        if not self.tools:
            raise ValueError("catalog must declare at least one tool")
        tool_names = [tool.name for tool in self.tools]
        if len(set(tool_names)) != len(tool_names):
            raise ValueError("duplicate tool names inside catalog")
        if not isinstance(self.schema_version, str) or self.schema_version != GATEWAY_SCHEMA_VERSION:
            raise ValueError(f"schema_version must equal {GATEWAY_SCHEMA_VERSION!r}")
        if not isinstance(self.contract_version, str) or self.contract_version != GATEWAY_CONTRACT_VERSION:
            raise ValueError(f"contract_version must equal {GATEWAY_CONTRACT_VERSION!r}")
        if self.pinned_drts_sha != PINNED_DRTS_SHA:
            raise ValueError(f"pinned_drts_sha must equal {PINNED_DRTS_SHA}")

    def manifest_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "contract_version": self.contract_version,
            "pinned_drts_sha": self.pinned_drts_sha,
            "catalog_id": self.catalog_id,
            "domain_namespace": self.domain_namespace,
            "allowed_tenant_ids": list(self.allowed_tenant_ids),
            "callback_endpoint_ref": self.callback_endpoint_ref,
            "recording_policy_namespace": self.recording_policy_namespace,
            "transfer_queue_namespace": self.transfer_queue_namespace,
            "tools": [tool.to_dict() for tool in self.tools],
        }


@dataclass(frozen=True)
class AdmissionGrant:
    grant_token: str = field(repr=False)
    admission_epoch: int
    tenant_id: str
    catalog_id: str
    voice_session_id: str
    conversation_thread_id: str
    case_id: str
    transport: TransportKind
    owner_epoch: int
    control_owner: ControlOwner
    verification_tier: VerificationTier
    grant_expires_at: str
    production_enabled: bool = False
    schema_version: str = GATEWAY_SCHEMA_VERSION

    def to_admission_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tenant_id": self.tenant_id,
            "catalog_id": self.catalog_id,
            "voice_session_id": self.voice_session_id,
            "conversation_thread_id": self.conversation_thread_id,
            "case_id": self.case_id,
            "transport": self.transport.value,
            "admission_epoch": self.admission_epoch,
            "owner_epoch": self.owner_epoch,
            "control_owner": self.control_owner.value,
            "verification_tier": self.verification_tier.value,
            "grant_expires_at": self.grant_expires_at,
            "production_enabled": self.production_enabled,
        }


@dataclass(frozen=True)
class VoiceSessionRecord:
    tenant_id: str
    catalog_id: str
    voice_session_id: str
    conversation_thread_id: str
    case_id: str
    transport: TransportKind
    state: SessionState
    admission_epoch: int
    owner_epoch: int
    control_owner: ControlOwner
    session_version: int
    connection_generation: int
    verification_tier: VerificationTier
    principal_grant_ref: str


@dataclass(frozen=True)
class RecordingConsentRecord:
    consent_id: str
    tenant_id: str
    catalog_id: str
    voice_session_id: str
    notice_ref: str | None
    notice_played_evidence_ref: str | None
    decision: RecordingDecision
    channel_proof: RecordingProofKind
    recording_active: bool
    live_voice_allowed: bool
    transcript_retention_allowed: bool
    manifest_ref: str | None
    schema_version: str = GATEWAY_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "consent_id": self.consent_id,
            "tenant_id": self.tenant_id,
            "catalog_id": self.catalog_id,
            "voice_session_id": self.voice_session_id,
            "notice_ref": self.notice_ref,
            "notice_played_evidence_ref": self.notice_played_evidence_ref,
            "decision": self.decision.value,
            "channel_proof": self.channel_proof.value,
            "recording_active": self.recording_active,
            "live_voice_allowed": self.live_voice_allowed,
            "transcript_retention_allowed": self.transcript_retention_allowed,
            "manifest_ref": self.manifest_ref,
        }


@dataclass(frozen=True)
class TransferRecord:
    transfer_id: str
    tenant_id: str
    catalog_id: str
    voice_session_id: str
    target_queue: str
    state: TransferState
    owner_epoch_before: int
    owner_epoch_after: int
    connected_evidence_ref: str | None
    followup_preserved: bool
    occurred_at: str
    schema_version: str = GATEWAY_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "transfer_id": self.transfer_id,
            "tenant_id": self.tenant_id,
            "catalog_id": self.catalog_id,
            "voice_session_id": self.voice_session_id,
            "target_queue": self.target_queue,
            "state": self.state.value,
            "owner_epoch_before": self.owner_epoch_before,
            "owner_epoch_after": self.owner_epoch_after,
            "connected_evidence_ref": self.connected_evidence_ref,
            "followup_preserved": self.followup_preserved,
            "occurred_at": self.occurred_at,
        }


@dataclass(frozen=True)
class CallbackRecord:
    callback_id: str
    tenant_id: str
    catalog_id: str
    voice_session_id: str
    callback_endpoint_ref: str
    event_type: str
    correlation_ref: str
    occurred_at: str
    payload: dict[str, Any]
    schema_version: str = GATEWAY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if type(self.payload) is not dict:
            raise ValueError("payload must be a plain JSON object dict")
        try:
            payload_snapshot = deep_snapshot_dict(self.payload)
        except Exception as exc:
            raise ValueError("payload must be JSON-representable without circular references") from exc
        object.__setattr__(self, "payload", payload_snapshot)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "callback_id": self.callback_id,
            "tenant_id": self.tenant_id,
            "catalog_id": self.catalog_id,
            "voice_session_id": self.voice_session_id,
            "callback_endpoint_ref": self.callback_endpoint_ref,
            "event_type": self.event_type,
            "correlation_ref": self.correlation_ref,
            "occurred_at": self.occurred_at,
            "payload": deep_snapshot_dict(self.payload),
        }


@dataclass(frozen=True)
class PlaybackTimingEvidence:
    """Separates generated, sent, queued, confirmed (played), and recorded ms."""

    playback_generation: int
    playback_sequence: int
    outcome: str
    generated_audio_ms: int
    sent_audio_ms: int
    queued_audio_ms: int
    confirmed_audio_ms: int | None
    recorded_audio_ms: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "playback_generation": self.playback_generation,
            "playback_sequence": self.playback_sequence,
            "outcome": self.outcome,
            "generated_audio_ms": self.generated_audio_ms,
            "sent_audio_ms": self.sent_audio_ms,
            "queued_audio_ms": self.queued_audio_ms,
            "confirmed_audio_ms": self.confirmed_audio_ms,
            "recorded_audio_ms": self.recorded_audio_ms,
        }


@dataclass(frozen=True)
class MediaEventEnvelope:
    event_version: str
    event_id: str
    source_event_id: str
    sequence: int
    tenant_id: str
    catalog_id: str
    voice_session_id: str
    transport: TransportKind
    verification_tier: VerificationTier
    connection_generation: int
    owner_epoch: int
    playback_generation: int
    playback_sequence: int
    response_id: str | None
    item_id: str | None
    call_id: str | None
    kind: str
    occurred_at: str
    payload_hash: str
    payload: dict[str, Any]

    def __post_init__(self) -> None:
        _require_nonblank(self.event_version, "event_version")
        _require_nonblank(self.event_id, "event_id")
        _require_nonblank(self.source_event_id, "source_event_id")
        _require_pos_int(self.sequence, "sequence")
        _require_uuid(self.tenant_id, "tenant_id")
        _require_nonblank(self.catalog_id, "catalog_id")
        _require_nonblank(self.voice_session_id, "voice_session_id")
        _require_pos_int(self.connection_generation, "connection_generation")
        _require_nonneg_int(self.owner_epoch, "owner_epoch")
        _require_pos_int(self.playback_generation, "playback_generation")
        _require_nonneg_int(self.playback_sequence, "playback_sequence")
        _require_nonblank(self.kind, "kind")
        _require_timestamp(self.occurred_at, "occurred_at")
        if not isinstance(self.payload_hash, str) or not _HEX64_RE.fullmatch(self.payload_hash):
            raise ValueError("payload_hash must be 64 lowercase hex characters")
        if type(self.payload) is not dict:
            raise ValueError("payload must be a plain JSON object dict")
        try:
            payload_snapshot = deep_snapshot_dict(self.payload)
        except Exception as exc:
            raise ValueError("payload must be JSON-representable without circular references") from exc
        object.__setattr__(self, "payload", payload_snapshot)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_version": self.event_version,
            "event_id": self.event_id,
            "source_event_id": self.source_event_id,
            "sequence": self.sequence,
            "tenant_id": self.tenant_id,
            "catalog_id": self.catalog_id,
            "voice_session_id": self.voice_session_id,
            "transport": self.transport.value,
            "verification_tier": self.verification_tier.value,
            "connection_generation": self.connection_generation,
            "owner_epoch": self.owner_epoch,
            "playback_generation": self.playback_generation,
            "playback_sequence": self.playback_sequence,
            "response_id": self.response_id,
            "item_id": self.item_id,
            "call_id": self.call_id,
            "kind": self.kind,
            "occurred_at": self.occurred_at,
            "payload_hash": self.payload_hash,
            "payload": deep_snapshot_dict(self.payload),
        }
