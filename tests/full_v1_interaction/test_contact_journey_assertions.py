"""J-02～04 合成觀測只驗證斷言，未接正式應用、電話或供應商。"""

import pytest

from contact_journey_assertions import assert_j02, assert_j03, assert_j04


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
        event("public_reply", **plan, source="S", included=False, private=False,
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


def correction(status):
    work = dict(shop="海行", case="C", work="體驗")
    source = dict(**work, system="供應商A")
    old = dict(version=1, date="12/19", people=2)
    new = dict(version=2, date="12/20", people=3)
    lookup = dict(**source, key="H", version=1)
    rows = [
        event("phone", **source, verified=True),
        event("disclosure", **work, ai=True, recording=False, transcription="即時"),
        event("voice_view", **work, state="聆聽", playback=False),
        event("request", **work, **old),
        event("authorized", **work, **old, grant="G", action="保留"),
        event("hold", **source, **old, key="H", grant="G"),
        event("queued", **work, **old, key="Q"),
        event("speaking", **work, **old, output="S"),
        event("voice_view", **work, **old, state="回覆", playback=False),
        event("interrupt", **work, **new),
        event("stop", **work, output="S", version=1),
        event("invalidate", **work, version=1, key="Q", grant="G"),
        event("voice_view", **work, **new, state="查核中", playback=False,
              key="H", hold="結果待確認", summary=True),
        event("lookup", **lookup),
        event("wait", **work, reason="查核原保留", spoken=True),
        event("hold_result", **lookup, status=status),
    ]
    if status == "UNKNOWN":
        return rows + [
            event("pending_view", **work, **new, key="H", status="待查核", quote=None, complete=False),
            event("lookup", **lookup),
        ]
    if status == "HELD":
        rows.extend([
            event("change_policy", **lookup, reservation="R", policy="P", allowed=True),
            event("change_view", **work, reservation="R", policy="P", key="H"),
        ])
    target = {"HELD": "R", "ABSENT": None}[status]
    terms = dict(**new, change_of=target, quote="報價2", product="海岸半日體驗",
                 total=3600, currency="TWD", cancellation="不可退", until="12/18 18:00",
                 available=True)
    return rows + [
        event("quote_lookup", **source, **new, change_of=target),
        event("wait", **work, reason="查詢價格與名額", spoken=True),
        event("query_view", **work, **new, status="查詢中", quote=None),
        event("quote_result", **source, **terms),
        event("readback", **work, **terms, spoken=True),
        event("late_quote", **source, **old, quote="報價1"),
        event("quote_view", **work, **terms, consent=None, playback=False),
        event("response", **work, value="嗯"),
        event("consent_view", **work, version=2, quote="報價2", accepted=False),
        event("response", **work, value="沉默"),
        event("consent_view", **work, version=2, quote="報價2", accepted=False),
        event("spoken_consent", **work, **terms, proof="V", explicit=True, click_required=False),
        event("summary_view", **work, **terms, consent="V", playback=False),
    ]


@pytest.mark.parametrize("status", ["HELD", "ABSENT", "UNKNOWN"])
def test_j03(status):
    check_trace(assert_j03, "J-03", correction(status))


def redial(method):
    case = dict(shop="海行", case="C")
    details = dict(**case, work="W", request="需求1", consent="V", system="PMS")
    pending = dict(**details, key="K", status="UNKNOWN", refund="F", reply="T")
    route = dict(**case, call="重撥", transfer="X")
    rows = [
        event("authorized", **details, subject="林", call="初次", refund="F", reply="T", action="預訂"),
        event("send", **details, key="K", action="預訂"),
        event("disconnect", **case, call="初次"),
        event("disconnect_view", **pending, call="初次", state="通話已斷線", complete=False),
        event("lookup", **case, work="W", system="PMS", key="K"),
        event("lookup_result", **case, work="W", system="PMS", key="K", status="UNKNOWN"),
        event("redial", shop="海行", call="重撥"),
        event("caller_view", shop="海行", call="重撥", case=None, private=False),
        event("verified", **case, call="重撥", subject="林", proof="V2"),
        event("resume", **pending, call="重撥", confirmed="已送出", unresolved="訂位結果"),
        event("human_request", **case, call="重撥"),
        event("transfer", **route),
        event("accepted", **route, source="電話系統"),
        event("transfer_view", **route, state="等待接手", owner="AI"),
        event("brief", **pending, call="重撥", transfer="X", agent="王", eligible=True),
    ]
    if method is None:
        rows.extend([
            event("transfer_result", **route, source="電話系統", agent="王", status="CONNECTED"),
            event("transfer_view", **route, state="等待接手", owner="AI"),
            event("granted", **route, agent="王", source="控制權服務"),
            event("transfer_view", **route, state="人員已接手", owner="王", ai_can_send=False),
        ])
    else:
        policy = dict(grant="聯絡同意", duty="早班", owner="值班主管", method=method)
        rows.extend([
            event("transfer_result", **route, source="電話系統", agent="王", status="NO_ANSWER"),
            event("end_transfer", **route),
            event("contact_policy", **case, **policy, subject="林", valid=True),
            event("todo", **case, **policy, work="T", status="待處理"),
            event("followup_view", **route, work="T", owner="值班主管", method=method,
                  minutes=None, state="無人接聽", taken=False),
        ])
    return rows + [event("case_view", **pending, complete=False, resolved=False)]


@pytest.mark.parametrize("method", [None, "回撥", "原渠道回覆"])
def test_j04(method):
    check_trace(assert_j04, "J-04", redial(method))


@pytest.mark.parametrize(("check", "rows", "kind", "changes"), [
    (assert_j02, inquiry("早餐"), "public_reply", dict(included=True)),
    (assert_j02, inquiry("接送"), "terms_view", dict(source="官網")),
    (assert_j02, inquiry("接送"), "identity_view", dict(order="O")),
    (assert_j02, inquiry("接送"), "verified", dict(proof=" ")),
    (assert_j02, inquiry("接送"), "linked", dict(reliable=False)),
    (assert_j02, inquiry("接送"), "order_lookup", dict(subject="他人")),
    (assert_j02, inquiry("接送"), "order_result", dict(shop="他店")),
    (assert_j02, inquiry("接送"), "order_view", dict(case="新案")),
    (assert_j02, inquiry("接送"), "addon_reply", dict(price=500)),
    (assert_j02, inquiry("接送"), "addon_reply", dict(capacity=1)),
    (assert_j02, inquiry("接送"), "reassess", dict(work="其他")),
    (assert_j02, inquiry("接送"), "case_view", dict(order="O")),
    (assert_j02, inquiry("接送"), "case_view", dict(public=True)),
    (assert_j02, inquiry("接送"), "case_view", dict(transaction_complete=True)),
    (assert_j03, correction("HELD"), "stop", dict(output="不同輸出")),
    (assert_j03, correction("HELD"), "invalidate", dict(key="H")),
    (assert_j03, correction("HELD"), "hold_result", dict(system="其他")),
    (assert_j03, correction("HELD"), "change_policy", dict(allowed=False)),
    (assert_j03, correction("HELD"), "quote_lookup", dict(change_of=None)),
    (assert_j03, correction("ABSENT"), "quote_lookup", dict(people=2)),
    (assert_j03, correction("ABSENT"), "wait", dict(spoken=False)),
    (assert_j03, correction("ABSENT"), "readback", dict(total=2400)),
    (assert_j03, correction("ABSENT"), "quote_view", dict(version=1)),
    (assert_j03, correction("ABSENT"), "late_quote", dict(quote="報價2")),
    (assert_j03, correction("ABSENT"), "quote_view", dict(quote="報價1")),
    (assert_j03, correction("ABSENT"), "consent_view", dict(accepted=True)),
    (assert_j03, correction("ABSENT"), "spoken_consent", dict(explicit=False)),
    (assert_j03, correction("ABSENT"), "spoken_consent", dict(quote="報價1")),
    (assert_j03, correction("HELD"), "spoken_consent", dict(version=1)),
    (assert_j03, correction("HELD"), "spoken_consent", dict(click_required=True)),
    (assert_j03, correction("HELD"), "summary_view", dict(playback=True)),
    (assert_j03, correction("UNKNOWN"), "pending_view", dict(complete=True)),
    (assert_j04, redial(None), "disconnect_view", dict(consent="失效版")),
    (assert_j04, redial(None), "lookup", dict(key="新鍵")),
    (assert_j04, redial(None), "caller_view", dict(private=True)),
    (assert_j04, redial(None), "verified", dict(subject="他人")),
    (assert_j04, redial(None), "resume", dict(case="另案")),
    (assert_j04, redial(None), "transfer_view", dict(state="人員已接手")),
    (assert_j04, redial(None), "brief", dict(agent="AI")),
    (assert_j04, redial(None), "transfer_result", dict(source="轉接請求")),
    (assert_j04, redial(None), "granted", dict(agent="其他人")),
    (assert_j04, redial("回撥"), "contact_policy", dict(valid=False)),
    (assert_j04, redial("原渠道回覆"), "todo", dict(method="回撥")),
    (assert_j04, redial("回撥"), "todo", dict(duty="晚班")),
    (assert_j04, redial("回撥"), "followup_view", dict(minutes=5)),
    (assert_j04, redial("回撥"), "followup_view", dict(taken=True)),
    (assert_j04, redial("回撥"), "case_view", dict(refund=None)),
    (assert_j04, redial("回撥"), "case_view", dict(resolved=True)),
])
def test_wrong_observation(check, rows, kind, changes):
    i = next(i for i, row in enumerate(rows) if row["kind"] == kind)
    with pytest.raises(AssertionError, match=rf" #{i + 1} "):
        check(rows[:i] + [rows[i] | changes] + rows[i + 1:])


@pytest.mark.parametrize(("check", "rows", "action", "after"), [
    (assert_j02, inquiry("接送"), "order_lookup", "split"),
    (assert_j03, correction("UNKNOWN"), "hold", "hold_result"),
    (assert_j04, redial(None), "send", "disconnect"),
    (assert_j04, redial("回撥"), "transfer", "end_transfer"),
])
def test_replay(check, rows, action, after):
    sent = next(row for row in rows if row["kind"] == action)
    i = next(i for i, row in enumerate(rows) if row["kind"] == after) + 1
    for repeat in (sent, sent | {"key": "新鍵"}):
        with pytest.raises(AssertionError, match=rf" #{i + 1} "):
            check(rows[:i] + [repeat] + rows[i:])


def test_connected_without_control():
    rows = redial(None)
    i = next(i for i, row in enumerate(rows) if row["kind"] == "transfer_result") + 1
    rows[i] = rows[i] | dict(state="人員已接手", owner="王")
    with pytest.raises(AssertionError, match=rf"J-04 #{i + 1} transfer_view.state"):
        assert_j04(rows)
