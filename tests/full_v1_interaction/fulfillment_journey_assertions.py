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
    t.expect("supply_terms", **change, request=query)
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
    _delivery(t, dict(**new, proof=proof), {key, sent["key"]})
    t.expect("ride_view", **new, proof=proof, status="已確認", hotel_status="已成立",
             activity_status="已調整", delivery="已送達", complete=True)
    t.end()


def _delivery(t, scope, used):
    key = t.expect("notify", "key", **scope)["key"]
    t.check(key not in used, "通知重用操作鍵")
    t.expect("notice_result", "receipt", **scope, key=key, status="DELIVERED")


def assert_j07(events: Events) -> None:
    """既有場次受天候影響，正式取消後選擇替代場次。"""
    t = _Trace("J-07", events)
    slot = dict(source="活動商", session="2027-01-04T10:00+08:00", people=2, age=12)
    scope, _ = _begin(t, "capacity_lookup", **slot)
    status = t.expect("capacity", "status", **scope, **slot)["status"]
    t.check(status in ("FAILED", "FULL", "AVAILABLE"), "場次結果不符")
    if status != "AVAILABLE":
        label, seats = ("查詢失敗", None) if status == "FAILED" else ("額滿", 0)
        t.expect("session_view", **scope, **slot, status=label, seats=seats, complete=False)
        t.end()
        return
    t.expect("conditions", **scope, **slot, seats=2, minimum_age=10)
    t.expect("session_view", **scope, **slot, status="可參加", seats=2, minimum_age=10)
    order = dict(**scope, **slot, policy="天候免費改期")
    order["order"] = t.expect("weather", "order", **order, cancelled=False)["order"]
    t.expect("weather_view", **order, status="待確認", complete=False)

    cancellation = t.expect("weather", "evidence", **order, cancelled=True)["evidence"]
    t.expect("weather_view", **order, evidence=cancellation, status="已取消", complete=False)
    option = dict(**order, evidence=cancellation, replacement="2027-01-05T10:00+08:00",
                  content="原行程", fee=0, currency="TWD")
    t.expect("options_view", **option, status="等待選擇", complete=False)
    choice = t.expect("select", "choice", **option)["choice"]
    selected = dict(**option, choice=choice)
    request = t.expect("recheck", "request", **selected)["request"]
    offer = t.expect("replacement_result", "offer", **selected, request=request,
                     valid=True, seats=2, minimum_age=10)["offer"]
    key = t.expect("reschedule", "key", **selected, offer=offer)["key"]
    proof = t.expect("rescheduled", "proof", **selected, key=key, offer=offer,
                     status="CONFIRMED")["proof"]
    linked = t.expect("linked", "transfer", "ticket", "exception", **selected, proof=proof)
    works = [linked[k] for k in ("work", "transfer", "ticket", "exception")]
    t.check(len(set(works)) == 4, "關聯工作識別重用")
    # 額外補償另案交決策者，標準改期仍繼續。
    t.expect("escalate", **selected, exception=linked["exception"], reason="政策外補償",
             role="有權決策人")
    services = dict(**selected, proof=proof, transfer=linked["transfer"], ticket=linked["ticket"])
    transfer = t.expect("change_transfer", "key", **services)["key"]
    t.check(transfer != key, "接送重用改期鍵")
    t.expect("transfer_result", **services, key=transfer, status="CONFIRMED")
    t.expect("activity_view", **services, transport="已確認", admission="待查核", complete=False)
    t.expect("ticket_result", "receipt", **services, status="VALID")
    _delivery(t, services, {key, transfer})
    t.expect("activity_view", **services, transport="已確認", admission="已確認",
             delivery="已送達", complete=True)
    t.end()


def assert_j08(events: Events, *, contact_authorized: bool | None = None,
               cancel: bool = False) -> None:
    """換聯絡方式後補送或停留；分支由演練指定，不能由觀測結果決定。"""
    t = _Trace("J-08", events)
    t.check(not (contact_authorized is False and cancel), "未獲授權補送不可接續取消退款演練")
    scope, report = _begin(t, "missing_ticket", "order")
    scope["order"] = report["order"]
    proof = t.expect("verified", "proof", **scope)["proof"]
    t.expect("order_lookup", **scope, proof=proof, seller="售方")
    order = dict(**scope, seller="售方", issuer="發行方")
    sale = t.expect("order_result", "operation", "payment", **order, route="原金流")
    order["operation"] = sale["operation"]
    t.expect("issue_lookup", **order)
    state = t.expect("issue_status", "status", **order)["status"]
    t.check(state in ("UNKNOWN", "NOT_ISSUED", "ISSUED"), "出票結果不符")
    if state != "ISSUED":
        t.check(contact_authorized is None, "未出票情境不得指定聯絡方式授權")
        t.check(not cancel, "取消演練缺少已發行原票")
        label = "待查核" if state == "UNKNOWN" else "未出票"
        t.expect("ticket_view", **order, status=label, ticket=None, delivery=None,
                 usage=None, refund=None, complete=False)
        if state == "UNKNOWN":
            t.expect("reconcile", **order)
        t.end()
        return
    t.check(type(contact_authorized) is bool, "未指定聯絡方式授權情境")
    issued = dict(**order, plan="單次", until="2027-01-31", issuance="ISSUED")
    issued["ticket"] = t.expect("issue_result", "ticket", **issued)["ticket"]
    failed = t.expect("delivery_result", "attempt", **order, ticket=issued["ticket"], status="FAILED")
    t.expect("ticket_view", **issued, delivery="待交付", usage="待查", refund=None, complete=False)
    credential = t.expect("retrieve", "credential", **issued)["credential"]
    change = t.expect("change_contact", "recipient", "contact", **scope)
    target = dict(**issued, recipient=change["recipient"], contact=change["contact"], channel="電郵")
    if not contact_authorized:
        t.expect("verify_contact", **target, allowed=False)
        t.expect("ticket_view", **target, delivery="待確認", usage="待查", refund=None,
                 complete=False)
        t.end()
        return
    verified = t.expect("verify_contact", "verification", **target, allowed=True)["verification"]
    t.check(verified != proof, "新地址沿用查單驗身證據")
    send = dict(**target, credential=credential, verification=verified)
    sent = t.expect("redeliver", "key", "attempt", **send)
    t.check(sent["attempt"] != failed["attempt"] and sent["key"] != order["operation"],
            "補送重用舊嘗試或出票鍵")
    delivery = dict(**send, attempt=sent["attempt"], key=sent["key"])
    t.expect("delivery_view", **delivery, status="補送中", complete=False)
    receipt = t.expect("delivery_result", "receipt", **delivery, status="DELIVERED")["receipt"]
    ticket = dict(**target, delivery="已送達", receipt=receipt)
    t.expect("ticket_view", **ticket, usage="待查", refund=None, complete=True)
    if cancel:
        t.expect("cancel_request", **issued)
        usage = dict(**issued, redemption="核銷方")
        t.expect("usage_lookup", **usage)
        result = t.expect("usage_result", "usage", **usage, policy="未用可全退")["usage"]
        t.check(result in ("UNUSED", "PARTIAL", "USED"), "核銷結果不符")
        if result != "UNUSED":
            t.expect("ticket_view", **ticket, usage=result, refund="待人工處理", complete=False)
        else:
            refund = dict(**issued, payment=sale["payment"], route="原金流", usage=result,
                          policy="未用可全退")
            key = t.expect("refund", "key", **refund)["key"]
            t.check(key not in (sent["key"], order["operation"]), "退款重用操作鍵")
            state = t.expect("refund_result", "status", "reference", **refund, key=key)
            t.check(state["status"] in ("PENDING", "REFUNDED"), "退款結果不符")
            done = state["status"] == "REFUNDED"
            t.expect("ticket_view", **ticket, usage=result, reference=state["reference"],
                     refund="已退款" if done else "外部處理中", complete=done)
    t.end()
