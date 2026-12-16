"""PmsNightlyMock: room-night PMS with no publication capability.

SD connector-result-and-reconciliation.md §9: must model the room-night
inventory model, support cross-night availability queries, and explicitly
declare publication.update as UNSUPPORTED -- not merely absent from the
capability map, but declared and rejected. Must NOT be read as proof that
any real PMS lets this platform rewrite OTA prices (§9).
"""

from __future__ import annotations

from datetime import date, timedelta

from .account import AccountMock, MockAccount, serialized
from ..errors import CapabilityUnavailableError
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

ACCOUNT_ID = "mock-pms-account"
ENVIRONMENT = "sandbox"


def _capabilities() -> dict[str, CapabilityDescriptor]:
    return {
        "availability.read": CapabilityDescriptor(
            capability_key="availability.read",
            support=SupportLevel.SUPPORTED,
            authorization_state=AuthorizationState.ACTIVE,
            merchant_consent=MerchantConsentState.GRANTED,
            operational_availability=OperationalAvailability.AVAILABLE,
            mode=ConnectorMode.SYNC,
            inventory_model="ROOM_NIGHT",
            side_effect=SideEffect.READ,
            readable_fields=("room_id", "night", "capacity", "booked"),
        ),
        "booking.create": CapabilityDescriptor(
            capability_key="booking.create",
            support=SupportLevel.SUPPORTED,
            authorization_state=AuthorizationState.ACTIVE,
            merchant_consent=MerchantConsentState.GRANTED,
            operational_availability=OperationalAvailability.AVAILABLE,
            mode=ConnectorMode.SYNC,
            inventory_model="ROOM_NIGHT",
            side_effect=SideEffect.WRITE,
            writable_fields=("room_id", "check_in", "check_out"),
            idempotency=IdempotencySupport(
                supported=True,
                key_scope="tenant+account+environment+business_key",
                conflict_semantics="same business_key + same request_hash returns the original reference",
            ),
            lookup=LookupSupport(method="business_key", uniqueness="one external resource per business_key"),
        ),
        "booking.lookup": CapabilityDescriptor(
            capability_key="booking.lookup",
            support=SupportLevel.SUPPORTED,
            authorization_state=AuthorizationState.ACTIVE,
            merchant_consent=MerchantConsentState.GRANTED,
            operational_availability=OperationalAvailability.AVAILABLE,
            mode=ConnectorMode.SYNC,
            inventory_model="ROOM_NIGHT",
            side_effect=SideEffect.READ,
            readable_fields=("external_reference", "status"),
        ),
        "publication.update": CapabilityDescriptor(
            capability_key="publication.update",
            support=SupportLevel.UNSUPPORTED,
            authorization_state=AuthorizationState.MISSING,
            merchant_consent=MerchantConsentState.MISSING,
            operational_availability=OperationalAvailability.UNAVAILABLE,
            mode=ConnectorMode.MANUAL,
            inventory_model="ROOM_NIGHT",
            side_effect=SideEffect.WRITE,
            restrictions=("this PMS has no channel/OTA publication API; SD §9",),
        ),
    }


def _nights(check_in: date, check_out: date) -> list[date]:
    nights = []
    current = check_in
    while current < check_out:
        nights.append(current)
        current += timedelta(days=1)
    return nights


class PmsNightlyMock(AccountMock):
    """Fixed per-room, per-night capacity; see connectors/fixtures.py."""

    def __init__(
        self, room_night_capacity: dict[tuple[str, date], int | None], *, account: MockAccount | None = None
    ) -> None:
        super().__init__(_capabilities(), ACCOUNT_ID, account)
        self._capacity = dict(room_night_capacity)
        self._booked: dict[tuple[str, date], int] = {}
        self._store = IdempotencyStore()
        self.publication_call_count = 0

    @serialized
    def query_availability(self, room_id: str, check_in: date, check_out: date) -> dict[date, int | None]:
        self.ensure_capability("availability.read", SideEffect.READ)
        return self._remaining(room_id, check_in, check_out)

    def _remaining(self, room_id, check_in, check_out):
        result = {}
        for night in _nights(check_in, check_out):
            capacity = self._capacity.get((room_id, night))
            booked = self._booked.get((room_id, night), 0)
            result[night] = None if capacity is None else capacity - booked
        return result

    @serialized
    def create_booking(
        self,
        tenant_id: str,
        business_key: str,
        room_id: str,
        check_in: date,
        check_out: date,
        now: str,
    ) -> OperationResult:
        self._check_scope(tenant_id, business_key)
        self.ensure_capability("booking.create", SideEffect.WRITE)
        self.ensure_capability("booking.lookup", SideEffect.READ)
        if check_out <= check_in:
            raise ValueError(
                f"check_out ({check_out.isoformat()}) must be after check_in ({check_in.isoformat()})"
            )
        payload = {"room_id": room_id, "check_in": check_in.isoformat(), "check_out": check_out.isoformat()}
        req_hash = request_hash(payload)

        existing = self._store.get(
            tenant_id, self._account_id, self._environment, "booking.create", business_key
        )
        if existing is not None:
            record = self._store.reuse(
                tenant_id, self._account_id, self._environment, "booking.create", business_key, req_hash
            )
            return record.result

        nights = _nights(check_in, check_out)
        remaining = self._remaining(room_id, check_in, check_out)
        unknown = None in remaining.values()
        sold_out_nights = [night for night, left in remaining.items() if left is not None and left < 1]

        if unknown or sold_out_nights:
            result: OperationResult = Failed(
                code="CAPACITY_UNKNOWN" if unknown else "ROOM_NIGHT_SOLD_OUT",
                message=(
                    "需確認房晚容量"
                    if unknown
                    else f"room '{room_id}' has no inventory on {[n.isoformat() for n in sold_out_nights]}"
                ),
                retryable=False,
                side_effect_disposition=SideEffectDisposition.NOT_APPLIED,
                evidence_refs=(
                    f"pms-mock:availability-check:{self._reference('booking.create', tenant_id, business_key)}",
                ),
                observed_at=now,
            )
            external_reference = "pms-res-rejected-" + self._reference(
                "booking.create", tenant_id, business_key
            )
        else:
            for night in nights:
                self._booked[(room_id, night)] = self._booked.get((room_id, night), 0) + 1
            external_reference = "pms-res-" + self._reference("booking.create", tenant_id, business_key)
            result = Succeeded(
                external_reference=external_reference,
                data={
                    "room_id": room_id,
                    "check_in": check_in.isoformat(),
                    "check_out": check_out.isoformat(),
                },
                evidence_refs=(f"pms-mock:booking:{external_reference}",),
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

    @serialized
    def submit_publication(self, *args, **kwargs) -> OperationResult:
        """Always rejected before any state is touched (backlog ENG-04
        acceptance: PMS 未提供發布能力時在呼叫前拒絕). The capability gate
        runs first; `publication_call_count` is only incremented from the
        `except` handler for the error ensure_capability is guaranteed to
        raise, so a nonzero count can never be read as evidence that a
        dispatch was attempted before the gate."""
        try:
            self.ensure_capability("publication.update", SideEffect.WRITE)
        except CapabilityUnavailableError:
            self.publication_call_count += 1
            raise
        raise AssertionError("unreachable: ensure_capability must have raised")
