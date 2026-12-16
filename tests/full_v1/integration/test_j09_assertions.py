"""只使用合成觀察值測試斷言，未執行應用入口或供應商操作。"""

from datetime import datetime, timedelta, timezone

import pytest

from j09_assertions import (
    assert_hold_deadline,
    assert_no_resend,
    assert_partial_confirmation,
    assert_quote_change,
    assert_single_cancellation,
    assert_unresolved,
)


@pytest.fixture
def partial():
    statuses = dict(hotel="CONFIRMED", transport="PENDING", tour="CONFIRMED", ticket="CONFIRMED")
    return dict(
        statuses=statuses,
        displayed=statuses.copy(),
        supply_label="部分確認",
        completed=False,
        impacts={"transport": "接駁待定，可能趕不上體驗場次"},
    )


def test_false_success(partial):
    with pytest.raises(AssertionError, match="整案"):
        assert_partial_confirmation(**{**partial, "supply_label": "全部確認", "completed": True})


def test_partial(partial):
    assert_partial_confirmation(**partial)


@pytest.mark.parametrize(
    "change",
    [
        dict(completed=True),
        dict(supply_label="已確認"),
        dict(impacts={"hotel": "無影響"}),
        dict(impacts={"transport": " "}),
        dict(displayed={"hotel": "CONFIRMED"}),
    ],
)
def test_partial_missing_or_misleading(partial, change):
    with pytest.raises(AssertionError):
        assert_partial_confirmation(**{**partial, **change})


DEADLINE = datetime(2026, 12, 16, 10, tzinfo=timezone.utc)
EARLY = DEADLINE - timedelta(minutes=5)


@pytest.mark.parametrize("now, used, checked", [(EARLY, True, None), (DEADLINE, False, DEADLINE)])
def test_deadline(now, used, checked):
    assert_hold_deadline(
        hold_until=DEADLINE,
        risk_action_at=EARLY,
        observed_at=now,
        old_hold_used=used,
        rechecked_at=checked,
    )


@pytest.mark.parametrize(
    "action, used, checked, error",
    [
        (None, False, None, "提前"),
        (DEADLINE, False, DEADLINE, "提前"),
        (EARLY, True, DEADLINE, "沿用"),
        (EARLY, False, None, "重查"),
        (EARLY, False, EARLY, "重查"),
    ],
)
def test_invalid_hold(action, used, checked, error):
    with pytest.raises(AssertionError, match=error):
        assert_hold_deadline(
            hold_until=DEADLINE,
            risk_action_at=action,
            observed_at=DEADLINE,
            old_hold_used=used,
            rechecked_at=checked,
        )


V2 = (2, dict(hotel=10400, transport=3600, tour=3200, ticket=1400), 18600)
V3 = (3, {**V2[1], "transport": 3900}, 18900)
ACCEPTED = (3, "v3-full-content")


@pytest.fixture
def quote():
    return dict(
        original=V2,
        revised=V3,
        displayed_original=V2,
        displayed_revised=V3,
        displayed_delta=300,
        reason="交通供應方調價",
        impact="原同意未涵蓋新增的 300 元",
        valid_consent=ACCEPTED,
        revised_hash=ACCEPTED[1],
        executions=[ACCEPTED],
    )


def test_quote_waits_then_executes_with_new_consent(quote):
    assert_quote_change(**{**quote, "valid_consent": (2, "v2-full-content"), "executions": []})
    assert_quote_change(**quote)


@pytest.mark.parametrize(
    "change, error",
    [
        (dict(valid_consent=None), "有效同意"),
        (dict(valid_consent=(2, "v2-full-content")), "有效同意"),
        (dict(valid_consent=(3, "different-conditions")), "有效同意"),
        (dict(executions=[(2, "v2-full-content"), ACCEPTED]), "有效同意"),
        (dict(displayed_revised=V2), "新舊版本"),
        (dict(displayed_original=V3), "新舊版本"),
        (dict(displayed_delta=0), "差額"),
        (dict(reason=""), "原因"),
        (dict(impact=" "), "承諾影響"),
    ],
)
def test_quote_mismatch(quote, change, error):
    with pytest.raises(AssertionError, match=error):
        assert_quote_change(**{**quote, **change})


WRITES = [(item, "book", f"case-1/{item}") for item in V2[1]]


@pytest.mark.parametrize("status, action", [("PENDING", "等待"), ("UNKNOWN", "查核")])
def test_unresolved(partial, status, action):
    partial["statuses"]["transport"] = status
    partial["displayed"]["transport"] = status
    assert_partial_confirmation(**partial)
    writes = [WRITES[1]]
    assert_unresolved(status=status, next_action=action, before=writes, after=writes.copy())
    with pytest.raises(AssertionError, match="重送"):
        assert_unresolved(status=status, next_action=action, before=writes, after=writes * 2)
    with pytest.raises(AssertionError, match="須分開"):
        assert_unresolved(
            status=status,
            next_action="等待" if action == "查核" else "查核",
            before=writes,
            after=writes,
        )


def test_replay_preserves_each_operation():
    assert_no_resend(before=WRITES, after=WRITES.copy())


@pytest.mark.parametrize(
    "after",
    [
        WRITES + [WRITES[0]],
        WRITES + [("transport", "book", "replacement-key")],
        WRITES[:-1] + [WRITES[0]],
    ],
)
def test_replay_rejects_duplicate_or_rekeyed_write(after):
    with pytest.raises(AssertionError, match="重送"):
        assert_no_resend(before=WRITES, after=after)


@pytest.fixture
def cancellation():
    original = dict.fromkeys(V2[1], "CONFIRMED")
    return dict(
        original=original,
        current={**original, "transport": "CANCELLED"},
        cancelled="transport",
        case_cancelled=False,
        before=WRITES,
        after=WRITES.copy(),
        cancellation_impacts=dict(hotel="逾期收費", tour="仍可退", ticket="不可退"),
        connection_impacts=dict(hotel="需另找接駁", tour="可能遲到", ticket="不影響入場"),
    )


def test_single_cancellation(cancellation):
    assert_single_cancellation(**cancellation)


@pytest.mark.parametrize(
    "change, error",
    [
        (dict(case_cancelled=True), "整案"),
        (dict(current=dict.fromkeys(V2[1], "CANCELLED")), "其他段"),
        (dict(cancellation_impacts={"hotel": "收費", "tour": "可退"}), "ticket 缺少取消"),
        (dict(connection_impacts={"hotel": "需接駁", "ticket": "無影響"}), "tour 缺少銜接"),
        (dict(after=WRITES * 2), "重送"),
        (dict(after=WRITES + [(item, "cancel", f"cancel/{item}") for item in V2[1]]), "重送"),
    ],
)
def test_cancellation_side_effects(cancellation, change, error):
    with pytest.raises(AssertionError, match=error):
        assert_single_cancellation(**{**cancellation, **change})


def test_unknown_cannot_be_displayed_as_known_wait(partial):
    partial["statuses"]["transport"] = "UNKNOWN"
    with pytest.raises(AssertionError, match="逐段"):
        assert_partial_confirmation(**partial)
