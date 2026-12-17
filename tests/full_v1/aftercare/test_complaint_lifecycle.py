"""客訴跟催與明確結案的輸入邊界。"""
from datetime import datetime, timedelta, timezone

import pytest

from services.aftercare import complaint_lifecycle as lifecycle

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone(timedelta(hours=8)))


@pytest.mark.parametrize("items", [[], [""], ["匯差", " 匯差 "], "匯差", [None]])
def test_follow_up_requires_distinct_items(items):
    with pytest.raises(ValueError):
        lifecycle.follow_up(items, NOW)


def test_deadline_is_unambiguous():
    with pytest.raises(ValueError):
        lifecycle.follow_up(["對帳"], NOW.replace(tzinfo=None))
    assert lifecycle.follow_up(["對帳"], NOW)["due_at"] == "2026-12-17T04:00:00+00:00"


@pytest.mark.parametrize("responded", [False, None, True])
def test_no_close_with_dispute_or_active_remedy(responded):
    for items, actions in [(["匯差爭議"], []), ([], ["pending"])]:
        with pytest.raises(ValueError):
            lifecycle.resolution("已收回執", items, responded, actions, NOW)


def test_silence_is_never_recorded_as_satisfaction():
    with pytest.raises(ValueError):
        lifecycle.resolution(" ", [], False, [], NOW)
    with pytest.raises(ValueError):
        lifecycle.resolution("確認", [], "false", [], NOW)
    assert lifecycle.resolution("人工覆核", [], False, [], NOW)["customer_responded"] is False
    assert "customer_responded" not in lifecycle.resolution("人工覆核", [], None, [], NOW)
