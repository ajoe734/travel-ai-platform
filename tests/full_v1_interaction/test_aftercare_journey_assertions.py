"""J-10 合成觀測只測斷言。正式客戶端、瀏覽器、供應商與實機待母卡接回。"""

import pytest

from aftercare_journey_assertions import assert_j10


def row(kind, **fields):
    return dict(kind=kind, shop="山海", subject="旅客", case="C", work="W", **fields)


def original(goal):
    return dict(order="O", payment="P", collector="原渠道", policy="條款3", decision="D2",
                snapshot="成交版1", currency="TWD", **goal)


def change():
    order = original({})
    terms = dict(**order, date="2027-01-12", difference=200, fee=50)
    op = dict(**terms, consent="A", grant="G")
    notice = dict(**terms, key="K", result="改期已確認", notice="N")
    return [
        row("request", goal="改期"),
        row("verified", proof="V", purpose="訂單改退"),
        row("original", **order, terms="依成交版改退"),
        row("availability", **terms, available=True),
        row("change_view", **terms, total_due=250),
        row("consent", **terms, consent="A", valid=True),
        row("authorized", **op, valid=True),
        row("change", **op, key="K"),
        row("change_result", **op, key="K", evidence="E", status="CONFIRMED"),
        row("notify", **notice, attempt="1"),
        row("notice_result", **notice, attempt="1", status="DELIVERED"),
        row("work_view", **notice, delivery="已送達", complete=True),
    ]


def test_change():
    assert_j10(iter(change()))
