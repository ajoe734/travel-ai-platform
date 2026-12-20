import unittest
from uuid import UUID

from jsonschema import Draft202012Validator, ValidationError

from specs.full_v1.shared.validation import (
    SCHEMA, STORE, check_operation_snapshot, notification_blocks_completion, validate,
)

TENANT = str(UUID(int=1))
BASE = dict(schema_version="1.0", tenant_id=TENANT)
SCOPE = dict(tenant_id=TENANT, environment="PRODUCTION", external_ref="receipt-3")
NOW = "2026-12-16T00:00:00Z"


def ref(n):
    return dict(tenant_id=TENANT, id=str(UUID(int=n)))


SOURCE = dict(BASE, source=ref(2), account=ref(3), scope=ref(4), external_ref="hotel-1",
              source_revision="etag-8", observed_at=NOW, purpose="QUOTE", usage="ACTIVE")
ACTOR = dict(actor_kind="EMPLOYEE", actor_id=ref(5)["id"])
OWNER = dict(BASE, case=ref(6), scope="EXECUTION", owner=ACTOR, owner_revision=1, work=ref(7))
OP = dict(BASE, actor=ACTOR, ownership=OWNER, task=ref(8), resource=ref(9), target_revision=2,
          demand_revision=3, operation="book", business_key="booking:create:9", request_hash="a"*64,
          policy_version="p1", source=SOURCE, quote=ref(10), quote_revision=2)
EVIDENCE = dict(tenant_id=TENANT, id=ref(11)["id"], work_id=ref(7), source_account="account-A",
                source_revision="r2", observed_at=NOW, verified_at=NOW, verifier_version="v1",
                payload_hash="b"*64, environment="PRODUCTION", external_ref="receipt-3",
                evidence_type="NOTIFICATION_DELIVERED")
NOTICE = dict(BASE, work=ref(7), notification=ref(12), condition_id="ticket",
              completion_contract_version="1.0", required_for_completion=True, status="DELIVERED",
              evidence=EVIDENCE)


class SharedTest(unittest.TestCase):
    def reject(self, *records):
        for record in records:
            with self.subTest(record=record), self.assertRaises(ValidationError):
                validate(record, **SCOPE)

    def test_context(self):
        Draft202012Validator.check_schema(SCHEMA)
        Draft202012Validator.check_schema(STORE[SCHEMA["$id"].replace("contract.", "conversation-event.")])
        for record in (SOURCE, OWNER, OP, dict(SOURCE, usage="HISTORICAL_ONLY")):
            validate(record, **SCOPE)
        self.reject(dict(OP, schema_version="2.0"), dict(OP, demand_revision=0),
                    dict(OP, ownership=dict(OWNER, scope="REPLY")),
                    dict(OP, source=dict(SOURCE, usage="HISTORICAL_ONLY")),
                    dict(SOURCE, source_revision=""), dict(OP, quote_revision=0),
                    dict(OWNER, owner_revision=-1))
        with self.assertRaisesRegex(ValueError, "tenant_id"):
            validate(dict(OP, source=dict(SOURCE, account=dict(ref(3), tenant_id=ref(4)["id"]))), **SCOPE)

    def test_identity(self):
        link = dict(BASE, link=ref(13), revision=1, conversation=ref(14), channel_identity=ref(15),
                    subject=ref(16), status="UNVERIFIED")
        verified = dict(link, status="VERIFIED", proof=ref(17))
        for record in (link, verified, dict(verified, status="REVOKED", revocation=ref(18), revision=2)):
            validate(record, **SCOPE)
        self.reject(dict(link, status="VERIFIED"), dict(verified, status="REVOKED"))

    def test_notification(self):
        self.assertFalse(notification_blocks_completion(NOTICE, **SCOPE))
        missing = NOTICE.copy()
        del missing["evidence"]
        self.reject(missing, dict(NOTICE, status="ACCEPTED"),
                    dict(NOTICE, evidence=dict(EVIDENCE, evidence_type="ORDER_CONFIRMED")))
        for status in ("ACCEPTED", "FAILED", "UNKNOWN", "QUEUED"):
            pending = dict(missing, status=status)
            self.assertTrue(notification_blocks_completion(pending, **SCOPE))
            self.assertFalse(notification_blocks_completion(dict(pending, required_for_completion=False), **SCOPE))
        for key, value in [("environment", "MOCK"), ("work_id", ref(19)), ("external_ref", "other")]:
            with self.assertRaisesRegex(ValueError, key):
                validate(dict(NOTICE, evidence={**EVIDENCE, key: value}), **SCOPE)

    def test_supply(self):
        item = dict(BASE, work=ref(7), item=ref(20), supplier=ref(21), revision=1,
                    quote=ref(10), quote_revision=2, source=SOURCE, status="PENDING")
        confirmed = dict(item, status="CONFIRMED", evidence=dict(EVIDENCE, evidence_type="SUPPLY_CONFIRMED"))
        for record in (item, dict(item, status="UNKNOWN"), confirmed):
            validate(record, **SCOPE)
        self.reject(dict(item, status="CONFIRMED"), dict(confirmed, status="CANCELLED"),
                    dict(item, status="HELD", evidence=dict(EVIDENCE, evidence_type="SUPPLY_HELD")),
                    dict(confirmed, evidence=dict(confirmed["evidence"], payload_hash="bad")))

    def test_operation_snapshot(self):
        scope = dict(tenant_id=TENANT, environment="PRODUCTION")
        check_operation_snapshot(OP, OP.copy(), **scope)
        for change in (dict(ownership=dict(OWNER, owner_revision=2)),
                       dict(source=dict(SOURCE, source_revision="etag-9")),
                       dict(quote_revision=3), dict(demand_revision=4), dict(policy_version="p2"),
                       dict(request_hash="b"*64), dict(business_key="booking:create:10"),
                       dict(actor=dict(ACTOR, actor_id=ref(22)["id"]))):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "stale"):
                check_operation_snapshot(OP, dict(OP, **change), **scope)
        stale = dict(OP, actor=dict(ACTOR, on_behalf_of_case_owner_revision=0))
        with self.assertRaisesRegex(ValueError, "owner_revision"):
            check_operation_snapshot(stale, stale, **scope)
