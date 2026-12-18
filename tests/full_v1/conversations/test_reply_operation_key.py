"""比較同一份合成擬稿在直接判定、存取檢查及文字產生入口的結果。"""
from dataclasses import replace

import pytest

from services.conversations.handoff import (
    AiOutput, HandoffEvent, HandoffState, Verdict, apply_event, decide_output,
)
from services.conversations.identity_resolution import IdentityResolver, Subject
from services.conversations.outbound import ReplyAccess, prepare_reply

AI = HandoffState("t", "c")
HUMAN = apply_event(AI, HandoffEvent("t", "c", "take", "TAKEOVER", 0)).state
RETURNED = apply_event(HUMAN, HandoffEvent("t", "c", "back", "RETURN", 1)).state


def forbidden(*args):
    pytest.fail("客訴文字不應讀取身分或訂單資料")


@pytest.mark.parametrize("state", [AI, RETURNED], ids=["initial", "returned"])
@pytest.mark.parametrize("key", ["op-1", "", "  ", None])
def test_reply_entries_agree(state, key):
    output = AiOutput("t", "c", "REPLY", "turn", state.version, key)
    reads = []

    def read_state(tenant, case):
        reads.append((tenant, case))
        return state

    access = ReplyAccess(IdentityResolver(forbidden, forbidden), read_state)
    direct = decide_output(state, output)
    explicit = decide_output(state, output, frozenset())
    allowed = access.allows(output)
    text = prepare_reply(
        subject=Subject("t", "web", "guest"), output=output, access=access,
        locale="zh-TW", purpose="COMPLAINT", read_terms=forbidden, scale_for=forbidden,
    )
    if key is None:
        assert direct == explicit == Verdict(True, "OK")
        assert allowed and "沒有訂單號" in text
    else:
        assert not allowed and text is None and not reads
        assert direct == explicit == Verdict(False, "REPLY_HAS_OPERATION_KEY")
        assert decide_output(state, output, frozenset({"op-1"})) == direct


def test_keyed_reply_preserves_prior_denials():
    output = AiOutput("t", "c", "REPLY", "turn", 0, "op-1")
    for other in (replace(output, tenant_id="x"), replace(output, case_id="x")):
        assert decide_output(HUMAN, other) == Verdict(False, "TENANT_MISMATCH")
    assert decide_output(HUMAN, output) == Verdict(False, "HUMAN_HANDLING")
    assert decide_output(RETURNED, output) == Verdict(False, "STALE_VERSION")
