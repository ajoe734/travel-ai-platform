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
        if self.environment not in ("sandbox", "test", "production"):
            raise ValueError("provider account environment must be sandbox, test, or production")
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

    def provider_status(self, tenant_id: str, store_id: str) -> dict:
        """Safe inventory row; does not claim production access or emit secrets."""
        self._require_scope(tenant_id, store_id)
        disabled_reason = None
        if not self.config.selected:
            disabled_reason = self.config.disabled_reason or "NOT_SELECTED"
        elif self._transport is None:
            disabled_reason = "OFFICIAL_ADAPTER_NOT_INJECTED"
        return {
            "provider_id": self.config.provider_id,
            "selected": self.config.selected,
            "official_api_document_ref": self.config.official_api_document_ref,
            "disabled_reason": disabled_reason,
            "account_id": self.account.account_id,
            "environment": self.account.environment,
            "contract_version": self.account.contract_version,
            "api_product_version": self.account.api_product_version,
        }

    def _require_scope(self, tenant_id: str, store_id: str) -> None:
        if tenant_id != self.account.tenant_id:
            raise PermissionError("tenant mismatch")
        if store_id != self.account.store_id:
            raise PermissionError("store mismatch")

    def _require_ready(self, tenant_id: str, store_id: str) -> None:
        self._require_scope(tenant_id, store_id)
        if not self.config.selected:
            raise ProviderNotConfiguredError(self.config.provider_id, self.config.disabled_reason or "NOT_SELECTED")
        if self._transport is None:
            raise ProviderNotConfiguredError(self.config.provider_id, "OFFICIAL_ADAPTER_NOT_INJECTED")

    def _require_verified(self, descriptor: CapabilityDescriptor, now) -> None:
        proof = descriptor.verification
        if proof is None:
            raise ProviderNotConfiguredError(self.config.provider_id, "CAPABILITY_VERIFICATION_REQUIRED")
        if (proof.account_id, proof.environment, proof.api_product_version, proof.checked_at) != (
            self.account.account_id, self.account.environment,
            self.account.api_product_version, self.account.checked_at,
        ):
            raise ProviderNotConfiguredError(self.config.provider_id, "CAPABILITY_VERIFICATION_SCOPE_MISMATCH")
        try:
            checked_at = datetime.fromisoformat(proof.checked_at.replace("Z", "+00:00"))
            observed_at = datetime.fromisoformat(str(now).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ProviderNotConfiguredError(self.config.provider_id, "CAPABILITY_VERIFICATION_INVALID") from exc
        if checked_at > observed_at:
            raise ProviderNotConfiguredError(self.config.provider_id, "CAPABILITY_VERIFICATION_NOT_YET_VALID")
        if self.account.environment not in ("sandbox", "test") and proof.production_enabled is not True:
            raise ProviderNotConfiguredError(self.config.provider_id, "PRODUCTION_CAPABILITY_NOT_ENABLED")

    def _record_key(self, capability_key: str, business_key: str) -> tuple[str, str, str, str, str, str]:
        if not isinstance(business_key, str) or not business_key.strip():
            raise ValueError("business_key is required")
        return (self.account.tenant_id, self.account.account_id, self.account.environment,
                capability_key, business_key, self.account.store_id)

    def dispatch(self, tenant_id: str, store_id: str, capability_key: str, business_key: str, payload: dict, now) -> OperationResult:
        self._require_ready(tenant_id, store_id)
        descriptor = self.ensure_capability(capability_key, SideEffect.WRITE)
        self._require_verified(descriptor, now)
        if not descriptor.idempotency or not descriptor.idempotency.supported:
            raise ProviderNotConfiguredError(self.config.provider_id, "IDEMPOTENCY_NOT_VERIFIED")
        if not descriptor.lookup or not descriptor.lookup.method:
            raise ProviderNotConfiguredError(self.config.provider_id, "LOOKUP_CAPABILITY_REQUIRED")
        lookup = self.ensure_capability(descriptor.lookup.method, SideEffect.READ)
        self._require_verified(lookup, now)
        scope = self._record_key(capability_key, business_key)
        digest = request_hash(payload)
        intent = Unknown(f"dispatch:{business_key}", "DISPATCH_IN_FLIGHT", "provider:dispatch-intent", str(now),
                         f"correlation:{business_key}")
        record, should_dispatch = self._ledger.begin_dispatch(
            *scope[:5], digest, intent, store_id=scope[5]
        )
        if not should_dispatch:
            return record.result
        result = self._transport.dispatch(capability_key, business_key, dict(payload), now)
        if not isinstance(result, (Succeeded, Pending, Unknown, Failed)):
            raise ProviderProtocolError("dispatch must return OperationResult")
        return self._ledger.update_result(
            *scope[:5], result, store_id=scope[5], update_external_reference=True
        ).result

    def query(self, tenant_id: str, store_id: str, capability_key: str, payload: dict, now) -> OperationResult:
        """Execute a declared READ (quote, availability, or provider read-back)."""
        self._require_ready(tenant_id, store_id)
        descriptor = self.ensure_capability(capability_key, SideEffect.READ)
        self._require_verified(descriptor, now)
        read = getattr(self._transport, "query", None)
        if not callable(read):
            raise ProviderNotConfiguredError(self.config.provider_id, "OFFICIAL_READ_ADAPTER_NOT_INJECTED")
        result = read(capability_key, dict(payload), now)
        if not isinstance(result, (Succeeded, Pending, Unknown, Failed)):
            raise ProviderProtocolError("query must return OperationResult")
        return result

    def reconcile(
        self, tenant_id: str, store_id: str, capability_key: str, lookup_capability_key: str, business_key: str, now
    ) -> OperationResult:
        self._require_ready(tenant_id, store_id)
        write = self.describe_capability(capability_key)
        if write.side_effect is not SideEffect.WRITE:
            raise ProviderNotConfiguredError(self.config.provider_id, "WRITE_CAPABILITY_REQUIRED")
        if not write.lookup or lookup_capability_key != write.lookup.method:
            raise ProviderNotConfiguredError(self.config.provider_id, "LOOKUP_CAPABILITY_MISMATCH")
        lookup = self.ensure_capability(lookup_capability_key, SideEffect.READ)
        self._require_verified(lookup, now)
        scope = self._record_key(capability_key, business_key)
        record = self._ledger.get(*scope)
        if record is None:
            raise KeyError(business_key)
        if not isinstance(record.result, (Unknown, Pending)):
            return record.result
        result = self._transport.lookup(capability_key, business_key, record.external_reference, now)
        if not isinstance(result, (Succeeded, Pending, Unknown, Failed)):
            raise ProviderProtocolError("lookup must return OperationResult")
        return self._ledger.update_result(
            *scope[:5], result, store_id=scope[5], update_external_reference=True
        ).result
