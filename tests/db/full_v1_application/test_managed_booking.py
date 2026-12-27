"""正式資料表與 RLS，登入、旅客資料及外部 provider 均為合成。"""
from dataclasses import replace

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock

from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.services import Offer, SupplierMock
from db.repository import case_repository, db, full_v1, work_repository
from services.agency.package import Requirement
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.offers import BookingRoute
from services.application.threads import ThreadRuntime, create_application
from services.execution.travel_tools import QuoteRequest
from services.fulfillment.quote_availability import Product, QuoteCatalog, Source
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_traveler_work_pg import grant_for_work
from tests.db.full_v1_authorization.test_identity_link_reader import (
    END, START, _binding, _grant, _room, ref, uid,
)
from tests.db.full_v1_organization.test_lifecycle import install, stores


def setup_case(conn, location, *, case, amount, currency):
    tenant, intake, thread, customer, product = location["store"], uid(), uid(), uid(), uid()
    principal = dict(actor_kind="CUSTOMER", actor_id=customer)
    work_repository.create_work(conn, tenant_id=tenant, work_id=intake, case_id=case,
        work_type="BOOKING", objective="受管詢價", completion_contract_version="v1",
        completion_conditions=[], principal=principal)
    session, conversation = _room(conn, dict(location, case=case), thread=thread)
    link = _grant(conn, dict(location, case=case, order=intake), session=session, conversation=conversation,
                  subject=customer)
    scope = dict(_binding(link, session=session, thread=thread), work=ref(tenant, intake))
    guest = AuthenticatedContext(tenant, principal, "TRAVELER", frozenset({"traveler:booking:confirm"}),
                                 session_id=session)
    account = MockAccount(tenant, location["account"], START, environment="test")
    price = Source(location["source"], account.account_id, "rate:" + product)
    stock = Source(location["source"], account.account_id, product)
    item = Product("experience", price, stock, currency, "iso4217-" + currency, {"shared": []})
    supplier = SupplierMock(account, {price.external_ref: Offer(amount, currency, "v2", END)})
    inventory = ExperienceReservationMock({product: 4}, account=account)
    request = QuoteRequest(product, 2, END, END, QuoteCatalog(products={(tenant, product): item}), supplier, inventory)
    detail = Requirement(product, "門市", "當地業者", "門市", "接待", "值班員", END, END, "UTC",
                         "行程", "交通", "依票面", "重查銜接", "核對費用")
    return intake, guest, link, BookingRoute(inventory, request, detail, scope, "CHANNEL_CUSTOMER")


def post(app, path, token, action, key, card):
    payload = {k: card[k] for k in ("id", "revision", "payload_hash")}
    return _call(app, path + action, token, method="POST",
                 body=dict(payload, option="accept" if action == "confirm" else "approve"),
                 headers={"HTTP_IDEMPOTENCY_KEY": key, "HTTP_X_APPROVAL_NONCE": card["nonce"]})


@pytest.mark.parametrize("revoke", [False, True])
def test_managed_booking_uses_live_case_and_order_grant_without_crossing_stores(
        conn, stores, app_database_url, revoke):
    manager, location, other, _ = stores
    tenant, actor = location["store"], manager.actor
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        second = uid()
        case_repository.create_case(conn, tenant_id=tenant, case_id=second, case_type="BOOKING", demand_revision=1,
                                    current_owner=dict(actor_kind="EMPLOYEE", actor_id=actor),
                                    next_step={"summary": "另一個案件"})
        cases = [setup_case(conn, location, case=location["case"], amount=4201, currency="EUR"),
                 setup_case(conn, location, case=second, amount=213, currency="GBP")]
    merchant = AuthenticatedContext(tenant, dict(actor_kind="EMPLOYEE", actor_id=actor), "MERCHANT_USER",
                                    frozenset({"workbench:read", "workbench:write"}), session_id=uid())
    sessions = StaticSessionResolver(dict(merchant=merchant, south=replace(merchant, tenant_id=other["store"]),
                                          first=cases[0][1], second=cases[1][1]))
    routes = {intake: route for intake, _, _, route in cases}
    bindings = {}
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    threads = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK")
    app = create_application(
        sessions=sessions, repository=repo, threads=threads,
        environment="MOCK", connector=OtaDelayedPublicationMock(),
        booking_source=lambda conn, tenant, work, product: routes.get(work),
        traveler_binding=lambda conn, context, work, *, purpose: bindings.get(work) if purpose == "BOOK" else None)
    service = app._booking
    paths = []
    for token, (intake, guest, link, route) in zip(("first", "second"), cases):
        request = dict(method="POST", body=dict(requirements=route.request.product_id, party_size=2),
                       headers={"HTTP_IDEMPOTENCY_KEY": token})
        url = f"/v1/journeys/{intake}/book"
        assert _call(app, url, "south", **request)[0] == 404
        status, order = _call(app, url, "merchant", **request)
        assert status == 200, order
        assert _call(app, url, "merchant", **request) == (status, order)
        work, order_id = order["work_id"], order["order_id"]
        routes[work] = route
        paths.append(f"/v1/bookings/{work}/")
        # 原入口 Work 的授權不能確認後來產生的訂單。
        bindings[work] = route.binding
        assert _call(app, paths[-1] + "challenge", token, method="POST", body={})[0] == 403
        with repo.short_tx(tenant) as tx:
            bindings[work] = grant_for_work(tx, link, route.binding, work=work, resource=order_id, purpose="BOOK")
            assert bindings[work]["work_revision"] == 2
            assert tx.execute("""SELECT o.case_id::text,o.total_currency,o.total_amount_minor_units,
                a.source_channel,a.source_customer_ref FROM order_record o JOIN order_attribution a
                ON (o.tenant_id,o.id)=(a.tenant_id,a.order_id) WHERE o.tenant_id=%s AND o.id=%s""",
                (tenant, order_id)).fetchone() == (
                    route.binding["case"]["id"], "EUR" if token == "first" else "GBP",
                    "8402" if token == "first" else "426", "WEB", guest.actor["actor_id"])
        assert _call(app, paths[-1] + "challenge", "second" if token == "first" else "first",
                     method="POST", body={})[0] == 404
        status, card = _call(app, paths[-1] + "challenge", token, method="POST", body={})
        assert status == 200, card
        status, confirmed = post(app, paths[-1], token, "confirm", "confirm-" + token, card)
        assert status == 200 and confirmed["status"] == "WAITING_DECISION"
    status, listed = _call(app, "/v1/decisions", "merchant")
    assert status == 200 and {item["id"] for item in listed["items"]} == set(bindings)
    assert _call(app, "/v1/decisions", "south")[1]["items"] == []
    status, card = _call(app, paths[0] + "challenge", "merchant", method="POST", body={})
    assert status == 200 and card["amount"] == "8402"
    if revoke:
        with repo.short_tx(tenant) as tx:
            full_v1.append_identity(tx, dict(cases[0][2]["identity"], revision=2, status="REVOKED",
                                             revocation=ref(tenant, uid())), case_id=location["case"])
        assert post(app, paths[0], "merchant", "approve", "approve", card)[0] == 403
        assert app.run_worker("Bearer merchant", "booking") == 0
    else:
        status, result = post(app, paths[0], "merchant", "approve", "approve", card)
        assert status == 200, result
        assert post(app, paths[0], "merchant", "approve", "approve", card) == (status, result)
        assert app.run_worker("Bearer merchant", "booking") == 1
        assert app.run_worker("Bearer merchant", "booking") == 0
        with repo.short_tx(tenant) as tx:
            assert tx.execute("""SELECT t.status,e.environment,e.source_account FROM execution_task t
                JOIN completion_evidence e ON (e.tenant_id,e.task_id)=(t.tenant_id,t.id)
                WHERE t.tenant_id=%s AND t.id=%s AND e.evidence_type='SUPPLIER_BOOKING_CONFIRMATION'""",
                (tenant, result["task_id"])).fetchone() == ("DONE", "MOCK", location["account"])
