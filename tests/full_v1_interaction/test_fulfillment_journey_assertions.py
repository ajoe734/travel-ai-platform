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
