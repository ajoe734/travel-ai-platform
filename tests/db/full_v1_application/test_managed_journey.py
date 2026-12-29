"""從受管詢價到原路退款。重啟只重建應用，資料庫、身分目錄與外部模擬帳本持續存在。"""
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace

from connectors.idempotency import request_hash
from connectors.mocks.channels import PaymentMock
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Succeeded, Unknown
from db.repository import db, execution_repository, full_v1
from services.aftercare.complaints import Complaints
from services.aftercare.service import delivery_receipt
from services.application import complaints
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.journey import trace
from services.application.refunds import RefundRoute
from services.application.threads import ThreadRuntime, create_application
from services.conversations import ownership, text
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_aftercare.test_application import Source
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_managed_booking import post, setup_case
from tests.db.full_v1_application.test_managed_refund_http import accept_full_refund
from tests.db.full_v1_application.test_traveler_work_pg import attach_booking_channel, grant_for_work
from tests.db.full_v1_organization.test_lifecycle import install, stores
from tests.db.full_v1_schema.test_thread import uid
from tests.full_v1.booking.test_original_system import route as payment_route

__all__ = ["install", "stores"]

GUEST_COMPLAINT = {complaints.READ, complaints.REOPEN}
STAFF_COMPLAINT = {complaints.MERCHANT_READ, *complaints.MERCHANT_COMMANDS.values()}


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
    assert app._booking.dispatch(tenant, context=merchant) == 1
    with app._booking.repository.short_tx(tenant) as tx:
        task = execution_repository.get_execution_task(tx, tenant_id=tenant, task_id=task_id)
        assert task["status"] == "UNKNOWN" and task["next_run_at"]
        # 僅推進待查時刻，保留原狀態、操作鍵及版本條件，讓新 worker 立即接續。
        execution_repository.update_task_status(tx, tenant_id=tenant, task_id=task_id,
            expected_revision=task["revision"], new_status="UNKNOWN", next_run_at=None)
    assert rebuild()._booking.dispatch(tenant, context=merchant) == 1
    assert rebuild()._booking.dispatch(tenant, context=merchant) == 0
    assert calls == [("submit", task["business_key"]), ("lookup", task["business_key"])]
    return calls


def prepare_journey(conn, actor, north, south, app_database_url, *, claims=None,
                    retain_until=None, traveler_verifier=None, traveler_attachments=None):
    """PG 與瀏覽器共用原案件、登入、報價、受管工廠與供應商帳本。"""
    from services.application.traveler import CONTACT_HUMAN, CONTACT_MESSAGE, CONTACT_READ
    tenant, amount = north["store"], 8402
    source = OriginalCollector(actor, conn)
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        intake, guest, link, route = setup_case(conn, north, case=north["case"], amount=4201, currency="EUR")
        attach_booking_channel(conn, north, route.binding, guest.actor)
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
    guest = replace(guest, capabilities=guest.capabilities | {"traveler:work:read", "traveler:refund:confirm"}
                    | GUEST_COMPLAINT)
    contacts = {CONTACT_READ, CONTACT_HUMAN}
    if claims:
        guest = replace(guest, capabilities=guest.capabilities | contacts)
        if retain_until is not None:
            contacts.add(CONTACT_MESSAGE)
            guest = replace(guest, capabilities=guest.capabilities | {CONTACT_MESSAGE})
    sessions = StaticSessionResolver({
        "merchant": merchant, "foreign": replace(merchant, tenant_id=south["store"]), "traveler": guest,
        "other": replace(guest, actor=dict(guest.actor, actor_id=uid())), "wrong-session": replace(guest, session_id=uid())})
    bindings, refunds = {}, {}
    connect = partial(db.connect, app_database_url)
    journey = SimpleNamespace(merchant=merchant, guest=guest, link=link, source=source, route=route, terms=terms, intake=intake,
        amount=amount, bindings=bindings, refunds=refunds, sessions=sessions, tenant=tenant, case=north["case"],
        request=dict(requirements=product, party_size=route.request.party), work=None, order_id=None, complaint=None)
    thread = route.binding["thread"]["id"]

    def authorize(conn, ctx, target, action):
        if action in GUEST_COMPLAINT | STAFF_COMPLAINT:
            return bool(journey.complaint and (
                (ctx == journey.guest and action in GUEST_COMPLAINT and target == thread)
                or (ctx == merchant and action in STAFF_COMPLAINT and target in (thread, journey.complaint))))
        if target == thread:
            return (ctx == journey.guest and action in contacts) or (ctx == merchant and action == "claim" and bool(claims))
        return ctx.tenant_id == tenant and bool(target) and target in (intake, journey.work)

    def deadline(conn, ctx, work, complaint):
        if ctx in (merchant, journey.guest) and work == journey.work and complaint and complaint == journey.complaint:
            return datetime(2098, 1, 15, 10, tzinfo=timezone.utc)

    def live_binding(tx, ctx, wid, *, purpose):
        record = bindings.get((wid, purpose))
        if record and purpose in contacts | GUEST_COMPLAINT | STAFF_COMPLAINT:
            rev, = tx.execute(
                "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                (tenant, thread),
            ).fetchone()
            return dict(record, thread_revision=rev)
        return record

    class Directory:
        def __call__(self, tx, store, wid, pid):
            if (store, pid) == (tenant, product) and wid and wid in (intake, journey.work):
                return route

        def options(self, tx, store, wid):
            return [(product, route.request.party)] if (store, wid) == (tenant, intake) else []

    def rebuild():
        repo = PostgresWorkbenchRepository(connect, actor_id=actor)
        threads = ThreadRuntime(connect, authorize, "MOCK", claims=claims, retain_until=retain_until)
        return create_application(
            sessions=sessions, repository=repo, threads=threads, environment="MOCK", connector=OtaDelayedPublicationMock(),
            booking_source=Directory(),
            refund_source=lambda _, store, wid, oid, pid: refunds.get((store, wid, oid, pid)),
            traveler_binding=live_binding,
            traveler_brands={tenant: "溪谷旅行"}, complaint_deadline=deadline,
            traveler_verifier=traveler_verifier, traveler_attachments=traveler_attachments)

    def grant(wid, purpose):
        resource = wid if purpose in contacts else journey.order_id
        with journey.app._booking.repository.short_tx(tenant) as tx:
            binding = route.binding
            if purpose in GUEST_COMPLAINT | STAFF_COMPLAINT:
                assert journey.complaint and wid == journey.work
                resource = journey.complaint
                lease = ownership.locked_lease(tx, thread)
                history = text.load_text_thread_state(tx, thread_id=thread)
                binding = dict(binding, owner=lease["owner"], owner_epoch=lease["owner_epoch"],
                               thread_revision=history["revision"])
            bindings[wid, purpose] = grant_for_work(tx, journey.link, binding, work=wid, resource=resource, purpose=purpose)

    journey.app, journey.rebuild, journey.grant = rebuild(), rebuild, grant
    return journey


def grant_booking(journey):
    """只向此案原請求產生的訂位工作、同案原單授權，不接受瀏覽器提供的工作或訂單識別。"""
    with journey.app._booking.repository.short_tx(journey.tenant) as tx:
        (work, order), = tx.execute("""SELECT x.work_id::text,o.id::text FROM idempotency_key_record i
            JOIN work_context x ON x.tenant_id=i.tenant_id AND x.work_id::text=i.response_snapshot->>'work_id'
                AND x.ref_kind='ORDER' AND x.target_tenant_id=i.tenant_id
            JOIN order_record o ON (o.tenant_id,o.id)=(x.target_tenant_id,x.target_id)
                AND o.id::text=i.response_snapshot->>'order_id'
            WHERE i.tenant_id=%s AND i.actor_id=%s AND i.operation='journey.book' AND i.request_hash=%s
                AND o.case_id=%s""", (journey.tenant, journey.merchant.actor["actor_id"],
                request_hash(dict(work_id=journey.intake, body=journey.request)), journey.case)).fetchall()
    assert work != journey.intake
    journey.work, journey.order_id = work, order
    journey.grant(work, "BOOK")


def capture_and_reconcile(journey):
    """原收款端模擬遺失回覆，應用重啟只查詢原交易。"""
    source, tenant, order_id, amount = journey.source, journey.tenant, journey.order_id, journey.amount
    assert isinstance(source.provider.capture(tenant, "payment.capture:" + order_id, order_id, amount, "EUR",
        "original", datetime.now(timezone.utc).isoformat(), lost=True), Unknown)
    journey.rebuild()._booking.reconcile_payments(tenant, context=journey.merchant)
    with journey.app._booking.repository.short_tx(tenant) as tx:
        payment, = tx.execute("""SELECT p.id::text FROM payment p JOIN order_record o
            ON (p.tenant_id,p.order_id,p.collector_account,p.external_transaction_id)=
               (o.tenant_id,o.id,o.payment_collector_account,o.payment_external_transaction_id)
            WHERE p.tenant_id=%s AND p.order_id=%s AND o.case_id=%s AND o.payment_status='CAPTURED'
              AND o.supplier_booking_status='CONFIRMED' AND p.captured_amount_minor_units=%s""",
            (tenant, order_id, journey.case, amount)).fetchone()
    return payment


def enable_refund(journey, payment):
    """原詢價工作接續同案售後。只配置實際收款紀錄與原收款方。"""
    source = journey.source
    journey.grant(journey.intake, "REFUND")
    journey.refunds[journey.tenant, journey.intake, journey.order_id, payment] = RefundRoute(
        source, source, "MOCK", source.connector, source.connector)
    return dict(order_id=journey.order_id, payment_id=payment)


def open_dispute(journey):
    """原渠道已有客訴，經核對後連回剛收款的訂單，兩方各自取得逐操作授權。"""
    staff, cid = dict(journey.merchant.actor), uid()
    scopes = {"INTAKE": journey.case, "VERIFY": (cid, journey.order_id)}
    service = Complaints(SimpleNamespace(permits=lambda tx, who, action, target:
        who == staff and action in scopes and scopes[action] == target))
    with journey.app._booking.repository.short_tx(journey.tenant) as tx:
        service.intake(tx, actor=staff, case_id=journey.case, complaint_id=cid,
            claim="金額有出入", category="扣款", expectation="請核對差額", source="TEXT")
        service.investigate(tx, actor=staff, complaint_id=cid, expected_revision=1,
            order_id=journey.order_id, merchant_statement="internal", facts=[], evidence="private-proof")
    journey.complaint = cid
    for purpose in GUEST_COMPLAINT | STAFF_COMPLAINT:
        journey.grant(journey.work, purpose)


def dispatch_refund(journey, payment):
    """在已取得旅客同意後執行一次，遺失金流回應後撤除新派送所需的旅客綁定。"""
    app, tenant = journey.app, journey.tenant
    assert journey.rebuild()._refunds.consume(tenant, context=journey.merchant) == 1
    with app._refunds.repository.short_tx(tenant) as tx:
        refund, state = tx.execute("SELECT id::text,state FROM refund WHERE tenant_id=%s AND payment_id=%s",
                                   (tenant, payment)).fetchone()
        assert state == "UNKNOWN"
    del journey.bindings[journey.intake, "REFUND"]
    return refund


def reconcile_refund(journey):
    tenant, merchant, rebuild, source = journey.tenant, journey.merchant, journey.rebuild, journey.source
    assert [rebuild()._refunds.consume(tenant, context=merchant) for _ in range(2)] == [1, 0]
    assert [op for op, _ in source.calls] == ["submit", "lookup"] and len({k for _, k in source.calls}) == 1


def deliver_refund(journey, payment, refund):
    app, tenant, amount = journey.app, journey.tenant, journey.amount
    with app._refunds.repository.short_tx(tenant) as tx:
        assert tx.execute("""SELECT r.state,p.refunded_amount_minor_units,p.reserved_amount_minor_units,n.state
            FROM refund r JOIN payment p ON (p.tenant_id,p.id)=(r.tenant_id,r.payment_id)
            JOIN remedy_notification n ON (r.tenant_id,r.id)=(n.tenant_id,n.remedy_action_id)
            WHERE r.tenant_id=%s AND r.payment_id=%s""", (tenant, payment)).fetchall() == [
                ("SUCCEEDED", amount, 0, "PENDING")]
        delivery_receipt(tx, refund, dict(key="result:" + refund, tenant_id=tenant, evidence=uid(),
                                          verified=True, state="DELIVERED"))


def assert_refund_notification_projection(journey, payment, refund):
    """在回滾範圍模擬同動作的其他通知、舊回執缺件及退款未關聯補救的情況。"""
    tenant = journey.tenant
    result = {"id": refund, "payment_id": payment, "state": "SUCCEEDED",
              "currency": "EUR", "amount_minor_units": journey.amount}
    with journey.app._refunds.repository.short_tx(tenant) as tx:
        with tx.transaction(force_rollback=True):
            tx.execute("""INSERT INTO remedy_notification (tenant_id,id,remedy_action_id,business_key,state,evidence)
                VALUES (%s,%s,%s,%s,'DELIVERED','{"receipt":"private"}')""", (tenant, uid(), refund, "other:" + refund))
            assert trace(tx, tenant, journey.work)["refunds"] == [dict(result, notification="DELIVERED")]
            assert tx.execute("""UPDATE remedy_notification SET evidence='{}'
                WHERE tenant_id=%s AND remedy_action_id=%s AND business_key=%s""",
                (tenant, refund, "result:" + refund)).rowcount == 1
            assert trace(tx, tenant, journey.work)["refunds"] == [dict(result, notification=None)]
        with tx.transaction(force_rollback=True):
            assert tx.execute("""UPDATE refund SET remedy_action_id=NULL
                WHERE tenant_id=%s AND id=%s AND remedy_action_id=%s""", (tenant, refund, refund)).rowcount == 1
            assert trace(tx, tenant, journey.work)["refunds"] == [dict(result, notification=None)]


def assert_complaint_lifecycle(journey, traveler):
    """退款完成不改客訴。從原工作跟催、逐項核對、結案，再由旅客重開。"""
    work, cid, rebuild = journey.work, journey.complaint, journey.rebuild
    merchant = f"/v1/workbench/works/{work}/status"
    path = f"/v1/journeys/{work}/complain"

    def submit(who, body, status, revision):
        request = dict(method="POST", body=body, headers={"HTTP_IDEMPOTENCY_KEY": uid()})
        receipt = (200, dict(complaint_id=cid, status=status, revision=revision))
        assert _call(rebuild(), path, who, **request) == receipt
        assert _call(rebuild(), path, who, **request) == receipt

    status, detail = _call(rebuild(), merchant, "merchant")
    assert status == 200
    card, = detail["complaints"]
    assert (card["id"], card["order_id"], card["status"], card["revision"]) == (cid, journey.order_id, "CHECKING", 2)
    assert "follow-up" in card["available_actions"]
    ids = dict(complaint_id=cid, order_id=journey.order_id)
    submit("merchant", dict(ids, operation="FOLLOW_UP", expected_revision=2, waiting_for_customer=True,
        unresolved_items=["核對匯差"], expected_due_at=card["follow_up_due_at"]), "WAITING_CUSTOMER", 3)
    updated = _call(rebuild(), merchant, "merchant")[1]["complaints"][0]
    assert updated["unresolved_items"] == ["核對匯差"] and "resolve" in updated["available_actions"]
    submit("merchant", dict(ids, operation="RESOLVE", expected_revision=3, resolution_reason="已逐筆說明匯差",
        cleared_items=updated["unresolved_items"]), "RESOLVED", 4)
    resolved = _call(rebuild(), traveler, "traveler")[1]["complaint"]
    assert resolved["resolution_reason"] == "已逐筆說明匯差" and resolved["available_actions"] == ["reopen"]
    submit("traveler", dict(operation="REOPEN", complaint_id=cid, expected_revision=4,
        expected_due_at=resolved["reopen_due_at"], reason="另有扣款", evidence="第二筆明細",
        unresolved_items=["重複請款"]), "REOPENED", 5)
    reopened = _call(rebuild(), merchant, "merchant")[1]["complaints"][0]
    assert reopened["previous_resolution"] == "已逐筆說明匯差" and reopened["unresolved_items"] == ["重複請款"]
    assert "private-proof" not in str(reopened) and "第二筆明細" not in str(reopened)
    with journey.app._booking.repository.short_tx(journey.tenant) as tx:
        assert tx.execute("""SELECT sequence,event_type,payload->>'evidence' FROM outbox_event
            WHERE tenant_id=%s AND aggregate_type='Complaint' AND aggregate_id=%s ORDER BY sequence""",
            (journey.tenant, cid)).fetchall() == [
                (1, "Complaint.OPEN", None), (2, "Complaint.CHECKING", "private-proof"),
                (3, "Complaint.WAITING_CUSTOMER", None), (4, "Complaint.RESOLVED", None),
                (5, "Complaint.REOPENED", "第二筆明細")]


def test_managed_journey_restarts_and_refunds_only_the_captured_order(conn, stores, app_database_url, monkeypatch):
    manager, north, south, _ = stores
    journey = prepare_journey(conn, manager.actor, north, south, app_database_url)
    app, merchant, rebuild = journey.app, journey.merchant, journey.rebuild
    request = dict(method="POST", body=journey.request, headers={"HTTP_IDEMPOTENCY_KEY": uid()})
    url = f"/v1/journeys/{journey.intake}/"
    status, quote = _call(app, url + "inquire", "merchant", **request)
    assert status == 200 and quote["status"] == "QUOTED"
    offer = quote["items"][journey.request["requirements"]]["line"]["offer"]
    assert (offer["total_amount_minor_units"], offer["currency"]) == (str(journey.amount), "EUR")
    assert _call(app, url + "book", "foreign", **request)[0] == 403
    status, order = _call(app, url + "book", "merchant", **request)
    assert status == 200 and _call(rebuild(), url + "book", "merchant", **request) == (status, order)
    grant_booking(journey)
    work, order_id, amount = journey.work, journey.order_id, journey.amount
    assert (work, order_id) == (order["work_id"], order["order_id"]) and order_id != north["order"]
    grant, intake, source = journey.grant, journey.intake, journey.source
    booking = f"/v1/bookings/{work}/"
    traveler = "/v1/traveler/works/" + work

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
    dispatch_after_lost_response(rebuild, merchant, journey.route.connector, result["task_id"], monkeypatch)
    grant(work, "BOOK")
    handoff = booking + "payment-handoff"
    assert _call(app, handoff, "wrong-session", method="POST", body={})[0] == 403
    status, link_info = _call(rebuild(), handoff, "traveler", method="POST", body={})
    assert status == 200 and link_info == dict(order_id=order_id, link_ref=journey.terms["link_ref"], route="original",
                                               amount_minor=amount, currency="EUR")
    status, checked = _call(app, booking + "payment-return", "traveler", method="POST", body={})
    assert status == 200 and checked["order_id"] == order_id and checked["payment_status"] == "UNKNOWN"
    payment = capture_and_reconcile(journey)

    # 新建訂位已達完成條件，原詢價工作仍可接續同案售後。
    grant(work, "traveler:work:read")
    open_dispute(journey)
    original = enable_refund(journey, payment)
    accept_full_refund(rebuild(), merchant, source, intake, original, amount, traveler_work=work)
    refund = dispatch_refund(journey, payment)
    status, waiting = _call(rebuild(), traveler, "traveler")
    assert status == 200 and "refund_preview" not in waiting and waiting["order"]["refunds"][0]["state"] == "UNKNOWN"
    reconcile_refund(journey)
    deliver_refund(journey, payment, refund)
    assert_refund_notification_projection(journey, payment, refund)
    assert _call(app, traveler, "other")[0] == 404
    assert _call(app, traveler, "wrong-session")[0] == 403
    status, view = _call(rebuild(), traveler, "traveler")
    assert status == 200 and view["status"] == "COMPLETED" and view["order_ref"] == order_id
    assert view["order"] == dict(status="CONFIRMED", supplier_booking_status="CONFIRMED", payment_status="CAPTURED",
        refunds=[dict(state="SUCCEEDED", amount_minor_units=str(amount), currency="EUR",
                      currency_scale_ref="iso4217-EUR", notification="DELIVERED")])
    assert view["complaint"]["status"] == "CHECKING" and view["complaint"]["revision"] == 2
    assert_complaint_lifecycle(journey, traveler)
