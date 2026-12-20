"""只替換 DB 與原系統邊界。走正式決策、授權消耗、首送及查核。"""
from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest

from connectors.mocks.channels import PaymentMock
from connectors.mocks.operations import OperationMock, rejected
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.mocks.services import TransportMock
from connectors.types import Pending, SideEffect, Succeeded
from services.fulfillment import payment, service
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.quote_availability import Reading, source_ref
from tests.full_v1.booking import test_quote_revision as fixtures
from tests.full_v1.booking.quote_revision_cases import EXPIRES_AT, ORIGINAL, SENT_AT
from tests.full_v1.booking.test_quote_availability import NOW, STOCK, TENANT, account, catalog_for, experience
from tests.full_v1.booking.test_shared_resource_dispatch import completion_storage


class ReservationSource(OperationMock):
    """合成原系統。整筆同時保留，票券只保留使用權，不做核銷。"""
    def __init__(self, model, resources):
        super().__init__(account(TENANT), model, {"booking.create": ("quote",)},
                         {"booking.lookup": ("external_reference",)})
        self.left = resources

    def reserve_quote(self, tenant, key, quote, now):
        def apply(ref):
            terms = quote["terms"]
            ids = terms.get("items", [quote["inventory_source"]["external_ref"], *terms.get("shared", [])])
            if any(self.left[i] < quote["party_size"] for i in ids):
                return rejected("INSUFFICIENT_CAPACITY", ref, now)
            for i in ids:
                self.left[i] -= quote["party_size"]
            if quote["kind"] == "travel_service":
                return Pending(ref, key, "WAITING_SUPPLIER", (ref,), now)
            return Succeeded(ref, quote, (ref,), now)

        return self._dispatch(tenant, "booking.create", key, quote, now, apply, False)

    def lookup_booking(self, tenant, key):
        self.ensure_capability("booking.lookup", SideEffect.READ)
        return self.lookup(tenant, "booking.create", key)


def prepare(monkeypatch, source, catalog):
    monkeypatch.setattr(fixtures, "ExperienceReservationMock", lambda *a, **kw: source)
    monkeypatch.setattr(fixtures, "catalog_for", lambda *a: catalog)
    booking = fixtures.approve(fixtures.make_pending_booking(monkeypatch), monkeypatch)
    svc, conn, connector, execution, task, _ = booking
    assert task["authorization_use_id"]
    completion_storage(execution, task)
    running = dict(task, status="EXECUTING", lease_fence_token=1)
    execution.claim_new_task_for_dispatch.return_value = running
    execution.get_execution_task.side_effect = [task, running]
    return svc, conn, connector, execution, task


@pytest.mark.parametrize("kind", ["seats", "vehicles", "lodging", "ticket", "travel_service", "experience"])
def test_original_dispatch(monkeypatch, kind):
    key = ORIGINAL.session_id
    if kind == "lodging":
        start, end = date(2027, 1, 10), date(2027, 1, 12)
        source = PmsNightlyMock({(key, start): 1, (key, date(2027, 1, 11)): 1}, account=account(TENANT))
        catalog = catalog_for(TENANT, source, key, kind=kind, terms=dict(
            check_in=str(start), check_out=str(end), rooms=1, guests_per_room=2))
    elif kind in ("seats", "vehicles"):
        source = TransportMock(account(TENANT), {key: 2}, {key: 1})
        catalog = catalog_for(TENANT, source, key, kind="transport",
                              terms=dict(kind=kind, vehicles=1, passengers_per_vehicle=3))
    else:
        catalog = experience()
        if kind == "experience":
            source = ReservationSource("TIMESLOT_SHARED", {key: 2, "gear": 2})
        else:
            if kind == "ticket":
                source = ReservationSource("TICKET_RESERVATION", {key: 2})
                data = dict(venue="park", remaining=2, expires_at=EXPIRES_AT)
                terms = {"venue": "park"}
            else:
                source = ReservationSource("SUPPLIER_CONFIRMATION", {"guide": 2, "transfer": 2})
                terms = {"items": list(source.left)}
                data = {i: dict(status="CONFIRMED", remaining=2, expires_at=EXPIRES_AT, revision="r1")
                        for i in source.left}
            catalog.products[TENANT, key] = replace(catalog.products[TENANT, key], kind=kind, terms=terms)
            catalog.readings[TENANT, key, "INVENTORY"] = Reading(
                source_ref(TENANT, STOCK, "INVENTORY", NOW, service._hash_snapshot(data)), EXPIRES_AT, data)
    svc, conn, connector, execution, task = prepare(monkeypatch, source, catalog)
    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)
    result = svc.dispatch_booking(conn, **args)
    if kind == "travel_service":
        assert result["outcome"] == "PENDING" and result["task"]["status"] == "WAITING"
        service.work_repository.create_completion_evidence.assert_not_called()
        external = source.account.reference("booking.create", task["business_key"])
        source._source["booking.create", task["business_key"]] = Succeeded(external, {}, ("verified",), SENT_AT)
        leased = dict(result["task"], lease_fence_token=2)
        execution.acquire_lease.return_value = leased
        execution.get_execution_task.side_effect = [result["task"], leased]
        result = service.FulfillmentService(connector, worker_connection_factory=lambda: conn).reconcile_booking(
            conn, **args)
    assert result["outcome"] == "SUCCEEDED"
    saved = service.fulfillment_repository.update_order_supplier_booking.call_args.kwargs
    assert saved["connector_account_id"] == STOCK.account_id and saved["external_ref"]
    if kind == "lodging":
        assert list(source.query_availability(key, start, end).values()) == [0, 0]
    elif kind in ("seats", "vehicles"):
        assert source.availability(TENANT, key)[kind] == 0
    else:
        assert set(source.left.values()) == {0}
        connector.reserve_quote.assert_called_once()
    assert isinstance(service.booking_provider.lookup(connector, TENANT, task), Succeeded)


def route(account_id):
    return dict(account_id=account_id, environment="sandbox", route="original",
                link_ref="payment-link://approved/checkout")


@pytest.mark.parametrize("fault", ["order_id", "amount_minor", "currency", "route", "account", "tenant", "valid"])
def test_return_is_lookup_only(fault):
    psp = PaymentMock(account(TENANT))
    snapshot = dict(order_id="order", total_amount_minor_units="300", currency="TWD",
                    quote={"terms": {"payment": route(STOCK.account_id)}})
    assert payment.observe(psp, TENANT, snapshot) == ("UNKNOWN", None)
    request = payment.handoff(snapshot)
    key = request.pop("business_key")
    request.pop("link_ref")
    if fault in request:
        request[fault] = 301 if fault == "amount_minor" else "another"
    psp.capture(TENANT, key, **request, now=NOW, lost=True)
    psp.capture = Mock(side_effect=AssertionError("duplicate charge"))
    if fault in ("account", "tenant"):
        psp.lookup = Mock()
        with pytest.raises(WorkPhaseMismatchError):
            payment.observe(psp, "other" if fault == "tenant" else TENANT,
                            snapshot if fault == "tenant" else dict(snapshot, quote={"terms": {"payment": route("other")}}))
        psp.lookup.assert_not_called()
    else:
        for _ in range(2):
            assert payment.observe(psp, TENANT, snapshot)[0] == ("CAPTURED" if fault == "valid" else "UNKNOWN")
    psp.capture.assert_not_called()


def test_supplier_read_failure_removes_old_offer():
    from connectors.mocks.services import Offer, SupplierMock
    from services.fulfillment.quote_availability import Unavailable

    catalog = experience()
    key = ORIGINAL.session_id
    product = catalog.products[TENANT, key]
    catalog.products[TENANT, key] = replace(product, kind="travel_service", terms=dict(items=["guide"]))
    prices = SupplierMock(replace(account(TENANT), account_id=product.price.account_id), {
        product.price.external_ref: Offer(150, "TWD", "new", EXPIRES_AT)})
    inventory = Mock(account=account(TENANT))
    data = {"guide": dict(remaining=2, revision="v3", expires_at=EXPIRES_AT, status="CONFIRMED")}
    inventory.read_confirmations.return_value = Succeeded(key, data, ("guide",), NOW, "bundle-v4")
    catalog.refresh(TENANT, key, prices, inventory, NOW, EXPIRES_AT)
    quote = catalog.quote(TENANT, key, 2, NOW, EXPIRES_AT)
    assert quote["total_amount_minor_units"] == "300"
    assert quote["inventory_source"]["source_revision"] == "bundle-v4"
    inventory.read_confirmations.side_effect = TimeoutError
    with pytest.raises(Unavailable):
        catalog.refresh(TENANT, key, prices, inventory, SENT_AT, EXPIRES_AT)
    with pytest.raises(Unavailable):
        catalog.quote(TENANT, key, 2, SENT_AT, EXPIRES_AT)


def test_shared_conflict_cannot_partially_reserve(monkeypatch):
    key = ORIGINAL.session_id
    source = ReservationSource("TIMESLOT_SHARED", {key: 2, "gear": 0})
    svc, conn, connector, execution, task = prepare(monkeypatch, source, experience())
    result = svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)
    assert result["outcome"] == "FAILED" and source.left[key] == 2
    connector.reserve_quote.assert_called_once()
    service.work_repository.create_completion_evidence.assert_not_called()


def test_expired_unsent_intent_is_withdrawn(monkeypatch):
    svc, conn, connector, execution, task, _ = fixtures.approve(fixtures.make_pending_booking(monkeypatch), monkeypatch)
    revoke = Mock()
    monkeypatch.setattr(service.approval_repository, "revoke_approval", revoke)
    with pytest.raises(WorkPhaseMismatchError, match="expired"):
        svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=EXPIRES_AT)
    assert execution.update_task_status.call_args.kwargs["new_status"] == "CANCELLED"
    assert revoke.call_args.kwargs["approval_id"] == task["request_snapshot"]["approval_id"]
    connector.create_booking.assert_not_called()
