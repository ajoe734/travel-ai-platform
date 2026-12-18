"""J-01 同名服務切店演練。各觀測來源見 full-v1-interaction-contract.md。"""

from journey_assertions import Events, _Trace


def assert_store_context(events: Events) -> None:
    """A → B → 已失效的 A → 重新授權。保留每次抵達前後的畫面。"""
    t = _Trace("J-01 store", events)
    requests = set()
    grants = set()
    drafts = set()
    contents = set()

    def query(shop):
        request = t.expect("query", "request", shop=shop)["request"]
        t.check(request not in requests, "查詢識別重用")
        requests.add(request)
        return request

    def authorize(shop):
        grant = t.expect("granted", "grant", shop=shop)["grant"]
        t.check(grant not in grants, "沿用舊授權")
        grants.add(grant)
        return grant

    def draft_for(shop, service):
        record = t.expect("draft", "draft", "content", owner=shop, service=service)
        t.check(record["draft"] not in drafts, "草稿識別重用")
        t.check(record["content"] not in contents, "演練內容無法區分")
        drafts.add(record["draft"])
        contents.add(record["content"])
        return record

    def view(shop, service, request, grant, draft, applied=None):
        t.expect("view", shop=shop, source_shop=shop, service=service,
                 query_shop=shop, request=request, applied=applied,
                 visible_draft=draft["draft"] if draft else None,
                 visible_content=draft["content"] if draft else None,
                 operation_shop=shop if grant else None, grant=grant)

    first = t.expect("open", "shop", "service", "name")
    a, sa = first["shop"], first["service"]
    ga = authorize(a)
    da = draft_for(a, sa)
    initial = query(a)
    view(a, sa, initial, ga, da)
    stale = query(a)
    view(a, sa, stale, ga, da)

    other = t.expect("switch", "shop", "service", name=first["name"])
    b, sb = other["shop"], other["service"]
    t.check(a != b and sa != sb, "同名服務須分店識別")
    gb = authorize(b)
    db = draft_for(b, sb)
    away = query(b)
    view(b, sb, away, gb, db)
    t.expect("late", shop=a, request=initial)
    view(b, sb, away, gb, db)
    t.expect("expired", shop=a, grant=ga)
    view(b, sb, away, gb, db)

    t.expect("return", shop=a, service=sa, name=first["name"])
    current = query(a)
    view(a, sa, current, None, None)
    t.expect("late", shop=b, request=away)
    view(a, sa, current, None, None)
    t.expect("result", shop=a, request=current)
    view(a, sa, current, None, None, current)
    t.expect("denied", shop=a, grant=ga)
    fresh = authorize(a)
    new_draft = draft_for(a, sa)
    view(a, sa, current, fresh, new_draft, current)
    t.expect("late", shop=a, request=stale)
    view(a, sa, current, fresh, new_draft, current)
    t.end()
