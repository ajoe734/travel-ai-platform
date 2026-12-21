"""合成測試：投遞收據狀態、UNKNOWN 查核、已讀能力邊界、重播與撤權拒絕。"""
from __future__ import annotations

from copy import deepcopy
from uuid import UUID

import pytest

from connectors.errors import CapabilityUnavailableError
from connectors.messaging import (
    CAPABILITY_DELIVERY_RECEIPT,
    CAPABILITY_READ_RECEIPT,
    ChannelOptIn,
    EnvelopeValidationError,
    ReplayConflictError,
    ScopeMismatchError,
    TextChannelAdapter,
    UnsupportedChannelError,
    VerifiedDeliveryReceiptEnvelope,
    VerifiedInboundTextEnvelope,
    default_text_capabilities,
)
from connectors.types import (
    AuthorizationState,
    MerchantConsentState,
    OperationalAvailability,
)
from services.conversations.identity_resolution import Subject
from services.conversations.text import (
    TextSessionRecipientDirectory,
    TextThreadBinding,
    apply_text_delivery_receipt,
    ingest_text_inbound,
    record_text_human_reply_event,
)
from specs.full_v1.shared.validation import notification_blocks_completion, validate


def uid(n: int) -> str:
    return str(UUID(int=n))


TENANT = uid(1)
OTHER_TENANT = uid(2)
THREAD_ID = uid(10)
CASE_ID = uid(20)
ACTOR_CUSTOMER = uid(30)
ACTOR_HUMAN = uid(32)
ACTOR_CHANNEL = uid(33)
CORRELATION_ID = uid(40)
INBOUND_EVENT_ID = uid(401)
REPLY_EVENT_ID = uid(402)
INTERNAL_NOTE_ID = uid(403)
NOW = "2026-12-21T10:00:00Z"
LATER = "2026-12-21T10:02:00Z"
READ_AT = "2026-12-21T10:03:00Z"
EXPIRES = "2026-12-21T12:00:00Z"


def _human_lease(*, epoch: int = 1, owner_id: str = ACTOR_HUMAN) -> dict:
    return {
        "schema_version": "1.1",
        "tenant_id": TENANT,
        "thread": {"tenant_id": TENANT, "id": THREAD_ID},
        "owner": {"tenant_id": TENANT, "id": owner_id},
        "owner_epoch": epoch,
        "expires_at": EXPIRES,
        "state": "HUMAN_ACTIVE",
        "handoff_attempt": {"tenant_id": TENANT, "id": uid(801)},
        "accepted_evidence": {"tenant_id": TENANT, "id": uid(802)},
        "connected_evidence": {"tenant_id": TENANT, "id": uid(803)},
    }


def _adapter(channel_type: str, account_num: int, **cap_kwargs) -> TextChannelAdapter:
    return TextChannelAdapter(
        tenant_id=TENANT,
        account_id=uid(account_num),
        environment="MOCK",
        channel_type=channel_type,
        producer=f"{channel_type.lower()}-adapter",
        capabilities=default_text_capabilities(channel_type, **cap_kwargs),
    )


def _setup_thread_with_reply(adapter: TextChannelAdapter, *, session_num: int = 301, conv_num: int = 101):
    binding = TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=THREAD_ID,
        conversation_id=uid(conv_num),
        session_id=uid(session_num),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
    )
    inbound_env = VerifiedInboundTextEnvelope(
        tenant_id=adapter.tenant_id,
        account_id=adapter.account_id,
        environment=adapter.environment,
        channel_type=adapter.channel_type,
        producer=adapter.producer,
        source_event_id=f"{adapter.channel_type.lower()}-in-1",
        external_conversation_ref=f"room-{conv_num}",
        provider_session_ref=f"sess-{session_num}",
        external_actor_ref="user-1",
        occurred_at=NOW,
        received_at=NOW,
        text="請確認入住時間",
        raw_source={"in": 1},
        signature_verified=True,
        signature_ref="sig-in-1",
        content_ref_id=uid(501),
    )
    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=inbound_env,
        binding=binding,
        event_id=INBOUND_EVENT_ID,
        recipient_directory=recipients,
    )
    opt_in = ChannelOptIn(
        tenant_id=adapter.tenant_id,
        account_id=adapter.account_id,
        environment=adapter.environment,
        channel_type=adapter.channel_type,
        external_actor_ref="user-1",
        status="GRANTED",
        purpose="CUSTOMER_REPLY",
        evidence_ref_id=uid(950),
        granted_at=NOW,
        expires_at="2026-12-21T23:59:59Z",
        external_inbox_ref=adapter.external_inbox_ref,
    )
    reply = record_text_human_reply_event(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=REPLY_EVENT_ID,
        causation_id=INBOUND_EVENT_ID,
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=1,
        owner_lease=_human_lease(epoch=1),
        owner_revision=1,
        text="入住時間為下午 3 點。",
        occurred_at=LATER,
        received_at=LATER,
        case_id=CASE_ID,
        content_ref_id=uid(502),
        recipient_resolver=recipients,
        channel_opt_in=opt_in,
        now=LATER,
    )
    return binding, reply.thread


def _receipt(
    adapter: TextChannelAdapter,
    *,
    source_event_id: str,
    receipt_kind: str,
    attempt: int = 1,
    response_event_id: str = REPLY_EVENT_ID,
    external_ref: str | None = "provider-msg-1",
    read_at: str | None = None,
    read_evidence_ref_id: str | None = None,
    **overrides,
) -> VerifiedDeliveryReceiptEnvelope:
    data = {
        "tenant_id": adapter.tenant_id,
        "account_id": adapter.account_id,
        "environment": adapter.environment,
        "channel_type": adapter.channel_type,
        "producer": adapter.producer,
        "source_event_id": source_event_id,
        "response_event_id": response_event_id,
        "attempt": attempt,
        "receipt_kind": receipt_kind,
        "occurred_at": LATER,
        "received_at": LATER,
        "raw_source": {"receipt": source_event_id, "kind": receipt_kind},
        "signature_verified": True,
        "signature_ref": "sig-rcpt-1",
        "external_ref": external_ref,
        "read_at": read_at,
        "read_evidence_ref_id": read_evidence_ref_id,
    }
    data.update(overrides)
    return VerifiedDeliveryReceiptEnvelope(**data)


@pytest.mark.parametrize("channel_type,account_num", [("LINE", 201), ("EMAIL", 203)])
def test_line_and_email_delivery_progression_and_unavailable_read_receipt(channel_type: str, account_num: int):
    adapter = _adapter(channel_type, account_num)
    binding, thread = _setup_thread_with_reply(adapter)

    queued = apply_text_delivery_receipt(
        adapter=adapter,
        thread=thread,
        envelope=_receipt(adapter, source_event_id="r-q", receipt_kind="QUEUED", external_ref=None),
        session_id=binding.session_id,
        event_id=uid(410),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert queued.delivery_status == "QUEUED"
    assert queued.next_action == "WAIT"
    assert queued.delivery_confirmed is False
    assert queued.read_evidence.status == "UNAVAILABLE"
    assert "support=UNSUPPORTED" in queued.read_evidence.missing_dimensions

    accepted = apply_text_delivery_receipt(
        adapter=adapter,
        thread=queued.thread,
        envelope=_receipt(adapter, source_event_id="r-a", receipt_kind="ACCEPTED", external_ref="msg-1"),
        session_id=binding.session_id,
        event_id=uid(411),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert accepted.delivery_status == "ACCEPTED"
    assert accepted.delivery_confirmed is False
    assert accepted.next_action == "WAIT"
    assert accepted.work_notification_verified is False

    # 受理不等於 Work 通知條件完成
    assert (
        notification_blocks_completion(
            {
                "schema_version": "1.0",
                "tenant_id": TENANT,
                "work": {"tenant_id": TENANT, "id": uid(900)},
                "notification": {"tenant_id": TENANT, "id": uid(901)},
                "condition_id": "guest_reply",
                "completion_contract_version": "1.0",
                "required_for_completion": True,
                "status": accepted.delivery_status,
            },
            tenant_id=TENANT,
            environment="MOCK",
        )
        is True
    )

    delivered = apply_text_delivery_receipt(
        adapter=adapter,
        thread=accepted.thread,
        envelope=_receipt(adapter, source_event_id="r-d", receipt_kind="DELIVERED", external_ref="msg-1"),
        session_id=binding.session_id,
        event_id=uid(412),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert delivered.delivery_status == "DELIVERED"
    assert delivered.delivery_confirmed is True
    assert delivered.next_action == "NONE"
    assert delivered.read_evidence.status == "UNAVAILABLE"
    assert delivered.work_notification_verified is False

    # LINE／EMAIL 預設不支援已讀回執：不可偽造已讀
    with pytest.raises(CapabilityUnavailableError) as exc_info:
        apply_text_delivery_receipt(
            adapter=adapter,
            thread=delivered.thread,
            envelope=_receipt(
                adapter,
                source_event_id="r-read",
                receipt_kind="READ",
                external_ref="msg-1",
                read_at=READ_AT,
                read_evidence_ref_id=uid(999),
            ),
            session_id=binding.session_id,
            event_id=uid(413),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )
    assert exc_info.value.capability_key == CAPABILITY_READ_RECEIPT


def test_web_read_receipt_requires_delivered_match_and_callable_capability():
    web = _adapter("WEB", 202)
    binding, thread = _setup_thread_with_reply(web, session_num=302, conv_num=102)

    accepted = apply_text_delivery_receipt(
        adapter=web,
        thread=thread,
        envelope=_receipt(web, source_event_id="web-a", receipt_kind="ACCEPTED", external_ref="web-msg-1"),
        session_id=binding.session_id,
        event_id=uid(410),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert accepted.read_evidence.status == "NOT_REPORTED"

    # 尚未 DELIVERED 前禁止套用 READ
    read_env = _receipt(
        web,
        source_event_id="web-read-1",
        receipt_kind="READ",
        external_ref="web-msg-1",
        read_at=READ_AT,
        read_evidence_ref_id=uid(950),
    )
    with pytest.raises(EnvelopeValidationError, match="DELIVERED"):
        apply_text_delivery_receipt(
            adapter=web,
            thread=accepted.thread,
            envelope=read_env,
            session_id=binding.session_id,
            event_id=uid(411),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )

    delivered = apply_text_delivery_receipt(
        adapter=web,
        thread=accepted.thread,
        envelope=_receipt(web, source_event_id="web-d", receipt_kind="DELIVERED", external_ref="web-msg-1"),
        session_id=binding.session_id,
        event_id=uid(412),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert delivered.read_evidence.status == "NOT_REPORTED"

    # external_ref 不符時拒絕
    with pytest.raises(EnvelopeValidationError, match="external_ref"):
        apply_text_delivery_receipt(
            adapter=web,
            thread=delivered.thread,
            envelope=_receipt(
                web,
                source_event_id="web-read-bad",
                receipt_kind="READ",
                external_ref="other-msg",
                read_at=READ_AT,
                read_evidence_ref_id=uid(951),
            ),
            session_id=binding.session_id,
            event_id=uid(413),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )

    read_res = apply_text_delivery_receipt(
        adapter=web,
        thread=delivered.thread,
        envelope=read_env,
        session_id=binding.session_id,
        event_id=uid(414),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert read_res.outcome == "APPLIED"
    assert read_res.delivery_status == "DELIVERED"
    assert read_res.read_evidence.status == "CONFIRMED"
    assert read_res.read_evidence.evidence_ref == {"tenant_id": TENANT, "id": uid(950)}
    assert read_res.work_notification_verified is False

    # 撤權／撤同意／不可用時不得確認 READ 或 DELIVERED
    for kwargs in (
        {"authorization_state": AuthorizationState.REVOKED},
        {"merchant_consent": MerchantConsentState.WITHDRAWN},
        {"operational_availability": OperationalAvailability.UNAVAILABLE},
    ):
        bad_web = _adapter("WEB", 202, **kwargs)
        with pytest.raises(CapabilityUnavailableError) as exc_read:
            apply_text_delivery_receipt(
                adapter=bad_web,
                thread=delivered.thread,
                envelope=read_env,
                session_id=binding.session_id,
                event_id=uid(415),
                correlation_id=CORRELATION_ID,
                actor_id=ACTOR_CHANNEL,
            )
        assert exc_read.value.capability_key == CAPABILITY_READ_RECEIPT

        with pytest.raises(CapabilityUnavailableError) as exc_deliv:
            apply_text_delivery_receipt(
                adapter=bad_web,
                thread=accepted.thread,
                envelope=_receipt(bad_web, source_event_id="web-d2", receipt_kind="DELIVERED", external_ref="web-msg-1"),
                session_id=binding.session_id,
                event_id=uid(416),
                correlation_id=CORRELATION_ID,
                actor_id=ACTOR_CHANNEL,
            )
        assert exc_deliv.value.capability_key == CAPABILITY_DELIVERY_RECEIPT

    # READ 重播回 DUPLICATE，衝突則拋 ReplayConflictError
    source_key = (TENANT, web.account_id, "MOCK", web.producer, "web-read-1")
    read_dup = apply_text_delivery_receipt(
        adapter=web,
        thread=delivered.thread,
        envelope=read_env,
        session_id=binding.session_id,
        event_id=uid(417),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
        known_read_receipts={source_key: read_res.read_replay},
    )
    assert read_dup.outcome == "DUPLICATE"
    assert read_dup.read_evidence == read_res.read_evidence
    assert read_dup.read_replay == read_res.read_replay

    with pytest.raises(ReplayConflictError):
        apply_text_delivery_receipt(
            adapter=web,
            thread=delivered.thread,
            envelope=_receipt(
                web,
                source_event_id="web-read-1",
                receipt_kind="READ",
                external_ref="web-msg-1",
                read_at="2026-12-21T10:04:00Z",
                read_evidence_ref_id=uid(952),
            ),
            session_id=binding.session_id,
            event_id=uid(418),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
            known_read_receipts={source_key: read_res.read_replay},
        )


def test_unknown_requires_reconciliation_and_never_auto_resends():
    line = _adapter("LINE", 201)
    binding, thread = _setup_thread_with_reply(line)

    unknown = apply_text_delivery_receipt(
        adapter=line,
        thread=thread,
        envelope=_receipt(line, source_event_id="r-u", receipt_kind="UNKNOWN", external_ref=None),
        session_id=binding.session_id,
        event_id=uid(410),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert unknown.delivery_status == "UNKNOWN"
    assert unknown.reconciliation_required is True
    assert unknown.can_auto_resend is False
    assert unknown.next_action == "RECONCILE"
    assert unknown.delivery_confirmed is False
    assert unknown.read_evidence.status == "UNAVAILABLE"

    # 重播 UNKNOWN 仍不可自動重送或冒造送達／已讀
    dup = apply_text_delivery_receipt(
        adapter=line,
        thread=unknown.thread,
        envelope=_receipt(line, source_event_id="r-u", receipt_kind="UNKNOWN", external_ref=None),
        session_id=binding.session_id,
        event_id=uid(411),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert dup.outcome == "DUPLICATE"
    assert dup.reconciliation_required is True
    assert dup.can_auto_resend is False
    assert dup.thread == unknown.thread

    # 查核後確認 DELIVERED
    resolved = apply_text_delivery_receipt(
        adapter=line,
        thread=unknown.thread,
        envelope=_receipt(line, source_event_id="r-d", receipt_kind="DELIVERED", external_ref="msg-1"),
        session_id=binding.session_id,
        event_id=uid(412),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert resolved.delivery_status == "DELIVERED"
    assert resolved.reconciliation_required is False
    assert resolved.delivery_confirmed is True


def test_replay_preserves_delivered_and_rejects_conflicts_and_invalid_transitions():
    line = _adapter("LINE", 201)
    binding, thread = _setup_thread_with_reply(line)

    env_acc = _receipt(line, source_event_id="r-a", receipt_kind="ACCEPTED", external_ref="msg-1")
    accepted = apply_text_delivery_receipt(
        adapter=line,
        thread=thread,
        envelope=env_acc,
        session_id=binding.session_id,
        event_id=uid(410),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    delivered = apply_text_delivery_receipt(
        adapter=line,
        thread=accepted.thread,
        envelope=_receipt(line, source_event_id="r-d", receipt_kind="DELIVERED", external_ref="msg-1"),
        session_id=binding.session_id,
        event_id=uid(411),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )

    # 重播較早的 ACCEPTED：不倒退 DELIVERED、不新增事件、無交易
    late_replay = apply_text_delivery_receipt(
        adapter=line,
        thread=delivered.thread,
        envelope=deepcopy(env_acc),
        session_id=binding.session_id,
        event_id=uid(412),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    assert late_replay.outcome == "DUPLICATE"
    assert late_replay.delivery_status == "DELIVERED"
    assert late_replay.delivery_confirmed is True
    assert late_replay.thread == delivered.thread
    assert validate(late_replay.thread, tenant_id=TENANT, environment="MOCK")["operations"] == []

    # 同 source_event_id 但改 external_ref：ReplayConflictError
    with pytest.raises(ReplayConflictError):
        apply_text_delivery_receipt(
            adapter=line,
            thread=delivered.thread,
            envelope=_receipt(line, source_event_id="r-d", receipt_kind="DELIVERED", external_ref="msg-tampered"),
            session_id=binding.session_id,
            event_id=uid(413),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )

    # DELIVERED 之後嘗試改為 FAILED（不同 source_event_id）：shared.validate 拒絕
    with pytest.raises(ValueError, match="delivery status"):
        apply_text_delivery_receipt(
            adapter=line,
            thread=delivered.thread,
            envelope=_receipt(line, source_event_id="r-f", receipt_kind="FAILED", external_ref="msg-1"),
            session_id=binding.session_id,
            event_id=uid(414),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )


def test_receipt_rejects_internal_note_smuggled_read_wrong_scope_and_ota():
    line = _adapter("LINE", 201)
    binding, thread = _setup_thread_with_reply(line)

    # 非 READ 回執夾帶 read_at 或 read_evidence_ref_id
    with pytest.raises(EnvelopeValidationError, match="only READ"):
        _receipt(line, source_event_id="r-smug", receipt_kind="DELIVERED", read_at=READ_AT)

    # ACCEPTED / DELIVERED 缺 external_ref
    with pytest.raises(EnvelopeValidationError, match="external_ref"):
        _receipt(line, source_event_id="r-no-ref", receipt_kind="ACCEPTED", external_ref=None)

    # 內部備註不得掛載 DELIVERY
    note = record_text_human_reply_event(
        adapter=line,
        thread=thread,
        session_id=binding.session_id,
        event_id=INTERNAL_NOTE_ID,
        causation_id=INBOUND_EVENT_ID,
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=1,
        owner_lease=_human_lease(epoch=1),
        owner_revision=1,
        text="內部備註：勿對外承諾升等。",
        occurred_at=LATER,
        received_at=LATER,
        visibility="internal",
        case_id=CASE_ID,
        content_ref_id=uid(503),
        now=LATER,
    )
    with pytest.raises(EnvelopeValidationError, match="traveler_visible"):
        apply_text_delivery_receipt(
            adapter=line,
            thread=note.thread,
            envelope=_receipt(line, source_event_id="r-int", receipt_kind="ACCEPTED", response_event_id=INTERNAL_NOTE_ID),
            session_id=binding.session_id,
            event_id=uid(420),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )

    # 錯租戶／錯帳號／錯 session
    other_acc = _adapter("LINE", 299)
    with pytest.raises(ScopeMismatchError):
        apply_text_delivery_receipt(
            adapter=other_acc,
            thread=note.thread,
            envelope=_receipt(other_acc, source_event_id="r-bad-acc", receipt_kind="ACCEPTED"),
            session_id=binding.session_id,
            event_id=uid(421),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )
    with pytest.raises(ScopeMismatchError):
        apply_text_delivery_receipt(
            adapter=line,
            thread=note.thread,
            envelope=_receipt(line, source_event_id="r-bad-tenant", receipt_kind="ACCEPTED", tenant_id=OTHER_TENANT),
            session_id=binding.session_id,
            event_id=uid(422),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )
    with pytest.raises(ScopeMismatchError):
        apply_text_delivery_receipt(
            adapter=line,
            thread=note.thread,
            envelope=_receipt(line, source_event_id="r-bad-sess", receipt_kind="ACCEPTED"),
            session_id=uid(999),
            event_id=uid(423),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )

    # OTA 投遞回執立即停止並列出缺件
    with pytest.raises(UnsupportedChannelError) as exc_info:
        VerifiedDeliveryReceiptEnvelope(
            tenant_id=TENANT,
            account_id=uid(290),
            environment="MOCK",
            channel_type="BOOKING_COM",
            producer="ota",
            source_event_id="ota-r-1",
            response_event_id=REPLY_EVENT_ID,
            attempt=1,
            receipt_kind="DELIVERED",
            occurred_at=LATER,
            received_at=LATER,
            raw_source={"ota": True},
            signature_verified=True,
            signature_ref="sig-1",
            external_ref="ota-msg-1",
        )
    assert exc_info.value.stopped is True
    assert len(exc_info.value.missing_items) == 5
