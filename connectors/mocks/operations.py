"""合成來源和呼叫端各保留一份結果，以重現已生效但回應遺失。"""

from copy import deepcopy
from datetime import datetime
from typing import Callable

from ..idempotency import IdempotencyStore, request_hash
from ..types import (
    AuthorizationState,
    CapabilityDescriptor,
    ConnectorMode,
    Failed,
    IdempotencySupport,
    LookupSupport,
    MerchantConsentState,
    OperationalAvailability,
    OperationResult,
    SideEffect,
    SideEffectDisposition,
    SupportLevel,
    Unknown,
    VersionControlSupport,
)
from .account import AccountMock, MockAccount, serialized


def instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("time zone required")
    return parsed


def positive(value: int):
    if type(value) is not int or value <= 0:
        raise ValueError("positive integer required")


def rejected(code: str, ref: str, now: str) -> Failed:
    return Failed(
        code, code, code == "RATE_LIMITED", SideEffectDisposition.NOT_APPLIED, (f"{ref}:{code}",), now
    )


class OperationMock(AccountMock):
    """每個實例是一個帳號的合成來源，僅供記憶體測試。"""

    def __init__(
        self,
        account: MockAccount,
        model: str,
        writes: dict[str, tuple[str, ...]],
        reads: dict[str, tuple[str, ...]],
        asynchronous: tuple[str, ...] = (),
        unsupported: tuple[str, ...] = (),
    ):
        capabilities = {}
        lookups = {key + ".lookup": ("status", "evidence_refs", "external_reference") for key in writes}
        for key, fields in {**reads, **writes, **lookups}.items():
            write = key in writes
            unavailable = key in unsupported or key.removesuffix(".lookup") in unsupported
            capabilities[key] = CapabilityDescriptor(
                key,
                SupportLevel.UNSUPPORTED if unavailable else SupportLevel.SUPPORTED,
                AuthorizationState.MISSING if unavailable else AuthorizationState.ACTIVE,
                MerchantConsentState.MISSING if unavailable else MerchantConsentState.GRANTED,
                OperationalAvailability.UNAVAILABLE if unavailable else OperationalAvailability.AVAILABLE,
                (
                    ConnectorMode.MANUAL
                    if unavailable
                    else (ConnectorMode.ASYNC if key in asynchronous else ConnectorMode.SYNC)
                ),
                model,
                SideEffect.WRITE if write else SideEffect.READ,
                writable_fields=fields if write and not unavailable else (),
                readable_fields=() if write or unavailable else fields,
                idempotency=(
                    IdempotencySupport(
                        True, "tenant/account/environment/operation/key", "instance", "request_hash"
                    )
                    if write and not unavailable
                    else None
                ),
                lookup=LookupSupport(key + ".lookup", "business_key") if write and not unavailable else None,
                version_control=VersionControlSupport("expected_revision" in fields),
            )
        super().__init__(capabilities, account.account_id, account)
        self._store = IdempotencyStore()
        self._source: dict[tuple[str, str], OperationResult] = {}
        self._limited: set[str] = set()

    @serialized
    def set_rate_limit(self, operation: str, enabled: bool):
        (self._limited.add if enabled else self._limited.discard)(operation)

    def _dispatch(
        self,
        tenant_id: str,
        operation: str,
        key: str,
        payload: dict,
        now: str,
        apply: Callable[[str], OperationResult],
        lost: bool,
    ) -> OperationResult:
        self._check_scope(tenant_id, key)
        scope = (tenant_id, self._account_id, self._environment, operation, key)
        digest = request_hash(payload)
        ref = self.account.reference(operation, key)
        with self._lock:
            self.ensure_capability(operation, SideEffect.WRITE)
            self.ensure_capability(operation + ".lookup", SideEffect.READ)
            if self._store.get(*scope):
                return deepcopy(self._store.reuse(*scope, digest).result)
            if operation in self._limited:
                return rejected("RATE_LIMITED", ref, now)
            instant(now)
            intent = Unknown(ref, "RESPONSE_LOST", ref + ":dispatch", now)
            self._store.record_dispatch(*scope, digest, ref, intent)
            result = apply(ref)
            self._source[operation, key] = result
            if lost:
                return intent
            self._store.update_result(*scope, result)
            return deepcopy(result)

    def lookup(
        self, tenant_id: str, operation: str, key: str, *, visibility_delayed: bool = False
    ) -> OperationResult:
        self._check_scope(tenant_id, key)
        with self._lock:
            self.ensure_capability(operation + ".lookup", SideEffect.READ)
            record = self._store.get(tenant_id, self._account_id, self._environment, operation, key)
            if record is None:
                raise KeyError(key)
            if visibility_delayed:
                return deepcopy(record.result)
            result = self._source[operation, key]
            self._store.update_result(tenant_id, self._account_id, self._environment, operation, key, result)
            return deepcopy(result)
