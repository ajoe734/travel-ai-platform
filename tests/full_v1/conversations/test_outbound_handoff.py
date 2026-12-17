"""合成權威來源，在正式輸出流程內套用接手事件。"""
from dataclasses import replace
from datetime import date

import pytest

from services.conversations.handoff import AiOutput, HandoffEvent, HandoffState, apply_event
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink
from services.conversations.outbound import OrderTerms, ReplyAccess, prepare_reply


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
    return dict(subject=SUBJECT, access=ReplyAccess(resolver, lambda tenant, case: STATE),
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

    reply["access"] = ReplyAccess(reply["access"].resolver, lambda tenant, case: current)
    reply[lookup] = change
    result = prepare_reply(**reply, draft=draft)
    assert (current.mode, current.version) == (("AI", 2) if give_back else ("HUMAN", 1))
    assert result is None


def forbidden(*args):
    pytest.fail("拒絕或無單號客訴不得查私單")


@pytest.mark.parametrize("complaint", [False, True])
@pytest.mark.parametrize("latest", [
    None, replace(STATE, tenant_id="other"), replace(STATE, case_id="other"),
    replace(STATE, mode="HUMAN"), replace(STATE, version=2), STATE,
])
def test_final_state(reply, complaint, latest):
    if complaint:
        reply.update(purpose="COMPLAINT", order_id=None, read_terms=forbidden,
                     scale_for=forbidden, access=ReplyAccess(IdentityResolver(forbidden, forbidden), lambda *_: STATE))
    draft = prepare_reply(**reply)
    assert draft
    reads = []

    def read_state(tenant, case):
        reads.append((tenant, case))
        return STATE if len(reads) == 1 else latest

    reply["access"] = ReplyAccess(reply["access"].resolver, read_state)
    result = prepare_reply(**reply, draft=draft)
    assert reads == [("tenant", "case")] * (3 if not complaint and latest == STATE else 2)
    assert result == (draft if latest == STATE else None)


def test_missing_at_entry(reply):
    reply.update(access=ReplyAccess(reply["access"].resolver, lambda *_: None), read_terms=forbidden, scale_for=forbidden)
    assert prepare_reply(**reply) is None


@pytest.mark.parametrize("failure_at", [1, 2, 3])
def test_read_error_never_returns_draft(reply, failure_at):
    draft = prepare_reply(**reply)
    assert draft
    reads = 0

    def read_state(tenant, case):
        nonlocal reads
        reads += 1
        if reads == failure_at:
            raise TimeoutError("接手來源逾時")
        return STATE

    reply["access"] = ReplyAccess(reply["access"].resolver, read_state)
    with pytest.raises(TimeoutError, match="接手來源逾時"):
        prepare_reply(**reply, draft=draft)
