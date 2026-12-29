"""只替換 DB 與原系統邊界。走正式決策、授權消耗、首送及查核。"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime
from unittest.mock import Mock

import pytest

from connectors.mocks.channels import PaymentMock
from connectors.mocks.operations import OperationMock, rejected
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.mocks.services import TransportMock
from connectors.types import Pending, SideEffect, Succeeded
from db.repository.outbox_inbox_repository import InboxOutcome
from services.delivery import service as delivery
from services.fulfillment import payment, service
from services.fulfillment.errors import TaskLeaseContendedError, TaskNotFoundError, WorkPhaseMismatchError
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


CONFIRMED = {"condition_id": "booking_confirmed"}
OTHER = {"condition_id": "other", "satisfied": True, "evidence_ref": "other-proof"}
SUPPLY = dict(evidence_type="SUPPLIER_BOOKING_CONFIRMATION", verified_at=NOW)


@pytest.mark.parametrize("conditions", [
    [], [{"condition_id": "other", "satisfied": True}], [CONFIRMED, dict(OTHER, satisfied=False)],
    [CONFIRMED, dict(OTHER, evidence_ref=None)], [CONFIRMED, OTHER],
])
def test_supplier_success_does_not_complete_work_without_booking_condition(monkeypatch, conditions):
    key = ORIGINAL.session_id
    source = ReservationSource("TIMESLOT_SHARED", {key: 2, "gear": 2})
    svc, conn, connector, execution, task = prepare(monkeypatch, source, experience())
    service.work_repository.get_work.return_value["completion_conditions"] = [dict(c) for c in conditions]
    # 同一引用未經查驗，或屬於其他種類，都不是供應證據。
    service.work_repository.list_completion_evidence.return_value = [
        dict(SUPPLY, id="other-proof", verified_at=None),
        dict(SUPPLY, id="other-proof", evidence_type="NOTIFICATION_DELIVERED")]
    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)
    result = svc.dispatch_booking(conn, **args)
    assert result["outcome"] == "SUCCEEDED" and result["task"]["status"] == "DONE"
    assert result["work"]["status"] == "VERIFYING"
    service.work_repository.create_completion_evidence.assert_called_once()
    execution.get_execution_task.side_effect = None
    execution.get_execution_task.return_value = result["task"]
    assert svc.reconcile_booking(conn, **args)["outcome"] == "ALREADY_TERMINAL_NO_OP"
    connector.reserve_quote.assert_called_once()


def test_supplier_success_completes_with_every_condition_verified(monkeypatch):
    source = ReservationSource("TIMESLOT_SHARED", {ORIGINAL.session_id: 2, "gear": 2})
    svc, conn, _, _, task = prepare(monkeypatch, source, experience())
    repo = service.work_repository
    repo.get_work.return_value["completion_conditions"] = [dict(CONFIRMED), dict(OTHER)]
    repo.list_completion_evidence.return_value = [dict(SUPPLY, id="other-proof")]
    result = svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)
    assert result["work"]["status"] == "COMPLETED"
    record = repo.update_work_status.call_args.kwargs["completion_record"]
    assert [ref["id"] for ref in record["evidence_refs"]] == ["confirmation", "other-proof"]


@pytest.mark.parametrize("conditions, completed", [
    ([], False), ([dict(OTHER, evidence_ref="supply")], False),
    ([dict(CONFIRMED, satisfied=False, evidence_ref="supply")], False),
    ([dict(CONFIRMED, satisfied=True)], False),
    ([dict(CONFIRMED, satisfied=True, evidence_ref="supply"), dict(OTHER)], False),
    ([dict(CONFIRMED, satisfied=True, evidence_ref="supply")], True),
])
def test_delivery_checks_booking_condition_before_finishing(monkeypatch, conditions, completed):
    conn, repo = Mock(), Mock()
    monkeypatch.setattr(delivery, "works", repo)
    work = dict(tenant_id=TENANT, id="work", revision=2, work_type="BOOKING", status="VERIFYING",
                completion_contract_version="booking-completion-v1",
                completion_conditions=conditions)
    repo.list_outstanding_obligations.return_value = {}
    repo.list_completion_evidence.return_value = [
        dict(id="supply", verified_at=NOW, evidence_type="SUPPLIER_BOOKING_CONFIRMATION")]
    conn.execute.return_value.fetchall.return_value = [("delivered",)]
    delivery._finish_booking(conn, work, NOW)
    if not completed:
        repo.update_work_status.assert_not_called()
        repo.append_work_event.assert_not_called()
        return
    repo.update_work_status.assert_called_once()
    change = repo.update_work_status.call_args.kwargs
    assert change["new_status"] == "COMPLETED"
    assert change["completion_record"]["evidence_refs"] == [
        dict(tenant_id=TENANT, id="supply"), dict(tenant_id=TENANT, id="delivered")]
    repo.append_work_event.assert_called_once()


@pytest.mark.parametrize("row", [None, {}, {"id": " "}, {"id": None}])
def test_delivery_cannot_apply_a_receipt_without_an_event(monkeypatch, row):
    monkeypatch.setattr(delivery, "_load", Mock())
    monkeypatch.setattr(delivery, "record_inbound_event", Mock(return_value=InboxOutcome("created", row)))
    review = Mock(return_value=dict(receipts={}))
    monkeypatch.setattr(delivery, "review", review)
    source = dict(connector_account_id="00000000-0000-4000-8000-000000000077",
                  environment="MOCK", producer="provider")
    with pytest.raises(RuntimeError, match="inbox receipt"):
        delivery.receive(Mock(), tenant_id=TENANT, work_id="work", notification_id="notice",
            attempt_id="attempt", source_event_id="event", kind="DELIVERED", source=source)
    review.assert_not_called()


@pytest.mark.parametrize("change", [
    None, {"tenant_id": "other"}, {"work_id": "other"}, {"business_key": "other"}, {}])
def test_review_requires_the_same_notification_before_dispatch(monkeypatch, change):
    task = dict(tenant_id=TENANT, id="task", work_id="work", business_key="notification.send:notice")
    fake, dispatch, conn = Mock(), Mock(), Mock()
    conn.execute.return_value.fetchone.return_value = (datetime.fromisoformat(NOW),)
    fake.get_execution_task.return_value = None if change is None else task | change
    monkeypatch.setattr(delivery, "tasks", fake)
    monkeypatch.setattr(delivery, "_load", lambda *_: (task, {}, {}, ("PENDING",)))
    monkeypatch.setattr(delivery, "approval_repository", Mock())
    monkeypatch.setattr(delivery, "replay_notification", Mock())
    monkeypatch.setattr(delivery, "_action", lambda *_: "SEND")
    monkeypatch.setattr(delivery, "_sync", Mock())
    monkeypatch.setattr(delivery, "_reserve", lambda *args: args[1])
    dispatch.authorize.return_value = True
    args = dict(tenant_id=TENANT, work_id="work", notification_id="notice", dispatch=dispatch)
    if change == {}:
        assert delivery.review(conn, **args) == task
        dispatch.authorize.assert_called_once()
    else:
        with pytest.raises(ValueError, match="delivery task unavailable"):
            delivery.review(conn, **args)
        dispatch.authorize.assert_not_called()


@pytest.mark.parametrize("row", [None, (None,), (datetime(2026, 1, 1),)])
def test_missing_or_unzoned_time_is_not_delivery_evidence(row):
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = row
    with pytest.raises(RuntimeError, match="database clock"):
        service._notification_time(conn)


@pytest.mark.parametrize("row", [None, (None,), (datetime(2026, 1, 1),)])
def test_review_without_trusted_time_neither_applies_nor_sends(monkeypatch, row):
    conn, dispatch, sync = Mock(), Mock(), Mock()
    conn.execute.return_value.fetchone.return_value = row
    monkeypatch.setattr(delivery, "approval_repository", Mock())
    monkeypatch.setattr(delivery, "_load", lambda *_: ({}, {}, {}, ("QUEUED",)))
    monkeypatch.setattr(delivery, "replay_notification", Mock())
    monkeypatch.setattr(delivery, "_sync", sync)
    with pytest.raises(RuntimeError, match="database clock"):
        delivery.review(conn, tenant_id=TENANT, work_id="work", notification_id="notice", dispatch=dispatch)
    sync.assert_not_called()
    dispatch.authorize.assert_not_called()


def test_delivered_without_its_inbox_event_creates_no_evidence(monkeypatch):
    conn, repo = Mock(), Mock()
    conn.execute.return_value.fetchone.return_value = None
    monkeypatch.setattr(delivery, "works", repo)
    replay = Mock(state=Mock(status="DELIVERED", receipts={"receipt": ("attempt", "DELIVERED")}))
    with pytest.raises(ValueError, match="delivery receipt unavailable"):
        delivery._sync(conn, {}, {}, ("ACCEPTED",), replay, datetime.fromisoformat(NOW))
    repo.create_completion_evidence.assert_not_called()
    conn.execute.assert_called_once()


def test_missing_work_stops_a_booking_transition(monkeypatch):
    repo = Mock()
    monkeypatch.setattr(service, "work_repository", repo)
    repo.get_work.return_value = None
    task = dict(tenant_id=TENANT, work_id="unavailable")
    with pytest.raises(TaskNotFoundError):
        service.FulfillmentService(None)._paid_without_supply(Mock(), task, NOW)
    repo.update_work_status.assert_not_called()


def test_missing_notification_identity_never_dispatches(monkeypatch):
    args = dict(tenant_id=TENANT, work_id="work", order_id=TENANT, channel="SMS", now=NOW, notifier=Mock())
    svc = service.FulfillmentService(None)
    with pytest.raises(WorkPhaseMismatchError):
        svc.send_notification(**args)
    conn, execution = Mock(), Mock()
    conn.execute.return_value.fetchone.side_effect = [(None,), (args["work_id"],)]
    conn.execute.return_value.fetchall.return_value = [("prior",)]
    execution.get_execution_task.return_value = None
    monkeypatch.setattr(service, "execution_repository", execution)
    with pytest.raises(TaskLeaseContendedError):
        svc.send_notification(conn, **args)
    execution.create_execution_task.assert_not_called()
    execution.acquire_lease.assert_not_called()
    args["notifier"].assert_not_called()


@pytest.mark.parametrize("status, next_action", [("UNKNOWN", "RECONCILE"), ("ACCEPTED", "WAIT"), ("DELIVERED", "NONE")])
def test_missing_send_receipt_keeps_the_reread_status(monkeypatch, status, next_action):
    worker, sender, execution = Mock(), Mock(), Mock()
    worker.execute.return_value.fetchone.return_value = (datetime.fromisoformat(NOW),)
    sender.send.return_value = None
    execution.list_observations_for_attempt.return_value = []
    command = dict(attempt_id="attempt", business_key="notification.send:notice", snapshot={})
    current = dict(status=status, next_action=next_action)
    # 先保留一次派送。回應遺失時，可能已有渠道回呼先寫下受理或送達。
    monkeypatch.setattr(delivery, "review", Mock(side_effect=[command, current, current]))
    monkeypatch.setattr(delivery, "receive", Mock())
    monkeypatch.setattr(service, "execution_repository", execution)
    svc = service.FulfillmentService(None, delivery=sender)
    monkeypatch.setattr(svc, "_worker_transaction", lambda _: nullcontext(worker))
    args = dict(tenant_id=TENANT, work_id="work", notification_id="notice")
    assert svc.send_notification(**args) == svc.send_notification(**args) == current
    sender.send.assert_called_once_with(tenant_id=TENANT, **command)
    delivery.receive.assert_not_called()
    execution.append_observation.assert_called_once_with(
        worker, tenant_id=TENANT, attempt_id="attempt", sequence=1, observed_at=datetime.fromisoformat(NOW).isoformat(),
        transport_result="PARSE_ERROR", outcome="UNKNOWN",
    )


def test_expired_unsent_intent_is_withdrawn(monkeypatch):
    svc, conn, connector, execution, task, _ = fixtures.approve(fixtures.make_pending_booking(monkeypatch), monkeypatch)
    revoke = Mock()
    monkeypatch.setattr(service.approval_repository, "revoke_approval", revoke)
    with pytest.raises(WorkPhaseMismatchError, match="expired"):
        svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=EXPIRES_AT)
    assert execution.update_task_status.call_args.kwargs["new_status"] == "CANCELLED"
    assert revoke.call_args.kwargs["approval_id"] == task["request_snapshot"]["approval_id"]
    connector.create_booking.assert_not_called()


def test_notification_without_reference_cannot_fall_back_to_legacy_delivery():
    adapter = Mock()
    with pytest.raises(WorkPhaseMismatchError, match="formal notification required"):
        service.FulfillmentService(None, delivery=adapter).send_notification(tenant_id=TENANT, work_id="work")
    adapter.send.assert_not_called()


def test_existing_notification_missing_task_requires_reconciliation(monkeypatch):
    from uuid import uuid4

    conn = Mock()
    conn.execute.return_value.fetchone.return_value = ("work",)
    conn.execute.return_value.fetchall.return_value = [("task",)]
    monkeypatch.setattr(service.execution_repository, "get_execution_task", Mock(return_value=None))
    create = Mock()
    monkeypatch.setattr(service.execution_repository, "create_execution_task", create)
    with pytest.raises(service.TaskLeaseContendedError, match="notification identity requires reconciliation"):
        service._notification_task(conn, TENANT, "work", str(uuid4()), "WEB")
    create.assert_not_called()
