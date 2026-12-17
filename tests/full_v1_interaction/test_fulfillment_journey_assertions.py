"""J-05～08 合成觀測只驗斷言。正式畫面、來源與外送由 FV1-APP 收集。"""

import pytest

from fulfillment_journey_assertions import assert_j05, assert_j06, assert_j07, assert_j08


def row(kind, **fields):
    return dict(kind=kind, shop="山海", case="C", work="W", subject="S", **fields)


def stay(payment="預付"):
    old = dict(version=1, arrival="2027-01-03", departure="2027-01-05", people=2)
    new = dict(version=2, arrival="2027-01-04", departure="2027-01-06", people=3)
    terms = dict(**new, source="PMS", quote="Q", plan="家庭房含早", total=6000,
                 currency="TWD", cancellation="不可退", until="2027-01-02T18:00+08:00",
                 payment=payment)
    booking = dict(**terms, consent="A", key="B")
    order = dict(source="PMS", order="O", key="B", version=2)
    rows = [
        row("request", **old, document_price=5000),
        row("availability", **old, source="PMS", request="R1"),
        row("inventory", **old, source="PMS", request="R1", status="UNKNOWN"),
        row("availability_view", **old, status="尚待確認", total=None),
        row("revise", **new),
        row("availability", **new, source="PMS", request="R2"),
        row("offer", **terms, request="R2", nights=2, available=True),
        row("offer_view", **terms),
        row("agree", **terms, consent="A", valid=True),
        row("book", **booking),
        row("booking_result", **order, status="PENDING"),
    ]
    if payment == "預付":
        rows += [
            row("payment_link", **order, route="原金流", total=6000, currency="TWD"),
            row("payment_result", **order, route="原金流", receipt="P", status="PAID"),
            row("stay_view", **order, booking="待確認", payment="已付款", mismatch=True,
                complete=False),
        ]
    return rows


def ride():
    trip = dict(order="O", source="車行", pickup="機場", dropoff="旅宿", people=3,
                bags=2, hotel="H", activity="X")
    new = dict(**trip, version=2, local="2027-01-04T00:30+09:00")
    return [
        row("itinerary", **trip, version=1, local="2027-01-03T22:00+09:00", grant="G"),
        row("arrival_change", **new),
        row("contact", **new, key="K"),
        row("contact_result", **new, key="K", status="SENT"),
        row("ride_view", **new, key="K", status="等待供應商", dispatched=False,
            next_step="查核供應回覆", complete=False),
    ]


def activity():
    slot = dict(source="活動商", session="2027-01-04T10:00+08:00", people=2, age=12)
    order = dict(**slot, order="O", policy="天候免費改期")
    return [
        row("capacity_lookup", **slot),
        row("capacity", **slot, status="AVAILABLE", seats=2, minimum_age=10),
        row("session_view", **slot, status="可參加", seats=2, minimum_age=10),
        row("weather", **order, cancelled=False),
        row("weather_view", **order, status="待確認", complete=False),
    ]


def ticket():
    order = dict(order="O", seller="售方", issuer="發行方", operation="I")
    issued = dict(**order, ticket="T", plan="單次", until="2027-01-31", status="ISSUED")
    return [
        row("missing_ticket", order="O"),
        row("verified", order="O", proof="V"),
        row("order_lookup", order="O", proof="V", seller="售方"),
        row("order_result", **order, route="原金流", payment="P"),
        row("issue_lookup", **order),
        row("issue_result", **issued),
        row("delivery_result", **order, ticket="T", attempt="D1", status="FAILED"),
        row("ticket_view", **issued, delivery="待交付", usage="待查", refund=None, complete=False),
    ]


@pytest.mark.parametrize("check,journey,fixture,changes", [
    (assert_j05, "J-05", stay, {"complete": True}),
    (assert_j06, "J-06", ride, {"dispatched": True}),
    (assert_j07, "J-07", activity, {"kind": "reschedule"}),
    (assert_j08, "J-08", ticket, {"kind": "issue", "operation": "I2"}),
])
def test_first_rejection(check, journey, fixture, changes):
    rows = fixture()
    rows[-1].update(changes)
    with pytest.raises(AssertionError, match=rf"^{journey} #{len(rows)} "):
        check(iter(rows))


def booked(payment="預付", inventory="UNKNOWN"):
    rows = stay(payment)
    rows[2]["status"] = inventory
    if inventory == "SOLD_OUT":
        rows[3]["status"] = "無房"
    order = dict(source="PMS", order="O", key="B", version=2)
    notice = dict(**order, reply="E", content="入住指引", notice="N")
    view = dict(**order, booking="已確認", mismatch=False,
                payment="到店付款" if payment == "到店付款" else "已付款")
    return rows + [
        row("confirmed", **order, reply="E", status="CONFIRMED"),
        row("confirmed", **order, reply="E", status="CONFIRMED"),
        row("notify", **notice, attempt="D1"),
        row("notice_result", **notice, attempt="D1", status="FAILED"),
        row("stay_view", **view, delivery="待補送", complete=False),
        row("notify", **notice, attempt="D2"),
        row("notice_result", **notice, attempt="D2", status="DELIVERED", proof="P2"),
        row("stay_view", **view, delivery="已送達", proof="P2", instructions=True, complete=True),
    ]


def adjusted(fee=800, available=True):
    new = dict(order="O", source="車行", pickup="機場", dropoff="旅宿", people=3,
               bags=2, hotel="H", activity="X", version=2, local="2027-01-04T00:30+09:00")
    impact = dict(**new, hotel_status="已成立", deadline="2027-01-03T20:00+09:00")
    rows = ride() + [
        row("supply", **new, key="K", hold="old", status="EXPIRED"),
        row("recheck", **new, key="K", expired="old", request="R"),
        row("supply", **new, request="R", status="AVAILABLE" if available else "UNAVAILABLE"),
    ]
    if not available:
        return rows + [
            row("impact_view", **impact, activity_status="無法銜接", alternative="次日集合",
                cancellation="免費取消", complete=False),
        ]
    change = dict(**new, hold="new", fee=fee, currency="JPY")
    rows += [
        row("hold", **new, request="R", hold="new", terms="加價" if fee else "原條件", valid=True),
        row("impact_view", **impact, activity_status="需調整集合", fee=fee, currency="JPY",
            hold="new", complete=False),
    ]
    if fee:
        rows.append(row("decision", **change, grant="G2", accepted=True))
    return rows + [
        row("adjust", **change, grant="G2" if fee else "G", key="A"),
        row("supplier_confirmation", **change, key="A", proof="P", status="CONFIRMED"),
        row("meeting_result", **new, proof="P", status="ADJUSTED"),
        row("notify", **new, proof="P", key="N"),
        row("notice_result", **new, proof="P", key="N", receipt="D", status="DELIVERED"),
        row("ride_view", **new, proof="P", status="已確認", hotel_status="已成立",
            activity_status="已調整", delivery="已送達", complete=True),
    ]


def check_trace(check, journey, rows):
    check(iter(rows))
    for i, observed in enumerate(rows):
        before, after = rows[:i], rows[i + 1:]
        message = rf"^{journey} #{i + 1} "
        # 連續兩筆完全相同的回覆，缺一筆到第二個位置才能觀測。
        missing = i + 2 if after and after[0] == observed else i + 1
        with pytest.raises(AssertionError, match=rf"^{journey} #{missing} "):
            check(before + after)
        if after and observed != after[0]:
            with pytest.raises(AssertionError, match=message):
                check(before + [after[0], observed] + after[1:])
        for field in ("shop", "case", "work", "subject"):
            with pytest.raises(AssertionError, match=rf"^{journey} #{max(2, i + 1)} "):
                check(before + [dict(observed, **{field: "別案"})] + after)
        if observed["kind"] in ("book", "notify", "adjust", "contact", "reschedule",
                                "redeliver", "refund", "payment_link", "change_transfer"):
            for extra in (observed, dict(observed, key="換鍵")):
                with pytest.raises(AssertionError, match=rf"^{journey} #{i + 2} "):
                    check(before + [observed, extra] + after)
    with pytest.raises(AssertionError, match=rf"^{journey} #{len(rows) + 1} "):
        check(rows + [rows[-1]])


@pytest.mark.parametrize("rows", [booked(), booked("到店付款", "SOLD_OUT")])
def test_stay(rows):
    check_trace(assert_j05, "J-05", rows)


@pytest.mark.parametrize("rows", [adjusted(), adjusted(0), adjusted(available=False)])
def test_ride(rows):
    check_trace(assert_j06, "J-06", rows)
