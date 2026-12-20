"""V1-AT-049：幣別精度查詢期間換手，舊稿不得在交還後復活。"""
from datetime import date

import pytest

from services.conversations.handoff import AiOutput, HandoffEvent, HandoffState, apply_event
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink
from services.conversations.outbound import OrderTerms, ReplyAccess, prepare_reply


@pytest.mark.parametrize("locale,point,limit", [
    ("zh-TW", "大廳", "不含餐食"), ("en", "Lobby", "Meals excluded"),
])
def test_takeover_during_currency_lookup(locale, point, limit):
    subject = Subject("north", "web", "guest")
    resolver = IdentityResolver(
        lambda who: VerifiedLink(who, "traveler", "proof"),
        lambda *_: CaseView("north", "case", "traveler", ("order",), ()),
    )
    state = HandoffState("north", "case")
    takeover = HandoffEvent("north", "case", "human", "TAKEOVER", 0)
    reads = []

    def scale(currency, ref):
        nonlocal state
        reads.append((currency, ref))
        if len(reads) == 1:
            state = apply_event(state, takeover).state
        return 3

    def reply(version):
        return prepare_reply(
            subject=subject, output=AiOutput("north", "case", "REPLY", "turn", version),
            access=ReplyAccess(resolver, lambda *_: state), locale=locale,
            purpose="ORDER_TERMS", order_id="order", scale_for=scale,
            read_terms=lambda *scope: OrderTerms(
                *scope, date(2027, 1, 1), "Asia/Taipei",
                dict(amount_minor_units="12345", currency="KWD", currency_scale_ref="v3"),
                "LOBBY", ("NO_MEALS",),
            ),
        )

    assert reply(0) is None and state.mode == "HUMAN"
    assert reply(1) is None
    state = apply_event(state, HandoffEvent("north", "case", "back", "RETURN", 1)).state
    assert apply_event(state, takeover).outcome == "DUPLICATE"
    assert reply(0) is None
    text = reply(2)
    assert all(part in text for part in ("2027-01-01 (Asia/Taipei)", "KWD 12.345", point, limit))
    assert reads == [("KWD", "v3")] * 2
