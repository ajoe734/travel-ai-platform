"""FV1-IMPROVEMENT 回接 InsightService 前的合成資料與手算基準。"""
from dataclasses import replace
from datetime import date
import unittest
from unittest.mock import patch

from services.insights.improvement_metrics import (
    Case, Order, Source, Work, calculate_observations,
)
from services.insights.service import InsightService


AT = "2026-01-01T10:00:00Z"
OTA = Source("t", "shop", "ota", "v1", "2026-01-02T00:00:00Z", "Asia/Taipei", "order")
PMS = replace(OTA, ref="pms", version="v2")
SALE = Order("a", AT, "TWD", 1200, 200, {"commission": 100, "service": 300}, "verified-1",
             currency_scale_ref="twd-v1")


def query(*sources, **options):
    return calculate_observations(
        sources, tenant_id="t", store_id="shop", case_id="analysis",
        start=date(2026, 1, 1), end=date(2026, 1, 2), **options,
    )


def metric(results, key):
    item, = [result for result in results if result["metric_key"] == key]
    return item


class ImprovementTests(unittest.TestCase):
    def test_verified_cross_channel_order(self):
        results = query(replace(OTA, rows=(SALE,)), replace(PMS, rows=(replace(SALE, id="b"),)))
        revenue = metric(results, "refund_adjusted_revenue")
        self.assertEqual(revenue["numerator"]["value"], 1000)
        self.assertEqual(revenue["denominator"]["value"], 1)
        self.assertEqual(metric(results, "known_cost_contribution")["numerator"]["value"], 600)
        self.assertEqual([(e["ref"], e["version"]) for e in revenue["evidence_refs"]],
                         [("ota", "v1"), ("pms", "v2")])

    def test_missing_cost_keeps_known_components(self):
        other = Order("b", AT, "TWD", 500, 0, {"commission": 50, "service": None},
                      currency_scale_ref="twd-v1")
        results = query(replace(OTA, rows=(SALE, other)))
        profit = metric(results, "known_cost_contribution")
        # 1200 - 200 + 500 - (100 + 300 + 50) = 1050
        self.assertEqual(profit["numerator"]["value"], 1050)
        self.assertEqual(profit["coverage"]["covered"], 1)
        self.assertEqual(profit["coverage"]["missing_costs"], {"service": 1})
        self.assertEqual(profit["denominator"]["value"], 2)
        self.assertTrue(metric(results, "refund_adjusted_revenue")["coverage"]["complete"])

    def test_manual_recovery_stays_in_denominator(self):
        auto = Work("w", AT, eligible=True, verified=True, automated=True,
                    manual_recovery=False, released_minutes=15)
        rows = (auto, replace(auto, id="rescued", manual_recovery=True, released_minutes=5),
                replace(auto, id="pending", verified=False, released_minutes=0),
                replace(auto, id="excluded", eligible=False))
        result = metric(query(replace(OTA, kind="work", rows=rows)), "fully_automated_rate")
        self.assertEqual(result["numerator"]["value"], 1)
        self.assertEqual(result["denominator"]["value"], 3)
        self.assertEqual(result["numerator"]["released_minutes"], 20)
        self.assertNotIn("cash", str(result))

    def test_no_link_no_guess_even_with_identical_local_ids(self):
        unlinked = replace(SALE, verified_order_id=None)
        results = query(replace(OTA, rows=(unlinked, unlinked)), replace(PMS, rows=(unlinked,)))
        revenue = metric(results, "refund_adjusted_revenue")
        self.assertEqual(revenue["numerator"]["value"], 2000)
        self.assertEqual(revenue["denominator"]["value"], 2)
        self.assertEqual(revenue["coverage"]["unlinked_orders"], 2)

    def test_tenant_and_store_isolation_before_deduplication(self):
        own = replace(OTA, rows=(SALE,))
        other = replace(own, rows=(replace(SALE, revenue=99999),), version="foreign")
        self.assertEqual(query(own, replace(other, tenant_id="other"), replace(other, store_id="other")),
                         query(own))
        self.assertEqual(query(replace(other, tenant_id="other")), [])

    def test_currency_and_local_day_partitions(self):
        # 台北 1/1 零時包含，1/2 零時排除。UTC 對同兩筆的取捨相反。
        first = replace(SALE, at="2025-12-31T16:00:00Z")
        last = replace(SALE, id="b", verified_order_id="2", at="2026-01-01T16:00:00Z", refund=0)
        usd = replace(SALE, id="c", verified_order_id="3", currency="USD", currency_scale_ref="usd-v1", revenue=700)
        results = query(replace(OTA, rows=(first, last, usd)),
                        replace(PMS, timezone="UTC", rows=(first, last)))
        self.assertEqual([(r["period_start"], r["numerator"]["currency"], r["numerator"]["value"])
                          for r in results if r["metric_key"] == "refund_adjusted_revenue"],
                         [("2026-01-01T00:00:00+08:00", "TWD", 1000),
                          ("2026-01-01T00:00:00+08:00", "USD", 500),
                          ("2026-01-01T00:00:00+00:00", "TWD", 1200)])

    def test_customer_case_denominator_and_quality(self):
        case = Case("c", AT, True)
        source = replace(OTA, kind="case", promotion=True,
                         rows=(case, case, Case("d", AT, False), Case("e", AT, None)))
        result = metric(query(source, minimum_sample=3), "resolution_rate")
        self.assertEqual(result["numerator"]["value"], 1)
        self.assertEqual(result["denominator"]["value"], 2)
        coverage = result["coverage"]
        self.assertEqual((coverage["covered"], coverage["population"]), (2, 3))
        for flag in ("partial", "insufficient_sample", "promotion"):
            self.assertTrue(coverage[flag])
        self.assertEqual(coverage["causality"], "not_established")
        self.assertEqual(result["hypotheses"], [])

    def test_empty_partial_failed_and_disconnected(self):
        for status, flag in (("ok", "empty"), ("partial", "partial"),
                             ("failed", "source_failed"), ("disconnected", "disconnected")):
            with self.subTest(status=status):
                stale = (SALE,) if status in ("failed", "disconnected") else ()
                result = metric(query(replace(OTA, status=status, rows=stale)), "refund_adjusted_revenue")
                self.assertIsNone(result["numerator"]["value"])
                self.assertEqual(result["denominator"]["value"], 0)
                self.assertEqual([name for name in ("empty", "partial", "source_failed", "disconnected")
                                  if result["coverage"][name]], [flag])
        mixed = metric(query(replace(OTA, rows=(SALE,)), replace(PMS, status="failed")),
                       "refund_adjusted_revenue")
        self.assertEqual(mixed["numerator"]["value"], 1000)
        self.assertFalse(mixed["coverage"]["complete"])
        self.assertTrue(mixed["coverage"]["source_failed"])

    def test_zero_denominators_are_not_zero_rates(self):
        results = query(replace(OTA, kind="case", rows=(Case("c", AT, None),)),
                        replace(PMS, kind="work", rows=(Work("w", AT, False, True, True, False),)))
        for result in results:
            self.assertEqual(result["denominator"]["value"], 0)
            self.assertIsNone(result["numerator"]["value"])
            self.assertFalse(result["coverage"]["empty"])

    def test_no_cost_observation_is_distinct_from_explicit_zero(self):
        for costs, expected in (({}, None), ({"service": None}, None), ({"service": 0}, 1000)):
            result = metric(query(replace(OTA, rows=(replace(SALE, costs=costs),))),
                            "known_cost_contribution")
            self.assertEqual(result["numerator"]["value"], expected)
            self.assertEqual(result["coverage"]["complete"], expected is not None)

    def test_conflicts_and_invalid_input_fail_closed(self):
        for invalid in (replace(SALE, revenue=1), replace(SALE, costs={"service": 1}),
                        replace(SALE, verified_order_id=" "), replace(SALE, at="2026-01-01T10:00:00"),
                        replace(SALE, revenue=0.5)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                query(replace(OTA, rows=(SALE,)), replace(PMS, rows=(invalid,)))

    @patch("services.insights.service.repo.create_insight")
    def test_record_observation_hash_is_stable_and_version_bound(self, create):
        def hashes(sources):
            values = []
            for result in query(*sources):
                InsightService().record_observation(None, **result)
                values.append(create.call_args.kwargs["result_hash"])
            return values

        other = replace(SALE, id="b", verified_order_id=None)
        ota = replace(OTA, rows=(replace(SALE, costs={"service": None}), other))
        pms = replace(PMS, rows=(SALE,))
        cases = replace(OTA, kind="case", rows=(Case("c", AT, True),))
        work = replace(OTA, kind="work", rows=(Work("w", AT, True, True, True, False),))
        original = (ota, pms, cases, work)
        shuffled = (work, cases, pms, replace(ota, rows=ota.rows[::-1]))
        self.assertEqual(query(*original), query(*shuffled))
        self.assertEqual(metric(query(*original), "known_cost_contribution")["numerator"]["value"], 1200)
        baseline = hashes(original)
        self.assertEqual(len(baseline), 4)
        self.assertEqual(baseline, hashes(shuffled))
        self.assertNotEqual(baseline, hashes((ota, replace(pms, version="v3"), cases, work)))
        scaled = replace(SALE, currency_scale_ref="twd-v2")
        self.assertNotEqual(hashes((replace(OTA, rows=(SALE,)),)),
                            hashes((replace(OTA, rows=(scaled,)),)))
