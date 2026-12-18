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
    conditions = dict(service_date="2027-01-10", terms="改期費50，取消依餘額",
                      as_of="2027-01-05T09:00+08:00")
    source = t.expect("original", *refs, **scope, currency="TWD", **conditions)
    scope.update({k: source[k] for k in refs}, currency="TWD")
    t.expect("original_view", **scope, **conditions)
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


def _cancel(t, scope, dispute):
    terms = dict(**scope, refund_amount=600 if dispute else 300, credit_amount=100 if dispute else 0)
    balance = dict(**terms, paid=1000, refunded=200, available=800, limit=400)
    proof = t.expect("balance", "evidence", **balance)["evidence"]
    t.expect("refund_view", **balance, evidence=proof)
    if dispute:
        t.expect("decision_view", **terms, evidence=proof, excess=200,
                 options=("按上限", "本案加退"), impact="多退200")
        approval = t.expect("approve", "approval", **terms, excess=200, case_only=True)
        terms.update(approval=approval["approval"])
    op = _authorize(t, terms)
    cancel = t.expect("cancel", "key", **op)["key"]
    t.expect("cancel_result", "evidence", **op, key=cancel, status="CONFIRMED")
    sent = t.expect("refund", "refund", "key", **op)
    keys = {cancel, sent["key"]}
    t.check(len(keys) == 2, "退款沿用取消鍵")
    refund = dict(**op, refund=sent["refund"], key=sent["key"])
    t.expect("accepted", **refund, status="PENDING")
    t.expect("pending_view", **refund, cancellation="已確認", status="處理中", complete=False)
    if dispute:
        t.expect("timeout", **refund, status="UNKNOWN")
        t.expect("unknown_view", **refund, status="待查核", complete=False)
        t.expect("lookup", **refund)
    remaining = 200 if dispute else 500
    t.expect("refund_result", "receipt", **refund, status="SUCCEEDED", available=remaining)
    result = dict(**refund, result="原路退款成功", available=remaining)
    if dispute:
        t.expect("remedy_view", **result, complaint_status="RESOLVING", credit_status="待發放")
        credit = t.expect("issue_credit", "credit", "key", **op)
        t.check(credit["credit"] != sent["refund"] and credit["key"] not in keys,
                "Credit 與退款須獨立")
        keys.add(credit["key"])
        t.expect("credit_result", "evidence", **op, credit=credit["credit"],
                 key=credit["key"], status="ACTIVE")
        result.update(credit=credit["credit"], credit_status="已發放")
        t.expect("remedy_view", **result, complaint_status="RESOLVING")
    _notify(t, result, keys, retry=dispute)
    if dispute:
        _complaint(t, dict(**scope, refund=sent["refund"], credit=credit["credit"]))


def _complaint(t, refs):
    follow = dict(**refs, unresolved="延誤說明", due="2027-01-13T10:00+08:00")
    t.expect("follow_up", **follow, customer_responded=False)
    t.expect("complaint_view", **follow, status="WAITING_CUSTOMER", resolution=None)
    reason = t.expect("resolve", "reason", **refs, unresolved=(), customer_responded=True)["reason"]
    t.expect("resolved_view", **refs, status="RESOLVED", resolution=reason, can_reopen=True)
    reopened = t.expect("reopen", "reason", "evidence", "request", **refs, verified=True)
    t.expect("reopened_view", **refs, status="REOPENED", resolution=None,
             previous_resolution=reason, reason=reopened["reason"], evidence=reopened["evidence"],
             unresolved="新證據待查", due="2027-01-15T10:00+08:00")
