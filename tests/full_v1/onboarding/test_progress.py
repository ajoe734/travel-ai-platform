"""FV1-ONBOARD-DEV：合成來源，無外部 I/O。"""
import json
import unittest
from dataclasses import replace

from connectors.types import (
    AuthorizationState, CapabilityDescriptor, ConnectorMode, MerchantConsentState,
    OperationalAvailability, SideEffect, SupportLevel,
)
from services.onboarding.progress import Milestone, Progress, ReadState, Scope, Source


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
