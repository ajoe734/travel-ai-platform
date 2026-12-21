"""Error hierarchy for the domain-neutral Voice Gateway boundary."""
from __future__ import annotations


class VoiceGatewayError(Exception):
    """Base error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class TenantIsolationError(VoiceGatewayError):
    """Raised when a tenant scope mismatch or cross-tenant access is attempted."""


class CatalogIsolationError(VoiceGatewayError):
    """Raised on unknown catalog, cross-catalog tool use, or schema violation."""


class SessionAuthorityError(VoiceGatewayError):
    """Raised on invalid, expired, consumed, or superseded admission grants."""


class OperationConflictError(VoiceGatewayError):
    """Raised when the same business_operation_key carries a conflicting payload."""


class MediaContractError(VoiceGatewayError):
    """Raised on unsupported event version, invalid transport start, or replay conflict."""


class CallbackIsolationError(VoiceGatewayError):
    """Raised when a callback lookup or registration crosses catalog/tenant boundaries."""


class RecordingConsentError(VoiceGatewayError):
    """Raised when recording consent policy invariants are violated."""


class HandoffIsolationError(VoiceGatewayError):
    """Raised on cross-catalog transfer queue use or invalid handoff transition."""
