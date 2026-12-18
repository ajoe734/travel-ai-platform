from dataclasses import replace

from services.conversations.handoff import (
    AiOutput, HandoffEvent, HandoffState, Verdict, apply_event, decide_output,
)
from services.conversations.identity_resolution import IdentityResolver
from services.conversations.outbound import ReplyAccess

AI = HandoffState("t", "c")
ACTION = AiOutput("t", "c", "ACTION", "turn", 0, "op-1")
REPLY = AiOutput("t", "c", "REPLY", "turn", 0)


def test_action_requires_explicit_unknown_operations():
    assert decide_output(AI, ACTION) == Verdict(False, "EVIDENCE_REQUIRED")
    assert decide_output(AI, ACTION, frozenset()) == Verdict(True, "OK")
    assert decide_output(AI, ACTION, frozenset({"op-10"})) == Verdict(True, "OK")
    assert decide_output(AI, ACTION, frozenset({"op-1"})) == Verdict(False, "CHECK_REQUIRED")


def test_return_requires_current_version_and_fresh_evidence():
    human = apply_event(AI, HandoffEvent("t", "c", "take", "TAKEOVER", 0)).state
    returned = apply_event(human, HandoffEvent("t", "c", "back", "RETURN", 1)).state
    for other in (replace(ACTION, tenant_id="x"), replace(ACTION, case_id="x")):
        assert decide_output(human, other) == Verdict(False, "TENANT_MISMATCH")
    assert decide_output(human, ACTION) == Verdict(False, "HUMAN_HANDLING")
    assert decide_output(returned, ACTION) == Verdict(False, "STALE_VERSION")
    current = replace(ACTION, state_version=returned.version)
    assert decide_output(returned, current) == Verdict(False, "EVIDENCE_REQUIRED")
    assert decide_output(returned, current, frozenset({"op-1"})) == Verdict(False, "CHECK_REQUIRED")
    assert decide_output(returned, current, frozenset()).allowed


def test_reply_access_only_reads_state_for_plain_replies():
    reads = []

    def read_state(tenant, case):
        reads.append((tenant, case))
        return AI

    access = ReplyAccess(IdentityResolver(lambda *_: None, lambda *_: None), read_state)
    assert access.allows(REPLY)
    assert not access.allows(ACTION)
    for key in ("op-1", "", "  "):
        assert not access.allows(replace(REPLY, operation_key=key))
    assert reads == [("t", "c")]
