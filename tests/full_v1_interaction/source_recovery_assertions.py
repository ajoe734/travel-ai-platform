"""FV1-INTERACTION 正式入口接回點。依時間投影原始事件，欄位見相鄰測試。

畫面、來源、決策、每次呼叫與入帳各自觀測，保留重送、換鍵和額外事件。
日期以店家當地日表示。只驗指定演練，不驅動 APP 或推算畫面。
"""

from journey_assertions import Events, _Trace


def assert_j14(events: Events) -> None:
    """官網含接送方案，六月新預約限定，七月前撤回。"""
    t = _Trace("J-14", events)
    original = t.expect("source", "shop", "source", "order", "terms", version=1)
    shop, source = original["shop"], original["source"]
    scope = dict(shop=shop, source=source, plan="含接送", channel="官網",
                 audience="新預約", start="2027-06-01", until="2027-07-01",
                 advance_days=1, case_only=False)
    memory = t.expect("save", "memory", **scope)["memory"]
    t.expect("saved_view", **scope, memory=memory, ota_updated=False)
    other = t.expect("switch", "shop")["shop"]
    t.check(other != shop, "未切店")
    t.expect("memory_view", shop=other, memory=None)
    t.expect("return", shop=shop)
    rule = dict(shop=shop, source=source, memory=memory)
    for day, channel, plan, applied in (
        ("2027-05-31", "官網", "含接送", None),
        ("2027-06-01", "官網", "含接送", memory),
        ("2027-06-01", "OTA", "含接送", None),
        ("2027-06-01", "官網", "純住宿", None),
        ("2027-07-01", "官網", "含接送", None),
    ):
        # 預覽不同成立日，不推進演練時鐘。
        t.expect("preview", shop=shop, booked=day, channel=channel, plan=plan, applied=applied)

    queued = t.expect("queued", "key", **rule)["key"]
    sent = t.expect("send", "key", **rule)["key"]
    t.check(queued != sent, "未送與已送操作鍵相同")
    t.expect("revision", shop=shop, source=source, version=2, requests_access=True)
    t.expect("impact_view", **rule, queued=queued, sent=sent, version=2,
             access_expanded=False, complaint_public=False)
    t.expect("reassess", **rule, key=queued, version=2, result="CONFLICT")
    t.expect("lookup", shop=shop, key=sent)
    proof = t.expect("completed", "proof", shop=shop, key=sent)["proof"]
    history = dict(shop=shop, order=original["order"], terms=original["terms"], version=1)
    t.expect("order_view", **history)
    t.expect("withdraw", **rule, day="2027-06-10")
    t.expect("withdrawal_view", **rule, new_use=False, retained_for="訂單履約",
             queued=queued, gap="接送預約期限", sent=sent, proof=proof)
    t.expect("decision", shop=shop, booked="2027-06-11", channel="官網", plan="含接送",
             applied=None, source=None)
    t.expect("order_view", **history)
    t.end()


def assert_j16(events: Events) -> None:
    """內容更新已送出，退款待查，通知尚未送出。"""
    t = _Trace("J-16", events)
    work = t.expect("interrupted", "shop", "account", "update", "refund", "notice",
                    "read_proof", "policy")
    shop = work["shop"]
    t.check(len({work[k] for k in ("update", "refund", "notice")}) == 3, "操作鍵重用")
    jobs = dict(shop=shop, update=work["update"], refund=work["refund"], notice=work["notice"])
    t.expect("outage_view", **jobs, read=True, write=False, lookup=False, message=False)
    t.expect("connected", shop=shop, account=work["account"])
    t.expect("connected_view", **jobs, connected=True, read=True, write=False,
             lookup=False, message=False, phone=False)
    account = dict(shop=shop, account=work["account"])
    grant = t.expect("support", "grant", "audit", **account, purpose="能力查核",
                     expires_at=60, scope="read_only")["grant"]
    t.expect("scope_check", **account, grant=grant, at=10, policy=work["policy"],
             policy_valid=False, read_proof=work["read_proof"], read_valid=True)
    policy = t.expect("reevaluate", "policy", **account, valid=True)["policy"]
    t.check(policy != work["policy"], "沿用過期政策")
    lookup = t.expect("probe", "proof", **account, capability="lookup", mode="read_only",
                      grant=grant, at=20, policy=policy)["proof"]
    approval = t.expect("test_approval", "approval", **account, capability="write",
                        policy=policy)["approval"]
    write = t.expect("probe", "proof", **account, capability="write", mode="authorized_test",
                     approval=approval, policy=policy)["proof"]
    t.check(len({write, lookup, work["read_proof"]}) == 3, "能力證據混用")
    result = t.expect("source_result", "status", **account, capability="message",
                      mode="read_only", grant=grant, at=30, policy=policy)["status"]
    t.check(result in ("VERIFIED", "PARTIAL", "ERROR"), "未知來源狀態")
    ready = result == "VERIFIED"
    t.expect("capability_view", **account, read=work["read_proof"], lookup=lookup,
             write=write, message=ready, message_source=result, phone=False)
    stop = t.expect("grant_end", "reason", **account, grant=grant)["reason"]
    t.check(stop in ("EXPIRED", "REVOKED"), "未觀測期限或撤權")
    t.expect("denied", **account, grant=grant, at=60 if stop == "EXPIRED" else 31,
             reason=stop)

    # 支援權限已結束。以下為平台原有工作，以商家帳號與新政策接續。
    update = dict(**account, key=work["update"])
    refund = dict(**account, key=work["refund"])
    t.expect("lookup", **update, policy=policy, attempt=1)
    receipt = t.expect("verified", "receipt", **update)["receipt"]
    t.expect("lookup", **refund, policy=policy, attempt=1)
    t.expect("unknown", **refund)
    charge = t.expect("charge", "entry", **refund, amount=10)["entry"]
    t.expect("restart", shop=shop)
    t.expect("work_view", **jobs, receipt=receipt, refund_state="UNKNOWN",
             refund_owner="財務", notice_state="QUEUED" if ready else "BLOCKED",
             notice_owner="客服", gap=None if ready else result, complete=False)
    t.expect("lookup", **refund, policy=policy, attempt=2)
    proof = t.expect("refunded", "proof", **refund)["proof"]
    reversal = t.expect("reversal", "entry", **refund, original=charge, proof=proof,
                        amount=-10)["entry"]
    t.check(reversal != charge, "沖回覆寫原費用")
    if ready:
        t.expect("send", **account, key=work["notice"], policy=policy, attempt=1)
        t.expect("accepted", **account, key=work["notice"])
    t.expect("work_view", **jobs, receipt=receipt, refund_state="REFUNDED", refund_proof=proof,
             notice_state="AWAITING_DELIVERY" if ready else "BLOCKED",
             notice_owner="客服", gap=None if ready else result, complete=False)
    t.expect("fees_view", shop=shop, key=work["refund"], entry=charge, reversal=reversal, charges=1,
             retry_fee=0, turnover=1200, platform_income=0, notice_rate=None)
    t.end()
