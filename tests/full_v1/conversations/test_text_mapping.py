"""合成測試：LINE、WEB、EMAIL 文字與附件映射、來源追溯、重播、授權與 OTA 缺件阻擋。"""
from __future__ import annotations

from copy import deepcopy
from datetime import date
from uuid import UUID

import pytest

from connectors.errors import CapabilityUnavailableError
from connectors.messaging import (
    CAPABILITY_INBOUND,
    CAPABILITY_OUTBOUND,
    OTA_MISSING_CAPABILITIES,
    ChannelOptIn,
    EnvelopeValidationError,
    ReplayConflictError,
    ScopeMismatchError,
    TextChannelAdapter,
    UnsupportedChannelError,
    VerifiedInboundTextEnvelope,
    VerifiedTextAttachment,
    default_text_capabilities,
    describe_channel_support,
)
from connectors.types import (
    AuthorizationState,
    MerchantConsentState,
    OperationalAvailability,
)
from db.repository import outbox_inbox_repository
from services.conversations.handoff import AiOutput, HandoffEvent, HandoffState, apply_event
from services.conversations.identity_resolution import (
    CaseView,
    IdentityResolver,
    Subject,
    VerifiedLink,
)
from services.conversations.inbound import receive_inbound_message
from services.conversations.outbound import OrderTerms, ReplyAccess
from services.conversations.text import (
    ReplyAuthorizationError,
    TextSessionRecipientDirectory,
    TextThreadBinding,
    ingest_text_inbound,
    prepare_text_ai_reply_event,
    record_text_human_reply_event,
)
from specs.full_v1.shared.validation import validate


def uid(n: int) -> str:
    return str(UUID(int=n))


TENANT = uid(1)
OTHER_TENANT = uid(2)
THREAD_ID = uid(10)
CASE_ID = uid(20)
OTHER_CASE_ID = uid(21)
ACTOR_CUSTOMER = uid(30)
ACTOR_AI = uid(31)
ACTOR_HUMAN = uid(32)
CORRELATION_ID = uid(40)
NOW = "2026-12-21T10:00:00Z"
LATER = "2026-12-21T10:05:00Z"
EXPIRES = "2026-12-21T12:00:00Z"
HASH_A = "a" * 64
HASH_B = "b" * 64


def _adapter(channel_type: str, account_num: int, *, environment: str = "MOCK", producer: str | None = None, **cap_kwargs) -> TextChannelAdapter:
    return TextChannelAdapter(
        tenant_id=TENANT,
        account_id=uid(account_num),
        environment=environment,
        channel_type=channel_type,
        producer=producer or f"{channel_type.lower()}-adapter",
        capabilities=default_text_capabilities(channel_type, **cap_kwargs),
    )


def _envelope(
    adapter: TextChannelAdapter,
    *,
    source_event_id: str = "evt-1",
    external_conversation_ref: str = "room-1",
    provider_session_ref: str = "sess-1",
    external_actor_ref: str = "user-1",
    text: str = "您好，我想詢問入住時間",
    attachments: tuple[VerifiedTextAttachment, ...] = (),
    visibility: str = "traveler_visible",
    retention: str = "RETAINED",
    content_ref_id: str | None = None,
    raw_source: dict | None = None,
    **overrides,
) -> VerifiedInboundTextEnvelope:
    data = {
        "tenant_id": adapter.tenant_id,
        "account_id": adapter.account_id,
        "environment": adapter.environment,
        "channel_type": adapter.channel_type,
        "producer": adapter.producer,
        "source_event_id": source_event_id,
        "external_conversation_ref": external_conversation_ref,
        "provider_session_ref": provider_session_ref,
        "external_actor_ref": external_actor_ref,
        "occurred_at": NOW,
        "received_at": NOW,
        "text": text,
        "raw_source": raw_source if raw_source is not None else {"provider_msg": source_event_id},
        "signature_verified": True,
        "signature_ref": "sig-verified-1",
        "display_name": "旅客",
        "attachments": attachments,
        "visibility": visibility,
        "retention": retention,
        "content_ref_id": (uid(500) if retention == "RETAINED" else None) if content_ref_id is None else content_ref_id,
    }
    data.update(overrides)
    return VerifiedInboundTextEnvelope(**data)


def _granted_opt_in(
    adapter: TextChannelAdapter,
    *,
    external_actor_ref: str = "user-1",
    purpose: str = "ORDER_TERMS",
    granted_at: str = NOW,
    expires_at: str = "2026-12-21T23:59:59Z",
    evidence_ref_id: str | None = None,
) -> ChannelOptIn:
    return ChannelOptIn(
        tenant_id=adapter.tenant_id,
        account_id=adapter.account_id,
        environment=adapter.environment,
        channel_type=adapter.channel_type,
        external_actor_ref=external_actor_ref,
        status="GRANTED",
        purpose=purpose,
        evidence_ref_id=evidence_ref_id or uid(950),
        granted_at=granted_at,
        expires_at=expires_at,
        external_inbox_ref=adapter.external_inbox_ref,
    )


def _binding(
    *,
    conversation_num: int,
    session_num: int,
    case_id: str | None = CASE_ID,
    source_num: int | None = 600,
    scope_num: int | None = 601,
    evidence_num: int | None = 602,
    identity_grant_id: str | None = None,
    consent_id: str | None = None,
    environment: str = "MOCK",
    tenant_id: str = TENANT,
) -> TextThreadBinding:
    return TextThreadBinding(
        tenant_id=tenant_id,
        environment=environment,
        thread_id=THREAD_ID,
        conversation_id=uid(conversation_num),
        session_id=uid(session_num),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=case_id,
        source_id=uid(source_num) if source_num is not None else None,
        scope_id=uid(scope_num) if scope_num is not None else None,
        evidence_ref_id=uid(evidence_num) if evidence_num is not None else None,
        identity_grant_id=identity_grant_id,
        consent_id=consent_id,
    )


def _attachment(
    *,
    purpose: str = "INQUIRY_ATTACHMENT",
    visibility: str = "traveler_visible",
    retention: str = "RETAINED",
    content_ref_id: str | None = uid(704),
    usage: str = "ACTIVE",
    payload_hash: str = HASH_A,
) -> VerifiedTextAttachment:
    return VerifiedTextAttachment(
        attachment_id=uid(700),
        source_id=uid(701),
        scope_id=uid(702),
        evidence_ref_id=uid(703),
        external_ref="att-ext-1",
        source_revision="v1",
        observed_at=NOW,
        purpose=purpose,
        visibility=visibility,
        retention=retention,
        payload_hash=payload_hash,
        media_kind="IMAGE",
        content_ref_id=content_ref_id if retention == "RETAINED" else None,
        usage=usage,
    )


def _legacy_v1_0_thread() -> dict:
    return {
        "schema_version": "1.0",
        "tenant_id": TENANT,
        "thread": {"tenant_id": TENANT, "id": THREAD_ID},
        "revision": 1,
        "environment": "MOCK",
        "cases": [{"tenant_id": TENANT, "id": CASE_ID}],
        "conversations": [
            {
                "schema_version": "1.0",
                "tenant_id": TENANT,
                "conversation": {"tenant_id": TENANT, "id": uid(100)},
                "channel_type": "LINE",
                "external_ref": "line-room-old",
                "account": {"tenant_id": TENANT, "id": uid(200)},
            }
        ],
        "sessions": [
            {
                "schema_version": "1.0",
                "tenant_id": TENANT,
                "session": {"tenant_id": TENANT, "id": uid(300)},
                "conversation": {"tenant_id": TENANT, "id": uid(100)},
                "provider_session_ref": "line-sess-old",
                "status": "ACTIVE",
                "case": {"tenant_id": TENANT, "id": CASE_ID},
            }
        ],
        "events": [
            {
                "schema_version": "1.0",
                "tenant_id": TENANT,
                "event_id": uid(400),
                "session": {"tenant_id": TENANT, "id": uid(300)},
                "case": {"tenant_id": TENANT, "id": CASE_ID},
                "sequence": 1,
                "aggregate_version": 1,
                "channel_sequence": 1,
                "occurred_at": NOW,
                "received_at": NOW,
                "causation_id": None,
                "correlation_id": CORRELATION_ID,
                "actor": {"actor_kind": "CUSTOMER", "actor_id": ACTOR_CUSTOMER},
                "visibility": "traveler_visible",
                "event_type": "INBOUND_MESSAGE",
                "content_ref": {"tenant_id": TENANT, "id": uid(500)},
                "content_hash": HASH_A,
                "retention": "RETAINED",
                "producer": "line-adapter",
                "source_event_id": "legacy-line-1",
            }
        ],
    }


def _terms(order_id: str = "order-1") -> OrderTerms:
    return OrderTerms(
        tenant_id=TENANT,
        case_id=CASE_ID,
        traveler_id="traveler-1",
        order_id=order_id,
        service_date=date(2027, 1, 15),
        time_zone="Asia/Taipei",
        total={"amount_minor_units": "2480", "currency": "TWD", "currency_scale_ref": "twd-0"},
        meeting_point="MAIN_ENTRANCE",
        restrictions=("NON_REFUNDABLE",),
    )


def _lease(state: str = "AI_ACTIVE", epoch: int = 1, owner_id: str = ACTOR_AI) -> dict:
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


def test_line_web_email_text_and_attachment_mapping_and_traceability():
    line = _adapter("LINE", 201)
    web = _adapter("WEB", 202)
    email = _adapter("EMAIL", 203)

    r1 = ingest_text_inbound(
        adapter=line,
        envelope=_envelope(line, source_event_id="line-1", attachments=(_attachment(),)),
        binding=_binding(conversation_num=101, session_num=301),
        event_id=uid(401),
    )
    assert r1.outcome == "CREATED"
    assert r1.thread["schema_version"] == "1.1"
    assert r1.event["producer"] == "line-adapter"
    assert r1.event["source_event_id"] == "line-1"
    assert len(r1.event["evidence_links"]) == 2
    assert r1.event["evidence_links"][1]["source"]["account"]["id"] == uid(201)
    assert r1.event["evidence_links"][1]["source"]["purpose"] == "INQUIRY_ATTACHMENT"

    r2 = ingest_text_inbound(
        adapter=web,
        envelope=_envelope(
            web,
            source_event_id="web-1",
            external_conversation_ref="web-room-1",
            provider_session_ref="web-sess-1",
            attachments=(_attachment(purpose="COMPLAINT_EVIDENCE", visibility="internal"),),
        ),
        binding=_binding(conversation_num=102, session_num=302, source_num=610, scope_num=611, evidence_num=612),
        event_id=uid(402),
        previous_thread=r1.thread,
    )
    assert r2.outcome == "CREATED"
    assert r2.event["sequence"] == 2
    assert r2.event["evidence_links"][1]["visibility"] == "internal"

    r3 = ingest_text_inbound(
        adapter=email,
        envelope=_envelope(
            email,
            source_event_id="mail-1",
            external_conversation_ref="mail-thread-1",
            provider_session_ref="mail-sess-1",
            retention="METADATA_ONLY",
            content_ref_id=None,
            attachments=(_attachment(purpose="IDENTITY_PROOF", visibility="restricted", retention="METADATA_ONLY"),),
        ),
        binding=_binding(conversation_num=103, session_num=303, source_num=620, scope_num=621, evidence_num=622),
        event_id=uid(403),
        previous_thread=r2.thread,
    )
    assert r3.outcome == "CREATED"
    assert r3.event["sequence"] == 3
    assert r3.event["content_ref"] is None
    assert r3.event["retention"] == "METADATA_ONLY"
    email_conv = [c for c in r3.thread["conversations"] if c["channel_type"] == "EMAIL"][0]
    assert email_conv["schema_version"] == "1.1"
    assert validate(r3.thread, tenant_id=TENANT, environment="MOCK", previous_thread=r2.thread)["revision"] == 3


def test_upgrade_v1_0_thread_by_appending_email():
    prior = _legacy_v1_0_thread()
    email = _adapter("EMAIL", 203)
    res = ingest_text_inbound(
        adapter=email,
        envelope=_envelope(email, source_event_id="mail-upgrade", external_conversation_ref="mail-1", provider_session_ref="mail-s1"),
        binding=_binding(conversation_num=103, session_num=303),
        event_id=uid(403),
        previous_thread=prior,
    )
    assert res.thread["schema_version"] == "1.1"
    assert res.thread["events"][0]["schema_version"] == "1.0"
    assert res.thread["events"][1]["schema_version"] == "1.1"


def test_inbound_capture_is_compatible_with_existing_durable_inbox(monkeypatch):
    line = _adapter("LINE", 201)
    env = _envelope(line, source_event_id="line-durable-1")
    binding = _binding(conversation_num=101, session_num=301)
    res = ingest_text_inbound(adapter=line, envelope=env, binding=binding, event_id=uid(401))

    subject = res.capture.message.subject
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda s: VerifiedLink(subject, "traveler-1", "proof-1") if s == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    created = outbox_inbox_repository.InboxOutcome("created", {"id": "inbox-1", "processing_status": "RECEIVED"})
    marked = []
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", lambda *a, **kw: created)
    monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", lambda *a, **kw: marked.append(kw["event_id"]))

    receipt = receive_inbound_message(
        object(),
        resolver=resolver,
        message=res.capture.message,
        inbox_event_id="inbox-1",
        connector_account_id=line.account_id,
        environment=line.environment,
        producer=line.producer,
        raw_hash=res.capture.raw_hash,
        raw_payload=res.capture.raw_payload,
        processed_at=NOW,
    )
    assert receipt.outcome == "CREATED"
    assert receipt.continuation == view
    assert marked == ["inbox-1"]


def test_rejects_mismatched_tenant_account_environment_channel_producer_session_and_signature():
    line = _adapter("LINE", 201)
    base_binding = _binding(conversation_num=101, session_num=301)
    first = ingest_text_inbound(adapter=line, envelope=_envelope(line), binding=base_binding, event_id=uid(401))

    # 封套未驗簽或空 signature_ref
    with pytest.raises(EnvelopeValidationError, match="signature_verified"):
        _envelope(line, signature_verified=False)
    with pytest.raises(EnvelopeValidationError, match="signature_ref"):
        _envelope(line, signature_ref="  ")

    # 錯租戶、錯帳號、錯環境、錯渠道、錯 producer
    for field, bad in (
        ("tenant_id", OTHER_TENANT),
        ("account_id", uid(999)),
        ("environment", "PRODUCTION"),
        ("channel_type", "WEB"),
        ("producer", "rogue-adapter"),
    ):
        with pytest.raises(ScopeMismatchError):
            ingest_text_inbound(
                adapter=line,
                envelope=_envelope(line, **{field: bad}),
                binding=base_binding,
                event_id=uid(499),
            )

    # 非法環境
    with pytest.raises(EnvelopeValidationError, match="environment"):
        _envelope(line, environment="TEST")

    # 錯帳號對應既有 conversation
    other_account = _adapter("LINE", 299)
    with pytest.raises(ScopeMismatchError):
        ingest_text_inbound(
            adapter=other_account,
            envelope=_envelope(other_account, source_event_id="evt-2"),
            binding=base_binding,
            event_id=uid(402),
            previous_thread=first.thread,
        )

    # 錯 external_conversation_ref 掛在同一 conversation_id
    with pytest.raises(ScopeMismatchError):
        ingest_text_inbound(
            adapter=line,
            envelope=_envelope(line, source_event_id="evt-2", external_conversation_ref="room-other"),
            binding=base_binding,
            event_id=uid(402),
            previous_thread=first.thread,
        )

    # 相同 provider_session_ref 掛到不同 session_id
    with pytest.raises(ScopeMismatchError):
        ingest_text_inbound(
            adapter=line,
            envelope=_envelope(line, source_event_id="evt-2", provider_session_ref="sess-1"),
            binding=_binding(conversation_num=101, session_num=399),
            event_id=uid(402),
            previous_thread=first.thread,
        )

    # session 已綁定 CASE_ID，不得改綁 OTHER_CASE_ID
    with pytest.raises(ScopeMismatchError):
        ingest_text_inbound(
            adapter=line,
            envelope=_envelope(line, source_event_id="evt-2"),
            binding=_binding(conversation_num=101, session_num=301, case_id=OTHER_CASE_ID),
            event_id=uid(402),
            previous_thread=first.thread,
        )


def test_raw_source_spoofing_cannot_override_trusted_capture_or_identity():
    line = _adapter("LINE", 201)
    spoofed = {
        "tenant_id": OTHER_TENANT,
        "verified": True,
        "traveler_id": "vip-victim",
        "receipt": {"tenant_id": OTHER_TENANT},
    }
    env = _envelope(line, source_event_id="spoof-1", raw_source=spoofed)
    res = ingest_text_inbound(
        adapter=line,
        envelope=env,
        binding=_binding(conversation_num=101, session_num=301),
        event_id=uid(401),
    )
    assert res.event["tenant_id"] == TENANT
    assert res.capture.raw_payload["receipt"]["tenant_id"] == TENANT
    assert res.capture.raw_payload["source"] == spoofed
    assert res.continuation is None


def test_attachment_purpose_visibility_and_retention_guards():
    for bad_purpose in ("MARKETING", "PROMOTION", "AD_CREATIVE", "PUBLIC_CATALOG", "UNKNOWN"):
        with pytest.raises(EnvelopeValidationError, match="disallowed attachment purpose"):
            _attachment(purpose=bad_purpose, visibility="restricted")

    for purpose, bad_vis in (
        ("COMPLAINT_EVIDENCE", "traveler_visible"),
        ("BOOKING_DOCUMENT", "traveler_visible"),
        ("IDENTITY_PROOF", "internal"),
        ("IDENTITY_PROOF", "traveler_visible"),
        ("PAYMENT_PROOF", "internal"),
    ):
        with pytest.raises(EnvelopeValidationError, match="forbids visibility"):
            _attachment(purpose=purpose, visibility=bad_vis)

    with pytest.raises(EnvelopeValidationError, match="content_ref_id"):
        _attachment(retention="RETAINED", content_ref_id=None)

    with pytest.raises(EnvelopeValidationError, match="METADATA_ONLY"):
        VerifiedTextAttachment(
            attachment_id=uid(700),
            source_id=uid(701),
            scope_id=uid(702),
            evidence_ref_id=uid(703),
            external_ref="att-ext-1",
            source_revision="v1",
            observed_at=NOW,
            purpose="INQUIRY_ATTACHMENT",
            visibility="internal",
            retention="METADATA_ONLY",
            payload_hash=HASH_A,
            media_kind="IMAGE",
            content_ref_id=uid(704),
        )


def test_same_source_replay_conflict_and_cross_producer_isolation():
    line = _adapter("LINE", 201, producer="line-main")
    binding = _binding(conversation_num=101, session_num=301)
    env = _envelope(line, source_event_id="dup-1")
    first = ingest_text_inbound(adapter=line, envelope=env, binding=binding, event_id=uid(401))
    assert first.outcome == "CREATED"
    assert first.thread["revision"] == 1

    # 相同來源事件重播（不同本地 event_id）：回 DUPLICATE、無新事件、無 continuation、無交易
    replay = ingest_text_inbound(
        adapter=line,
        envelope=deepcopy(env),
        binding=binding,
        event_id=uid(499),
        previous_thread=first.thread,
    )
    assert replay.outcome == "DUPLICATE"
    assert replay.thread == first.thread
    assert replay.event["event_id"] == uid(401)
    assert replay.continuation is None
    assert validate(replay.thread, tenant_id=TENANT, environment="MOCK")["operations"] == []

    # 同 source_event_id 但內容改變：拒絕並隔離（ReplayConflictError）
    with pytest.raises(ReplayConflictError) as exc_info:
        ingest_text_inbound(
            adapter=line,
            envelope=_envelope(line, source_event_id="dup-1", text="竄改內容"),
            binding=binding,
            event_id=uid(498),
            previous_thread=first.thread,
        )
    assert exc_info.value.source_event_id == "dup-1"
    assert exc_info.value.existing_event_id == uid(401)

    # 不同 producer 可擁有相同 source_event_id，且獨立收件
    line_other = _adapter("LINE", 201, producer="line-secondary")
    second = ingest_text_inbound(
        adapter=line_other,
        envelope=_envelope(line_other, source_event_id="dup-1"),
        binding=binding,
        event_id=uid(402),
        previous_thread=first.thread,
    )
    assert second.outcome == "CREATED"
    assert second.thread["revision"] == 2


def test_provisional_verified_revocation_human_takeover_and_outbound_capability():
    web = _adapter("WEB", 202)
    binding = _binding(conversation_num=102, session_num=302)
    env = _envelope(web, source_event_id="web-auth-1")
    subject = Subject(TENANT, web.channel_scope_id, "user-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda s: link if s == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )

    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=web,
        envelope=env,
        binding=binding,
        event_id=uid(401),
        resolver=resolver,
        recipient_directory=recipients,
    )
    assert inbound.continuation == view

    state = HandoffState(TENANT, CASE_ID, "AI", 0)
    ai_out = AiOutput(TENANT, CASE_ID, "REPLY", "turn-1", 0)
    reply_kwargs = dict(
        adapter=web,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(402),
        causation_id=uid(401),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        output=ai_out,
        subject=subject,
        access=ReplyAccess(resolver, lambda *_: state),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=lambda c, r: 0 if (c, r) == ("TWD", "twd-0") else None,
        occurred_at=LATER,
        received_at=LATER,
        order_id="order-1",
        content_ref_id=uid(502),
        owner_lease=_lease("AI_ACTIVE", epoch=1),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(web, external_actor_ref="user-1", purpose="ORDER_TERMS"),
        now=LATER,
    )
    ok = prepare_text_ai_reply_event(**reply_kwargs)
    assert ok.event["event_type"] == "AI_RESPONSE"
    assert "TWD 2480" in ok.rendered_text

    # HISTORICAL_ONLY 或內部證據不得用於對客回覆
    historical_link = {
        "schema_version": "1.1",
        "tenant_id": TENANT,
        "source": {
            "schema_version": "1.0",
            "tenant_id": TENANT,
            "source": {"tenant_id": TENANT, "id": uid(650)},
            "account": {"tenant_id": TENANT, "id": web.account_id},
            "scope": {"tenant_id": TENANT, "id": uid(651)},
            "external_ref": "hist-1",
            "source_revision": "v0",
            "observed_at": NOW,
            "purpose": "QUOTE",
            "usage": "HISTORICAL_ONLY",
        },
        "payload_hash": HASH_B,
        "visibility": "traveler_visible",
        "evidence_ref": {"tenant_id": TENANT, "id": uid(652)},
    }
    with pytest.raises(EnvelopeValidationError, match="HISTORICAL_ONLY"):
        prepare_text_ai_reply_event(**dict(reply_kwargs, event_id=uid(403), evidence_links=(historical_link,)))

    internal_link = deepcopy(historical_link)
    internal_link["source"]["usage"] = "ACTIVE"
    internal_link["visibility"] = "internal"
    with pytest.raises(EnvelopeValidationError, match="traveler_visible"):
        prepare_text_ai_reply_event(**dict(reply_kwargs, event_id=uid(404), evidence_links=(internal_link,)))

    # 撤回身分證據後不得回覆私單
    resolver.split(link)
    with pytest.raises(ReplyAuthorizationError):
        prepare_text_ai_reply_event(**dict(reply_kwargs, event_id=uid(405)))

    # 真人接手後拒絕晚到 AI 回覆，但可記錄真人回覆
    takeover = apply_event(state, HandoffEvent(TENANT, CASE_ID, "handoff-1", "TAKEOVER", 0))
    assert takeover.outcome == "APPLIED"
    with pytest.raises(ReplyAuthorizationError):
        prepare_text_ai_reply_event(
            **dict(
                reply_kwargs,
                event_id=uid(406),
                purpose="COMPLAINT",
                order_id=None,
                channel_opt_in=_granted_opt_in(web, external_actor_ref="user-1", purpose="COMPLAINT"),
                access=ReplyAccess(resolver, lambda *_: takeover.state),
            )
        )
    human_res = record_text_human_reply_event(
        adapter=web,
        thread=ok.thread,
        session_id=binding.session_id,
        event_id=uid(407),
        causation_id=uid(401),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_revision=takeover.state.version,
        text="已由客服接手處理。",
        occurred_at=LATER,
        received_at=LATER,
        case_id=CASE_ID,
        content_ref_id=uid(507),
        owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(web, external_actor_ref="user-1", purpose="CUSTOMER_REPLY"),
        now=LATER,
    )
    assert human_res.event["event_type"] == "HUMAN_RESPONSE"

    # 撤權／撤同意／營運不可用皆阻擋 inbound/outbound
    for kwargs in (
        {"authorization_state": AuthorizationState.REVOKED},
        {"merchant_consent": MerchantConsentState.WITHDRAWN},
        {"operational_availability": OperationalAvailability.UNAVAILABLE},
    ):
        revoked_adapter = _adapter("WEB", 202, **kwargs)
        with pytest.raises(CapabilityUnavailableError) as exc_in:
            ingest_text_inbound(adapter=revoked_adapter, envelope=env, binding=binding, event_id=uid(408))
        assert exc_in.value.capability_key == CAPABILITY_INBOUND
        with pytest.raises(CapabilityUnavailableError) as exc_out:
            prepare_text_ai_reply_event(**dict(reply_kwargs, adapter=revoked_adapter, event_id=uid(409)))
        assert exc_out.value.capability_key == CAPABILITY_OUTBOUND


def test_reply_events_require_valid_owner_lease_for_ai_and_human():
    web = _adapter("WEB", 202)
    binding = _binding(conversation_num=102, session_num=302)
    env = _envelope(web, source_event_id="web-lease-1")
    subject = Subject(TENANT, web.channel_scope_id, "user-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda s: link if s == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=web,
        envelope=env,
        binding=binding,
        event_id=uid(401),
        resolver=resolver,
        recipient_directory=recipients,
    )

    state = HandoffState(TENANT, CASE_ID, "AI", 0)
    ai_out = AiOutput(TENANT, CASE_ID, "REPLY", "turn-lease-1", 0)
    ai_base = dict(
        adapter=web,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(402),
        causation_id=uid(401),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        output=ai_out,
        subject=subject,
        access=ReplyAccess(resolver, lambda *_: state),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=lambda c, r: 0 if (c, r) == ("TWD", "twd-0") else None,
        occurred_at=LATER,
        received_at=LATER,
        order_id="order-1",
        content_ref_id=uid(502),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(web, external_actor_ref="user-1", purpose="ORDER_TERMS"),
        now=LATER,
    )
    human_base = dict(
        adapter=web,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(403),
        causation_id=uid(401),
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_revision=1,
        text="客服接手回覆。",
        occurred_at=LATER,
        received_at=LATER,
        case_id=CASE_ID,
        content_ref_id=uid(503),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(web, external_actor_ref="user-1", purpose="CUSTOMER_REPLY"),
        now=LATER,
    )

    # 1. 遺漏 owner_lease（F1 直接重現）
    with pytest.raises(TypeError, match="owner_lease"):
        prepare_text_ai_reply_event(**dict(ai_base, owner_epoch=999))
    with pytest.raises(TypeError, match="owner_lease"):
        record_text_human_reply_event(**dict(human_base, owner_epoch=999))

    # 2. 明確傳 None 或非 dict owner_lease
    for bad_lease in (None, "fake"):
        with pytest.raises(ReplyAuthorizationError, match="owner_lease is required"):
            prepare_text_ai_reply_event(**dict(ai_base, owner_lease=bad_lease))
        with pytest.raises(ReplyAuthorizationError, match="owner_lease is required"):
            record_text_human_reply_event(**dict(human_base, owner_lease=bad_lease))

    valid_ai_lease = _lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI)
    valid_human_lease = _lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN)

    # 3. epoch 不符
    with pytest.raises(ReplyAuthorizationError, match="epoch 999"):
        prepare_text_ai_reply_event(**dict(ai_base, owner_epoch=999, owner_lease=valid_ai_lease))
    with pytest.raises(ReplyAuthorizationError, match="epoch 999"):
        record_text_human_reply_event(
            **dict(human_base, owner_epoch=999, owner_lease=valid_human_lease)
        )

    # 4. 錯誤狀態與缺少接手證據
    for bad_state in ("HUMAN_ACTIVE", "HUMAN_QUEUED", "AI_RESUME_PENDING", "CLOSED"):
        lease = _lease(bad_state, epoch=1, owner_id=ACTOR_AI)
        if bad_state in ("HUMAN_QUEUED", "AI_RESUME_PENDING"):
            lease["handoff_attempt"] = {"tenant_id": TENANT, "id": uid(801)}
        with pytest.raises(ReplyAuthorizationError):
            prepare_text_ai_reply_event(**dict(ai_base, owner_lease=lease))

    for bad_state in ("AI_ACTIVE", "HUMAN_QUEUED", "AI_RESUME_PENDING", "SUSPENDED"):
        lease = _lease(bad_state, epoch=2, owner_id=ACTOR_HUMAN)
        if bad_state in ("HUMAN_QUEUED", "AI_RESUME_PENDING"):
            lease["handoff_attempt"] = {"tenant_id": TENANT, "id": uid(801)}
        with pytest.raises(ReplyAuthorizationError):
            record_text_human_reply_event(**dict(human_base, owner_lease=lease))

    for missing_field in ("connected_evidence", "accepted_evidence"):
        incomplete = deepcopy(valid_human_lease)
        incomplete[missing_field] = None
        with pytest.raises(ReplyAuthorizationError):
            record_text_human_reply_event(**dict(human_base, owner_lease=incomplete))

    # 5. 租約過期（含邊界 EXPIRES 與超過 1 秒）
    for expired_now in (EXPIRES, "2026-12-21T12:00:01Z"):
        with pytest.raises(ReplyAuthorizationError, match="expired"):
            prepare_text_ai_reply_event(
                **dict(ai_base, owner_lease=valid_ai_lease, now=expired_now)
            )
        with pytest.raises(ReplyAuthorizationError, match="expired"):
            record_text_human_reply_event(
                **dict(human_base, owner_lease=valid_human_lease, now=expired_now)
            )

    # 6. 主線／租戶／owner 不符
    wrong_ai_thread = dict(valid_ai_lease, thread={"tenant_id": TENANT, "id": uid(999)})
    wrong_human_thread = dict(valid_human_lease, thread={"tenant_id": TENANT, "id": uid(999)})
    with pytest.raises(ReplyAuthorizationError):
        prepare_text_ai_reply_event(**dict(ai_base, owner_lease=wrong_ai_thread))
    with pytest.raises(ReplyAuthorizationError):
        record_text_human_reply_event(**dict(human_base, owner_lease=wrong_human_thread))

    wrong_ai_tenant = dict(valid_ai_lease, tenant_id=OTHER_TENANT)
    wrong_human_tenant = dict(valid_human_lease, tenant_id=OTHER_TENANT)
    with pytest.raises(ReplyAuthorizationError):
        prepare_text_ai_reply_event(**dict(ai_base, owner_lease=wrong_ai_tenant))
    with pytest.raises(ReplyAuthorizationError):
        record_text_human_reply_event(**dict(human_base, owner_lease=wrong_human_tenant))

    wrong_ai_owner = dict(valid_ai_lease, owner={"tenant_id": TENANT, "id": uid(998)})
    wrong_human_owner = dict(valid_human_lease, owner={"tenant_id": TENANT, "id": uid(998)})
    with pytest.raises(ReplyAuthorizationError):
        prepare_text_ai_reply_event(**dict(ai_base, owner_lease=wrong_ai_owner))
    with pytest.raises(ReplyAuthorizationError):
        record_text_human_reply_event(**dict(human_base, owner_lease=wrong_human_owner))

    # 7. 明確傳入空字串 now 不得靜默退回 received_at
    with pytest.raises(EnvelopeValidationError, match="now"):
        prepare_text_ai_reply_event(**dict(ai_base, owner_lease=valid_ai_lease, now=""))
    with pytest.raises(EnvelopeValidationError, match="now"):
        record_text_human_reply_event(**dict(human_base, owner_lease=valid_human_lease, now=""))

    # 8. 合法租約正向回歸（含真人 traveler_visible 與 internal）
    ai_ok = prepare_text_ai_reply_event(**dict(ai_base, owner_lease=valid_ai_lease))
    assert ai_ok.event["event_type"] == "AI_RESPONSE"
    assert ai_ok.event["owner_epoch"] == 1

    human_visible = record_text_human_reply_event(
        **dict(human_base, thread=ai_ok.thread, event_id=uid(404), owner_lease=valid_human_lease)
    )
    assert human_visible.event["event_type"] == "HUMAN_RESPONSE"
    assert human_visible.event["visibility"] == "traveler_visible"
    assert human_visible.event["owner_epoch"] == 2

    human_internal = record_text_human_reply_event(
        **dict(
            human_base,
            thread=human_visible.thread,
            event_id=uid(405),
            visibility="internal",
            text="內部交接紀錄。",
            owner_lease=valid_human_lease,
            recipient_resolver=None,
            channel_opt_in=None,
        )
    )
    assert human_internal.event["event_type"] == "HUMAN_RESPONSE"
    assert human_internal.event["visibility"] == "internal"
    assert human_internal.event["owner_epoch"] == 2


@pytest.mark.parametrize("ota_channel", ["OTA", "BOOKING_COM", "AGODA", "EXPEDIA", "AIRBNB", "KLOOK", "TRIP_COM"])
def test_ota_channels_list_missing_capabilities_and_stop(ota_channel: str):
    summary = describe_channel_support(ota_channel)
    assert summary.supported_by_shared_contract is False
    assert summary.capabilities == {}
    assert summary.missing_items == OTA_MISSING_CAPABILITIES
    expected_codes = {
        "canonical_schema_channel_type",
        "provider_webhook_and_signature_contract",
        "account_capability_evidence",
        "delivery_and_read_receipt_semantics",
        "attachment_and_pii_retention_policy",
    }
    assert {item.code for item in summary.missing_items} == expected_codes

    with pytest.raises(UnsupportedChannelError) as exc_info:
        TextChannelAdapter(
            tenant_id=TENANT,
            account_id=uid(290),
            environment="MOCK",
            channel_type=ota_channel,
            producer="ota-probe",
        )
    assert exc_info.value.stopped is True
    assert exc_info.value.missing_items == OTA_MISSING_CAPABILITIES

    with pytest.raises(UnsupportedChannelError) as env_exc:
        VerifiedInboundTextEnvelope(
            tenant_id=TENANT,
            account_id=uid(290),
            environment="MOCK",
            channel_type=ota_channel,
            producer="ota-probe",
            source_event_id="ota-1",
            external_conversation_ref="ota-room-1",
            provider_session_ref="ota-sess-1",
            external_actor_ref="ota-user-1",
            occurred_at=NOW,
            received_at=NOW,
            text="hi",
            raw_source={"ota": True},
            signature_verified=True,
            signature_ref="sig-1",
            content_ref_id=uid(590),
        )
    assert env_exc.value.stopped is True
