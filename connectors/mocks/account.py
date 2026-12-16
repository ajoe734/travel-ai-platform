"""ENG-04 模擬帳號。未指定帳號時保留舊 fixture 無驗證紀錄的行為。"""
from dataclasses import dataclass, replace

from ..base import Connector
from ..idempotency import request_hash
from ..types import (
    AuthorizationState, CapabilityDescriptor, CapabilityVerification,
    MerchantConsentState, OperationalAvailability, SupportLevel,
)


@dataclass(frozen=True)
class MockAccount:
    tenant_id: str
    account_id: str
    checked_at: str
    contract_version: str = "v1"
    environment: str = "sandbox"

    def __post_init__(self):
        if self.environment not in ("sandbox", "test"):
            raise ValueError("mock environment required")
        if not all(s.strip() for s in (self.tenant_id, self.account_id, self.checked_at, self.contract_version)):
            raise ValueError("incomplete account")

    def reference(self, operation: str, key: str) -> str:
        return "mock-" + request_hash(dict(tenant=self.tenant_id, account=self.account_id,
                                          environment=self.environment, operation=operation, key=key))


class AccountMock(Connector):
    def __init__(self, capabilities: dict[str, CapabilityDescriptor], default_id: str,
                 account: MockAccount | None):
        super().__init__(capabilities)
        self._account = account
        self._account_id = account.account_id if account else default_id
        self._environment = account.environment if account else "sandbox"
        if account:
            for key, descriptor in capabilities.items():
                verification = CapabilityVerification(
                    account.account_id, account.environment, account.contract_version,
                    account.checked_at, account.reference(key, account.contract_version),
                )
                self._capabilities[key] = replace(descriptor, verification=verification)

    @property
    def account(self):
        return self._account

    def _check_scope(self, tenant_id: str, business_key: str):
        if self.account and self.account.tenant_id != tenant_id:
            raise PermissionError("tenant mismatch")
        if not business_key.strip() or not tenant_id.strip():
            raise ValueError("missing tenant or business key")

    def _reference(self, operation, tenant_id, business_key):
        if self.account:
            return self.account.reference(operation, business_key)
        return f"{tenant_id}:{business_key}"

    def configure(self, key: str, *, authorization: AuthorizationState | None = None,
                  consent: MerchantConsentState | None = None,
                  health: OperationalAvailability | None = None,
                  support: SupportLevel | None = None):
        """模擬個別操作的狀態異動，不允許覆寫證據、操作種類或新增技術能力。"""
        descriptor = self._capabilities[key]
        if descriptor.mode.value == "MANUAL" and support is SupportLevel.SUPPORTED:
            raise ValueError("manual only")
        self._capabilities[key] = replace(
            descriptor, authorization_state=authorization or descriptor.authorization_state,
            merchant_consent=consent or descriptor.merchant_consent,
            operational_availability=health or descriptor.operational_availability,
            support=support or descriptor.support,
        )
