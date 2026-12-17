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


def assert_j03(events: Events) -> None:
    """純電話，已送保留與尚未執行的舊動作並存。"""
    t = _Trace("J-03", events)
    call = t.expect("phone", "shop", "case", "work", "system", verified=True)
    work = {k: call[k] for k in ("shop", "case", "work")}
    source = dict(**work, system=call["system"])
    t.expect("disclosure", **work, ai=True, recording=False, transcription="即時")
    t.expect("voice_view", **work, state="聆聽", playback=False)
    old = dict(version=1, date="12/19", people=2)
    new = dict(version=2, date="12/20", people=3)
    t.expect("request", **work, **old)
    grant = t.expect("authorized", "grant", **work, **old, action="保留")["grant"]
    key = t.expect("hold", "key", **source, **old, grant=grant)["key"]
    queued = t.expect("queued", "key", **work, **old)["key"]
    t.check(key != queued, "未送動作重用保留鍵")
    speech = t.expect("speaking", "output", **work, **old)["output"]
    t.expect("voice_view", **work, **old, state="回覆", playback=False)
    t.expect("interrupt", **work, **new)
    t.expect("stop", **work, output=speech, version=1)
    t.expect("invalidate", **work, version=1, key=queued, grant=grant)
    t.expect("voice_view", **work, **new, state="查核中", playback=False,
             key=key, hold="結果待確認", summary=True)
    lookup = dict(**source, key=key, version=1)
    t.expect("lookup", **lookup)
    t.expect("wait", **work, reason="查核原保留", spoken=True)
    result = t.expect("hold_result", "status", **lookup)["status"]
    t.check(result in ("UNKNOWN", "ABSENT", "HELD"), "舊保留結果不符")
    if result == "UNKNOWN":
        t.expect("pending_view", **work, **new, key=key, status="待查核", quote=None, complete=False)
        t.expect("lookup", **lookup)
        t.end()
        return

    target = None
    if result == "HELD":
        change = t.expect("change_policy", "reservation", "policy", **lookup, allowed=True)
        target = change["reservation"]
        t.expect("change_view", **work, reservation=target, policy=change["policy"], key=key)
    query = dict(**source, **new, change_of=target)
    t.expect("quote_lookup", **query)
    t.expect("wait", **work, reason="查詢價格與名額", spoken=True)
    t.expect("query_view", **work, **new, status="查詢中", quote=None)
    terms = dict(product="海岸半日體驗", total=3600, currency="TWD", cancellation="不可退",
                 until="12/18 18:00", available=True)
    quote = t.expect("quote_result", "quote", **query, **terms)["quote"]
    current = dict(**work, **new, change_of=target, quote=quote, **terms)
    t.expect("readback", **current, spoken=True)
    t.expect("late_quote", **source, **old)
    t.expect("quote_view", **current, consent=None, playback=False)
    for response in ("嗯", "沉默"):
        t.expect("response", **work, value=response)
        t.expect("consent_view", **work, version=2, quote=quote, accepted=False)
    proof = t.expect("spoken_consent", "proof", **current, explicit=True, click_required=False)
    t.expect("summary_view", **current, consent=proof["proof"], playback=False)
    t.end()
