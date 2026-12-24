"""正式 accept_order，替換儲存 I/O，透過合成 Connector 讀回指定來源。"""
from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.mocks.services import Offer, SupplierMock, TicketMock, TransportMock
from services.fulfillment import service
from services.fulfillment.quote_availability import (
    Product, QuoteCatalog, Reading, Source, Unavailable, read_inventory, read_offer,
)
from tests.full_v1.booking.quote_revision_cases import EXPIRES_AT, ORIGINAL

NOW = "2026-12-01T00:00:00Z"
TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PRICE = Source("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", "rate")
STOCK = Source("33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444", ORIGINAL.session_id)


def account(tenant):
    return MockAccount(tenant, STOCK.account_id, NOW)


def catalog_for(tenant, connector, key, *, kind="experience", terms=None, amount=100000, revision="v1"):
    product = Product(kind, replace(PRICE, external_ref="rate-" + key), replace(STOCK, external_ref=key),
                      "TWD", "iso4217-minor-unit-2", {"shared": []} if terms is None else terms)
    supplier = SupplierMock(MockAccount(tenant, PRICE.account_id, NOW), {
        product.price.external_ref: Offer(amount, "TWD", revision, EXPIRES_AT),
    })
    catalog = QuoteCatalog()
    catalog.products[tenant, key] = product
    catalog.readings[tenant, key, "PRICE"] = read_offer(supplier, tenant, product.price, NOW)
    catalog.readings[tenant, key, "INVENTORY"] = read_inventory(connector, tenant, product, NOW, EXPIRES_AT)
    return catalog


@pytest.fixture
def storage(monkeypatch):
    for name in ("work_repository", "fulfillment_repository", "approval_repository", "execution_repository"):
        monkeypatch.setattr(service, name, Mock())
    service.work_repository.create_work.return_value = {"revision": 1}
    return service.fulfillment_repository.create_quote_snapshot


def accept(catalog, key, party=2, **kw):
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (1,)  # 案件的現行需求版本
    return service.FulfillmentService(Mock(), catalog=catalog).accept_order(
        conn, tenant_id=TENANT, case_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaac",
        product_id=key, party_size=party, principal={"actor_kind": "CUSTOMER", "actor_id": TENANT},
        decision_expires_at=EXPIRES_AT, now=NOW, expected_demand_revision=1, **kw,
    )


def rejected(catalog, key, party=2):
    with pytest.raises(Unavailable):
        accept(catalog, key, party)
    service.work_repository.create_work.assert_not_called()
    service.fulfillment_repository.create_quote_snapshot.assert_not_called()
    service.fulfillment_repository.create_order.assert_not_called()
    service.approval_repository.create_decision_request.assert_not_called()
    service.execution_repository.create_execution_task.assert_not_called()


def experience(capacity=8, shared=2):
    connector = ExperienceReservationMock({STOCK.external_ref: capacity, "gear": shared}, account=account(TENANT))
    return catalog_for(TENANT, connector, STOCK.external_ref, terms={"shared": ["gear"]})


def test_price_is_read_only_and_bound_to_consent(storage):
    catalog = experience()
    with pytest.raises(TypeError, match="unit_price_minor_units"):
        accept(catalog, STOCK.external_ref, unit_price_minor_units="1")
    accept(catalog, STOCK.external_ref)
    row = storage.call_args.kwargs
    assert row["total_amount_minor_units"] == "200000"
    assert row["total_currency"] == "TWD"
    content = row["content"]
    assert content["price_source"]["source_revision"] == "v1"
    assert content["inventory_source"]["account"] == {"id": STOCK.account_id, "tenant_id": TENANT}
    assert content["inventory_source"]["source_revision"]
    assert service.approval_repository.create_decision_request.call_args.kwargs["display_payload"]["quote"] == content


@pytest.mark.parametrize("capacity,shared", [(None, 2), (1, 2), (8, None), (8, 1), (True, 2)])
def test_session_and_shared_capacity(storage, capacity, shared):
    rejected(experience(capacity, shared), STOCK.external_ref)


@pytest.mark.parametrize("party", [0, -1, True, "2"])
def test_invalid_party(storage, party):
    rejected(experience(), STOCK.external_ref, party)


@pytest.mark.parametrize("purpose", ["PRICE", "INVENTORY"])
@pytest.mark.parametrize("fault", ["missing", "expired", "future", "foreign", "account", "scope",
                                   "source", "resource", "revision", "historical", "document"])
def test_invalid_reading(storage, purpose, fault):
    catalog = experience()
    key = TENANT, STOCK.external_ref, purpose
    reading = catalog.readings[key]
    if fault == "missing":
        del catalog.readings[key]
    elif fault == "expired":
        catalog.readings[key] = replace(reading, expires_at=NOW)
    elif fault in ("account", "source", "scope"):
        reading.ref[fault]["tenant_id"] = STOCK.source_id
    else:
        reading.ref.update({
            "future": {"observed_at": EXPIRES_AT}, "foreign": {"tenant_id": STOCK.source_id},
            "resource": {"external_ref": "wrong"}, "revision": {"source_revision": ""},
            "historical": {"usage": "HISTORICAL_ONLY"}, "document": {"purpose": "DOCUMENT"},
        }[fault])
    rejected(catalog, STOCK.external_ref)


@pytest.mark.parametrize("second", [None, 0, 1])
def test_every_room_night_excludes_checkout(storage, second):
    pms = PmsNightlyMock({("room", date(2027, 1, 10)): 1, ("room", date(2027, 1, 11)): second},
                         account=account(TENANT))
    catalog = catalog_for(TENANT, pms, "room", kind="lodging", terms={
        "check_in": "2027-01-10", "check_out": "2027-01-12", "rooms": 1, "guests_per_room": 2,
    })
    if second != 1:
        rejected(catalog, "room")
    else:
        accept(catalog, "room", party=1)
        assert storage.call_args.kwargs["total_amount_minor_units"] == "200000"


@pytest.mark.parametrize("unit,seats,vehicles,units", [
    ("seats", 2, None, 2), ("seats", 1, 10, None), ("vehicles", None, 1, 1), ("vehicles", 10, 0, None),
])
def test_transport_units(storage, unit, seats, vehicles, units):
    provider = TransportMock(account(TENANT), {"bus": seats}, {"bus": vehicles})
    catalog = catalog_for(TENANT, provider, "bus", kind="transport",
                          terms={"kind": unit, "vehicles": 1, "passengers_per_vehicle": 3})
    if not units:
        rejected(catalog, "bus")
    else:
        accept(catalog, "bus")
        assert storage.call_args.kwargs["content"]["units"] == units


@pytest.mark.parametrize("venue,uses,expiry", [
    ("park", 2, "2026-12-01T00:15:00Z"), ("park", 1, EXPIRES_AT), ("museum", 3, EXPIRES_AT), ("park", 2, NOW),
])
def test_ticket_usage(storage, venue, uses, expiry):
    tickets = TicketMock(account(TENANT))
    ticket = tickets.issue(TENANT, "issue", venue, uses, expiry, "2026-11-30T23:00:00Z").external_reference
    catalog = catalog_for(TENANT, tickets, ticket, kind="ticket", terms={"venue": "park"})
    if venue != "park" or uses < 2 or expiry == NOW:
        rejected(catalog, ticket)
    else:
        accept(catalog, ticket)
        assert storage.call_args.kwargs["expires_at"] == expiry
        assert service.approval_repository.create_decision_request.call_args.kwargs["expires_at"] == expiry


@pytest.mark.parametrize("state", ["CONFIRMED", "PENDING", "UNKNOWN", "DECLINED"])
def test_all_service_items_required(storage, state):
    from services.fulfillment.quote_availability import source_ref

    catalog = experience()
    key = STOCK.external_ref
    catalog.products[TENANT, key] = replace(catalog.products[TENANT, key], kind="travel_service",
                                            terms={"items": ["guide", "transfer"]})
    item = dict(status="CONFIRMED", remaining=2, revision="r1", expires_at=EXPIRES_AT)
    catalog.readings[TENANT, key, "INVENTORY"] = Reading(
        source_ref(TENANT, STOCK, "INVENTORY", NOW, "itinerary-3"), EXPIRES_AT,
        {"guide": item, "transfer": dict(item, status=state)},
    )
    if state != "CONFIRMED":
        rejected(catalog, key)
    else:
        accept(catalog, key)
        assert storage.call_args.kwargs["content"]["availability"]["transfer"]["revision"] == "r1"


@pytest.mark.parametrize("fault", ["price_version", "stock_version", "currency", "price", "evidence", "assignment"])
def test_inconsistent_evidence_cannot_start_work(storage, fault):
    catalog = experience()
    key = STOCK.external_ref
    price = catalog.readings[TENANT, key, "PRICE"]
    stock = catalog.readings[TENANT, key, "INVENTORY"]
    if fault == "assignment":
        product = catalog.products[TENANT, key]
        catalog.products[TENANT, key] = replace(product, price=replace(product.price, account_id=STOCK.account_id))
    elif fault == "price_version":
        price.ref["source_revision"] = "v2"
    elif fault == "stock_version":
        stock.data["gear"]["capacity"] = 200
    elif fault == "currency":
        price.data["currency"] = "USD"
    elif fault == "price":
        del price.data["amount_minor"]
    else:
        price.data["evidence_refs"] = []
    rejected(catalog, key)


def test_inventory_expiry_limits_approval(storage):
    catalog = experience()
    key = TENANT, STOCK.external_ref, "INVENTORY"
    expiry = "2026-12-01T08:01:00+08:00"
    catalog.readings[key] = replace(catalog.readings[key], expires_at=expiry)
    accept(catalog, STOCK.external_ref)
    assert storage.call_args.kwargs["expires_at"] == expiry
    decision = service.approval_repository.create_decision_request.call_args.kwargs
    assert decision["expires_at"] == decision["display_payload"]["expires_at"] == expiry
