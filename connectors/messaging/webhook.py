"""Server-side webhook signature verification for text channels (LINE, WEB, EMAIL).

Only this trusted server boundary may promote a raw provider request into a
``VerifiedInboundTextEnvelope``, ``VerifiedDeliveryReceiptEnvelope``, or
``VerifiedExternalConversationCloseEnvelope``.  It never trusts
provider-supplied ``signature_verified``, ``tenant_id``, ``account_id``,
``environment``, or ``producer`` fields, and never exposes ``signing_secret``
in ``repr``, errors, ``signature_ref``, or ``raw_source``.
"""
from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import hmac
import json
from types import MappingProxyType
from typing import Any

from .text import (
    EnvelopeValidationError,
    ScopeMismatchError,
    TextChannelAdapter,
    VerifiedDeliveryReceiptEnvelope,
    VerifiedExternalConversationCloseEnvelope,
    VerifiedInboundTextEnvelope,
    VerifiedTextAttachment,
    _parse_timestamp,
    _require_nonblank,
    _require_nonneg_int,
    _require_timestamp,
    ensure_supported_text_channel,
)


_HEADER_NAMES_BY_CHANNEL: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "LINE": ("x-line-signature", "x-line-timestamp"),
        "WEB": ("x-webhook-signature", "x-webhook-timestamp"),
        "EMAIL": ("x-email-signature", "x-email-timestamp"),
    }
)


class SignatureVerificationError(PermissionError):
    """Webhook 簽章缺失、不符、路由未知、主體格式無效或時間戳超界。"""


@dataclass(frozen=True)
class RawWebhookRequest:
    """上游 HTTP 入口收到的原始位元組請求（尚未驗簽）。"""

    channel_type: str
    route_key: str
    headers: Mapping[str, str]
    raw_body: bytes
    received_at: str

    def __post_init__(self) -> None:
        normalized = ensure_supported_text_channel(self.channel_type)
        object.__setattr__(self, "channel_type", normalized)
        _require_nonblank(self.route_key, "route_key")
        if not isinstance(self.headers, Mapping):
            raise EnvelopeValidationError("headers must be a mapping")
        if type(self.raw_body) is not bytes or not self.raw_body:
            raise EnvelopeValidationError("raw_body must be non-empty bytes")
        _require_timestamp(self.received_at, "received_at")


@dataclass(frozen=True)
class WebhookAccountConfig:
    """單一路由鍵綁定的伺服器端帳號與驗簽設定（密鑰由外部 Secret Manager 注入）。"""

    route_key: str
    adapter: TextChannelAdapter
    signing_secret: str = field(repr=False)
    signature_version: str = "hmac-sha256-v1"
    max_clock_skew_seconds: int = 300
    require_timestamp: bool = False

    def __post_init__(self) -> None:
        _require_nonblank(self.route_key, "route_key")
        if not isinstance(self.adapter, TextChannelAdapter):
            raise EnvelopeValidationError("adapter must be a TextChannelAdapter")
        _require_nonblank(self.signing_secret, "signing_secret")
        _require_nonblank(self.signature_version, "signature_version")
        _require_nonneg_int(self.max_clock_skew_seconds, "max_clock_skew_seconds")
        if type(self.require_timestamp) is not bool:
            raise EnvelopeValidationError("require_timestamp must be a boolean")


@dataclass(frozen=True)
class VerifiedWebhookPayload:
    """已完成原始位元組驗簽與租戶路由核對的 webhook payload。"""

    adapter: TextChannelAdapter
    payload: dict[str, Any]
    signature_ref: str
    raw_body_sha256: str
    received_at: str


def compute_webhook_signature(
    channel_type: str,
    *,
    signing_secret: str,
    raw_body: bytes,
    timestamp: str | None = None,
) -> str:
    """依渠道規則計算 HMAC-SHA256 webhook 簽章（供測試與驗簽共用）。"""
    normalized = ensure_supported_text_channel(channel_type)
    _require_nonblank(signing_secret, "signing_secret")
    if type(raw_body) is not bytes:
        raise EnvelopeValidationError("raw_body must be bytes")
    secret_bytes = signing_secret.encode("utf-8")
    if normalized == "LINE":
        digest = hmac.new(secret_bytes, raw_body, hashlib.sha256).digest()
        return base64.b64encode(digest).decode("ascii")
    if timestamp is not None:
        _require_nonblank(timestamp, "timestamp")
        signing_payload = f"{timestamp}.".encode("utf-8") + raw_body
    else:
        signing_payload = raw_body
    return "sha256=" + hmac.new(secret_bytes, signing_payload, hashlib.sha256).hexdigest()


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    matched: list[str] = []
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            if type(value) is not str:
                raise SignatureVerificationError(f"webhook header {name} must be a string")
            matched.append(value)
    if not matched:
        return None
    if len(matched) > 1:
        raise SignatureVerificationError(f"duplicate webhook header {name}")
    return matched[0]


def _parse_attachments(raw_items: object) -> tuple[VerifiedTextAttachment, ...]:
    if raw_items is None:
        return ()
    if not isinstance(raw_items, list):
        raise EnvelopeValidationError("attachments must be a JSON array")
    attachments: list[VerifiedTextAttachment] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise EnvelopeValidationError("each attachment must be a JSON object")
        try:
            attachments.append(
                VerifiedTextAttachment(
                    attachment_id=item["attachment_id"],
                    source_id=item["source_id"],
                    scope_id=item["scope_id"],
                    evidence_ref_id=item["evidence_ref_id"],
                    external_ref=item["external_ref"],
                    source_revision=item["source_revision"],
                    observed_at=item["observed_at"],
                    purpose=item["purpose"],
                    visibility=item["visibility"],
                    retention=item["retention"],
                    payload_hash=item["payload_hash"],
                    media_kind=item["media_kind"],
                    content_ref_id=item.get("content_ref_id"),
                    usage=item.get("usage", "ACTIVE"),
                )
            )
        except KeyError as exc:
            raise EnvelopeValidationError(f"attachment missing required field: {exc}") from exc
    return tuple(attachments)


def _require_payload_field(payload: Mapping[str, Any], field_name: str) -> Any:
    if field_name not in payload:
        raise EnvelopeValidationError(f"webhook payload missing required field: {field_name!r}")
    return payload[field_name]


class SignedTextWebhookVerifier:
    """以伺服器端帳號路由與原始位元組 HMAC-SHA256 驗證文字渠道 webhook。"""

    def __init__(
        self,
        accounts: Mapping[str, WebhookAccountConfig],
        *,
        resolve_binding: Callable[[TextChannelAdapter, VerifiedInboundTextEnvelope], Any] | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        if not isinstance(accounts, Mapping):
            raise EnvelopeValidationError("accounts must be a mapping")
        copied: dict[str, WebhookAccountConfig] = {}
        for key, cfg in accounts.items():
            if not isinstance(cfg, WebhookAccountConfig):
                raise EnvelopeValidationError("account config must be WebhookAccountConfig")
            if key != cfg.route_key:
                raise EnvelopeValidationError(
                    f"webhook route key {key!r} does not match config.route_key {cfg.route_key!r}"
                )
            copied[key] = cfg
        self._accounts = MappingProxyType(copied)
        self._resolve_binding = resolve_binding
        self._clock = clock

    def verify_raw_request(
        self, request: RawWebhookRequest, *, now: str
    ) -> VerifiedWebhookPayload:
        """驗簽原始請求並核對路由、時間戳偏移及任何 payload 自稱之範圍欄位。"""
        if not isinstance(request, RawWebhookRequest):
            raise SignatureVerificationError("request must be a RawWebhookRequest")
        now_dt = _parse_timestamp(now, "now")
        cfg = self._accounts.get(request.route_key)
        if cfg is None:
            raise SignatureVerificationError("unknown webhook route")
        channel_type = request.channel_type.strip().upper()
        if channel_type != cfg.adapter.channel_type:
            raise ScopeMismatchError("webhook channel does not match account route")

        sig_header_name, ts_header_name = _HEADER_NAMES_BY_CHANNEL[channel_type]
        raw_signature = _header_value(request.headers, sig_header_name)
        if raw_signature is None or not raw_signature.strip():
            raise SignatureVerificationError(f"missing webhook signature header {sig_header_name}")
        actual_sig = raw_signature.strip()

        raw_timestamp = _header_value(request.headers, ts_header_name)
        timestamp: str | None = None
        if raw_timestamp is None:
            if cfg.require_timestamp:
                raise SignatureVerificationError(
                    f"missing webhook timestamp header {ts_header_name}"
                )
        else:
            timestamp = raw_timestamp.strip()
            try:
                ts_dt = _parse_timestamp(timestamp, ts_header_name)
            except EnvelopeValidationError as exc:
                raise SignatureVerificationError(f"invalid webhook timestamp: {exc}") from exc
            if abs((now_dt - ts_dt).total_seconds()) > cfg.max_clock_skew_seconds:
                raise SignatureVerificationError("webhook timestamp outside allowed skew")

        expected_sig = compute_webhook_signature(
            channel_type,
            signing_secret=cfg.signing_secret,
            raw_body=request.raw_body,
            timestamp=timestamp if channel_type != "LINE" else None,
        )
        if not hmac.compare_digest(actual_sig, expected_sig):
            raise SignatureVerificationError("invalid webhook signature")

        try:
            parsed = json.loads(request.raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SignatureVerificationError("webhook raw_body must be valid UTF-8 JSON") from exc
        if type(parsed) is not dict:
            raise SignatureVerificationError("webhook JSON body must be an object")

        # Never trust payload-claimed identity or scope flags.  When present,
        # reject any mismatch against the server-selected route configuration.
        for field_name, expected in (
            ("tenant_id", cfg.adapter.tenant_id),
            ("account_id", cfg.adapter.account_id),
            ("environment", cfg.adapter.environment),
        ):
            if field_name in parsed and parsed[field_name] != expected:
                raise ScopeMismatchError(
                    f"webhook payload {field_name} does not match server account route"
                )
        if "channel_type" in parsed and (
            type(parsed["channel_type"]) is not str
            or parsed["channel_type"].strip().upper() != cfg.adapter.channel_type
        ):
            raise ScopeMismatchError("webhook payload channel_type does not match server account route")
        if "producer" in parsed and parsed["producer"] != cfg.adapter.producer:
            raise ScopeMismatchError("webhook payload producer does not match server account route")
        if (
            cfg.adapter.external_inbox_ref is not None
            and "external_inbox_ref" in parsed
            and parsed["external_inbox_ref"] != cfg.adapter.external_inbox_ref
        ):
            raise ScopeMismatchError(
                "webhook payload external_inbox_ref does not match server account route"
            )

        sig_digest = hashlib.sha256(actual_sig.encode("utf-8")).hexdigest()[:16]
        body_digest = hashlib.sha256(request.raw_body).hexdigest()
        return VerifiedWebhookPayload(
            adapter=cfg.adapter,
            payload=parsed,
            signature_ref=f"{cfg.signature_version}:{sig_digest}",
            raw_body_sha256=body_digest,
            received_at=request.received_at,
        )

    def verify_inbound_envelope(
        self, request: RawWebhookRequest, *, now: str
    ) -> tuple[TextChannelAdapter, VerifiedInboundTextEnvelope]:
        """驗簽原始請求並組裝伺服器端擁有的 ``VerifiedInboundTextEnvelope``。"""
        verified = self.verify_raw_request(request, now=now)
        adapter = verified.adapter
        payload = verified.payload
        attachments = _parse_attachments(payload.get("attachments"))
        envelope = VerifiedInboundTextEnvelope(
            tenant_id=adapter.tenant_id,
            account_id=adapter.account_id,
            environment=adapter.environment,
            channel_type=adapter.channel_type,
            producer=adapter.producer,
            source_event_id=_require_payload_field(payload, "source_event_id"),
            external_conversation_ref=_require_payload_field(payload, "external_conversation_ref"),
            provider_session_ref=_require_payload_field(payload, "provider_session_ref"),
            external_actor_ref=_require_payload_field(payload, "external_actor_ref"),
            occurred_at=_require_payload_field(payload, "occurred_at"),
            received_at=verified.received_at,
            text=payload.get("text", ""),
            raw_source=deepcopy(payload),
            signature_verified=True,
            signature_ref=verified.signature_ref,
            display_name=payload.get("display_name", ""),
            attachments=attachments,
            visibility=payload.get("visibility", "traveler_visible"),
            retention=payload.get("retention", "RETAINED"),
            content_ref_id=payload.get("content_ref_id"),
            external_inbox_ref=(
                adapter.external_inbox_ref
                if adapter.external_inbox_ref is not None
                else payload.get("external_inbox_ref")
            ),
        )
        return adapter, envelope

    def verify_delivery_receipt_envelope(
        self, request: RawWebhookRequest, *, now: str
    ) -> tuple[TextChannelAdapter, VerifiedDeliveryReceiptEnvelope]:
        """驗簽原始請求並組裝 ``VerifiedDeliveryReceiptEnvelope``。"""
        verified = self.verify_raw_request(request, now=now)
        adapter = verified.adapter
        payload = verified.payload
        envelope = VerifiedDeliveryReceiptEnvelope(
            tenant_id=adapter.tenant_id,
            account_id=adapter.account_id,
            environment=adapter.environment,
            channel_type=adapter.channel_type,
            producer=adapter.producer,
            source_event_id=_require_payload_field(payload, "source_event_id"),
            response_event_id=_require_payload_field(payload, "response_event_id"),
            attempt=_require_payload_field(payload, "attempt"),
            receipt_kind=_require_payload_field(payload, "receipt_kind"),
            occurred_at=_require_payload_field(payload, "occurred_at"),
            received_at=verified.received_at,
            raw_source=deepcopy(payload),
            signature_verified=True,
            signature_ref=verified.signature_ref,
            external_ref=payload.get("external_ref"),
            read_at=payload.get("read_at"),
            read_evidence_ref_id=payload.get("read_evidence_ref_id"),
            retention=payload.get("retention", "METADATA_ONLY"),
            content_ref_id=payload.get("content_ref_id"),
            external_inbox_ref=(
                adapter.external_inbox_ref
                if adapter.external_inbox_ref is not None
                else payload.get("external_inbox_ref")
            ),
        )
        return adapter, envelope

    def verify_external_close_envelope(
        self, request: RawWebhookRequest, *, now: str
    ) -> tuple[TextChannelAdapter, VerifiedExternalConversationCloseEnvelope]:
        """驗簽原始請求並組裝外部客服台關單通知封套。"""
        verified = self.verify_raw_request(request, now=now)
        adapter = verified.adapter
        payload = verified.payload
        envelope = VerifiedExternalConversationCloseEnvelope(
            tenant_id=adapter.tenant_id,
            account_id=adapter.account_id,
            environment=adapter.environment,
            channel_type=adapter.channel_type,
            producer=adapter.producer,
            source_event_id=_require_payload_field(payload, "source_event_id"),
            external_conversation_ref=_require_payload_field(payload, "external_conversation_ref"),
            provider_session_ref=_require_payload_field(payload, "provider_session_ref"),
            external_status=_require_payload_field(payload, "external_status"),
            occurred_at=_require_payload_field(payload, "occurred_at"),
            received_at=verified.received_at,
            raw_source=deepcopy(payload),
            signature_verified=True,
            signature_ref=verified.signature_ref,
            external_inbox_ref=(
                adapter.external_inbox_ref
                if adapter.external_inbox_ref is not None
                else payload.get("external_inbox_ref")
            ),
        )
        return adapter, envelope

    def verify_inbound(self, raw_event: object) -> Any:
        """實作 ``services.conversations.ingress.TrustedTextIngressVerifier``。"""
        if not isinstance(raw_event, RawWebhookRequest):
            raise SignatureVerificationError("verify_inbound requires a RawWebhookRequest")
        if self._resolve_binding is None or self._clock is None:
            raise EnvelopeValidationError(
                "verify_inbound requires resolve_binding and clock callbacks"
            )
        adapter, envelope = self.verify_inbound_envelope(raw_event, now=self._clock())
        binding = self._resolve_binding(adapter, envelope)
        from services.conversations.ingress import VerifiedTextIngress

        return VerifiedTextIngress(
            adapter=adapter,
            envelope=envelope,
            binding=binding,
            connector_account_id=adapter.account_id,
        )
