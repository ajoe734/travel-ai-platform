"""J-11 週期工作。情境由演練端指定，不能由觀測到的派送推定。"""

from journey_assertions import Events, _Trace


def assert_recurring_authorization(events: Events, scenario: str) -> None:
    """既有官網成功、B 未知。下一輪只安排 A，停止後查回 B。"""
    t = _Trace("J-11 recurring", events)
    offsets = {"valid": 1, "boundary": 0, "expired": -1, "revoked": 1, "stopped": 1}
    t.check(scenario in offsets, "未指定演練情境")
    plan = t.expect("schedule", "shop", "work", "service", "grant", "revision",
                    "actor", "policy", "due", "expires", channel="A", zone="Asia/Taipei",
                    frequency="daily")
    scope = {k: plan[k] for k in ("shop", "work", "service")}
    action = {k: plan[k] for k in ("grant", "revision", "actor", "policy", "channel")}
    due = plan["due"]
    t.check(due.isascii() and due.isdecimal() and len(due) == 10 and due[0] != "0",
            "下次時間須為十位 Unix 秒")
    t.check(plan["expires"] == str(int(due) + offsets[scenario]), "授權期限與情境不符")
    web = t.expect("verified", "key", "evidence", **scope, channel="web")
    b = t.expect("unknown", "key", "evidence", **scope, channel="B")
    t.check(web["key"] != b["key"], "分項共用操作鍵")

    def view(state, next_at, *, a_key=None, result=None):
        t.expect("view", **scope, channel="A", revision=plan["revision"],
                 frequency="daily", zone=plan["zone"], next_at=next_at, state=state,
                 web_state="VERIFIED", web_key=web["key"], web_evidence=web["evidence"],
                 b_state="VERIFIED" if result else "UNKNOWN", b_key=b["key"],
                 b_evidence=b["evidence"], b_result=result, a_key=a_key, complete=False)

    view("ACTIVE", due)
    if scenario == "revoked":
        t.expect("revoked", **scope, **action, effective_at=str(int(due) - 1))
    if scenario == "stopped":
        t.expect("stop", **scope, future_only=True)
        view("STOPPED", None)

    t.expect("tick", **scope, at=due)
    a_key = None
    if scenario != "stopped":
        decision = {"valid": "ALLOW", "revoked": "REVOKED"}.get(scenario, "EXPIRED")
        t.expect("recheck", **scope, **action, at=due, expires=plan["expires"],
                 decision=decision)
        if scenario == "valid":
            a_key = t.expect("send", "key", **scope, **action, at=due)["key"]
            t.check(a_key not in (web["key"], b["key"]), "沿用已送操作鍵")
            view("ACTIVE", str(int(due) + 86400), a_key=a_key)
        else:
            view(decision, None)
        t.expect("stop", **scope, future_only=True)

    view("STOPPED", None, a_key=a_key)
    t.expect("lookup", **scope, channel="B", key=b["key"])
    late = t.expect("verified", "evidence", **scope, channel="B", key=b["key"])
    t.check(late["evidence"] not in (web["evidence"], b["evidence"]), "缺少獨立查核證據")
    view("STOPPED", None, a_key=a_key, result=late["evidence"])
    t.expect("tick", **scope, at=str(int(due) + 86400))
    view("STOPPED", None, a_key=a_key, result=late["evidence"])
    t.end()
