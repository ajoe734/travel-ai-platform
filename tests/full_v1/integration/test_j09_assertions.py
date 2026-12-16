"""只使用合成觀察值測試斷言，未執行應用入口或供應商操作。"""

import pytest

from j09_assertions import assert_partial_confirmation


@pytest.fixture
def partial():
    statuses = dict(hotel="CONFIRMED", transport="PENDING", tour="CONFIRMED", ticket="CONFIRMED")
    return dict(statuses=statuses, displayed=statuses.copy(), supply_label="部分確認",
                completed=False, impacts={"transport": "接駁待定，可能趕不上體驗場次"})


def test_false_success(partial):
    with pytest.raises(AssertionError, match="整案"):
        assert_partial_confirmation(**{**partial, "supply_label": "全部確認", "completed": True})
