"""以合成的可見性及成交查詢驗證正式收件、回覆和交還入口。"""
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from services.conversations.handoff import AiOutput, ContextItem, HandoffState, resume_plan
from services.conversations.identity_resolution import (
    CaseView, IdentityResolver, Message, Subject, VerifiedLink,
)
from services.conversations.outbound import OrderTerms, ReplyAccess, prepare_reply


WEB = Subject("tenant", "web", "guest")
PARTNER = Subject("tenant", "partner", "user")
MESSAGE = Message(WEB, "event", "conversation", "guest", "原文", "case")
VIEW = CaseView("tenant", "case", "traveler", ("order-123",), ("w1",))
RETURNED = HandoffState("tenant", "case", version=2)
ITEMS = (ContextItem("o", "ORDER", True), ContextItem("w", "WORK", True),
         ContextItem("order-123", "ORDER", True), ContextItem("w1", "WORK", True))


def link(subject):
    return VerifiedLink(subject, "traveler", subject.channel)


def reply(resolver, reads, order_id="order-1", subject=WEB):
    def read_terms(*scope):
        reads.append(scope)
        return OrderTerms(*scope, date(2026, 12, 22), "Asia/Taipei",
                          {"currency": "TWD", "currency_scale_ref": "v1", "amount_minor_units": "2480"},
                          "LOBBY", ("NO_MEALS",))

    return prepare_reply(
        subject=subject, access=ReplyAccess(resolver, HandoffState),
        output=AiOutput("tenant", "case", "REPLY", "turn", 0),
        locale="zh-TW", purpose="ORDER_TERMS", order_id=order_id,
        read_terms=read_terms, scale_for=lambda *_: 0,
    )


def test_partial_order_never_reads_terms():
    resolver = IdentityResolver(link, lambda *_: replace(VIEW, order_ids="order-123"))
    reads = []
    with pytest.raises(ValueError):
        result = reply(resolver, reads)
        pytest.fail(f"不應讀取 {reads} 或回傳 {result}")
    assert reads == []


def test_resume_never_splits_identifiers():
    with pytest.raises(ValueError):
        plan = resume_plan(RETURNED, ITEMS, frozenset(),
                           lambda: replace(VIEW, order_ids="o1", work_ids="w1"))
        pytest.fail(f"不應產生 {plan}")


@pytest.mark.parametrize("field", ["order_ids", "work_ids"])
@pytest.mark.parametrize("invalid", [
    "order-123", "", b"w1", ["w1"], {"w1"}, frozenset({"w1"}), {"w1": True}, None,
    ("valid", ""), ("valid", " \t"), ("valid", 1), ("valid", None), (("w1",),),
])
def test_invalid_collection_does_not_record_event(field, invalid):
    def lookup(*_):
        return replace(VIEW, **{field: invalid})

    resolver = IdentityResolver(link, lookup)
    original = replace(MESSAGE, case_id=None)
    resolver.receive(original)
    retry = replace(MESSAGE, source_event_id="retry")
    with pytest.raises(ValueError):
        resolver.receive(retry)
    assert resolver.history(WEB) == (original,)
    invalid = ()  # 查詢端修正後，相同事件仍可首次收件。
    assert resolver.receive(retry).outcome == "CREATED"
    assert resolver.history(WEB) == (original, retry)


@pytest.mark.parametrize("view, visible", [
    (replace(VIEW, order_ids=(), work_ids=()), True),
    (replace(VIEW, tenant_id="other"), False),
    (SimpleNamespace(**{**vars(VIEW), "order_ids": "order-123", "work_ids": "w1"}), False),
])
def test_empty_or_out_of_scope_view(view, visible):
    resolver = IdentityResolver(link, lambda *_: view)
    assert resolver.receive(MESSAGE).continuation == (view if visible else None)
    reads = []
    assert reply(resolver, reads, "order-123") is None
    assert reads == []
    plan = resume_plan(RETURNED, ITEMS, frozenset(), lambda: view)
    if visible:
        assert plan.context == ()
    else:
        assert plan is None
    assert resolver.history(WEB) == (MESSAGE,)


def test_confirm_rechecks_exact_order_after_authorized_read():
    views = iter((replace(VIEW, order_ids=("order-1",)), VIEW))
    resolver = IdentityResolver(link, lambda *_: next(views))
    reads = []
    assert reply(resolver, reads) is None
    assert reads == [("tenant", "case", "traveler", "order-1")]


def test_cross_channel_exact_match_and_split():
    resolver = IdentityResolver(link, lambda *_: VIEW)
    partner_message = replace(MESSAGE, subject=PARTNER, text="另一渠道原文")
    assert resolver.receive(MESSAGE).continuation == VIEW
    assert resolver.receive(partner_message).continuation == VIEW
    reads = []
    assert reply(resolver, reads, subject=PARTNER) is None
    assert reads == []
    assert "TWD 2480" in reply(resolver, reads, "order-123", PARTNER)

    def resume():
        return resume_plan(RETURNED, ITEMS, frozenset(), lambda: resolver.current_view(PARTNER, "case"))

    assert resume().context == ITEMS[2:]
    resolver.split(link(PARTNER))
    assert resume() is None
    assert reply(resolver, reads, "order-123", PARTNER) is None
    assert reads == [("tenant", "case", "traveler", "order-123")]
    assert resolver.current_view(WEB, "case") == VIEW
    assert resolver.history(WEB) == (MESSAGE,)
    assert resolver.history(PARTNER) == (partner_message,)
