"""使用正式收件與輸出入口，模擬成交來源及精度查詢期間的權限異動。"""
from dataclasses import replace
from datetime import date

import pytest

from services.conversations.handoff import AiOutput, HandoffState
from services.conversations.identity_resolution import (
    CaseView, IdentityResolver, Message, Subject, VerifiedLink,
)
from services.conversations.outbound import OrderTerms, prepare_reply


SUBJECT = Subject("tenant", "web", "guest")
LINK = VerifiedLink(SUBJECT, "traveler", "proof")
VIEW = CaseView("tenant", "case", "traveler", ("order",), ("work",))
MESSAGE = Message(SUBJECT, "event", "conversation", "guest", "請查詢訂單", "case")
TERMS = OrderTerms(
    "tenant", "case", "traveler", "order", date(2026, 12, 22), "Asia/Taipei",
    {"currency": "TWD", "currency_scale_ref": "v1", "amount_minor_units": "2480"},
    "LOBBY", ("NO_MEALS",),
)


@pytest.fixture
def access():
    return {"link": LINK, "view": VIEW}


@pytest.fixture
def reply(access):
    resolver = IdentityResolver(lambda subject: access["link"], lambda *scope: access["view"])
    assert resolver.receive(MESSAGE).continuation == VIEW
    return dict(subject=SUBJECT, read_state=lambda tenant, case: HandoffState(tenant, case),
                output=AiOutput("tenant", "case", "REPLY", "turn", 0), resolver=resolver,
                locale="zh-TW", purpose="ORDER_TERMS", order_id="order",
                read_terms=lambda *scope: TERMS, scale_for=lambda currency, ref: 0)


def test_split_during_read_terms(reply):
    resolver = reply["resolver"]

    def read_terms(*scope):
        assert scope == ("tenant", "case", "traveler", "order")
        resolver.split(LINK)
        return TERMS

    reply["read_terms"] = read_terms
    assert prepare_reply(**reply) is None
    assert resolver.current_view(SUBJECT, "case") is None
    assert resolver.history(SUBJECT) == (MESSAGE,)


@pytest.mark.parametrize("change", ["split", "traveler", "order", "tenant", "case"])
def test_access_changes_during_formatting(reply, access, change):
    resolver = reply["resolver"]
    draft = prepare_reply(**reply)
    assert draft and "TWD 2480" in draft

    def scale_for(currency, ref):
        assert (currency, ref) == ("TWD", "v1")
        if change == "split":
            resolver.split(LINK)
        elif change == "traveler":
            # 新旅客也能看同一訂單，仍不能沿用原旅客的成交內容。
            access["link"] = VerifiedLink(SUBJECT, "other", "new-proof")
            access["view"] = replace(VIEW, traveler_id="other")
        elif change == "order":
            access["view"] = replace(VIEW, order_ids=("other",))
        elif change == "tenant":
            access["view"] = replace(VIEW, tenant_id="other")
        else:
            access["view"] = replace(VIEW, case_id="other")
        return 0

    reply["scale_for"] = scale_for
    assert prepare_reply(**reply, draft=draft) is None
    assert resolver.history(SUBJECT) == (MESSAGE,)


def test_unrelated_visibility_change_and_complaint_after_split(reply, access):
    resolver = reply["resolver"]

    def scale_for(currency, ref):
        access["view"] = replace(VIEW, work_ids=(), order_ids=("other", "order"))
        return 0

    reply["scale_for"] = scale_for
    assert "TWD 2480" in prepare_reply(**reply)
    resolver.split(LINK)

    def forbidden(*args):
        pytest.fail("無單號客訴不查交易")

    reply.update(purpose="COMPLAINT", order_id=None, read_terms=forbidden, scale_for=forbidden)
    assert "沒有訂單號" in prepare_reply(**reply)
    assert resolver.history(SUBJECT) == (MESSAGE,)
