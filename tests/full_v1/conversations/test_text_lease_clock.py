"""文字回覆一律以服務端可信時鐘核驗 OwnerLease。"""
from copy import deepcopy
from hashlib import sha256

import pytest

from connectors.messaging import EnvelopeValidationError
from services.conversations.handoff import AiOutput, HandoffState
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink
from services.conversations.outbound import ReplyAccess
from services.conversations.text import (
    ReplyAuthorizationError,
    TextSessionRecipientDirectory,
    ingest_text_inbound,
    prepare_text_ai_reply_event,
    record_text_human_reply_event,
)
from tests.full_v1.conversations.test_text_mapping import (
    ACTOR_AI,
    ACTOR_HUMAN,
    CASE_ID,
    CORRELATION_ID,
    EXPIRES,
    LATER,
    NOW,
    TENANT,
    _adapter,
    _binding,
    _envelope,
    _granted_opt_in,
    _lease,
    _terms,
    uid,
)


def _reply_bases():
    adapter = _adapter("WEB", 202)
    binding = _binding(conversation_num=102, session_num=302)
    subject = Subject(TENANT, adapter.channel_scope_id, "user-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda value: link if value == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=_envelope(adapter, source_event_id="lease-clock-inbound"),
        binding=binding,
        event_id=uid(901),
        resolver=resolver,
        recipient_directory=recipients,
    )
    ai = dict(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(902),
        causation_id=uid(901),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
        output=AiOutput(TENANT, CASE_ID, "REPLY", "lease-clock-turn", 0),
        subject=subject,
        access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=lambda currency, revision: 0 if (currency, revision) == ("TWD", "twd-0") else None,
        occurred_at=NOW,
        received_at=NOW,
        order_id="order-1",
        content_ref_id=uid(903),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="ORDER_TERMS"),
    )
    human = dict(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(904),
        causation_id=uid(901),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
        owner_revision=1,
        text="由客服處理。",
        occurred_at=NOW,
        received_at=NOW,
        case_id=CASE_ID,
        content_ref_id=uid(905),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="CUSTOMER_REPLY"),
    )
    return ai, human


def _case_kwargs(ai, human, entry, visibility):
    if entry == "ai":
        return ai
    extra = {"visibility": visibility}
    if visibility == "internal":
        extra["recipient_resolver"] = None
        extra["channel_opt_in"] = None
    return dict(human, **extra)


@pytest.mark.parametrize("entry,visibility", [("ai", None), ("human", "traveler_visible"), ("human", "internal")])
def test_delayed_reply_needs_trusted_clock_and_never_uses_old_received_at(entry, visibility):
    ai, human = _reply_bases()
    kwargs = _case_kwargs(ai, human, entry, visibility)
    append = prepare_text_ai_reply_event if entry == "ai" else record_text_human_reply_event
    original_thread = deepcopy(kwargs["thread"])

    # The event was received before expiry, but a missing current server clock
    # must not silently authorize it with received_at.
    with pytest.raises(TypeError, match="now"):
        append(**kwargs)
    assert kwargs["thread"] == original_thread

    with pytest.raises(EnvelopeValidationError, match="now"):
        append(**dict(kwargs, now=None))
    assert kwargs["thread"] == original_thread

    # The trusted processing clock at the expiry boundary rejects the same old
    # queue item before candidate event construction.
    with pytest.raises(ReplyAuthorizationError, match="expired"):
        append(**dict(kwargs, now=EXPIRES))
    assert kwargs["thread"] == original_thread

    # A clock after expiry must reject the same queued event as well; this is
    # distinct from the exact-expiry boundary above.
    with pytest.raises(ReplyAuthorizationError, match="expired"):
        append(**dict(kwargs, now="2026-12-21T12:00:01Z"))
    assert kwargs["thread"] == original_thread

    accepted = append(**dict(kwargs, now=LATER))
    assert accepted.thread["revision"] == original_thread["revision"] + 1
    assert len(accepted.thread["events"]) == len(original_thread["events"]) + 1
    assert "operations" not in accepted.thread
    assert accepted.thread["events"][:-1] == original_thread["events"]
    assert accepted.thread["events"][-1] == accepted.event
    assert accepted.event["event_type"] == ("AI_RESPONSE" if entry == "ai" else "HUMAN_RESPONSE")
    assert accepted.event["owner_revision"] == (ai["output"].state_version if entry == "ai" else human["owner_revision"])
    assert accepted.event["sequence"] == accepted.event["aggregate_version"] == 2
    assert accepted.event["channel_sequence"] == 2
    assert accepted.event["causation_id"] == kwargs["causation_id"]
    assert accepted.event["correlation_id"] == CORRELATION_ID
    assert accepted.event["content_hash"] == sha256(accepted.rendered_text.encode("utf-8")).hexdigest()
    assert accepted.event["actor"] == {
        "actor_kind": "AI_AGENT" if entry == "ai" else "EMPLOYEE",
        "actor_id": kwargs["actor_id"],
        "on_behalf_of_case_owner_revision": accepted.event["owner_revision"],
    }
    assert accepted.event["owner_epoch"] == kwargs["owner_epoch"]
    assert accepted.event["received_at"] == NOW
    assert accepted.event["visibility"] == ("traveler_visible" if entry == "ai" else visibility)
    assert kwargs["thread"] == original_thread

    # 原鍵重播不可追加第二則。修改呼叫端拿到的事件也不能改寫主線或原始收件。
    before = deepcopy(accepted.thread)
    with pytest.raises(ValueError, match="event_id"):
        append(**dict(kwargs, thread=accepted.thread, now=LATER))
    accepted.event["actor"]["actor_id"] = uid(999)
    assert accepted.thread == before
    accepted.thread["events"][0]["actor"]["actor_id"] = uid(998)
    assert kwargs["thread"] == original_thread


@pytest.mark.parametrize("entry,visibility", [("ai", None), ("human", "traveler_visible"), ("human", "internal")])
def test_trusted_clock_preserves_owner_and_epoch_checks(entry, visibility):
    ai, human = _reply_bases()
    kwargs = _case_kwargs(ai, human, entry, visibility)
    append = prepare_text_ai_reply_event if entry == "ai" else record_text_human_reply_event
    original_thread = deepcopy(kwargs["thread"])
    bad_owner = deepcopy(kwargs["owner_lease"])
    bad_owner["owner"] = {"tenant_id": TENANT, "id": uid(999)}

    with pytest.raises(ReplyAuthorizationError, match="does not grant"):
        append(**dict(kwargs, owner_lease=bad_owner, now=LATER))
    with pytest.raises(ReplyAuthorizationError, match="epoch 99"):
        append(**dict(kwargs, owner_epoch=99, now=LATER))
    # Stale older epoch against a newer lease epoch must also be rejected.
    newer_lease = deepcopy(kwargs["owner_lease"])
    newer_lease["owner_epoch"] = kwargs["owner_epoch"] + 1
    with pytest.raises(ReplyAuthorizationError, match=f"epoch {kwargs['owner_epoch']}"):
        append(**dict(kwargs, owner_lease=newer_lease, now=LATER))
    assert kwargs["thread"] == original_thread


def test_reply_projection_keeps_role_and_channel_sequence_across_handoff():
    ai, human = _reply_bases()
    original = deepcopy(ai["thread"])
    first = prepare_text_ai_reply_event(**ai, now=LATER, channel_sequence=7)
    assert first.event["sequence"] == 2 and first.event["channel_sequence"] == 7
    current = deepcopy(first.thread)
    human = dict(human, thread=first.thread, now=LATER)
    # 即使 actor 與 epoch 都相符，另一角色的租約仍然無效。
    with pytest.raises(ReplyAuthorizationError, match="HUMAN_ACTIVE"):
        record_text_human_reply_event(**dict(human, owner_lease=_lease("AI_ACTIVE", 2, ACTOR_HUMAN)))
    with pytest.raises(ReplyAuthorizationError, match="AI_ACTIVE"):
        prepare_text_ai_reply_event(**dict(ai, owner_lease=_lease("HUMAN_ACTIVE", 1, ACTOR_AI)), now=LATER)
    with pytest.raises(ValueError, match="channel_sequence"):
        record_text_human_reply_event(**human, channel_sequence=7)
    with pytest.raises(ValueError, match="event_id"):
        record_text_human_reply_event(**dict(human, event_id=first.event["event_id"]))
    second = record_text_human_reply_event(**human)
    assert second.event["sequence"] == second.event["aggregate_version"] == 3
    assert second.event["channel_sequence"] == 8
    assert second.thread["events"] == [*original["events"], first.event, second.event]
    assert first.thread == current and ai["thread"] == original


def test_ai_reply_requires_agent_context_and_keeps_proposal_snapshot_isolated():
    from tests.full_v1.conversations.test_text_proposal_binding import _reply_and_scope

    reply, trusted = _reply_and_scope()
    original, snapshot = deepcopy(reply["thread"]), deepcopy(trusted)
    with pytest.raises(ReplyAuthorizationError, match="agent_context"):
        prepare_text_ai_reply_event(**reply, **dict(trusted, agent_context=None))
    accepted = prepare_text_ai_reply_event(**reply, **trusted)
    accepted.event["proposal"]["id"] = uid(999)
    assert accepted.thread["events"][-1]["proposal"] == snapshot["proposal"]["proposal"]
    assert trusted == snapshot and reply["thread"] == original
