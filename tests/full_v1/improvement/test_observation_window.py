from dataclasses import replace
from datetime import date

import pytest

from services.insights.improvement_metrics import Case, Order, Source
from services.insights.observation_window import observations, phase, window

END = "2026-01-02T16:00:00Z"
PLAN = dict(window(date(2026, 1, 2), date(2026, 1, 3), "Asia/Taipei", 2, [("case", "crm")]),
            tenant_id="t", case_id="c", work_id="w", proposal_id="p", revision=1)
SOURCE = Source("t", "t", "crm", "v1", END, "Asia/Taipei", "case", (
    Case("a", "2026-01-01T15:59:59Z", False),
    Case("b", "2026-01-01T16:00:00Z", True),
    Case("c", END, True),
))


@pytest.mark.parametrize("now,state", [
    ("2026-01-01T15:59:59Z", "SCHEDULED"), ("2026-01-01T16:00:00Z", "OBSERVING"),
    ("2026-01-02T15:59:59.999999Z", "OBSERVING"), (END, "DUE"),
    ("2026-01-03T00:01:00+08:00", "DUE"),
])
def test_local_boundary(now, state):
    assert phase(PLAN, now) == state
    if state != "DUE":
        with pytest.raises(ValueError, match="NOT_DUE"):
            observations(PLAN, [SOURCE], now)
        return
    before, after = observations(PLAN, [SOURCE], now)
    assert [i["numerator"]["value"] for i in (before, after)] == [0, 1]
    assert after["denominator"]["value"] == 1
    assert after["coverage"]["insufficient_sample"]


def test_independent_caveats():
    failed = replace(SOURCE, status="failed", rows=())
    _, item = observations(PLAN, [failed], END)
    assert item["coverage"]["source_failed"] and item["numerator"]["value"] is None
    assert not item["coverage"]["empty"]
    _, item = observations(PLAN, [replace(SOURCE, status="partial", promotion=True)], END)
    coverage = item["coverage"]
    assert coverage["partial"] and coverage["promotion"] and not coverage["source_failed"]
    assert coverage["causality"] == "not_established"
    assert item["evidence_refs"][0]["version"] == "v1"


@pytest.mark.parametrize("sources", [[], [replace(SOURCE, tenant_id="other")],
                                     [replace(SOURCE, store_id="other")],
                                     [replace(SOURCE, ref="other")], [SOURCE, SOURCE]])
def test_no_silent_source_replacement(sources):
    with pytest.raises(ValueError, match="MISMATCH"):
        observations(PLAN, sources, END)


def test_snapshot_cutoff_and_future_evidence():
    earlier = replace(SOURCE, updated_at="2026-01-02T15:00:00Z")
    before, after = observations(PLAN, [earlier], END)
    assert before["coverage"]["complete"]
    assert not after["coverage"]["complete"] and after["coverage"]["partial"]
    assert after["coverage"]["stale_sources"] == ["crm"]
    with pytest.raises(ValueError, match="FUTURE_SNAPSHOT"):
        observations(PLAN, [replace(SOURCE, updated_at="2026-01-03T00:00:00Z")], END)


def test_window_keeps_source_scales_and_rejects_conflicting_link():
    plan = dict(PLAN, sources=[["order", "ota"], ["order", "pms"]])
    before = Order("a", SOURCE.rows[0].at, "TWD", 100, 10, {}, "one", currency_scale_ref="s1")
    after = replace(before, id="b", at=SOURCE.rows[1].at, verified_order_id="two",
                    currency_scale_ref="s2")
    ota = replace(SOURCE, kind="order", ref="ota", rows=(before, after))
    pms = replace(ota, ref="pms", version="v2", rows=(after,))
    items = observations(plan, [ota, pms], END)
    assert [(i["coverage"]["period"], i["numerator"]["currency_scale_ref"],
             i["numerator"]["value"]) for i in items] == [
        ("baseline", "s1", 90), ("baseline", "s1", None),
        ("observation", "s2", 90), ("observation", "s2", None)]
    for item in items:
        assert item["query_version"] == "improvement-v2"
        assert item["case_dedupe_version"] == "store-verified-order-work-case-v2"
        assert [(e["ref"], e["version"]) for e in item["evidence_refs"]] == [
            ("ota", "v1"), ("pms", "v2")]
    with pytest.raises(ValueError, match="conflicting order currency_scale_ref"):
        observations(plan, [ota, replace(pms, rows=(replace(after, currency_scale_ref="s1"),))], END)
