"""合成可信快照與不可信模型輸入，不呼叫供應商。"""
import unittest
from uuid import UUID

from jsonschema import Draft202012Validator, ValidationError

from specs.full_v1.shared.thread_scope import (
    SCOPE, check_agent_output, check_knowledge, check_lease, check_proposal, check_tool_result,
)

TENANT = str(UUID(int=1))
BASE = dict(schema_version="1.1", tenant_id=TENANT)
OLD = dict(BASE, schema_version="1.0")
START, NOW, END = (f"2026-12-20T{hour}:00:00Z" for hour in (10, 11, 12))


def ref(i):
    return dict(tenant_id=TENANT, id=str(UUID(int=i)))


IDENTITY = dict(OLD, link=ref(2), revision=1, conversation=ref(3), subject=ref(4),
                channel_identity=ref(5), proof=ref(6), status="VERIFIED")
CHALLENGE = dict(BASE, challenge=ref(7), conversation=ref(3), subject=ref(4), channel_identity=ref(5),
                 method="OTP", issued_at=START, verified_at=NOW, expires_at=END, evidence_ref=ref(6))
LINK = dict(BASE, identity=IDENTITY, challenge=CHALLENGE, identity_grant=ref(8), case=ref(13),
            resource=ref(9), purpose="BOOK", expires_at=END, revoked_at=None)
LEASE = dict(BASE, thread=ref(10), owner=ref(11), owner_epoch=3, expires_at=END, state="AI_ACTIVE",
             handoff_attempt=None, accepted_evidence=None, connected_evidence=None)
BINDING = dict(BASE, environment="MOCK", thread=ref(10), thread_revision=5, session=ref(12),
               conversation=ref(3), channel_identity=ref(5), subject=ref(4), identity_grant=ref(8),
               link_revision=1, case=ref(13), case_revision=2, demand_revision=1, work=ref(14),
               work_revision=3, owner=ref(11), owner_epoch=3, owner_revision=1, resource=ref(9), purpose="BOOK")
CONTEXT = dict(BASE, binding=BINDING, latest_events=[ref(15)["id"]], open_proposals=[ref(16)],
               receipts=[], evidence_links=[ref(6)])
PROPOSAL = dict(BASE, binding=BINDING, proposal=ref(16), proposal_revision=2, expires_at=END,
                output=dict(tool="booking.propose"), request_hash="a"*64)
TRUST = dict(current=PROPOSAL, context=CONTEXT, lease=LEASE, link=LINK,
             tenant_id=TENANT, environment="MOCK", now=NOW)


class ScopeTest(unittest.TestCase):
    def test_model_boundary(self):
        Draft202012Validator.check_schema(SCOPE)
        for value in (dict(response="您好"), dict(tool="booking.propose"),
                      dict(tool="knowledge.search", query="入住政策")):
            check_agent_output(value)
            for key in ("tenant_id", "identity_grant", "owner_epoch", "confirmed", "resource",
                        "dataset_id", "api_key", "filter", "receipt", "extra"):
                with self.subTest(key=key), self.assertRaises(ValidationError):
                    check_agent_output({**value, key: True})
        with self.assertRaises(ValidationError):
            check_agent_output(dict(tool="booking.execute"))

    def test_versions_and_identity(self):
        check_proposal(PROPOSAL, **TRUST)
        for key in ("thread_revision", "case_revision", "work_revision", "demand_revision",
                    "link_revision", "owner_revision", "owner_epoch"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                check_proposal(PROPOSAL, **dict(TRUST, context=dict(
                    CONTEXT, binding={**BINDING, key: BINDING[key]+1})))
        for change in (dict(identity_grant=ref(88)), dict(revoked_at=NOW), dict(expires_at=NOW),
                       dict(resource=ref(12)), dict(purpose="OTHER"), dict(identity=dict(IDENTITY, revision=2)),
                       dict(challenge=dict(CHALLENGE, verified_at=None, evidence_ref=None)),
                       dict(challenge=dict(CHALLENGE, subject=ref(31))),
                       dict(challenge=dict(CHALLENGE, evidence_ref=dict(ref(6), tenant_id=ref(7)["id"])))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_proposal(PROPOSAL, **dict(TRUST, link=dict(LINK, **change)))
        for change in (dict(proposal_revision=1), dict(request_hash="b"*64),
                       dict(binding=dict(BINDING, identity_grant=ref(81)))):
            with self.assertRaises(ValueError):
                check_proposal(dict(PROPOSAL, **change), **TRUST)

    def test_handoff(self):
        scope = dict(tenant_id=TENANT, now=NOW)
        queued = dict(LEASE, state="HUMAN_QUEUED", handoff_attempt=ref(41), owner_epoch=4)
        human = dict(queued, state="HUMAN_ACTIVE", accepted_evidence=ref(42), connected_evidence=ref(43),
                     owner_epoch=5, owner=ref(44))
        pending = dict(human, state="AI_RESUME_PENDING", owner_epoch=6)
        resumed = dict(LEASE, owner_epoch=7)
        for before, after in ((LEASE, queued), (queued, human), (human, pending), (pending, resumed)):
            check_lease(after, previous=before, **scope)
            with self.assertRaises(ValueError):
                check_proposal(PROPOSAL, **dict(TRUST, lease=after))
        for after in (dict(human, connected_evidence=None), dict(queued, connected_evidence=ref(1)),
                      dict(LEASE, expires_at=NOW), LEASE):
            with self.assertRaises(ValueError):
                check_lease(after, previous=LEASE, **scope)
        with self.assertRaises(ValueError):
            check_lease(resumed, previous=human, **scope)

    def test_receipt(self):
        actor = dict(actor_kind="AI_AGENT", actor_id=ref(11)["id"])
        ownership = dict(OLD, owner=actor, owner_revision=1, scope="EXECUTION", case=ref(13), work=ref(14))
        source = dict(OLD, source=ref(41), account=ref(42), scope=ref(43), external_ref="mock",
                      observed_at=NOW, source_revision="1", usage="ACTIVE", purpose="BOOK")
        keys = dict(operation="book", task=ref(45), business_key="booking:create:45", request_hash="a"*64)
        op = dict(OLD, **keys, actor=actor, ownership=ownership, resource=ref(9), target_revision=2,
                  demand_revision=1, policy_version="1", source=source)
        result = dict(BASE, **keys, binding=BINDING, proposal=ref(16), proposal_revision=2,
                      receipt=ref(46), evidence_ref=ref(47), status="ACCEPTED")
        args = dict(accepted=PROPOSAL, operation=op, tenant_id=TENANT, environment="MOCK")
        for status in ("ACCEPTED", "UNKNOWN", "PENDING"):
            check_tool_result(dict(result, status=status), **args)
        with self.assertRaises(ValueError):
            check_tool_result(dict(result, operation="refund"), **dict(args, operation=dict(op, operation="refund")))
        for change in (dict(business_key="booking:create:46"), dict(task=ref(46)), dict(proposal_revision=1)):
            with self.assertRaises(ValueError):
                check_tool_result(dict(result, **change), **args)

    def test_search(self):
        source = dict(BASE, store=ref(18), channel="LINE", purpose="POLICY", visibility="traveler_visible",
                      dataset_id="mock", source=ref(19), document="doc", source_revision="v1",
                      source_hash="c"*64, approval=ref(20), approved_at=START, effective_from=START,
                      effective_until=END, revoked_at=None)
        args = dict(mapping=[source], tenant_id=TENANT, now=NOW, store=ref(18), channel="LINE",
                    purpose="POLICY", visibility="traveler_visible")
        item = dict(mapping=source, chunk="chunk", chunk_hash="d"*64, citation="入住規則 §1",
                    retrieved_at=NOW, evidence_ref=ref(21))
        result = dict(BASE, status="FOUND", citations=[item])
        check_knowledge(result, **args)
        for status in ("CONFLICT", "NO_ANSWER", "UNKNOWN"):
            check_knowledge(dict(result, status=status, citations=[]), **args)
            with self.assertRaises(ValueError):
                check_knowledge(dict(result, status=status), **args)
        for change in (dict(now=END), dict(visibility="internal"), dict(channel="VOICE"),
                       dict(mapping=[]), dict(purpose="PRICE"), dict(store=ref(55))):
            with self.assertRaises(ValueError):
                check_knowledge(result, **dict(args, **change))
        for change in (dict(revoked_at=NOW), dict(tenant_id=ref(2)["id"])):
            bad = dict(source, **change)
            with self.assertRaises(ValueError):
                check_knowledge(dict(result, citations=[dict(item, mapping=bad)]), **dict(args, mapping=[bad]))

    def test_grant_cannot_move_between_cases(self):
        other = dict(BINDING, case=ref(99))
        proposed = dict(PROPOSAL, binding=other)
        with self.assertRaisesRegex(ValueError, "case"):
            check_proposal(proposed, **dict(TRUST, current=proposed, context=dict(CONTEXT, binding=other)))
