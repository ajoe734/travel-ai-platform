"""FV1-INTERACTION 接回點。FV1-APP 依 J-05～08 指定演練逐筆提供觀測。

shop 含租戶範圍。輸入、來源回覆、畫面與每次副作用保留原序及原識別，
含重覆回覆和換鍵重送。不得用來源推算畫面。投影欄位見相鄰測試。
"""

from journey_assertions import Events, _Trace


def _begin(t, kind, *ids, **fields):
    scope = ("shop", "case", "work", "subject")
    first = t.expect(kind, *scope, *ids, **fields)
    return {k: first[k] for k in scope}, first


def assert_j05(events: Events) -> None:
    """改日期及人數後查兩晚，按原方案核對付款、訂房與必要行前通知。"""
    t = _Trace("J-05", events)
    old = dict(version=1, arrival="2027-01-03", departure="2027-01-05", people=2)
    scope, _ = _begin(t, "request", **old, document_price=5000)
    first = t.expect("availability", "request", **scope, **old, source="PMS")["request"]
    result = t.expect("inventory", "status", **scope, **old, source="PMS", request=first)
    t.check(result["status"] in ("UNKNOWN", "SOLD_OUT"), "房況結果不符")
    status = "尚待確認" if result["status"] == "UNKNOWN" else "無房"
    t.expect("availability_view", **scope, **old, status=status, total=None)
    new = dict(**scope, version=2, arrival="2027-01-04", departure="2027-01-06", people=3)
    t.expect("revise", **new)
    query = t.expect("availability", "request", **new, source="PMS")["request"]
    t.check(query != first, "改版沿用舊查詢")
    terms = dict(**new, source="PMS", plan="家庭房含早", total=6000, currency="TWD",
                 cancellation="不可退", until="2027-01-02T18:00+08:00")
    offer = t.expect("offer", "quote", "payment", **terms, request=query, nights=2, available=True)
    t.check(offer["payment"] in ("預付", "到店付款"), "付款條件不符")
    terms.update(quote=offer["quote"], payment=offer["payment"])
    t.expect("offer_view", **terms)
    consent = t.expect("agree", "consent", **terms, valid=True)["consent"]
    key = t.expect("book", "key", **terms, consent=consent)["key"]
    booking = dict(**scope, key=key, version=2, source="PMS")
    booking["order"] = t.expect("booking_result", "order", **booking, status="PENDING")["order"]
    if offer["payment"] == "預付":
        t.expect("payment_link", **booking, route="原金流", total=6000, currency="TWD")
        t.expect("payment_result", "receipt", **booking, route="原金流", status="PAID")
        t.expect("stay_view", **booking, booking="待確認", payment="已付款", mismatch=True,
                 complete=False)

    confirmation = t.expect("confirmed", "reply", **booking, status="CONFIRMED")
    t.expect("confirmed", **booking, reply=confirmation["reply"], status="CONFIRMED")
    notice = dict(**booking, reply=confirmation["reply"], content="入住指引")
    sent = t.expect("notify", "notice", "attempt", **notice)
    t.check(sent["notice"] != key, "通知重用訂房鍵")
    notice["notice"] = sent["notice"]
    t.expect("notice_result", **notice, attempt=sent["attempt"], status="FAILED")
    paid = "已付款" if offer["payment"] == "預付" else "到店付款"
    t.expect("stay_view", **booking, booking="已確認", payment=paid, mismatch=False,
             delivery="待補送", complete=False)
    retry = t.expect("notify", "attempt", **notice)["attempt"]
    t.check(retry != sent["attempt"], "補送沿用舊嘗試識別")
    proof = t.expect("notice_result", "proof", **notice, attempt=retry, status="DELIVERED")
    t.expect("stay_view", **booking, booking="已確認", payment=paid, mismatch=False,
             delivery="已送達", proof=proof["proof"], instructions=True, complete=True)
    t.end()


def assert_j06(events: Events) -> None:
    """跨日接送，保留住宿，核對集合受影響的處理與供應回覆。"""
    t = _Trace("J-06", events)
    trip = dict(source="車行", pickup="機場", dropoff="旅宿", people=3, bags=2)
    scope, original = _begin(t, "itinerary", "order", "hotel", "activity", "grant", **trip,
                             version=1, local="2027-01-03T22:00+09:00")
    t.check(original["hotel"] != original["activity"], "分項重用識別")
    new = dict(**scope, **trip, version=2, local="2027-01-04T00:30+09:00",
               order=original["order"], hotel=original["hotel"], activity=original["activity"])
    t.expect("arrival_change", **new)
    key = t.expect("contact", "key", **new)["key"]
    t.expect("contact_result", **new, key=key, status="SENT")
    t.expect("ride_view", **new, key=key, status="等待供應商", dispatched=False,
             next_step="查核供應回覆", complete=False)

    expired = t.expect("supply", "hold", **new, key=key, status="EXPIRED")["hold"]
    query = t.expect("recheck", "request", **new, key=key, expired=expired)["request"]
    result = t.expect("supply", "status", **new, request=query)
    t.check(result["status"] in ("AVAILABLE", "UNAVAILABLE"), "重查結果不符")
    impact = dict(**new, hotel_status="已成立", deadline="2027-01-03T20:00+09:00")
    if result["status"] == "UNAVAILABLE":
        t.expect("impact_view", **impact, activity_status="無法銜接", alternative="次日集合",
                 cancellation="免費取消", complete=False)
        t.end()
        return
    offer = t.expect("hold", "hold", "terms", **new, request=query, valid=True)
    t.check(offer["hold"] != expired, "重用過期保留")
    t.check(offer["terms"] in ("加價", "原條件"), "供應條件不符")
    change = dict(**new, hold=offer["hold"], currency="JPY",
                  fee=800 if offer["terms"] == "加價" else 0)
    t.expect("impact_view", **impact, activity_status="需調整集合", fee=change["fee"],
             currency="JPY", hold=change["hold"], complete=False)
    grant = original["grant"]
    if change["fee"]:
        grant = t.expect("decision", "grant", **change, accepted=True)["grant"]
        t.check(grant != original["grant"], "加價沿用舊決定")
    sent = t.expect("adjust", "key", **change, grant=grant)
    t.check(sent["key"] != key, "異動重用詢問鍵")
    proof = t.expect("supplier_confirmation", "proof", **change, key=sent["key"],
                     status="CONFIRMED")["proof"]
    t.expect("meeting_result", **new, proof=proof, status="ADJUSTED")
    _delivery(t, new, proof, {key, sent["key"]})
    t.expect("ride_view", **new, proof=proof, status="已確認", hotel_status="已成立",
             activity_status="已調整", delivery="已送達", complete=True)
    t.end()


def _delivery(t, scope, proof, used):
    key = t.expect("notify", "key", **scope, proof=proof)["key"]
    t.check(key not in used, "通知重用操作鍵")
    t.expect("notice_result", "receipt", **scope, proof=proof, key=key, status="DELIVERED")


def assert_j07(events: Events) -> None:
    """既有場次受天候影響，正式取消後選擇替代場次。"""
    t = _Trace("J-07", events)
    slot = dict(source="活動商", session="2027-01-04T10:00+08:00", people=2, age=12)
    scope, _ = _begin(t, "capacity_lookup", **slot)
    t.expect("capacity", **scope, **slot, status="AVAILABLE", seats=2, minimum_age=10)
    t.expect("session_view", **scope, **slot, status="可參加", seats=2, minimum_age=10)
    order = dict(**scope, **slot, policy="天候免費改期")
    order["order"] = t.expect("weather", "order", **order, cancelled=False)["order"]
    t.expect("weather_view", **order, status="待確認", complete=False)


def assert_j08(events: Events) -> None:
    """查原出票操作，取回原票，換聯絡方式後補送。"""
    t = _Trace("J-08", events)
    scope, report = _begin(t, "missing_ticket", "order")
    scope["order"] = report["order"]
    proof = t.expect("verified", "proof", **scope)["proof"]
    t.expect("order_lookup", **scope, proof=proof, seller="售方")
    order = dict(**scope, seller="售方", issuer="發行方")
    sale = t.expect("order_result", "operation", "payment", **order, route="原金流")
    order["operation"] = sale["operation"]
    t.expect("issue_lookup", **order)
    issued = dict(**order, plan="單次", until="2027-01-31", status="ISSUED")
    issued["ticket"] = t.expect("issue_result", "ticket", **issued)["ticket"]
    failed = t.expect("delivery_result", "attempt", **order, ticket=issued["ticket"], status="FAILED")
    t.expect("ticket_view", **issued, delivery="待交付", usage="待查", refund=None, complete=False)
