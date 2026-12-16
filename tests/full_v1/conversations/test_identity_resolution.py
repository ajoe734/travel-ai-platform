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
