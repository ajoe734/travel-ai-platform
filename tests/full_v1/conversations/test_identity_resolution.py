from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from services.conversations.identity_resolution import (
    CaseView, IdentityResolver, Message, Subject, VerifiedLink,
)


WEB = Subject("tenant", "web", "user")
PARTNER = Subject("tenant", "partner", "user")
FIRST = Message(WEB, "event", "web-thread", "小林", "查詢訂房", "case")
SECOND = Message(PARTNER, "event", "partner-thread", "小林", "繼續查詢", "case")
PRIVATE = CaseView("tenant", "case", "alice", ("order",), ("work",))
LINK = VerifiedLink(PARTNER, "alice", "proof-partner")

identifier_cases = pytest.mark.parametrize(("value", "valid"), [
    ("case", True), (" 案件-1 ", True), ("", False), (" \t\n", False),
    (7, False), (b"case", False), (None, False),
])


def assert_identifier_fields(record, fields, value, valid):
    for field in fields:
        if valid:
            assert getattr(replace(record, **{field: value}), field) == value
        else:
            with pytest.raises(ValueError, match="^識別不可空白$"):
                replace(record, **{field: value})


@pytest.fixture
def context():
    links = {WEB: VerifiedLink(WEB, "alice", "proof-web")}
    cases = {("tenant", "case", "alice"): PRIVATE}
    resolver = IdentityResolver(links.get, lambda *key: cases.get(key))
    return resolver, links, cases


def test_same_name_and_local_id_are_not_identity(context):
    resolver, links, _ = context
    assert resolver.receive(FIRST).continuation == PRIVATE
    assert resolver.receive(SECOND).continuation is None
    links[PARTNER] = replace(LINK, traveler_id="bob")
    assert resolver.receive(replace(SECOND, source_event_id="next")).continuation is None


def test_replay_continues_once(context):
    resolver, _, _ = context
    assert resolver.receive(FIRST).continuation == PRIVATE
    replay = resolver.receive(FIRST)
    assert replay.outcome == "DUPLICATE"
    assert replay.continuation is None
    assert resolver.history(WEB) == (FIRST,)


def test_split_rechecks_orders_and_work_without_rewriting_history(context):
    resolver, links, cases = context
    links[PARTNER] = LINK
    assert resolver.receive(FIRST).continuation == PRIVATE
    assert resolver.receive(SECOND).continuation == PRIVATE
    resolver.split(LINK)
    assert resolver.current_view(PARTNER, "case") is None
    assert resolver.current_view(WEB, "case") == PRIVATE
    assert resolver.receive(SECOND).outcome == "DUPLICATE"
    assert resolver.receive(SECOND).continuation is None
    assert resolver.receive(replace(SECOND, source_event_id="later")).continuation is None
    assert resolver.history(WEB) == (FIRST,)
    assert resolver.history(PARTNER) == (SECOND, replace(SECOND, source_event_id="later"))

    # 新證據只取得此刻允許的引用，晚到的舊拆分不影響新關聯。
    links[PARTNER] = replace(LINK, evidence_ref="fresh")
    restricted = replace(PRIVATE, order_ids=(), work_ids=("new-work",))
    cases["tenant", "case", "alice"] = restricted
    resolver.split(LINK)
    assert resolver.current_view(PARTNER, "case") == restricted
    del links[PARTNER]
    assert resolver.current_view(PARTNER, "case") is None


def test_tenant_scopes_replay_evidence_and_split(context):
    resolver, links, cases = context
    other = replace(PARTNER, tenant_id="other")
    links[PARTNER] = LINK
    links[other] = replace(LINK, subject=other)
    other_view = replace(PRIVATE, tenant_id="other", work_ids=("other-work",))
    cases["other", "case", "alice"] = other_view
    event = replace(SECOND, subject=other)
    assert resolver.receive(SECOND).continuation == PRIVATE
    assert resolver.receive(event).continuation == other_view
    resolver.split(LINK)
    assert resolver.current_view(other, "case") == other_view
    assert resolver.receive(event).outcome == "DUPLICATE"
    assert resolver.history(other) == (event,)


@pytest.mark.parametrize("wrong", [
    replace(PARTNER, tenant_id="other"), WEB, replace(PARTNER, subject_id="another"),
])
def test_wrong_evidence_binding(context, wrong):
    resolver, links, _ = context
    links[PARTNER] = replace(LINK, subject=wrong)
    assert resolver.receive(SECOND).continuation is None


@pytest.mark.parametrize("wrong", [
    replace(PRIVATE, tenant_id="other"), replace(PRIVATE, case_id="other"),
    replace(PRIVATE, traveler_id="other"),
])
def test_wrong_case_scope(context, wrong):
    resolver, _, cases = context
    cases["tenant", "case", "alice"] = wrong
    assert resolver.receive(FIRST).continuation is None


@pytest.mark.parametrize("changed", [
    replace(FIRST, subject=replace(WEB, subject_id="other")),
    replace(FIRST, text="修改內容"), replace(FIRST, case_id="other"),
])
def test_conflicting_event_cannot_replace_original(context, changed):
    resolver, _, _ = context
    resolver.receive(FIRST)
    conflict = resolver.receive(changed)
    assert conflict.outcome == "CONFLICT"
    assert conflict.continuation is None
    assert resolver.history(WEB) == (FIRST,)


def test_concurrent_replay(context):
    resolver, _, _ = context
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(resolver.receive, [FIRST] * 32))
    assert sum(r.continuation == PRIVATE for r in results) == 1
    assert sum(r.outcome == "DUPLICATE" for r in results) == 31


def test_no_case_hint_and_replay_after_verification(context):
    resolver, links, _ = context
    assert resolver.receive(replace(FIRST, case_id=None)).continuation is None
    assert resolver.receive(SECOND).continuation is None
    links[PARTNER] = LINK
    assert resolver.receive(SECOND).continuation is None
    assert resolver.receive(replace(SECOND, source_event_id="new")).continuation == PRIVATE


@identifier_cases
def test_identity_identifiers(value, valid):
    assert_identifier_fields(WEB, ("tenant_id", "channel", "subject_id"), value, valid)
    assert_identifier_fields(FIRST, ("source_event_id", "conversation_id"), value, valid)
    assert_identifier_fields(LINK, ("traveler_id", "evidence_ref"), value, valid)
    assert_identifier_fields(PRIVATE, ("tenant_id", "case_id", "traveler_id"), value, valid)


@identifier_cases
def test_case_id_optional_only_on_message(context, value, valid):
    resolver, _, cases = context
    assert_identifier_fields(FIRST, ("case_id",), value, valid or value is None)
    if valid:
        view = replace(PRIVATE, case_id=value)
        cases["tenant", value, "alice"] = view
        assert resolver.current_view(WEB, value) == view
        assert resolver.confirmed_view(WEB, value, lambda: True) == view
    else:
        with pytest.raises(ValueError, match="^識別不可空白$"):
            resolver.current_view(WEB, value)
        with pytest.raises(ValueError, match="^識別不可空白$"):
            resolver.confirmed_view(WEB, value, lambda: True)
