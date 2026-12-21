"""文字渠道四項正式操作的能力鍵與 SideEffect 統一契約測試。"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from uuid import UUID

import pytest

from connectors.errors import CapabilityUnavailableError
from connectors.messaging import (
    CAPABILITY_DELIVERY_RECEIPT,
    CAPABILITY_INBOUND,
    CAPABILITY_OUTBOUND,
    CAPABILITY_READ_RECEIPT,
    OTA_MISSING_CAPABILITIES,
    ChannelOptIn,
    EnvelopeValidationError,
    TextChannelAdapter,
    VerifiedDeliveryReceiptEnvelope,
    VerifiedInboundTextEnvelope,
    default_text_capabilities,
    describe_channel_support,
)
from connectors.messaging.text import (
    TEXT_CAPABILITY_SIDE_EFFECTS,
    text_capability_side_effect,
)
from connectors.types import (
    AuthorizationState,
    CapabilityDescriptor,
    MerchantConsentState,
    OperationalAvailability,
    SideEffect,
    SupportLevel,
)
from services.conversations.handoff import AiOutput, HandoffState
from services.conversations.identity_resolution import (
    CaseView,
    IdentityResolver,
    Subject,
    VerifiedLink,
)
from services.conversations.outbound import OrderTerms, ReplyAccess
from services.conversations.text import (
    TextSessionRecipientDirectory,
    TextThreadBinding,
    apply_text_delivery_receipt,
    ingest_text_inbound,
    prepare_text_ai_reply_event,
    record_text_human_reply_event,
)


def uid(n: int) -> str:
    return str(UUID(int=n))


TENANT = uid(1)
THREAD_ID = uid(10)
CASE_ID = uid(20)
ACTOR_CUSTOMER = uid(30)
ACTOR_AI = uid(31)
ACTOR_HUMAN = uid(32)
ACTOR_CHANNEL = uid(33)
CORRELATION_ID = uid(40)
NOW = "2026-12-21T10:00:00Z"
LATER = "2026-12-21T10:05:00Z"
READ_AT = "2026-12-21T10:06:00Z"
EXPIRES = "2026-12-21T12:00:00Z"
ACCOUNT_NUM = 202
CONV_NUM = 102
SESSION_NUM = 302


def _adapter(
    channel_type: str = "WEB",
    capabilities: dict[str, CapabilityDescriptor] | None = None,
) -> TextChannelAdapter:
    return TextChannelAdapter(
        tenant_id=TENANT,
        account_id=uid(ACCOUNT_NUM),
        environment="MOCK",
        channel_type=channel_type,
        producer=f"{channel_type.lower()}-adapter",
        capabilities=capabilities,
    )


def _binding() -> TextThreadBinding:
    return TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=THREAD_ID,
        conversation_id=uid(CONV_NUM),
        session_id=uid(SESSION_NUM),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
        source_id=uid(600),
        scope_id=uid(601),
        evidence_ref_id=uid(602),
    )


def _inbound_envelope(
    adapter: TextChannelAdapter, *, source_event_id: str = "evt-in-1"
) -> VerifiedInboundTextEnvelope:
    return VerifiedInboundTextEnvelope(
        tenant_id=adapter.tenant_id,
        account_id=adapter.account_id,
        environment=adapter.environment,
        channel_type=adapter.channel_type,
        producer=adapter.producer,
        source_event_id=source_event_id,
        external_conversation_ref="room-1",
        provider_session_ref="sess-1",
        external_actor_ref="user-1",
        occurred_at=NOW,
        received_at=NOW,
        text="您好，我想確認入住時間",
        raw_source={"provider_msg": source_event_id},
        signature_verified=True,
        signature_ref="sig-verified-1",
        display_name="旅客",
        content_ref_id=uid(500),
    )


def _receipt_envelope(
    adapter: TextChannelAdapter,
    *,
    source_event_id: str,
    receipt_kind: str,
    response_event_id: str = uid(402),
    external_ref: str | None = "msg-ext-1",
    read_at: str | None = None,
    read_evidence_ref_id: str | None = None,
) -> VerifiedDeliveryReceiptEnvelope:
    return VerifiedDeliveryReceiptEnvelope(
        tenant_id=adapter.tenant_id,
        account_id=adapter.account_id,
        environment=adapter.environment,
        channel_type=adapter.channel_type,
        producer=adapter.producer,
        source_event_id=source_event_id,
        response_event_id=response_event_id,
        attempt=1,
        receipt_kind=receipt_kind,  # type: ignore[arg-type]
        occurred_at=LATER,
        received_at=LATER,
        raw_source={"receipt": source_event_id},
        signature_verified=True,
        signature_ref="sig-receipt-1",
        external_ref=external_ref,
        read_at=read_at,
        read_evidence_ref_id=read_evidence_ref_id,
    )


def _lease(state: str, *, epoch: int, owner_id: str) -> dict:
    is_human = state == "HUMAN_ACTIVE"
    return {
        "schema_version": "1.1",
        "tenant_id": TENANT,
        "thread": {"tenant_id": TENANT, "id": THREAD_ID},
        "owner": {"tenant_id": TENANT, "id": owner_id},
        "owner_epoch": epoch,
        "expires_at": EXPIRES,
        "state": state,
        "handoff_attempt": {"tenant_id": TENANT, "id": uid(801)} if is_human else None,
        "accepted_evidence": {"tenant_id": TENANT, "id": uid(802)} if is_human else None,
        "connected_evidence": {"tenant_id": TENANT, "id": uid(803)} if is_human else None,
    }


def _terms() -> OrderTerms:
    return OrderTerms(
        tenant_id=TENANT,
        case_id=CASE_ID,
        traveler_id="traveler-1",
        order_id="order-1",
        service_date=date(2027, 1, 15),
        time_zone="Asia/Taipei",
        total={"amount_minor_units": "2480", "currency": "TWD", "currency_scale_ref": "twd-0"},
        meeting_point="MAIN_ENTRANCE",
        restrictions=("NON_REFUNDABLE",),
    )


def _ai_reply_kwargs(
    adapter: TextChannelAdapter,
    thread: dict,
    *,
    event_id: str = uid(402),
    recipient_resolver: TextSessionRecipientDirectory | None = None,
) -> dict:
    if recipient_resolver is None:
        recipient_resolver = TextSessionRecipientDirectory()
        recipient_resolver.bind_inbound(
            adapter=adapter,
            envelope=_inbound_envelope(adapter),
            binding=_binding(),
        )
    subject = Subject(TENANT, adapter.channel_scope_id, "user-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda s: link if s == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    state = HandoffState(TENANT, CASE_ID, "AI", 0)
    output = AiOutput(TENANT, CASE_ID, "REPLY", "turn-1", 0)
    return {
        "adapter": adapter,
        "thread": thread,
        "session_id": uid(SESSION_NUM),
        "event_id": event_id,
        "causation_id": uid(401),
        "correlation_id": CORRELATION_ID,
        "actor_id": ACTOR_AI,
        "owner_epoch": 1,
        "owner_lease": _lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
        "output": output,
        "subject": subject,
        "access": ReplyAccess(resolver, lambda *_: state),
        "locale": "zh-TW",
        "purpose": "ORDER_TERMS",
        "read_terms": lambda *_: _terms(),
        "scale_for": lambda c, r: 0 if (c, r) == ("TWD", "twd-0") else None,
        "occurred_at": LATER,
        "received_at": LATER,
        "order_id": "order-1",
        "content_ref_id": uid(502),
        "recipient_resolver": recipient_resolver,
        "channel_opt_in": ChannelOptIn(
            tenant_id=adapter.tenant_id,
            account_id=adapter.account_id,
            environment=adapter.environment,
            channel_type=adapter.channel_type,
            external_actor_ref="user-1",
            status="GRANTED",
            purpose="ORDER_TERMS",
            evidence_ref_id=uid(950),
            granted_at=NOW,
            expires_at="2026-12-21T23:59:59Z",
            external_inbox_ref=adapter.external_inbox_ref,
        ),
        "now": LATER,
    }


def _seed_threads() -> tuple[TextChannelAdapter, dict, dict, dict]:
    """建立含 inbound、outbound AI_RESPONSE、DELIVERED 的合成 WEB 主線。"""
    web = _adapter("WEB", default_text_capabilities("WEB"))
    binding = _binding()
    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=web,
        envelope=_inbound_envelope(web),
        binding=binding,
        event_id=uid(401),
        recipient_directory=recipients,
    )
    ai_reply = prepare_text_ai_reply_event(
        **_ai_reply_kwargs(web, inbound.thread, recipient_resolver=recipients)
    )
    delivered = apply_text_delivery_receipt(
        adapter=web,
        thread=ai_reply.thread,
        envelope=_receipt_envelope(web, source_event_id="evt-deliv-1", receipt_kind="DELIVERED"),
        session_id=binding.session_id,
        event_id=uid(403),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_CHANNEL,
    )
    return web, inbound.thread, ai_reply.thread, delivered.thread


def _gap_map(summary) -> dict[str, str]:
    return {gap.code: gap.area for gap in summary.missing_items}


def _invoke_formal_operation(
    capability_key: str,
    adapter: TextChannelAdapter,
    inbound_thread: dict,
    reply_thread: dict,
    delivered_thread: dict,
):
    binding = _binding()
    if capability_key == CAPABILITY_INBOUND:
        return ingest_text_inbound(
            adapter=adapter,
            envelope=_inbound_envelope(adapter, source_event_id="evt-in-op"),
            binding=binding,
            event_id=uid(411),
        )
    if capability_key == CAPABILITY_OUTBOUND:
        return prepare_text_ai_reply_event(
            **_ai_reply_kwargs(adapter, inbound_thread, event_id=uid(412))
        )
    if capability_key == CAPABILITY_DELIVERY_RECEIPT:
        return apply_text_delivery_receipt(
            adapter=adapter,
            thread=reply_thread,
            envelope=_receipt_envelope(
                adapter, source_event_id="evt-deliv-op", receipt_kind="DELIVERED"
            ),
            session_id=binding.session_id,
            event_id=uid(413),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )
    if capability_key == CAPABILITY_READ_RECEIPT:
        return apply_text_delivery_receipt(
            adapter=adapter,
            thread=delivered_thread,
            envelope=_receipt_envelope(
                adapter,
                source_event_id="evt-read-op",
                receipt_kind="READ",
                read_at=READ_AT,
                read_evidence_ref_id=uid(950),
            ),
            session_id=binding.session_id,
            event_id=uid(414),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )
    raise AssertionError(f"unexpected capability_key: {capability_key}")


def _opposite_side_effect(side_effect: SideEffect) -> SideEffect:
    return SideEffect.WRITE if side_effect is SideEffect.READ else SideEffect.READ


def _other_key(capability_key: str) -> str:
    return CAPABILITY_INBOUND if capability_key != CAPABILITY_INBOUND else CAPABILITY_OUTBOUND


def test_text_capability_side_effects_contract_mapping() -> None:
    assert dict(TEXT_CAPABILITY_SIDE_EFFECTS) == {
        CAPABILITY_INBOUND: SideEffect.READ,
        CAPABILITY_OUTBOUND: SideEffect.WRITE,
        CAPABILITY_DELIVERY_RECEIPT: SideEffect.READ,
        CAPABILITY_READ_RECEIPT: SideEffect.READ,
    }
    for key, expected in TEXT_CAPABILITY_SIDE_EFFECTS.items():
        assert text_capability_side_effect(key) is expected
    with pytest.raises(EnvelopeValidationError):
        text_capability_side_effect("text.unknown")


def test_web_outbound_declared_read_reports_gap_and_rejects_formal_writes() -> None:
    """原重現案例：WEB 的 text.outbound 被改成 READ 時，摘要必列缺件且寫入路徑全拒絕。"""
    _, inbound_thread, _, _ = _seed_threads()
    caps = default_text_capabilities("WEB")
    caps[CAPABILITY_OUTBOUND] = replace(caps[CAPABILITY_OUTBOUND], side_effect=SideEffect.READ)

    summary = describe_channel_support("WEB", caps)
    adapter = _adapter("WEB", caps)

    assert summary.supported_by_shared_contract is True
    assert adapter.capability_summary() == summary
    assert _gap_map(summary) == {"text_outbound_side_effect_read": "capability"}

    with pytest.raises(CapabilityUnavailableError) as exc_write:
        adapter.ensure_capability(CAPABILITY_OUTBOUND, SideEffect.WRITE)
    assert exc_write.value.capability_key == CAPABILITY_OUTBOUND

    with pytest.raises(CapabilityUnavailableError) as exc_helper:
        adapter.ensure_text_capability(CAPABILITY_OUTBOUND)
    assert exc_helper.value.capability_key == CAPABILITY_OUTBOUND

    with pytest.raises(CapabilityUnavailableError) as exc_smuggle:
        adapter.ensure_capability(CAPABILITY_OUTBOUND, SideEffect.READ)
    assert exc_smuggle.value.capability_key == CAPABILITY_OUTBOUND

    with pytest.raises(CapabilityUnavailableError) as exc_ai:
        prepare_text_ai_reply_event(
            **_ai_reply_kwargs(adapter, inbound_thread, event_id=uid(420))
        )
    assert exc_ai.value.capability_key == CAPABILITY_OUTBOUND

    recipients = TextSessionRecipientDirectory()
    recipients.bind_inbound(adapter=adapter, envelope=_inbound_envelope(adapter), binding=_binding())
    with pytest.raises(CapabilityUnavailableError) as exc_human:
        record_text_human_reply_event(
            adapter=adapter,
            thread=inbound_thread,
            session_id=uid(SESSION_NUM),
            event_id=uid(421),
            causation_id=uid(401),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_HUMAN,
            owner_epoch=2,
            owner_revision=1,
            owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
            text="客服回覆旅客。",
            occurred_at=LATER,
            received_at=LATER,
            visibility="traveler_visible",
            case_id=CASE_ID,
            content_ref_id=uid(521),
            recipient_resolver=recipients,
            channel_opt_in=ChannelOptIn(
                tenant_id=adapter.tenant_id,
                account_id=adapter.account_id,
                environment=adapter.environment,
                channel_type=adapter.channel_type,
                external_actor_ref="user-1",
                status="GRANTED",
                purpose="CUSTOMER_REPLY",
                evidence_ref_id=uid(951),
                granted_at=NOW,
                expires_at="2026-12-21T23:59:59Z",
                external_inbox_ref=adapter.external_inbox_ref,
            ),
            now=LATER,
        )
    assert exc_human.value.capability_key == CAPABILITY_OUTBOUND

    # 內部備註不觸發對客 outbound，仍可正常記錄
    internal = record_text_human_reply_event(
        adapter=adapter,
        thread=inbound_thread,
        session_id=uid(SESSION_NUM),
        event_id=uid(422),
        causation_id=uid(401),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_revision=1,
        owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
        text="僅供內部追蹤的備註。",
        occurred_at=LATER,
        received_at=LATER,
        visibility="internal",
        case_id=CASE_ID,
        content_ref_id=uid(522),
        now=LATER,
    )
    assert internal.event["visibility"] == "internal"


@pytest.mark.parametrize("capability_key", tuple(TEXT_CAPABILITY_SIDE_EFFECTS))
def test_each_text_operation_positive_contract(capability_key: str) -> None:
    web, inbound_thread, reply_thread, delivered_thread = _seed_threads()
    caps = default_text_capabilities("WEB")
    summary = describe_channel_support("WEB", caps)

    assert summary.supported_by_shared_contract is True
    assert summary.missing_items == ()
    assert web.capability_summary() == summary

    expected = TEXT_CAPABILITY_SIDE_EFFECTS[capability_key]
    assert web.ensure_capability(capability_key, expected).capability_key == capability_key
    assert web.ensure_text_capability(capability_key).side_effect is expected

    result = _invoke_formal_operation(
        capability_key, web, inbound_thread, reply_thread, delivered_thread
    )
    assert result is not None
    if capability_key == CAPABILITY_READ_RECEIPT:
        assert result.read_evidence.status == "CONFIRMED"
        assert web.read_receipt_status_without_event().status == "NOT_REPORTED"


@pytest.mark.parametrize("capability_key", tuple(TEXT_CAPABILITY_SIDE_EFFECTS))
def test_each_text_operation_rejects_mismatched_side_effect(capability_key: str) -> None:
    _, inbound_thread, reply_thread, delivered_thread = _seed_threads()
    expected = TEXT_CAPABILITY_SIDE_EFFECTS[capability_key]
    wrong = _opposite_side_effect(expected)
    caps = default_text_capabilities("WEB")
    caps[capability_key] = replace(caps[capability_key], side_effect=wrong)

    summary = describe_channel_support("WEB", caps)
    adapter = _adapter("WEB", caps)
    expected_code = f"{capability_key.replace('.', '_')}_side_effect_{wrong.value.lower()}"

    assert summary.supported_by_shared_contract is True
    assert adapter.capability_summary() == summary
    assert _gap_map(summary) == {expected_code: "capability"}

    for requested in (expected, wrong):
        with pytest.raises(CapabilityUnavailableError) as exc_info:
            adapter.ensure_capability(capability_key, requested)
        assert exc_info.value.capability_key == capability_key

    with pytest.raises(CapabilityUnavailableError) as exc_op:
        _invoke_formal_operation(
            capability_key, adapter, inbound_thread, reply_thread, delivered_thread
        )
    assert exc_op.value.capability_key == capability_key

    if capability_key == CAPABILITY_READ_RECEIPT:
        evidence = adapter.read_receipt_status_without_event()
        assert evidence.status == "UNAVAILABLE"
        assert f"side_effect={wrong.value}" in evidence.missing_dimensions

        deliv = apply_text_delivery_receipt(
            adapter=adapter,
            thread=reply_thread,
            envelope=_receipt_envelope(
                adapter, source_event_id="evt-deliv-read-mismatch", receipt_kind="DELIVERED"
            ),
            session_id=uid(SESSION_NUM),
            event_id=uid(430),
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_CHANNEL,
        )
        assert deliv.read_evidence.status == "UNAVAILABLE"
        assert f"side_effect={wrong.value}" in deliv.read_evidence.missing_dimensions


@pytest.mark.parametrize("capability_key", tuple(TEXT_CAPABILITY_SIDE_EFFECTS))
def test_each_text_operation_rejects_mismatched_capability_key(capability_key: str) -> None:
    _, inbound_thread, reply_thread, delivered_thread = _seed_threads()
    expected = TEXT_CAPABILITY_SIDE_EFFECTS[capability_key]
    mismatched_key = _other_key(capability_key)
    caps = default_text_capabilities("WEB")
    caps[capability_key] = replace(caps[capability_key], capability_key=mismatched_key)

    summary = describe_channel_support("WEB", caps)
    adapter = _adapter("WEB", caps)
    expected_code = f"{capability_key.replace('.', '_')}_capability_key_mismatch"

    assert summary.supported_by_shared_contract is True
    assert adapter.capability_summary() == summary
    assert _gap_map(summary) == {expected_code: "capability"}

    with pytest.raises(CapabilityUnavailableError) as exc_info:
        adapter.ensure_capability(capability_key, expected)
    assert exc_info.value.capability_key == capability_key

    with pytest.raises(CapabilityUnavailableError) as exc_op:
        _invoke_formal_operation(
            capability_key, adapter, inbound_thread, reply_thread, delivered_thread
        )
    assert exc_op.value.capability_key == capability_key

    if capability_key == CAPABILITY_READ_RECEIPT:
        evidence = adapter.read_receipt_status_without_event()
        assert evidence.status == "UNAVAILABLE"
        assert f"capability_key={mismatched_key}" in evidence.missing_dimensions


def test_combined_dimension_key_and_side_effect_mismatches_are_all_reported() -> None:
    caps = default_text_capabilities("WEB")
    caps[CAPABILITY_READ_RECEIPT] = replace(
        caps[CAPABILITY_READ_RECEIPT],
        capability_key=CAPABILITY_INBOUND,
        authorization_state=AuthorizationState.REVOKED,
        side_effect=SideEffect.WRITE,
    )

    summary = describe_channel_support("WEB", caps)
    adapter = _adapter("WEB", caps)

    assert _gap_map(summary) == {
        "text_read_receipt_authorization_state_revoked": "account_availability",
        "text_read_receipt_capability_key_mismatch": "capability",
        "text_read_receipt_side_effect_write": "capability",
    }
    evidence = adapter.read_receipt_status_without_event()
    assert evidence.status == "UNAVAILABLE"
    assert evidence.missing_dimensions == (
        "authorization_state=REVOKED",
        f"capability_key={CAPABILITY_INBOUND}",
        "side_effect=WRITE",
    )


@pytest.mark.parametrize(
    ("field", "value", "expected_dim"),
    (
        ("support", SupportLevel.UNVERIFIED, "support=UNVERIFIED"),
        ("authorization_state", AuthorizationState.REVOKED, "authorization_state=REVOKED"),
        ("merchant_consent", MerchantConsentState.WITHDRAWN, "merchant_consent=WITHDRAWN"),
        (
            "operational_availability",
            OperationalAvailability.UNAVAILABLE,
            "operational_availability=UNAVAILABLE",
        ),
    ),
)
def test_four_dimension_failures_align_between_summary_and_operations(
    field: str, value: object, expected_dim: str
) -> None:
    _, inbound_thread, reply_thread, delivered_thread = _seed_threads()
    for capability_key, expected_side_effect in TEXT_CAPABILITY_SIDE_EFFECTS.items():
        caps = default_text_capabilities("WEB")
        caps[capability_key] = replace(caps[capability_key], **{field: value})
        adapter = _adapter("WEB", caps)
        summary = adapter.capability_summary()
        expected_code = f"{capability_key.replace('.', '_')}_{expected_dim.replace('=', '_').lower()}"

        assert _gap_map(summary) == {expected_code: "account_availability"}
        with pytest.raises(CapabilityUnavailableError) as exc_info:
            adapter.ensure_capability(capability_key, expected_side_effect)
        assert exc_info.value.capability_key == capability_key
        with pytest.raises(CapabilityUnavailableError):
            _invoke_formal_operation(
                capability_key, adapter, inbound_thread, reply_thread, delivered_thread
            )


def test_explicit_empty_table_ota_and_read_receipt_regressions() -> None:
    _, inbound_thread, reply_thread, delivered_thread = _seed_threads()

    empty_adapter = _adapter("WEB", {})
    empty_summary = empty_adapter.capability_summary()
    assert empty_summary.supported_by_shared_contract is True
    assert _gap_map(empty_summary) == {
        f"missing_{key.replace('.', '_')}": "capability"
        for key in TEXT_CAPABILITY_SIDE_EFFECTS
    }
    for key in TEXT_CAPABILITY_SIDE_EFFECTS:
        with pytest.raises(CapabilityUnavailableError) as exc_info:
            _invoke_formal_operation(
                key, empty_adapter, inbound_thread, reply_thread, delivered_thread
            )
        assert exc_info.value.capability_key == key
    empty_read = empty_adapter.read_receipt_status_without_event()
    assert empty_read.status == "UNAVAILABLE"
    assert "side_effect=WRITE" not in empty_read.missing_dimensions

    for ota_channel in ("BOOKING_COM", "OTA"):
        ota_summary = describe_channel_support(ota_channel, {})
        assert ota_summary.supported_by_shared_contract is False
        assert ota_summary.missing_items == OTA_MISSING_CAPABILITIES

    for channel_type in ("LINE", "EMAIL"):
        ch_adapter = _adapter(channel_type, default_text_capabilities(channel_type))
        assert _gap_map(ch_adapter.capability_summary()) == {
            "text_read_receipt_support_unsupported": "account_availability"
        }
        assert ch_adapter.read_receipt_status_without_event().status == "UNAVAILABLE"
        with pytest.raises(CapabilityUnavailableError) as exc_read:
            ch_adapter.ensure_text_capability(CAPABILITY_READ_RECEIPT)
        assert exc_read.value.capability_key == CAPABILITY_READ_RECEIPT

    revoked_web = _adapter(
        "WEB",
        default_text_capabilities("WEB", authorization_state=AuthorizationState.REVOKED),
    )
    assert revoked_web.read_receipt_status_without_event().status == "UNAVAILABLE"
    with pytest.raises(CapabilityUnavailableError):
        _invoke_formal_operation(
            CAPABILITY_READ_RECEIPT, revoked_web, inbound_thread, reply_thread, delivered_thread
        )
