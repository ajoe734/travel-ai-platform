"""同一組合成快照分別經單期與提案觀察期入口計算。"""
from dataclasses import replace
from datetime import date

import pytest

from services.insights.improvement_metrics import Order, Source, calculate_observations
from services.insights.observation_window import observations, window

START, END = date(2026, 1, 1), date(2026, 1, 2)
EARLY = "2026-01-01T10:00:00Z"
OTA = Source("t", "t", "ota", "v1", EARLY, "Asia/Taipei", "order")
SALE = Order("a", EARLY, "TWD", 1200, 200, {"service": 300}, currency_scale_ref="twd-v1")


def both_paths(*sources):
    single = calculate_observations(sources, tenant_id="t", store_id="t", case_id="c",
                                    start=START, end=END, minimum_sample=2)
    plan = dict(window(START, END, OTA.timezone, 2, [(s.kind, s.ref) for s in sources]),
                tenant_id="t", case_id="c", work_id="w", proposal_id="p", revision=1)
    items = observations(plan, sources, "2026-01-01T16:00:01Z")
    baseline = [i for i in items if i["coverage"]["period"] == "baseline"]
    assert len(baseline) == 2
    for item in baseline:
        assert item["coverage"]["complete"] and item["coverage"]["empty"]
        assert "stale_sources" not in item["coverage"]
    current = [i for i in items if i["coverage"]["period"] == "observation"]
    assert len(single) == len(current) == 2
    for direct, bound in zip(single, current):
        assert bound == {**direct, "coverage": dict(direct["coverage"], proposal_id="p",
                        proposal_revision=1, work_id="w", period="observation")}
    return single


@pytest.mark.parametrize("rows", [(), (SALE,)])
@pytest.mark.parametrize("updated_at,stale", [
    (EARLY, True),
    ("2026-01-02T00:59:59+09:00", True),
    ("2026-01-01T11:00:00-05:00", False),
    ("2026-01-01T16:00:01Z", False),
])
def test_same_cutoff(rows, updated_at, stale):
    revenue, profit = both_paths(replace(OTA, updated_at=updated_at, rows=rows))
    for item in (revenue, profit):
        coverage = item["coverage"]
        assert coverage["partial"] is stale
        assert coverage["complete"] is not stale
        assert coverage["empty"] is (not rows and not stale)
        if stale:
            assert coverage["stale_sources"] == ["ota"]
        else:
            assert "stale_sources" not in coverage
        assert item["denominator"]["value"] == len(rows)
    assert revenue["numerator"]["value"] == (1000 if rows else None)
    assert profit["numerator"]["value"] == (700 if rows else None)
