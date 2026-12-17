from dataclasses import replace

import pytest

from services.conversations.handoff import (
    AiOutput, HandoffEvent, HandoffState, Verdict, apply_event, decide_output, resume_plan,
)
from services.conversations.identity_resolution import CaseView

AI = HandoffState("t", "c")
HUMAN = apply_event(AI, HandoffEvent("t", "c", "take", "TAKEOVER", 0)).state
RETURNED = apply_event(HUMAN, HandoffEvent("t", "c", "back", "RETURN", 1)).state
VIEW = CaseView("t", "c", "alice", (), ())
ACTION = AiOutput("t", "c", "ACTION", "turn", 0, "op-1")
REPLY = AiOutput("t", "c", "REPLY", "turn", 0)

INVALID = [
    "op-123", "", None, ["op-123"], ("op-123",), {"op-123"}, set(), {"op-123": True},
    frozenset({"op-123", ""}), frozenset({"op-123", " \t\n"}),
    frozenset({"op-123", 1}), frozenset({"op-1", None}),
]


@pytest.mark.parametrize("keys", INVALID)
@pytest.mark.parametrize("output", [ACTION, REPLY])
def test_output_rejects_invalid_unknown_operations(output, keys):
    with pytest.raises(ValueError):
        decide_output(AI, output, keys)


@pytest.mark.parametrize("keys", INVALID)
def test_resume_rejects_invalid_unknown_operations(keys):
    with pytest.raises(ValueError):
        resume_plan(RETURNED, (), keys, lambda: VIEW)


def test_only_exact_unknown_action_requires_check():
    assert decide_output(AI, ACTION) == decide_output(AI, ACTION, frozenset()) == Verdict(True, "OK")
    assert decide_output(AI, ACTION, frozenset({"op-123"})).allowed
    assert decide_output(AI, ACTION, frozenset({" op-1 "})).allowed
    assert decide_output(AI, ACTION, frozenset({"op-1"})) == Verdict(False, "CHECK_REQUIRED")
    assert decide_output(AI, REPLY, frozenset({"op-1"})).allowed


def test_resume_preserves_sorted_keys_for_recheck():
    assert resume_plan(RETURNED, (), frozenset(), lambda: VIEW).pending_checks == ()
    keys = frozenset({"op-123", "op-1", " op-1 "})
    plan = resume_plan(RETURNED, (), keys, lambda: VIEW)
    assert plan.pending_checks == (" op-1 ", "op-1", "op-123")
    for key in plan.pending_checks:
        action = replace(ACTION, operation_key=key, state_version=RETURNED.version)
        assert decide_output(RETURNED, action, keys) == Verdict(False, "CHECK_REQUIRED")


def test_prior_refusals_precede_unknown_operation_validation():
    invalid = "op-123"
    for other in (replace(ACTION, tenant_id="x"), replace(ACTION, case_id="x")):
        assert decide_output(HUMAN, other, invalid) == Verdict(False, "TENANT_MISMATCH")
    assert decide_output(HUMAN, ACTION, invalid) == Verdict(False, "HUMAN_HANDLING")
    assert decide_output(RETURNED, ACTION, invalid) == Verdict(False, "STALE_VERSION")
    for state in (AI, HUMAN):
        assert resume_plan(state, (), invalid, lambda: pytest.fail("不應查詢可見性")) is None
    for view in (None, replace(VIEW, tenant_id="x"), replace(VIEW, case_id="x")):
        assert resume_plan(RETURNED, (), invalid, lambda: view) is None
