"""Domain-neutral Voice Gateway boundary reusing Travel's Connector SDK.

This boundary enforces:
- 4-dimension CapabilityDescriptor gating (support/auth/consent/availability)
- Disjoint dual-catalog registration and tenant/catalog/tool/operation/callback/
  recording-consent/transfer isolation
- Single-use expiring AdmissionGrant with epoch superseding
- Server-owned TrustedExecutionContext (rejects forbidden privilege keys in model args)
- Native duplex media event version pinning, replay/tamper guard, barge-in output
  fence, reconnect generation fencing, and timeout -> UNKNOWN reconciliation
- Explicit separation of CONTRACT_UNIT, LOOPBACK_SIMULATION, and REAL_MEDIA_CARRIER

Pinned read-only DRTS reference: 5dc60feff7d3b0c087433b3a985906cf35c091de.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hmac
import secrets
import threading
from typing import Any, Callable, Mapping
from uuid import uuid4

from connectors.base import Connector
from connectors.errors import BusinessKeyConflictError
from connectors.idempotency import IdempotencyStore, request_hash
from connectors.types import (
    AuthorizationState,
    CapabilityDescriptor,
    CapabilityVerification,
    ConnectorMode,
    Failed,
    MerchantConsentState,
    OperationalAvailability,
    Pending,
    SideEffect,
    SideEffectDisposition,
    Succeeded,
    SupportLevel,
    Unknown,
)

from .errors import (
    CallbackIsolationError,
    CatalogIsolationError,
    HandoffIsolationError,
    MediaContractError,
    OperationConflictError,
    RecordingConsentError,
    SessionAuthorityError,
    TenantIsolationError,
)
from .media import PlaybackOutputFence, ReplayGuard, validate_transport_start
from .types import (
    GATEWAY_SCHEMA_VERSION,
    MEDIA_EVENT_VERSION,
    PINNED_DRTS_SHA,
    AdmissionGrant,
    CallbackRecord,
    CatalogRegistration,
    ControlOwner,
    MediaEventEnvelope,
    RecordingConsentRecord,
    RecordingDecision,
    RecordingProofKind,
    SessionState,
    ToolDefinition,
    ToolExecutionRequest,
    ToolExecutionResult,
    ToolOutcome,
    ToolSideEffect,
    TransferRecord,
    TransferState,
    TransportKind,
    TrustedExecutionContext,
    VerificationTier,
    VoiceSessionRecord,
    canonical_json_hash,
    deep_snapshot_dict,
    validate_business_operation_key,
    validate_deadline_ms,
)

CAP_SESSION_CONTROL = "voice.gateway.session_control"
CAP_TRANSPORT_MAP: dict[TransportKind, str] = {
    TransportKind.PBX_ARI_EXTERNAL_MEDIA: "voice.gateway.transport.pbx_ari_external_media",
    TransportKind.SIP_TRUNK: "voice.gateway.transport.sip_trunk",
    TransportKind.WEBRTC: "voice.gateway.transport.webrtc",
}

ALLOWED_MEDIA_EVENT_KINDS: frozenset[str] = frozenset(
    {
        "session_admitted",
        "media_start",
        "session_ready",
        "response_started",
        "audio_output",
        "audio_output_done",
        "media_xoff",
        "media_xon",
        "playback_flushed",
        "playback_confirmed",
        "input_speech_started",
        "input_speech_stopped",
        "input_transcript",
        "barge_in_truncated",
        "response_cancelled",
        "response_terminal",
        "tool_proposal",
        "tool_result_submitted",
        "application_event_appended",
        "reconnecting",
        "reconnected",
        "disconnected",
        "ended",
        "diagnostic",
        "error",
    }
)

_PENDING_TRANSFER_STATES: frozenset[TransferState] = frozenset(
    {
        TransferState.REQUESTED,
        TransferState.RESERVED,
        TransferState.RINGING,
    }
)

_WRITE_SIDE_EFFECTS: frozenset[ToolSideEffect] = frozenset(
    {
        ToolSideEffect.PREPARE,
        ToolSideEffect.MUTATE,
        ToolSideEffect.HANDOFF,
    }
)

FORBIDDEN_MODEL_ARG_KEYS: frozenset[str] = frozenset(
    {
        "tenant_id",
        "catalog_id",
        "owner_epoch",
        "control_owner",
        "confirmed",
        "principal_grant_ref",
        "admission_epoch",
        "case_id",
        "conversation_thread_id",
        "voice_session_id",
    }
)


def default_development_capabilities(
    *, account_id: str = "dev-voice-gateway-contract", checked_at: str = "2026-12-21T00:00:00Z"
) -> dict[str, CapabilityDescriptor]:
    """Development/contract-only capability map. Every production_enabled is False."""
    return {
        CAP_SESSION_CONTROL: CapabilityDescriptor(
            capability_key=CAP_SESSION_CONTROL,
            support=SupportLevel.SUPPORTED,
            authorization_state=AuthorizationState.ACTIVE,
            merchant_consent=MerchantConsentState.GRANTED,
            operational_availability=OperationalAvailability.AVAILABLE,
            mode=ConnectorMode.SYNC,
            inventory_model="VOICE_SESSION",
            side_effect=SideEffect.WRITE,
            verification=CapabilityVerification(
                account_id=account_id,
                environment="MOCK",
                api_product_version=f"drts-{PINNED_DRTS_SHA[:8]}-contract",
                checked_at=checked_at,
                sandbox_evidence="contract-only-no-live-media",
                production_enabled=False,
            ),
        ),
        CAP_TRANSPORT_MAP[TransportKind.PBX_ARI_EXTERNAL_MEDIA]: CapabilityDescriptor(
            capability_key=CAP_TRANSPORT_MAP[TransportKind.PBX_ARI_EXTERNAL_MEDIA],
            support=SupportLevel.SUPPORTED,
            authorization_state=AuthorizationState.ACTIVE,
            merchant_consent=MerchantConsentState.GRANTED,
            operational_availability=OperationalAvailability.AVAILABLE,
            mode=ConnectorMode.SYNC,
            inventory_model="PBX_MEDIA_LEG",
            side_effect=SideEffect.WRITE,
            restrictions=("loopback_only_not_real_carrier",),
            verification=CapabilityVerification(
                account_id=account_id,
                environment="MOCK",
                api_product_version="asterisk-22.6.0-chan_websocket",
                checked_at=checked_at,
                sandbox_evidence="drts-5dc60fef-contract-and-loopback-only",
                production_enabled=False,
            ),
        ),
        CAP_TRANSPORT_MAP[TransportKind.SIP_TRUNK]: CapabilityDescriptor(
            capability_key=CAP_TRANSPORT_MAP[TransportKind.SIP_TRUNK],
            support=SupportLevel.UNVERIFIED,
            authorization_state=AuthorizationState.MISSING,
            merchant_consent=MerchantConsentState.MISSING,
            operational_availability=OperationalAvailability.UNAVAILABLE,
            mode=ConnectorMode.SYNC,
            inventory_model="SIP_CALL_LEG",
            side_effect=SideEffect.WRITE,
            restrictions=("requires_external_sip_carrier_and_pjsip_trunk",),
            verification=CapabilityVerification(
                account_id=account_id,
                environment="MOCK",
                api_product_version="unverified",
                checked_at=checked_at,
                sandbox_evidence=None,
                production_enabled=False,
            ),
        ),
        CAP_TRANSPORT_MAP[TransportKind.WEBRTC]: CapabilityDescriptor(
            capability_key=CAP_TRANSPORT_MAP[TransportKind.WEBRTC],
            support=SupportLevel.UNSUPPORTED,
            authorization_state=AuthorizationState.MISSING,
            merchant_consent=MerchantConsentState.MISSING,
            operational_availability=OperationalAvailability.UNAVAILABLE,
            mode=ConnectorMode.SYNC,
            inventory_model="WEBRTC_PEER",
            side_effect=SideEffect.WRITE,
            restrictions=("UPSTREAM-GAP-05: no WebRTC implementation in DRTS 5dc60fef",),
            verification=CapabilityVerification(
                account_id=account_id,
                environment="MOCK",
                api_product_version="missing",
                checked_at=checked_at,
                sandbox_evidence=None,
                production_enabled=False,
            ),
        ),
    }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))


def _clone_tool_result(
    result: ToolExecutionResult, *, correlation_ref: str | None = None
) -> ToolExecutionResult:
    """Return an independent deep-snapshotted copy of a ToolExecutionResult."""
    return ToolExecutionResult(
        tool_name=result.tool_name,
        outcome=result.outcome,
        correlation_ref=result.correlation_ref if correlation_ref is None else correlation_ref,
        operation_ref=result.operation_ref,
        business_operation_key=result.business_operation_key,
        reconciliation_token=result.reconciliation_token,
        data=deep_snapshot_dict(result.data),
        error_code=result.error_code,
        error_message=result.error_message,
        retryable=result.retryable,
        evidence_refs=tuple(result.evidence_refs),
        source_connection_generation=result.source_connection_generation,
        schema_version=result.schema_version,
    )


def _clone_callback_record(cb: CallbackRecord) -> CallbackRecord:
    """Return an independent deep-snapshotted copy of a CallbackRecord."""
    return CallbackRecord(
        callback_id=cb.callback_id,
        tenant_id=cb.tenant_id,
        catalog_id=cb.catalog_id,
        voice_session_id=cb.voice_session_id,
        callback_endpoint_ref=cb.callback_endpoint_ref,
        event_type=cb.event_type,
        correlation_ref=cb.correlation_ref,
        occurred_at=cb.occurred_at,
        payload=deep_snapshot_dict(cb.payload),
        schema_version=cb.schema_version,
    )


def _to_operation_result(result: ToolExecutionResult, observed_at: str):
    if result.outcome is ToolOutcome.PENDING:
        return Pending(
            external_reference=result.operation_ref or result.correlation_ref,
            reconciliation_token=result.reconciliation_token or f"rec:{result.correlation_ref}",
            pending_reason=result.error_message or "pending_external_operation",
            evidence_refs=result.evidence_refs,
            observed_at=observed_at,
        )
    if result.outcome is ToolOutcome.UNKNOWN:
        return Unknown(
            reconciliation_token=result.reconciliation_token or f"rec:{result.correlation_ref}",
            reason_code=result.error_code or "PROVIDER_TIMEOUT",
            dispatch_evidence_ref=(
                result.evidence_refs[0] if result.evidence_refs else f"ev:{result.correlation_ref}"
            ),
            observed_at=observed_at,
            external_reference=result.operation_ref,
        )
    if result.outcome in (ToolOutcome.REJECTED, ToolOutcome.UNAVAILABLE):
        return Failed(
            code=result.error_code or result.outcome.value.upper(),
            message=result.error_message or result.outcome.value,
            retryable=result.retryable,
            side_effect_disposition=SideEffectDisposition.NOT_APPLIED,
            evidence_refs=result.evidence_refs,
            observed_at=observed_at,
        )
    return Succeeded(
        external_reference=result.operation_ref or result.correlation_ref,
        data=deep_snapshot_dict(result.data),
        evidence_refs=result.evidence_refs or (f"ev:{result.correlation_ref}",),
        observed_at=observed_at,
    )


def _validate_optional_nonblank_id(raw: Any, name: str) -> None:
    if raw is not None and (not isinstance(raw, str) or not raw.strip()):
        raise ValueError(f"{name} must be None or a non-blank string")


def _resolve_optional_nonblank_id(raw: Any, fallback: str, name: str) -> str:
    _validate_optional_nonblank_id(raw, name)
    resolved = fallback if raw is None else raw
    if not isinstance(resolved, str) or not resolved.strip():
        raise ValueError(f"{name} must be a non-blank string")
    return resolved


def _truncate_error_message(message: str, limit: int = 950) -> str:
    if len(message) > limit:
        return message[: limit - 3] + "..."
    return message


def _build_mismatch_detail(
    req: ToolExecutionRequest,
    mismatches: list[str],
    *,
    prefix: str = "executor result mismatch",
) -> str:
    """Build a leak-free diagnostic using only fixed reason tokens and authoritative context."""
    bkey = req.trusted_context.business_operation_key or "none"
    detail = (
        f"{prefix} for tool={req.tool_name} "
        f"business_operation_key={bkey} "
        f"connection_generation={req.trusted_context.connection_generation}: "
        + "; ".join(mismatches)
    )
    return _truncate_error_message(detail)


def _validate_and_snapshot_executor_result(
    result: Any, req: ToolExecutionRequest
) -> tuple[list[str], ToolExecutionResult | None]:
    """Verify first-received executor result contract and return an independent deep snapshot.

    Uses only fixed reason tokens so untrusted executor values never leak across catalogs.
    """
    if not isinstance(result, ToolExecutionResult):
        return ["result:invalid_type"], None
    mismatches: list[str] = []
    if not isinstance(result.schema_version, str) or result.schema_version != GATEWAY_SCHEMA_VERSION:
        mismatches.append("schema_version:unsupported_version")
    if not isinstance(result.outcome, ToolOutcome):
        mismatches.append("outcome:invalid_value")
    if not isinstance(result.tool_name, str) or result.tool_name != req.tool_name:
        mismatches.append("tool_name:mismatch")
    if not isinstance(result.correlation_ref, str) or result.correlation_ref != req.trusted_context.provider_call_id:
        mismatches.append("correlation_ref:mismatch")
    if result.operation_ref is not None and (
        not isinstance(result.operation_ref, str) or not result.operation_ref.strip()
    ):
        mismatches.append("operation_ref:invalid_value")
    if result.business_operation_key != req.trusted_context.business_operation_key:
        mismatches.append("business_operation_key:mismatch")
    if result.reconciliation_token is not None and (
        not isinstance(result.reconciliation_token, str) or not result.reconciliation_token.strip()
    ):
        mismatches.append("reconciliation_token:invalid_value")
    data_snapshot: dict[str, Any] | None = None
    if type(result.data) is not dict or not all(type(k) is str for k in result.data):
        mismatches.append("data:invalid_value")
    else:
        try:
            data_snapshot = deep_snapshot_dict(result.data)
        except Exception:
            mismatches.append("data:not_json_serializable")
    if result.error_code is not None and (
        not isinstance(result.error_code, str) or not result.error_code.strip()
    ):
        mismatches.append("error_code:invalid_value")
    if result.error_message is not None and (
        not isinstance(result.error_message, str) or len(result.error_message) > 1000
    ):
        mismatches.append("error_message:invalid_value")
    if not isinstance(result.retryable, bool):
        mismatches.append("retryable:invalid_value")
    if not isinstance(result.evidence_refs, tuple) or not all(
        isinstance(ref, str) and bool(ref.strip()) for ref in result.evidence_refs
    ):
        mismatches.append("evidence_refs:invalid_value")
    if (
        type(result.source_connection_generation) is not int
        or result.source_connection_generation != req.trusted_context.connection_generation
    ):
        mismatches.append("source_connection_generation:mismatch")
    if mismatches or data_snapshot is None:
        return mismatches, None
    try:
        snapshot_result = ToolExecutionResult(
            tool_name=result.tool_name,
            outcome=result.outcome,
            correlation_ref=result.correlation_ref,
            operation_ref=result.operation_ref,
            business_operation_key=result.business_operation_key,
            reconciliation_token=result.reconciliation_token,
            data=data_snapshot,
            error_code=result.error_code,
            error_message=result.error_message,
            retryable=result.retryable,
            evidence_refs=tuple(result.evidence_refs),
            source_connection_generation=result.source_connection_generation,
            schema_version=result.schema_version,
        )
    except Exception:
        return ["result:invalid_snapshot"], None
    return [], snapshot_result


def _find_executor_result_mismatches(result: Any, req: ToolExecutionRequest) -> list[str]:
    """Verify first-received executor result contract and correlation without echoing untrusted values."""
    mismatches, _ = _validate_and_snapshot_executor_result(result, req)
    return mismatches


@dataclass(frozen=True)
class _DispatchReceipt:
    tenant_id: str
    catalog_id: str
    voice_session_id: str
    conversation_thread_id: str
    case_id: str
    principal_grant_ref: str
    execution_ref: str
    tool_name: str
    business_operation_key: str | None
    request_hash: str
    source_connection_generation: int
    result: ToolExecutionResult


@dataclass(frozen=True)
class _OperationAlias:
    tenant_id: str
    catalog_id: str
    execution_ref: str
    result: ToolExecutionResult


@dataclass
class _RegisteredCatalog:
    registration: CatalogRegistration
    tools_by_name: dict[str, ToolDefinition]
    callback_sink: Callable[[CallbackRecord], None] | None


@dataclass
class _PendingGrant:
    grant: AdmissionGrant
    expires_at: datetime
    consumed: bool = False
    superseded: bool = False


@dataclass
class _SessionSlot:
    record: VoiceSessionRecord
    fence: PlaybackOutputFence
    replay_guard: ReplayGuard
    consent: RecordingConsentRecord
    transfers: dict[str, TransferRecord]
    active_transfer_id: str | None = None
    last_input_sequence: int = 0
    input_epoch: int = 0
    seen_utterance_refs: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.seen_utterance_refs is None:
            self.seen_utterance_refs = []


class VoiceGatewayBoundary(Connector):
    """Domain-neutral, dual-catalog-isolated Voice Gateway boundary."""

    def __init__(
        self,
        capabilities: Mapping[str, CapabilityDescriptor] | None = None,
        *,
        environment: str = "MOCK",
        allow_real_media: bool = False,
        grant_ttl_seconds: int = 30,
    ) -> None:
        super().__init__(capabilities if capabilities is not None else default_development_capabilities())
        self._environment = environment
        self._allow_real_media = allow_real_media
        self._grant_ttl_seconds = grant_ttl_seconds
        self._catalogs: dict[str, _RegisteredCatalog] = {}
        self._tenant_to_catalog: dict[str, str] = {}
        self._callback_endpoints: set[str] = set()
        self._recording_namespaces: set[str] = set()
        self._transfer_namespaces: set[str] = set()
        self._pending_grants: dict[str, _PendingGrant] = {}
        self._sessions: dict[str, _SessionSlot] = {}
        self._idempotency = IdempotencyStore()
        self._dispatch_receipts: dict[tuple[str, str, str], _DispatchReceipt] = {}
        self._operations: dict[tuple[str, str, str], _OperationAlias] = {}
        self._dispatch_lock = threading.Lock()
        self._in_flight_keys: set[tuple[str, str, str, str, str]] = set()
        # (tenant, catalog, operation key) -> (session, queue, transfer id). In-memory like every
        # other receipt here: a restarted boundary has no answer, which never means "not accepted".
        self._transfer_operations: dict[tuple[str, str, str], tuple[str, str, str]] = {}
        self._transfer_lock = threading.Lock()
        self._callbacks: list[CallbackRecord] = []
        self._callback_delivery_failures: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Catalog registration
    # ------------------------------------------------------------------

    def register_catalog(
        self,
        catalog: CatalogRegistration,
        *,
        callback_sink: Callable[[CallbackRecord], None] | None = None,
    ) -> None:
        if catalog.catalog_id in self._catalogs:
            raise CatalogIsolationError("DUPLICATE_CATALOG", f"catalog {catalog.catalog_id} already registered")
        if catalog.callback_endpoint_ref in self._callback_endpoints:
            raise CallbackIsolationError(
                "DUPLICATE_CALLBACK_ENDPOINT",
                f"callback endpoint {catalog.callback_endpoint_ref} already bound",
            )
        if catalog.recording_policy_namespace in self._recording_namespaces:
            raise RecordingConsentError(
                "DUPLICATE_RECORDING_NAMESPACE",
                f"recording namespace {catalog.recording_policy_namespace} already bound",
            )
        if catalog.transfer_queue_namespace in self._transfer_namespaces:
            raise HandoffIsolationError(
                "DUPLICATE_TRANSFER_NAMESPACE",
                f"transfer namespace {catalog.transfer_queue_namespace} already bound",
            )
        for tid in catalog.allowed_tenant_ids:
            if tid in self._tenant_to_catalog:
                raise TenantIsolationError(
                    "TENANT_ALREADY_BOUND",
                    f"tenant {tid} is already bound to catalog {self._tenant_to_catalog[tid]}",
                )

        self._catalogs[catalog.catalog_id] = _RegisteredCatalog(
            registration=catalog,
            tools_by_name={tool.name: tool for tool in catalog.tools},
            callback_sink=callback_sink,
        )
        for tid in catalog.allowed_tenant_ids:
            self._tenant_to_catalog[tid] = catalog.catalog_id
        self._callback_endpoints.add(catalog.callback_endpoint_ref)
        self._recording_namespaces.add(catalog.recording_policy_namespace)
        self._transfer_namespaces.add(catalog.transfer_queue_namespace)

    def _require_catalog_for_tenant(self, tenant_id: str, catalog_id: str) -> _RegisteredCatalog:
        entry = self._catalogs.get(catalog_id)
        if entry is None:
            raise CatalogIsolationError("UNKNOWN_CATALOG", f"catalog {catalog_id} is not registered")
        bound_catalog = self._tenant_to_catalog.get(tenant_id)
        if bound_catalog != catalog_id:
            raise TenantIsolationError(
                "TENANT_CATALOG_MISMATCH",
                f"tenant {tenant_id} is not authorized for catalog {catalog_id}",
            )
        return entry

    def _require_session(self, tenant_id: str, catalog_id: str, voice_session_id: str) -> _SessionSlot:
        self._require_catalog_for_tenant(tenant_id, catalog_id)
        slot = self._sessions.get(voice_session_id)
        if slot is None:
            raise SessionAuthorityError("SESSION_NOT_FOUND", f"session {voice_session_id} not admitted")
        if slot.record.tenant_id != tenant_id:
            raise TenantIsolationError(
                "CROSS_TENANT_SESSION_ACCESS",
                f"tenant {tenant_id} cannot access session {voice_session_id}",
            )
        if slot.record.catalog_id != catalog_id:
            raise CatalogIsolationError(
                "CROSS_CATALOG_SESSION_ACCESS",
                f"catalog {catalog_id} cannot access session {voice_session_id}",
            )
        return slot

    def _has_pending_transfer(self, slot: _SessionSlot) -> bool:
        return any(tr.state in _PENDING_TRANSFER_STATES for tr in slot.transfers.values())

    def _resolve_session_state(self, slot: _SessionSlot) -> SessionState:
        """Compute session state without ever reviving CLOSED or DISCONNECTED media."""
        if slot.record.state is SessionState.CLOSED:
            return SessionState.CLOSED
        if slot.record.state is SessionState.DISCONNECTED:
            return SessionState.DISCONNECTED
        if slot.record.control_owner is ControlOwner.HUMAN:
            return SessionState.HUMAN_CONTROLLED
        if self._has_pending_transfer(slot):
            return SessionState.TRANSFERRING
        return SessionState.ACTIVE

    @staticmethod
    def _ensure_receipt_authority(
        receipt: _DispatchReceipt,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str | None = None,
        conversation_thread_id: str | None = None,
        case_id: str | None = None,
        principal_grant_ref: str | None = None,
    ) -> None:
        if receipt.tenant_id != tenant_id:
            raise TenantIsolationError(
                "CROSS_TENANT_OPERATION_ACCESS", "operation belongs to another tenant"
            )
        if receipt.catalog_id != catalog_id:
            raise CatalogIsolationError(
                "CROSS_CATALOG_OPERATION_ACCESS", "operation belongs to another catalog"
            )
        if (
            (voice_session_id is not None and receipt.voice_session_id != voice_session_id)
            or (
                conversation_thread_id is not None
                and receipt.conversation_thread_id != conversation_thread_id
            )
            or (case_id is not None and receipt.case_id != case_id)
            or (
                principal_grant_ref is not None
                and receipt.principal_grant_ref != principal_grant_ref
            )
        ):
            raise SessionAuthorityError(
                "OPERATION_AUTHORITY_MISMATCH",
                "session authority does not match existing operation owner",
            )

    def _reserve_dispatch_receipt(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        conversation_thread_id: str,
        case_id: str,
        principal_grant_ref: str,
        execution_ref: str,
        tool_name: str,
        business_operation_key: str | None,
        req_hash: str,
        source_connection_generation: int,
        result: ToolExecutionResult,
    ) -> None:
        key = (tenant_id, catalog_id, execution_ref)
        if key in self._dispatch_receipts or key in self._operations:
            raise OperationConflictError(
                "OPERATION_REF_COLLISION",
                "internal execution_ref collides with an existing operation binding",
            )
        self._dispatch_receipts[key] = _DispatchReceipt(
            tenant_id=tenant_id,
            catalog_id=catalog_id,
            voice_session_id=voice_session_id,
            conversation_thread_id=conversation_thread_id,
            case_id=case_id,
            principal_grant_ref=principal_grant_ref,
            execution_ref=execution_ref,
            tool_name=tool_name,
            business_operation_key=business_operation_key,
            request_hash=req_hash,
            source_connection_generation=source_connection_generation,
            result=_clone_tool_result(result),
        )

    def _update_dispatch_receipt(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        conversation_thread_id: str,
        case_id: str,
        principal_grant_ref: str,
        execution_ref: str,
        tool_name: str,
        business_operation_key: str | None,
        req_hash: str,
        source_connection_generation: int,
        result: ToolExecutionResult,
    ) -> None:
        key = (tenant_id, catalog_id, execution_ref)
        existing = self._dispatch_receipts.get(key)
        if existing is None:
            self._reserve_dispatch_receipt(
                tenant_id=tenant_id,
                catalog_id=catalog_id,
                voice_session_id=voice_session_id,
                conversation_thread_id=conversation_thread_id,
                case_id=case_id,
                principal_grant_ref=principal_grant_ref,
                execution_ref=execution_ref,
                tool_name=tool_name,
                business_operation_key=business_operation_key,
                req_hash=req_hash,
                source_connection_generation=source_connection_generation,
                result=result,
            )
            return
        if (
            existing.tenant_id != tenant_id
            or existing.catalog_id != catalog_id
            or existing.voice_session_id != voice_session_id
            or existing.conversation_thread_id != conversation_thread_id
            or existing.case_id != case_id
            or existing.principal_grant_ref != principal_grant_ref
            or existing.execution_ref != execution_ref
            or existing.tool_name != tool_name
            or existing.business_operation_key != business_operation_key
            or existing.request_hash != req_hash
            or existing.source_connection_generation != source_connection_generation
        ):
            raise OperationConflictError(
                "RECEIPT_BINDING_MISMATCH",
                "dispatch receipt does not match original operation binding",
            )
        self._dispatch_receipts[key] = replace(existing, result=_clone_tool_result(result))

    def _has_operation_alias_collision(
        self,
        tenant_id: str,
        catalog_id: str,
        execution_ref: str,
        op_ref: str,
    ) -> bool:
        key = (tenant_id, catalog_id, op_ref)
        dispatch_entry = self._dispatch_receipts.get(key)
        if dispatch_entry is not None and dispatch_entry.execution_ref != execution_ref:
            return True
        alias_entry = self._operations.get(key)
        if alias_entry is not None and alias_entry.execution_ref != execution_ref:
            return True
        return False

    def _bind_operation_alias(
        self,
        tenant_id: str,
        catalog_id: str,
        execution_ref: str,
        op_ref: str,
        result: ToolExecutionResult,
    ) -> None:
        if self._has_operation_alias_collision(tenant_id, catalog_id, execution_ref, op_ref):
            raise OperationConflictError(
                "OPERATION_REF_COLLISION",
                "external operation_ref collides with another operation binding",
            )
        if op_ref != execution_ref:
            self._operations[(tenant_id, catalog_id, op_ref)] = _OperationAlias(
                tenant_id=tenant_id,
                catalog_id=catalog_id,
                execution_ref=execution_ref,
                result=_clone_tool_result(result),
            )

    def _lookup_operation_receipt(
        self,
        tenant_id: str,
        catalog_id: str,
        operation_ref: str,
        *,
        voice_session_id: str | None = None,
        conversation_thread_id: str | None = None,
        case_id: str | None = None,
        principal_grant_ref: str | None = None,
    ) -> ToolExecutionResult:
        has_authority_scope = any(
            v is not None
            for v in (voice_session_id, conversation_thread_id, case_id, principal_grant_ref)
        )
        dispatch_entry = self._dispatch_receipts.get((tenant_id, catalog_id, operation_ref))
        if dispatch_entry is not None:
            self._ensure_receipt_authority(
                dispatch_entry,
                tenant_id=tenant_id,
                catalog_id=catalog_id,
                voice_session_id=voice_session_id,
                conversation_thread_id=conversation_thread_id,
                case_id=case_id,
                principal_grant_ref=principal_grant_ref,
            )
            return _clone_tool_result(dispatch_entry.result)
        alias_entry = self._operations.get((tenant_id, catalog_id, operation_ref))
        if alias_entry is not None:
            if alias_entry.tenant_id != tenant_id:
                raise TenantIsolationError("CROSS_TENANT_OPERATION_ACCESS", "operation belongs to another tenant")
            if alias_entry.catalog_id != catalog_id:
                raise CatalogIsolationError("CROSS_CATALOG_OPERATION_ACCESS", "operation belongs to another catalog")
            target = self._dispatch_receipts.get((tenant_id, catalog_id, alias_entry.execution_ref))
            if target is not None:
                self._ensure_receipt_authority(
                    target,
                    tenant_id=tenant_id,
                    catalog_id=catalog_id,
                    voice_session_id=voice_session_id,
                    conversation_thread_id=conversation_thread_id,
                    case_id=case_id,
                    principal_grant_ref=principal_grant_ref,
                )
                return _clone_tool_result(target.result)
            if has_authority_scope:
                raise OperationConflictError(
                    "RECEIPT_MISSING",
                    "authoritative dispatch receipt missing for operation alias",
                )
            return _clone_tool_result(alias_entry.result)
        for other_tenant, other_catalog, other_ref in self._dispatch_receipts:
            if other_ref == operation_ref:
                if other_tenant != tenant_id:
                    raise TenantIsolationError("CROSS_TENANT_OPERATION_ACCESS", "operation belongs to another tenant")
                if other_catalog != catalog_id:
                    raise CatalogIsolationError("CROSS_CATALOG_OPERATION_ACCESS", "operation belongs to another catalog")
        for other_tenant, other_catalog, other_ref in self._operations:
            if other_ref == operation_ref:
                if other_tenant != tenant_id:
                    raise TenantIsolationError("CROSS_TENANT_OPERATION_ACCESS", "operation belongs to another tenant")
                if other_catalog != catalog_id:
                    raise CatalogIsolationError("CROSS_CATALOG_OPERATION_ACCESS", "operation belongs to another catalog")
        raise OperationConflictError("OPERATION_NOT_FOUND", f"operation {operation_ref} not found")

    def _transition_to_disconnected(
        self,
        slot: _SessionSlot,
        *,
        reason: str,
        now: datetime,
        event_type: str = "disconnected",
    ) -> dict[str, Any]:
        flush = slot.fence.flush_for_barge_in(f"{event_type}:{reason}")
        # Preserves control_owner (especially HUMAN), pending transfers, and accepted operations.
        slot.record = replace(
            slot.record,
            state=SessionState.DISCONNECTED,
            session_version=slot.record.session_version + 1,
        )
        self._emit_callback(
            slot=slot,
            event_type=event_type,
            correlation_ref=f"session:{slot.record.voice_session_id}:gen:{slot.record.connection_generation}",
            payload={
                "reason": reason,
                "control_owner_preserved": slot.record.control_owner.value,
                "owner_epoch": slot.record.owner_epoch,
                "active_transfer_id": slot.active_transfer_id,
                "flushed_queued_audio_ms": flush["discarded_queued_audio_ms"],
            },
            now=now,
        )
        return flush

    def _transition_to_closed(
        self,
        slot: _SessionSlot,
        *,
        reason: str,
        now: datetime,
    ) -> dict[str, Any]:
        flush = slot.fence.flush_for_barge_in(f"ended:{reason}")
        slot.record = replace(
            slot.record,
            state=SessionState.CLOSED,
            session_version=slot.record.session_version + 1,
        )
        self._emit_callback(
            slot=slot,
            event_type="session_ended",
            correlation_ref=f"session:{slot.record.voice_session_id}:gen:{slot.record.connection_generation}",
            payload={
                "reason": reason,
                "control_owner_preserved": slot.record.control_owner.value,
                "owner_epoch": slot.record.owner_epoch,
                "active_transfer_id": slot.active_transfer_id,
                "flushed_queued_audio_ms": flush["discarded_queued_audio_ms"],
            },
            now=now,
        )
        return flush

    def _emit_callback(
        self,
        *,
        slot: _SessionSlot,
        event_type: str,
        correlation_ref: str,
        payload: dict[str, Any],
        now: datetime,
    ) -> CallbackRecord:
        catalog = self._catalogs[slot.record.catalog_id]
        cb = CallbackRecord(
            callback_id=f"cb_{uuid4().hex}",
            tenant_id=slot.record.tenant_id,
            catalog_id=slot.record.catalog_id,
            voice_session_id=slot.record.voice_session_id,
            callback_endpoint_ref=catalog.registration.callback_endpoint_ref,
            event_type=event_type,
            correlation_ref=correlation_ref,
            occurred_at=_iso(now),
            payload=deep_snapshot_dict(payload),
        )
        self._callbacks.append(cb)
        if catalog.callback_sink is not None:
            try:
                catalog.callback_sink(_clone_callback_record(cb))
            except Exception as exc:
                self._callback_delivery_failures.append(
                    {
                        "callback_id": cb.callback_id,
                        "tenant_id": cb.tenant_id,
                        "catalog_id": cb.catalog_id,
                        "voice_session_id": cb.voice_session_id,
                        "event_type": cb.event_type,
                        "correlation_ref": cb.correlation_ref,
                        "error_type": type(exc).__name__,
                        "error_message": str(exc),
                        "occurred_at": cb.occurred_at,
                    }
                )
        return _clone_callback_record(cb)

    # ------------------------------------------------------------------
    # Session admission, connect, reconnect, disconnect
    # ------------------------------------------------------------------

    def admit_session(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        conversation_thread_id: str,
        case_id: str,
        transport: TransportKind,
        admission_epoch: int,
        owner_epoch: int = 0,
        control_owner: ControlOwner = ControlOwner.AI,
        verification_tier: VerificationTier = VerificationTier.CONTRACT_UNIT,
        now: datetime | None = None,
    ) -> AdmissionGrant:
        self.ensure_capability(CAP_SESSION_CONTROL, SideEffect.WRITE)
        self.ensure_capability(CAP_TRANSPORT_MAP[transport], SideEffect.WRITE)
        if verification_tier is VerificationTier.REAL_MEDIA_CARRIER and not self._allow_real_media:
            raise MediaContractError(
                "REAL_MEDIA_NOT_ENABLED",
                "REAL_MEDIA_CARRIER cannot be claimed in development/mock gateway mode",
            )
        self._require_catalog_for_tenant(tenant_id, catalog_id)
        if type(admission_epoch) is not int or admission_epoch < 1:
            raise SessionAuthorityError("INVALID_ADMISSION_EPOCH", "admission_epoch must be >= 1")

        # Reject cross-tenant/cross-catalog takeover and re-admission of connected/closed sessions.
        existing_slot = self._sessions.get(voice_session_id)
        if existing_slot is not None:
            if existing_slot.record.tenant_id != tenant_id:
                raise TenantIsolationError(
                    "CROSS_TENANT_SESSION_ADMISSION",
                    f"tenant {tenant_id} cannot supersede session {voice_session_id} owned by another tenant",
                )
            if existing_slot.record.catalog_id != catalog_id:
                raise CatalogIsolationError(
                    "CROSS_CATALOG_SESSION_ADMISSION",
                    f"catalog {catalog_id} cannot supersede session {voice_session_id} owned by another catalog",
                )
            if existing_slot.record.state is SessionState.CLOSED:
                raise SessionAuthorityError(
                    "SESSION_CLOSED",
                    f"session {voice_session_id} is closed and cannot be re-admitted",
                )
            raise SessionAuthorityError(
                "SESSION_ALREADY_CONNECTED",
                f"session {voice_session_id} is already connected (state={existing_slot.record.state.value}); "
                "use reconnect_session or allocate a new voice_session_id",
            )
        existing_pending = self._pending_grants.get(voice_session_id)
        if existing_pending is not None:
            if existing_pending.grant.tenant_id != tenant_id:
                raise TenantIsolationError(
                    "CROSS_TENANT_SESSION_ADMISSION",
                    f"tenant {tenant_id} cannot supersede pending grant for session {voice_session_id}",
                )
            if existing_pending.grant.catalog_id != catalog_id:
                raise CatalogIsolationError(
                    "CROSS_CATALOG_SESSION_ADMISSION",
                    f"catalog {catalog_id} cannot supersede pending grant for session {voice_session_id}",
                )
            if not existing_pending.consumed:
                if admission_epoch <= existing_pending.grant.admission_epoch:
                    raise SessionAuthorityError(
                        "STALE_ADMISSION_EPOCH",
                        f"admission_epoch {admission_epoch} must exceed {existing_pending.grant.admission_epoch}",
                    )
                existing_pending.superseded = True

        current = now or _utc_now()
        expires_at = current + timedelta(seconds=self._grant_ttl_seconds)
        token = f"grant_{secrets.token_urlsafe(24)}"
        grant = AdmissionGrant(
            grant_token=token,
            admission_epoch=admission_epoch,
            tenant_id=tenant_id,
            catalog_id=catalog_id,
            voice_session_id=voice_session_id,
            conversation_thread_id=conversation_thread_id,
            case_id=case_id,
            transport=transport,
            owner_epoch=owner_epoch,
            control_owner=control_owner,
            verification_tier=verification_tier,
            grant_expires_at=_iso(expires_at),
            production_enabled=False,
        )
        self._pending_grants[voice_session_id] = _PendingGrant(grant=grant, expires_at=expires_at)
        return grant

    def connect_media(
        self,
        *,
        grant_token: str,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        media_start_payload: Mapping[str, Any],
        now: datetime | None = None,
    ) -> VoiceSessionRecord:
        self._require_catalog_for_tenant(tenant_id, catalog_id)
        pending = self._pending_grants.get(voice_session_id)
        if pending is None:
            raise SessionAuthorityError("GRANT_NOT_FOUND", f"no admission grant for session {voice_session_id}")
        if pending.grant.tenant_id != tenant_id:
            raise TenantIsolationError("CROSS_TENANT_GRANT", "grant tenant mismatch")
        if pending.grant.catalog_id != catalog_id:
            raise CatalogIsolationError("CROSS_CATALOG_GRANT", "grant catalog mismatch")
        existing_slot = self._sessions.get(voice_session_id)
        if existing_slot is not None:
            if existing_slot.record.tenant_id != tenant_id:
                raise TenantIsolationError(
                    "CROSS_TENANT_SESSION_ACCESS",
                    f"tenant {tenant_id} cannot access session {voice_session_id}",
                )
            if existing_slot.record.catalog_id != catalog_id:
                raise CatalogIsolationError(
                    "CROSS_CATALOG_SESSION_ACCESS",
                    f"catalog {catalog_id} cannot access session {voice_session_id}",
                )
        if not hmac.compare_digest(pending.grant.grant_token, grant_token):
            raise SessionAuthorityError("GRANT_TOKEN_INVALID", "admission grant token mismatch")
        if pending.superseded:
            raise SessionAuthorityError("GRANT_SUPERSEDED", "admission grant was superseded by newer epoch")
        if pending.consumed:
            raise SessionAuthorityError("GRANT_ALREADY_CONSUMED", "admission grant is single-use")
        current = now or _utc_now()
        if current >= pending.expires_at:
            raise SessionAuthorityError("GRANT_EXPIRED", "admission grant has expired")
        if existing_slot is not None:
            if existing_slot.record.state is SessionState.CLOSED:
                raise SessionAuthorityError(
                    "SESSION_CLOSED",
                    f"session {voice_session_id} is closed and cannot be connected",
                )
            raise SessionAuthorityError(
                "SESSION_ALREADY_CONNECTED",
                f"session {voice_session_id} is already connected",
            )

        validate_transport_start(pending.grant.transport, media_start_payload)
        pending.consumed = True

        g = pending.grant
        record = VoiceSessionRecord(
            tenant_id=g.tenant_id,
            catalog_id=g.catalog_id,
            voice_session_id=g.voice_session_id,
            conversation_thread_id=g.conversation_thread_id,
            case_id=g.case_id,
            transport=g.transport,
            state=SessionState.ACTIVE,
            admission_epoch=g.admission_epoch,
            owner_epoch=g.owner_epoch,
            control_owner=g.control_owner,
            session_version=1,
            connection_generation=1,
            verification_tier=g.verification_tier,
            principal_grant_ref=f"pgrant:{g.voice_session_id}:e{g.admission_epoch}",
        )
        consent = RecordingConsentRecord(
            consent_id=f"rc_{uuid4().hex}",
            tenant_id=g.tenant_id,
            catalog_id=g.catalog_id,
            voice_session_id=g.voice_session_id,
            notice_ref=None,
            notice_played_evidence_ref=None,
            decision=RecordingDecision.NOT_REQUESTED,
            channel_proof=RecordingProofKind.NONE,
            recording_active=False,
            live_voice_allowed=True,
            transcript_retention_allowed=False,
            manifest_ref=None,
        )
        slot = _SessionSlot(
            record=record,
            fence=PlaybackOutputFence(initial_owner=g.control_owner, initial_epoch=g.owner_epoch),
            replay_guard=ReplayGuard(),
            consent=consent,
            transfers={},
        )
        self._sessions[voice_session_id] = slot
        self._emit_callback(
            slot=slot,
            event_type="session_ready",
            correlation_ref=f"session:{voice_session_id}:gen:1",
            payload={
                "transport": g.transport.value,
                "connection_generation": 1,
                "owner_epoch": g.owner_epoch,
                "verification_tier": g.verification_tier.value,
            },
            now=current,
        )
        return record

    def reconnect_session(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        now: datetime | None = None,
    ) -> VoiceSessionRecord:
        slot = self._require_session(tenant_id, catalog_id, voice_session_id)
        if slot.record.state is SessionState.CLOSED:
            raise SessionAuthorityError("SESSION_CLOSED", "cannot reconnect a closed session")
        slot.fence.flush_for_barge_in("reconnect")
        slot.fence.reset_connection_playback_floor()
        next_gen = slot.record.connection_generation + 1
        if slot.record.control_owner is ControlOwner.HUMAN:
            next_state = SessionState.HUMAN_CONTROLLED
        elif self._has_pending_transfer(slot):
            next_state = SessionState.TRANSFERRING
        else:
            next_state = SessionState.ACTIVE
        slot.record = replace(
            slot.record,
            connection_generation=next_gen,
            session_version=slot.record.session_version + 1,
            state=next_state,
        )
        self._emit_callback(
            slot=slot,
            event_type="reconnected",
            correlation_ref=f"session:{voice_session_id}:gen:{next_gen}",
            payload={
                "connection_generation": next_gen,
                "owner_epoch": slot.record.owner_epoch,
                "control_owner": slot.record.control_owner.value,
                "state": next_state.value,
                "active_transfer_id": slot.active_transfer_id,
            },
            now=now or _utc_now(),
        )
        return slot.record

    def disconnect_session(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        reason: str = "closed_by_caller",
        now: datetime | None = None,
    ) -> VoiceSessionRecord:
        slot = self._require_session(tenant_id, catalog_id, voice_session_id)
        if slot.record.state is SessionState.CLOSED:
            raise SessionAuthorityError("SESSION_CLOSED", "session is already closed")
        self._transition_to_disconnected(slot, reason=reason, now=now or _utc_now())
        return slot.record

    def get_session(
        self, *, tenant_id: str, catalog_id: str, voice_session_id: str
    ) -> VoiceSessionRecord:
        return self._require_session(tenant_id, catalog_id, voice_session_id).record

    def get_playback_timing(
        self, *, tenant_id: str, catalog_id: str, voice_session_id: str
    ) -> dict[str, Any]:
        return self._require_session(tenant_id, catalog_id, voice_session_id).fence.snapshot().to_dict()

    # ------------------------------------------------------------------
    # Media event ingestion & tool dispatch
    # ------------------------------------------------------------------

    def ingest_media_event(
        self,
        event: MediaEventEnvelope,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if event.event_version != MEDIA_EVENT_VERSION:
            raise MediaContractError(
                "UNSUPPORTED_EVENT_VERSION",
                f"expected event_version={MEDIA_EVENT_VERSION}, got {event.event_version!r}",
            )
        slot = self._require_session(event.tenant_id, event.catalog_id, event.voice_session_id)
        if event.verification_tier is VerificationTier.REAL_MEDIA_CARRIER and not self._allow_real_media:
            raise MediaContractError(
                "REAL_MEDIA_NOT_ENABLED",
                "REAL_MEDIA_CARRIER events are rejected in development/mock gateway mode",
            )
        if event.kind not in ALLOWED_MEDIA_EVENT_KINDS:
            raise MediaContractError(
                "UNSUPPORTED_EVENT_KIND",
                f"unsupported event kind: {event.kind!r}",
            )
        if event.transport != slot.record.transport:
            raise MediaContractError(
                "TRANSPORT_MISMATCH",
                f"event transport {event.transport.value} does not match session transport {slot.record.transport.value}",
            )
        if slot.record.state is SessionState.CLOSED:
            raise MediaContractError(
                "SESSION_CLOSED",
                f"session {slot.record.voice_session_id} is closed",
            )
        if event.connection_generation > slot.record.connection_generation:
            raise MediaContractError(
                "INVALID_CONNECTION_GENERATION",
                f"event connection_generation {event.connection_generation} exceeds current {slot.record.connection_generation}",
            )
        if event.owner_epoch > slot.record.owner_epoch:
            raise MediaContractError(
                "INVALID_OWNER_EPOCH",
                f"event owner_epoch {event.owner_epoch} exceeds current {slot.record.owner_epoch}",
            )
        if slot.record.state is SessionState.DISCONNECTED and event.kind not in ("disconnected", "ended", "error"):
            raise MediaContractError(
                "SESSION_DISCONNECTED",
                f"session {slot.record.voice_session_id} is disconnected; reconnect before sending {event.kind}",
            )
        _validate_optional_nonblank_id(event.response_id, "response_id")
        _validate_optional_nonblank_id(event.item_id, "item_id")
        _validate_optional_nonblank_id(event.call_id, "call_id")
        current = now or _utc_now()

        # 0. Take a single independent JSON snapshot and verify payload_hash BEFORE replay registration or dispatch.
        try:
            payload_snapshot = deep_snapshot_dict(event.payload)
        except Exception as exc:
            raise MediaContractError(
                "PAYLOAD_INVALID",
                "event payload must be a strictly JSON-representable object without circular references",
            ) from exc
        computed_payload_hash = canonical_json_hash(payload_snapshot)
        if not isinstance(event.payload_hash, str) or not hmac.compare_digest(
            computed_payload_hash, event.payload_hash
        ):
            raise MediaContractError(
                "PAYLOAD_HASH_MISMATCH",
                "event payload_hash does not match canonical SHA-256 digest of event payload",
            )

        # 1. Replay / payload tamper check BEFORE any mutation or tool dispatch.
        replay_status = slot.replay_guard.check_event(
            event, verified_payload_hash=computed_payload_hash
        )
        if replay_status == "DUPLICATE":
            return {
                "status": "diagnostic",
                "code": "duplicate_event_ignored",
                "dispatched": False,
                "event_id": event.event_id,
            }

        # 2. Abandoned connection generation fence.
        if event.connection_generation < slot.record.connection_generation:
            return {
                "status": "diagnostic",
                "code": "stale_generation_ignored",
                "dispatched": False,
                "current_generation": slot.record.connection_generation,
            }

        # 3. Owner epoch fence for AI output / control / tool proposal events (UCV-AT-005).
        ai_fenced_kinds = {
            "response_started",
            "audio_output",
            "audio_output_done",
            "media_xoff",
            "media_xon",
            "barge_in_truncated",
            "playback_flushed",
            "response_cancelled",
            "response_terminal",
            "playback_confirmed",
            "tool_proposal",
        }
        if event.kind in ai_fenced_kinds and event.owner_epoch < slot.record.owner_epoch:
            return {
                "status": "diagnostic",
                "code": "stale_owner_epoch_fenced",
                "dispatched": False,
                "current_owner_epoch": slot.record.owner_epoch,
            }

        # 4. Event dispatch
        if event.kind == "response_started":
            started, code = slot.fence.start_response_checked(
                event.event_id if event.response_id is None else event.response_id,
                event.owner_epoch,
                event.playback_generation,
            )
            return {
                "status": "ok" if started else "diagnostic",
                "code": code,
                "dispatched": False,
                "playback": slot.fence.snapshot().to_dict(),
            }

        if event.kind == "audio_output":
            duration_ms = payload_snapshot.get("duration_ms", 0)
            disposition = slot.fence.write_audio_chunk(
                response_id="" if event.response_id is None else event.response_id,
                duration_ms=duration_ms,
                playback_generation=event.playback_generation,
                owner_epoch=event.owner_epoch,
            )
            return {
                "status": "diagnostic" if disposition == "fenced" else "ok",
                "code": "stale_response_ignored" if disposition == "fenced" else None,
                "disposition": disposition,
                "dispatched": False,
                "playback": slot.fence.snapshot().to_dict(),
            }

        if event.kind == "media_xoff":
            if not slot.fence.is_current_playback_scope(
                response_id=event.response_id,
                playback_generation=event.playback_generation,
            ):
                return {
                    "status": "diagnostic",
                    "code": "stale_response_ignored",
                    "dispatched": False,
                    "playback": slot.fence.snapshot().to_dict(),
                }
            slot.fence.apply_media_xoff()
            return {"status": "ok", "dispatched": False, "playback": slot.fence.snapshot().to_dict()}

        if event.kind == "media_xon":
            if not slot.fence.is_current_playback_scope(
                response_id=event.response_id,
                playback_generation=event.playback_generation,
            ):
                return {
                    "status": "diagnostic",
                    "code": "stale_response_ignored",
                    "dispatched": False,
                    "playback": slot.fence.snapshot().to_dict(),
                }
            flushed = slot.fence.apply_media_xon(
                response_id=event.response_id,
                playback_generation=event.playback_generation,
            )
            return {
                "status": "ok",
                "flushed_sent_ms": flushed,
                "dispatched": False,
                "playback": slot.fence.snapshot().to_dict(),
            }

        if event.kind == "audio_output_done":
            applied, code = slot.fence.mark_audio_output_done(
                response_id=event.response_id,
                playback_generation=event.playback_generation,
                owner_epoch=event.owner_epoch,
            )
            return {
                "status": "ok" if applied else "diagnostic",
                "code": code,
                "dispatched": False,
                "kind": event.kind,
                "playback": slot.fence.snapshot().to_dict(),
            }

        if event.kind == "response_terminal":
            applied, code = slot.fence.mark_response_terminal(
                response_id=event.response_id,
                playback_generation=event.playback_generation,
                owner_epoch=event.owner_epoch,
            )
            return {
                "status": "ok" if applied else "diagnostic",
                "code": code,
                "dispatched": False,
                "kind": event.kind,
                "playback": slot.fence.snapshot().to_dict(),
            }

        if event.kind == "playback_confirmed":
            confirmed_ms = payload_snapshot.get("confirmed_audio_ms")
            ok = slot.fence.mark_playback_confirmed(
                response_id="" if event.response_id is None else event.response_id,
                confirmed_ms=confirmed_ms,
                playback_generation=event.playback_generation,
            )
            return {
                "status": "ok" if ok else "diagnostic",
                "code": None if ok else "stale_response_ignored",
                "dispatched": False,
                "playback": slot.fence.snapshot().to_dict(),
            }

        if event.kind in ("barge_in_truncated", "playback_flushed", "response_cancelled"):
            applied, code, flush_info = slot.fence.apply_playback_control(
                kind=event.kind,
                response_id=event.response_id,
                playback_generation=event.playback_generation,
                owner_epoch=event.owner_epoch,
            )
            if not applied or flush_info is None:
                return {
                    "status": "diagnostic",
                    "code": code,
                    "dispatched": False,
                    "playback": slot.fence.snapshot().to_dict(),
                }
            slot.input_epoch += 1
            self._emit_callback(
                slot=slot,
                event_type=event.kind,
                correlation_ref=event.event_id if event.response_id is None else event.response_id,
                payload=flush_info,
                now=current,
            )
            return {
                "status": "ok",
                "dispatched": False,
                "flush": flush_info,
                "playback": slot.fence.snapshot().to_dict(),
            }

        if event.kind in ("input_speech_started", "input_speech_stopped", "input_transcript"):
            slot.last_input_sequence += 1
            if event.item_id:
                slot.seen_utterance_refs.append(event.item_id)
                if len(slot.seen_utterance_refs) > 64:
                    slot.seen_utterance_refs = slot.seen_utterance_refs[-64:]
            return {"status": "ok", "dispatched": False, "input_sequence": slot.last_input_sequence}

        if event.kind == "tool_proposal":
            return self._handle_tool_proposal(slot, event, payload_snapshot, current)

        if event.kind == "disconnected":
            if slot.record.state is SessionState.DISCONNECTED:
                return {
                    "status": "diagnostic",
                    "code": "session_already_disconnected",
                    "dispatched": False,
                    "kind": "disconnected",
                    "session_state": SessionState.DISCONNECTED.value,
                }
            flush = self._transition_to_disconnected(
                slot,
                reason=str(payload_snapshot.get("reason") or "media_disconnected"),
                now=current,
            )
            return {
                "status": "ok",
                "dispatched": False,
                "kind": "disconnected",
                "session_state": slot.record.state.value,
                "flushed_queued_audio_ms": flush["discarded_queued_audio_ms"],
            }

        if event.kind == "reconnecting":
            flush = self._transition_to_disconnected(
                slot,
                reason=str(payload_snapshot.get("reason") or "media_reconnecting"),
                now=current,
                event_type="reconnecting",
            )
            return {
                "status": "ok",
                "dispatched": False,
                "kind": "reconnecting",
                "session_state": slot.record.state.value,
                "flushed_queued_audio_ms": flush["discarded_queued_audio_ms"],
            }

        if event.kind == "ended":
            flush = self._transition_to_closed(
                slot,
                reason=str(payload_snapshot.get("reason") or "media_ended"),
                now=current,
            )
            return {
                "status": "ok",
                "dispatched": False,
                "kind": "ended",
                "session_state": slot.record.state.value,
                "flushed_queued_audio_ms": flush["discarded_queued_audio_ms"],
            }

        if event.kind == "error":
            self._emit_callback(
                slot=slot,
                event_type="media_error",
                correlation_ref=(
                    event.call_id
                    if event.call_id is not None
                    else (event.response_id if event.response_id is not None else event.event_id)
                ),
                payload=deep_snapshot_dict(payload_snapshot),
                now=current,
            )
            return {"status": "error_recorded", "dispatched": False}

        return {"status": "ok", "dispatched": False, "kind": event.kind}

    def _handle_tool_proposal(
        self,
        slot: _SessionSlot,
        event: MediaEventEnvelope,
        payload: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        call_id = _resolve_optional_nonblank_id(event.call_id, event.event_id, "provider_call_id")
        provider_response_id = _resolve_optional_nonblank_id(event.response_id, event.event_id, "provider_response_id")
        catalog = self._catalogs[slot.record.catalog_id]
        tool_name = payload.get("tool_name")
        arguments = payload.get("arguments")
        business_operation_key = payload.get("business_operation_key")
        deadline_ms = payload.get("deadline_ms", 5000)

        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            raise CatalogIsolationError("TOOL_SCHEMA_VIOLATION", "tool_proposal requires tool_name and dict arguments")

        # Model arguments must never smuggle server-owned tenant/authority fields.
        forbidden = sorted(FORBIDDEN_MODEL_ARG_KEYS & set(arguments.keys()))
        if forbidden:
            raise TenantIsolationError(
                "FORBIDDEN_PRIVILEGE_ARGUMENT",
                f"model tool arguments cannot supply server-owned fields: {forbidden}",
            )

        tool_def = catalog.tools_by_name.get(tool_name)
        if tool_def is None:
            raise CatalogIsolationError(
                "UNKNOWN_TOOL",
                f"tool {tool_name!r} is not declared in catalog {slot.record.catalog_id}",
            )

        # Validate required and allowed parameters strictly.
        missing = [p for p in tool_def.required_params if p not in arguments]
        allowed = set(tool_def.required_params) | set(tool_def.optional_params)
        extra = sorted(set(arguments.keys()) - allowed)
        if missing or extra:
            raise CatalogIsolationError(
                "TOOL_SCHEMA_VIOLATION",
                f"tool {tool_name} param mismatch: missing={missing}, extra={extra}",
            )

        # Handoff wait & human control gating.
        if slot.record.control_owner not in tool_def.allowed_owners:
            rejected = ToolExecutionResult(
                tool_name=tool_name,
                outcome=ToolOutcome.REJECTED,
                correlation_ref=call_id,
                operation_ref=None,
                business_operation_key=business_operation_key,
                reconciliation_token=None,
                data={},
                error_code="OWNER_CHANGED",
                error_message=f"tool {tool_name} is not allowed under owner {slot.record.control_owner.value}",
                retryable=False,
                evidence_refs=(),
                source_connection_generation=slot.record.connection_generation,
            )
            return {"status": "rejected", "dispatched": False, "result": rejected.to_dict()}

        is_write_side_effect = tool_def.side_effect in _WRITE_SIDE_EFFECTS
        if is_write_side_effect:
            if slot.record.state is SessionState.TRANSFERRING or self._has_pending_transfer(slot):
                rejected = ToolExecutionResult(
                    tool_name=tool_name,
                    outcome=ToolOutcome.REJECTED,
                    correlation_ref=call_id,
                    operation_ref=None,
                    business_operation_key=business_operation_key,
                    reconciliation_token=None,
                    data={},
                    error_code="HANDOFF_WAIT_ACTIVE",
                    error_message="write/handoff tool blocked while human handoff is waiting",
                    retryable=False,
                    evidence_refs=(),
                    source_connection_generation=slot.record.connection_generation,
                )
                return {"status": "rejected", "dispatched": False, "result": rejected.to_dict()}
            if slot.record.control_owner is ControlOwner.HUMAN:
                rejected = ToolExecutionResult(
                    tool_name=tool_name,
                    outcome=ToolOutcome.REJECTED,
                    correlation_ref=call_id,
                    operation_ref=None,
                    business_operation_key=business_operation_key,
                    reconciliation_token=None,
                    data={},
                    error_code="OWNER_CHANGED",
                    error_message="write/handoff tool blocked while human owns session",
                    retryable=False,
                    evidence_refs=(),
                    source_connection_generation=slot.record.connection_generation,
                )
                return {"status": "rejected", "dispatched": False, "result": rejected.to_dict()}
            if not business_operation_key:
                raise OperationConflictError(
                    "BUSINESS_KEY_REQUIRED",
                    f"tool {tool_name} with side_effect={tool_def.side_effect.value} requires business_operation_key",
                )

        # Validate fallible request fields BEFORE touching dispatch lock, call_id, or idempotency ledger.
        validate_business_operation_key(business_operation_key)
        validate_deadline_ms(deadline_ms)

        # Idempotency lookup & atomic pre-dispatch reservation scoped strictly to
        # (tenant_id, catalog_id, env, tool_name, business_operation_key).
        req_hash = request_hash({"tool_name": tool_name, "arguments": arguments})
        execution_ref = f"exec_{uuid4().hex}"
        idem_key = (
            (slot.record.tenant_id, slot.record.catalog_id, self._environment, tool_name, business_operation_key)
            if business_operation_key
            else None
        )
        observed_at = _iso(now)

        with self._dispatch_lock:
            if business_operation_key and idem_key is not None:
                existing = self._idempotency.get(
                    slot.record.tenant_id,
                    slot.record.catalog_id,
                    self._environment,
                    tool_name,
                    business_operation_key,
                )
                if existing is not None:
                    cached = self._dispatch_receipts.get(
                        (slot.record.tenant_id, slot.record.catalog_id, existing.external_reference)
                    )
                    if cached is None:
                        raise OperationConflictError("RECEIPT_MISSING", "cached receipt missing for reused operation")
                    # Verify authoritative ownership BEFORE payload-hash comparison,
                    # call_id binding, idempotency reuse(), or returning any receipt data.
                    self._ensure_receipt_authority(
                        cached,
                        tenant_id=slot.record.tenant_id,
                        catalog_id=slot.record.catalog_id,
                        voice_session_id=slot.record.voice_session_id,
                        conversation_thread_id=slot.record.conversation_thread_id,
                        case_id=slot.record.case_id,
                        principal_grant_ref=slot.record.principal_grant_ref,
                    )
                    if existing.request_hash != req_hash:
                        raise OperationConflictError(
                            "BUSINESS_KEY_CONFLICT",
                            f"business_operation_key {business_operation_key} reused with different payload",
                        )
                    if (
                        cached.execution_ref != existing.external_reference
                        or cached.tool_name != tool_name
                        or cached.business_operation_key != business_operation_key
                        or cached.request_hash != existing.request_hash
                        or cached.result.tool_name != tool_name
                        or cached.result.business_operation_key != business_operation_key
                        or cached.result.schema_version != GATEWAY_SCHEMA_VERSION
                    ):
                        raise OperationConflictError(
                            "RECEIPT_BINDING_MISMATCH",
                            "cached operation receipt does not match idempotency binding",
                        )
                    expected_binding = (tool_name, business_operation_key, req_hash, existing.external_reference)
                    bind_state = slot.replay_guard.bind_tool_call(
                        slot.record.tenant_id,
                        slot.record.voice_session_id,
                        slot.record.connection_generation,
                        call_id,
                        expected_binding,
                    )
                    if bind_state == "CONFLICT":
                        raise OperationConflictError(
                            "CALL_ID_CONFLICT",
                            f"call_id {call_id!r} is already bound to a different operation in connection_generation={slot.record.connection_generation}",
                        )
                    self._idempotency.reuse(
                        slot.record.tenant_id,
                        slot.record.catalog_id,
                        self._environment,
                        tool_name,
                        business_operation_key,
                        req_hash,
                    )
                    original_result = cached.result
                    correlated_result = _clone_tool_result(original_result, correlation_ref=call_id)
                    if idem_key in self._in_flight_keys:
                        return {
                            "status": "in_flight",
                            "code": "operation_in_flight",
                            "dispatched": False,
                            "call_id": call_id,
                            "original_correlation_ref": original_result.correlation_ref,
                            "result": correlated_result.to_dict(),
                        }
                    return {
                        "status": "reused",
                        "dispatched": False,
                        "call_id": call_id,
                        "original_correlation_ref": original_result.correlation_ref,
                        "result": correlated_result.to_dict(),
                    }

            # Fence late/stale response-scoped proposals BEFORE consuming call_id or reserving business_operation_key.
            # Already-accepted operations are handled above (reused/in_flight) and are never rolled back.
            started_gen = slot.fence.response_generation(event.response_id)
            if (
                event.playback_generation > slot.fence.playback_generation
                or (event.response_id is not None and slot.fence.is_response_cancelled(event.response_id))
                or (
                    event.response_id is not None
                    and is_write_side_effect
                    and event.playback_generation < slot.fence.min_valid_playback_generation
                )
                or (
                    event.response_id is not None
                    and started_gen is not None
                    and event.playback_generation != started_gen
                )
            ):
                return {
                    "status": "diagnostic",
                    "code": "stale_response_ignored",
                    "dispatched": False,
                    "playback": slot.fence.snapshot().to_dict(),
                }

            # Build and validate TrustedExecutionContext, ToolExecutionRequest, and any
            # in-flight receipt BEFORE consuming call_id or reserving business_operation_key.
            snap = slot.fence.snapshot()
            ctx = TrustedExecutionContext(
                tenant_id=slot.record.tenant_id,
                catalog_id=slot.record.catalog_id,
                voice_session_id=slot.record.voice_session_id,
                conversation_thread_id=slot.record.conversation_thread_id,
                case_id=slot.record.case_id,
                principal_grant_ref=slot.record.principal_grant_ref,
                control_owner=slot.record.control_owner,
                owner_epoch=slot.record.owner_epoch,
                session_version=slot.record.session_version,
                connection_generation=slot.record.connection_generation,
                provider_response_id=provider_response_id,
                provider_call_id=call_id,
                execution_ref=execution_ref,
                business_operation_key=business_operation_key,
                source_utterance_refs=tuple(slot.seen_utterance_refs[-8:]),
                input_epoch=slot.input_epoch,
                last_processed_input_sequence=slot.last_input_sequence,
                playback_generation=snap.playback_generation,
                playback_sequence=snap.playback_sequence,
                confirmation_evidence_ref=payload.get("confirmation_evidence_ref"),
            )
            req = ToolExecutionRequest(
                tool_name=tool_name,
                arguments=deep_snapshot_dict(arguments),
                trusted_context=ctx,
                deadline_ms=deadline_ms,
            )

            in_flight_result: ToolExecutionResult | None = None
            in_flight_op_result = None
            if business_operation_key and idem_key is not None:
                in_flight_result = ToolExecutionResult(
                    tool_name=tool_name,
                    outcome=ToolOutcome.PENDING,
                    correlation_ref=call_id,
                    operation_ref=execution_ref,
                    business_operation_key=business_operation_key,
                    reconciliation_token=f"rec_inflight_{execution_ref}",
                    data={"in_flight": True},
                    error_code=None,
                    error_message="operation dispatch in flight; do not re-dispatch",
                    retryable=False,
                    evidence_refs=(f"dispatch:{execution_ref}",),
                    source_connection_generation=slot.record.connection_generation,
                )
                in_flight_op_result = _to_operation_result(in_flight_result, observed_at)

            existing_binding = slot.replay_guard.get_tool_call_binding(
                slot.record.tenant_id,
                slot.record.voice_session_id,
                slot.record.connection_generation,
                call_id,
            )
            if existing_binding is not None:
                if business_operation_key is None and existing_binding[:3] == (tool_name, None, req_hash):
                    return {
                        "status": "diagnostic",
                        "code": "duplicate_tool_result_ignored",
                        "dispatched": False,
                        "call_id": call_id,
                    }
                raise OperationConflictError(
                    "CALL_ID_CONFLICT",
                    f"call_id {call_id!r} is already bound to a different operation in connection_generation={slot.record.connection_generation}",
                )
            slot.replay_guard.bind_tool_call(
                slot.record.tenant_id,
                slot.record.voice_session_id,
                slot.record.connection_generation,
                call_id,
                (tool_name, business_operation_key, req_hash, execution_ref),
            )

            # Register dispatch intent BEFORE calling the executor (connectors/idempotency.py contract).
            if business_operation_key and idem_key is not None and in_flight_result is not None and in_flight_op_result is not None:
                self._idempotency.record_dispatch(
                    slot.record.tenant_id,
                    slot.record.catalog_id,
                    self._environment,
                    tool_name,
                    business_operation_key,
                    req_hash,
                    execution_ref,
                    in_flight_op_result,
                )
                self._reserve_dispatch_receipt(
                    tenant_id=slot.record.tenant_id,
                    catalog_id=slot.record.catalog_id,
                    voice_session_id=ctx.voice_session_id,
                    conversation_thread_id=ctx.conversation_thread_id,
                    case_id=ctx.case_id,
                    principal_grant_ref=ctx.principal_grant_ref,
                    execution_ref=execution_ref,
                    tool_name=tool_name,
                    business_operation_key=business_operation_key,
                    req_hash=req_hash,
                    source_connection_generation=ctx.connection_generation,
                    result=in_flight_result,
                )
                self._in_flight_keys.add(idem_key)

        # Invoke isolated catalog executor OUTSIDE _dispatch_lock so reentrant calls never deadlock.
        # Timeouts become UNKNOWN (never auto-retried).
        timed_out = False
        timeout_payload: dict[str, Any] | None = None
        try:
            result = catalog.registration.executor(req)
        except TimeoutError as exc:
            timed_out = True
            op_ref = f"op_unknown_{uuid4().hex[:16]}"
            rec_token = f"rec_{uuid4().hex[:16]}"
            result = ToolExecutionResult(
                tool_name=tool_name,
                outcome=ToolOutcome.UNKNOWN,
                correlation_ref=call_id,
                operation_ref=op_ref,
                business_operation_key=business_operation_key,
                reconciliation_token=rec_token,
                data={},
                error_code="PROVIDER_TIMEOUT",
                error_message=_truncate_error_message(
                    str(exc) or "executor timed out; reconcile before retrying"
                ),
                retryable=False,
                evidence_refs=(f"dispatch:{ctx.execution_ref}",),
                source_connection_generation=ctx.connection_generation,
            )
            timeout_payload = {
                "operation_ref": op_ref,
                "reconciliation_token": rec_token,
                "business_operation_key": business_operation_key,
                "error_code": "PROVIDER_TIMEOUT",
            }
        except Exception as exc:
            if business_operation_key and idem_key is not None:
                op_ref = f"op_unknown_{uuid4().hex[:16]}"
                rec_token = f"rec_{uuid4().hex[:16]}"
                unknown_result = ToolExecutionResult(
                    tool_name=tool_name,
                    outcome=ToolOutcome.UNKNOWN,
                    correlation_ref=call_id,
                    operation_ref=op_ref,
                    business_operation_key=business_operation_key,
                    reconciliation_token=rec_token,
                    data={},
                    error_code="EXECUTOR_EXCEPTION",
                    error_message=_truncate_error_message(str(exc) or type(exc).__name__),
                    retryable=False,
                    evidence_refs=(f"dispatch:{ctx.execution_ref}",),
                    source_connection_generation=ctx.connection_generation,
                )
                with self._dispatch_lock:
                    self._update_dispatch_receipt(
                        tenant_id=slot.record.tenant_id,
                        catalog_id=slot.record.catalog_id,
                        voice_session_id=ctx.voice_session_id,
                        conversation_thread_id=ctx.conversation_thread_id,
                        case_id=ctx.case_id,
                        principal_grant_ref=ctx.principal_grant_ref,
                        execution_ref=execution_ref,
                        tool_name=tool_name,
                        business_operation_key=business_operation_key,
                        req_hash=req_hash,
                        source_connection_generation=ctx.connection_generation,
                        result=unknown_result,
                    )
                    self._bind_operation_alias(
                        slot.record.tenant_id,
                        slot.record.catalog_id,
                        execution_ref,
                        op_ref,
                        unknown_result,
                    )
                    self._idempotency.update_result(
                        slot.record.tenant_id,
                        slot.record.catalog_id,
                        self._environment,
                        tool_name,
                        business_operation_key,
                        _to_operation_result(unknown_result, observed_at),
                    )
                    self._in_flight_keys.discard(idem_key)
            raise

        if not timed_out:
            mismatches, snapshot_result = _validate_and_snapshot_executor_result(result, req)
            if mismatches or snapshot_result is None:
                mismatch_detail = _build_mismatch_detail(req, mismatches)
                op_ref_unknown: str | None = None
                rec_token_unknown: str | None = None
                if business_operation_key and idem_key is not None:
                    op_ref_unknown = f"op_unknown_{uuid4().hex[:16]}"
                    rec_token_unknown = f"rec_{uuid4().hex[:16]}"
                    unknown_result = ToolExecutionResult(
                        tool_name=req.tool_name,
                        outcome=ToolOutcome.UNKNOWN,
                        correlation_ref=call_id,
                        operation_ref=op_ref_unknown,
                        business_operation_key=business_operation_key,
                        reconciliation_token=rec_token_unknown,
                        data={},
                        error_code="EXECUTOR_RESULT_MISMATCH",
                        error_message=mismatch_detail,
                        retryable=False,
                        evidence_refs=(f"dispatch:{ctx.execution_ref}",),
                        source_connection_generation=ctx.connection_generation,
                    )
                    with self._dispatch_lock:
                        self._update_dispatch_receipt(
                            tenant_id=slot.record.tenant_id,
                            catalog_id=slot.record.catalog_id,
                            voice_session_id=ctx.voice_session_id,
                            conversation_thread_id=ctx.conversation_thread_id,
                            case_id=ctx.case_id,
                            principal_grant_ref=ctx.principal_grant_ref,
                            execution_ref=execution_ref,
                            tool_name=req.tool_name,
                            business_operation_key=business_operation_key,
                            req_hash=req_hash,
                            source_connection_generation=ctx.connection_generation,
                            result=unknown_result,
                        )
                        self._bind_operation_alias(
                            slot.record.tenant_id,
                            slot.record.catalog_id,
                            execution_ref,
                            op_ref_unknown,
                            unknown_result,
                        )
                        self._idempotency.update_result(
                            slot.record.tenant_id,
                            slot.record.catalog_id,
                            self._environment,
                            tool_name,
                            business_operation_key,
                            _to_operation_result(unknown_result, observed_at),
                        )
                        self._in_flight_keys.discard(idem_key)
                self._emit_callback(
                    slot=slot,
                    event_type="tool_result_mismatch_unknown",
                    correlation_ref=call_id,
                    payload={
                        "tool_name": req.tool_name,
                        "outcome": ToolOutcome.UNKNOWN.value,
                        "operation_ref": op_ref_unknown,
                        "reconciliation_token": rec_token_unknown,
                        "business_operation_key": business_operation_key,
                        "error_code": "EXECUTOR_RESULT_MISMATCH",
                        "mismatches": mismatches,
                        "source_connection_generation": ctx.connection_generation,
                    },
                    now=now,
                )
                raise OperationConflictError("EXECUTOR_RESULT_MISMATCH", mismatch_detail)
            result = snapshot_result

        # Finalize receipt & idempotency result BEFORE emitting any callbacks so sink failures cannot cause re-execution.
        external_op_ref = result.operation_ref
        collision_detected = False
        collision_op_ref: str | None = None
        collision_rec_token: str | None = None
        collision_detail: str | None = None
        with self._dispatch_lock:
            if external_op_ref is not None and self._has_operation_alias_collision(
                slot.record.tenant_id, slot.record.catalog_id, execution_ref, external_op_ref
            ):
                collision_detected = True
                collision_detail = _build_mismatch_detail(
                    req,
                    ["operation_ref:collision"],
                    prefix="executor result operation_ref collision",
                )
                if business_operation_key and idem_key is not None:
                    collision_op_ref = f"op_unknown_{uuid4().hex[:16]}"
                    collision_rec_token = f"rec_{uuid4().hex[:16]}"
                    unknown_result = ToolExecutionResult(
                        tool_name=req.tool_name,
                        outcome=ToolOutcome.UNKNOWN,
                        correlation_ref=call_id,
                        operation_ref=collision_op_ref,
                        business_operation_key=business_operation_key,
                        reconciliation_token=collision_rec_token,
                        data={},
                        error_code="OPERATION_REF_COLLISION",
                        error_message=collision_detail,
                        retryable=False,
                        evidence_refs=(f"dispatch:{ctx.execution_ref}",),
                        source_connection_generation=ctx.connection_generation,
                    )
                    self._update_dispatch_receipt(
                        tenant_id=slot.record.tenant_id,
                        catalog_id=slot.record.catalog_id,
                        voice_session_id=ctx.voice_session_id,
                        conversation_thread_id=ctx.conversation_thread_id,
                        case_id=ctx.case_id,
                        principal_grant_ref=ctx.principal_grant_ref,
                        execution_ref=execution_ref,
                        tool_name=req.tool_name,
                        business_operation_key=business_operation_key,
                        req_hash=req_hash,
                        source_connection_generation=ctx.connection_generation,
                        result=unknown_result,
                    )
                    self._bind_operation_alias(
                        slot.record.tenant_id,
                        slot.record.catalog_id,
                        execution_ref,
                        collision_op_ref,
                        unknown_result,
                    )
                    self._idempotency.update_result(
                        slot.record.tenant_id,
                        slot.record.catalog_id,
                        self._environment,
                        tool_name,
                        business_operation_key,
                        _to_operation_result(unknown_result, observed_at),
                    )
                    self._in_flight_keys.discard(idem_key)
            else:
                if business_operation_key and idem_key is not None:
                    self._update_dispatch_receipt(
                        tenant_id=slot.record.tenant_id,
                        catalog_id=slot.record.catalog_id,
                        voice_session_id=ctx.voice_session_id,
                        conversation_thread_id=ctx.conversation_thread_id,
                        case_id=ctx.case_id,
                        principal_grant_ref=ctx.principal_grant_ref,
                        execution_ref=execution_ref,
                        tool_name=req.tool_name,
                        business_operation_key=business_operation_key,
                        req_hash=req_hash,
                        source_connection_generation=ctx.connection_generation,
                        result=result,
                    )
                    self._idempotency.update_result(
                        slot.record.tenant_id,
                        slot.record.catalog_id,
                        self._environment,
                        tool_name,
                        business_operation_key,
                        _to_operation_result(result, observed_at),
                    )
                    self._in_flight_keys.discard(idem_key)
                else:
                    self._reserve_dispatch_receipt(
                        tenant_id=slot.record.tenant_id,
                        catalog_id=slot.record.catalog_id,
                        voice_session_id=ctx.voice_session_id,
                        conversation_thread_id=ctx.conversation_thread_id,
                        case_id=ctx.case_id,
                        principal_grant_ref=ctx.principal_grant_ref,
                        execution_ref=execution_ref,
                        tool_name=req.tool_name,
                        business_operation_key=None,
                        req_hash=req_hash,
                        source_connection_generation=ctx.connection_generation,
                        result=result,
                    )
                if external_op_ref is not None:
                    self._bind_operation_alias(
                        slot.record.tenant_id,
                        slot.record.catalog_id,
                        execution_ref,
                        external_op_ref,
                        result,
                    )

        if collision_detected and collision_detail is not None:
            self._emit_callback(
                slot=slot,
                event_type="tool_result_mismatch_unknown",
                correlation_ref=call_id,
                payload={
                    "tool_name": req.tool_name,
                    "outcome": ToolOutcome.UNKNOWN.value,
                    "operation_ref": collision_op_ref,
                    "reconciliation_token": collision_rec_token,
                    "business_operation_key": business_operation_key,
                    "error_code": "OPERATION_REF_COLLISION",
                    "mismatches": ["operation_ref:collision"],
                    "source_connection_generation": ctx.connection_generation,
                },
                now=now,
            )
            raise OperationConflictError("OPERATION_REF_COLLISION", collision_detail)

        if timed_out and timeout_payload is not None:
            self._emit_callback(
                slot=slot,
                event_type="tool_timeout_unknown",
                correlation_ref=call_id,
                payload=timeout_payload,
                now=now,
            )

        self._emit_callback(
            slot=slot,
            event_type="tool_result_submitted",
            correlation_ref=call_id,
            payload={
                "tool_name": tool_name,
                "outcome": result.outcome.value,
                "operation_ref": result.operation_ref,
                "business_operation_key": business_operation_key,
                "playback_generation": snap.playback_generation,
                "playback_sequence": snap.playback_sequence,
            },
            now=now,
        )
        return {"status": "ok", "dispatched": True, "result": result.to_dict()}

    def get_operation_receipt(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        operation_ref: str,
        voice_session_id: str | None = None,
        conversation_thread_id: str | None = None,
        case_id: str | None = None,
        principal_grant_ref: str | None = None,
    ) -> ToolExecutionResult:
        self._require_catalog_for_tenant(tenant_id, catalog_id)
        _validate_optional_nonblank_id(voice_session_id, "voice_session_id")
        _validate_optional_nonblank_id(conversation_thread_id, "conversation_thread_id")
        _validate_optional_nonblank_id(case_id, "case_id")
        _validate_optional_nonblank_id(principal_grant_ref, "principal_grant_ref")
        scope_session_id = voice_session_id
        scope_thread_id = conversation_thread_id
        scope_case_id = case_id
        scope_principal = principal_grant_ref
        if voice_session_id is not None:
            slot = self._require_session(tenant_id, catalog_id, voice_session_id)
            if (
                (
                    conversation_thread_id is not None
                    and slot.record.conversation_thread_id != conversation_thread_id
                )
                or (case_id is not None and slot.record.case_id != case_id)
                or (
                    principal_grant_ref is not None
                    and slot.record.principal_grant_ref != principal_grant_ref
                )
            ):
                raise SessionAuthorityError(
                    "OPERATION_AUTHORITY_MISMATCH",
                    "session authority does not match existing operation owner",
                )
            scope_session_id = slot.record.voice_session_id
            scope_thread_id = slot.record.conversation_thread_id
            scope_case_id = slot.record.case_id
            scope_principal = slot.record.principal_grant_ref
        with self._dispatch_lock:
            return self._lookup_operation_receipt(
                tenant_id,
                catalog_id,
                operation_ref,
                voice_session_id=scope_session_id,
                conversation_thread_id=scope_thread_id,
                case_id=scope_case_id,
                principal_grant_ref=scope_principal,
            )

    # ------------------------------------------------------------------
    # Recording consent (isolated per tenant/catalog/session)
    # ------------------------------------------------------------------

    def record_recording_notice(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        notice_ref: str,
        notice_played_evidence_ref: str,
    ) -> RecordingConsentRecord:
        slot = self._require_session(tenant_id, catalog_id, voice_session_id)
        catalog = self._catalogs[catalog_id]
        expected_prefix = f"{catalog.registration.recording_policy_namespace}:"
        if not notice_ref.startswith(expected_prefix):
            raise RecordingConsentError(
                "RECORDING_NAMESPACE_MISMATCH",
                f"notice_ref must start with {expected_prefix!r}",
            )
        if not notice_played_evidence_ref.strip():
            raise RecordingConsentError("NOTICE_EVIDENCE_REQUIRED", "notice_played_evidence_ref is required")
        slot.consent = replace(
            slot.consent,
            notice_ref=notice_ref,
            notice_played_evidence_ref=notice_played_evidence_ref,
            decision=RecordingDecision.NOTICE_GIVEN,
        )
        return slot.consent

    def apply_recording_consent(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        decision: RecordingDecision,
        channel_proof: RecordingProofKind,
        transcript_retention_allowed: bool = False,
        manifest_ref: str | None = None,
    ) -> RecordingConsentRecord:
        slot = self._require_session(tenant_id, catalog_id, voice_session_id)
        if decision is RecordingDecision.GRANTED:
            if not slot.consent.notice_played_evidence_ref:
                raise RecordingConsentError(
                    "NOTICE_NOT_PLAYED",
                    "recording consent cannot be GRANTED before notice playback evidence exists",
                )
            if channel_proof not in (RecordingProofKind.DTMF, RecordingProofKind.SPOKEN_ATTESTATION):
                raise RecordingConsentError(
                    "INVALID_CONSENT_PROOF",
                    f"GRANTED requires DTMF or SPOKEN_ATTESTATION, got {channel_proof.value}",
                )
            slot.consent = replace(
                slot.consent,
                decision=RecordingDecision.GRANTED,
                channel_proof=channel_proof,
                recording_active=True,
                live_voice_allowed=True,
                transcript_retention_allowed=transcript_retention_allowed,
                manifest_ref=manifest_ref or f"manifest:{catalog_id}:{voice_session_id}",
            )
        elif decision in (RecordingDecision.DECLINED, RecordingDecision.REVOKED):
            # V1-AT-019: recording off does not disable live voice; never claim non-existent manifest.
            slot.consent = replace(
                slot.consent,
                decision=decision,
                channel_proof=channel_proof,
                recording_active=False,
                live_voice_allowed=True,
                transcript_retention_allowed=transcript_retention_allowed,
                manifest_ref=None,
            )
        else:
            raise RecordingConsentError("INVALID_DECISION", f"unsupported consent transition: {decision.value}")
        return slot.consent

    def get_recording_state(
        self, *, tenant_id: str, catalog_id: str, voice_session_id: str
    ) -> RecordingConsentRecord:
        return self._require_session(tenant_id, catalog_id, voice_session_id).consent

    # ------------------------------------------------------------------
    # Transfer / human handoff (isolated per tenant/catalog/session)
    # ------------------------------------------------------------------

    def request_transfer(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        target_queue: str,
        operation_key: str | None = None,
        now: datetime | None = None,
    ) -> TransferRecord:
        """With ``operation_key`` an accepted request is never repeated: the same key returns the
        original transfer in its current state, and any other session or queue is refused."""
        _validate_optional_nonblank_id(operation_key, "operation_key")
        slot = self._require_session(tenant_id, catalog_id, voice_session_id)
        current = now or _utc_now()
        with self._transfer_lock:
            if operation_key is not None:
                accepted = self._transfer_by_operation(slot, operation_key, target_queue)
                if accepted is not None:
                    return accepted
            record = self._accept_transfer(slot, target_queue, current)
            if operation_key is not None:
                self._transfer_operations[tenant_id, catalog_id, operation_key] = (
                    voice_session_id, target_queue, record.transfer_id)
        self._emit_callback(
            slot=slot,
            event_type="transfer_requested",
            correlation_ref=record.transfer_id,
            payload={"target_queue": target_queue, "state": TransferState.REQUESTED.value},
            now=current,
        )
        return record

    def get_transfer_by_operation(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        operation_key: str,
    ) -> TransferRecord | None:
        """Read-only lookup of the transfer accepted under ``operation_key``.

        ``None`` only says this boundary holds no mapping. It may have restarted or the request may
        still be on its way, so callers must keep the outcome UNKNOWN and must not resend.
        """
        if operation_key is None:
            raise ValueError("operation_key is required")
        _validate_optional_nonblank_id(operation_key, "operation_key")
        slot = self._require_session(tenant_id, catalog_id, voice_session_id)
        with self._transfer_lock:
            return self._transfer_by_operation(slot, operation_key)

    def _transfer_by_operation(
        self, slot: _SessionSlot, operation_key: str, target_queue: str | None = None
    ) -> TransferRecord | None:
        found = self._transfer_operations.get((slot.record.tenant_id, slot.record.catalog_id, operation_key))
        if found is None:
            return None
        session_id, queue, transfer_id = found
        if session_id != slot.record.voice_session_id or target_queue not in (None, queue):
            raise HandoffIsolationError(
                "TRANSFER_KEY_CONFLICT", "operation_key already belongs to a different transfer")
        return slot.transfers[transfer_id]

    def _accept_transfer(self, slot: _SessionSlot, target_queue: str, current: datetime) -> TransferRecord:
        voice_session_id = slot.record.voice_session_id
        catalog = self._catalogs[slot.record.catalog_id]
        expected_prefix = f"{catalog.registration.transfer_queue_namespace}:"
        if not target_queue.startswith(expected_prefix):
            raise HandoffIsolationError(
                "CROSS_CATALOG_TRANSFER_QUEUE",
                f"target_queue must start with {expected_prefix!r}",
            )
        if slot.record.state is SessionState.CLOSED:
            raise HandoffIsolationError(
                "SESSION_CLOSED",
                f"cannot request transfer on closed session {voice_session_id}",
            )
        if slot.record.state is SessionState.DISCONNECTED:
            raise HandoffIsolationError(
                "SESSION_DISCONNECTED",
                f"cannot request transfer while session {voice_session_id} is disconnected; reconnect first",
            )
        if self._has_pending_transfer(slot):
            raise HandoffIsolationError(
                "TRANSFER_ALREADY_PENDING",
                f"session {voice_session_id} already has a pending transfer ({slot.active_transfer_id})",
            )
        transfer_id = f"tr_{uuid4().hex}"
        record = TransferRecord(
            transfer_id=transfer_id,
            tenant_id=slot.record.tenant_id,
            catalog_id=slot.record.catalog_id,
            voice_session_id=voice_session_id,
            target_queue=target_queue,
            state=TransferState.REQUESTED,
            owner_epoch_before=slot.record.owner_epoch,
            owner_epoch_after=slot.record.owner_epoch,
            connected_evidence_ref=None,
            followup_preserved=False,
            occurred_at=_iso(current),
        )
        slot.transfers[transfer_id] = record
        slot.active_transfer_id = transfer_id
        slot.record = replace(
            slot.record,
            state=SessionState.TRANSFERRING,
            session_version=slot.record.session_version + 1,
        )
        return record

    def apply_transfer_result(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        transfer_id: str,
        state: TransferState,
        connected_evidence_ref: str | None = None,
        now: datetime | None = None,
    ) -> TransferRecord:
        slot = self._require_session(tenant_id, catalog_id, voice_session_id)
        existing = slot.transfers.get(transfer_id)
        if existing is None:
            raise HandoffIsolationError("TRANSFER_NOT_FOUND", f"transfer {transfer_id} not found")
        # Idempotent replay of an identical terminal transfer state.
        if existing.state in (
            TransferState.BRIDGED_CONNECTED,
            TransferState.FAILED_NO_AGENT,
            TransferState.CANCELLED,
        ):
            if existing.state is state and existing.connected_evidence_ref == connected_evidence_ref:
                return existing
            raise HandoffIsolationError("TRANSFER_ALREADY_TERMINAL", f"transfer {transfer_id} already {existing.state.value}")

        current = now or _utc_now()
        if state is TransferState.BRIDGED_CONNECTED:
            if not connected_evidence_ref or not connected_evidence_ref.strip():
                raise HandoffIsolationError(
                    "CONNECTED_EVIDENCE_REQUIRED",
                    "BRIDGED_CONNECTED requires verified connected_evidence_ref",
                )
            new_epoch = slot.record.owner_epoch + 1
            slot.fence.fence_for_owner_change(ControlOwner.HUMAN, new_epoch)
            updated = replace(
                existing,
                state=state,
                owner_epoch_after=new_epoch,
                connected_evidence_ref=connected_evidence_ref,
                followup_preserved=False,
                occurred_at=_iso(current),
            )
            slot.transfers[transfer_id] = updated
            if slot.active_transfer_id == transfer_id:
                slot.active_transfer_id = None
            next_state = (
                slot.record.state
                if slot.record.state in (SessionState.CLOSED, SessionState.DISCONNECTED)
                else SessionState.HUMAN_CONTROLLED
            )
            slot.record = replace(
                slot.record,
                owner_epoch=new_epoch,
                control_owner=ControlOwner.HUMAN,
                state=next_state,
                session_version=slot.record.session_version + 1,
            )
        elif state is TransferState.FAILED_NO_AGENT:
            # V1-AT-018: exit wait cleanly and preserve follow-up responsibility without reviving offline/closed media.
            updated = replace(
                existing,
                state=state,
                followup_preserved=True,
                occurred_at=_iso(current),
            )
            slot.transfers[transfer_id] = updated
            if slot.active_transfer_id == transfer_id:
                slot.active_transfer_id = None
            next_state = self._resolve_session_state(slot)
            slot.record = replace(
                slot.record,
                state=next_state,
                session_version=slot.record.session_version + 1,
            )
        elif state in (TransferState.RESERVED, TransferState.RINGING):
            updated = replace(existing, state=state, occurred_at=_iso(current))
            slot.transfers[transfer_id] = updated
        elif state is TransferState.CANCELLED:
            updated = replace(existing, state=state, occurred_at=_iso(current))
            slot.transfers[transfer_id] = updated
            if slot.active_transfer_id == transfer_id:
                slot.active_transfer_id = None
            next_state = self._resolve_session_state(slot)
            slot.record = replace(
                slot.record,
                state=next_state,
                session_version=slot.record.session_version + 1,
            )
        else:
            raise HandoffIsolationError("INVALID_TRANSFER_STATE", f"unsupported state {state.value}")

        self._emit_callback(
            slot=slot,
            event_type=f"transfer_{state.value.lower()}",
            correlation_ref=transfer_id,
            payload=updated.to_dict(),
            now=current,
        )
        return updated

    def release_human_owner(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str,
        human_actor_ref: str,
        refreshed_state_ref: str,
        now: datetime | None = None,
    ) -> VoiceSessionRecord:
        slot = self._require_session(tenant_id, catalog_id, voice_session_id)
        if slot.record.state is SessionState.CLOSED:
            raise HandoffIsolationError("SESSION_CLOSED", "cannot release human owner on a closed session")
        if slot.record.control_owner is not ControlOwner.HUMAN:
            raise HandoffIsolationError("NOT_HUMAN_OWNED", "session is not currently owned by HUMAN")
        if not refreshed_state_ref or not refreshed_state_ref.strip():
            raise HandoffIsolationError(
                "REFRESHED_STATE_REQUIRED",
                "UCV-AT-008: releasing human ownership requires refreshed_state_ref",
            )
        new_epoch = slot.record.owner_epoch + 1
        slot.fence.fence_for_owner_change(ControlOwner.AI, new_epoch)
        slot.record = replace(
            slot.record,
            owner_epoch=new_epoch,
            control_owner=ControlOwner.AI,
            session_version=slot.record.session_version + 1,
        )
        slot.record = replace(slot.record, state=self._resolve_session_state(slot))
        self._emit_callback(
            slot=slot,
            event_type="human_owner_released",
            correlation_ref=f"session:{voice_session_id}:epoch:{new_epoch}",
            payload={
                "human_actor_ref": human_actor_ref,
                "refreshed_state_ref": refreshed_state_ref,
                "owner_epoch": new_epoch,
            },
            now=now or _utc_now(),
        )
        return slot.record

    # ------------------------------------------------------------------
    # Callbacks query (isolated per tenant/catalog)
    # ------------------------------------------------------------------

    def list_callbacks(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str | None = None,
    ) -> tuple[CallbackRecord, ...]:
        self._require_catalog_for_tenant(tenant_id, catalog_id)
        if voice_session_id is not None:
            self._require_session(tenant_id, catalog_id, voice_session_id)
        return tuple(
            _clone_callback_record(cb)
            for cb in self._callbacks
            if cb.tenant_id == tenant_id
            and cb.catalog_id == catalog_id
            and (voice_session_id is None or cb.voice_session_id == voice_session_id)
        )

    def list_callback_delivery_failures(
        self,
        *,
        tenant_id: str,
        catalog_id: str,
        voice_session_id: str | None = None,
    ) -> tuple[dict[str, Any], ...]:
        self._require_catalog_for_tenant(tenant_id, catalog_id)
        if voice_session_id is not None:
            self._require_session(tenant_id, catalog_id, voice_session_id)
        return tuple(
            deep_snapshot_dict(entry)
            for entry in self._callback_delivery_failures
            if entry["tenant_id"] == tenant_id
            and entry["catalog_id"] == catalog_id
            and (voice_session_id is None or entry["voice_session_id"] == voice_session_id)
        )
