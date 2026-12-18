"""J-10 合成觀測只測斷言。正式客戶端、瀏覽器、供應商與實機待母卡接回。"""

import pytest

from aftercare_journey_assertions import assert_j10


def row(kind, **fields):
    return dict(kind=kind, shop="山海", subject="旅客", case="C", work="W", **fields)


def original(**refs):
    return dict(order="O", payment="P", collector="原渠道", policy="條款3", decision="D2",
                snapshot="成交版1", currency="TWD", **refs)


def change():
    order = original()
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


def cancellation(dispute=False):
    complaint = {"complaint": "B"} if dispute else {}
    rows = [row("request", goal="取消退600並申訴" if dispute else "取消退300")]
    if dispute:
        rows.extend([
            row("complaint", **complaint, attachment="F", purpose="客訴佐證", expectation="說明延誤"),
            row("call_ended", **complaint),
            row("case_view", **complaint, status="受理中", complete=False, traveler="遲到一小時",
                merchant="交通壅塞", fact="尚待查證", attachment="F", purpose="客訴佐證"),
        ])
    order = original(**complaint)
    terms = dict(**order, refund_amount=600 if dispute else 300, credit_amount=100 if dispute else 0)
    balance = dict(**terms, paid=1000, refunded=200, available=800, limit=400, evidence="E")
    rows.extend([
        row("verified", **complaint, proof="V", purpose="訂單改退"),
        row("original", **order, terms="依成交版改退"),
        row("balance", **balance),
        row("refund_view", **balance),
    ])
    if dispute:
        rows.extend([
            row("decision_view", **terms, evidence="E", excess=200,
                options=("按上限", "本案加退"), impact="多退200"),
            row("approve", **terms, approval="個案1", excess=200, case_only=True),
        ])
        terms.update(approval="個案1")
    op = dict(**terms, consent="A", grant="G")
    refund = dict(**op, refund="R", key="K")
    rows.extend([
        row("consent", **terms, consent="A", valid=True),
        row("authorized", **op, valid=True),
        row("cancel", **op, key="X"),
        row("cancel_result", **op, key="X", evidence="取消回執", status="CONFIRMED"),
        row("refund", **refund),
        row("accepted", **refund, status="PENDING"),
        row("pending_view", **refund, cancellation="已確認", status="處理中", complete=False),
    ])
    if dispute:
        rows.extend([
            row("timeout", **refund, status="UNKNOWN"),
            row("unknown_view", **refund, status="待查核", complete=False),
            row("lookup", **refund),
        ])
    remaining = 200 if dispute else 500
    rows.append(row("refund_result", **refund, receipt="金流回執", status="SUCCEEDED",
                    available=remaining))
    result = dict(**refund, result="原路退款成功", available=remaining)
    if dispute:
        rows.extend([
            row("remedy_view", **result, complaint_status="RESOLVING", credit_status="待發放"),
            row("issue_credit", **op, credit="L", key="Y"),
            row("credit_result", **op, credit="L", key="Y", evidence="額度回執", status="ACTIVE"),
        ])
        result.update(credit="L", credit_status="已發放")
        rows.append(row("remedy_view", **result, complaint_status="RESOLVING"))
    notice = dict(**result, notice="N")
    rows.append(row("notify", **notice, attempt="1"))
    if dispute:
        rows.extend([
            row("notice_result", **notice, attempt="1", status="FAILED"),
            row("work_view", **notice, delivery="待補送", complete=False),
            row("notify", **notice, attempt="2"),
        ])
    rows.extend([
        row("notice_result", **notice, attempt="2" if dispute else "1", status="DELIVERED"),
        row("work_view", **notice, delivery="已送達", complete=True),
    ])
    if dispute:
        refs = dict(**order, refund="R", credit="L")
        follow = dict(**refs, unresolved="延誤說明", due="2027-01-13T10:00+08:00")
        rows.extend([
            row("follow_up", **follow, customer_responded=False),
            row("complaint_view", **follow, status="WAITING_CUSTOMER", resolution=None),
            row("resolve", **refs, reason="旅客確認已釐清", unresolved=(), customer_responded=True),
            row("resolved_view", **refs, status="RESOLVED", resolution="旅客確認已釐清",
                can_reopen=True),
            row("reopen", **refs, reason="時間紀錄有異", evidence="F2", request="新請求", verified=True),
            row("reopened_view", **refs, status="REOPENED", resolution=None,
                previous_resolution="旅客確認已釐清", reason="時間紀錄有異", evidence="F2",
                unresolved="新證據待查", due="2027-01-15T10:00+08:00"),
        ])
    return rows


@pytest.mark.parametrize("dispute", [False, True])
def test_cancel(dispute):
    assert_j10(iter(cancellation(dispute)))
