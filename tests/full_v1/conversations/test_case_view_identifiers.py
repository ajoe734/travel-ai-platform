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
