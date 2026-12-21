"""文字 AI 回覆只能引用服務端核對過的當前 Proposal。"""
from copy import deepcopy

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
)
from tests.full_v1.contracts.test_thread_scope import BASE, BINDING, LEASE, LINK, PROPOSAL, ref
from tests.full_v1.conversations.test_text_mapping import (
    ACTOR_AI, CASE_ID, CORRELATION_ID, EXPIRES, LATER, NOW, TENANT, THREAD_ID,
    _adapter, _binding, _envelope, _granted_opt_in, _lease, _terms, uid,
)


def _reply_and_scope():
    adapter = _adapter("WEB", 202)
    binding = _binding(conversation_num=102, session_num=302)
    subject = Subject(TENANT, adapter.channel_scope_id, uid(700))
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda value: link if value == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=_envelope(adapter, external_actor_ref=uid(700)),
        binding=binding,
        event_id=uid(701),
        resolver=resolver,
        recipient_directory=recipients,
    )
    output = AiOutput(TENANT, CASE_ID, "REPLY", "proposal-turn", 0)
    reply = dict(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(702),
        causation_id=uid(701),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
        output=output,
        subject=subject,
        access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=lambda currency, revision: 0 if (currency, revision) == ("TWD", "twd-0") else None,
        occurred_at=LATER,
        received_at=LATER,
        order_id="order-1",
        content_ref_id=uid(703),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(adapter, external_actor_ref=uid(700), purpose="ORDER_TERMS"),
        now=LATER,
    )
    proposal_binding = dict(
        deepcopy(BINDING),
        thread=ref(10),
        thread_revision=inbound.thread["revision"],
        session=ref(302),
        conversation=ref(102),
        channel_identity=ref(704),
        subject=ref(700),
        identity_grant=ref(705),
        case=ref(20),
        owner=ref(31),
        owner_epoch=1,
        owner_revision=0,
    )
    proposal = dict(deepcopy(PROPOSAL), binding=proposal_binding, expires_at=EXPIRES)
    context = dict(BASE, binding=proposal_binding, latest_events=[], evidence_links=[], receipts=[],
                   open_proposals=[proposal["proposal"]])
    identity = dict(deepcopy(LINK["identity"]), conversation=ref(102), subject=ref(700), channel_identity=ref(704))
    challenge = dict(deepcopy(LINK["challenge"]), conversation=ref(102), subject=ref(700), channel_identity=ref(704), expires_at=EXPIRES)
    identity_link = dict(deepcopy(LINK), identity=identity, challenge=challenge,
                         identity_grant=ref(705), case=ref(20), expires_at=EXPIRES)
    return reply, dict(proposal=proposal, current_proposal=deepcopy(proposal),
                       agent_context=context, identity_link=identity_link)


def test_proposal_reply_requires_current_snapshot_instead_of_bare_parameters():
    """修正前最小重現：裸 id/revision 可直接追加，且忽略已改期的可信快照。"""
    reply, trusted = _reply_and_scope()
    with pytest.raises(TypeError, match="proposal_id"):
        prepare_text_ai_reply_event(**dict(reply, proposal_id=trusted["proposal"]["proposal"]["id"], proposal_revision=2))


@pytest.mark.parametrize("change", [
    {"demand_revision": 2}, {"thread": ref(99)}, {"case": ref(99)}, {"owner_epoch": 2},
    {"owner_revision": 1},
])
def test_proposal_reply_rejects_changed_authoritative_binding(change):
    reply, trusted = _reply_and_scope()
    trusted["agent_context"] = dict(trusted["agent_context"], binding=dict(trusted["agent_context"]["binding"], **change))
    with pytest.raises((ValueError, ReplyAuthorizationError)):
        prepare_text_ai_reply_event(**dict(reply, **trusted))


def test_proposal_reply_rejects_expired_revoked_or_missing_snapshot_without_event():
    reply, trusted = _reply_and_scope()
    for update in (
        {"proposal": dict(trusted["proposal"], expires_at=LATER)},
        {"identity_link": dict(trusted["identity_link"], revoked_at=NOW)},
        {"current_proposal": None},
    ):
        original_thread = deepcopy(reply["thread"])
        with pytest.raises((ValueError, ReplyAuthorizationError)):
            prepare_text_ai_reply_event(**{**reply, **trusted, **update})
        assert reply["thread"] == original_thread


def test_proposal_reply_rejects_same_expired_snapshots_at_trusted_clock_boundary_without_event():
    reply, trusted = _reply_and_scope()
    expired = dict(trusted["proposal"], expires_at=LATER)
    trusted.update(proposal=expired, current_proposal=deepcopy(expired))
    original_thread = deepcopy(reply["thread"])

    assert trusted["proposal"] == trusted["current_proposal"]
    with pytest.raises((ValueError, ReplyAuthorizationError)):
        prepare_text_ai_reply_event(**dict(reply, **trusted, now=LATER))
    assert reply["thread"] == original_thread


def test_proposal_reply_rejects_missing_clock_despite_old_received_at_without_event():
    reply, trusted = _reply_and_scope()
    expired = dict(trusted["proposal"], expires_at=LATER)
    trusted.update(proposal=expired, current_proposal=deepcopy(expired))
    old_reply = dict(reply, occurred_at=NOW, received_at=NOW)
    old_reply.pop("now")
    original_thread = deepcopy(old_reply["thread"])

    assert trusted["proposal"] == trusted["current_proposal"]
    with pytest.raises(TypeError, match="now"):
        prepare_text_ai_reply_event(**dict(old_reply, **trusted))
    assert old_reply["thread"] == original_thread
    with pytest.raises(EnvelopeValidationError, match="now"):
        prepare_text_ai_reply_event(**dict(old_reply, **trusted, now=None))
    assert old_reply["thread"] == original_thread


def test_current_proposal_is_preserved_and_plain_reply_needs_no_snapshot():
    reply, trusted = _reply_and_scope()
    result = prepare_text_ai_reply_event(**dict(reply, **trusted))
    assert result.event["proposal"] == trusted["proposal"]["proposal"]
    assert result.event["proposal_revision"] == trusted["proposal"]["proposal_revision"]
    plain = prepare_text_ai_reply_event(**reply)
    assert "proposal" not in plain.event
