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
    ReplyAuthorizationError,
    TextSessionRecipient,
    TextSessionRecipientDirectory,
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
    assert first.capture.raw_payload["external_inbox_ref"] == adapter.external_inbox_ref
    assert set(first.capture.raw_payload["receipt"]) == {
        "tenant_id",
        "channel",
        "subject_id",
        "source_event_id",
        "conversation_id",
        "case_id",
    }
    from services.conversations.inbound import _canonical_hash, _validate_receipt

    _validate_receipt(
        message=first.capture.message,
        environment=adapter.environment,
        producer=adapter.producer,
        raw_hash=first.capture.raw_hash,
        raw_payload=first.capture.raw_payload,
    )
    assert first.capture.raw_hash == _canonical_hash(first.capture.raw_payload)
    # 竄改頂層 external_inbox_ref 必須破壞 raw_hash 驗證
    tampered_capture = deepcopy(first.capture.raw_payload)
    tampered_capture["external_inbox_ref"] = "inbox-tampered"
    with pytest.raises(ValueError, match="raw_hash does not match"):
        _validate_receipt(
            message=first.capture.message,
            environment=adapter.environment,
            producer=adapter.producer,
            raw_hash=first.capture.raw_hash,
            raw_payload=tampered_capture,
        )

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


@pytest.mark.parametrize(
    ("channel_type", "account_num"),
    [("LINE", 201), ("WEB", 202), ("EMAIL", 203)],
)
def test_signed_webhook_through_formal_ingress_commit_replay_conflict_and_ack(
    channel_type: str, account_num: int
) -> None:
    """正式 receive_verified_text_inbound 路徑：成功後 ACK、重送不重判、異內容隔離不 ACK、拒驗零寫入。"""
    from contextlib import AbstractContextManager
    from types import SimpleNamespace
    from psycopg.pq import TransactionStatus
    from services.conversations.inbound import _canonical_hash
    from services.conversations.ingress import receive_verified_text_inbound

    adapter = _inbox_adapter(channel_type, account_num)
    route_key = f"route-{channel_type.lower()}"
    cfg = WebhookAccountConfig(
        route_key=route_key,
        adapter=adapter,
        signing_secret=SYNTHETIC_SECRET,
        max_clock_skew_seconds=300,
        require_timestamp=(channel_type != "LINE"),
    )
    thread_id = uid(10)
    conv_id = uid(100 + account_num)
    sess_id = uid(300 + account_num)
    binding = TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=thread_id,
        conversation_id=conv_id,
        session_id=sess_id,
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
    )
    verifier = SignedTextWebhookVerifier(
        {route_key: cfg},
        resolve_binding=lambda _a, _e: binding,
        clock=lambda: NOW,
    )

    class _Tx(AbstractContextManager):
        def __init__(self, conn):
            self.conn = conn
            self.before = None

        def __enter__(self):
            self.before = (dict(self.conn.inbox), list(self.conn.events), list(self.conn.conflicts))
            self.conn.info.transaction_status = TransactionStatus.INTRANS
            return self.conn

        def __exit__(self, exc_type, exc, tb):
            self.conn.info.transaction_status = TransactionStatus.IDLE
            if exc_type is not None:
                self.conn.inbox, self.conn.events, self.conn.conflicts = self.before
                self.conn.ops.append("ROLLBACK")
                return False
            self.conn.ops.append("COMMIT")
            return False

    class _IngressConn:
        def __init__(self):
            self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
            self.inbox: dict[tuple, tuple] = {}
            self.events: list[dict] = []
            self.conflicts: list[tuple] = []
            self.ops: list[str] = []

        def transaction(self):
            return _Tx(self)

        def execute(self, sql, args=()):
            norm = " ".join(sql.split())

            class _R:
                def __init__(self, row=None):
                    self.row = row

                def fetchone(self):
                    return self.row

                def __iter__(self):
                    return iter(self.row or ())

            if norm.startswith("SELECT set_config") or norm.startswith("SELECT pg_advisory_xact_lock"):
                return _R()
            if norm.startswith("SELECT organization_id FROM tenant"):
                return _R((uid(12),))
            if norm.startswith("SELECT id::text,CASE environment"):
                return _R((TENANT, "MOCK"))
            if norm.startswith("INSERT INTO inbox_event "):
                tenant, event_id, account, env, producer, source, raw_hash, raw_payload = args
                key = (tenant, account, env, producer, source)
                if key in self.inbox:
                    return _R()
                row = (*args, NOW, "RECEIVED", None)
                self.inbox[key] = row
                self.ops.append("INBOX_INSERT")
                return _R(row)
            if "FROM inbox_event" in norm and "FOR UPDATE" in norm:
                tenant, account, env, producer, source = args
                return _R(self.inbox[(tenant, account, env, producer, source)])
            if norm.startswith("SELECT id::text,connector_account_id::text,environment,producer"):
                tenant, inbox_id = args
                for row in self.inbox.values():
                    if row[0] == tenant and row[1] == inbox_id:
                        return _R((row[1], row[2], row[3], row[4], row[5], row[6], row[9]))
                return _R()
            if norm.startswith("SELECT 1 FROM conversation_event"):
                return _R()
            if norm.startswith("SELECT case_id FROM thread_case"):
                return _R([(CASE_ID,)])
            if norm.startswith("SELECT id,account_id,channel,external_ref FROM channel_conversation"):
                return _R([(conv_id, adapter.account_id, channel_type, "conv-ext-1")])
            if norm.startswith("SELECT s.id,s.conversation_id,s.provider_ref"):
                return _R([(sess_id, conv_id, "sess-ext-1", "ACTIVE", CASE_ID, None)])
            if norm.startswith("SELECT envelope FROM conversation_event"):
                return _R([(ev,) for ev in self.events])
            if norm.startswith("INSERT INTO conversation_event"):
                self.events.append(args[-1].obj)
                self.ops.append("EVENT_INSERT")
                return _R()
            if norm.startswith("INSERT INTO outbox_event"):
                self.ops.append("OUTBOX_INSERT")
                return _R()
            if norm.startswith("INSERT INTO inbox_event_conflict"):
                self.conflicts.append(args)
                self.ops.append("CONFLICT_INSERT")
                return _R()
            if norm.startswith("UPDATE inbox_event SET processing_status = 'QUARANTINED'"):
                tenant, eid = args
                for key, row in self.inbox.items():
                    if key[0] == tenant and row[1] == eid:
                        self.inbox[key] = (*row[:9], "QUARANTINED", row[10])
                        break
                self.ops.append("QUARANTINED")
                return _R()
            if norm.startswith("UPDATE inbox_event SET processing_status = 'PROCESSED'"):
                processed_at, tenant, eid = args
                for key, row in self.inbox.items():
                    if key[0] == tenant and row[1] == eid:
                        self.inbox[key] = (*row[:9], "PROCESSED", processed_at)
                        break
                self.ops.append("PROCESSED")
                return _R()
            raise AssertionError(f"unexpected SQL: {norm}")

    subject = Subject(TENANT, adapter.channel_scope_id, "actor-ext-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver_calls: list[str] = []

    def _lookup_link(value: Subject):
        resolver_calls.append(value.subject_id)
        return link if value == subject else None

    resolver = IdentityResolver(
        _lookup_link,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    conn = _IngressConn()
    acks: list[tuple[str, str]] = []

    def _ack(receipt):
        assert conn.ops[-1] == "COMMIT"
        acks.append((receipt.inbox_event_id, receipt.outcome))

    # 1. 驗簽失敗與錯 external_inbox_ref：零寫入且不 ACK
    body_dict = _inbound_body(external_inbox_ref=adapter.external_inbox_ref)
    raw_body = json.dumps(body_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    bad_sig_req = RawWebhookRequest(
        channel_type=channel_type,
        route_key=route_key,
        headers=_signed_headers(channel_type, raw_body, secret=ALT_SECRET),
        raw_body=raw_body,
        received_at=NOW,
    )
    with pytest.raises(SignatureVerificationError):
        receive_verified_text_inbound(
            conn, verifier=verifier, raw_event=bad_sig_req, resolver=resolver,
            inbox_event_id=uid(810), processed_at=NOW, acknowledge=_ack,
        )
    wrong_inbox_body = json.dumps(
        _inbound_body(external_inbox_ref="inbox-wrong"), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    with pytest.raises(ScopeMismatchError):
        receive_verified_text_inbound(
            conn, verifier=verifier,
            raw_event=RawWebhookRequest(channel_type, route_key, _signed_headers(channel_type, wrong_inbox_body), wrong_inbox_body, NOW),
            resolver=resolver, inbox_event_id=uid(811), processed_at=NOW, acknowledge=_ack,
        )
    assert conn.inbox == {} and conn.events == [] and acks == []

    # 2. 合法簽章成功寫入 inbox + event + outbox 並在 COMMIT 後 ACK
    good_req = RawWebhookRequest(
        channel_type=channel_type,
        route_key=route_key,
        headers=_signed_headers(channel_type, raw_body),
        raw_body=raw_body,
        received_at=NOW,
    )
    first_id = uid(820)
    res = receive_verified_text_inbound(
        conn, verifier=verifier, raw_event=good_req, resolver=resolver,
        inbox_event_id=first_id, processed_at=NOW, acknowledge=_ack, event_id=uid(821),
    )
    assert res.receipt.outcome == "CREATED"
    assert res.acknowledged is True
    assert res.continuation == view
    assert acks == [(first_id, "CREATED")]
    assert len(conn.events) == 1
    stored_row = next(iter(conn.inbox.values()))
    stored_payload = json.loads(stored_row[7])
    assert stored_payload["external_inbox_ref"] == adapter.external_inbox_ref
    assert stored_row[6] == _canonical_hash(stored_payload)
    assert stored_row[9] == "PROCESSED"
    assert resolver_calls == ["actor-ext-1"]

    # 3. 相同位元組重送：DUPLICATE、不重跑 resolver、重新 ACK
    dup = receive_verified_text_inbound(
        conn, verifier=verifier, raw_event=good_req, resolver=resolver,
        inbox_event_id=uid(822), processed_at=NOW, acknowledge=_ack, event_id=uid(823),
    )
    assert dup.receipt.outcome == "DUPLICATE"
    assert dup.receipt.inbox_event_id == first_id
    assert dup.continuation is None
    assert dup.acknowledged is True
    assert acks == [(first_id, "CREATED"), (first_id, "DUPLICATE")]
    assert len(conn.events) == 1
    assert resolver_calls == ["actor-ext-1"]

    # 4. 同來源鍵但改 content_ref_id（異內容）：QUARANTINED / CONFLICT 且絕不 ACK
    diff_ref_body = json.dumps(
        _inbound_body(external_inbox_ref=adapter.external_inbox_ref, content_ref_id=uid(999)),
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    diff_ref_req = RawWebhookRequest(
        channel_type=channel_type,
        route_key=route_key,
        headers=_signed_headers(channel_type, diff_ref_body),
        raw_body=diff_ref_body,
        received_at=NOW,
    )
    conflict = receive_verified_text_inbound(
        conn, verifier=verifier, raw_event=diff_ref_req, resolver=resolver,
        inbox_event_id=uid(824), processed_at=NOW, acknowledge=_ack, event_id=uid(825),
    )
    assert conflict.receipt.outcome == "CONFLICT"
    assert conflict.acknowledged is False
    assert conflict.continuation is None
    assert len(conn.conflicts) == 1
    assert next(iter(conn.inbox.values()))[9] == "QUARANTINED"
    assert len(conn.events) == 1
    assert acks == [(first_id, "CREATED"), (first_id, "DUPLICATE")]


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
        recipients = TextSessionRecipientDirectory()
        inbound = ingest_text_inbound(
            adapter=adapter,
            envelope=env,
            binding=binding,
            event_id=uid(710 + conv_num),
            resolver=resolver,
            recipient_directory=recipients,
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
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(adapter, purpose="ORDER_TERMS"),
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

    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=_envelope(adapter, external_actor_ref="actor-ext-1", external_inbox_ref=adapter.external_inbox_ref),
        binding=binding,
        event_id=uid(701),
        resolver=resolver,
        recipient_directory=recipients,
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
                **base_ai, recipient_resolver=recipients, channel_opt_in=bad
            )
        assert inbound.thread == before

    # 省略 recipient_resolver / channel_opt_in、傳 None、缺失綁定、或試圖成對覆寫 actor/purpose 均必須拒絕
    with pytest.raises(TypeError, match="recipient_resolver"):
        prepare_text_ai_reply_event(
            **base_ai, channel_opt_in=_opt_in(adapter, purpose="ORDER_TERMS")
        )
    with pytest.raises(ReplyAuthorizationError, match="recipient resolver"):
        prepare_text_ai_reply_event(
            **base_ai,
            recipient_resolver=None,  # type: ignore[arg-type]
            channel_opt_in=_opt_in(adapter, purpose="ORDER_TERMS"),
        )
    with pytest.raises(ReplyAuthorizationError, match="missing server-side recipient binding"):
        prepare_text_ai_reply_event(
            **base_ai,
            recipient_resolver=lambda _query: None,
            channel_opt_in=_opt_in(adapter, purpose="ORDER_TERMS"),
        )
    with pytest.raises(TypeError, match="channel_opt_in"):
        prepare_text_ai_reply_event(**base_ai, recipient_resolver=recipients)
    with pytest.raises(ChannelOptInError):
        prepare_text_ai_reply_event(
            **base_ai,
            recipient_resolver=recipients,
            channel_opt_in=None,  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="opt_in_actor_ref"):
        prepare_text_ai_reply_event(
            **base_ai,
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(adapter, external_actor_ref="other-actor"),
            opt_in_actor_ref="other-actor",
        )
    with pytest.raises(TypeError, match="opt_in_purpose"):
        prepare_text_ai_reply_event(
            **base_ai,
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(adapter, purpose="MARKETING"),
            opt_in_purpose="MARKETING",
        )
    # AI 同類入口（COMPLAINT 無 order_id、ORDER_TERMS 有案件權限）：成對傳入 other Subject + other opt-in 均拒絕
    other = Subject(TENANT, adapter.channel_scope_id, "other-actor")
    assert resolver.current_view(other, CASE_ID) is None
    with pytest.raises(ScopeMismatchError, match="target session recipient"):
        prepare_text_ai_reply_event(
            **{
                **base_ai,
                "subject": other,
                "purpose": "COMPLAINT",
                "order_id": None,
                "recipient_resolver": recipients,
                "channel_opt_in": _opt_in(
                    adapter, external_actor_ref="other-actor", purpose="COMPLAINT"
                ),
            }
        )
    other_link = VerifiedLink(other, "traveler-1", "proof-other")
    dual_resolver = IdentityResolver(
        lambda value: link if value == subject else (other_link if value == other else None),
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    with pytest.raises(ScopeMismatchError, match="target session recipient"):
        prepare_text_ai_reply_event(
            **{
                **base_ai,
                "subject": other,
                "access": ReplyAccess(
                    dual_resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)
                ),
                "recipient_resolver": recipients,
                "channel_opt_in": _opt_in(
                    adapter, external_actor_ref="other-actor", purpose="ORDER_TERMS"
                ),
            }
        )
    assert inbound.thread == before

    # 有效同意正例（目標 session 收件人=actor-ext-1、實際用途=ORDER_TERMS）
    ai_ok = prepare_text_ai_reply_event(
        **base_ai,
        recipient_resolver=recipients,
        channel_opt_in=_opt_in(adapter, purpose="ORDER_TERMS"),
    )
    assert ai_ok.event["event_type"] == "AI_RESPONSE"

    # 真人對客回覆不再接受呼叫端 subject，一律改由可信服務端依目標 session/conversation 解析實際收件人；
    # 內部備註不受 opt-in／recipient_resolver 管控且禁止夾帶任何客戶對象欄位
    human_lease = _lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN)
    human_base = dict(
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
    )
    assert inbound.recipient is not None
    with pytest.raises(ReplyAuthorizationError, match="recipient resolver"):
        record_text_human_reply_event(
            **human_base, channel_opt_in=_opt_in(adapter, purpose="CUSTOMER_REPLY")
        )
    with pytest.raises(ReplyAuthorizationError, match="recipient resolver"):
        record_text_human_reply_event(
            **human_base,
            recipient_resolver=inbound.recipient,  # type: ignore[arg-type]
            channel_opt_in=_opt_in(adapter, purpose="CUSTOMER_REPLY"),
        )
    with pytest.raises(ReplyAuthorizationError, match="missing server-side recipient binding"):
        record_text_human_reply_event(
            **human_base,
            recipient_resolver=lambda _query: None,
            channel_opt_in=_opt_in(adapter, purpose="CUSTOMER_REPLY"),
        )
    with pytest.raises(ScopeMismatchError, match="target session/conversation scope"):
        wrong_session_recipient = TextSessionRecipient(
            tenant_id=adapter.tenant_id,
            account_id=adapter.account_id,
            environment=adapter.environment,
            channel_type=adapter.channel_type,
            thread_id=binding.thread_id,
            conversation_id=binding.conversation_id,
            session_id=uid(399),
            external_conversation_ref="room-1",
            provider_session_ref="sess-1",
            subject=other,
            external_inbox_ref=adapter.external_inbox_ref,
        )
        record_text_human_reply_event(
            **human_base,
            recipient_resolver=lambda _query: wrong_session_recipient,
            channel_opt_in=_opt_in(adapter, external_actor_ref="other-actor", purpose="CUSTOMER_REPLY"),
        )
    with pytest.raises(TypeError, match="subject"):
        record_text_human_reply_event(
            **human_base,
            subject=other,
            channel_opt_in=_opt_in(adapter, external_actor_ref="other-actor", purpose="CUSTOMER_REPLY"),
        )
    with pytest.raises(ChannelOptInError):
        record_text_human_reply_event(**human_base, recipient_resolver=recipients)
    with pytest.raises(TypeError, match="opt_in_actor_ref"):
        record_text_human_reply_event(
            **human_base,
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(adapter, external_actor_ref="other-actor", purpose="CUSTOMER_REPLY"),
            opt_in_actor_ref="other-actor",
        )
    with pytest.raises(TypeError, match="opt_in_purpose"):
        record_text_human_reply_event(
            **human_base,
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(adapter, purpose="MARKETING"),
            opt_in_purpose="MARKETING",
        )
    for bad_human_opt_in in (
        _opt_in(adapter, purpose="CUSTOMER_REPLY", status="REVOKED", revoked_at=LATER),
        _opt_in(adapter, external_actor_ref="other-actor", purpose="CUSTOMER_REPLY"),
        _opt_in(adapter, purpose="MARKETING"),
        _opt_in(adapter, purpose="ORDER_TERMS"),
    ):
        with pytest.raises(ChannelOptInError):
            record_text_human_reply_event(
                **human_base, recipient_resolver=recipients, channel_opt_in=bad_human_opt_in
            )
    assert inbound.thread == before

    human_ok = record_text_human_reply_event(
        **human_base,
        recipient_resolver=recipients,
        channel_opt_in=_opt_in(adapter, purpose="CUSTOMER_REPLY"),
    )
    assert human_ok.event["event_type"] == "HUMAN_RESPONSE"
    assert human_ok.event["visibility"] == "traveler_visible"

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
            recipient_resolver=recipients,
        )
    with pytest.raises(TypeError, match="subject"):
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
            subject=subject,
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


def test_session_recipient_isolation_swap_revoke_cross_channel_and_internal_note() -> None:
    """驗證同帳號雙人互換、撤銷收件人、合法跨渠道不採 causation actor 及內部備註豁免。"""
    from tests.full_v1.conversations.test_text_mapping import _envelope

    line = _inbox_adapter("LINE", 201)
    web = _inbox_adapter("WEB", 202)
    recipients = TextSessionRecipientDirectory()

    # 同一個 LINE 帳號＋inbox 下的兩位不同旅客 session（兩位皆有合法 GRANTED opt-in 與案件權限）
    binding_a = TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=uid(10),
        conversation_id=uid(101),
        session_id=uid(301),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
    )
    binding_b = TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=uid(10),
        conversation_id=uid(102),
        session_id=uid(302),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
    )
    binding_web = TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=uid(10),
        conversation_id=uid(103),
        session_id=uid(303),
        actor_id=ACTOR_CUSTOMER,
        correlation_id=CORRELATION_ID,
        case_id=CASE_ID,
    )

    subject_a = Subject(TENANT, line.channel_scope_id, "actor-a")
    subject_b = Subject(TENANT, line.channel_scope_id, "actor-b")
    subject_web = Subject(TENANT, web.channel_scope_id, "web-actor-1")
    links = {
        subject_a: VerifiedLink(subject_a, "traveler-1", "proof-a"),
        subject_b: VerifiedLink(subject_b, "traveler-1", "proof-b"),
        subject_web: VerifiedLink(subject_web, "traveler-1", "proof-web"),
    }
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda value: links.get(value),
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )

    in_a = ingest_text_inbound(
        adapter=line,
        envelope=_envelope(
            line,
            source_event_id="line-in-a",
            external_conversation_ref="line-room-a",
            provider_session_ref="line-sess-a",
            external_actor_ref="actor-a",
            external_inbox_ref=line.external_inbox_ref,
        ),
        binding=binding_a,
        event_id=uid(801),
        resolver=resolver,
        recipient_directory=recipients,
    )
    in_b = ingest_text_inbound(
        adapter=line,
        envelope=_envelope(
            line,
            source_event_id="line-in-b",
            external_conversation_ref="line-room-b",
            provider_session_ref="line-sess-b",
            external_actor_ref="actor-b",
            external_inbox_ref=line.external_inbox_ref,
        ),
        binding=binding_b,
        event_id=uid(802),
        previous_thread=in_a.thread,
        resolver=resolver,
        recipient_directory=recipients,
    )
    in_web = ingest_text_inbound(
        adapter=web,
        envelope=_envelope(
            web,
            source_event_id="web-in-1",
            external_conversation_ref="web-room-1",
            provider_session_ref="web-sess-1",
            external_actor_ref="web-actor-1",
            external_inbox_ref=web.external_inbox_ref,
        ),
        binding=binding_web,
        event_id=uid(803),
        previous_thread=in_b.thread,
        resolver=resolver,
        recipient_directory=recipients,
    )
    base_thread = in_web.thread
    before = deepcopy(base_thread)
    human_lease = _lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN)
    ai_lease = _lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI)

    # 1. 入站嘗試把既有 session_a 改綁給 actor-b 必須拒絕
    with pytest.raises(ScopeMismatchError, match="different recipient"):
        recipients.bind_inbound(
            adapter=line,
            envelope=_envelope(
                line,
                source_event_id="line-hijack-a",
                external_conversation_ref="line-room-a",
                provider_session_ref="line-sess-a",
                external_actor_ref="actor-b",
                external_inbox_ref=line.external_inbox_ref,
            ),
            binding=binding_a,
        )

    # 2. 同帳號雙人互換：A session 不可用 B 的 Subject/opt-in，B session 不可用 A 的
    for sess_id, cause_id, wrong_actor, right_actor, wrong_subj, right_subj, ev_base in (
        (binding_a.session_id, in_a.event["event_id"], "actor-b", "actor-a", subject_b, subject_a, 810),
        (binding_b.session_id, in_b.event["event_id"], "actor-a", "actor-b", subject_a, subject_b, 820),
    ):
        with pytest.raises(ChannelOptInError):
            record_text_human_reply_event(
                adapter=line,
                thread=base_thread,
                session_id=sess_id,
                event_id=uid(ev_base),
                causation_id=cause_id,
                correlation_id=CORRELATION_ID,
                actor_id=ACTOR_HUMAN,
                owner_epoch=2,
                owner_lease=human_lease,
                owner_revision=1,
                text="錯人回覆",
                occurred_at=LATER,
                received_at=LATER,
                visibility="traveler_visible",
                case_id=CASE_ID,
                content_ref_id=uid(ev_base + 1),
                recipient_resolver=recipients,
                channel_opt_in=_opt_in(line, external_actor_ref=wrong_actor, purpose="CUSTOMER_REPLY"),
                now=LATER,
            )
        for purpose, order_id in (("ORDER_TERMS", "order-1"), ("COMPLAINT", None)):
            with pytest.raises(ScopeMismatchError, match="target session recipient"):
                prepare_text_ai_reply_event(
                    adapter=line,
                    thread=base_thread,
                    session_id=sess_id,
                    event_id=uid(ev_base + 2),
                    causation_id=cause_id,
                    correlation_id=CORRELATION_ID,
                    actor_id=ACTOR_AI,
                    owner_epoch=1,
                    owner_lease=ai_lease,
                    output=AiOutput(TENANT, CASE_ID, "REPLY", f"swap-{ev_base}-{purpose}", 0),
                    subject=wrong_subj,
                    access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
                    locale="zh-TW",
                    purpose=purpose,
                    read_terms=lambda *_: _terms(),
                    scale_for=_scale_twd,
                    occurred_at=LATER,
                    received_at=LATER,
                    order_id=order_id,
                    content_ref_id=uid(ev_base + 3),
                    recipient_resolver=recipients,
                    channel_opt_in=_opt_in(line, external_actor_ref=wrong_actor, purpose=purpose),
                    now=LATER,
                )
        assert base_thread == before

        # 正常本人雙邊皆成功
        ok_human = record_text_human_reply_event(
            adapter=line,
            thread=base_thread,
            session_id=sess_id,
            event_id=uid(ev_base + 4),
            causation_id=cause_id,
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_HUMAN,
            owner_epoch=2,
            owner_lease=human_lease,
            owner_revision=1,
            text="本人回覆",
            occurred_at=LATER,
            received_at=LATER,
            visibility="traveler_visible",
            case_id=CASE_ID,
            content_ref_id=uid(ev_base + 5),
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(line, external_actor_ref=right_actor, purpose="CUSTOMER_REPLY"),
            now=LATER,
        )
        assert ok_human.event["event_type"] == "HUMAN_RESPONSE"
        ok_ai = prepare_text_ai_reply_event(
            adapter=line,
            thread=base_thread,
            session_id=sess_id,
            event_id=uid(ev_base + 6),
            causation_id=cause_id,
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_AI,
            owner_epoch=1,
            owner_lease=ai_lease,
            output=AiOutput(TENANT, CASE_ID, "REPLY", f"ok-{ev_base}", 0),
            subject=right_subj,
            access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
            locale="zh-TW",
            purpose="ORDER_TERMS",
            read_terms=lambda *_: _terms(),
            scale_for=_scale_twd,
            occurred_at=LATER,
            received_at=LATER,
            order_id="order-1",
            content_ref_id=uid(ev_base + 7),
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(line, external_actor_ref=right_actor, purpose="ORDER_TERMS"),
            now=LATER,
        )
        assert ok_ai.event["event_type"] == "AI_RESPONSE"

    # 3. 合法跨渠道回覆：以 LINE 事件作 causation_id 回覆 WEB session，必須用目標 WEB 收件人而非原 causation actor
    cross_human_ok = record_text_human_reply_event(
        adapter=web,
        thread=base_thread,
        session_id=binding_web.session_id,
        event_id=uid(830),
        causation_id=in_a.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=human_lease,
        owner_revision=1,
        text="跨渠道於 WEB 回覆本人",
        occurred_at=LATER,
        received_at=LATER,
        visibility="traveler_visible",
        case_id=CASE_ID,
        content_ref_id=uid(831),
        recipient_resolver=recipients,
        channel_opt_in=_opt_in(web, external_actor_ref="web-actor-1", purpose="CUSTOMER_REPLY"),
        now=LATER,
    )
    assert cross_human_ok.event["session"]["id"] == binding_web.session_id
    with pytest.raises(ChannelOptInError):
        record_text_human_reply_event(
            adapter=web,
            thread=base_thread,
            session_id=binding_web.session_id,
            event_id=uid(832),
            causation_id=in_a.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_HUMAN,
            owner_epoch=2,
            owner_lease=human_lease,
            owner_revision=1,
            text="誤用 causation actor",
            occurred_at=LATER,
            received_at=LATER,
            visibility="traveler_visible",
            case_id=CASE_ID,
            content_ref_id=uid(833),
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(web, external_actor_ref="actor-a", purpose="CUSTOMER_REPLY"),
            now=LATER,
        )
    cross_ai_ok = prepare_text_ai_reply_event(
        adapter=web,
        thread=base_thread,
        session_id=binding_web.session_id,
        event_id=uid(834),
        causation_id=in_a.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        owner_lease=ai_lease,
        output=AiOutput(TENANT, CASE_ID, "REPLY", "cross-web-ok", 0),
        subject=subject_web,
        access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
        locale="zh-TW",
        purpose="COMPLAINT",
        read_terms=lambda *_: _terms(),
        scale_for=_scale_twd,
        occurred_at=LATER,
        received_at=LATER,
        content_ref_id=uid(835),
        recipient_resolver=recipients,
        channel_opt_in=_opt_in(web, external_actor_ref="web-actor-1", purpose="COMPLAINT"),
        now=LATER,
    )
    assert cross_ai_ok.event["session"]["id"] == binding_web.session_id
    with pytest.raises(ScopeMismatchError, match="target session recipient"):
        prepare_text_ai_reply_event(
            adapter=web,
            thread=base_thread,
            session_id=binding_web.session_id,
            event_id=uid(836),
            causation_id=in_a.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_AI,
            owner_epoch=1,
            owner_lease=ai_lease,
            output=AiOutput(TENANT, CASE_ID, "REPLY", "cross-web-bad", 0),
            subject=Subject(TENANT, web.channel_scope_id, "actor-a"),
            access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
            locale="zh-TW",
            purpose="COMPLAINT",
            read_terms=lambda *_: _terms(),
            scale_for=_scale_twd,
            occurred_at=LATER,
            received_at=LATER,
            content_ref_id=uid(837),
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(web, external_actor_ref="actor-a", purpose="COMPLAINT"),
            now=LATER,
        )

    # 4. 撤銷 session 收件人綁定後，即使 opt-in 仍 GRANTED 與 VerifiedLink 有效，AI/真人皆拒且不可重綁復活
    recipients.revoke(
        tenant_id=TENANT,
        account_id=line.account_id,
        environment="MOCK",
        channel_type="LINE",
        thread_id=binding_a.thread_id,
        conversation_id=binding_a.conversation_id,
        session_id=binding_a.session_id,
        revoked_at=LATER,
    )
    with pytest.raises(ReplyAuthorizationError, match="revoked"):
        recipients.bind(in_a.recipient)  # type: ignore[arg-type]
    with pytest.raises(ReplyAuthorizationError, match="revoked"):
        record_text_human_reply_event(
            adapter=line,
            thread=base_thread,
            session_id=binding_a.session_id,
            event_id=uid(840),
            causation_id=in_a.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_HUMAN,
            owner_epoch=2,
            owner_lease=human_lease,
            owner_revision=1,
            text="撤銷後不應送出",
            occurred_at=LATER,
            received_at=LATER,
            visibility="traveler_visible",
            case_id=CASE_ID,
            content_ref_id=uid(841),
            recipient_resolver=recipients,
            channel_opt_in=_opt_in(line, external_actor_ref="actor-a", purpose="CUSTOMER_REPLY"),
            now=LATER,
        )
    for purpose, order_id in (("ORDER_TERMS", "order-1"), ("COMPLAINT", None)):
        with pytest.raises(ReplyAuthorizationError, match="revoked"):
            prepare_text_ai_reply_event(
                adapter=line,
                thread=base_thread,
                session_id=binding_a.session_id,
                event_id=uid(842),
                causation_id=in_a.event["event_id"],
                correlation_id=CORRELATION_ID,
                actor_id=ACTOR_AI,
                owner_epoch=1,
                owner_lease=ai_lease,
                output=AiOutput(TENANT, CASE_ID, "REPLY", f"revoked-{purpose}", 0),
                subject=subject_a,
                access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
                locale="zh-TW",
                purpose=purpose,
                read_terms=lambda *_: _terms(),
                scale_for=_scale_twd,
                occurred_at=LATER,
                received_at=LATER,
                order_id=order_id,
                content_ref_id=uid(843),
                recipient_resolver=recipients,
                channel_opt_in=_opt_in(line, external_actor_ref="actor-a", purpose=purpose),
                now=LATER,
            )

    # 撤銷後內部備註仍不受阻
    note_after_revoke = record_text_human_reply_event(
        adapter=line,
        thread=base_thread,
        session_id=binding_a.session_id,
        event_id=uid(844),
        causation_id=in_a.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=human_lease,
        owner_revision=1,
        text="收件人綁定撤銷後的內部稽核備註",
        occurred_at=LATER,
        received_at=LATER,
        visibility="internal",
        case_id=CASE_ID,
        content_ref_id=uid(845),
        now=LATER,
    )
    assert note_after_revoke.event["visibility"] == "internal"
    assert base_thread == before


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
