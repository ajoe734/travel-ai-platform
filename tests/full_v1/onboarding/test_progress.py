"""FV1-ONBOARD-DEV：合成來源，無外部 I/O。"""
import json
import unittest
from dataclasses import replace

from connectors.types import (
    AuthorizationState, CapabilityDescriptor, ConnectorMode, MerchantConsentState,
    OperationalAvailability, SideEffect, SupportLevel,
)
from services.onboarding.progress import CapabilityObservation, Milestone, Progress, ReadState, Scope, Source


SHOP = Scope("tenant", "hotel")
AGENCY = Scope("tenant", "agency")


def source(ref, *fields, shop=SHOP, **kwargs):
    return Source(shop, ref, "v1", "2026-12-16T10:00:00Z", "direct",
                  ReadState.READ, fields, **kwargs)


class ProgressTests(unittest.TestCase):
    def resume(self, progress):
        payload = progress.snapshot()
        loaded = Progress.restore(payload, progress.scope)
        self.assertEqual(loaded, progress)
        self.assertEqual(loaded.pending, progress.pending)
        self.assertEqual(loaded.snapshot(), payload)
        return loaded

    def test_resume_every_milestone(self):
        for shop, service, question in [(SHOP, "lodging", "check_in"),
                                        (AGENCY, "agency", "supplier_confirmation")]:
            p = Progress(shop, (service,), ("faq", question), "direct")
            self.assertEqual(p.pending, ("faq", question))
            p = self.resume(p).advance()
            p = p.add_source(source("website", "faq", shop=shop))
            self.assertEqual(p.pending, (question,))
            p = self.resume(p).advance().confirm(question, "answer-ref")
            self.assertEqual(p.pending, ())
            p = self.resume(p).advance().confirm("policy", "policy-v2")
            p = self.resume(p).advance().rehearse("scenario-1")
            self.assertEqual(self.resume(p).milestone, Milestone.REHEARSAL)
            with self.assertRaises(ValueError):
                p.advance()

    def test_scope_is_required_on_read_and_source_update(self):
        p = Progress(SHOP, ("lodging",), ("faq",), "direct").add_source(source("web", "faq"))
        for other in (AGENCY, Scope("other", "hotel")):
            with self.assertRaises(ValueError):
                Progress.restore(p.snapshot(), other)
            with self.assertRaises(ValueError):
                p.add_source(source("foreign", "faq", shop=other))
            data = json.loads(p.snapshot())
            data["sources"][0]["scope"]["merchant_id"] = "foreign"
            with self.assertRaises(ValueError):
                Progress.restore(json.dumps(data), SHOP)

    def test_documents_do_not_provide_live_inventory(self):
        p = Progress(SHOP, ("lodging",), ("faq", "room_availability"), "direct")
        p = p.add_source(source("website", "faq", "room_availability"))
        p = self.resume(p.add_source(source("policy.pdf", "policy")))
        self.assertTrue(p.faq_prepared)
        self.assertEqual(p.pending, ("room_availability",))
        self.assertIsNone(p.operation_source("room_availability"))

    def test_agency_references_and_partial_read(self):
        p = Progress(AGENCY, ("agency",), ("quote", "supplier_confirmation"), "direct")
        p = p.add_source(replace(source("supplier-A", "quote", shop=AGENCY),
                                 state=ReadState.PARTIAL))
        self.assertEqual(p.pending, ("supplier_confirmation",))
        p = self.resume(p.add_source(source("supplier-B", "supplier_confirmation", shop=AGENCY)))
        self.assertEqual(p.pending, ())
        self.assertEqual(p.gaps, {"supplier-A": ("PARTIAL",)})
        self.assertEqual(len(p.sources), 2)
        with self.assertRaises(ValueError):
            Progress(AGENCY, ("agency",), ("room_availability",), "direct")

    def test_independent_read_and_capability_gaps(self):
        descriptor = CapabilityDescriptor(
            "availability.read", SupportLevel.UNVERIFIED, AuthorizationState.MISSING,
            MerchantConsentState.WITHDRAWN, OperationalAvailability.DEGRADED,
            ConnectorMode.SYNC, "ROOM_NIGHT", SideEffect.READ,
        )
        p = Progress(SHOP, ("lodging",), ("faq", "room_availability"), "direct")
        failed = replace(source("website", "faq"), state=ReadState.READ_FAILED, reason="timeout")
        p = p.add_source(failed).add_source(source(
            "pms", operations=("room_availability",),
            capability=CapabilityObservation.observe(descriptor),
        ))
        p = self.resume(p)
        self.assertFalse(p.faq_prepared)
        self.assertEqual(p.gaps, {"website": ("READ_FAILED",), "pms": (
            "UNVERIFIED", "AUTHORIZATION_MISSING", "CONSENT_WITHDRAWN", "DEGRADED",
        )})
        self.assertEqual(p.sources[0].reason, "timeout")
        p = p.add_source(source("website", "faq"))
        self.assertTrue(p.faq_prepared)
        self.assertEqual(set(p.gaps), {"pms"})
        with self.assertRaises(ValueError):
            p.add_source(replace(failed, observed_at="2025-01-01T00:00:00Z"))

    def test_conflicting_routes_are_field_specific(self):
        p = Progress(SHOP, ("lodging",), ("faq", "booking", "refund"), "direct")
        p = p.confirm("faq", "answer")
        for ref in ("pms", "channel"):
            p = p.add_source(source(ref, operations=("booking", "refund")))
        self.assertIsNone(p.operation_source("booking"))
        self.assertEqual(p.conflicts["refund"], ("pms", "channel"))
        self.assertEqual(p.pending, ("booking", "refund"))
        with self.assertRaises(ValueError):
            p.select_source("refund", "unknown")
        p = self.resume(p.select_source("booking", "pms").select_source("refund", "channel"))
        self.assertEqual(p.pending, ())
        p = p.add_source(source("policy", "policy"))
        self.assertEqual(p.pending, ())
        p = self.resume(p.add_source(source("ota", operations=("booking",))))
        self.assertEqual(p.pending, ("booking",))
        self.assertEqual(p.operation_source("refund"), "channel")
        self.assertIsNone(p.operation_source("booking"))
        self.assertTrue(p.faq_prepared)
        self.assertEqual(p.add_source(p.sources[-1]), p)

    def test_retry_does_not_change_responsibility(self):
        p = Progress(SHOP, ("lodging",), ("booking",), "direct")
        a = source("a", operations=("booking",))
        b = replace(a, ref="b")
        p = p.add_source(a).add_source(b).select_source("booking", "a")
        p = self.resume(p.add_source(replace(a, state=ReadState.MISSING_AUTHORIZATION)))
        self.assertEqual(p.operation_source("booking"), "a")
        self.assertEqual(p.gaps["a"], ("MISSING_AUTHORIZATION", "UNVERIFIED"))
        self.assertEqual(p.pending, ())

    def test_rehearsal_does_not_supply_missing_evidence(self):
        p = Progress(SHOP, ("lodging",), ("room_availability",), "direct")
        with self.assertRaises(ValueError):
            p.confirm("room_availability", "simulation")
        with self.assertRaises(ValueError):
            p.rehearse("too-early")
        p = p.advance().advance().advance().advance()
        after = self.resume(p.rehearse("read-back-demo"))
        self.assertEqual(after.pending, ("room_availability",))
        self.assertEqual(after.rehearsals, ("read-back-demo",))
        self.assertEqual(after.sources, ())
        for key, value in [("production_enabled", True), ("activation_evidence", ["read-back-demo"]),
                           ("schema_version", 2), ("milestone", "ACTIVE")]:
            with self.assertRaises(ValueError):
                Progress.restore(json.dumps({**json.loads(after.snapshot()), key: value}), SHOP)

    def test_multiple_services_and_channel_isolation(self):
        p = Progress(AGENCY, ("agency", "experience"), ("quote", "meeting"), "direct")
        p = p.confirm("quote", "quote-ref")
        with self.assertRaises(ValueError):
            p.add_source(replace(source("doc", "meeting", shop=AGENCY), applies_to="ota"))
        self.assertEqual(self.resume(p).pending, ("meeting",))
