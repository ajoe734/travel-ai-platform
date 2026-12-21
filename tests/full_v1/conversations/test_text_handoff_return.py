"""驗證文字渠道真人接手與交還後重讀同案並攔截接管前的 AI 舊稿。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any

import pytest

from connectors.errors import CapabilityUnavailableError
from connectors.messaging import (
    CAPABILITY_OUTBOUND,
    TextChannelAdapter,
    default_text_capabilities,
)
from connectors.types import SideEffect
from services.conversations.handoff import (
    AiOutput,
    HandoffEvent,
    HandoffState,
    Verdict,
    apply_event,
    decide_output,
)
from services.conversations.identity_resolution import (
    CaseView,
    IdentityResolver,
    Subject,
    VerifiedLink,
)
from services.conversations.outbound import ReplyAccess, prepare_reply
from services.conversations.text import (
    ReplyAuthorizationError,
    TextInboundResult,
    TextReplyResult,
    TextSessionRecipientDirectory,
    TextThreadBinding,
    ingest_text_inbound,
    prepare_text_ai_reply_event,
    record_text_human_reply_event,
)
from specs.full_v1.shared.thread_scope import check_lease
from specs.full_v1.shared.validation import validate
from tests.full_v1.conversations.test_text_mapping import (
    ACTOR_AI,
    ACTOR_HUMAN,
    CASE_ID,
    CORRELATION_ID,
    EXPIRES,
    LATER,
    NOW,
    OTHER_TENANT,
    TENANT,
    THREAD_ID,
    _adapter,
    _binding,
    _envelope,
    _granted_opt_in,
    _lease,
    _terms,
    uid,
)


@dataclass(frozen=True)
class _ReturnedScenario:
    adapter: TextChannelAdapter
    binding: TextThreadBinding
    subject: Subject
    resolver: IdentityResolver
    inbound: TextInboundResult
    initial_state: HandoffState
    pre_takeover_lease: dict[str, Any]
    pre_takeover_output: AiOutput
    pre_takeover_draft: str
    takeover_event: HandoffEvent
    takeover_state: HandoffState
    human_lease: dict[str, Any]
    human_reply: TextReplyResult
    return_event: HandoffEvent
    returned_state: HandoffState
    resume_pending_lease: dict[str, Any]
    resumed_lease: dict[str, Any]
    resumed_reply_kwargs: dict[str, Any]


def _scale_twd(currency: str, revision: str) -> int | None:
    return 0 if (currency, revision) == ("TWD", "twd-0") else None


def _build_returned_scenario(
    channel_type: str = "WEB",
    account_num: int = 202,
    conversation_num: int = 102,
    session_num: int = 302,
) -> _ReturnedScenario:
    adapter = _adapter(channel_type, account_num)
    binding = _binding(conversation_num=conversation_num, session_num=session_num)
    subject = Subject(TENANT, adapter.channel_scope_id, "user-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda value: link if value == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )

    # 1. 經正式文字入口建立同案對話
    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=_envelope(
            adapter,
            source_event_id=f"{channel_type.lower()}-handoff-return-1",
        ),
        binding=binding,
        event_id=uid(801),
        resolver=resolver,
        recipient_directory=recipients,
    )
    assert inbound.outcome == "CREATED"
    assert inbound.continuation == view
    assert inbound.thread["revision"] == 1
    assert len(inbound.thread["events"]) == 1
    assert inbound.thread["cases"] == [{"tenant_id": TENANT, "id": CASE_ID}]

    # 2. 接管前的 AI 狀態、有效租約與擬稿
    initial_state = HandoffState(TENANT, CASE_ID, "AI", 0)
    pre_takeover_lease = _lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI)
    check_lease(pre_takeover_lease, tenant_id=TENANT, now=NOW)
    pre_takeover_output = AiOutput(TENANT, CASE_ID, "REPLY", "turn-pre-takeover", 0)
    pre_takeover_draft = prepare_reply(
        subject=subject,
        output=pre_takeover_output,
        access=ReplyAccess(resolver, lambda *_: initial_state),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=_scale_twd,
        order_id="order-1",
    )
    assert pre_takeover_draft is not None and "TWD 2480" in pre_takeover_draft
    assert decide_output(initial_state, pre_takeover_output) == Verdict(True, "OK")

    # 預演接管前擬稿與租約在未接管前確可通過正式文字出口（不覆寫主線）
    inbound_snapshot = deepcopy(inbound.thread)
    preview = prepare_text_ai_reply_event(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(811),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        owner_lease=pre_takeover_lease,
        output=pre_takeover_output,
        subject=subject,
        access=ReplyAccess(resolver, lambda *_: initial_state),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=_scale_twd,
        occurred_at=NOW,
        received_at=NOW,
        order_id="order-1",
        draft=pre_takeover_draft,
        content_ref_id=uid(821),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="ORDER_TERMS"),
        now=NOW,
    )
    assert preview.event["event_type"] == "AI_RESPONSE"
    assert preview.rendered_text == pre_takeover_draft
    assert inbound.thread == inbound_snapshot
    assert inbound.thread["revision"] == 1

    # 3. TAKEOVER 並記錄真人回覆事件
    takeover_event = HandoffEvent(TENANT, CASE_ID, "handoff-takeover-1", "TAKEOVER", 0)
    takeover = apply_event(initial_state, takeover_event)
    assert takeover.outcome == "APPLIED"
    assert takeover.state.mode == "HUMAN"
    assert takeover.state.version == 1

    human_lease = _lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN)
    check_lease(human_lease, tenant_id=TENANT, now=LATER, previous=pre_takeover_lease)

    human_reply = record_text_human_reply_event(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(802),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=human_lease,
        owner_revision=takeover.state.version,
        text="已由客服確認訂單內容。",
        occurred_at=LATER,
        received_at=LATER,
        case_id=CASE_ID,
        content_ref_id=uid(822),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="CUSTOMER_REPLY"),
        now=LATER,
    )
    assert human_reply.event["event_type"] == "HUMAN_RESPONSE"
    assert human_reply.event["owner_epoch"] == 2
    assert human_reply.event["owner_revision"] == 1
    assert human_reply.thread["revision"] == 2
    assert len(human_reply.thread["events"]) == 2

    # 4. RETURN 並依契約推進租約世代 HUMAN_ACTIVE(2) -> AI_RESUME_PENDING(3) -> AI_ACTIVE(4)
    return_event = HandoffEvent(TENANT, CASE_ID, "handoff-return-1", "RETURN", 1)
    returned = apply_event(takeover.state, return_event)
    assert returned.outcome == "APPLIED"
    assert returned.state.mode == "AI"
    assert returned.state.version == 2

    resume_pending_lease = _lease("AI_RESUME_PENDING", epoch=3, owner_id=ACTOR_AI)
    check_lease(resume_pending_lease, tenant_id=TENANT, now=LATER, previous=human_lease)
    resumed_lease = _lease("AI_ACTIVE", epoch=4, owner_id=ACTOR_AI)
    check_lease(resumed_lease, tenant_id=TENANT, now=LATER, previous=resume_pending_lease)

    resumed_reply_kwargs: dict[str, Any] = dict(
        adapter=adapter,
        thread=human_reply.thread,
        session_id=binding.session_id,
        event_id=uid(803),
        causation_id=human_reply.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=4,
        owner_lease=resumed_lease,
        output=AiOutput(TENANT, CASE_ID, "REPLY", "turn-post-return", returned.state.version),
        subject=subject,
        access=ReplyAccess(resolver, lambda *_: returned.state),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=_scale_twd,
        occurred_at=LATER,
        received_at=LATER,
        order_id="order-1",
        draft=pre_takeover_draft,
        content_ref_id=uid(823),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="ORDER_TERMS"),
        now=LATER,
    )

    return _ReturnedScenario(
        adapter=adapter,
        binding=binding,
        subject=subject,
        resolver=resolver,
        inbound=inbound,
        initial_state=initial_state,
        pre_takeover_lease=pre_takeover_lease,
        pre_takeover_output=pre_takeover_output,
        pre_takeover_draft=pre_takeover_draft,
        takeover_event=takeover_event,
        takeover_state=takeover.state,
        human_lease=human_lease,
        human_reply=human_reply,
        return_event=return_event,
        returned_state=returned.state,
        resume_pending_lease=resume_pending_lease,
        resumed_lease=resumed_lease,
        resumed_reply_kwargs=resumed_reply_kwargs,
    )


def _assert_single_resumed_ai_append(
    resumed: TextReplyResult,
    *,
    thread_before: dict[str, Any],
    human_event_id: str,
    expected_revision: int = 3,
    expected_owner_revision: int = 2,
    expected_owner_epoch: int = 4,
) -> None:
    assert resumed.event["event_type"] == "AI_RESPONSE"
    assert resumed.thread["revision"] == expected_revision
    assert len(resumed.thread["events"]) == expected_revision
    assert resumed.thread["events"][:2] == thread_before["events"]
    assert resumed.thread["cases"] == [{"tenant_id": TENANT, "id": CASE_ID}]
    assert resumed.event["case"] == {"tenant_id": TENANT, "id": CASE_ID}
    assert resumed.event["owner_revision"] == expected_owner_revision
    assert resumed.event["actor"]["on_behalf_of_case_owner_revision"] == expected_owner_revision
    assert resumed.event["owner_epoch"] == expected_owner_epoch
    assert resumed.event["causation_id"] == human_event_id
    assert resumed.thread["thread"] == {"tenant_id": TENANT, "id": THREAD_ID}
    validate(
        resumed.thread,
        tenant_id=TENANT,
        environment="MOCK",
        previous_thread=thread_before,
    )


_CHANNEL_CASES = [
    ("LINE", 201, 101, 301),
    ("WEB", 202, 102, 302),
    ("EMAIL", 203, 103, 303),
]


@pytest.mark.parametrize(
    "channel_type,account_num,conversation_num,session_num",
    _CHANNEL_CASES,
)
def test_return_rejects_stale_draft_version_only_and_succeeds_with_latest_version(
    channel_type: str,
    account_num: int,
    conversation_num: int,
    session_num: int,
):
    scenario = _build_returned_scenario(channel_type, account_num, conversation_num, session_num)
    thread_before = deepcopy(scenario.human_reply.thread)

    assert scenario.returned_state.mode == "AI"
    assert scenario.returned_state.version == 2

    # 固定 turn_id 與其餘全部參數，僅替換 output.state_version（0、1）以隔離版本拒絕原因
    base_output = scenario.resumed_reply_kwargs["output"]
    assert base_output.state_version == 2
    assert decide_output(scenario.returned_state, base_output) == Verdict(True, "OK")

    for stale_version in (scenario.initial_state.version, scenario.takeover_state.version):
        stale_output = replace(base_output, state_version=stale_version)
        assert stale_output.turn_id == base_output.turn_id
        assert decide_output(scenario.returned_state, stale_output) == Verdict(
            False, "STALE_VERSION"
        )
        with pytest.raises(
            ReplyAuthorizationError, match="reply denied by handoff or identity authorization"
        ):
            prepare_text_ai_reply_event(**dict(scenario.resumed_reply_kwargs, output=stale_output))
        assert scenario.human_reply.thread == thread_before
        assert scenario.human_reply.thread["revision"] == 2
        assert len(scenario.human_reply.thread["events"]) == 2

    # 對照組：同一 turn_id、完全不變參數，僅使用最新版本 output (state_version=2)
    resumed = prepare_text_ai_reply_event(**scenario.resumed_reply_kwargs)
    _assert_single_resumed_ai_append(
        resumed,
        thread_before=thread_before,
        human_event_id=scenario.human_reply.event["event_id"],
    )
    assert scenario.human_reply.thread == thread_before


@pytest.mark.parametrize(
    "channel_type,account_num,conversation_num,session_num",
    _CHANNEL_CASES,
)
def test_return_rejects_pre_takeover_draft_and_succeeds_with_latest_version(
    channel_type: str,
    account_num: int,
    conversation_num: int,
    session_num: int,
):
    scenario = _build_returned_scenario(channel_type, account_num, conversation_num, session_num)
    thread_before = deepcopy(scenario.human_reply.thread)

    assert scenario.returned_state.mode == "AI"
    assert scenario.returned_state.version == 2
    assert decide_output(scenario.returned_state, scenario.pre_takeover_output) == Verdict(
        False, "STALE_VERSION"
    )

    # 保留真實接管前擬稿 (turn-pre-takeover, version=0) 與接管中擬稿 (turn-during-takeover, version=1) 案例
    stale_outputs = (
        scenario.pre_takeover_output,
        AiOutput(TENANT, CASE_ID, "REPLY", "turn-during-takeover", scenario.takeover_state.version),
    )
    for stale_output in stale_outputs:
        with pytest.raises(
            ReplyAuthorizationError, match="reply denied by handoff or identity authorization"
        ):
            prepare_text_ai_reply_event(**dict(scenario.resumed_reply_kwargs, output=stale_output))
        assert scenario.human_reply.thread == thread_before
        assert scenario.human_reply.thread["revision"] == 2
        assert len(scenario.human_reply.thread["events"]) == 2

    # 對照組：完全不變，使用最新版本 output (state_version=2)
    resumed = prepare_text_ai_reply_event(**scenario.resumed_reply_kwargs)
    _assert_single_resumed_ai_append(
        resumed,
        thread_before=thread_before,
        human_event_id=scenario.human_reply.event["event_id"],
    )
    assert scenario.human_reply.thread == thread_before


def test_return_rejects_stale_lease_or_epoch_only_and_succeeds_with_valid_lease():
    scenario = _build_returned_scenario()
    thread_before = deepcopy(scenario.human_reply.thread)

    assert scenario.returned_state.mode == "AI"
    assert scenario.resumed_reply_kwargs["output"].state_version == 2

    expired_resumed_lease = dict(scenario.resumed_lease, expires_at=LATER)
    assert EXPIRES > LATER

    rejected_overrides: tuple[tuple[dict[str, Any], str], ...] = (
        ({"owner_lease": scenario.pre_takeover_lease}, "does not grant AI_ACTIVE"),
        ({"owner_lease": scenario.human_lease}, "does not grant AI_ACTIVE"),
        ({"owner_lease": scenario.resume_pending_lease}, "does not grant AI_ACTIVE"),
        ({"owner_lease": expired_resumed_lease}, "expired"),
        ({"owner_epoch": 1}, "epoch 1"),
        (
            {"owner_lease": scenario.resume_pending_lease, "owner_epoch": 3},
            "does not grant AI_ACTIVE",
        ),
    )
    for override, pattern in rejected_overrides:
        with pytest.raises(ReplyAuthorizationError, match=pattern):
            prepare_text_ai_reply_event(**dict(scenario.resumed_reply_kwargs, **override))
        assert scenario.human_reply.thread == thread_before
        assert scenario.human_reply.thread["revision"] == 2
        assert len(scenario.human_reply.thread["events"]) == 2

    # 對照組：使用最新有效租約 (epoch 4) 與最新主線版本成功追加單筆 AI 回覆
    resumed = prepare_text_ai_reply_event(**scenario.resumed_reply_kwargs)
    _assert_single_resumed_ai_append(
        resumed,
        thread_before=thread_before,
        human_event_id=scenario.human_reply.event["event_id"],
    )
    assert scenario.human_reply.thread == thread_before


def test_return_replay_is_idempotent_without_advancing_version_or_events():
    scenario = _build_returned_scenario()
    thread_before_ai = deepcopy(scenario.human_reply.thread)

    resumed = prepare_text_ai_reply_event(**scenario.resumed_reply_kwargs)
    _assert_single_resumed_ai_append(
        resumed,
        thread_before=thread_before_ai,
        human_event_id=scenario.human_reply.event["event_id"],
    )

    state_after_return = scenario.returned_state
    thread_after_ai = deepcopy(resumed.thread)

    dup_return = apply_event(state_after_return, scenario.return_event)
    assert dup_return.outcome == "DUPLICATE"
    assert dup_return.state == state_after_return
    assert dup_return.state.version == 2

    stale_return = apply_event(
        state_after_return,
        HandoffEvent(TENANT, CASE_ID, "handoff-return-stale", "RETURN", 1),
    )
    assert stale_return.outcome == "STALE"
    assert stale_return.state == state_after_return

    redundant_return = apply_event(
        state_after_return,
        HandoffEvent(TENANT, CASE_ID, "handoff-return-redundant", "RETURN", 2),
    )
    assert redundant_return.outcome == "NO_CHANGE"
    assert redundant_return.state == state_after_return

    dup_takeover = apply_event(state_after_return, scenario.takeover_event)
    assert dup_takeover.outcome == "DUPLICATE"
    assert dup_takeover.state == state_after_return

    stale_takeover = apply_event(
        state_after_return,
        HandoffEvent(TENANT, CASE_ID, "handoff-takeover-stale", "TAKEOVER", 0),
    )
    assert stale_takeover.outcome == "STALE"
    assert stale_takeover.state == state_after_return

    # 交還重播後仍拒絕接管前的 AI 舊稿，主線與事件數維持不變
    with pytest.raises(
        ReplyAuthorizationError, match="reply denied by handoff or identity authorization"
    ):
        prepare_text_ai_reply_event(
            **dict(
                scenario.resumed_reply_kwargs,
                thread=resumed.thread,
                event_id=uid(804),
                output=scenario.pre_takeover_output,
                access=ReplyAccess(scenario.resolver, lambda *_: dup_return.state),
            )
        )
    assert resumed.thread == thread_after_ai
    assert resumed.thread["revision"] == 3
    assert len(resumed.thread["events"]) == 3
    assert [e["event_type"] for e in resumed.thread["events"]] == [
        "INBOUND_MESSAGE",
        "HUMAN_RESPONSE",
        "AI_RESPONSE",
    ]
    assert resumed.thread["cases"] == [{"tenant_id": TENANT, "id": CASE_ID}]


def test_takeover_blocks_pre_takeover_ai_and_cross_tenant_return_before_return():
    scenario = _build_returned_scenario()
    inbound_before = deepcopy(scenario.inbound.thread)

    assert scenario.takeover_state.mode == "HUMAN"
    assert scenario.takeover_state.version == 1

    with pytest.raises(
        ReplyAuthorizationError, match="reply denied by handoff or identity authorization"
    ):
        prepare_text_ai_reply_event(
            **dict(
                scenario.resumed_reply_kwargs,
                thread=scenario.inbound.thread,
                event_id=uid(805),
                causation_id=scenario.inbound.event["event_id"],
                owner_epoch=1,
                owner_lease=scenario.pre_takeover_lease,
                output=scenario.pre_takeover_output,
                access=ReplyAccess(scenario.resolver, lambda *_: scenario.takeover_state),
            )
        )
    assert scenario.inbound.thread == inbound_before
    assert scenario.inbound.thread["revision"] == 1
    assert len(scenario.inbound.thread["events"]) == 1

    cross_tenant_return = apply_event(
        scenario.takeover_state,
        HandoffEvent(OTHER_TENANT, CASE_ID, "x-tenant-return", "RETURN", 1),
    )
    assert cross_tenant_return.outcome == "REJECTED"
    assert cross_tenant_return.state == scenario.takeover_state
    assert cross_tenant_return.state.mode == "HUMAN"
    assert cross_tenant_return.state.version == 1


def test_return_still_enforces_pr373_outbound_write_capability_contract():
    scenario = _build_returned_scenario()
    thread_before = deepcopy(scenario.human_reply.thread)

    caps = dict(default_text_capabilities("WEB"))
    caps[CAPABILITY_OUTBOUND] = replace(
        caps[CAPABILITY_OUTBOUND],
        side_effect=SideEffect.READ,
    )
    read_only_outbound_adapter = TextChannelAdapter(
        tenant_id=TENANT,
        account_id=uid(202),
        environment="MOCK",
        channel_type="WEB",
        producer="web-adapter",
        capabilities=caps,
    )

    with pytest.raises(CapabilityUnavailableError) as exc_info:
        prepare_text_ai_reply_event(
            **dict(scenario.resumed_reply_kwargs, adapter=read_only_outbound_adapter)
        )
    assert exc_info.value.capability_key == CAPABILITY_OUTBOUND
    assert scenario.human_reply.thread == thread_before
    assert scenario.human_reply.thread["revision"] == 2
    assert len(scenario.human_reply.thread["events"]) == 2
