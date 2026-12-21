"""合成測試（[text_mapping]）：webhook 簽章驗真、外部 inbox、opt-in、讀取權限與撤銷。"""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Any

import pytest

from connectors.errors import CapabilityUnavailableError
from connectors.messaging import (
    OTA_MISSING_CAPABILITIES,
    ChannelOptIn,
    ChannelOptInError,
    EnvelopeValidationError,
    RawWebhookRequest,
    ReplayConflictError,
    ScopeMismatchError,
    SignatureVerificationError,
    SignedTextWebhookVerifier,
    TextChannelAdapter,
    UnsupportedChannelError,
    WebhookAccountConfig,
    check_channel_opt_in,
    compute_webhook_signature,
    default_text_capabilities,
)
from services.conversations.handoff import AiOutput, HandoffState
from services.conversations.identity_resolution import (
    CaseView,
    IdentityResolver,
    Subject,
    VerifiedLink,
)
from services.conversations.outbound import ReplyAccess
from services.conversations.text import (
    TextThreadBinding,
    apply_text_delivery_receipt,
    ingest_text_inbound,
    prepare_text_ai_reply_event,
    record_text_human_reply_event,
)
from services.conversations.timeline_projection import (
    TimelineAccessError,
    ViewerAccess,
    project_workbench_timeline,
)
from tests.full_v1.conversations.test_text_mapping import (
    ACTOR_AI,
    ACTOR_CUSTOMER,
    ACTOR_HUMAN,
    CASE_ID,
    CORRELATION_ID,
    EXPIRES,
    HASH_A,
    LATER,
    NOW,
    OTHER_TENANT,
    TENANT,
    _lease,
    _terms,
    uid,
)


SYNTHETIC_SECRET = "fixture-hmac-key-not-a-real-credential-01"
ALT_SECRET = "fixture-hmac-key-not-a-real-credential-02"


def _signed_headers(
    channel_type: str,
    raw_body: bytes,
    *,
    secret: str = SYNTHETIC_SECRET,
    timestamp: str | None = NOW,
) -> dict[str, str]:
    sig = compute_webhook_signature(
        channel_type,
        signing_secret=secret,
        raw_body=raw_body,
        timestamp=timestamp if channel_type != "LINE" else None,
    )
    if channel_type == "LINE":
        headers = {"X-Line-Signature": sig}
        if timestamp is not None:
            headers["X-Line-Timestamp"] = timestamp
        return headers
    if channel_type == "WEB":
        headers = {"X-Webhook-Signature": sig}
        if timestamp is not None:
            headers["X-Webhook-Timestamp"] = timestamp
        return headers
    headers = {"X-Email-Signature": sig}
    if timestamp is not None:
        headers["X-Email-Timestamp"] = timestamp
    return headers


def _inbox_adapter(
    channel_type: str,
    account_num: int,
    *,
    external_inbox_ref: str | None = None,
    **cap_kwargs: Any,
) -> TextChannelAdapter:
    return TextChannelAdapter(
        tenant_id=TENANT,
        account_id=uid(account_num),
        environment="MOCK",
        channel_type=channel_type,
        producer=f"{channel_type.lower()}-webhook",
        capabilities=default_text_capabilities(channel_type, **cap_kwargs),
        external_inbox_ref=external_inbox_ref or f"inbox-{channel_type.lower()}-{account_num}",
    )


def _inbound_body(
    *,
    source_event_id: str = "wh-evt-1",
    external_conversation_ref: str = "conv-ext-1",
    provider_session_ref: str = "sess-ext-1",
    external_actor_ref: str = "actor-ext-1",
    external_inbox_ref: str | None = None,
    text: str = "請問週六還有空房嗎？",
    content_ref_id: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "source_event_id": source_event_id,
        "external_conversation_ref": external_conversation_ref,
        "provider_session_ref": provider_session_ref,
        "external_actor_ref": external_actor_ref,
        "occurred_at": NOW,
        "text": text,
        "display_name": " synthetic-guest ",
        "content_ref_id": content_ref_id or uid(900),
    }
    if external_inbox_ref is not None:
        body["external_inbox_ref"] = external_inbox_ref
    body.update(extra)
    return body


def _opt_in(
    adapter: TextChannelAdapter,
    *,
    external_actor_ref: str = "actor-ext-1",
    purpose: str = "ORDER_TERMS",
    status: str = "GRANTED",
    granted_at: str | None = NOW,
    expires_at: str | None = EXPIRES,
    revoked_at: str | None = None,
    evidence_ref_id: str | None = None,
    external_inbox_ref: str | None = None,
    **overrides: Any,
) -> ChannelOptIn:
    data: dict[str, Any] = {
        "tenant_id": adapter.tenant_id,
        "account_id": adapter.account_id,
        "environment": adapter.environment,
        "channel_type": adapter.channel_type,
        "external_actor_ref": external_actor_ref,
        "status": status,
        "purpose": purpose,
        "evidence_ref_id": (
            uid(950) if status == "GRANTED" and evidence_ref_id is None else evidence_ref_id
        ),
        "granted_at": granted_at,
        "expires_at": expires_at,
        "revoked_at": revoked_at,
        "external_inbox_ref": (
            adapter.external_inbox_ref if external_inbox_ref is None else external_inbox_ref
        ),
    }
    data.update(overrides)
    return ChannelOptIn(**data)


def _scale_twd(currency: str, revision: str) -> int | None:
    return 0 if (currency, revision) == ("TWD", "twd-0") else None


@pytest.mark.parametrize(
    ("channel_type", "account_num"),
    [("LINE", 201), ("WEB", 202), ("EMAIL", 203)],
)
def test_signed_webhook_verifies_raw_body_and_binds_external_inbox(
    channel_type: str, account_num: int
) -> None:
    adapter = _inbox_adapter(channel_type, account_num)
    route_key = f"route-{channel_type.lower()}"
    cfg = WebhookAccountConfig(
        route_key=route_key,
        adapter=adapter,
        signing_secret=SYNTHETIC_SECRET,
        max_clock_skew_seconds=300,
        require_timestamp=(channel_type != "LINE"),
    )
    assert SYNTHETIC_SECRET not in repr(cfg)

    binding = TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=uid(10),
        conversation_id=uid(100 + account_num),
        session_id=uid(300 + account_num),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
    )
    verifier = SignedTextWebhookVerifier(
        {route_key: cfg},
        resolve_binding=lambda _a, _e: binding,
        clock=lambda: NOW,
    )
    payload = _inbound_body(external_inbox_ref=adapter.external_inbox_ref)
    raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = RawWebhookRequest(
        channel_type=channel_type,
        route_key=route_key,
        headers=_signed_headers(channel_type, raw_body),
        raw_body=raw_body,
        received_at=NOW,
    )

    verified_ingress = verifier.verify_inbound(request)
    assert verified_ingress.connector_account_id == adapter.account_id
    assert verified_ingress.envelope.signature_verified is True
    assert verified_ingress.envelope.external_inbox_ref == adapter.external_inbox_ref
    assert SYNTHETIC_SECRET not in verified_ingress.envelope.signature_ref

    first = ingest_text_inbound(
        adapter=verified_ingress.adapter,
        envelope=verified_ingress.envelope,
        binding=verified_ingress.binding,
        event_id=uid(701),
    )
    assert first.outcome == "CREATED"
    assert first.capture.raw_payload["receipt"]["external_inbox_ref"] == adapter.external_inbox_ref

    # 重送相同來源事件只回 DUPLICATE，不追加事件
    replay = ingest_text_inbound(
        adapter=verified_ingress.adapter,
        envelope=verified_ingress.envelope,
        binding=verified_ingress.binding,
        event_id=uid(702),
        previous_thread=first.thread,
    )
    assert replay.outcome == "DUPLICATE"
    assert replay.continuation is None
    assert replay.thread == first.thread

    # 同來源鍵改變內容必須拋 ReplayConflictError
    changed_payload = _inbound_body(
        external_inbox_ref=adapter.external_inbox_ref,
        text="遭到竄改的內容",
    )
    changed_body = json.dumps(changed_payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    changed_req = RawWebhookRequest(
        channel_type=channel_type,
        route_key=route_key,
        headers=_signed_headers(channel_type, changed_body),
        raw_body=changed_body,
        received_at=NOW,
    )
    _, changed_env = verifier.verify_inbound_envelope(changed_req, now=NOW)
    with pytest.raises(ReplayConflictError):
        ingest_text_inbound(
            adapter=adapter,
            envelope=changed_env,
            binding=binding,
            event_id=uid(703),
            previous_thread=first.thread,
        )


def test_signed_webhook_rejects_bad_signature_tamper_skew_wrong_account_and_spoof() -> None:
    adapter = _inbox_adapter("WEB", 202, external_inbox_ref="inbox-web-primary")
    cfg = WebhookAccountConfig(
        route_key="web-primary",
        adapter=adapter,
        signing_secret=SYNTHETIC_SECRET,
        max_clock_skew_seconds=120,
        require_timestamp=True,
    )
    verifier = SignedTextWebhookVerifier({"web-primary": cfg})
    base_payload = _inbound_body(external_inbox_ref="inbox-web-primary")
    raw_body = json.dumps(base_payload, separators=(",", ":")).encode("utf-8")
    good_headers = _signed_headers("WEB", raw_body)

    # 1. 錯誤密鑰（錯誤訊息不得洩漏 secret）
    wrong_secret_req = RawWebhookRequest(
        channel_type="WEB",
        route_key="web-primary",
        headers=_signed_headers("WEB", raw_body, secret=ALT_SECRET),
        raw_body=raw_body,
        received_at=NOW,
    )
    with pytest.raises(SignatureVerificationError) as exc_info:
        verifier.verify_inbound_envelope(wrong_secret_req, now=NOW)
    assert SYNTHETIC_SECRET not in str(exc_info.value)
    assert ALT_SECRET not in str(exc_info.value)

    # 2. 竄改原始位元組（即使 JSON 語意相近也不得通過）
    tampered_body = raw_body + b" "
    tampered_req = RawWebhookRequest(
        channel_type="WEB",
        route_key="web-primary",
        headers=good_headers,
        raw_body=tampered_body,
        received_at=NOW,
    )
    with pytest.raises(SignatureVerificationError):
        verifier.verify_inbound_envelope(tampered_req, now=NOW)

    # 3. 缺少簽章標頭
    with pytest.raises(SignatureVerificationError):
        verifier.verify_inbound_envelope(
            RawWebhookRequest(
                channel_type="WEB",
                route_key="web-primary",
                headers={"X-Webhook-Timestamp": NOW},
                raw_body=raw_body,
                received_at=NOW,
            ),
            now=NOW,
        )

    # 4. 缺少時間戳（require_timestamp=True）
    with pytest.raises(SignatureVerificationError):
        verifier.verify_inbound_envelope(
            RawWebhookRequest(
                channel_type="WEB",
                route_key="web-primary",
                headers=_signed_headers("WEB", raw_body, timestamp=None),
                raw_body=raw_body,
                received_at=NOW,
            ),
            now=NOW,
        )

    # 5. 時間戳超出容許偏移（重放攻擊）
    stale_headers = _signed_headers("WEB", raw_body, timestamp="2026-12-21T09:50:00Z")
    with pytest.raises(SignatureVerificationError, match="skew"):
        verifier.verify_inbound_envelope(
            RawWebhookRequest(
                channel_type="WEB",
                route_key="web-primary",
                headers=stale_headers,
                raw_body=raw_body,
                received_at=NOW,
            ),
            now=NOW,
        )

    # 6. 未知路由與錯渠道
    with pytest.raises(SignatureVerificationError, match="unknown"):
        verifier.verify_inbound_envelope(
            RawWebhookRequest(
                channel_type="WEB",
                route_key="unknown-route",
                headers=good_headers,
                raw_body=raw_body,
                received_at=NOW,
            ),
            now=NOW,
        )
    with pytest.raises(ScopeMismatchError, match="channel"):
        verifier.verify_inbound_envelope(
            RawWebhookRequest(
                channel_type="EMAIL",
                route_key="web-primary",
                headers=_signed_headers("EMAIL", raw_body),
                raw_body=raw_body,
                received_at=NOW,
            ),
            now=NOW,
        )

    # 7. payload 自稱 signature_verified=true 但未驗簽，仍遭拒絕
    spoof_payload = dict(base_payload, signature_verified=True)
    spoof_body = json.dumps(spoof_payload, separators=(",", ":")).encode("utf-8")
    with pytest.raises(SignatureVerificationError):
        verifier.verify_inbound_envelope(
            RawWebhookRequest(
                channel_type="WEB",
                route_key="web-primary",
                headers={},
                raw_body=spoof_body,
                received_at=NOW,
            ),
            now=NOW,
        )

    # 8. 已驗簽但 payload 自稱錯 tenant / account / external_inbox_ref 一律拒絕
    for mismatch in (
        {"tenant_id": OTHER_TENANT},
        {"account_id": uid(999)},
        {"environment": "PRODUCTION"},
        {"channel_type": "LINE"},
        {"producer": "evil-producer"},
        {"external_inbox_ref": "inbox-other"},
    ):
        bad_payload = dict(base_payload, **mismatch)
        bad_body = json.dumps(bad_payload, separators=(",", ":")).encode("utf-8")
        with pytest.raises(ScopeMismatchError):
            verifier.verify_inbound_envelope(
                RawWebhookRequest(
                    channel_type="WEB",
                    route_key="web-primary",
                    headers=_signed_headers("WEB", bad_body),
                    raw_body=bad_body,
                    received_at=NOW,
                ),
                now=NOW,
            )

    # 9. OTA 渠道在建構原始請求時即列出缺件並停止
    with pytest.raises(UnsupportedChannelError) as ota_exc:
        RawWebhookRequest(
            channel_type="BOOKING_COM",
            route_key="ota-route",
            headers={},
            raw_body=b"{}",
            received_at=NOW,
        )
    assert ota_exc.value.missing_items == OTA_MISSING_CAPABILITIES
    assert ota_exc.value.stopped is True


def test_signed_delivery_receipt_webhook_and_read_capability_boundary() -> None:
    web = _inbox_adapter("WEB", 202)
    line = _inbox_adapter("LINE", 201)
    verifier = SignedTextWebhookVerifier(
        {
            "web": WebhookAccountConfig("web", web, SYNTHETIC_SECRET, require_timestamp=True),
            "line": WebhookAccountConfig("line", line, SYNTHETIC_SECRET),
        }
    )

    def _run_inbound_and_reply(adapter: TextChannelAdapter, route: str, conv_num: int, sess_num: int):
        binding = TextThreadBinding(
            tenant_id=TENANT,
            environment="MOCK",
            thread_id=uid(10),
            conversation_id=uid(conv_num),
            session_id=uid(sess_num),
            actor_id=ACTOR_CUSTOMER,
            correlation_id=CORRELATION_ID,
            case_id=CASE_ID,
        )
        raw_in = json.dumps(
            _inbound_body(
                source_event_id=f"{route}-in-1",
                external_conversation_ref=f"ext-{route}",
                provider_session_ref=f"sess-{route}",
                external_inbox_ref=adapter.external_inbox_ref,
            ),
            separators=(",", ":"),
        ).encode("utf-8")
        _, env = verifier.verify_inbound_envelope(
            RawWebhookRequest(
                adapter.channel_type, route, _signed_headers(adapter.channel_type, raw_in), raw_in, NOW
            ),
            now=NOW,
        )
        subject = Subject(TENANT, adapter.channel_scope_id, "actor-ext-1")
        link = VerifiedLink(subject, "traveler-1", "proof-1")
        view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
        resolver = IdentityResolver(
            lambda value: link if value == subject else None,
            lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
        )
        inbound = ingest_text_inbound(
            adapter=adapter, envelope=env, binding=binding, event_id=uid(710 + conv_num), resolver=resolver
        )
        reply = prepare_text_ai_reply_event(
            adapter=adapter,
            thread=inbound.thread,
            session_id=binding.session_id,
            event_id=uid(720 + conv_num),
            causation_id=inbound.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_AI,
            owner_epoch=1,
            owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
            output=AiOutput(TENANT, CASE_ID, "REPLY", "turn-1", 0),
            subject=subject,
            access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
            locale="zh-TW",
            purpose="ORDER_TERMS",
            read_terms=lambda *_: _terms(),
            scale_for=_scale_twd,
            occurred_at=LATER,
            received_at=LATER,
            order_id="order-1",
            content_ref_id=uid(730 + conv_num),
            now=LATER,
            channel_opt_in=_opt_in(adapter, purpose="ORDER_TERMS"),
            opt_in_actor_ref="actor-ext-1",
        )
        return binding, reply

    web_binding, web_reply = _run_inbound_and_reply(web, "web", 102, 302)
    delivered_body = json.dumps(
        {
            "source_event_id": "web-deliv-1",
            "response_event_id": web_reply.event["event_id"],
            "attempt": 1,
            "receipt_kind": "DELIVERED",
            "external_ref": "provider-msg-web-1",
            "occurred_at": LATER,
            "external_inbox_ref": web.external_inbox_ref,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    _, deliv_env = verifier.verify_delivery_receipt_envelope(
        RawWebhookRequest("WEB", "web", _signed_headers("WEB", delivered_body), delivered_body, NOW),
        now=NOW,
    )
    deliv = apply_text_delivery_receipt(
        adapter=web,
        thread=web_reply.thread,
        envelope=deliv_env,
        session_id=web_binding.session_id,
        event_id=uid(750),
        correlation_id=CORRELATION_ID,
        actor_id=uid(45),
    )
    assert deliv.delivery_confirmed is True
    assert deliv.read_evidence.status == "NOT_REPORTED"
    assert deliv.work_notification_verified is False

    read_body = json.dumps(
        {
            "source_event_id": "web-read-1",
            "response_event_id": web_reply.event["event_id"],
            "attempt": 1,
            "receipt_kind": "READ",
            "external_ref": "provider-msg-web-1",
            "read_at": LATER,
            "read_evidence_ref_id": uid(751),
            "occurred_at": LATER,
            "external_inbox_ref": web.external_inbox_ref,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    _, read_env = verifier.verify_delivery_receipt_envelope(
        RawWebhookRequest("WEB", "web", _signed_headers("WEB", read_body), read_body, NOW),
        now=NOW,
    )
    read_result = apply_text_delivery_receipt(
        adapter=web,
        thread=deliv.thread,
        envelope=read_env,
        session_id=web_binding.session_id,
        event_id=uid(752),
        correlation_id=CORRELATION_ID,
        actor_id=uid(45),
    )
    assert read_result.read_evidence.status == "CONFIRMED"

    # LINE 預設不支援已讀，不得偽造
    line_binding, line_reply = _run_inbound_and_reply(line, "line", 101, 301)
    line_read_body = json.dumps(
        {
            "source_event_id": "line-read-1",
            "response_event_id": line_reply.event["event_id"],
            "attempt": 1,
            "receipt_kind": "READ",
            "external_ref": "provider-msg-line-1",
            "read_at": LATER,
            "read_evidence_ref_id": uid(753),
            "occurred_at": LATER,
            "external_inbox_ref": line.external_inbox_ref,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    _, line_read_env = verifier.verify_delivery_receipt_envelope(
        RawWebhookRequest("LINE", "line", _signed_headers("LINE", line_read_body), line_read_body, NOW),
        now=NOW,
    )
    with pytest.raises(CapabilityUnavailableError):
        apply_text_delivery_receipt(
            adapter=line,
            thread=line_reply.thread,
            envelope=line_read_env,
            session_id=line_binding.session_id,
            event_id=uid(754),
            correlation_id=CORRELATION_ID,
            actor_id=uid(45),
        )


def test_channel_opt_in_enforced_for_ai_and_human_outbound_and_skipped_for_internal_note() -> None:
    adapter = _inbox_adapter("LINE", 201)
    binding = TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=uid(10),
        conversation_id=uid(101),
        session_id=uid(301),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
    )
    subject = Subject(TENANT, adapter.channel_scope_id, "actor-ext-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda value: link if value == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    from tests.full_v1.conversations.test_text_mapping import _envelope

    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=_envelope(adapter, external_actor_ref="actor-ext-1", external_inbox_ref=adapter.external_inbox_ref),
        binding=binding,
        event_id=uid(701),
        resolver=resolver,
    )
    base_ai = dict(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(702),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
        output=AiOutput(TENANT, CASE_ID, "REPLY", "turn-opt-in", 0),
        subject=subject,
        access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=_scale_twd,
        occurred_at=LATER,
        received_at=LATER,
        order_id="order-1",
        content_ref_id=uid(703),
        now=LATER,
    )
    before = deepcopy(inbound.thread)

    # 拒絕：NOT_GRANTED / REVOKED / EXPIRED / 邊界 / 未生效 / 範圍不符
    bad_opt_ins = [
        _opt_in(adapter, status="NOT_GRANTED", evidence_ref_id=None, granted_at=None, expires_at=None),
        _opt_in(adapter, status="REVOKED", revoked_at=LATER),
        _opt_in(adapter, status="EXPIRED", expires_at=LATER),
        _opt_in(adapter, status="GRANTED", expires_at=LATER),  # exact boundary now == expires_at
        _opt_in(adapter, status="GRANTED", granted_at="2026-12-21T10:10:00Z"),
        _opt_in(adapter, external_actor_ref="other-actor"),
        _opt_in(adapter, purpose="MARKETING"),
        _opt_in(adapter, external_inbox_ref="inbox-other"),
        _opt_in(adapter, tenant_id=OTHER_TENANT),
    ]
    for bad in bad_opt_ins:
        with pytest.raises(ChannelOptInError):
            prepare_text_ai_reply_event(
                **base_ai, channel_opt_in=bad, opt_in_actor_ref="actor-ext-1"
            )
        assert inbound.thread == before

    # 僅傳一半參數拒絕
    with pytest.raises(EnvelopeValidationError):
        prepare_text_ai_reply_event(**base_ai, channel_opt_in=_opt_in(adapter))

    # 真人對客回覆同樣受 opt-in 管控；內部備註不受 opt-in 管控且禁止夾帶 opt-in
    human_lease = _lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN)
    with pytest.raises(ChannelOptInError):
        record_text_human_reply_event(
            adapter=adapter,
            thread=inbound.thread,
            session_id=binding.session_id,
            event_id=uid(704),
            causation_id=inbound.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_HUMAN,
            owner_epoch=2,
            owner_lease=human_lease,
            owner_revision=1,
            text="客服回覆",
            occurred_at=LATER,
            received_at=LATER,
            visibility="traveler_visible",
            case_id=CASE_ID,
            content_ref_id=uid(705),
            now=LATER,
            channel_opt_in=_opt_in(adapter, purpose="CUSTOMER_REPLY", status="REVOKED", revoked_at=LATER),
            opt_in_actor_ref="actor-ext-1",
        )
    with pytest.raises(EnvelopeValidationError, match="internal notes"):
        record_text_human_reply_event(
            adapter=adapter,
            thread=inbound.thread,
            session_id=binding.session_id,
            event_id=uid(706),
            causation_id=inbound.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_HUMAN,
            owner_epoch=2,
            owner_lease=human_lease,
            owner_revision=1,
            text="內部備註",
            occurred_at=LATER,
            received_at=LATER,
            visibility="internal",
            case_id=CASE_ID,
            content_ref_id=uid(707),
            now=LATER,
            channel_opt_in=_opt_in(adapter, purpose="CUSTOMER_REPLY"),
            opt_in_actor_ref="actor-ext-1",
        )
    note = record_text_human_reply_event(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(708),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=human_lease,
        owner_revision=1,
        text="內部交接備註：待供應商確認房況",
        occurred_at=LATER,
        received_at=LATER,
        visibility="internal",
        case_id=CASE_ID,
        content_ref_id=uid(709),
        now=LATER,
    )
    assert note.event["visibility"] == "internal"
    check_channel_opt_in(
        _opt_in(adapter, purpose="ORDER_TERMS"),
        adapter=adapter,
        external_actor_ref="actor-ext-1",
        purpose="ORDER_TERMS",
        now=LATER,
    )


def test_read_permission_and_revocation_hide_internal_notes_and_split_identity() -> None:
    adapter = _inbox_adapter("WEB", 202)
    binding = TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=uid(10),
        conversation_id=uid(102),
        session_id=uid(302),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
    )
    subject = Subject(TENANT, adapter.channel_scope_id, "actor-ext-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda value: link if value == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    from tests.full_v1.conversations.test_text_mapping import _envelope

    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=_envelope(adapter, external_actor_ref="actor-ext-1", external_inbox_ref=adapter.external_inbox_ref),
        binding=binding,
        event_id=uid(701),
        resolver=resolver,
    )
    note = record_text_human_reply_event(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(702),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
        owner_revision=1,
        text="僅供客服閱讀之備註",
        occurred_at=LATER,
        received_at=LATER,
        visibility="internal",
        case_id=CASE_ID,
        content_ref_id=uid(703),
        now=LATER,
    )

    # 旅客檢視看不到內部備註
    customer_view = project_workbench_timeline(
        note.thread,
        viewer=ViewerAccess(
            tenant_id=TENANT,
            viewer_id=ACTOR_CUSTOMER,
            viewer_kind="CUSTOMER",
            allowed_visibilities=frozenset({"traveler_visible"}),
            allowed_case_ids=frozenset({CASE_ID}),
            issued_at=NOW,
            expires_at=EXPIRES,
        ),
        environment="MOCK",
        now=LATER,
    )
    assert [e["event_id"] for e in customer_view["events"]] == [inbound.event["event_id"]]
    assert customer_view["has_omitted_items"] is True

    # 員工檢視可見內部備註
    staff_view = project_workbench_timeline(
        note.thread,
        viewer=ViewerAccess(
            tenant_id=TENANT,
            viewer_id=ACTOR_HUMAN,
            viewer_kind="EMPLOYEE",
            allowed_visibilities=frozenset({"traveler_visible", "internal"}),
            can_view_internal_notes=True,
            allowed_case_ids=frozenset({CASE_ID}),
            issued_at=NOW,
            expires_at=EXPIRES,
        ),
        environment="MOCK",
        now=LATER,
    )
    assert [e["event_id"] for e in staff_view["events"]] == [
        inbound.event["event_id"],
        note.event["event_id"],
    ]

    # 已撤銷與已到期檢視權限一律拒絕
    with pytest.raises(TimelineAccessError):
        project_workbench_timeline(
            note.thread,
            viewer=ViewerAccess(
                tenant_id=TENANT,
                viewer_id=ACTOR_HUMAN,
                viewer_kind="EMPLOYEE",
                allowed_visibilities=frozenset({"traveler_visible", "internal"}),
                can_view_internal_notes=True,
                revoked=True,
                revoked_at=LATER,
            ),
            environment="MOCK",
            now=LATER,
        )
    with pytest.raises(TimelineAccessError):
        project_workbench_timeline(
            note.thread,
            viewer=ViewerAccess(
                tenant_id=TENANT,
                viewer_id=ACTOR_HUMAN,
                viewer_kind="EMPLOYEE",
                allowed_visibilities=frozenset({"traveler_visible"}),
                issued_at=NOW,
                expires_at=LATER,
            ),
            environment="MOCK",
            now=LATER,
        )

    # 撤銷跨渠道身分關聯後，原歷史仍保留但不再允許續接案件
    resolver.split(link)
    assert resolver.current_view(subject, CASE_ID) is None
    assert len(note.thread["events"]) == 2
