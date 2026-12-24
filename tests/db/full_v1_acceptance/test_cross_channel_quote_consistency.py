"""FV1-ACCEPT-CROSS：UCV-AT-002 電話報價回 LINE 查同一版本、UCV-AT-003 LINE 改日期使舊提案失效。

報價由正式 QuoteCatalog 與 accept_order 落盤，提案版本取自不可變的 decision_request。
價格、庫存與身分為合成來源，不代表真實供應商報價。
"""
from unittest.mock import Mock

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.services import Offer, SupplierMock
from db.repository import approval_repository, case_repository, db, fulfillment_repository, full_v1
from db.seeds import full_v1 as seed
from services.authorization.canonical_json import payload_hash
from services.conversations.agent import View, run_turn
from services.conversations.context import read_agent_events
from services.conversations.ownership import database_now
from services.fulfillment.quote_availability import Product, QuoteCatalog, Source
from services.fulfillment.service import FulfillmentService
from specs.full_v1.shared.thread_scope import check_proposal
from tests.db.full_v1_acceptance.cross_channel import (
    agent_context, ai_reply, append, message, open_channel, proposal_for,
)
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import END, START, ref, stores, uid  # noqa: F401

FIRST, CHANGED = "tour-2027-01-10", "tour-2027-02-01"


class Shop:
    """兩個日期各有自己的價格與名額，查詢次數可核對。"""

    def __init__(self, x):
        tenant, account = x["store"], MockAccount(x["store"], x["account"], START)
        self.supplier = SupplierMock(account, {FIRST: Offer(100000, "TWD", "rate-v1", END),
                                               CHANGED: Offer(130000, "TWD", "rate-v2", END)})
        self.supplier.quote = Mock(wraps=self.supplier.quote)
        self.stock = ExperienceReservationMock({FIRST: 10, CHANGED: 10}, account=account)
        self.catalog = QuoteCatalog()
        for key in (FIRST, CHANGED):
            source = Source(x["source"], x["account"], key)
            self.catalog.products[tenant, key] = Product(
                "experience", source, source, "TWD", "iso4217-minor-unit-2",
                dict(shared=[], service_date=key.removeprefix("tour-"), timezone="Asia/Taipei"))

    def refresh(self, conn, tenant, key):
        now = database_now(conn)
        self.catalog.refresh(tenant, key, self.supplier, self.stock, now, END)
        return now


def counts(conn, x):
    return conn.execute(
        """SELECT (SELECT count(*) FROM order_record WHERE tenant_id=%(t)s),
                  (SELECT count(*) FROM execution_task WHERE tenant_id=%(t)s)""", {"t": x["store"]}).fetchone()


def read_decision(conn, binding, decision_id):
    """渠道投影的提案，版本、雜湊與期限均取自已落盤的同一筆決策。"""
    row = approval_repository.get_decision_request(conn, tenant_id=binding["tenant_id"], decision_id=decision_id)
    assert row["payload_hash"] == payload_hash(row["display_payload"])
    return proposal_for(binding, proposal=dict(tenant_id=binding["tenant_id"], id=row["id"]),
                        revision=row["revision"], request_hash=row["payload_hash"],
                        expires_at=row["expires_at"].isoformat()), row["display_payload"]


@pytest.fixture
def phone_quote(conn, stores):
    """電話中查價並提出報價，AI 回覆附上價格來源。同一旅客另有已驗證的 LINE。"""
    actor, north, _ = stores
    tenant, subject = north["store"], uid()
    store = dict(tenant_id=tenant, actor_id=actor)
    shop = Shop(north)
    with full_v1.store_transaction(conn, **store):
        seed.itinerary(conn, north)
        lease, _ = start(conn, north)
        now = shop.refresh(conn, tenant, FIRST)
        accepted = FulfillmentService(shop.stock, catalog=shop.catalog).accept_order(
            conn, tenant_id=tenant, case_id=north["case"], product_id=FIRST, party_size=2,
            principal=dict(actor_kind="CUSTOMER", actor_id=subject), decision_expires_at=END, now=now,
            expected_demand_revision=1)
        x = dict(north, work=accepted["work"]["id"], order=accepted["order"]["id"])
        voice, voice_account, voice_link = open_channel(conn, x, lease, "VOICE", subject)
        line, line_account, line_link = open_channel(conn, x, lease, "LINE", subject)
        quote = accepted["quote"]
        source = dict(quote["content"]["price_source"], purpose="BOOK")
        full_v1.record_source(conn, source, version_id=uid(), revision=1, fragment_ref="price", confirmed=True)
        citation = dict(schema_version="1.1", tenant_id=tenant, source=source, payload_hash=quote["content_hash"],
                        visibility="traveler_visible", evidence_ref=ref(x, quote["id"]))
        answer = ai_reply(x, voice, 1, evidence_links=[citation])
        assert append(conn, voice, voice_account, answer) == "CREATED"
    return dict(store=store, x=x, shop=shop, lease=lease, accepted=accepted, answer=answer, citation=citation,
                voice=(voice, voice_link), line=(line, line_link), line_account=line_account)


def test_phone_quote_reads_back_on_line_with_same_version_amount_expiry_and_citation(
        conn, phone_quote, app_database_url):
    """UCV-AT-002：LINE 由新連線重建，提案版本、金額、有效期與來源引用逐項相同。"""
    q = phone_quote
    accepted, lease = q["accepted"], q["lease"]
    seen = {}
    with full_v1.store_transaction(conn, **q["store"]):
        before = counts(conn, q["x"])
    for channel in ("voice", "line"):
        binding, link = q[channel]
        with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **q["store"]):
            proposal, shown = read_decision(fresh, binding, accepted["decision_id"])
            context = agent_context(fresh, binding, lease, link, [proposal])
            check_proposal(proposal, current=proposal, context=context, lease=lease, link=link,
                           tenant_id=binding["tenant_id"], environment="MOCK", now=database_now(fresh))
            quote = fulfillment_repository.get_quote_snapshot(
                fresh, tenant_id=binding["tenant_id"], quote_id=shown["quote_id"])
            cited, = [item for row in read_agent_events(fresh, binding) for item in row.event["evidence_links"]]
            assert counts(fresh, q["x"]) == before
        assert context["binding"]["session"] == binding["session"]
        assert context["latest_events"] == [q["answer"]["event_id"]]
        assert context["open_proposals"] == [proposal["proposal"]]
        assert context["evidence_links"] == [cited["evidence_ref"]]
        seen[channel] = dict({key: value for key, value in proposal.items() if key != "binding"},
                             shown=shown, quote=quote, cited=cited)
    assert seen["voice"] == seen["line"]
    line = seen["line"]
    assert line["proposal"]["id"] == accepted["decision_id"] and line["proposal_revision"] == 1
    assert line["quote"] == accepted["quote"]
    assert (line["shown"]["total_amount_minor_units"], line["shown"]["currency"]) == ("200000", "TWD")
    assert line["quote"]["total_amount_minor_units"] == "200000"
    assert line["quote"]["expires_at"].isoformat() == line["expires_at"]
    assert line["cited"] == q["citation"] and line["cited"]["source"]["source_revision"] == "rate-v1"
    # 回 LINE 只是讀回，沒有改用另一次查價的結果。
    assert q["shop"].supplier.quote.call_count == 1


def test_line_date_change_invalidates_phone_proposal_and_requotes_without_second_order(conn, phone_quote):
    """UCV-AT-003：需求改版後舊提案不能提交，重新查價得到新版本，訂單與任務不增加。"""
    q = phone_quote
    x, lease, shop = q["x"], q["lease"], q["shop"]
    tenant = x["store"]
    (voice, voice_link), (line, line_link) = q["voice"], q["line"]

    def transaction():
        return full_v1.store_transaction(conn, **q["store"])

    def turn(binding, proposal, model):
        return run_turn(transaction=transaction, model=model, holder="voice",
                        read=lambda c: View(binding, read_agent_events(c, binding), [proposal], []))

    propose = Mock(return_value=dict(tool="booking.propose"))
    with transaction():
        before = counts(conn, x)
        old, shown = read_decision(conn, voice, q["accepted"]["decision_id"])
        assert agent_context(conn, voice, lease, voice_link, [old])["open_proposals"] == [old["proposal"]]
        assert append(conn, line, q["line_account"], message(x, line, 2)) == "CREATED"
        assert case_repository.revise_demand(conn, tenant_id=tenant, case_id=x["case"]) == 2

    # 電話端補上最新主線版本後，仍因需求已改版而停在呼叫模型之前。
    stale = dict(voice, thread_revision=2)
    with pytest.raises(ValueError, match="stale case or work"):
        turn(stale, dict(old, binding=stale), propose)
    propose.assert_not_called()
    # 改用現行需求版本時，舊提案不再是開放提案，不能靠模型要求提交。
    current = dict(stale, demand_revision=2)
    with pytest.raises(ValueError, match="missing or ambiguous"):
        turn(current, old, propose)
    propose.assert_called_once()
    assert propose.call_args.args[0]["open_proposals"] == []
    assert shop.stock.query_availability(FIRST)["booked"] == 0

    with transaction():
        assert counts(conn, x) == before
        now = shop.refresh(conn, tenant, CHANGED)
        content = shop.catalog.quote(tenant, CHANGED, 2, now, END)
        quote = fulfillment_repository.create_quote_snapshot(
            conn, tenant_id=tenant, quote_id=uid(), case_id=x["case"], content=content,
            content_hash=payload_hash(content), total_amount_minor_units=content["total_amount_minor_units"],
            total_currency=content["currency"], total_currency_scale_ref=content["currency_scale_ref"],
            expires_at=content["expires_at"])
        renewed_line = dict(line, thread_revision=2, demand_revision=2)
        renewed = proposal_for(renewed_line, proposal=ref(x, quote["id"]), revision=2,
                               request_hash=quote["content_hash"])
        context = agent_context(conn, renewed_line, lease, line_link, [dict(old, binding=line), renewed])
        assert context["open_proposals"] == [renewed["proposal"]]
        with pytest.raises(ValueError, match="stale or changed"):
            check_proposal(old, current=old, context=context, lease=lease, link=line_link,
                           tenant_id=tenant, environment="MOCK", now=database_now(conn))
        assert quote["total_amount_minor_units"] == "260000" != shown["total_amount_minor_units"]
        assert quote["content"]["terms"]["service_date"] == "2027-02-01"
        assert quote["content"]["price_source"]["source_revision"] == "rate-v2"
        assert shop.supplier.quote.call_count == 2
        # 原報價保留為歷史，改日期與重查價都沒有新增訂單或外部任務。
        assert fulfillment_repository.get_quote_snapshot(
            conn, tenant_id=tenant, quote_id=shown["quote_id"]) == q["accepted"]["quote"]
        assert counts(conn, x) == before
