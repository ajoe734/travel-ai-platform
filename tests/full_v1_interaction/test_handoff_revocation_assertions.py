"""J-15 第四項的合成觀測，欄位取自各自的來源。"""

import pytest

from handoff_revocation_assertions import assert_handoff_revocation


def observations():
    scope = dict(shop="A", work="w1")
    old = dict(**scope, actor="AI", grant="g0", operation="booking", key="k0")
    pending = dict(**scope, operation="notify", key="k1")
    person = dict(**pending, actor="Lin")
    holder = dict(**person, grant="g1")
    blocked = dict(kind="view", **holder, state="REVOKED", active_grant=None,
                   can_read=False, can_send=False, applied=None, draft="d1", sent=False)
    new = dict(**pending, actor="Chen")
    current = dict(**new, grant="g2", owner="Chen")
    return [
        dict(kind="send", **old),
        dict(kind="unknown", **old),
        dict(kind="claim", **person, request="r1"),
        dict(kind="view", **person, request="r1", state="ACQUIRING", grant=None, can_send=False),
        dict(kind="granted", **holder, request="r1"),
        dict(kind="view", **holder, state="OWNED", owner="Lin", can_send=True),
        dict(kind="manual", **holder, version="v2"),
        dict(kind="draft", **holder, draft="d1", sent=False),
        dict(kind="query", **holder, request="q1"),
        dict(kind="revoked", **holder),
        dict(**blocked, owner=None),
        dict(kind="read_denied", **holder, delivered=False),
        dict(kind="send_denied", **holder, draft="d1", dispatched=False),
        dict(kind="lookup", **old),
        dict(kind="late_data", **holder, request="q1", delivered=False),
        dict(**blocked, owner=None),
        dict(kind="reassigned", **new, request="r2", previous="Lin", can_send=False),
        dict(kind="granted", **new, grant="g2", request="r2"),
        dict(kind="view", **current, state="RECHECKING", can_send=False, applied=None),
        dict(kind="late_grant", **holder, request="r1", activated=False),
        dict(**blocked, owner="Chen"),
        dict(kind="view", **current, state="RECHECKING", can_send=False, applied=None),
        dict(kind="verified", **old, evidence="receipt"),
        dict(kind="readback", **current, version="v2"),
        dict(kind="view", **current, state="OWNED", can_send=True, applied="v2"),
        dict(kind="send", **current, base_version="v2", draft=None),
        dict(**blocked, owner="Chen"),
    ]


def test_reassigned_after_revocation():
    assert_handoff_revocation(iter(observations()))


def reject(events, number):
    def stream():
        yield from events[:number]
        pytest.fail("首筆異常後仍讀取下一筆")

    with pytest.raises(AssertionError, match=rf"J-15 revoke #{number} "):
        assert_handoff_revocation(stream())


@pytest.mark.parametrize("number,change", [
    (3, dict(actor="AI")), (3, dict(operation="booking")), (3, dict(key="k0")),
    (4, dict(can_send=True)), (5, dict(grant="g0")), (5, dict(request="wrong")),
    (6, dict(owner="AI")), (7, dict(version=" ")), (8, dict(sent=True)),
    (9, dict(request="r1")), (10, dict(grant="g0")), (11, dict(active_grant="g1")),
    (12, dict(delivered=True)), (13, dict(dispatched=True)), (13, dict(draft="d2")),
    (14, dict(key="replacement")), (15, dict(request="r1")), (15, dict(delivered=True)),
    (17, dict(actor="Lin")), (17, dict(previous="Chen")), (17, dict(request="q1")),
    (17, dict(can_send=True)), (18, dict(grant="g1")), (18, dict(request="r1")),
    (19, dict(owner="Lin")), (20, dict(activated=True)), (20, dict(request="r2")),
    (21, dict(owner=None)), (22, dict(applied="q1")), (23, dict(evidence="")),
    (23, dict(operation="notify")), (24, dict(version="v1")), (25, dict(applied="v1")),
    (26, dict(base_version="v1")), (26, dict(draft="d1")), (26, dict(key="k0")),
    (27, dict(can_read=0)),
])
def test_first_invalid_event(number, change):
    events = observations()
    events[number - 1].update(change)
    reject(events, number)


@pytest.mark.parametrize("number", [11, 16, 21, 27])
@pytest.mark.parametrize("change", [
    dict(can_send=True), dict(can_read=True), dict(applied="q1"),
    dict(active_grant="g1"), dict(sent=True),
])
def test_transient_leak_before_correct_view(number, change):
    events = observations()
    events.insert(number - 1, {**events[number - 1], **change})
    reject(events, number)


@pytest.mark.parametrize("number", [19, 22])
def test_premature_control(number):
    events = observations()
    events[number - 1]["can_send"] = True
    reject(events, number)


@pytest.mark.parametrize("number", range(2, 28))
def test_bound_identifiers(number):
    for field in ("shop", "work", "operation", "key", "actor", "grant"):
        events = observations()
        row = events[number - 1]
        if field in row:
            row[field] = " " if number in (3, 5, 17, 18) else "other"
            reject(events, number)


@pytest.mark.parametrize("number", range(1, 28))
def test_missing_event(number):
    events = observations()
    del events[number - 1]
    with pytest.raises(AssertionError, match=rf"J-15 revoke #{number} "):
        assert_handoff_revocation(events)


@pytest.mark.parametrize("number", [11, 14, 17, 23, 24, 28])
@pytest.mark.parametrize("action", ["replay", "rekey", "draft", "resume"])
def test_extra_dispatch(number, action):
    events = observations()
    send = {"replay": events[0], "rekey": dict(events[0], key="new"),
            "draft": dict(events[12], kind="send", dispatched=True), "resume": events[25]}
    events.insert(number - 1, send[action])
    reject(events, number)
