"""從受管詢價到原路退款。重啟只重建應用，資料庫、身分目錄與外部模擬帳本持續存在。"""
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial

from connectors.mocks.channels import PaymentMock
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Succeeded, Unknown
from db.repository import db, execution_repository, full_v1
from services.aftercare.service import delivery_receipt
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.refunds import RefundRoute
from services.application.threads import ThreadRuntime, create_application
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_aftercare.test_application import Source
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_managed_booking import post, setup_case
from tests.db.full_v1_application.test_managed_refund_http import accept_full_refund
from tests.db.full_v1_application.test_traveler_work_pg import grant_for_work
from tests.db.full_v1_organization.test_lifecycle import install, stores  # noqa: F401
from tests.db.full_v1_schema.test_thread import uid
from tests.full_v1.booking.test_original_system import route as payment_route


class OriginalCollector(Source):
    """售後用同一個 PaymentMock 的實際收款紀錄。首次退款在入帳後遺失回應。"""
    def reply(self, cmd, method):
        plan, key = cmd["plan"], cmd["key"]
        order, amount = plan["order"], plan["source"]["amount"]
        tenant, transaction = order["tenant_id"], order["payment"]["transaction"]
        self.calls.append((method, key))
        if method == "submit":
            result = self.provider.refund(tenant, key, order["order_id"], transaction, amount,
                                          datetime.now(timezone.utc).isoformat(), lost=True)
            assert isinstance(result, Unknown)
            raise TimeoutError
        receipt = self.provider.lookup(tenant, "refund.create", key)
        assert isinstance(receipt, Succeeded)
        assert receipt.data == dict(order_id=order["order_id"], payment_id=transaction,
                                    amount_minor=amount, currency=order["currency"], route="original")
        return dict(payment=order["payment"], connector=self.connector, amount=str(receipt.data["amount_minor"]),
                    currency=receipt.data["currency"], scale=order["scale"], state=receipt.status, key=key,
                    hash=cmd["hash"], evidence=receipt.evidence_refs[0], provider_id=receipt.external_reference,
                    revision="1", verified=True, occurred_at=receipt.observed_at)


def dispatch_after_lost_response(rebuild, merchant, connector, task_id, monkeypatch):
    tenant, calls = merchant.tenant_id, []
    submit, lookup = connector.create_booking, connector.lookup_booking

    def lost(scope, key, *args):
        calls.append(("submit", key))
        assert isinstance(submit(scope, key, *args), Succeeded)
        raise TimeoutError

    def check(scope, key):
        calls.append(("lookup", key))
        return lookup(scope, key)

    monkeypatch.setattr(connector, "create_booking", lost)
    monkeypatch.setattr(connector, "lookup_booking", check)
    app = rebuild()
    assert app.run_worker("Bearer merchant", "booking") == 1
    with app._booking.repository.short_tx(tenant) as tx:
        task = execution_repository.get_execution_task(tx, tenant_id=tenant, task_id=task_id)
        assert task["status"] == "UNKNOWN" and task["next_run_at"]
        # 僅推進待查時刻，保留原狀態、操作鍵及版本條件，讓新 worker 立即接續。
        execution_repository.update_task_status(tx, tenant_id=tenant, task_id=task_id,
            expected_revision=task["revision"], new_status="UNKNOWN", next_run_at=None)
    assert rebuild().run_worker("Bearer merchant", "booking") == 1
    assert rebuild().run_worker("Bearer merchant", "booking") == 0
    assert calls == [("submit", task["business_key"]), ("lookup", task["business_key"])]


def test_managed_journey_restarts_and_refunds_only_the_captured_order(conn, stores, app_database_url, monkeypatch):
    manager, north, south, _ = stores
    tenant, actor, amount = north["store"], manager.actor, 8402
    source = OriginalCollector(actor, conn)
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        intake, guest, link, route = setup_case(conn, north, case=north["case"], amount=4201, currency="EUR")
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'PAYMENT')", (tenant, source.connector, uid()))
    source.subject = guest.actor
    source.provider = PaymentMock(replace(route.connector.account, account_id=source.connector))
    source.changes.update(account=source.connector, amount=amount, available_balance=amount, budget_limit=amount,
                          ticket=dict(state="UNUSED", issuer_evidence="original", allowed=["REFUND"], refundable=amount))
    product = route.request.product_id
    terms = dict(payment_route(source.connector), environment="test")
    route.request.catalog.products[tenant, product].terms["payment"] = terms
    route = replace(route, payment_provider=source.provider)
    merchant = AuthenticatedContext(tenant, dict(actor_kind="EMPLOYEE", actor_id=actor), "MERCHANT_USER",
                                    frozenset({"workbench:read", "workbench:write"}), session_id=uid())
    guest = replace(guest, capabilities=guest.capabilities | {"traveler:work:read", "traveler:refund:confirm"})
    sessions = StaticSessionResolver({
        "merchant": merchant, "foreign": replace(merchant, tenant_id=south["store"]), "traveler": guest,
        "other": replace(guest, actor=dict(guest.actor, actor_id=uid())), "wrong-session": replace(guest, session_id=uid())})
    bindings, refunds, works = {}, {}, {intake}
    connect = partial(db.connect, app_database_url)

    def rebuild():
        repo = PostgresWorkbenchRepository(connect, actor_id=actor)
        threads = ThreadRuntime(connect, lambda _, ctx, wid, action: ctx.tenant_id == tenant and wid in works, "MOCK")
        return create_application(
            sessions=sessions, repository=repo, threads=threads, environment="MOCK", connector=OtaDelayedPublicationMock(),
            booking_source=lambda _, store, wid, pid: route if (store, pid) == (tenant, product) and wid in works else None,
            refund_source=lambda _, store, wid, oid, pid: refunds.get((store, wid, oid, pid)),
            traveler_binding=lambda _, ctx, wid, *, purpose: bindings.get((wid, purpose)))

    app = rebuild()
    request = dict(method="POST", body=dict(requirements=product, party_size=2), headers={"HTTP_IDEMPOTENCY_KEY": uid()})
    journey = f"/v1/journeys/{intake}/"
    status, quote = _call(app, journey + "inquire", "merchant", **request)
    assert status == 200 and quote["status"] == "QUOTED"
    offer = quote["items"][product]["line"]["offer"]
    assert (offer["total_amount_minor_units"], offer["currency"]) == (str(amount), "EUR")
    assert _call(app, journey + "book", "foreign", **request)[0] == 403
    status, order = _call(app, journey + "book", "merchant", **request)
    assert status == 200 and _call(rebuild(), journey + "book", "merchant", **request) == (status, order)
    work, order_id = order["work_id"], order["order_id"]
    assert work != intake and order_id != north["order"]
    works.add(work)
    booking = f"/v1/bookings/{work}/"
    traveler = "/v1/traveler/works/" + work

    def grant(wid, purpose):
        with app._booking.repository.short_tx(tenant) as tx:
            bindings[wid, purpose] = grant_for_work(tx, link, route.binding, work=wid, resource=order_id, purpose=purpose)

    grant(work, "BOOK")
    assert _call(app, traveler, "traveler")[0] == 403
    status, card = _call(app, booking + "challenge", "traveler", method="POST", body={})
    assert status == 200 and card["quote"]["payment_route"] == "original"
    assert post(app, booking, "traveler", "confirm", uid(), card)[0] == 200
    status, pending = _call(rebuild(), "/v1/decisions", "merchant")
    assert status == 200 and [entry["id"] for entry in pending["items"]] == [work]
    status, card = _call(app, booking + "challenge", "merchant", method="POST", body={})
    assert status == 200 and card["amount"] == str(amount)
    status, result = post(app, booking, "merchant", "approve", uid(), card)
    assert status == 200
    dispatch_after_lost_response(rebuild, merchant, route.connector, result["task_id"], monkeypatch)
    grant(work, "BOOK")
    handoff = booking + "payment-handoff"
    assert _call(app, handoff, "wrong-session", method="POST", body={})[0] == 403
    status, link_info = _call(rebuild(), handoff, "traveler", method="POST", body={})
    assert status == 200 and link_info == dict(order_id=order_id, link_ref=terms["link_ref"], route="original",
                                               amount_minor=amount, currency="EUR")
    status, checked = _call(app, booking + "payment-return", "traveler", method="POST", body={})
    assert status == 200 and checked["order_id"] == order_id and checked["payment_status"] == "UNKNOWN"
    assert isinstance(source.provider.capture(tenant, "payment.capture:" + order_id, order_id, amount, "EUR",
        "original", datetime.now(timezone.utc).isoformat(), lost=True), Unknown)
    rebuild().run_worker("Bearer merchant", "payment-lookup")
    with app._booking.repository.short_tx(tenant) as tx:
        payment, = tx.execute("""SELECT p.id::text FROM payment p JOIN order_record o
            ON (p.tenant_id,p.order_id,p.collector_account,p.external_transaction_id)=
               (o.tenant_id,o.id,o.payment_collector_account,o.payment_external_transaction_id)
            WHERE p.tenant_id=%s AND p.order_id=%s AND o.case_id=%s AND o.payment_status='CAPTURED'
              AND o.supplier_booking_status='CONFIRMED' AND p.captured_amount_minor_units=%s""",
            (tenant, order_id, north["case"], amount)).fetchone()

    # 新建訂位已達完成條件，原詢價工作仍可接續同案售後。
    grant(work, "traveler:work:read")
    grant(intake, "REFUND")
    refunds[tenant, intake, order_id, payment] = RefundRoute(source, source, "MOCK", source.connector, source.connector)
    original = dict(order_id=order_id, payment_id=payment)
    accept_full_refund(rebuild(), merchant, source, intake, original, amount)
    assert rebuild().run_worker("Bearer merchant", "refund") == 1
    with app._booking.repository.short_tx(tenant) as tx:
        refund, state = tx.execute("SELECT id::text,state FROM refund WHERE tenant_id=%s AND payment_id=%s",
                                   (tenant, payment)).fetchone()
        assert state == "UNKNOWN"
    del bindings[intake, "REFUND"]
    assert [rebuild().run_worker("Bearer merchant", "refund") for _ in range(2)] == [1, 0]
    assert [op for op, _ in source.calls] == ["submit", "lookup"] and len({k for _, k in source.calls}) == 1
    with app._booking.repository.short_tx(tenant) as tx:
        assert tx.execute("""SELECT r.state,p.refunded_amount_minor_units,p.reserved_amount_minor_units,n.state
            FROM refund r JOIN payment p ON (p.tenant_id,p.id)=(r.tenant_id,r.payment_id)
            JOIN remedy_notification n ON (r.tenant_id,r.id)=(n.tenant_id,n.remedy_action_id)
            WHERE r.tenant_id=%s AND r.payment_id=%s""", (tenant, payment)).fetchall() == [
                ("SUCCEEDED", amount, 0, "PENDING")]
        delivery_receipt(tx, refund, dict(key="result:" + refund, tenant_id=tenant, evidence=uid(),
                                          verified=True, state="DELIVERED"))
        assert tx.execute("SELECT state FROM remedy_notification WHERE tenant_id=%s AND remedy_action_id=%s",
                          (tenant, refund)).fetchone() == ("DELIVERED",)
    assert _call(app, traveler, "other")[0] == 404
    assert _call(app, traveler, "wrong-session")[0] == 403
    status, view = _call(rebuild(), traveler, "traveler")
    assert status == 200 and view["status"] == "COMPLETED" and view["order_ref"] == order_id
    assert set(view) == {"status", "order_ref", "next_step"}
