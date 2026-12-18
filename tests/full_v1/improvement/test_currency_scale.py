"""同幣別尺度分組與來源核對。"""
from dataclasses import replace
from datetime import date

import pytest

from services.insights.improvement_metrics import Order, Source, calculate_observations

AT = "2026-01-01T12:00:00Z"
SALE = Order("a", AT, "TWD", 1200, 200, {"fee": 100}, "1", currency_scale_ref="s1")
OTA = Source("t", "t", "ota", "1", AT, "UTC", "order", (SALE,))
PMS = replace(OTA, ref="pms")


def query(*sources):
    return calculate_observations(sources, tenant_id="t", store_id="t", case_id="c",
                                  start=date(2026, 1, 1), end=date(2026, 1, 2), minimum_sample=2)


def test_separate_amounts_and_populations():
    second = replace(SALE, id="b", verified_order_id="2", currency_scale_ref="s2")
    third = replace(second, id="c", verified_order_id=None, revenue=600, refund=50, costs={})
    pms = replace(PMS, rows=(third, second))
    items = query(OTA, pms)
    assert items == query(replace(pms, rows=(second, third)), OTA)
    assert [(i["numerator"]["currency_scale_ref"], i["numerator"]["value"],
             i["denominator"]["value"], i["coverage"]["covered"],
             i["coverage"]["insufficient_sample"]) for i in items] == [
        ("s1", 1000, 1, 1, True), ("s1", 900, 1, 1, True),
        ("s2", 1550, 2, 2, False), ("s2", 1450, 2, 1, False)]
    assert [(i["numerator"]["revenue"], i["numerator"]["refund"])
            for i in items[::2]] == [(1200, 200), (1800, 250)]
    assert items[1]["coverage"]["missing_costs"] == {}
    assert items[3]["coverage"]["missing_costs"] == {"unspecified": 1}
    assert items[3]["coverage"]["unlinked_orders"] == 1


def test_verify_scale_before_merging_costs():
    linked = replace(SALE, id="b", costs={"fee": None})
    pms = replace(PMS, rows=(linked,))
    assert [i["numerator"]["value"] for i in query(OTA, pms)] == [1000, 900]
    conflict = replace(pms, rows=(replace(linked, currency_scale_ref="s2"),))
    with pytest.raises(ValueError, match="conflicting order currency_scale_ref"):
        query(OTA, conflict)
    with pytest.raises(ValueError, match="conflicting order currency_scale_ref"):
        query(replace(OTA, rows=(SALE, replace(SALE, currency_scale_ref="s2"))))


@pytest.mark.parametrize("scale", [None, "", "  ", 0, False])
def test_missing_scale_cannot_borrow_from_other_source(scale):
    with pytest.raises(ValueError, match="missing currency_scale_ref"):
        query(OTA, replace(PMS, rows=(replace(SALE, currency_scale_ref=scale),)))


def test_empty_snapshot_does_not_invent_units():
    for item in query(replace(OTA, rows=())):
        assert item["numerator"]["currency_scale_ref"] is None
        assert item["numerator"]["value"] is None
        assert item["denominator"]["value"] == 0
