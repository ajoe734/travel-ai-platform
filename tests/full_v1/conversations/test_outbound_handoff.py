"""合成權威來源，在正式輸出流程內套用接手事件。"""
from dataclasses import replace
from datetime import date

import pytest

from services.conversations.handoff import AiOutput, HandoffEvent, HandoffState, apply_event
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink
from services.conversations.outbound import OrderTerms, prepare_reply


STATE = HandoffState("tenant", "case")
SUBJECT = Subject("tenant", "web", "guest")
TERMS = OrderTerms(
    "tenant", "case", "traveler", "order", date(2026, 12, 22), "Asia/Taipei",
    {"currency": "TWD", "currency_scale_ref": "v1", "amount_minor_units": "2480"},
    "LOBBY", ("NO_MEALS",),
)


@pytest.fixture
def reply():
    resolver = IdentityResolver(
        lambda subject: VerifiedLink(subject, "traveler", "proof"),
        lambda *args: CaseView("tenant", "case", "traveler", ("order",), ()),
    )
    return dict(subject=SUBJECT, read_state=lambda tenant, case: STATE, resolver=resolver,
                output=AiOutput("tenant", "case", "REPLY", "turn", 0),
                locale="zh-TW", purpose="ORDER_TERMS", order_id="order",
                read_terms=lambda *args: TERMS, scale_for=lambda *args: 0)


@pytest.mark.parametrize("lookup", ["read_terms", "scale_for"])
@pytest.mark.parametrize("give_back", [False, True])
def test_change_during_lookup(reply, lookup, give_back):
    draft = prepare_reply(**reply)
    assert draft and "TWD 2480" in draft
    current = STATE
    original = reply[lookup]

    def change(*args):
        nonlocal current
        current = apply_event(current, HandoffEvent("tenant", "case", "take", "TAKEOVER", 0)).state
        if give_back:
            current = apply_event(current, HandoffEvent("tenant", "case", "back", "RETURN", 1)).state
        return original(*args)

    reply["read_state"] = lambda tenant, case: current
    reply[lookup] = change
    result = prepare_reply(**reply, draft=draft)
    assert (current.mode, current.version) == (("AI", 2) if give_back else ("HUMAN", 1))
    assert result is None
