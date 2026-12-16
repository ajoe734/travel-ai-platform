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
OTA = Source("t", "shop", "ota", "v1", AT, "Asia/Taipei", "order")
PMS = replace(OTA, ref="pms", version="v2")
SALE = Order("a", AT, "TWD", 1200, 200, {"commission": 100, "service": 300}, "verified-1")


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
        other = Order("b", AT, "TWD", 500, 0, {"commission": 50, "service": None})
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
