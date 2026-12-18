"""接手版本必須在進入轉移或輸出判定前通過型別驗證。"""
from decimal import Decimal

import pytest

from services.conversations.handoff import (
    AiOutput, HandoffEvent, HandoffState, apply_event, decide_output,
)


@pytest.mark.parametrize("version", [
    float("nan"), float("inf"), float("-inf"), True, False, 1.0, 0.0, 1.5,
    -1, Decimal("1"), "1", None,
])
@pytest.mark.parametrize("build", [
    pytest.param(lambda v: HandoffState("t", "c", "AI", v), id="state"),
    pytest.param(lambda v: HandoffEvent("t", "c", "r", "RETURN", v), id="return"),
    pytest.param(lambda v: HandoffEvent("t", "c", "h", "TAKEOVER", v), id="takeover"),
    pytest.param(lambda v: AiOutput("t", "c", "REPLY", "turn", v), id="reply"),
    pytest.param(lambda v: AiOutput("t", "c", "ACTION", "turn", v, "op"), id="action"),
])
def test_invalid_version_rejected_at_construction(build, version):
    with pytest.raises(ValueError):
        build(version)


@pytest.mark.parametrize("version", [0, 1, 2**63])
def test_integer_version_transfers_and_gates_output(version):
    human = HandoffState("t", "c", "HUMAN", version)
    event = HandoffEvent("t", "c", "r", "RETURN", version)
    result = apply_event(human, event)
    assert result.outcome == "APPLIED"
    assert result.state.mode == "AI" and result.state.version == version + 1
    assert apply_event(result.state, event).outcome == "DUPLICATE"
    assert decide_output(result.state, AiOutput("t", "c", "REPLY", "turn", version + 1)).allowed
    action = AiOutput("t", "c", "ACTION", "turn", version + 1, "op")
    assert decide_output(result.state, action, frozenset({"op"})).reason == "CHECK_REQUIRED"
