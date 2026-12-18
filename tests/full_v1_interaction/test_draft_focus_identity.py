"""通知前後的實際焦點須分別符合獨立觀測的草稿元件。"""

import pytest

from accessibility_assertions import assert_keyboard_focus
from test_accessibility_assertions import keyboard


@pytest.fixture(params=[False, True], ids=["retained", "removed"])
def removed(request):
    return request.param


@pytest.mark.parametrize("target", ["待辦標題", "待決定", "其他輸入框"])
def test_same_wrong_focus(removed, target):
    trace = keyboard(removed)
    trace[-3]["target"] = trace[-1]["target"] = target
    with pytest.raises(AssertionError, match=rf"#{len(trace) - 2} focus\.target"):
        assert_keyboard_focus(trace, removed=removed)


def test_missing_draft(removed):
    trace = keyboard(removed)
    del trace[0]["draft"]
    with pytest.raises(AssertionError, match="#1 open 欄位不符"):
        assert_keyboard_focus(trace, removed=removed)


@pytest.mark.parametrize("invalid", ["", "  ", None, 1])
def test_invalid_draft(removed, invalid):
    trace = keyboard(removed)
    trace[0]["draft"] = invalid
    with pytest.raises(AssertionError, match=r"#1 open\.draft 缺識別"):
        assert_keyboard_focus(trace, removed=removed)


@pytest.mark.parametrize("alias", ["trigger", "fallback", "entry"])
def test_draft_cannot_reuse_navigation_target(removed, alias):
    trace = keyboard(removed)
    trace[0]["draft"] = trace[-3]["target"] = trace[-1]["target"] = trace[0][alias]
    with pytest.raises(AssertionError, match="#1 焦點目標必須可區分"):
        assert_keyboard_focus(trace, removed=removed)


@pytest.mark.parametrize("wrong_index", [None, -3, -1])
def test_focus_moves_to_draft_and_stays(removed, wrong_index):
    trace = keyboard(removed)
    trace[0]["draft"] = trace[-3]["target"] = trace[-1]["target"] = "reply-editor-42"
    if wrong_index is None:
        assert_keyboard_focus(trace, removed=removed)
        return
    trace[wrong_index]["target"] = "通知"
    with pytest.raises(AssertionError, match=rf"#{len(trace) + wrong_index + 1} focus\.target"):
        assert_keyboard_focus(trace, removed=removed)
