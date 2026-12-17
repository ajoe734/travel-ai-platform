"""固定合成資料直接呼叫對帳服務，不模擬計算或資料庫。"""
import unittest
from decimal import Decimal

from services.billing.reconciliation import reconcile


TWD = ("TWD", "scale-v1")
SALE = dict(tenant_id="a", id="sale", order_id="o", contract_version_id=None,
            attribution_kind="CHANNEL_CUSTOMER", entry_kind="CHANNEL_COMMISSION",
            business_key="sale", amount_minor_units=100, currency="TWD",
            currency_scale_ref="scale-v1", occurred_at="2026-11-28T00:00:00Z",
            reversal_of=None, refund_id=None, basis={"event": "sale"})
REFUND = dict(SALE, id="adjust", business_key="adjust", amount_minor_units=-40,
              reversal_of="sale", refund_id="refund", occurred_at="2026-12-02T00:00:00Z")
MISSING = dict(tenant_id="a", id="pending", business_key="usage", case_id="case",
               order_id=None, request_hash="a"*64, cost_kind="MODEL", outcome="FAILED",
               manual_remediation=False, quantity=Decimal("2"), unit="token",
               provider_usage_ref=None, cost_status="INCOMPLETE", amount_minor_units=None,
               currency=None, currency_scale_ref=None, supersedes_cost_id=None,
               occurred_at=SALE["occurred_at"])
FINAL = dict(MISSING, id="final", business_key="usage:final", cost_status="ACTUAL",
             amount_minor_units=7, currency="TWD", currency_scale_ref="scale-v1",
             provider_usage_ref="provider", supersedes_cost_id="pending")
ACTUAL = dict(FINAL, id="known", business_key="known", provider_usage_ref="known",
              supersedes_cost_id=None, amount_minor_units=3)


class ReconciliationTest(unittest.TestCase):
    def test_replay_and_cross_period_isolation(self):
        rows = [SALE, dict(SALE, tenant_id="b"),
                dict(SALE, id="usd", business_key="usd", currency="USD"),
                dict(SALE, id="scale", business_key="scale", currency_scale_ref="v2")]
        before = reconcile(rows, [])
        after = reconcile(rows + [REFUND], [])
        self.assertEqual(after, reconcile([REFUND, *reversed(rows), REFUND, *rows], []))
        self.assertEqual(after["b"], before["b"])
        groups = after["a"]["groups"]
        self.assertEqual(set(groups), {TWD, ("USD", "scale-v1"), ("TWD", "v2")})
        for key in groups.keys() - {TWD}:
            self.assertEqual(groups[key], before["a"]["groups"][key])
        net = groups[TWD]["CHANNEL_COMMISSION"]
        self.assertEqual(net["amount_minor_units"], 60)
        self.assertEqual(net["source_ids"], ["adjust", "sale"])
        self.assertEqual(net["reversals"], [{
            "id": "adjust", "reversal_of": "sale", "refund_id": "refund",
            "occurred_at": REFUND["occurred_at"], "original_occurred_at": SALE["occurred_at"],
            "amount_minor_units": -40,
        }])

    def test_missing_then_corrected(self):
        other = dict(MISSING, tenant_id="b")
        before = reconcile([SALE], [MISSING, ACTUAL, other, MISSING])
        self.assertEqual(before["a"]["missing_count"], 1)
        self.assertEqual(before["a"]["missing_ids"], ["pending"])
        self.assertIsNone(before["a"]["groups"][TWD]["AI_COST"]["amount_minor_units"])
        self.assertEqual(before["a"]["groups"][TWD]["AI_COST"]["known_minor_units"], 3)
        after = reconcile([SALE], [FINAL, other, ACTUAL, MISSING, FINAL])
        self.assertEqual(after["b"], before["b"])
        self.assertEqual(after["b"]["groups"], {})
        self.assertEqual(after["a"]["missing_count"], 0)
        cost = after["a"]["groups"][TWD]["AI_COST"]
        self.assertEqual(cost["source_ids"], ["final", "known"])
        self.assertEqual(cost["amount_minor_units"], 10)
        self.assertEqual(cost["supersedes"], {"final": "pending"})

    def test_independent_sources(self):
        rows = [dict(SALE, id=k, business_key=k, entry_kind=k, amount_minor_units=n)
                for k, n in [("GMV", 500), ("PLATFORM_REVENUE", 50), ("SUPPLIER_PAYABLE", 350)]]
        group = reconcile([SALE, *rows], [ACTUAL])["a"]["groups"][TWD]
        for row in [SALE, *rows]:
            metric = group[row["entry_kind"]]
            self.assertEqual(metric["amount_minor_units"], row["amount_minor_units"])
            self.assertEqual(metric["source_ids"], [row["id"]])
        self.assertEqual(group["AI_COST"]["source_ids"], ["known"])

    def test_reject_conflicting_replays(self):
        for change in (dict(currency="USD"), dict(basis={}), dict(amount_minor_units=101),
                       dict(id="another"), dict(amount_minor_units=100.0)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                reconcile([SALE, dict(SALE, **change)], [])
        with self.assertRaises(ValueError):
            reconcile([], [ACTUAL, dict(ACTUAL, provider_usage_ref="changed")])
