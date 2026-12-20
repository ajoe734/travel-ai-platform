"""合成觀測，時鐘、授權來源、派送與畫面各自提供欄位。"""

import pytest

from recurring_authorization_assertions import assert_recurring_authorization

CASES = ("valid", "boundary", "expired", "revoked", "stopped")
DUE = "1800000000"
TOMORROW = "1800086400"
ACTION = dict(channel="A", revision="pickup-v3", grant="g7", actor="worker", policy="p2")


def observations(case):
    def row(kind, **fields):
        return dict(kind=kind, shop="海行", work="update", service="接送", **fields)

    def view(state, next_at=None, key=None, resolved=False):
        return row("view", channel="A", revision="pickup-v3", frequency="daily",
                   zone="Asia/Taipei", next_at=next_at, state=state, complete=False,
                   web_key="kw", web_state="VERIFIED", web_evidence="receipt",
                   b_key="kb", b_state="VERIFIED" if resolved else "UNKNOWN",
                   b_evidence="timeout", b_result="readback" if resolved else None,
                   a_key=key)

    expiry = {"boundary": DUE, "expired": "1799999999"}.get(case, "1800000001")
    stop = row("stop", future_only=True)
    events = [
        row("schedule", **ACTION, frequency="daily", zone="Asia/Taipei", due=DUE,
            expires=expiry),
        row("verified", channel="web", key="kw", evidence="receipt"),
        row("unknown", channel="B", key="kb", evidence="timeout"),
        view("ACTIVE", DUE),
    ]
    if case == "revoked":
        events.append(row("revoked", **ACTION, effective_at="1799999999"))
    if case == "stopped":
        events.extend([stop, view("STOPPED")])
    events.append(row("tick", at=DUE))
    key = None
    if case != "stopped":
        outcome = {"valid": "ALLOW", "boundary": "EXPIRED", "expired": "EXPIRED",
                   "revoked": "REVOKED"}[case]
        events.append(row("recheck", **ACTION, at=DUE, expires=expiry, decision=outcome))
        if case == "valid":
            key = "ka"
            events.extend([row("send", **ACTION, key=key, at=DUE),
                           view("ACTIVE", TOMORROW, key)])
        else:
            events.append(view(outcome))
        events.append(stop)
    return events + [
        view("STOPPED", key=key),
        row("lookup", channel="B", key="kb"),
        row("verified", channel="B", key="kb", evidence="readback"),
        view("STOPPED", key=key, resolved=True),
        row("tick", at=TOMORROW),
        view("STOPPED", key=key, resolved=True),
    ]


@pytest.mark.parametrize("case", CASES)
def test_recurring(case):
    assert_recurring_authorization(iter(observations(case)), case)


@pytest.mark.parametrize("case", CASES)
def test_missing_checkpoint(case):
    events = observations(case)
    for i, event in enumerate(events):
        with pytest.raises(AssertionError, match=rf"J-11 recurring #{i + 1} "):
            assert_recurring_authorization(events[:i] + events[i + 1:], case)


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("key", ["kw", "kb", "ka", "replacement"])
def test_extra_dispatch(case, key):
    events = observations(case)
    send = dict(observations("valid")[6], key=key)
    for i in range(len(events) + 1):
        # 合法派送位置插入相同事件時，下一筆才可辨識重送。
        rejected = i + 2 if case == "valid" and i == 6 and key in ("ka", "replacement") else i + 1
        with pytest.raises(AssertionError, match=rf"J-11 recurring #{rejected} "):
            assert_recurring_authorization(events[:i] + [send] + events[i:], case)


@pytest.mark.parametrize("case,index,field,value", [
    ("valid", 0, "due", "tomorrow"),
    ("boundary", 0, "expires", "1800000001"),
    ("valid", 2, "key", "kw"),
    ("valid", 3, "next_at", TOMORROW),
    ("valid", 3, "zone", "UTC"),
    ("valid", 3, "service", "住宿"),
    ("valid", 3, "shop", "山海"),
    ("valid", 3, "channel", "B"),
    ("valid", 4, "at", "1799999999"),
    ("valid", 5, "at", "1799999999"),
    ("valid", 5, "grant", "old"),
    ("valid", 5, "policy", "p1"),
    ("valid", 5, "actor", "other"),
    ("boundary", 5, "decision", "ALLOW"),
    ("expired", 5, "decision", "ALLOW"),
    ("revoked", 4, "grant", "other"),
    ("revoked", 6, "decision", "ALLOW"),
    ("valid", 6, "revision", "pickup-v4"),
    ("valid", 6, "at", "1800000001"),
    ("valid", 7, "next_at", DUE),
    ("valid", 8, "future_only", 1),
    ("valid", 9, "a_key", None),
    ("stopped", 7, "web_evidence", "rewritten"),
    ("expired", -6, "b_state", "FAILED"),
    ("revoked", -6, "b_key", "replacement"),
    ("valid", -5, "key", "ka"),
    ("valid", -4, "key", "other"),
    ("valid", -4, "evidence", "timeout"),
    ("valid", -3, "b_evidence", "readback"),
    ("valid", -3, "state", "ACTIVE"),
    ("valid", -1, "complete", True),
    ("stopped", -1, "next_at", TOMORROW),
])
def test_first_invalid_event(case, index, field, value):
    events = observations(case)
    events[index][field] = value
    with pytest.raises(AssertionError, match=rf"J-11 recurring #{index % len(events) + 1} "):
        assert_recurring_authorization(events, case)
