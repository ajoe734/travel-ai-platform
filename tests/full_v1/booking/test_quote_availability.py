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
