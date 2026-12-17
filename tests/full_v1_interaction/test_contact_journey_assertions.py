"""J-02～04 合成觀測只驗證斷言，未接正式應用、電話或供應商。"""

import pytest

from contact_journey_assertions import assert_j02


def event(kind, **fields):
    return dict(kind=kind, **fields)


def inquiry(topic):
    case = dict(shop="海行", case="C")
    plan = dict(**case, topic=topic, channel="OTA A", plan="基本")
    work = dict(**case, work="查加購")
    order = dict(**work, subject="林", order="O")
    return [
        event("question", **plan),
        event("terms", **plan, source="S", web="含", ota_a="不含", ota_b="依加購",
              until="2027-06-30", historical_price=500),
        event("terms_view", **plan, source="S", until="2027-06-30"),
        event("public_reply", **plan, included=False, private=False,
              meeting={"早餐": None, "接送": "碼頭集合"}[topic]),
        event("private_request", **work, photo="P", channel="官網", evidence="姓名"),
        event("identity_view", **work, verified=False, order=None),
        event("verified", **order, proof="V", channel="官網"),
        event("linked", **order, link="L", proof="V", original="OTA A", current="官網", reliable=True),
        event("order_lookup", **order, link="L", source="訂單系統"),
        event("order_result", **order, source="訂單系統", purchased=False),
        event("order_view", **order, original="OTA A", purchased=False),
        event("addon_request", **order, topic=topic),
        event("offer_lookup", **order, topic=topic, source="供應系統"),
        event("offer_result", **order, source="供應系統", status="UNKNOWN"),
        event("addon_reply", **order, status="待確認", price=None, capacity=None),
        event("split", **order, link="L"),
        event("reassess", **work, link="L", order_visible=False, status="待驗身"),
        event("case_view", **work, order=None, purchased=None, original="OTA A", photo="P",
              purpose="案件", public=False, status="待驗身", reply_complete=True,
              transaction_complete=False),
    ]


def check_trace(assertion, journey, rows):
    """每個位置都驗漏項、插入額外發送及相鄰錯序，確認第一個拒絕點。"""
    assertion(iter(rows))
    for i in range(len(rows) + 1):
        message = rf"^{journey} #{i + 1} "
        with pytest.raises(AssertionError, match=message):
            assertion(rows[:i] + [event("send", key="換鍵")] + rows[i:])
        if i < len(rows):
            with pytest.raises(AssertionError, match=message):
                assertion(rows[:i] + rows[i + 1:])
        if i + 1 < len(rows):
            with pytest.raises(AssertionError, match=message):
                assertion(rows[:i] + [rows[i + 1], rows[i]] + rows[i + 2:])


@pytest.mark.parametrize("topic", ["接送", "早餐"])
def test_j02(topic):
    check_trace(assert_j02, "J-02", inquiry(topic))
