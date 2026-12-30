from dataclasses import replace

import pytest

from services.conversations.handoff import (
    AiOutput, ContextItem, HandoffEvent, HandoffState, apply_event, decide_output, resume_plan,
)
from services.conversations.identity_resolution import (
    CaseView, IdentityResolver, Message, Subject, VerifiedLink,
)
from tests.full_v1.conversations.test_identity_resolution import assert_identifier_fields, identifier_cases

AI = HandoffState("t", "c")
TAKE = HandoffEvent("t", "c", "e1", "TAKEOVER", 0)
BACK = HandoffEvent("t", "c", "e2", "RETURN", 1)
REPLY = AiOutput("t", "c", "REPLY", "turn", 0)
ACTION = AiOutput("t", "c", "ACTION", "turn", 0, "op-1")


def human():
    return apply_event(AI, TAKE).state


def test_takeover_blocks_old_and_new_turn_outputs():
    state = human()
    assert state.mode == "HUMAN"
    for output in (REPLY, ACTION, replace(REPLY, turn_id="new", state_version=1),
                   replace(ACTION, turn_id="new", state_version=1)):
        assert decide_output(state, output).reason == "HUMAN_HANDLING"
    assert decide_output(AI, REPLY).allowed and decide_output(AI, ACTION, frozenset()).allowed


def test_other_case_unaffected():
    other = HandoffState("t", "other")
    assert decide_output(other, AiOutput("t", "other", "REPLY", "turn", 0)).allowed
    assert decide_output(human(), replace(REPLY, case_id="other")).reason == "TENANT_MISMATCH"


def test_cross_tenant_outputs_rejected_in_both_modes():
    for state in (AI, human()):
        for output in (REPLY, ACTION):
            assert decide_output(state, replace(output, tenant_id="o")).reason == "TENANT_MISMATCH"
            assert decide_output(state, replace(output, tenant_id="o", case_id="x")).reason == "TENANT_MISMATCH"


def test_replay_does_not_transfer_twice():
    first = apply_event(AI, TAKE)
    assert first.outcome == "APPLIED" and first.state.version == 1
    assert apply_event(first.state, TAKE).outcome == "DUPLICATE"
    back = apply_event(first.state, BACK)
    assert back.outcome == "APPLIED" and back.state.mode == "AI"
    assert apply_event(back.state, BACK).state == back.state


def test_late_old_return_cannot_resume_ai():
    state = human()
    old_return = HandoffEvent("t", "c", "old", "RETURN", 0)
    result = apply_event(state, old_return)
    assert result.outcome == "STALE" and result.state.mode == "HUMAN"
    # 交還、再次接手後重播舊交還仍不能恢復
    again = apply_event(apply_event(state, BACK).state, HandoffEvent("t", "c", "e3", "TAKEOVER", 2)).state
    assert apply_event(again, BACK).outcome == "DUPLICATE" and again.mode == "HUMAN"
    assert apply_event(again, HandoffEvent("t", "c", "e4", "RETURN", 1)).outcome == "STALE"
    # 回放舊交還事件後，AI 回覆與操作仍持續拒絕
    replayed = apply_event(again, BACK).state
    assert replayed == again
    for output in (REPLY, ACTION, replace(REPLY, state_version=3), replace(ACTION, state_version=3)):
        assert decide_output(replayed, output).reason == "HUMAN_HANDLING"


def test_future_version_and_cross_tenant_events_rejected():
    assert apply_event(AI, HandoffEvent("t", "c", "x", "TAKEOVER", 5)).outcome == "REJECTED"
    assert apply_event(AI, HandoffEvent("other", "c", "x", "TAKEOVER", 0)).outcome == "REJECTED"
    assert apply_event(AI, HandoffEvent("t", "c", "x", "RETURN", 0)).outcome == "NO_CHANGE"


def test_pre_handoff_drafts_stay_blocked_after_return():
    returned = apply_event(human(), BACK).state
    assert decide_output(returned, REPLY).reason == "STALE_VERSION"
    assert decide_output(returned, ACTION).reason == "STALE_VERSION"
    assert decide_output(returned, replace(REPLY, state_version=2)).allowed


def test_unknown_sent_operation_requires_check_first():
    returned = apply_event(human(), BACK).state
    action = replace(ACTION, state_version=2)
    assert decide_output(returned, action, frozenset({"op-1"})).reason == "CHECK_REQUIRED"
    assert decide_output(returned, action, frozenset()).allowed


def test_resume_keeps_only_confirmed_visible_context():
    returned = apply_event(human(), BACK).state
    items = (
        ContextItem("o1", "ORDER", True), ContextItem("o2", "ORDER", True),
        ContextItem("o3", "ORDER", False), ContextItem("w1", "WORK", True),
        ContextItem("n1", "NOTE", True), ContextItem("n2", "NOTE", False),
    )
    view = CaseView("t", "c", "alice", ("o1", "o3"), ("w1",))
    plan = resume_plan(returned, items, frozenset({"op-1"}), lambda: view)
    assert [i.ref for i in plan.context] == ["o1", "w1", "n1"]
    assert plan.pending_checks == ("op-1",)
    assert resume_plan(human(), items, frozenset(), lambda: view) is None
    assert resume_plan(AI, items, frozenset(), lambda: view) is None
    assert resume_plan(returned, items, frozenset(), lambda: None) is None
    assert resume_plan(returned, items, frozenset(), lambda: replace(view, tenant_id="x")) is None


def test_dual_channel_visibility_rechecked_after_handback_and_tenant_split():
    web, partner = Subject("t", "web", "u"), Subject("t", "partner", "u")
    other = Subject("o", "partner", "u")
    view = CaseView("t", "c", "alice", ("o1",), ("w1",))
    oview = CaseView("o", "c", "alice", ("o1",), ("w1",))
    links = {web: VerifiedLink(web, "alice", "pw"), partner: VerifiedLink(partner, "alice", "pp"),
             other: VerifiedLink(other, "alice", "po")}
    views = {("t", "c", "alice"): view, ("o", "c", "alice"): oview}
    resolver = IdentityResolver(links.get, lambda *k: views.get(k))
    msg = Message(web, "m1", "conv", "Alice", "原訊息", "c")
    assert resolver.receive(msg).outcome == "CREATED"
    returned = apply_event(human(), BACK).state
    items = (ContextItem("o1", "ORDER", True), ContextItem("w1", "WORK", True))
    plan = lambda subject: resume_plan(returned, items, frozenset(), lambda: resolver.current_view(subject, "c"))
    assert plan(web).context == items
    assert plan(partner).context == items  # 拆分前可見
    # 異租戶有自己的 CaseView，但與 state 租戶不符，仍須拒絕
    assert resolver.current_view(other, "c") == oview
    assert plan(other) is None
    resolver.split(links[partner])
    assert plan(partner) is None
    assert plan(web) is not None
    # 原訊息於交還與拆分後仍保留
    assert resolver.history(web) == (msg,)


def test_interleaved_send_and_takeover():
    # 送出前人員先接手：阻止；接手事件晚於送出判定：以送出當下權威狀態為準，已送者走查核。
    sent_ok = decide_output(AI, ACTION, frozenset())
    assert sent_ok.allowed
    state = human()
    assert decide_output(state, ACTION).reason == "HUMAN_HANDLING"
    returned = apply_event(state, BACK).state
    assert decide_output(returned, replace(ACTION, state_version=2), frozenset({"op-1"})).reason == "CHECK_REQUIRED"


@identifier_cases
def test_handoff_identifiers(value, valid):
    assert_identifier_fields(AI, ("tenant_id", "case_id"), value, valid)
    assert_identifier_fields(TAKE, ("tenant_id", "case_id", "event_id"), value, valid)
    assert_identifier_fields(ACTION, ("tenant_id", "case_id", "turn_id"), value, valid)
    assert_identifier_fields(ContextItem("n", "NOTE", True), ("ref",), value, valid)

    ids = frozenset({"e1", value})
    if valid:
        assert replace(AI, applied_event_ids=ids).applied_event_ids == ids
    else:
        with pytest.raises(ValueError, match="^識別不可空白$"):
            replace(AI, applied_event_ids=ids)


@identifier_cases
def test_operation_key_depends_on_output_kind(value, valid):
    assert_identifier_fields(ACTION, ("operation_key",), value, valid)
    reply = replace(REPLY, operation_key=value)
    verdict = decide_output(AI, reply)
    assert verdict.allowed is (value is None)
    assert verdict.reason == ("OK" if value is None else "REPLY_HAS_OPERATION_KEY")


def test_action_requires_operation_key():
    with pytest.raises(ValueError, match="^識別不可空白$"):
        AiOutput("t", "c", "ACTION", "turn", 0)


def test_invalid_context_item_and_negative_versions_rejected():
    for args in (("", "NOTE", True), (" ", "ORDER", True), ("x", "BAD", True)):
        with pytest.raises(ValueError):
            ContextItem(*args)
    with pytest.raises(ValueError):
        HandoffEvent("t", "c", "e", "TAKEOVER", -1)
    with pytest.raises(ValueError):
        AiOutput("t", "c", "REPLY", "turn", -1)
