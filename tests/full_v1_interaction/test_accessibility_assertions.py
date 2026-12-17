"""模擬收集器輸入，每次只破壞一項觀測並核對拒絕位置。"""

import pytest

from accessibility_assertions import assert_keyboard_focus, assert_mobile_decision


def keyboard(removed):
    def event(kind, **fields):
        return dict(kind=kind, shop="海行", work="改期", **fields)

    def focus(target, inside=False):
        return event("focus", target=target, inside=inside, visible=True)

    return [
        event("open", trigger="待決定", fallback="待辦標題", entry="決策標題", via="keyboard"),
        focus("決策標題", True),
        *([event("removed", target="待決定"), focus("決策標題", True)] if removed else []),
        event("close", via="keyboard", trigger_present=not removed),
        focus("待辦標題" if removed else "待決定"),
        focus("草稿"),
        event("late", source="notification", request="n1"),
        focus("草稿"),
    ]


@pytest.mark.parametrize("removed", [True, False])
def test_keyboard(removed):
    assert_keyboard_focus(iter(keyboard(removed)), removed=removed)


@pytest.mark.parametrize("removed,index,change", [
    (False, 1, dict(inside=False)),
    (False, 1, dict(target="待決定")),
    (False, 2, dict(via="pointer")),
    (False, 3, dict(target="待辦標題")),
    (True, 2, dict(target="其他按鈕")),
    (True, 3, dict(visible=False)),
    (True, 4, dict(trigger_present=True)),
    (True, 5, dict(target="待決定")),
    (True, 5, dict(target="body")),
    (True, 7, dict(work="退款")),
    (True, 8, dict(target="通知")),
    (False, 6, dict(target="待決定")),
])
def test_wrong_focus(removed, index, change):
    trace = keyboard(removed)
    trace[index].update(change)
    with pytest.raises(AssertionError, match=f"#{index + 1} "):
        assert_keyboard_focus(trace, removed=removed)


def mobile():
    scope = dict(shop="海行", work="調價", grant="ga", version="v2")

    def cleared(shop, grant):
        return dict(kind="view", device="mobile", shop=shop, grant=grant, source_shop=None,
                    applied=None, work=None, version=None, reason=None, evidence=None, options=[])

    return [
        dict(kind="open", **scope, request="a1", device="mobile"),
        dict(kind="result", **scope, request="a1"),
        dict(kind="view", **scope, applied="a1", device="mobile", source_shop="海行",
             reason="交通調價超出原同意範圍，需重新確認本案價格",
             evidence="交通供應商調價，整案由 18,600 元變為 18,900 元，增加 300 元",
             options=["保留原案", "改用新價並重新詢問旅客", "退回補充"]),
        dict(kind="refresh", **scope, request="a2"),
        dict(kind="expired", shop="海行", grant="ga"),
        cleared("海行", None),
        dict(kind="switch", shop="山海", grant="gb", request="b1"),
        cleared("山海", "gb"),
        dict(kind="late", **scope, request="a2"),
        cleared("山海", "gb"),
    ]


def test_mobile():
    assert_mobile_decision(iter(mobile()))


@pytest.mark.parametrize("index,change", [
    (2, dict(reason="交通調價…")),
    (2, dict(evidence="交通供應商調價")),
    (2, dict(options=["保留原案", "退回補充"])),
    (2, dict(device="desktop")),
    (2, dict(source_shop="山海")),
    (2, dict(grant="old")),
    (2, dict(version="v1")),
    (2, dict(applied="a0")),
    (5, dict(reason="舊原因")),
    (5, dict(options=["退回補充"])),
    (7, dict(evidence="海行調價")),
    (8, dict(request="a1")),
    (9, dict(work="調價")),
    (9, dict(grant="ga")),
    (9, dict(options=["保留原案"])),
])
def test_wrong_mobile(index, change):
    trace = mobile()
    trace[index].update(change)
    with pytest.raises(AssertionError, match=f"#{index + 1} "):
        assert_mobile_decision(trace)
