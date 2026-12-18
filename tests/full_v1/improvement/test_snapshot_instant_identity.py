"""跨來源的 Work 與 Case 快照依實際時刻核對。"""
from dataclasses import replace
from datetime import date

import pytest

from services.insights.improvement_metrics import (
    Case, Source, Work, calculate_observations, calculate_periods,
)

UTC = "2026-12-01T00:00:00Z"
LOCAL = "2026-12-01T08:00:00+08:00"
DAYS = (date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2))
SCOPE = dict(tenant_id="tenant", store_id="store", case_id="analysis", minimum_sample=1)
WORK = Work("same", UTC, True, True, True, False, 7)
CASE = Case("same", UTC, True)


def source(ref, row, *others):
    kind = "work" if isinstance(row, Work) else "case"
    return Source("tenant", "store", ref, "v1", "2026-12-03T00:00:00Z",
                  "Asia/Taipei", kind, (row, *others))


def both_periods(sources):
    periods = calculate_periods(sources, boundaries=DAYS, **SCOPE)
    assert periods == [
        calculate_observations(sources, start=start, end=end, **SCOPE)
        for start, end in zip(DAYS, DAYS[1:])
    ]
    return periods


@pytest.mark.parametrize("row", [WORK, CASE])
def test_equivalent_replay(row):
    if isinstance(row, Work):
        others = (replace(row, id="manual", manual_recovery=True),)
        unit, population = "eligible_work", 2
    else:
        others = (Case("open", UTC, False), Case("unknown", UTC, None))
        unit, population = "cases_with_known_resolution", 3
    a = source("a", row, *others)
    b = source("b", replace(row, at=LOCAL))
    expected = both_periods([a, b])
    assert both_periods([b, a]) == expected
    assert both_periods([source("a", replace(row, at=LOCAL), *others),
                         source("b", row)]) == expected
    [empty], [metric] = expected
    assert empty["denominator"]["value"] == 0
    assert empty["numerator"]["value"] is None
    assert metric["numerator"]["value"] == 1
    assert metric["denominator"] == {"value": 2, "unit": unit}
    assert metric["coverage"]["population"] == population
    assert [item["ref"] for item in metric["evidence_refs"]] == ["a", "b"]


@pytest.mark.parametrize("entry", [calculate_observations, calculate_periods])
@pytest.mark.parametrize("row,change", [
    (WORK, {"at": "2026-12-01T08:00:01+08:00"}),
    (CASE, {"at": "2026-12-01T08:00:01+08:00"}),
    (WORK, {"manual_recovery": True}),
    (CASE, {"resolved": False}),
    (WORK, {"at": "2026-12-01T00:00:00"}),
    (CASE, {"at": "2026-12-01T00:00:00"}),
])
def test_reject_conflict(entry, row, change):
    replay = replace(row, **({"at": LOCAL} | change))
    window = (dict(boundaries=DAYS) if entry is calculate_periods
              else dict(start=DAYS[1], end=DAYS[2]))
    message = ("missing a UTC offset" if replay.at == "2026-12-01T00:00:00"
               else "conflicting work or case snapshot")
    with pytest.raises(ValueError, match=message):
        entry([source("a", row), source("b", replay)], **window, **SCOPE)


@pytest.mark.parametrize("row", [WORK, CASE])
def test_local_midnight_and_scope(row):
    midnight = replace(row, at="2026-11-30T16:00:00Z")
    before = replace(row, id="before", at="2026-11-30T15:59:59Z")
    end = replace(row, id="end", at="2026-12-01T16:00:00Z")
    a = source("a", midnight, before, end)
    b = source("b", replace(row, at="2026-12-01T00:00:00+08:00"))
    other = source("c", replace(row, at="2026-11-30T17:00:00Z"))
    first, second = both_periods([
        a, b, replace(other, timezone="UTC"),
        replace(other, tenant_id="foreign"), replace(other, store_id="foreign"),
    ])
    for period, expected in [(first, [(1, 1), (1, 1)]), (second, [(1, 1), (None, 0)])]:
        assert [m["coverage"]["timezone"] for m in period] == ["Asia/Taipei", "UTC"]
        assert [(m["numerator"]["value"], m["denominator"]["value"])
                for m in period] == expected
