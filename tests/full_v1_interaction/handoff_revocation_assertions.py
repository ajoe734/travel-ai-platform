"""J-15 接手後撤權。收集方式見 full-v1-interaction-contract.md。"""

from journey_assertions import Events, _Trace


def assert_handoff_revocation(events: Events) -> None:
    """撤權後隔離原處理者，由另一位有權人員核對來源後接續剩餘操作。"""
    t = _Trace("J-15 revoke", events)
    sent = t.expect("send", "shop", "work", "grant", "operation", "key", actor="AI")
    scope = dict(shop=sent["shop"], work=sent["work"])
    original = dict(**scope, actor="AI", grant=sent["grant"],
                    operation=sent["operation"], key=sent["key"])
    t.expect("unknown", **original)
    claim = t.expect("claim", "actor", "request", "operation", "key", **scope)
    t.check(claim["actor"] != "AI", "須由人員接手")
    t.check(claim["operation"] != sent["operation"] and claim["key"] != sent["key"],
            "未完操作重用已送識別")
    pending = dict(**scope, operation=claim["operation"], key=claim["key"])
    person = dict(**pending, actor=claim["actor"])
    t.expect("view", **person, state="ACQUIRING", request=claim["request"],
             can_send=False, grant=None)
    grant = t.expect("granted", "grant", **person, request=claim["request"])["grant"]
    t.check(grant != sent["grant"], "接手沿用 AI 授權")
    holder = dict(**person, grant=grant)
    t.expect("view", **holder, state="OWNED", owner=claim["actor"], can_send=True)
    version = t.expect("manual", "version", **holder)["version"]
    draft = t.expect("draft", "draft", **holder, sent=False)["draft"]
    request = t.expect("query", "request", **holder)["request"]
    t.check(request != claim["request"], "查詢重用接手請求")
    t.expect("revoked", **holder)

    def isolated(owner):
        t.expect("view", **holder, state="REVOKED", owner=owner, active_grant=None,
                 can_read=False, can_send=False, applied=None, draft=draft, sent=False)

    isolated(None)
    t.expect("read_denied", **holder, delivered=False)
    t.expect("send_denied", **holder, draft=draft, dispatched=False)
    t.expect("lookup", **original)
    t.expect("late_data", **holder, request=request, delivered=False)
    isolated(None)
    assignment = t.expect("reassigned", "actor", "request", **pending,
                          previous=claim["actor"], can_send=False)
    successor = assignment["actor"]
    t.check(successor not in ("AI", claim["actor"]), "未安排另一位人員")
    t.check(assignment["request"] not in (request, claim["request"]), "重新安排重用請求")
    new = dict(**pending, actor=successor)
    fresh = t.expect("granted", "grant", **new, request=assignment["request"])["grant"]
    t.check(fresh not in (grant, sent["grant"]), "接續沿用舊授權")
    current = dict(**new, grant=fresh, owner=successor)
    t.expect("view", **current, state="RECHECKING", can_send=False, applied=None)
    t.expect("late_grant", **holder, request=claim["request"], activated=False)
    isolated(successor)
    t.expect("view", **current, state="RECHECKING", can_send=False, applied=None)
    t.expect("verified", "evidence", **original)
    t.expect("readback", **current, version=version)
    t.expect("view", **current, state="OWNED", can_send=True, applied=version)
    t.expect("send", **current, base_version=version, draft=None)
    isolated(successor)
    t.end()
