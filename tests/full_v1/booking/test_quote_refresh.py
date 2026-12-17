"""正式接單至派送，固定三次來源讀取時間，儲存 I/O 以 fixture 替換。"""
from copy import deepcopy
from dataclasses import replace

import pytest

from connectors.idempotency import request_hash
from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.services import Offer, SupplierMock
from services.fulfillment import service
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.quote_availability import read_inventory, read_offer
from tests.full_v1.booking.quote_revision_cases import ACCEPTED_AT, EXPIRES_AT, ORIGINAL, SENT_AT
from tests.full_v1.booking.test_quote_availability import NOW, account
from tests.full_v1.booking.test_quote_revision import TENANT, approve, make_pending_booking


pending_booking = pytest.fixture(make_pending_booking)


def refresh(catalog, now, *, capacity=8, amount=100000, revision="v1"):
    key = ORIGINAL.session_id
    product = catalog.products[TENANT, key]
    supplier = SupplierMock(MockAccount(TENANT, product.price.account_id, NOW), {
        product.price.external_ref: Offer(amount, "TWD", revision, EXPIRES_AT),
    })
    provider = ExperienceReservationMock({key: capacity}, account=account(TENANT))
    catalog.readings[TENANT, key, "PRICE"] = read_offer(supplier, TENANT, product.price, now)
    catalog.readings[TENANT, key, "INVENTORY"] = read_inventory(provider, TENANT, product, now, EXPIRES_AT)


@pytest.mark.parametrize("refresh_consent", [True, False])
def test_same_revision_after_restart(pending_booking, monkeypatch, refresh_consent):
    svc, conn, connector, execution, pending = pending_booking
    original = deepcopy(pending)
    if refresh_consent:
        refresh(svc.catalog, ACCEPTED_AT)
    _, _, _, _, task, record = approve(pending_booking, monkeypatch)
    assert record["approved_payload"] == original["display_payload"]
    assert record["payload_hash"] == original["payload_hash"]
    assert record["expires_at"] == original["expires_at"] == EXPIRES_AT
    quote = original["display_payload"]["quote"]
    assert task["request_snapshot"]["quote_hash"] == request_hash(quote)
    before = deepcopy((task, record))
    catalog = service.QuoteCatalog(products=deepcopy(svc.catalog.products))
    worker = service.FulfillmentService(connector, catalog=catalog, worker_connection_factory=lambda: conn)
    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)
    with pytest.raises(WorkPhaseMismatchError, match="unavailable"):
        worker.dispatch_booking(conn, **args)
    execution.claim_new_task_for_dispatch.assert_not_called()
    refresh(catalog, SENT_AT)
    execution.claim_new_task_for_dispatch.return_value = dict(task, status="EXECUTING", lease_fence_token=1)
    with pytest.raises(RuntimeError, match="simulated process crash after connector success"):
        worker.dispatch_booking(conn, **args, simulate_crash_after_external=True)
    connector.create_booking.assert_called_once_with(
        TENANT, task["business_key"], ORIGINAL.session_id, ORIGINAL.party_size, SENT_AT
    )
    assert (task, record) == before
    assert pending == original
    assert execution.record_attempt.call_args.kwargs["request_hash"] == task["request_hash"]


@pytest.mark.parametrize("stage", ["consent", "dispatch"])
@pytest.mark.parametrize("change", [
    "withdrawn", "account", "version", "amount", "capacity", "evidence", "future",
    "older", "expired", "extended", "terms", "missing",
])
def test_refresh_cannot_change_consent(pending_booking, monkeypatch, stage, change):
    svc, conn, connector, execution, pending = pending_booking
    catalog = svc.catalog
    key = ORIGINAL.session_id
    now = ACCEPTED_AT
    if stage == "dispatch":
        refresh(catalog, ACCEPTED_AT)
        _, _, _, _, task, record = approve(pending_booking, monkeypatch)
        before = deepcopy((record, task))
        now = SENT_AT

    refresh(catalog, now, amount=100001 if change == "amount" else 100000,
            capacity=7 if change == "capacity" else 8, revision="v2" if change == "version" else "v1")
    price = catalog.readings[TENANT, key, "PRICE"]
    stock = catalog.readings[TENANT, key, "INVENTORY"]
    if change == "withdrawn":
        price.ref["usage"] = "REVOKED"
    elif change == "account":
        stock.ref["account"]["id"] = price.ref["account"]["id"]
    elif change == "evidence":
        price.data["evidence_refs"] = ["different"]
    elif change == "future":
        stock.ref["observed_at"] = "2026-12-01T00:06:00.000001Z"
    elif change == "older":
        price.ref["observed_at"] = "2026-11-30T23:59:59Z"
    elif change == "expired":
        catalog.readings[TENANT, key, "PRICE"] = replace(price, expires_at=now)
    elif change == "extended":
        catalog.readings[TENANT, key, "INVENTORY"] = replace(stock, expires_at="2026-12-02T00:00:00Z")
    elif change == "terms":
        catalog.products[TENANT, key].terms["observed_at"] = now
    elif change == "missing":
        del catalog.readings[TENANT, key, "PRICE"]

    if stage == "consent":
        with pytest.raises(WorkPhaseMismatchError):
            approve(pending_booking, monkeypatch)
        service.approval_repository.approve_decision.assert_not_called()
        execution.create_execution_task.assert_not_called()
    else:
        with pytest.raises(WorkPhaseMismatchError):
            svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=now)
        assert (record, task) == before
    execution.claim_new_task_for_dispatch.assert_not_called()
    execution.record_attempt.assert_not_called()
    connector.create_booking.assert_not_called()
