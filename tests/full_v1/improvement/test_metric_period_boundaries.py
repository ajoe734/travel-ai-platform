from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from services.insights.improvement_metrics import Case, Source, calculate_observations, calculate_periods

SCOPE = dict(tenant_id="t", store_id="shop", case_id="analysis", minimum_sample=2)
CRM = Source("t", "shop", "crm", "1", "2026-01-01T00:00:00Z", "UTC", "case")
SKIP = date(2011, 12, 30)
APIA = replace(CRM, ref="apia", timezone="Pacific/Apia")
ERROR = "^invalid observation period or minimum sample$"


@pytest.mark.parametrize("source,start", [
    (APIA, SKIP),
    (replace(CRM, timezone="Etc/GMT-8"), date.min),
])
def test_invalid_period_is_not_an_empty_sample(source, start):
    with pytest.raises(ValueError, match=ERROR):
        calculate_observations([source], start=start, end=start + timedelta(days=1), **SCOPE)


def test_one_invalid_zone_rejects_batch_after_scope_filtering():
    valid = replace(CRM, timezone="Asia/Taipei", rows=(Case("a", "2011-12-30T00:00:00Z", True),))
    dates = dict(start=SKIP, end=date(2011, 12, 31))
    with pytest.raises(ValueError, match=ERROR):
        calculate_observations([valid, APIA], **dates, **SCOPE)
    item, = calculate_observations(
        [valid, replace(APIA, tenant_id="other"), replace(APIA, store_id="other")], **dates, **SCOPE)
    assert item["denominator"]["value"] == 1


def test_invalid_interior_period_rejects_all_periods():
    days = tuple(SKIP + timedelta(days=i) for i in (-1, 0, 1, 2))
    with pytest.raises(ValueError, match=ERROR):
        calculate_periods([CRM, APIA], boundaries=days, **SCOPE)


@pytest.mark.parametrize("start,end", [(date.min, date(1, 1, 2)), (date(9999, 12, 30), date.max)])
def test_representable_utc_empty_period(start, end):
    snapshot = replace(CRM, updated_at=f"{end.isoformat()}T00:00:00Z")
    item, = calculate_observations([snapshot], start=start, end=end, **SCOPE)
    assert item["coverage"]["empty"] and item["coverage"]["insufficient_sample"]
    assert item["denominator"]["value"] == 0
    assert item["numerator"]["value"] is None


@pytest.mark.parametrize("zone,lower,upper,hours", [
    ("Asia/Taipei", "2024-02-29T00:00:00+08:00", "2024-03-01T00:00:00+08:00", 24),
    ("America/New_York", "2024-03-10T00:00:00-05:00", "2024-03-11T00:00:00-04:00", 23),
    ("America/New_York", "2024-11-03T00:00:00-04:00", "2024-11-04T00:00:00-05:00", 25),
])
def test_local_period_and_known_resolution_denominator(zone, lower, upper, hours):
    start, end = datetime.fromisoformat(lower), datetime.fromisoformat(upper)
    last = (end - timedelta(seconds=1)).isoformat()
    source = replace(CRM, timezone=zone, rows=(
        Case("before", (start - timedelta(seconds=1)).isoformat(), True),
        Case("first", lower, True), Case("last", last, False),
        Case("unknown", last, None), Case("excluded", upper, True)))
    item, = calculate_observations([source], start=start.date(), end=end.date(), **SCOPE)
    assert (item["period_start"], item["period_end"]) == (lower, upper)
    assert end - start == timedelta(hours=hours)
    assert item["coverage"]["population"] == 3
    assert not item["coverage"]["insufficient_sample"]
    assert (item["numerator"]["value"], item["denominator"]["value"]) == (1, 2)


def test_old_crm_snapshot_cannot_establish_empty_final_utc_period():
    item, = calculate_observations([CRM], start=date(9999, 12, 30), end=date.max, **SCOPE)
    coverage = item["coverage"]
    assert coverage["stale_sources"] == ["crm"]
    assert coverage["partial"] and not coverage["complete"] and not coverage["empty"]
