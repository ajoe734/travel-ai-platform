"""正式資料表與 RLS，登入、旅客資料及外部 provider 均為合成。"""
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from connectors.mocks.channels import PaymentMock
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock

from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.services import Offer, SupplierMock
from connectors.types import Succeeded
from db.repository import approval_repository, case_repository, db, execution_repository, full_v1, work_repository
from services.agency.package import Requirement
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.offers import BookingRoute
from services.application.threads import ThreadRuntime, create_application
from services.authorization.errors import AuthorizationError
from services.execution.travel_tools import QuoteRequest
from services.fulfillment.quote_availability import Product, QuoteCatalog, Source
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_traveler_work_pg import grant_for_work
from tests.db.full_v1_authorization.test_identity_link_reader import (
    END, START, _binding, _grant, _room, ref, uid,
)
from tests.db.full_v1_organization.test_lifecycle import install, stores
from tests.full_v1.booking.test_original_system import route as payment_route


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


def _prepare_approved_pair(conn, manager, location, app_database_url, *, payment_provider=None, payment_account_id=None):
    tenant, actor = location["store"], manager.actor
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        second = uid()
        case_repository.create_case(
            conn, tenant_id=tenant, case_id=second, case_type="BOOKING", demand_revision=1,
            current_owner=dict(actor_kind="EMPLOYEE", actor_id=actor),
            next_step={"summary": "同店第二案"},
        )
        raw_cases = [
            (setup_case(conn, location, case=location["case"], amount=4201, currency="EUR"), 8402, "EUR"),
            (setup_case(conn, location, case=second, amount=213, currency="GBP"), 426, "GBP"),
        ]
    cases = []
    for (intake, guest, link, route), amount, currency in raw_cases:
        if payment_provider is not None:
            product = route.request.product_id
            terms = dict(payment_route(payment_account_id), environment="test")
            route.request.catalog.products[tenant, product].terms["payment"] = terms
            route = replace(route, payment_provider=payment_provider)
        cases.append((intake, guest, link, route, amount, currency))
    merchant = AuthenticatedContext(
        tenant, dict(actor_kind="EMPLOYEE", actor_id=actor), "MERCHANT_USER",
        frozenset({"workbench:read", "workbench:write"}), session_id=uid(),
    )
    sessions = StaticSessionResolver({
        "merchant": merchant,
        "first": cases[0][1],
        "second": cases[1][1],
    })
    routes = {item[0]: item[3] for item in cases}
    bindings = {}
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    threads = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK")
    app = create_application(
        sessions=sessions, repository=repo, threads=threads,
        environment="MOCK", connector=OtaDelayedPublicationMock(),
        booking_source=lambda _c, _t, work, _p: routes.get(work),
        traveler_binding=lambda _c, _ctx, work, *, purpose: bindings.get(work) if purpose == "BOOK" else None,
    )
    records = []
    for token, (intake, _guest, link, route, amount, currency) in zip(("first", "second"), cases):
        status, order = _call(
            app, f"/v1/journeys/{intake}/book", "merchant", method="POST",
            body=dict(requirements=route.request.product_id, party_size=2),
            headers={"HTTP_IDEMPOTENCY_KEY": "book-" + token},
        )
        assert status == 200, order
        work, order_id = order["work_id"], order["order_id"]
        routes[work] = route
        with repo.short_tx(tenant) as tx:
            bindings[work] = grant_for_work(tx, link, route.binding, work=work, resource=order_id, purpose="BOOK")
        path = f"/v1/bookings/{work}/"
        status, card = _call(app, path + "challenge", token, method="POST", body={})
        assert status == 200, card
        status, confirmed = post(app, path, token, "confirm", "confirm-" + token, card)
        assert status == 200 and confirmed["status"] == "WAITING_DECISION"
        status, mcard = _call(app, path + "challenge", "merchant", method="POST", body={})
        assert status == 200 and mcard["amount"] == str(amount)
        status, approved = post(app, path, "merchant", "approve", "approve-" + token, mcard)
        assert status == 200, approved
        records.append(dict(
            token=token, work_id=work, order_id=order_id, task_id=approved["task_id"],
            route=route, link=link, amount=amount, currency=currency, path=path,
        ))
    return tenant, merchant, repo, app, bindings, records


def test_managed_booking_dispatch_isolates_revoked_merchant_approval(
        conn, stores, app_database_url, monkeypatch):
    manager, location, _, _ = stores
    tenant, merchant, repo, app, _, records = _prepare_approved_pair(conn, manager, location, app_database_url)
    bad, good = sorted(records, key=lambda r: r["task_id"])
    assert bad["task_id"] < good["task_id"]

    with repo.short_tx(tenant) as tx:
        merchant_approval_id, approved_at = tx.execute("""
            SELECT a.id::text, a.approved_at
            FROM approval_record a
            JOIN decision_request d ON (d.tenant_id, d.id) = (a.tenant_id, a.decision_id)
            WHERE a.tenant_id = %s AND d.work_id = %s AND d.decision_type = 'BOOKING_APPROVAL'
        """, (tenant, bad["work_id"])).fetchone()
        approval_repository.revoke_approval(
            tx, tenant_id=tenant, revocation_id=uid(), approval_id=merchant_approval_id,
            revoked_by=merchant.actor, reason="撤回商家訂位批准", effective_at=approved_at.isoformat(),
        )

    bad_create = Mock(wraps=bad["route"].connector.create_booking)
    good_create = Mock(wraps=good["route"].connector.create_booking)
    monkeypatch.setattr(bad["route"].connector, "create_booking", bad_create)
    monkeypatch.setattr(good["route"].connector, "create_booking", good_create)

    for _ in range(2):
        with pytest.raises(AuthorizationError):
            app.run_worker("Bearer merchant", "booking")
    assert bad_create.call_count == 0
    assert good_create.call_count == 1

    with repo.short_tx(tenant) as tx:
        assert tx.execute("""SELECT t.status,e.environment,e.source_account FROM execution_task t
            JOIN completion_evidence e ON (e.tenant_id,e.task_id)=(t.tenant_id,t.id)
            WHERE t.tenant_id=%s AND t.id=%s AND e.evidence_type='SUPPLIER_BOOKING_CONFIRMATION'""",
            (tenant, good["task_id"])).fetchone() == ("DONE", "MOCK", location["account"])
        bad_task = execution_repository.get_execution_task(tx, tenant_id=tenant, task_id=bad["task_id"])
        assert bad_task["status"] == "NEW" and bad_task["lease_holder"] is None
        assert execution_repository.next_attempt_no(tx, tenant_id=tenant, task_id=bad["task_id"]) == 1


def test_managed_payment_lookup_isolates_external_tx_already_attributed(
        conn, stores, app_database_url):
    manager, location, _, _ = stores
    tenant, actor = location["store"], manager.actor
    payment_account_id = uid()
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'PAYMENT')", (tenant, payment_account_id, uid()))
    provider = PaymentMock(MockAccount(tenant, payment_account_id, START, environment="test"))
    tenant, _, repo, app, bindings, records = _prepare_approved_pair(
        conn, manager, location, app_database_url,
        payment_provider=provider, payment_account_id=payment_account_id,
    )
    assert app.run_worker("Bearer merchant", "booking") == 2

    for rec in records:
        with repo.short_tx(tenant) as tx:
            bindings[rec["work_id"]] = grant_for_work(
                tx, rec["link"], rec["route"].binding,
                work=rec["work_id"], resource=rec["order_id"], purpose="BOOK",
            )
        status, handoff = _call(app, rec["path"] + "payment-handoff", rec["token"], method="POST", body={})
        assert status == 200, handoff

    bad, good = sorted(records, key=lambda r: r["work_id"])
    assert bad["work_id"] < good["work_id"]
    now = datetime.now(timezone.utc).isoformat()
    cap_bad = provider.capture(
        tenant, "payment.capture:" + bad["order_id"], bad["order_id"],
        bad["amount"], bad["currency"], "original", now,
    )
    cap_good = provider.capture(
        tenant, "payment.capture:" + good["order_id"], good["order_id"],
        good["amount"], good["currency"], "original", now,
    )
    assert isinstance(cap_bad, Succeeded) and isinstance(cap_good, Succeeded)

    with repo.short_tx(tenant) as tx:
        tx.execute(
            """INSERT INTO payment (tenant_id,id,order_id,collector_account,environment,currency,
               currency_scale_ref,captured_amount_minor_units,external_transaction_id)
               VALUES (%s,%s,%s,%s,'MOCK',%s,%s,%s,%s)""",
            (tenant, uid(), location["order"], payment_account_id, bad["currency"],
             "iso4217-" + bad["currency"], bad["amount"], cap_bad.external_reference),
        )

    for _ in range(2):
        with pytest.raises(ValueError, match="payment already attributed"):
            app.run_worker("Bearer merchant", "payment-lookup")

    with repo.short_tx(tenant) as tx:
        assert tx.execute(
            "SELECT payment_status,payment_external_transaction_id,supplier_booking_status "
            "FROM order_record WHERE tenant_id=%s AND id=%s",
            (tenant, good["order_id"]),
        ).fetchone() == ("CAPTURED", cap_good.external_reference, "CONFIRMED")
        assert tx.execute(
            "SELECT count(*) FROM payment WHERE tenant_id=%s AND order_id=%s",
            (tenant, good["order_id"]),
        ).fetchone() == (1,)
        assert tx.execute(
            "SELECT count(*) FROM completion_evidence WHERE tenant_id=%s AND work_id=%s AND evidence_type='PAYMENT_CAPTURE'",
            (tenant, good["work_id"]),
        ).fetchone() == (1,)
        assert tx.execute(
            "SELECT status FROM work WHERE tenant_id=%s AND id=%s",
            (tenant, good["work_id"]),
        ).fetchone() == ("COMPLETED",)
        assert tx.execute(
            "SELECT payment_status,payment_external_transaction_id FROM order_record WHERE tenant_id=%s AND id=%s",
            (tenant, bad["order_id"]),
        ).fetchone() == ("NOT_REQUESTED", None)
        assert tx.execute(
            "SELECT count(*) FROM payment WHERE tenant_id=%s AND order_id=%s",
            (tenant, bad["order_id"]),
        ).fetchone() == (0,)
        assert tx.execute(
            "SELECT status FROM work WHERE tenant_id=%s AND id=%s",
            (tenant, bad["work_id"]),
        ).fetchone() == ("VERIFYING",)
