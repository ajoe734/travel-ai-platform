"""READ 重播必須重驗完整回執繫結，不可只信任顯示用 evidence。"""
from __future__ import annotations

from copy import deepcopy
from uuid import UUID

import pytest

from connectors.errors import CapabilityUnavailableError
from connectors.messaging import (
    ChannelOptIn,
    EnvelopeValidationError,
    ReplayConflictError,
    ScopeMismatchError,
    TextChannelAdapter,
    VerifiedDeliveryReceiptEnvelope,
    VerifiedInboundTextEnvelope,
    default_text_capabilities,
)
from connectors.types import AuthorizationState
from services.conversations.identity_resolution import Subject
from services.conversations.text import (
    TextSessionRecipientDirectory,
    TextThreadBinding,
    apply_text_delivery_receipt,
    ingest_text_inbound,
    record_text_human_reply_event,
)
from specs.full_v1.shared.validation import validate


def uid(number: int) -> str:
    return str(UUID(int=number))


TENANT, THREAD, CASE = uid(1), uid(10), uid(20)
CUSTOMER, HUMAN, CHANNEL, CORRELATION = uid(30), uid(32), uid(33), uid(40)
INBOUND, REPLY = uid(401), uid(402)
NOW, LATER, READ_AT = "2026-12-21T10:00:00Z", "2026-12-21T10:02:00Z", "2026-12-21T10:03:00Z"


def adapter(*, authorization_state: AuthorizationState = AuthorizationState.ACTIVE) -> TextChannelAdapter:
    return TextChannelAdapter(
        tenant_id=TENANT,
        account_id=uid(202),
        environment="MOCK",
        channel_type="WEB",
        producer="web-adapter",
        capabilities=default_text_capabilities("WEB", authorization_state=authorization_state),
    )


def lease() -> dict:
    return {
        "schema_version": "1.1", "tenant_id": TENANT,
        "thread": {"tenant_id": TENANT, "id": THREAD},
        "owner": {"tenant_id": TENANT, "id": HUMAN}, "owner_epoch": 1,
        "expires_at": "2026-12-21T12:00:00Z", "state": "HUMAN_ACTIVE",
        "handoff_attempt": {"tenant_id": TENANT, "id": uid(801)},
        "accepted_evidence": {"tenant_id": TENANT, "id": uid(802)},
        "connected_evidence": {"tenant_id": TENANT, "id": uid(803)},
    }


def setup() -> tuple[TextChannelAdapter, TextThreadBinding, dict]:
    channel = adapter()
    binding = TextThreadBinding(
        tenant_id=TENANT, environment="MOCK", thread_id=THREAD, conversation_id=uid(101),
        session_id=uid(301), actor_id=CUSTOMER, correlation_id=CORRELATION, case_id=CASE,
    )
    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=channel,
        envelope=VerifiedInboundTextEnvelope(
            tenant_id=TENANT, account_id=channel.account_id, environment="MOCK", channel_type="WEB",
            producer="web-adapter", source_event_id="in-1", external_conversation_ref="room-1",
            provider_session_ref="session-1", external_actor_ref="guest-1", occurred_at=NOW,
            received_at=NOW, text="您好", raw_source={"in": 1}, signature_verified=True,
            signature_ref="sig-in", content_ref_id=uid(501),
        ),
        binding=binding,
        event_id=INBOUND,
        recipient_directory=recipients,
    )
    reply = record_text_human_reply_event(
        adapter=channel, thread=inbound.thread, session_id=binding.session_id, event_id=REPLY,
        causation_id=INBOUND, correlation_id=CORRELATION, actor_id=HUMAN, owner_epoch=1,
        owner_lease=lease(), owner_revision=1, text="您好，請問需要什麼協助？", occurred_at=LATER,
        received_at=LATER, case_id=CASE, content_ref_id=uid(502),
        recipient_resolver=recipients,
        channel_opt_in=ChannelOptIn(
            tenant_id=TENANT, account_id=channel.account_id, environment="MOCK",
            channel_type="WEB", external_actor_ref="guest-1", status="GRANTED",
            purpose="CUSTOMER_REPLY", evidence_ref_id=uid(950),
            granted_at=NOW, expires_at="2026-12-21T23:59:59Z",
            external_inbox_ref=channel.external_inbox_ref,
        ),
        now=LATER,
    )
    return channel, binding, reply.thread


def receipt(channel: TextChannelAdapter, *, source: str, kind: str, attempt: int = 1,
            response_event_id: str = REPLY, external_ref: str | None = "web-msg-1", **overrides) -> VerifiedDeliveryReceiptEnvelope:
    data = {
        "tenant_id": TENANT, "account_id": channel.account_id, "environment": "MOCK",
        "channel_type": "WEB", "producer": "web-adapter", "source_event_id": source,
        "response_event_id": response_event_id, "attempt": attempt, "receipt_kind": kind,
        "occurred_at": LATER, "received_at": LATER, "raw_source": {"source": source},
        "signature_verified": True, "signature_ref": "sig-receipt", "external_ref": external_ref,
        "read_at": READ_AT if kind == "READ" else None,
        "read_evidence_ref_id": uid(950) if kind == "READ" else None,
    }
    data.update(overrides)
    return VerifiedDeliveryReceiptEnvelope(**data)


def apply(channel: TextChannelAdapter, binding: TextThreadBinding, thread: dict,
          envelope: VerifiedDeliveryReceiptEnvelope, *, event: int, **kwargs):
    return apply_text_delivery_receipt(
        adapter=channel, thread=thread, envelope=envelope, session_id=binding.session_id,
        event_id=uid(event), correlation_id=CORRELATION, actor_id=CHANNEL, **kwargs,
    )


def test_read_replay_requires_same_payload_and_delivery_binding():
    channel, binding, thread = setup()
    delivered = apply(channel, binding, thread, receipt(channel, source="delivery-1", kind="DELIVERED"), event=410)
    original = receipt(channel, source="read-1", kind="READ")
    confirmed = apply(channel, binding, delivered.thread, original, event=411)
    key = (TENANT, channel.account_id, "MOCK", channel.producer, "read-1")
    known = {key: confirmed.read_replay}
    assert confirmed.read_replay is not None
    assert confirmed.read_replay.payload_hash
    assert confirmed.read_replay.session_id == binding.session_id
    assert confirmed.read_replay.response_event_id == REPLY
    assert confirmed.read_replay.attempt == 1
    assert confirmed.read_replay.external_ref == "web-msg-1"

    duplicate = apply(channel, binding, delivered.thread, deepcopy(original), event=412, known_read_receipts=known)
    assert duplicate.outcome == "DUPLICATE"
    assert duplicate.thread == delivered.thread
    assert duplicate.event is None
    assert duplicate.read_evidence.status == "CONFIRMED"
    assert validate(duplicate.thread, tenant_id=TENANT, environment="MOCK")["operations"] == []

    # 舊版只比較 ReadReceiptEvidence，attempt 改成 2 仍錯誤回 DUPLICATE/CONFIRMED。
    with pytest.raises(EnvelopeValidationError, match="DELIVERED"):
        apply(channel, binding, delivered.thread, receipt(channel, source="read-1", kind="READ", attempt=2), event=413, known_read_receipts=known)
    with pytest.raises(EnvelopeValidationError, match="DELIVERED"):
        apply(channel, binding, delivered.thread, receipt(channel, source="read-1", kind="READ", external_ref="other"), event=414, known_read_receipts=known)
    with pytest.raises(EnvelopeValidationError, match="existing traveler_visible"):
        apply(channel, binding, delivered.thread, receipt(channel, source="read-1", kind="READ", response_event_id=INBOUND), event=415, known_read_receipts=known)

    changed_raw = receipt(channel, source="read-1", kind="READ", raw_source={"source": "tampered"})
    with pytest.raises(ReplayConflictError):
        apply(channel, binding, delivered.thread, changed_raw, event=416, known_read_receipts=known)

    another_delivered = apply(
        channel, binding, delivered.thread,
        receipt(channel, source="delivery-2", kind="DELIVERED", attempt=2), event=417,
    )
    with pytest.raises(ReplayConflictError):
        apply(
            channel, binding, another_delivered.thread,
            receipt(channel, source="read-1", kind="READ", attempt=2), event=418,
            known_read_receipts=known,
        )
    with pytest.raises(ScopeMismatchError):
        apply_text_delivery_receipt(
            adapter=channel, thread=delivered.thread, envelope=original, session_id=uid(302),
            event_id=uid(419), correlation_id=CORRELATION, actor_id=CHANNEL, known_read_receipts=known,
        )


def test_read_replay_revalidates_capability_and_matching_delivered_state():
    channel, binding, thread = setup()
    delivered = apply(channel, binding, thread, receipt(channel, source="delivery-1", kind="DELIVERED"), event=410)
    original = receipt(channel, source="read-1", kind="READ")
    confirmed = apply(channel, binding, delivered.thread, original, event=411)
    key = (TENANT, channel.account_id, "MOCK", channel.producer, "read-1")
    known = {key: confirmed.read_replay}

    revoked = adapter(authorization_state=AuthorizationState.REVOKED)
    with pytest.raises(CapabilityUnavailableError):
        apply(revoked, binding, delivered.thread, original, event=412, known_read_receipts=known)

    unknown = apply(channel, binding, thread, receipt(channel, source="unknown-1", kind="UNKNOWN", external_ref=None), event=413)
    with pytest.raises(EnvelopeValidationError, match="DELIVERED"):
        apply(channel, binding, unknown.thread, original, event=414, known_read_receipts=known)
    assert validate(unknown.thread, tenant_id=TENANT, environment="MOCK")["operations"] == []
