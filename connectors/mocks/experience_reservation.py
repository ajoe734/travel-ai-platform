"""ExperienceReservationMock: synchronous timeslot/session booking.

SD connector-result-and-reconciliation.md §9: must deliver session
resource modelling, synchronous booking, the same reference back for the
same business key, and a resource-conflict failure mode. Must NOT be read
as proof that any real experience platform has granted this tenant
access.
"""

from __future__ import annotations

from .account import AccountMock, MockAccount, serialized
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
    Succeeded,
    SupportLevel,
)

ACCOUNT_ID = "mock-experience-account"
ENVIRONMENT = "sandbox"


def _capabilities() -> dict[str, CapabilityDescriptor]:
    common = dict(
        authorization_state=AuthorizationState.ACTIVE,
        merchant_consent=MerchantConsentState.GRANTED,
        operational_availability=OperationalAvailability.AVAILABLE,
        mode=ConnectorMode.SYNC,
        inventory_model="TIMESLOT",
    )
    return {
        "availability.read": CapabilityDescriptor(
            capability_key="availability.read",
            support=SupportLevel.SUPPORTED,
            side_effect=SideEffect.READ,
            readable_fields=("session_id", "starts_at", "capacity", "booked"),
            **common,
        ),
        "booking.create": CapabilityDescriptor(
            capability_key="booking.create",
            support=SupportLevel.SUPPORTED,
            side_effect=SideEffect.WRITE,
            writable_fields=("session_id", "party_size"),
            idempotency=IdempotencySupport(
                supported=True,
                key_scope="tenant+account+environment+business_key",
                retention="session lifetime",
                conflict_semantics="same business_key + same request_hash returns the original reference",
            ),
            lookup=LookupSupport(
                method="business_key",
                uniqueness="one external resource per business_key",
                terminal_detection="synchronous: result is terminal on return",
            ),
            **common,
        ),
        "booking.lookup": CapabilityDescriptor(
            capability_key="booking.lookup",
            support=SupportLevel.SUPPORTED,
            side_effect=SideEffect.READ,
            readable_fields=("external_reference", "status"),
            **common,
        ),
    }


class ExperienceReservationMock(AccountMock):
    """Fixed sessions with a resource capacity; see connectors/fixtures.py
    for the deterministic session IDs used by tests."""

    def __init__(self, sessions: dict[str, int | None], *, account: MockAccount | None = None) -> None:
        super().__init__(_capabilities(), ACCOUNT_ID, account)
        self._capacity = dict(sessions)
        self._booked: dict[str, int] = {session_id: 0 for session_id in sessions}
        self._store = IdempotencyStore()

    @serialized
    def query_availability(self, session_id: str) -> dict[str, int | str | None]:
        """Backs the declared `availability.read` capability (SD §9: 場次
        資源). Returns the fixed capacity and current booked count for a
        known session; missing inventory requires confirmation."""
        self.ensure_capability("availability.read", SideEffect.READ)
        return {
            "session_id": session_id,
            "capacity": self._capacity.get(session_id),
            "booked": self._booked.get(session_id, 0),
        }

    @serialized
    def create_booking(
        self,
        tenant_id: str,
        business_key: str,
        session_id: str,
        party_size: int,
        now: str,
    ) -> OperationResult:
        self._check_scope(tenant_id, business_key)
        self.ensure_capability("booking.create", SideEffect.WRITE)
        self.ensure_capability("booking.lookup", SideEffect.READ)
        if type(party_size) is not int or party_size <= 0:
            raise ValueError(f"party_size must be a positive integer, got {party_size}")
        payload = {"session_id": session_id, "party_size": party_size}
        req_hash = request_hash(payload)

        existing = self._store.get(
            tenant_id, self._account_id, self._environment, "booking.create", business_key
        )
        if existing is not None:
            record = self._store.reuse(
                tenant_id, self._account_id, self._environment, "booking.create", business_key, req_hash
            )
            return record.result

        capacity = self._capacity.get(session_id)
        remaining = None if capacity is None else capacity - self._booked[session_id]
        if remaining is None or party_size > remaining:
            result: OperationResult = Failed(
                code="CAPACITY_UNKNOWN" if remaining is None else "SESSION_CAPACITY_EXCEEDED",
                message=(
                    "需確認場次容量"
                    if remaining is None
                    else f"session '{session_id}' has {remaining} seats left, requested {party_size}"
                ),
                retryable=False,
                side_effect_disposition=SideEffectDisposition.NOT_APPLIED,
                evidence_refs=(
                    f"experience-mock:capacity-check:{self._reference('booking.create', tenant_id, business_key)}",
                ),
                observed_at=now,
            )
            external_reference = "exp-res-rejected-" + self._reference(
                "booking.create", tenant_id, business_key
            )
        else:
            self._booked[session_id] = self._booked.get(session_id, 0) + party_size
            external_reference = "exp-res-" + self._reference("booking.create", tenant_id, business_key)
            result = Succeeded(
                external_reference=external_reference,
                data={"session_id": session_id, "party_size": party_size},
                evidence_refs=(f"experience-mock:booking:{external_reference}",),
                observed_at=now,
            )

        self._store.record_dispatch(
            tenant_id,
            self._account_id,
            self._environment,
            "booking.create",
            business_key,
            req_hash,
            external_reference,
            result,
        )
        return result

    @serialized
    def lookup_booking(self, tenant_id: str, business_key: str) -> OperationResult:
        self._check_scope(tenant_id, business_key)
        self.ensure_capability("booking.lookup", SideEffect.READ)
        record = self._store.get(
            tenant_id, self._account_id, self._environment, "booking.create", business_key
        )
        if record is None:
            raise KeyError(business_key)
        return record.result
