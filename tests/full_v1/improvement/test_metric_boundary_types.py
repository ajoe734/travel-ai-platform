from datetime import date, datetime, timezone

import pytest

from services.insights.improvement_metrics import Case, Source, calculate_observations, calculate_periods
from services.insights.observation_window import window

SCOPE = dict(tenant_id="t", store_id="shop", case_id="analysis", minimum_sample=1)
CRM = Source("t", "shop", "crm", "1", "2026-01-03T00:00:00Z", "UTC", "case",
             (Case("early", "2026-01-01T06:00:00Z", True),))
FIRST, SECOND, THIRD = (date(2026, 1, day) for day in (1, 2, 3))
NOON = datetime(2026, 1, 1, 12)
NEXT_NOON = datetime(2026, 1, 2, 12)
ERROR = "^invalid observation period or minimum sample$"


class DerivedDate(date):
    def __ge__(self, other):
        raise AssertionError("日期子類不可進入順序比較")


@pytest.mark.parametrize("sources", [(CRM,), ()], ids=["utc", "empty"])
@pytest.mark.parametrize("start,end", [
    (NOON, NEXT_NOON),
    (NOON.replace(tzinfo=timezone.utc), NEXT_NOON.replace(tzinfo=timezone.utc)),
    (FIRST, NEXT_NOON),
    (NOON, SECOND),
    (DerivedDate(2026, 1, 1), SECOND),
])
def test_reject_non_date_bounds(sources, start, end):
    with pytest.raises(ValueError, match=ERROR):
        calculate_observations(sources, start=start, end=end, **SCOPE)
    with pytest.raises(ValueError, match=ERROR):
        calculate_periods(sources, boundaries=(start, end), **SCOPE)


@pytest.mark.parametrize("sources", [(CRM,), ()], ids=["utc", "empty"])
@pytest.mark.parametrize("middle", [NEXT_NOON, "2026-01-02", None])
def test_reject_invalid_interior_boundary(sources, middle):
    with pytest.raises(ValueError, match=ERROR):
        calculate_periods(sources, boundaries=(FIRST, middle, THIRD), **SCOPE)


def test_valid_dates_keep_local_day_and_empty_source_behavior():
    periods = calculate_periods([CRM], boundaries=(FIRST, SECOND, THIRD), **SCOPE)
    assert periods[0] == calculate_observations([CRM], start=FIRST, end=SECOND, **SCOPE)
    assert [item["denominator"]["value"] for item, in periods] == [1, 0]
    assert calculate_periods([], boundaries=(FIRST, SECOND, THIRD), **SCOPE) == [[], []]
    assert calculate_observations([], start=FIRST, end=SECOND, **SCOPE) == []


def test_window_keeps_its_own_error():
    with pytest.raises(ValueError, match="^INVALID_OBSERVATION_WINDOW$"):
        window(NOON, NEXT_NOON, "UTC", 1, [("case", "crm")])
