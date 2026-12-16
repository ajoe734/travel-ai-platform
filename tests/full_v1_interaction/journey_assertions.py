"""FV1-INTERACTION 接回點，依 google-design-specification.md 的指定情境驗證。

將一次演練的輸入、來源回應、畫面與所有對外發送依觀測順序投影成 dict。
欄位見相鄰測試。保留原始識別與每次副作用（含換鍵重送），不得去重或
由後端結果推算畫面。只取指定檢查點的畫面，略去無關渲染與遙測。
這些是特定演練的斷言，不負責驅動操作或產生狀態。
"""

from collections.abc import Iterable, Mapping

Events = Iterable[Mapping[str, object]]


class _Trace:
    def __init__(self, journey: str, events: Events):
        self.journey = journey
        self.events = iter(events)
        self.index = 0

    def check(self, condition, message):
        if not condition:
            raise AssertionError(f"{self.journey} #{self.index} {message}")

    def expect(self, kind, *ids, **fields):
        self.index += 1
        event = next(self.events, None)
        self.check(isinstance(event, Mapping), f"缺少 {kind}")
        self.check(event.get("kind") == kind, f"預期 {kind}，收到 {event.get('kind')}")
        self.check(set(event) == {"kind", *ids, *fields}, f"{kind} 欄位不符")
        for key, expected in fields.items():
            value = event[key]
            self.check(type(value) is type(expected) and value == expected,
                       f"{kind}.{key} 預期 {expected!r}，收到 {value!r}")
        for key in ids:
            self.check(isinstance(event[key], str) and event[key].strip(), f"{kind}.{key} 缺識別")
        return event

    def end(self):
        self.index += 1
        sentinel = object()
        self.check(next(self.events, sentinel) is sentinel, "多餘事件或重送")


def assert_j01(events: Events) -> None:
    """A → B → A。跨店與同店晚到的來源資料都不得改變可見資料或操作範圍。"""
    t = _Trace("J-01", events)
    first = t.expect("open", "shop", "request", "grant")
    a = first["shop"]
    stale = t.expect("refresh", "request", shop=a)["request"]
    other = t.expect("switch", "shop", "request", "grant")
    b = other["shop"]
    t.check(a != b and first["grant"] != other["grant"], "兩店須有獨立範圍")
    t.check(len({first["request"], other["request"], stale}) == 3, "請求識別重用")
    t.expect("late", shop=a, request=first["request"])
    t.expect("view", shop=b, source_shop=b, applied=None, grant=other["grant"])
    t.expect("expired", shop=a, grant=first["grant"])
    back = t.expect("return", "request", shop=a)
    t.check(back["request"] not in (first["request"], other["request"], stale), "返回重用舊請求")
    t.expect("view", shop=a, source_shop=a, applied=None, grant=None)
    t.expect("late", shop=b, request=other["request"])
    t.expect("view", shop=a, source_shop=a, applied=None, grant=None)
    t.expect("result", shop=a, request=back["request"])
    t.expect("view", shop=a, source_shop=a, applied=back["request"], grant=None)
    t.expect("late", shop=a, request=stale)
    t.expect("view", shop=a, source_shop=a, applied=back["request"], grant=None)
    t.expect("denied", shop=a, grant=first["grant"])
    t.end()


def assert_j11(events: Events) -> None:
    """同一工作雙擊提交，查回 B，人工回報 C，停止未執行部分。"""
    t = _Trace("J-11", events)
    work = t.expect("submit", "work")["work"]
    t.expect("submit", work=work)
    keys = {}
    for _ in range(3):
        sent = t.expect("send", "channel", "key", work=work)
        channel = sent["channel"]
        t.check(channel in ("web", "A", "B"), "無寫入能力")
        t.check(channel not in keys and sent["key"] not in keys.values(), "重複發送或操作鍵")
        keys[channel] = sent["key"]
    t.expect("verified", "evidence", channel="web", key=keys["web"])
    t.expect("pending", channel="A", key=keys["A"])
    t.expect("unknown", channel="B", key=keys["B"])
    t.expect("capability", channel="C", writable=False)

    def progress(count, b, c):
        t.expect("view", work=work, verified=count, total=4, complete=False,
                 channels={"web": "VERIFIED", "A": "PENDING", "B": b, "C": c})

    progress(1, "UNKNOWN", "NO_WRITE")
    t.expect("lookup", channel="B", key=keys["B"])
    t.expect("verified", "evidence", channel="B", key=keys["B"])
    progress(2, "VERIFIED", "NO_WRITE")
    t.expect("reported", channel="C", work=work)
    progress(2, "VERIFIED", "REPORTED_UNVERIFIED")
    t.expect("stop", work=work, future_only=True)
    progress(2, "VERIFIED", "REPORTED_UNVERIFIED")
    t.end()


def assert_j15(events: Events) -> None:
    """同案兩人競爭，勝方處理後交還，AI 讀回人工版本再接續新操作。"""
    t = _Trace("J-15", events)
    old = t.expect("send", "operation", "key", actor="AI")
    t.expect("unknown", key=old["key"])
    winner = t.expect("claim", "actor", "request")
    loser = t.expect("claim", "actor", "request", "draft")
    owner = winner["actor"]
    t.check(len({"AI", owner, loser["actor"]}) == 3 and winner["request"] != loser["request"],
            "接手人或請求識別重複")
    for claim in (winner, loser):
        t.expect("view", actor=claim["actor"], state="ACQUIRING", can_send=False)
    t.expect("granted", actor=owner, request=winner["request"])
    t.expect("view", actor=owner, state="OWNED", can_send=True)
    t.expect("conflict", actor=loser["actor"], request=loser["request"], owner=owner)
    t.expect("view", actor=loser["actor"], state="CONFLICT", owner=owner,
             draft=loser["draft"], can_send=False, reason="ALREADY_OWNED")
    t.expect("lookup", key=old["key"])
    t.expect("verified", "evidence", key=old["key"])
    version = t.expect("manual", "version", actor=owner)["version"]
    handback = t.expect("handback", "request", actor=owner)["request"]
    t.check(handback not in (winner["request"], loser["request"]), "交回重用請求")
    t.expect("granted", request=handback, actor="AI")
    t.expect("readback", version=version)
    new = t.expect("send", "operation", "key", actor="AI", base_version=version)
    t.check(new["operation"] != old["operation"] and new["key"] != old["key"], "舊操作重送")
    t.end()
