"""Injectable boundary for an official provider adapter.

No vendor SDK, credential, or default provider is embedded here.  A deployment
selects an adapter only after recording the account's official API document and
then injects the small ``ProviderTransport`` implementation that owns external
I/O.  The connector SDK retains capability gates, operation keys and the
UNKNOWN/PENDING reconciliation rule on this side of that boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from ..base import Connector
from ..errors import BusinessKeyConflictError, ProviderNotConfiguredError, ProviderProtocolError
from ..idempotency import IdempotencyStore, request_hash
from ..types import (
    CapabilityDescriptor,
    Failed,
    OperationResult,
    Pending,
    SideEffect,
    Succeeded,
    Unknown,
)


@dataclass(frozen=True)
class ProviderAccount:
    """Non-secret, account-level binding for one tenant/store/environment."""

    tenant_id: str
    store_id: str
    account_id: str
    environment: str
    contract_version: str
    api_product_version: str
    checked_at: str

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) and value.strip() for value in vars(self).values()):
            raise ValueError("provider account binding is incomplete")
        if datetime.fromisoformat(self.checked_at.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("provider account checked_at requires a time zone")


@dataclass(frozen=True)
class ProviderAdapterConfig:
    """Selection evidence, not a credential store or an enablement token."""

    provider_id: str
    account: ProviderAccount
    selected: bool = False
    official_api_document_ref: str | None = None
    disabled_reason: str | None = "UPSTREAM_PROVIDER_SELECTION_REQUIRED"

    def __post_init__(self) -> None:
        if not isinstance(self.provider_id, str) or not self.provider_id.strip():
            raise ValueError("provider_id is required")
        if self.selected and (not isinstance(self.official_api_document_ref, str)
                              or not self.official_api_document_ref.strip()):
            raise ValueError("selected provider requires an official_api_document_ref")
        if not self.selected and (not isinstance(self.disabled_reason, str) or not self.disabled_reason.strip()):
            raise ValueError("unselected provider requires a disabled_reason")


class ProviderTransport(Protocol):
    """The only adapter surface allowed to perform provider I/O."""

    def dispatch(self, operation: str, business_key: str, payload: dict, now) -> OperationResult: ...

    def lookup(self, operation: str, business_key: str, external_reference: str, now) -> OperationResult: ...


class ControlledProviderAdapter(Connector):
    """Capability-gated official-adapter façade with stable operation keys.

    ``dispatch`` never retries an UNKNOWN/PENDING write.  ``reconcile`` uses
    the same original business key through the injected adapter's lookup path;
    this prevents a timeout or process restart from creating a second booking,
    refund, publication, or notification.
    """

    def __init__(
        self,
        config: ProviderAdapterConfig,
        capabilities: dict[str, CapabilityDescriptor],
        transport: ProviderTransport | None = None,
        ledger: IdempotencyStore | None = None,
    ) -> None:
        super().__init__(capabilities)
        self.config = config
        self._transport = transport
        self._ledger = ledger or IdempotencyStore()

    @property
    def account(self) -> ProviderAccount:
        return self.config.account

    def provider_status(self) -> dict:
        """Safe inventory row; does not claim production access or emit secrets."""
        return {
            "provider_id": self.config.provider_id,
            "selected": self.config.selected,
            "official_api_document_ref": self.config.official_api_document_ref,
            "disabled_reason": None if self.config.selected else self.config.disabled_reason,
            "account_id": self.account.account_id,
            "environment": self.account.environment,
            "contract_version": self.account.contract_version,
            "api_product_version": self.account.api_product_version,
        }

    def _require_ready(self, tenant_id: str) -> None:
        if tenant_id != self.account.tenant_id:
            raise PermissionError("tenant mismatch")
        if not self.config.selected:
            raise ProviderNotConfiguredError(self.config.provider_id, self.config.disabled_reason or "NOT_SELECTED")
        if self._transport is None:
            raise ProviderNotConfiguredError(self.config.provider_id, "OFFICIAL_ADAPTER_NOT_INJECTED")

    def _record_key(self, capability_key: str, business_key: str) -> tuple[str, str, str, str, str]:
        if not isinstance(business_key, str) or not business_key.strip():
            raise ValueError("business_key is required")
        return (self.account.tenant_id, self.account.account_id, self.account.environment,
                capability_key, business_key)

    def dispatch(self, tenant_id: str, capability_key: str, business_key: str, payload: dict, now) -> OperationResult:
        self._require_ready(tenant_id)
        descriptor = self.ensure_capability(capability_key, SideEffect.WRITE)
        if not descriptor.idempotency or not descriptor.idempotency.supported:
            raise ProviderNotConfiguredError(self.config.provider_id, "IDEMPOTENCY_NOT_VERIFIED")
        scope = self._record_key(capability_key, business_key)
        digest = request_hash(payload)
        prior = self._ledger.get(*scope)
        if prior is not None:
            if prior.request_hash != digest:
                raise BusinessKeyConflictError(business_key)
            return self._ledger.reuse(*scope, digest).result
        result = self._transport.dispatch(capability_key, business_key, dict(payload), now)
        if not isinstance(result, (Succeeded, Pending, Unknown, Failed)):
            raise ProviderProtocolError("dispatch must return OperationResult")
        # A definite pre-dispatch failure can be retried under the same key;
        # all possibly-applied outcomes are durably pinned before any retry.
        if isinstance(result, Failed):
            return result
        reference = result.external_reference if not isinstance(result, Unknown) else result.external_reference
        self._ledger.record_dispatch(*scope, digest, reference or f"correlation:{business_key}", result)
        return result

    def reconcile(
        self, tenant_id: str, capability_key: str, lookup_capability_key: str, business_key: str, now
    ) -> OperationResult:
        self._require_ready(tenant_id)
        self.ensure_capability(lookup_capability_key, SideEffect.READ)
        scope = self._record_key(capability_key, business_key)
        record = self._ledger.get(*scope)
        if record is None:
            raise KeyError(business_key)
        if not isinstance(record.result, (Unknown, Pending)):
            return record.result
        result = self._transport.lookup(capability_key, business_key, record.external_reference, now)
        if not isinstance(result, (Succeeded, Pending, Unknown, Failed)):
            raise ProviderProtocolError("lookup must return OperationResult")
        return self._ledger.update_result(*scope, result).result
