"""#39 指標及 #100 期滿入口共用的合成訂單。"""
from dataclasses import replace
from datetime import date

import pytest

from services.insights.improvement_metrics import Order, Source, calculate_observations
from services.insights.observation_window import observations, window

END = "2026-01-02T16:00:00Z"
PLAN = dict(window(date(2026, 1, 2), date(2026, 1, 3), "Asia/Taipei", 2,
                   [("order", "ota"), ("order", "pms")]),
            tenant_id="t", case_id="c", work_id="w", proposal_id="p", revision=1)
BEFORE = Order("a", "2026-01-01T15:59:59.999999Z", "TWD", 1200, 200, {"fee": 100}, "verified",
               currency_scale_ref="twd-v1")
AFTER = replace(BEFORE, id="b", at="2026-01-02T00:00:00+08:00")
OTA = Source("t", "t", "ota", "1", END, "Asia/Taipei", "order", (BEFORE,))
PMS = replace(OTA, ref="pms", rows=(AFTER,))


def combined(sources):
    return calculate_observations(sources, tenant_id="t", store_id="t", case_id="c",
                                  start=date(2026, 1, 1), end=date(2026, 1, 3))


@pytest.mark.parametrize("sources", [(OTA, PMS), (PMS, OTA)])
@pytest.mark.parametrize("query", [combined, lambda sources: observations(PLAN, sources, END)])
def test_conflicting_order_instant(query, sources):
    with pytest.raises(ValueError, match="conflicting order timestamp"):
        query(sources)


def test_equivalent_instant_and_coverage():
    ota = replace(OTA, status="partial", promotion=True, rows=(
        replace(BEFORE, at="2026-01-01T16:00:00Z", costs={"fee": None, "service": None}),))
    items = observations(PLAN, [ota, PMS], END)
    assert items == observations(PLAN, [PMS, ota], END)
    assert [(i["coverage"]["period"], i["denominator"]["value"], i["numerator"]["value"])
            for i in items] == [("baseline", 0, None), ("baseline", 0, None),
                                ("observation", 1, 1000), ("observation", 1, 900)]
    coverage = items[-1]["coverage"]
    assert coverage["missing_costs"] == {"service": 1}
    assert coverage["partial"] and coverage["promotion"] and coverage["insufficient_sample"]
    assert coverage["work_id"] == "w"


def test_local_identity_and_scope():
    ota = replace(OTA, rows=(replace(BEFORE, verified_order_id=None),))
    pms = replace(PMS, rows=(replace(AFTER, id="a", verified_order_id=None),))
    items = observations(PLAN, [ota, pms], END)
    assert [i["numerator"]["value"] for i in items] == [1000, 900, 1000, 900]
    assert all(i["coverage"]["unlinked_orders"] == 1 for i in items)
    assert combined([OTA, replace(PMS, tenant_id="other")]) == combined([OTA])
    zones = combined([OTA, replace(PMS, timezone="UTC")])
    assert {i["coverage"]["timezone"] for i in zones} == {"Asia/Taipei", "UTC"}
    assert all(i["denominator"]["value"] == 1 for i in zones)


def test_link_change_across_periods_and_ignored_snapshots():
    changed = replace(OTA, rows=(BEFORE, replace(AFTER, id="a", verified_order_id=None)))
    with pytest.raises(ValueError, match="inconsistent order link"):
        observations(PLAN, [changed, PMS], END)
    for ignored in (replace(PMS, status="failed"), replace(PMS, status="disconnected"),
                    replace(PMS, rows=(replace(AFTER, at=END),))):
        items = observations(PLAN, [OTA, ignored], END)
        assert [i["numerator"]["value"] for i in items] == [1000, 900, None, None]
