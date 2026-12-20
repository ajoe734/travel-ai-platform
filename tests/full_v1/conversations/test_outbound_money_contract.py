"""以合成來源驗證正式對客文字入口的 Money 欄位與精度。"""
from datetime import date
from types import MappingProxyType

import pytest

from services.conversations.handoff import AiOutput, HandoffState
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink
from services.conversations.outbound import OrderTerms, ReplyAccess, prepare_reply


TOTAL = {"amount_minor_units": "7", "currency": "USD", "currency_scale_ref": "v2"}
SCALES = {("JPY", "v1"): 0, ("USD", "v2"): 2, ("KWD", "v3"): 3}
ZH = "日期：2026-12-22 (Asia/Taipei)。訂單總額：USD 0.07。集合點：大廳。限制：不含餐食。"
EN = "Date: 2026-12-22 (Asia/Taipei). Order total: USD 0.07. Meeting point: Lobby. Restrictions: Meals excluded."


def reply(total, locale="zh-TW", draft=None):
    subject = Subject("tenant", "web", "guest")
    link = VerifiedLink(subject, "traveler", "proof")
    view = CaseView("tenant", "case", "traveler", ("order",), ())
    resolver = IdentityResolver(lambda _: link, lambda *_: view)
    return prepare_reply(
        subject=subject, output=AiOutput("tenant", "case", "REPLY", "turn", 0),
        access=ReplyAccess(resolver, HandoffState), locale=locale, purpose="ORDER_TERMS",
        order_id="order", draft=draft,
        read_terms=lambda *scope: OrderTerms(
            *scope, date(2026, 12, 22), "Asia/Taipei", MappingProxyType(total), "LOBBY", ("NO_MEALS",),
        ),
        scale_for=lambda currency, ref: SCALES.get((currency, ref)),
    )


@pytest.mark.parametrize("draft", [None, ZH])
@pytest.mark.parametrize("extra", [{"amount": "999.00"}, {"internal_note": "private"}])
def test_extra_field_blocks_text_and_matching_draft(extra, draft):
    assert reply({**TOTAL, **extra}, draft=draft) is None


@pytest.mark.parametrize("missing", TOTAL.keys())
def test_missing_field_blocks_text_and_matching_draft(missing):
    total = TOTAL.copy()
    del total[missing]
    assert reply(total) is None
    assert reply(total, draft=ZH) is None


@pytest.mark.parametrize("locale,template", [("zh-TW", ZH), ("en", EN)])
@pytest.mark.parametrize("currency,ref,price", [
    ("JPY", "v1", "JPY 7"), ("USD", "v2", "USD 0.07"), ("KWD", "v3", "KWD 0.007"),
])
def test_mapping_uses_versioned_precision(locale, template, currency, ref, price):
    total = dict(TOTAL, currency=currency, currency_scale_ref=ref)
    expected = template.replace("USD 0.07", price)
    assert reply(total, locale) == expected
    assert reply(total, locale, expected) == expected
    assert reply(dict(total, currency_scale_ref="stale"), locale, expected) is None
