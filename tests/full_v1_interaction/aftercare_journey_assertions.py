"""FV1-INTERACTION 的 J-10 接回點。FV1-APP 依相鄰測試投影三組指定演練。

shop 含租戶。保留每次外送、原始識別及觀測順序，畫面須獨立採集。
金額為演練用新臺幣整元，非商家預設政策或 API 格式。
"""

from journey_assertions import Events, _Trace


def assert_j10(events: Events) -> None:
    """改期、標準取消，或超額取消併客訴與獨立 Credit。"""
    t = _Trace("J-10", events)
    ids = ("shop", "subject", "case", "work")
    request = t.expect("request", *ids, "goal")
    scope = {k: request[k] for k in ids}
    goal = request["goal"]
    t.check(goal in ("改期", "取消退300", "取消退600並申訴"), "未指定演練")
    dispute = goal == "取消退600並申訴"
    if dispute:
        complaint = t.expect("complaint", "complaint", "attachment", **scope,
                             purpose="客訴佐證", expectation="說明延誤")
        t.check(complaint["complaint"] != scope["case"], "客訴沿用案件識別")
        scope.update(complaint=complaint["complaint"])
        t.expect("call_ended", **scope)
        t.expect("case_view", **scope, status="受理中", complete=False,
                 traveler="遲到一小時", merchant="交通壅塞", fact="尚待查證",
                 attachment=complaint["attachment"], purpose="客訴佐證")

    t.expect("verified", "proof", **scope, purpose="訂單改退")
    refs = ("order", "payment", "collector", "policy", "decision", "snapshot")
    source = t.expect("original", *refs, **scope, currency="TWD", terms="依成交版改退")
    scope.update({k: source[k] for k in refs}, currency="TWD")
    if goal == "改期":
        terms = dict(**scope, date="2027-01-12", difference=200, fee=50)
        t.expect("availability", **terms, available=True)
        t.expect("change_view", **terms, total_due=250)
        op = _authorize(t, terms)
        key = t.expect("change", "key", **op)["key"]
        t.expect("change_result", "evidence", **op, key=key, status="CONFIRMED")
        _notify(t, dict(**terms, key=key, result="改期已確認"), {key}, retry=False)
    else:
        _cancel(t, scope, dispute)
    t.end()


def _authorize(t, terms):
    consent = t.expect("consent", "consent", **terms, valid=True)["consent"]
    grant = t.expect("authorized", "grant", **terms, consent=consent, valid=True)
    return dict(**terms, consent=consent, grant=grant["grant"])


def _notify(t, result, keys, retry):
    sent = t.expect("notify", "notice", "attempt", **result)
    attempt = sent["attempt"]
    t.check(sent["notice"] not in keys, "通知共用操作鍵")
    notice = dict(**result, notice=sent["notice"])
    if retry:
        t.expect("notice_result", **notice, attempt=attempt, status="FAILED")
        t.expect("work_view", **notice, delivery="待補送", complete=False)
        second = t.expect("notify", "attempt", **notice)["attempt"]
        t.check(second != attempt, "補送缺獨立嘗試")
        attempt = second
    t.expect("notice_result", **notice, attempt=attempt, status="DELIVERED")
    t.expect("work_view", **notice, delivery="已送達", complete=True)
