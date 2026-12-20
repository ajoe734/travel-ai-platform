"""隔離環境的合成來源。價格與容量仍由既有 connector 與 QuoteCatalog 判定。"""
from datetime import timedelta
from .receipts import payment_terms

from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.mocks.services import Offer, SupplierMock, TicketMock, TransportMock
from services.agency.package import Requirement, inquiry_board
from services.fulfillment.quote_availability import (
    Product, QuoteCatalog, Reading, Source, read_inventory, read_offer, source_ref,
)

KINDS = ("lodging", "transport", "experience", "ticket", "travel_service")


def offers(store, instant, currency):
    tenant = store["store"]
    now = instant.isoformat()
    deadline = (instant + timedelta(minutes=15)).isoformat()
    start = instant + timedelta(days=7)
    end = start + timedelta(days=1)
    account = MockAccount(tenant, store["account"], now)
    tickets = TicketMock(account)
    ticket = tickets.issue(tenant, "fixture", "park", 2, deadline, now).external_reference
    products = {
        "lodging": ("room", PmsNightlyMock({("room", start.date()): 1}, account=account),
                    dict(check_in=start.date().isoformat(), check_out=end.date().isoformat(),
                         rooms=1, guests_per_room=2)),
        "transport": ("bus", TransportMock(account, {"bus": 2}, {}), dict(kind="seats")),
        "experience": ("tour", ExperienceReservationMock({"tour": 5, "gear": 2}, account=account),
                       dict(shared=["gear"])),
        "ticket": (ticket, tickets, dict(venue="park")),
        "travel_service": ("service", None, dict(items=["guide", "transfer"])),
    }
    catalog = QuoteCatalog()
    requirements = {}
    for kind, (resource, provider, terms) in products.items():
        price = Source(store["source"], store["account"], "rate-" + kind)
        stock = Source(store["source"], store["account"], resource)
        terms["payment"] = payment_terms(tenant)
        product = Product(kind, price, stock, currency, "iso4217-" + currency, terms)
        catalog.products[tenant, kind] = product
        supplier = SupplierMock(account, {price.external_ref: Offer(1800, currency, "v1", deadline)})
        catalog.readings[tenant, kind, "PRICE"] = read_offer(supplier, tenant, price, now)
        if provider is None:
            rows = {item: dict(status="CONFIRMED", remaining=2, revision="v1", expires_at=deadline)
                    for item in terms["items"]}
            reading = Reading(source_ref(tenant, stock, "INVENTORY", now, "v1"), deadline, rows)
        else:
            reading = read_inventory(provider, tenant, product, now, deadline)
        catalog.readings[tenant, kind, "INVENTORY"] = reading
        requirements[kind] = Requirement(
            kind, "旅行社", resource, "旅行社", "旅行社", "值班員", deadline,
            start.isoformat(), "UTC", kind, "其他分項", "取消前查核", "重查銜接", "重算費用",
        )
    return catalog, requirements, deadline


def inquire(store, instant, currency, kind, party):
    catalog, requirements, deadline = offers(store, instant, currency)
    selected = requirements if kind == "agency" else {kind: requirements[kind]}
    board = inquiry_board(catalog, store["store"], selected, party, instant.isoformat(), deadline)
    ready = all(row["status"] == "QUOTED" for row in board.values())
    return dict(status="QUOTED" if ready else "UNAVAILABLE", items=board, expires_at=deadline)
