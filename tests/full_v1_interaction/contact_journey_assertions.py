"""FV1-INTERACTION 由 FV1-APP 接回 J-02～04 的指定演練，欄位見相鄰測試。

按原序提供輸入、來源、每次外送（含重試）、口語與畫面觀測，禁止去重或
依來源推算顯示。shop 是租戶內店家範圍，case、work 分別識別案件與責任。
"""

from journey_assertions import Events, _Trace


def assert_j02(events: Events) -> None:
    """OTA A 基本方案，跨渠道續查，加購查無正式結果，拆分誤連身分。"""
    t = _Trace("J-02", events)
    ask = t.expect("question", "shop", "case", "topic", channel="OTA A", plan="基本")
    t.check(ask["topic"] in ("接送", "早餐"), "方案項目不符")
    case = dict(shop=ask["shop"], case=ask["case"])
    plan = dict(**case, topic=ask["topic"], channel="OTA A", plan="基本")
    source = t.expect("terms", "source", **plan, web="含", ota_a="不含", ota_b="依加購",
                      until="2027-06-30", historical_price=500)
    t.expect("terms_view", **plan, source=source["source"], until="2027-06-30")
    t.expect("public_reply", **plan, included=False, private=False,
             meeting="碼頭集合" if ask["topic"] == "接送" else None)
    request = t.expect("private_request", "work", "photo", **case, channel="官網", evidence="姓名")
    work = dict(**case, work=request["work"])
    t.expect("identity_view", **work, verified=False, order=None)
    verified = t.expect("verified", "subject", "order", "proof", **work, channel="官網")
    identity = dict(**work, subject=verified["subject"], order=verified["order"])
    link = t.expect("linked", "link", **identity, proof=verified["proof"], original="OTA A",
                    current="官網", reliable=True)["link"]
    t.expect("order_lookup", **identity, link=link, source="訂單系統")
    t.expect("order_result", **identity, source="訂單系統", purchased=False)
    t.expect("order_view", **identity, original="OTA A", purchased=False)
    t.expect("addon_request", **identity, topic=ask["topic"])
    t.expect("offer_lookup", **identity, topic=ask["topic"], source="供應系統")
    t.expect("offer_result", **identity, source="供應系統", status="UNKNOWN")
    t.expect("addon_reply", **identity, status="待確認", price=None, capacity=None)
    t.expect("split", **identity, link=link)
    t.expect("reassess", **work, link=link, order_visible=False, status="待驗身")
    t.expect("case_view", **work, order=None, purchased=None, original="OTA A",
             photo=request["photo"], purpose="案件", public=False, status="待驗身",
             reply_complete=True, transaction_complete=False)
    t.end()
