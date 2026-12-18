"""以暫存 TZif 模擬主機別名，透過正式成交回覆入口驗證。"""
from datetime import date
from importlib.resources import files
from pathlib import Path
import zoneinfo

import pytest

from services.conversations.handoff import AiOutput, HandoffState
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink
from services.conversations.outbound import OrderTerms, ReplyAccess, prepare_reply


@pytest.fixture
def isolated_zones(tmp_path):
    original = zoneinfo.TZPATH
    for key in ("UTC", "Asia/Taipei"):
        source = next((Path(root, key) for root in original if Path(root, key).is_file()), None)
        if source is None:
            source = files("tzdata.zoneinfo").joinpath(*key.split("/"))
        target = tmp_path / key
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(source.read_bytes())
    for alias in ("localtime", "posixrules", "posix/localtime", "right/localtime"):
        target = tmp_path / alias
        target.parent.mkdir(exist_ok=True)
        target.write_bytes((tmp_path / "UTC").read_bytes())

    keys = [str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()]
    zoneinfo.ZoneInfo.clear_cache(only_keys=keys)
    try:
        zoneinfo.reset_tzpath([tmp_path])
        yield
    finally:
        zoneinfo.reset_tzpath(original)
        zoneinfo.ZoneInfo.clear_cache(only_keys=keys)


@pytest.mark.usefixtures("isolated_zones")
@pytest.mark.parametrize("with_draft", [False, True])
@pytest.mark.parametrize("locale,template", [
    ("zh-TW", "日期：2026-12-22 ({})。訂單總額：TWD 2480.00。集合點：大廳。限制：不可退款、不含餐食。"),
    ("en", "Date: 2026-12-22 ({}). Order total: TWD 2480.00. Meeting point: Lobby. "
           "Restrictions: Non-refundable, Meals excluded."),
], ids=["zh-TW", "en"])
@pytest.mark.parametrize("zone,allowed", [
    ("localtime", False), ("posixrules", False), ("posix/localtime", False),
    ("right/localtime", False), ("Asia/Taipei", True), ("UTC", True),
])
def test_order_timezone(locale, template, zone, allowed, with_draft):
    assert zoneinfo.ZoneInfo(zone).key == zone
    subject = Subject("tenant", "web", "guest")
    resolver = IdentityResolver(
        lambda s: VerifiedLink(s, "traveler", "proof"),
        lambda *args: CaseView("tenant", "case", "traveler", ("order",), ("work",)),
    )
    total = {"currency": "TWD", "currency_scale_ref": "v1", "amount_minor_units": "248000"}
    terms = OrderTerms("tenant", "case", "traveler", "order", date(2026, 12, 22),
                       zone, total, "LOBBY", ("NON_REFUNDABLE", "NO_MEALS"))
    draft = template.format(zone)
    result = prepare_reply(
        subject=subject, output=AiOutput("tenant", "case", "REPLY", "turn", 0),
        access=ReplyAccess(resolver, HandoffState), locale=locale, purpose="ORDER_TERMS",
        order_id="order", read_terms=lambda *args: terms, scale_for=lambda *args: 2,
        draft=draft if with_draft else None,
    )
    assert result == (draft if allowed else None)
