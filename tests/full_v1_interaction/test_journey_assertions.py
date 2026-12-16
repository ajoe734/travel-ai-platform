"""FV1-INTERACTION-DEV 模擬外部觀測。每個反例只改動一處，核對首個拒絕點。"""

import pytest

from journey_assertions import assert_j01, assert_j11, assert_j15


def event(kind, **fields):
    return dict(kind=kind, **fields)


def shops():
    return [
        event("open", shop="海行", request="a1", grant="ga"),
        event("refresh", shop="海行", request="a2"),
        event("switch", shop="山海", request="b1", grant="gb"),
        event("late", shop="海行", request="a1"),
        event("view", shop="山海", source_shop="山海", applied=None, grant="gb"),
        event("expired", shop="海行", grant="ga"),
        event("return", shop="海行", request="a3"),
        event("view", shop="海行", source_shop="海行", applied=None, grant=None),
        event("late", shop="山海", request="b1"),
        event("view", shop="海行", source_shop="海行", applied=None, grant=None),
        event("result", shop="海行", request="a3"),
        event("view", shop="海行", source_shop="海行", applied="a3", grant=None),
        event("late", shop="海行", request="a2"),
        event("view", shop="海行", source_shop="海行", applied="a3", grant=None),
        event("denied", shop="海行", grant="ga"),
    ]


def channels():
    def view(count, b, c):
        return event("view", work="update", verified=count, total=4, complete=False,
                     channels={"web": "VERIFIED", "A": "PENDING", "B": b, "C": c})

    return [
        event("submit", work="update"),
        event("submit", work="update"),
        event("send", channel="A", work="update", key="ka"),
        event("send", channel="web", work="update", key="kw"),
        event("send", channel="B", work="update", key="kb"),
        event("verified", channel="web", key="kw", evidence="web-v2"),
        event("pending", channel="A", key="ka"),
        event("unknown", channel="B", key="kb"),
        event("capability", channel="C", writable=False),
        view(1, "UNKNOWN", "NO_WRITE"),
        event("lookup", channel="B", key="kb"),
        event("verified", channel="B", key="kb", evidence="B-v2"),
        view(2, "VERIFIED", "NO_WRITE"),
        event("reported", channel="C", work="update"),
        view(2, "VERIFIED", "REPORTED_UNVERIFIED"),
        event("stop", work="update", future_only=True),
        view(2, "VERIFIED", "REPORTED_UNVERIFIED"),
    ]


def takeover():
    return [
        event("send", actor="AI", operation="old", key="k1"),
        event("unknown", key="k1"),
        event("claim", actor="Lin", request="r1"),
        event("claim", actor="Chen", request="r2", draft="d1"),
        event("view", actor="Lin", state="ACQUIRING", can_send=False),
        event("view", actor="Chen", state="ACQUIRING", can_send=False),
        event("granted", actor="Lin", request="r1"),
        event("view", actor="Lin", state="OWNED", can_send=True),
        event("conflict", actor="Chen", request="r2", owner="Lin"),
        event("view", actor="Chen", state="CONFLICT", owner="Lin", draft="d1",
              can_send=False, reason="ALREADY_OWNED"),
        event("lookup", key="k1"),
        event("verified", key="k1", evidence="receipt"),
        event("manual", actor="Lin", version="v3"),
        event("handback", actor="Lin", request="r3"),
        event("granted", actor="AI", request="r3"),
        event("readback", version="v3"),
        event("send", actor="AI", operation="next", key="k2", base_version="v3"),
    ]


@pytest.mark.parametrize("check,trace", [
    (assert_j01, shops), (assert_j11, channels), (assert_j15, takeover),
])
def test_valid_observations(check, trace):
    check(iter(trace()))


@pytest.mark.parametrize("index,change,reason", [
    (2, dict(shop="海行"), "兩店"),
    (4, dict(source_shop="海行"), "view.source_shop"),
    (4, dict(applied="a1"), "view.applied"),
    (4, dict(grant="ga"), "view.grant"),
    (6, dict(request="a2"), "返回重用"),
    (7, dict(grant="ga"), "view.grant"),
    (9, dict(applied="b1"), "view.applied"),
    (13, dict(applied="a2"), "view.applied"),
    (14, dict(kind="send"), "預期 denied"),
])
def test_j01_rejects(index, change, reason):
    trace = shops()
    trace[index].update(change)
    with pytest.raises(AssertionError, match=f"J-01 #{index + 1} {reason}"):
        assert_j01(trace)
