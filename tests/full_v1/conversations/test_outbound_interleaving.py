"""控制接手與身分查詢的交錯順序，使用正式解析器及對客入口。"""
from dataclasses import replace
from datetime import date

import pytest

from services.conversations.handoff import AiOutput, HandoffEvent, HandoffState, apply_event
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink
from services.conversations.outbound import OrderTerms, ReplyAccess, prepare_reply


@pytest.mark.parametrize("change,at_read", [
    ("split", 2), ("rebind", 2), ("remove", 2),
    ("split", 3), ("rebind", 3), ("remove", 3),
    ("takeover", None), ("return", None), ("error", None),
])
def test_final_lookup(change, at_read):
    subject = Subject("tenant", "web", "guest")
    link = VerifiedLink(subject, "traveler", "proof")
    view = CaseView("tenant", "case", "traveler", ("order",), ())
    terms = OrderTerms(
        "tenant", "case", "traveler", "order", date(2026, 12, 22), "Asia/Taipei",
        {"currency": "TWD", "currency_scale_ref": "v1", "amount_minor_units": "2480"},
        "LOBBY", ("NO_MEALS",),
    )
    state = HandoffState("tenant", "case")
    reads = views = 0

    def read_state(tenant, case):
        nonlocal reads, link, view
        reads += 1
        if reads == at_read:
            if change == "split":
                resolver.split(link)
            else:
                with resolver.visibility_change():
                    if change == "rebind":
                        link = VerifiedLink(subject, "other", "new-proof")
                        view = replace(view, traveler_id="other")
                    elif change == "remove":
                        view = replace(view, order_ids=())
        return state

    def visible_case(*scope):
        nonlocal views, state
        views += 1
        if views == 2:
            if change == "error":
                raise TimeoutError("案件來源逾時")
            if change in ("takeover", "return"):
                state = apply_event(state, HandoffEvent("tenant", "case", "take", "TAKEOVER", 0)).state
                if change == "return":
                    state = apply_event(state, HandoffEvent("tenant", "case", "back", "RETURN", 1)).state
        return view

    resolver = IdentityResolver(lambda _: link, visible_case)
    reply = dict(subject=subject, access=ReplyAccess(resolver, read_state),
                 output=AiOutput("tenant", "case", "REPLY", "turn", 0),
                 locale="zh-TW", purpose="ORDER_TERMS", order_id="order",
                 read_terms=lambda *args: terms, scale_for=lambda *args: 0)
    draft = "日期：2026-12-22 (Asia/Taipei)。訂單總額：TWD 2480。集合點：大廳。限制：不含餐食。"
    if change == "error":
        with pytest.raises(TimeoutError, match="案件來源逾時"):
            prepare_reply(**reply, draft=draft)
    else:
        result = prepare_reply(**reply, draft=draft)
        if at_read is not None:
            assert reads >= at_read
        else:
            assert state.version == (2 if change == "return" else 1)
        assert result is None
