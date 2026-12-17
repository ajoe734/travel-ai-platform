"""模擬收集器輸入，每次只破壞一項觀測並核對拒絕位置。"""

import pytest

from accessibility_assertions import assert_keyboard_focus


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
