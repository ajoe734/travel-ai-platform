from datetime import date

import pytest

from services.insights import InsightService
from services.insights.improvement_metrics import Case, Source
from services.insights.observation_window import observations, window

KEYS = [("case", "crm")]
BINDING = dict(tenant_id="t", case_id="c", work_id="w", proposal_id="p", revision=1)
INVALID = [
    (date.min, date(1, 1, 2), "UTC"),
    (date(1, 1, 2), date(1, 1, 3), "Etc/GMT-8"),
    (date(2011, 12, 30), date(2011, 12, 31), "Pacific/Apia"),
]


@pytest.mark.parametrize("start,end,zone", INVALID)
def test_reject_before_transaction(start, end, zone):
    with pytest.raises(ValueError, match="^INVALID_OBSERVATION_WINDOW$"):
        window(start, end, zone, 1, KEYS)
    with pytest.raises(ValueError, match="^INVALID_OBSERVATION_WINDOW$"):
        InsightService().set_observation_window(
            None, tenant_id="t", proposal_id="p", expected_revision=1,
            start=start, end=end, timezone=zone, source_keys=KEYS)


@pytest.mark.parametrize("start,end,zone", INVALID)
def test_invalid_historical_plan(start, end, zone):
    now = "2026-01-01T00:00:00Z"
    plan = dict(BINDING, start=start.isoformat(), end=end.isoformat(), timezone=zone,
                minimum_sample=1, sources=[["case", "crm"]])
    source = Source("t", "t", "crm", "1", now, zone, "case", ())
    with pytest.raises(ValueError, match="^INVALID_OBSERVATION_WINDOW$"):
        observations(plan, [source], now)


@pytest.mark.parametrize("zone,lower,split,upper", [
    ("UTC", "0001-01-01T00:00:00+00:00", "0001-01-02T00:00:00+00:00", "0001-01-03T00:00:00+00:00"),
    ("UTC", "2024-02-27T00:00:00+00:00", "2024-02-29T00:00:00+00:00", "2024-03-02T00:00:00+00:00"),
    ("America/New_York", "2024-03-09T00:00:00-05:00", "2024-03-10T00:00:00-05:00", "2024-03-11T00:00:00-04:00"),
    ("America/New_York", "2024-11-02T00:00:00-04:00", "2024-11-03T00:00:00-04:00", "2024-11-04T00:00:00-05:00"),
])
def test_adjacent_local_dates(zone, lower, split, upper):
    plan = window(date.fromisoformat(split[:10]), date.fromisoformat(upper[:10]), zone, 1, KEYS)
    source = Source("t", "t", "crm", "1", upper, zone, "case", (
        Case("a", lower, False), Case("b", split, True), Case("c", upper, True)))
    items = observations(dict(plan, **BINDING), [source], upper)
    assert [(i["period_start"], i["period_end"], i["numerator"]["value"],
             i["denominator"]["value"]) for i in items] == [(lower, split, 0, 1), (split, upper, 1, 1)]
