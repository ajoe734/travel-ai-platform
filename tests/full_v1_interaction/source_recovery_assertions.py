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
