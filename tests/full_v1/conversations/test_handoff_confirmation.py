import pytest

from services.conversations.handoff import (
    AiOutput, ContextItem, HandoffEvent, HandoffState, apply_event, decide_output, resume_plan,
)
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink


@pytest.fixture
def returned():
    human = apply_event(HandoffState("t", "c"), HandoffEvent("t", "c", "take", "TAKEOVER", 0))
    return apply_event(human.state, HandoffEvent("t", "c", "back", "RETURN", 1)).state


@pytest.mark.parametrize("kind", ["NOTE", "ORDER", "WORK"])
@pytest.mark.parametrize("value", [
    "false", "true", "", 0, 1, -1, 0.0, 1.0, None, [], [1], {}, {"confirmed": True}, (), (False,), {1},
])
def test_reject_non_boolean_confirmation(kind, value):
    with pytest.raises(ValueError):
        ContextItem("ref", kind, value)


def test_resume_requires_confirmation_and_current_visibility(returned):
    view = CaseView("t", "c", "alice", ("o", "o2"), ("w", "w2"))
    confirmed = (ContextItem("n", "NOTE", True), ContextItem("o", "ORDER", True),
                 ContextItem("w", "WORK", True))
    items = confirmed + (
        ContextItem("n2", "NOTE", False), ContextItem("o2", "ORDER", False),
        ContextItem("w2", "WORK", False), ContextItem("w", "ORDER", True),
        ContextItem("o", "WORK", True),
    )
    assert resume_plan(returned, items, frozenset(), lambda: view).context == confirmed
    other_case = CaseView("t", "other", "alice", ("o",), ("w",))
    assert resume_plan(returned, items, frozenset(), lambda: other_case) is None


def test_split_revokes_even_confirmed_notes(returned):
    subject = Subject("t", "partner", "u")
    link = VerifiedLink(subject, "alice", "proof")
    view = CaseView("t", "c", "alice", ("o",), ("w",))
    resolver = IdentityResolver({subject: link}.get, lambda *key: view)
    items = (ContextItem("n", "NOTE", True), ContextItem("o", "ORDER", True),
             ContextItem("w", "WORK", True))

    def plan():
        return resume_plan(returned, items, frozenset(), lambda: resolver.current_view(subject, "c"))

    assert plan().context == items
    resolver.split(link)
    assert plan() is None


def test_empty_context_preserves_all_unknown_checks(returned):
    view = CaseView("t", "c", "alice", ("o",), ("w",))
    unknown = frozenset({"op-b", "op-a"})
    plan = resume_plan(returned, (ContextItem("o", "ORDER", False),), unknown, lambda: view)
    assert plan.context == ()
    assert plan.pending_checks == ("op-a", "op-b")
    for key in plan.pending_checks:
        action = AiOutput("t", "c", "ACTION", "turn", returned.version, key)
        assert decide_output(returned, action, unknown).reason == "CHECK_REQUIRED"
