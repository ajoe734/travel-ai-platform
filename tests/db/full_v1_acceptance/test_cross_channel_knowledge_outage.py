"""FV1-ACCEPT-CROSS：UCV-11 情境 11，RAGFlow timeout 不阻塞同一對話的查價與訂位。

正式 WSGI、檢索授權、QuoteCatalog、FulfillmentService 與 PG。引擎回應、價格、名額、旅客確認與
登入為合成資料，不代表真實 RAGFlow 或供應商。
"""
from dataclasses import replace

from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.services import Offer, SupplierMock
from db.repository import conversation_repository as threads, db, full_v1
from db.repository.full_v1 import thread_scope
from scripts.full_v1_recovery import SyntheticBookingAuthority, synthetic_booking_expiry
from services.application.http import Application, StaticSessionResolver
from services.application.thread_channels import KnowledgeRoute
from services.application.threads import ThreadRuntime
from services.conversations.agent import View
from services.execution.travel_tools import QuoteRequest
from services.fulfillment.service import FulfillmentService
from tests.db.full_v1_application.test_thread_http import login
from tests.db.full_v1_schema.test_thread import END, START, grant, inbound, ref, room, uid
from tests.db.full_v1_source_context.test_knowledge import REQUEST, indexed, install, stores  # noqa: F401
from tests.db.full_v1_source_context.test_ragflow_isolation import _FakeRetrievalTransport
from tests.full_v1.acceptance.test_cross_channel_knowledge import accept_all
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.booking import test_quote_availability as prices


def test_ragflow_timeout_keeps_price_and_booking_available(stores, app_database_url):
    session, x, _, _ = stores
    tenant, actor = x["store"], session.actor
    selected = session.switch(tenant)
    retrieval = replace(indexed(session, selected, x, "traveler_visible"),
                        transport=_FakeRetrievalTransport([TimeoutError("synthetic RAGFlow timeout")]))
    store = dict(tenant_id=tenant, actor_id=actor)
    thread = uid()
    with session.command(selected) as ctx:
        conn = ctx.conn
        sid, account, conversation = room(conn, x, "LINE", thread, [x["case"]])
        book = grant(conn, x, sid, conversation, uid())
        policy = dict(book, purpose="POLICY", identity_grant=ref(x, uid()),
                      challenge=dict(book["challenge"], challenge=ref(x, uid())))
        thread_scope.issue_grant(conn, policy, session_id=sid)
        lease = dict(schema_version="1.1", tenant_id=tenant, thread=ref(x, thread), owner=ref(x, actor),
                     owner_epoch=1, state="AI_ACTIVE", expires_at=END, handoff_attempt=None,
                     accepted_evidence=None, connected_evidence=None)
        thread_scope.append_lease(conn, lease, expected_epoch=0)
        question = dict(inbound(x, sid, 1), identity_grant=policy["identity_grant"])
        assert threads.append_event(conn, thread_id=thread, account_id=account,
                                    expected_revision=0, event=question) == "CREATED"
    conn = session.conn

    def binding(link):
        return dict(schema_version="1.1", tenant_id=tenant, environment="MOCK", thread=lease["thread"],
                    thread_revision=1, session=ref(x, sid), conversation=ref(x, conversation),
                    subject=link["identity"]["subject"], case=link["case"], identity_grant=link["identity_grant"],
                    channel_identity=link["identity"]["channel_identity"], link_revision=1, owner=lease["owner"],
                    owner_epoch=1, owner_revision=0, work=ref(x, x["work"]), work_revision=1, case_revision=1,
                    resource=link["resource"], purpose=link["purpose"], demand_revision=1)

    product = prices.Product("experience", prices.PRICE, prices.STOCK, "TWD", "iso4217-minor-unit-2", {"shared": []})
    key = product.inventory.external_ref
    stock = ExperienceReservationMock({key: 3}, account=prices.account(tenant))
    supplier = SupplierMock(prices.MockAccount(tenant, prices.PRICE.account_id, START),
                            {"rate": Offer(300, "TWD", "v2", END)})
    catalog = prices.QuoteCatalog()
    catalog.products[tenant, key] = product

    def no_answer(*_):
        raise AssertionError("timeout must not produce a cited answer")

    routes = dict(
        policy=dict(read=lambda c: View(binding(policy), [], [], []), model=lambda _: REQUEST, holder="test",
                    knowledge=KnowledgeRoute(retrieval, "description", accept_all, no_answer)),
        price=dict(read=lambda c: View(binding(book), [], [], []), model=lambda _: dict(tool="quote.lookup"),
                   holder="test", quote_request=lambda _: QuoteRequest(key, 2, END, END, catalog, supplier, stock)))
    asked = []
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
                            turns=lambda *_: routes[asked[-1]])
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)

    def turn(kind):
        asked.append(kind)
        return call(app, "POST", f"/v1/threads/{thread}/turn", body=dict(session_id=sid))[:2]

    # 檢索只嘗試一次，結果如實為 UNKNOWN，不附引用也不改走其他答案。
    assert turn("policy") == (200, dict(status="UNKNOWN", tool="knowledge.search"))
    assert len(retrieval.transport.requests) == 1
    assert call(app, "GET", f"/v1/threads/{thread}/citations")[:2] == (200, {"citations": []})
    # 同一會話接著查價，讀的是指定價格與名額來源。
    status, quoted = turn("price")
    assert status == 200 and quoted["status"] == "QUOTED"
    assert (quoted["quote"]["total_amount_minor_units"], quoted["quote"]["currency"]) == ("600", "TWD")

    # 同一案件完成正式接單、旅客確認與派送。
    fulfillment = FulfillmentService(stock, catalog=prices.catalog_for(tenant, stock, key), worker_actor_id=actor,
                                     worker_connection_factory=lambda: db.connect(app_database_url))
    evidence, at = "confirmation-after-outage", "2026-12-01T00:05:00+00:00"
    with full_v1.store_transaction(conn, **store):
        accepted = fulfillment.accept_order(
            conn, tenant_id=tenant, case_id=x["case"], product_id=key, party_size=2,
            principal=dict(actor_kind="CUSTOMER", actor_id=book["identity"]["subject"]["id"]),
            decision_expires_at=synthetic_booking_expiry(fulfillment.catalog), now=prices.NOW,
            expected_demand_revision=1)
    with full_v1.store_transaction(conn, **store):
        authority = SyntheticBookingAuthority(conn, tenant, accepted, evidence)
        fulfillment._authority_factory = lambda *_: authority
        approved = fulfillment.approve_consent(
            conn, tenant_id=tenant, work_id=accepted["work"]["id"], decision_id=accepted["decision_id"],
            expected_revision=accepted["decision_revision"], selected_option_id="approve",
            approved_by=accepted["work"]["principal"], verified_actor_ref=evidence,
            scope_manifest=[dict(item_id="booking", operation="booking.create")], approved_at=at, now=at)
    result = fulfillment.dispatch_booking(conn, tenant_id=tenant, task_id=approved["task"]["id"], holder="worker",
                                          now="2026-12-01T00:10:00+00:00")
    assert result["outcome"] == "SUCCEEDED"
    assert stock.query_availability(key)["booked"] == 2
    with full_v1.store_transaction(conn, **store):
        assert conn.execute("SELECT status,supplier_booking_status FROM order_record WHERE tenant_id=%s AND id=%s",
                            (tenant, accepted["order"]["id"])).fetchone() == ("CONFIRMED", "CONFIRMED")
    assert len(retrieval.transport.requests) == 1
