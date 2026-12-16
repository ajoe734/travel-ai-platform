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


@pytest.mark.parametrize("index,change,reason", [
    (1, dict(work="other"), "submit.work"),
    (3, dict(channel="A"), "重複發送"),
    (4, dict(key="ka"), "重複發送"),
    (4, dict(channel="C"), "無寫入能力"),
    (5, dict(evidence=" "), "verified.evidence"),
    (9, dict(verified=2), "view.verified"),
    (9, dict(total=3), "view.total"),
    (10, dict(kind="send"), "預期 lookup"),
    (10, dict(key="new"), "lookup.key"),
    (11, dict(key="ka"), "verified.key"),
    (11, dict(evidence=""), "verified.evidence"),
    (12, dict(verified=1), "view.verified"),
    (14, dict(verified=3), "view.verified"),
    (14, dict(complete=True), "view.complete"),
    (15, dict(future_only=False), "stop.future_only"),
])
def test_j11_rejects(index, change, reason):
    trace = channels()
    trace[index].update(change)
    with pytest.raises(AssertionError, match=f"J-11 #{index + 1} {reason}"):
        assert_j11(trace)


@pytest.mark.parametrize("index,channel,status", [
    (9, "A", "UNKNOWN"), (9, "B", "PENDING"), (9, "C", "UNKNOWN"),
    (12, "A", "VERIFIED"), (12, "C", "VERIFIED"), (12, "B", "UNKNOWN"),
    (14, "C", "VERIFIED"), (16, "A", "CANCELLED"),
])
def test_j11_rejects_wrong_channel_even_with_correct_count(index, channel, status):
    trace = channels()
    trace[index]["channels"][channel] = status
    with pytest.raises(AssertionError, match=f"J-11 #{index + 1} view.channels"):
        assert_j11(trace)


@pytest.mark.parametrize("index,key", [(5, "kb"), (10, "replacement"), (17, "kb")])
def test_j11_rejects_extra_send(index, key):
    trace = channels()
    trace.insert(index, event("send", channel="B", work="update", key=key))
    with pytest.raises(AssertionError, match=f"J-11 #{index + 1} (預期|多餘事件)"):
        assert_j11(trace)


@pytest.mark.parametrize("index,change,reason", [
    (3, dict(actor="Lin"), "接手人"),
    (4, dict(state="OWNED"), "view.state"),
    (5, dict(can_send=True), "view.can_send"),
    (6, dict(request="r2"), "granted.request"),
    (6, dict(actor="Chen"), "granted.actor"),
    (8, dict(kind="granted"), "預期 conflict"),
    (9, dict(owner="Chen"), "view.owner"),
    (9, dict(draft=""), "view.draft"),
    (9, dict(can_send=True), "view.can_send"),
    (10, dict(key="k2"), "lookup.key"),
    (11, dict(evidence=""), "verified.evidence"),
    (13, dict(actor="Chen"), "handback.actor"),
    (14, dict(request="r1"), "granted.request"),
    (15, dict(version="v2"), "readback.version"),
    (16, dict(base_version="v2"), "send.base_version"),
    (16, dict(operation="old"), "舊操作重送"),
    (16, dict(key="k1"), "舊操作重送"),
])
def test_j15_rejects(index, change, reason):
    trace = takeover()
    trace[index].update(change)
    with pytest.raises(AssertionError, match=f"J-15 #{index + 1} {reason}"):
        assert_j15(trace)


@pytest.mark.parametrize("index,actor", [(7, "AI"), (10, "Chen"), (10, "Lin"), (15, "AI")])
def test_j15_rejects_competing_or_replayed_send(index, actor):
    trace = takeover()
    trace.insert(index, event("send", actor=actor, operation="old", key="k1"))
    with pytest.raises(AssertionError, match=f"J-15 #{index + 1} 預期"):
        assert_j15(trace)


@pytest.mark.parametrize("check,trace,index,missing", [
    (assert_j01, shops, 5, "expired"),
    (assert_j11, channels, 10, "lookup"),
    (assert_j15, takeover, 6, "granted"),
    (assert_j15, takeover, 15, "readback"),
])
def test_missing_transition(check, trace, index, missing):
    observations = trace()
    observations.pop(index)
    with pytest.raises(AssertionError, match=f"#{index + 1} 預期 {missing}"):
        check(observations)
