"""交通、票券與供應商的合成來源。所有時間均含時區。"""

from dataclasses import dataclass

from ..types import Pending, SideEffect, Succeeded
from .account import MockAccount
from .operations import OperationMock, instant, positive, rejected


class TransportMock(OperationMock):
    def __init__(self, account: MockAccount, seats: dict[str, int | None], vehicles: dict[str, int | None]):
        super().__init__(
            account,
            "DEPARTURE_SEAT_OR_VEHICLE",
            {"transport.reserve": ("departure", "kind", "quantity")},
            {"availability.read": ("seats", "vehicles")},
        )
        self._inventory = {"seats": dict(seats), "vehicles": dict(vehicles)}

    def availability(self, tenant_id, departure):
        self._check_scope(tenant_id, departure)
        self.ensure_capability("availability.read", SideEffect.READ)
        return {kind: stock.get(departure) for kind, stock in self._inventory.items()}

    def reserve(self, tenant_id, key, departure, kind, quantity, now, *, lost=False):
        positive(quantity)
        stock = self._inventory[kind]
        payload = dict(departure=departure, kind=kind, quantity=quantity)

        def apply(ref):
            left = stock.get(departure)
            if left is None:
                return rejected("CAPACITY_UNKNOWN", ref, now)
            if quantity > left:
                return rejected("INSUFFICIENT_CAPACITY", ref, now)
            stock[departure] -= quantity
            return Succeeded(ref, payload, (ref + ":reservation",), now)

        return self._dispatch(tenant_id, "transport.reserve", key, payload, now, apply, lost)


class TicketMock(OperationMock):
    def __init__(self, account: MockAccount):
        super().__init__(
            account,
            "TICKET_USE",
            {
                "ticket.issue": ("venue", "uses", "expires_at"),
                "ticket.redeem": ("ticket_id", "venue", "quantity"),
            },
            {"ticket.read": ("venue", "remaining", "expires_at")},
        )
        self._tickets = {}

    def issue(self, tenant_id, key, venue, uses, expires_at, now, *, lost=False):
        positive(uses)
        expiry = instant(expires_at)
        payload = dict(venue=venue, uses=uses, expires_at=expires_at)

        def apply(ref):
            if instant(now) >= expiry:
                return rejected("EXPIRED", ref, now)
            self._tickets[ref] = dict(venue=venue, remaining=uses, expires_at=expires_at)
            return Succeeded(ref, payload, (ref + ":issued",), now)

        return self._dispatch(tenant_id, "ticket.issue", key, payload, now, apply, lost)

    def read(self, tenant_id, ticket_id):
        self._check_scope(tenant_id, ticket_id)
        self.ensure_capability("ticket.read", SideEffect.READ)
        return self._tickets[ticket_id].copy()

    def redeem(self, tenant_id, key, ticket_id, venue, quantity, now, *, lost=False):
        positive(quantity)
        payload = dict(ticket_id=ticket_id, venue=venue, quantity=quantity)

        def apply(ref):
            ticket = self._tickets.get(ticket_id)
            if not ticket or ticket["venue"] != venue:
                return rejected("INVALID_TICKET", ref, now)
            if instant(now) >= instant(ticket["expires_at"]):
                return rejected("EXPIRED", ref, now)
            if ticket["remaining"] < quantity:
                return rejected("USES_EXCEEDED", ref, now)
            ticket["remaining"] -= quantity
            return Succeeded(ref, {**payload, "remaining": ticket["remaining"]}, (ref + ":redeemed",), now)

        return self._dispatch(tenant_id, "ticket.redeem", key, payload, now, apply, lost)


@dataclass(frozen=True)
class Offer:
    amount_minor: int
    currency: str
    revision: str
    expires_at: str

    def __post_init__(self):
        positive(self.amount_minor)
        instant(self.expires_at)
        if not self.revision or not self.currency:
            raise ValueError("missing offer details")


class SupplierMock(OperationMock):
    def __init__(self, account: MockAccount, offers: dict[str, Offer]):
        super().__init__(
            account,
            "SUPPLIER_CONFIRMATION",
            {"supplier.request": ("service", "expected_revision")},
            {"quote.read": ("amount_minor", "currency", "revision", "expires_at")},
            ("supplier.request",),
        )
        self._offers = dict(offers)
        self._requests = {}
        self._versions = {(service, offer.revision) for service, offer in offers.items()}

    def change_offer(self, service, offer: Offer):
        with self._lock:
            if (service, offer.revision) in self._versions:
                raise ValueError("new revision required")
            self._versions.add((service, offer.revision))
            self._offers[service] = offer

    def quote(self, tenant_id, service, now):
        self._check_scope(tenant_id, service)
        self.ensure_capability("quote.read", SideEffect.READ)
        offer = self._offers.get(service)
        ref = self.account.reference("quote.read", service)
        if not offer or instant(now) >= instant(offer.expires_at):
            return rejected("REQUOTE_REQUIRED", ref, now)
        return Succeeded(ref, offer, (ref + ":" + offer.revision,), now, offer.revision)

    def request(self, tenant_id, key, service, expected_revision, now, *, lost=False):
        payload = dict(service=service, expected_revision=expected_revision)

        def apply(ref):
            offer = self._offers.get(service)
            if not offer or instant(now) >= instant(offer.expires_at):
                return rejected("REQUOTE_REQUIRED", ref, now)
            if expected_revision != offer.revision:
                return rejected("VERSION_CONFLICT", ref, now)
            self._requests[key] = (service, offer)
            return Pending(
                ref, ref, "WAITING_SUPPLIER", (ref + ":contacted",), now, next_check_at=offer.expires_at
            )

        return self._dispatch(tenant_id, "supplier.request", key, payload, now, apply, lost)

    def respond(self, tenant_id, key, accepted: bool, now):
        """模擬供應商回覆。呼叫端仍需 lookup 取得結果。"""
        self._check_scope(tenant_id, key)
        if type(accepted) is not bool:
            raise ValueError("explicit supplier response required")
        with self._lock:
            index = ("supplier.request", key)
            pending = self._source[index]
            if not isinstance(pending, Pending):
                raise ValueError("already resolved")
            service, offer = self._requests[key]
            ref = pending.external_reference
            if not accepted:
                result = rejected("SUPPLIER_DECLINED", ref, now)
            elif instant(now) >= instant(offer.expires_at) or self._offers[service] != offer:
                result = rejected("REQUOTE_REQUIRED", ref, now)
            else:
                result = Succeeded(
                    ref, {"service": service, "offer": offer}, (ref + ":confirmed",), now, offer.revision
                )
            self._source[index] = result
