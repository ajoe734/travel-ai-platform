"""Typed core contracts for the connector SDK.

Source: docs/sd/connector-result-and-reconciliation.md §1-3. Three layers
must never collapse into one: CapabilityDescriptor (can this account do
this, at all), OperationResult (what happened on this one call) and the
domain's own state machine (not modelled here; see specs/domain/*). An
OperationResult of SUCCEEDED is this connector's belief; a domain verifier
checking the Work/task postcondition is a separate, later step
(connector-result-and-reconciliation.md §1) and is out of this module's
scope.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal, Union


class SupportLevel(str, Enum):
    SUPPORTED = "SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    UNVERIFIED = "UNVERIFIED"


class AuthorizationState(str, Enum):
    ACTIVE = "ACTIVE"
    MISSING = "MISSING"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class MerchantConsentState(str, Enum):
    """AGENTS.md 執行不變條件: 區分技術能力、帳號授權、商家同意、營運可用性;
    前一項存在不能推定後一項存在. This is the merchant's own consent to let
    the platform act on this capability, independent of whether the
    platform's credential against the vendor is itself ACTIVE."""

    GRANTED = "GRANTED"
    MISSING = "MISSING"
    WITHDRAWN = "WITHDRAWN"


class OperationalAvailability(str, Enum):
    """AGENTS.md 執行不變條件: 營運可用性, e.g. a seasonal closure or a
    merchant-declared pause, independent of technical support/authorization
    and independent of merchant consent."""

    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    DEGRADED = "DEGRADED"


class ConnectorMode(str, Enum):
    SYNC = "SYNC"
    ASYNC = "ASYNC"
    MANUAL = "MANUAL"
    CONTROLLED_BROWSER = "CONTROLLED_BROWSER"


class SideEffect(str, Enum):
    READ = "READ"
    WRITE = "WRITE"


class SideEffectDisposition(str, Enum):
    NOT_APPLIED = "NOT_APPLIED"
    REVERSED = "REVERSED"


@dataclass(frozen=True)
class IdempotencySupport:
    """SD §2 idempotency column."""

    supported: bool
    key_scope: str | None = None
    retention: str | None = None
    conflict_semantics: str | None = None


@dataclass(frozen=True)
class LookupSupport:
    """SD §2 lookup column."""

    method: str
    uniqueness: str
    visibility_delay: str | None = None
    terminal_detection: str | None = None


@dataclass(frozen=True)
class VersionControlSupport:
    """SD §2 version_control column."""

    supported: bool
    conflict_risk_note: str | None = None


@dataclass(frozen=True)
class CapabilityVerification:
    """SD §2 verification column. account_id/environment are this
    platform's connector_account_id, never a real vendor credential."""

    account_id: str
    environment: str
    api_product_version: str
    checked_at: str
    sandbox_evidence: str | None = None
    production_enabled: bool = False


@dataclass(frozen=True)
class CapabilityDescriptor:
    """SD connector-result-and-reconciliation.md §2.

    Identified by (tenant_id, connector_account_id, environment,
    capability_key, contract_version) at the persistence layer (ENG-02
    scope); this in-process value object carries the fields for one such
    row.
    """

    capability_key: str
    support: SupportLevel
    authorization_state: AuthorizationState
    merchant_consent: MerchantConsentState
    operational_availability: OperationalAvailability
    mode: ConnectorMode
    inventory_model: str
    side_effect: SideEffect
    writable_fields: tuple[str, ...] = ()
    readable_fields: tuple[str, ...] = ()
    idempotency: IdempotencySupport | None = None
    lookup: LookupSupport | None = None
    version_control: VersionControlSupport | None = None
    restrictions: tuple[str, ...] = ()
    verification: CapabilityVerification | None = None

    def is_callable(self) -> bool:
        """SUPPORTED is necessary but not sufficient: the platform's own
        authorization, the merchant's consent and current operational
        availability are four independent dimensions (AGENTS.md 執行不變
        條件); every one of them must hold before any write is attempted
        (SD §2, §9)."""
        return (
            self.support is SupportLevel.SUPPORTED
            and self.authorization_state is AuthorizationState.ACTIVE
            and self.merchant_consent is MerchantConsentState.GRANTED
            and self.operational_availability is OperationalAvailability.AVAILABLE
        )


def _validate_status(status: str, expected: str) -> None:
    if not isinstance(status, str) or status != expected:
        raise ValueError(f"{expected} status must be {expected} (SD §3)")


def _validate_external_reference(reference: str, status: str) -> None:
    if not isinstance(reference, str) or not reference.strip():
        raise ValueError(f"{status} external_reference must be a nonblank string (SD §3)")


def _validate_evidence_refs(refs: tuple[str, ...], status: str) -> None:
    if not isinstance(refs, tuple):
        raise ValueError(f"{status} evidence_refs must be a tuple (SD §3)")
    if any(not isinstance(ref, str) or not ref.strip() for ref in refs):
        raise ValueError(f"{status} evidence_refs must be nonblank strings (SD §3)")


@dataclass(frozen=True)
class Succeeded:
    external_reference: str
    data: Any
    evidence_refs: tuple[str, ...]
    observed_at: str
    source_revision: str | None = None
    status: Literal["SUCCEEDED"] = "SUCCEEDED"

    def __post_init__(self) -> None:
        _validate_status(self.status, "SUCCEEDED")
        _validate_external_reference(self.external_reference, "SUCCEEDED")
        _validate_evidence_refs(self.evidence_refs, "SUCCEEDED")
        if not self.evidence_refs:
            raise ValueError("SUCCEEDED requires a nonempty tuple of evidence_refs (SD §3)")


def _validate_reconciliation_token(token: str) -> None:
    if not isinstance(token, str) or not token.strip():
        raise ValueError("reconciliation_token must be a nonblank string (SD §3)")


def _validate_operation_reason(reason: str, field: str) -> None:
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"{field} must be a nonblank string (SD §3)")


@dataclass(frozen=True)
class Pending:
    external_reference: str
    reconciliation_token: str
    pending_reason: str
    evidence_refs: tuple[str, ...]
    observed_at: str
    next_check_at: str | None = None
    status: Literal["PENDING"] = "PENDING"

    def __post_init__(self) -> None:
        _validate_status(self.status, "PENDING")
        _validate_reconciliation_token(self.reconciliation_token)
        _validate_external_reference(self.external_reference, "PENDING")
        _validate_operation_reason(self.pending_reason, "pending_reason")
        _validate_evidence_refs(self.evidence_refs, "PENDING")


@dataclass(frozen=True)
class Unknown:
    reconciliation_token: str
    reason_code: str
    dispatch_evidence_ref: str
    observed_at: str
    external_reference: str | None = None
    status: Literal["UNKNOWN"] = "UNKNOWN"

    def __post_init__(self) -> None:
        _validate_status(self.status, "UNKNOWN")
        _validate_reconciliation_token(self.reconciliation_token)
        _validate_operation_reason(self.reason_code, "reason_code")
        if not isinstance(self.dispatch_evidence_ref, str) or not self.dispatch_evidence_ref.strip():
            raise ValueError("UNKNOWN dispatch_evidence_ref must be a nonblank string (SD §3)")
        if self.external_reference is not None:
            _validate_external_reference(self.external_reference, "UNKNOWN")


@dataclass(frozen=True)
class Failed:
    code: str
    message: str
    retryable: bool
    side_effect_disposition: SideEffectDisposition
    evidence_refs: tuple[str, ...]
    observed_at: str
    compensation_ref: str | None = None
    status: Literal["FAILED"] = "FAILED"

    def __post_init__(self) -> None:
        _validate_status(self.status, "FAILED")
        if not isinstance(self.side_effect_disposition, str) or self.side_effect_disposition not in (
            SideEffectDisposition.NOT_APPLIED, SideEffectDisposition.REVERSED
        ):
            raise ValueError("FAILED side_effect_disposition must be NOT_APPLIED or REVERSED (SD §3)")
        if not isinstance(self.retryable, bool):
            raise ValueError("FAILED retryable must be a boolean (SD §3)")
        if self.side_effect_disposition == SideEffectDisposition.REVERSED and (
            not isinstance(self.compensation_ref, str) or not self.compensation_ref.strip()
        ):
            raise ValueError("REVERSED compensation_ref must be a nonblank string (SD §3)")
        _validate_evidence_refs(self.evidence_refs, "FAILED")


OperationResult = Union[Succeeded, Pending, Unknown, Failed]
