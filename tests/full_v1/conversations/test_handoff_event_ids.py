import pytest

from services.conversations.handoff import HandoffEvent, HandoffState, apply_event


@pytest.mark.parametrize("ids", [
    "event-123", "", b"event-123", ["event-123"], ("event-123",),
    {"event-123"}, {"event-123": True}, None,
])
def test_history_requires_frozenset(ids):
    with pytest.raises(ValueError):
        HandoffState("t", "c", "HUMAN", 1, ids)


@pytest.mark.parametrize("invalid", ["", " \t\n", None, 1, b"event-1"])
def test_history_rejects_invalid_member_among_valid_ids(invalid):
    with pytest.raises(ValueError):
        HandoffState("t", "c", applied_event_ids=frozenset({"event-123", invalid}))


def test_empty_history_accepts_first_takeover():
    initial = HandoffState("t", "c", applied_event_ids=frozenset())
    assert initial == HandoffState("t", "c")
    result = apply_event(initial, HandoffEvent("t", "c", "event-123", "TAKEOVER", 0))
    assert result.outcome == "APPLIED"
    assert result.state == HandoffState("t", "c", "HUMAN", 1, frozenset({"event-123"}))


def test_prefix_is_new_and_only_complete_ids_replay():
    original = HandoffState("t", "c", "HUMAN", 1, frozenset({"event-123"}))
    event = HandoffEvent("t", "c", "event-1", "RETURN", 1)
    result = apply_event(original, event)
    assert result.outcome == "APPLIED"
    assert result.state == HandoffState("t", "c", "AI", 2, frozenset({"event-123", "event-1"}))
    assert original.applied_event_ids == frozenset({"event-123"})

    for replay in (event, HandoffEvent("t", "c", "event-123", "TAKEOVER", 0)):
        duplicate = apply_event(result.state, replay)
        assert duplicate.outcome == "DUPLICATE"
        assert duplicate.state is result.state
