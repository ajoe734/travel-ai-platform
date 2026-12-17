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
    current = [i for i in items if i["coverage"]["period"] == "observation"]
    assert len(single) == len(current) == 2
    for direct, bound in zip(single, current):
        assert bound == {**direct, "coverage": dict(direct["coverage"], proposal_id="p",
                        proposal_revision=1, work_id="w", period="observation")}
    return baseline, single


@pytest.mark.parametrize("rows", [(), (SALE,)])
@pytest.mark.parametrize("updated_at,stale", [
    (EARLY, True),
    ("2026-01-02T00:59:59+09:00", True),
    ("2026-01-01T11:00:00-05:00", False),
    ("2026-01-01T16:00:01Z", False),
])
def test_same_cutoff(rows, updated_at, stale):
    baseline, (revenue, profit) = both_paths(replace(OTA, updated_at=updated_at, rows=rows))
    for item in baseline:
        assert item["coverage"]["complete"] and item["coverage"]["empty"]
        assert "stale_sources" not in item["coverage"]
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


def test_only_stale_successes_are_listed_alongside_independent_caveats():
    sale = replace(SALE, costs={"service": None})
    baseline, (revenue, profit) = both_paths(
        replace(OTA, ref="pms", promotion=True),
        replace(OTA, ref="offline", status="disconnected"),
        replace(OTA, ref="failed", status="failed"),
        replace(OTA, ref="incomplete", status="partial"),
        replace(OTA, ref="current", updated_at="2026-01-01T16:00:00Z"),
        replace(OTA, rows=(sale,)),
    )
    for item in baseline:
        assert "stale_sources" not in item["coverage"]
    for item in (revenue, profit):
        coverage = item["coverage"]
        assert coverage["stale_sources"] == ["ota", "pms"]
        assert coverage["partial"] and not coverage["complete"] and not coverage["empty"]
        assert coverage["source_failed"] and coverage["disconnected"]
        assert coverage["promotion"] and coverage["insufficient_sample"]
        assert item["denominator"]["value"] == 1
    assert revenue["numerator"]["value"] == 1000
    assert profit["numerator"]["value"] is None
    assert profit["coverage"]["missing_costs"] == {"service": 1}
    assert profit["coverage"]["covered"] == 0


def test_same_instant_can_cover_taipei_but_not_utc():
    local = replace(OTA, updated_at="2026-01-01T16:00:00Z")
    items = calculate_observations([local, replace(local, timezone="UTC", ref="utc")],
                                   tenant_id="t", store_id="t", case_id="c", start=START, end=END)
    assert len(items) == 4
    for item in items:
        coverage = item["coverage"]
        if coverage["timezone"] == "Asia/Taipei":
            assert coverage["complete"] and coverage["empty"]
            assert "stale_sources" not in coverage
        else:
            assert coverage["timezone"] == "UTC"
            assert coverage["stale_sources"] == ["utc"]
            assert coverage["partial"] and not coverage["empty"]
