"""文字渠道（LINE、WEB、EMAIL）已驗證來源封套與共用事件／投遞收據映射器。

本模組為無狀態的 connector 邊界，只負責：
1. 檢查帳號能力（沿用 ``connectors.base.Connector`` 的四維度能力模型）；
2. 阻擋尚未被共用契約支援的 OTA 渠道，並列出具體缺件；
3. 將已通過外部簽章驗證與租戶路由的文字／附件／投遞回執封套，轉成符合
   ``specs/full_v1/shared/conversation-event.schema.json``（1.1）的
   ``ChannelConversation``、``ChannelSession``、``ConversationEvent``、
   ``ResponseDelivery``、``EvidenceLink`` 與相容 ``services/conversations/inbound.py``
   的 ``InboundCapture``。

本模組不建立 inbox 持久層、不實作簽章服務、不持有交易執行權，也不維護文字專用對話狀態。
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import re
from types import MappingProxyType
from typing import Any, Literal

from connectors.base import Connector
from connectors.errors import CapabilityUnavailableError
from connectors.types import (
    AuthorizationState,
    CapabilityDescriptor,
    ConnectorMode,
    MerchantConsentState,
    OperationalAvailability,
    SideEffect,
    SupportLevel,
)
from services.conversations.identity_resolution import Message, Subject
from services.conversations.inbound import _canonical_hash


SUPPORTED_TEXT_CHANNELS = frozenset({"LINE", "WEB", "EMAIL"})
KNOWN_OTA_CHANNELS = frozenset(
    {"OTA", "BOOKING_COM", "AGODA", "EXPEDIA", "AIRBNB", "KLOOK", "TRIP_COM"}
)
ENVIRONMENTS = frozenset({"MOCK", "SANDBOX", "PRODUCTION"})
DELIVERY_STATUSES = frozenset({"QUEUED", "ACCEPTED", "DELIVERED", "FAILED", "UNKNOWN"})
RECEIPT_KINDS = frozenset({"QUEUED", "ACCEPTED", "DELIVERED", "FAILED", "UNKNOWN", "READ"})
VISIBILITIES = frozenset({"traveler_visible", "internal", "restricted"})
RETENTIONS = frozenset({"RETAINED", "METADATA_ONLY"})
SOURCE_USAGES = frozenset({"ACTIVE", "HISTORICAL_ONLY"})
MEDIA_KINDS = frozenset({"IMAGE", "DOCUMENT", "AUDIO", "VIDEO"})
SESSION_STATUSES = frozenset({"CONNECTING", "ACTIVE", "TRANSFERRING", "DISCONNECTED", "CLOSED"})
DELIVERY_ACTOR_KINDS = frozenset({"CHANNEL_PRINCIPAL", "SYSTEM"})
OPT_IN_STATUSES = frozenset({"GRANTED", "NOT_GRANTED", "REVOKED", "EXPIRED"})
EXTERNAL_CLOSE_STATUSES = frozenset({"CLOSED", "RESOLVED"})

CAPABILITY_INBOUND = "text.inbound"
CAPABILITY_OUTBOUND = "text.outbound"
CAPABILITY_DELIVERY_RECEIPT = "text.delivery_receipt"
CAPABILITY_READ_RECEIPT = "text.read_receipt"
TEXT_CAPABILITY_SIDE_EFFECTS: Mapping[str, SideEffect] = MappingProxyType(
    {
        CAPABILITY_INBOUND: SideEffect.READ,
        CAPABILITY_OUTBOUND: SideEffect.WRITE,
        CAPABILITY_DELIVERY_RECEIPT: SideEffect.READ,
        CAPABILITY_READ_RECEIPT: SideEffect.READ,
    }
)
TEXT_CAPABILITY_KEYS = tuple(TEXT_CAPABILITY_SIDE_EFFECTS)

ALLOWED_ATTACHMENT_VISIBILITIES: dict[str, frozenset[str]] = {
    "INQUIRY_ATTACHMENT": frozenset({"traveler_visible", "internal", "restricted"}),
    "BOOKING_DOCUMENT": frozenset({"internal", "restricted"}),
    "COMPLAINT_EVIDENCE": frozenset({"internal", "restricted"}),
    "IDENTITY_PROOF": frozenset({"restricted"}),
    "PAYMENT_PROOF": frozenset({"restricted"}),
}

_NEXT_ACTION_BY_STATUS: dict[str, str] = {
    "QUEUED": "WAIT",
    "ACCEPTED": "WAIT",
    "UNKNOWN": "RECONCILE",
    "FAILED": "CHECK_RESEND_POLICY",
    "DELIVERED": "NONE",
}

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)\Z"
)
_OTA_PREFIXES = ("OTA_", "OTA:", "OTA-")


@dataclass(frozen=True)
class ChannelCapabilityGap:
    """描述共用契約或渠道帳號目前尚未具備的項目。"""

    code: str
    area: str
    summary: str
    contract_ref: str


@dataclass(frozen=True)
class ChannelCapabilitySummary:
    """渠道在共用契約下的支援範圍與缺件清單。"""

    channel_type: str
    supported_by_shared_contract: bool
    capabilities: Mapping[str, CapabilityDescriptor]
    missing_items: tuple[ChannelCapabilityGap, ...]


OTA_MISSING_CAPABILITIES: tuple[ChannelCapabilityGap, ...] = (
    ChannelCapabilityGap(
        code="canonical_schema_channel_type",
        area="contract",
        summary="conversation-event.schema.json 的 ChannelConversation.channel_type 僅列舉 LINE、WEB、VOICE、EMAIL，尚未包含 OTA。",
        contract_ref="specs/full_v1/shared/conversation-event.schema.json#/$defs/ChannelConversation/properties/channel_type",
    ),
    ChannelCapabilityGap(
        code="provider_webhook_and_signature_contract",
        area="ingress",
        summary="尚未綁定經過驗證的 OTA 訊息 webhook 封套、簽章驗證方式與耐久 ACK 協定。",
        contract_ref="docs/sd/full-v1-contract-delta.md",
    ),
    ChannelCapabilityGap(
        code="account_capability_evidence",
        area="capability",
        summary="缺少逐帳號的 capability_evidence（技術支援、授權狀態、商家同意、營運可用性與 API 產品版本）。",
        contract_ref="db/migrations/0014_full_v1_contracts.up.sql",
    ),
    ChannelCapabilityGap(
        code="delivery_and_read_receipt_semantics",
        area="delivery",
        summary="OTA 投遞與已讀回執保證、外部訊息識別持久性尚未經沙盒或正式帳號驗證。",
        contract_ref="specs/full_v1/shared/conversation-event.schema.json#/$defs/ResponseDelivery",
    ),
    ChannelCapabilityGap(
        code="attachment_and_pii_retention_policy",
        area="data_governance",
        summary="OTA 附件下載授權、用途限制與保留期限／到期清除邊界尚未完成契約化。",
        contract_ref="specs/full_v1/shared/conversation-event.schema.json#/$defs/EvidenceLink",
    ),
)


class TextMappingError(ValueError):
    """文字渠道映射層的基底錯誤。"""


class EnvelopeValidationError(TextMappingError):
    """輸入封套或附件欄位不符合共用契約與安全邊界。"""


class ScopeMismatchError(TextMappingError):
    """租戶、帳號、環境、渠道、producer 或 session／conversation／case 範圍不符。"""


class ChannelOptInError(PermissionError):
    """文字渠道 opt-in 缺失、未授權、已撤回、已到期或範圍不符。"""


class ReplayConflictError(TextMappingError):
    """同一來源事件鍵出現不同內容或不同歸屬，必須隔離不得覆寫或重送。"""

    def __init__(
        self,
        message: str,
        *,
        source_event_id: str,
        existing_event_id: str | None = None,
    ) -> None:
        self.source_event_id = source_event_id
        self.existing_event_id = existing_event_id
        super().__init__(message)


class UnsupportedChannelError(CapabilityUnavailableError):
    """渠道尚未被現有共用契約支援（如 OTA），必須明列缺件並立即停止該操作。"""

    def __init__(
        self,
        channel_type: str,
        missing_items: tuple[ChannelCapabilityGap, ...],
    ) -> None:
        self.channel_type = channel_type
        self.missing_items = missing_items
        self.stopped = True
        descriptor = CapabilityDescriptor(
            capability_key=f"channel.{channel_type.lower()}",
            support=SupportLevel.UNSUPPORTED,
            authorization_state=AuthorizationState.MISSING,
            merchant_consent=MerchantConsentState.MISSING,
            operational_availability=OperationalAvailability.UNAVAILABLE,
            mode=ConnectorMode.ASYNC,
            inventory_model="TEXT_MESSAGING",
            side_effect=SideEffect.READ,
            restrictions=tuple(gap.code for gap in missing_items),
        )
        super().__init__(descriptor.capability_key, descriptor)


def _require_nonblank(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise EnvelopeValidationError(f"{label} must be a non-blank string")
    return value


def _require_uuid(value: object, label: str) -> str:
    if type(value) is not str or _UUID_RE.fullmatch(value) is None:
        raise EnvelopeValidationError(f"{label} must be a lower-case hyphenated UUID")
    return value


def _require_sha256(value: object, label: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise EnvelopeValidationError(f"{label} must be a lower-case SHA-256 hex digest")
    return value


def _parse_timestamp(value: object, label: str) -> datetime:
    if type(value) is not str or _TIMESTAMP_RE.fullmatch(value) is None:
        raise EnvelopeValidationError(f"{label} must be an ISO-8601 timestamp with timezone")
    try:
        return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    except ValueError as exc:
        raise EnvelopeValidationError(f"{label} is not a valid calendar timestamp") from exc


def _require_timestamp(value: object, label: str) -> str:
    _parse_timestamp(value, label)
    return value  # type: ignore[return-value]


def _require_pos_int(value: object, label: str) -> int:
    if type(value) is not int or value < 1:
        raise EnvelopeValidationError(f"{label} must be a positive integer")
    return value


def _require_nonneg_int(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise EnvelopeValidationError(f"{label} must be a non-negative integer")
    return value


def _require_raw_source(value: object) -> dict[str, Any]:
    if type(value) is not dict:
        raise EnvelopeValidationError("raw_source must be a JSON object")
    try:
        _canonical_hash(value)
    except ValueError as exc:
        raise EnvelopeValidationError("raw_source must be canonical JSON data") from exc
    return value


def _require_retention_ref(retention: object, content_ref_id: object) -> None:
    if type(retention) is not str or retention not in RETENTIONS:
        raise EnvelopeValidationError("unsupported retention policy")
    if retention == "RETAINED":
        _require_uuid(content_ref_id, "content_ref_id")
    elif content_ref_id is not None:
        raise EnvelopeValidationError("METADATA_ONLY retention must not carry content_ref_id")


def _tenant_ref(tenant_id: str, ref_id: str) -> dict[str, str]:
    return {"tenant_id": tenant_id, "id": ref_id}


def is_ota_channel(channel_type: str) -> bool:
    """判斷渠道識別是否屬於 OTA 訊息類型。"""
    if type(channel_type) is not str or not channel_type.strip():
        return False
    normalized = channel_type.strip().upper()
    return normalized in KNOWN_OTA_CHANNELS or normalized.startswith(_OTA_PREFIXES)


def ensure_supported_text_channel(channel_type: str) -> str:
    """確保文字渠道受現有共用契約支援；OTA 一律列出缺件並停止操作。"""
    if type(channel_type) is not str or not channel_type.strip():
        raise EnvelopeValidationError("channel_type must be a non-blank string")
    normalized = channel_type.strip().upper()
    if is_ota_channel(normalized):
        raise UnsupportedChannelError(normalized, OTA_MISSING_CAPABILITIES)
    if normalized not in SUPPORTED_TEXT_CHANNELS:
        raise EnvelopeValidationError(f"unsupported text channel_type: {channel_type!r}")
    return normalized


def missing_capability_dimensions(descriptor: CapabilityDescriptor) -> tuple[str, ...]:
    """列出四個獨立維度中未滿足呼叫條件的項目。"""
    missing: list[str] = []
    if descriptor.support is not SupportLevel.SUPPORTED:
        missing.append(f"support={descriptor.support.value}")
    if descriptor.authorization_state is not AuthorizationState.ACTIVE:
        missing.append(f"authorization_state={descriptor.authorization_state.value}")
    if descriptor.merchant_consent is not MerchantConsentState.GRANTED:
        missing.append(f"merchant_consent={descriptor.merchant_consent.value}")
    if descriptor.operational_availability is not OperationalAvailability.AVAILABLE:
        missing.append(f"operational_availability={descriptor.operational_availability.value}")
    return tuple(missing)


def text_capability_side_effect(capability_key: str) -> SideEffect:
    """回傳正式文字操作鍵對應的預期 SideEffect。"""
    expected = TEXT_CAPABILITY_SIDE_EFFECTS.get(capability_key)
    if expected is None:
        raise EnvelopeValidationError(f"unsupported text capability_key: {capability_key!r}")
    return expected


def _text_capability_mismatches(
    capability_key: str,
    descriptor: CapabilityDescriptor,
    expected_side_effect: SideEffect,
) -> tuple[str, ...]:
    """回傳單一能力描述不符正式操作契約的所有條件（四維、能力鍵與讀寫條件）。"""
    mismatches = list(missing_capability_dimensions(descriptor))
    if descriptor.capability_key != capability_key:
        mismatches.append(f"capability_key={descriptor.capability_key}")
    if descriptor.side_effect is not expected_side_effect:
        actual = getattr(descriptor.side_effect, "value", str(descriptor.side_effect))
        mismatches.append(f"side_effect={actual}")
    return tuple(mismatches)


def _capability_gap_code(capability_key: str, dimension: str | None = None) -> str:
    """將正式能力鍵與四維狀態轉為穩定、可呈現的缺件識別碼。"""
    key = capability_key.replace(".", "_")
    return f"missing_{key}" if dimension is None else f"{key}_{dimension.replace('=', '_').lower()}"


def _account_capability_gaps(
    capabilities: Mapping[str, CapabilityDescriptor],
) -> tuple[ChannelCapabilityGap, ...]:
    """逐一摘要文字帳號的正式能力鍵與不可呼叫條件。

    ``None`` 表示呼叫端採用既有合成預設；空 mapping 則是帳號明示沒有
    能力證據，兩者不能混為一談。未知鍵保留在摘要的 capabilities 中，但不會
    取代四個正式文字操作的證據。
    """
    gaps: list[ChannelCapabilityGap] = []
    for capability_key, expected_side_effect in TEXT_CAPABILITY_SIDE_EFFECTS.items():
        descriptor = capabilities.get(capability_key)
        if descriptor is None:
            gaps.append(
                ChannelCapabilityGap(
                    code=_capability_gap_code(capability_key),
                    area="capability",
                    summary=f"帳號能力表未宣告正式文字能力 {capability_key}。",
                    contract_ref="docs/sd/connector-result-and-reconciliation.md#2",
                )
            )
            continue
        for mismatch in _text_capability_mismatches(
            capability_key, descriptor, expected_side_effect
        ):
            if mismatch.startswith("capability_key="):
                actual = mismatch.split("=", 1)[1]
                gaps.append(
                    ChannelCapabilityGap(
                        code=_capability_gap_code(capability_key, "capability_key_mismatch"),
                        area="capability",
                        summary=f"帳號的 {capability_key} 能力鍵錯配（宣告為 {actual!r}，預期為 {capability_key!r}）。",
                        contract_ref="docs/sd/connector-result-and-reconciliation.md#2",
                    )
                )
            elif mismatch.startswith("side_effect="):
                actual = mismatch.split("=", 1)[1]
                gaps.append(
                    ChannelCapabilityGap(
                        code=_capability_gap_code(capability_key, mismatch),
                        area="capability",
                        summary=f"帳號的 {capability_key} 宣告 side_effect={actual}，但正式操作需要 {expected_side_effect.value}。",
                        contract_ref="docs/sd/connector-result-and-reconciliation.md#2",
                    )
                )
            else:
                gaps.append(
                    ChannelCapabilityGap(
                        code=_capability_gap_code(capability_key, mismatch),
                        area="account_availability",
                        summary=f"帳號的 {capability_key} 未滿足 {mismatch}。",
                        contract_ref="docs/sd/connector-result-and-reconciliation.md#2",
                    )
                )
    return tuple(gaps)


def default_text_capabilities(
    channel_type: str,
    *,
    authorization_state: AuthorizationState = AuthorizationState.ACTIVE,
    merchant_consent: MerchantConsentState = MerchantConsentState.GRANTED,
    operational_availability: OperationalAvailability = OperationalAvailability.AVAILABLE,
    delivery_receipt_supported: bool = True,
    read_receipt_supported: bool | None = None,
) -> dict[str, CapabilityDescriptor]:
    """建立合成／預設文字帳號能力描述；未經驗證前不推定 LINE／EMAIL 具已讀回執。"""
    normalized = ensure_supported_text_channel(channel_type)
    if type(delivery_receipt_supported) is not bool:
        raise EnvelopeValidationError("delivery_receipt_supported must be a boolean")
    if read_receipt_supported is None:
        read_supported = normalized == "WEB"
    elif type(read_receipt_supported) is bool:
        read_supported = read_receipt_supported
    else:
        raise EnvelopeValidationError("read_receipt_supported must be a boolean or None")

    def _desc(key: str, side_effect: SideEffect, supported: bool) -> CapabilityDescriptor:
        return CapabilityDescriptor(
            capability_key=key,
            support=SupportLevel.SUPPORTED if supported else SupportLevel.UNSUPPORTED,
            authorization_state=authorization_state,
            merchant_consent=merchant_consent,
            operational_availability=operational_availability,
            mode=ConnectorMode.ASYNC,
            inventory_model="TEXT_MESSAGING",
            side_effect=side_effect,
        )

    support_by_key = {
        CAPABILITY_INBOUND: True,
        CAPABILITY_OUTBOUND: True,
        CAPABILITY_DELIVERY_RECEIPT: delivery_receipt_supported,
        CAPABILITY_READ_RECEIPT: read_supported,
    }
    return {
        key: _desc(key, side_effect, support_by_key[key])
        for key, side_effect in TEXT_CAPABILITY_SIDE_EFFECTS.items()
    }


def describe_channel_support(
    channel_type: str,
    capabilities: Mapping[str, CapabilityDescriptor] | None = None,
) -> ChannelCapabilitySummary:
    """回傳渠道契約與帳號能力摘要；OTA 仍以既有缺件停止操作。"""
    if type(channel_type) is not str or not channel_type.strip():
        raise EnvelopeValidationError("channel_type must be a non-blank string")
    normalized = channel_type.strip().upper()
    if is_ota_channel(normalized):
        return ChannelCapabilitySummary(
            channel_type=normalized,
            supported_by_shared_contract=False,
            capabilities={},
            missing_items=OTA_MISSING_CAPABILITIES,
        )
    ensure_supported_text_channel(normalized)
    caps = dict(capabilities) if capabilities is not None else default_text_capabilities(normalized)
    return ChannelCapabilitySummary(
        channel_type=normalized,
        supported_by_shared_contract=True,
        capabilities=caps,
        missing_items=_account_capability_gaps(caps),
    )


@dataclass(frozen=True)
class VerifiedTextAttachment:
    """已驗證來源的附件參照與用途／可見性／保留邊界。"""

    attachment_id: str
    source_id: str
    scope_id: str
    evidence_ref_id: str
    external_ref: str
    source_revision: str
    observed_at: str
    purpose: str
    visibility: Literal["traveler_visible", "internal", "restricted"]
    retention: Literal["RETAINED", "METADATA_ONLY"]
    payload_hash: str
    media_kind: Literal["IMAGE", "DOCUMENT", "AUDIO", "VIDEO"]
    content_ref_id: str | None = None
    usage: Literal["ACTIVE", "HISTORICAL_ONLY"] = "ACTIVE"

    def __post_init__(self) -> None:
        _require_uuid(self.attachment_id, "attachment_id")
        _require_uuid(self.source_id, "source_id")
        _require_uuid(self.scope_id, "scope_id")
        _require_uuid(self.evidence_ref_id, "evidence_ref_id")
        _require_nonblank(self.external_ref, "attachment.external_ref")
        _require_nonblank(self.source_revision, "attachment.source_revision")
        _require_timestamp(self.observed_at, "attachment.observed_at")
        _require_sha256(self.payload_hash, "attachment.payload_hash")
        _require_retention_ref(self.retention, self.content_ref_id)
        if type(self.media_kind) is not str or self.media_kind not in MEDIA_KINDS:
            raise EnvelopeValidationError(f"unsupported attachment media_kind: {self.media_kind!r}")
        if type(self.usage) is not str or self.usage not in SOURCE_USAGES:
            raise EnvelopeValidationError(f"unsupported attachment usage: {self.usage!r}")
        if type(self.purpose) is not str or self.purpose not in ALLOWED_ATTACHMENT_VISIBILITIES:
            raise EnvelopeValidationError(f"disallowed attachment purpose: {self.purpose!r}")
        if type(self.visibility) is not str or self.visibility not in VISIBILITIES:
            raise EnvelopeValidationError(f"unsupported attachment visibility: {self.visibility!r}")
        allowed_vis = ALLOWED_ATTACHMENT_VISIBILITIES[self.purpose]
        if self.visibility not in allowed_vis:
            raise EnvelopeValidationError(
                f"attachment purpose {self.purpose!r} forbids visibility {self.visibility!r}"
            )


@dataclass(frozen=True)
class VerifiedInboundTextEnvelope:
    """已通過上游驗簽與租戶路由的文字入站封套。"""

    tenant_id: str
    account_id: str
    environment: str
    channel_type: str
    producer: str
    source_event_id: str
    external_conversation_ref: str
    provider_session_ref: str
    external_actor_ref: str
    occurred_at: str
    received_at: str
    text: str
    raw_source: dict[str, Any]
    signature_verified: bool
    signature_ref: str
    display_name: str = ""
    attachments: tuple[VerifiedTextAttachment, ...] = ()
    visibility: Literal["traveler_visible", "internal", "restricted"] = "traveler_visible"
    retention: Literal["RETAINED", "METADATA_ONLY"] = "RETAINED"
    content_ref_id: str | None = None
    external_inbox_ref: str | None = None

    def __post_init__(self) -> None:
        ensure_supported_text_channel(self.channel_type)
        if type(self.signature_verified) is not bool or self.signature_verified is not True:
            raise EnvelopeValidationError("signature_verified must be True before mapping")
        _require_nonblank(self.signature_ref, "signature_ref")
        _require_uuid(self.tenant_id, "tenant_id")
        _require_uuid(self.account_id, "account_id")
        if type(self.environment) is not str or self.environment not in ENVIRONMENTS:
            raise EnvelopeValidationError(f"unsupported environment: {self.environment!r}")
        _require_nonblank(self.producer, "producer")
        _require_nonblank(self.source_event_id, "source_event_id")
        _require_nonblank(self.external_conversation_ref, "external_conversation_ref")
        _require_nonblank(self.provider_session_ref, "provider_session_ref")
        _require_nonblank(self.external_actor_ref, "external_actor_ref")
        _require_timestamp(self.occurred_at, "occurred_at")
        _require_timestamp(self.received_at, "received_at")
        _require_raw_source(self.raw_source)
        if type(self.display_name) is not str:
            raise EnvelopeValidationError("display_name must be a string")
        if type(self.visibility) is not str or self.visibility not in VISIBILITIES:
            raise EnvelopeValidationError(f"unsupported visibility: {self.visibility!r}")
        _require_retention_ref(self.retention, self.content_ref_id)
        if type(self.attachments) is not tuple or any(
            not isinstance(item, VerifiedTextAttachment) for item in self.attachments
        ):
            raise EnvelopeValidationError("attachments must be a tuple of VerifiedTextAttachment")
        if self.external_inbox_ref is not None:
            _require_nonblank(self.external_inbox_ref, "external_inbox_ref")
        if type(self.text) is not str:
            raise EnvelopeValidationError("text must be a string")
        if not self.text.strip() and not self.attachments:
            raise EnvelopeValidationError("inbound text envelope requires non-blank text or attachments")


@dataclass(frozen=True)
class VerifiedDeliveryReceiptEnvelope:
    """已通過上游驗簽與租戶路由的渠道投遞／已讀回執封套。"""

    tenant_id: str
    account_id: str
    environment: str
    channel_type: str
    producer: str
    source_event_id: str
    response_event_id: str
    attempt: int
    receipt_kind: Literal["QUEUED", "ACCEPTED", "DELIVERED", "FAILED", "UNKNOWN", "READ"]
    occurred_at: str
    received_at: str
    raw_source: dict[str, Any]
    signature_verified: bool
    signature_ref: str
    external_ref: str | None = None
    read_at: str | None = None
    read_evidence_ref_id: str | None = None
    retention: Literal["RETAINED", "METADATA_ONLY"] = "METADATA_ONLY"
    content_ref_id: str | None = None
    external_inbox_ref: str | None = None

    def __post_init__(self) -> None:
        ensure_supported_text_channel(self.channel_type)
        if type(self.signature_verified) is not bool or self.signature_verified is not True:
            raise EnvelopeValidationError("signature_verified must be True before mapping")
        _require_nonblank(self.signature_ref, "signature_ref")
        _require_uuid(self.tenant_id, "tenant_id")
        _require_uuid(self.account_id, "account_id")
        _require_uuid(self.response_event_id, "response_event_id")
        if type(self.environment) is not str or self.environment not in ENVIRONMENTS:
            raise EnvelopeValidationError(f"unsupported environment: {self.environment!r}")
        _require_nonblank(self.producer, "producer")
        _require_nonblank(self.source_event_id, "source_event_id")
        _require_pos_int(self.attempt, "attempt")
        if type(self.receipt_kind) is not str or self.receipt_kind not in RECEIPT_KINDS:
            raise EnvelopeValidationError(f"unsupported receipt_kind: {self.receipt_kind!r}")
        _require_timestamp(self.occurred_at, "occurred_at")
        _require_timestamp(self.received_at, "received_at")
        _require_raw_source(self.raw_source)
        _require_retention_ref(self.retention, self.content_ref_id)
        if self.external_inbox_ref is not None:
            _require_nonblank(self.external_inbox_ref, "external_inbox_ref")
        if self.external_ref is not None:
            _require_nonblank(self.external_ref, "external_ref")
        if self.receipt_kind in ("ACCEPTED", "DELIVERED", "READ") and self.external_ref is None:
            raise EnvelopeValidationError(f"receipt_kind {self.receipt_kind!r} requires external_ref")
        if self.receipt_kind == "READ":
            _require_timestamp(self.read_at, "read_at")
            _require_uuid(self.read_evidence_ref_id, "read_evidence_ref_id")
        elif self.read_at is not None or self.read_evidence_ref_id is not None:
            raise EnvelopeValidationError(
                "only READ receipts may include read_at or read_evidence_ref_id"
            )


@dataclass(frozen=True)
class VerifiedExternalConversationCloseEnvelope:
    """已通過上游驗簽與租戶路由的外部客服台關單／結案通知封套。

    外部客服台關閉對話只能關閉對應 ``ChannelSession``，不得自動結束未完成
    ``Work`` 或 ``Case``。
    """

    tenant_id: str
    account_id: str
    environment: str
    channel_type: str
    producer: str
    source_event_id: str
    external_conversation_ref: str
    provider_session_ref: str
    external_status: Literal["CLOSED", "RESOLVED"]
    occurred_at: str
    received_at: str
    raw_source: dict[str, Any]
    signature_verified: bool
    signature_ref: str
    external_inbox_ref: str | None = None

    def __post_init__(self) -> None:
        ensure_supported_text_channel(self.channel_type)
        if type(self.signature_verified) is not bool or self.signature_verified is not True:
            raise EnvelopeValidationError("signature_verified must be True before mapping")
        _require_nonblank(self.signature_ref, "signature_ref")
        _require_uuid(self.tenant_id, "tenant_id")
        _require_uuid(self.account_id, "account_id")
        if type(self.environment) is not str or self.environment not in ENVIRONMENTS:
            raise EnvelopeValidationError(f"unsupported environment: {self.environment!r}")
        _require_nonblank(self.producer, "producer")
        _require_nonblank(self.source_event_id, "source_event_id")
        _require_nonblank(self.external_conversation_ref, "external_conversation_ref")
        _require_nonblank(self.provider_session_ref, "provider_session_ref")
        if type(self.external_status) is not str or self.external_status not in EXTERNAL_CLOSE_STATUSES:
            raise EnvelopeValidationError(f"unsupported external_status: {self.external_status!r}")
        _require_timestamp(self.occurred_at, "occurred_at")
        _require_timestamp(self.received_at, "received_at")
        _require_raw_source(self.raw_source)
        if self.external_inbox_ref is not None:
            _require_nonblank(self.external_inbox_ref, "external_inbox_ref")


@dataclass(frozen=True)
class ChannelOptIn:
    """文字渠道旅客聯繫同意紀錄（獨立於帳號技術能力與商家同意）。"""

    tenant_id: str
    account_id: str
    environment: str
    channel_type: str
    external_actor_ref: str
    status: Literal["GRANTED", "NOT_GRANTED", "REVOKED", "EXPIRED"]
    purpose: str
    evidence_ref_id: str | None = None
    granted_at: str | None = None
    expires_at: str | None = None
    revoked_at: str | None = None
    external_inbox_ref: str | None = None

    def __post_init__(self) -> None:
        ensure_supported_text_channel(self.channel_type)
        _require_uuid(self.tenant_id, "opt_in.tenant_id")
        _require_uuid(self.account_id, "opt_in.account_id")
        if type(self.environment) is not str or self.environment not in ENVIRONMENTS:
            raise EnvelopeValidationError(f"unsupported environment: {self.environment!r}")
        _require_nonblank(self.external_actor_ref, "opt_in.external_actor_ref")
        if type(self.status) is not str or self.status not in OPT_IN_STATUSES:
            raise EnvelopeValidationError(f"unsupported opt-in status: {self.status!r}")
        _require_nonblank(self.purpose, "opt_in.purpose")
        if self.evidence_ref_id is not None:
            _require_uuid(self.evidence_ref_id, "opt_in.evidence_ref_id")
        if self.granted_at is not None:
            _require_timestamp(self.granted_at, "opt_in.granted_at")
        if self.expires_at is not None:
            _require_timestamp(self.expires_at, "opt_in.expires_at")
        if self.revoked_at is not None:
            _require_timestamp(self.revoked_at, "opt_in.revoked_at")
        if self.external_inbox_ref is not None:
            _require_nonblank(self.external_inbox_ref, "opt_in.external_inbox_ref")
        if self.status == "GRANTED":
            if self.evidence_ref_id is None or self.granted_at is None or self.revoked_at is not None:
                raise EnvelopeValidationError(
                    "GRANTED opt-in requires evidence_ref_id, granted_at, and no revoked_at"
                )
        if self.status == "REVOKED" and self.revoked_at is None:
            raise EnvelopeValidationError("REVOKED opt-in requires revoked_at")
        if self.granted_at is not None and self.expires_at is not None:
            if _parse_timestamp(self.granted_at, "opt_in.granted_at") >= _parse_timestamp(
                self.expires_at, "opt_in.expires_at"
            ):
                raise EnvelopeValidationError("opt_in.granted_at must be earlier than expires_at")


def check_channel_opt_in(
    opt_in: ChannelOptIn,
    *,
    adapter: TextChannelAdapter,
    external_actor_ref: str,
    purpose: str,
    now: str,
) -> None:
    """以可信服務端時鐘核對旅客文字渠道 opt-in 範圍與有效狀態。"""
    if not isinstance(opt_in, ChannelOptIn):
        raise ChannelOptInError("channel_opt_in must be a ChannelOptIn record")
    _require_nonblank(external_actor_ref, "opt_in_actor_ref")
    _require_nonblank(purpose, "opt_in_purpose")
    now_dt = _parse_timestamp(now, "now")

    scope_checks = (
        ("tenant_id", opt_in.tenant_id, adapter.tenant_id),
        ("account_id", opt_in.account_id, adapter.account_id),
        ("environment", opt_in.environment, adapter.environment),
        ("channel_type", opt_in.channel_type.strip().upper(), adapter.channel_type),
        ("external_actor_ref", opt_in.external_actor_ref, external_actor_ref),
        ("purpose", opt_in.purpose, purpose),
    )
    for field_name, actual, expected in scope_checks:
        if actual != expected:
            raise ChannelOptInError(
                f"channel opt-in {field_name} {actual!r} does not match {expected!r}"
            )
    if opt_in.external_inbox_ref != adapter.external_inbox_ref:
        raise ChannelOptInError(
            f"channel opt-in external_inbox_ref {opt_in.external_inbox_ref!r} does not match "
            f"{adapter.external_inbox_ref!r}"
        )
    if (
        opt_in.status != "GRANTED"
        or opt_in.revoked_at is not None
        or opt_in.evidence_ref_id is None
        or opt_in.granted_at is None
    ):
        raise ChannelOptInError(f"channel opt-in is not granted (status={opt_in.status})")
    granted_dt = _parse_timestamp(opt_in.granted_at, "opt_in.granted_at")
    if now_dt < granted_dt:
        raise ChannelOptInError("channel opt-in is not yet effective")
    if opt_in.expires_at is not None:
        expires_dt = _parse_timestamp(opt_in.expires_at, "opt_in.expires_at")
        if now_dt >= expires_dt:
            raise ChannelOptInError("channel opt-in expired")


@dataclass(frozen=True)
class ReadReceiptEvidence:
    """獨立記錄已讀證據可用性，不偽造 provider 不支援或未回報的已讀狀態。"""

    status: Literal["CONFIRMED", "NOT_REPORTED", "UNAVAILABLE"]
    reason: str
    capability_key: str = CAPABILITY_READ_RECEIPT
    missing_dimensions: tuple[str, ...] = ()
    read_at: str | None = None
    external_ref: str | None = None
    evidence_ref: dict[str, str] | None = None


@dataclass(frozen=True)
class ReadReceiptReplay:
    """已讀回執的不可變重播鍵。

    ``ReadReceiptEvidence`` 是供呼叫端顯示的結果，不能單獨當成冪等判定。
    此快照保留映射時已計算的完整 payload 雜湊，以及該回執實際綁定的 session、
    回覆事件與投遞次數；持久化 inbox 可用 ``source_key`` 作索引並保存此值。
    """

    source_key: tuple[str, str, str, str, str]
    payload_hash: str
    session_id: str
    response_event_id: str
    attempt: int
    external_ref: str
    read_evidence: ReadReceiptEvidence


@dataclass(frozen=True)
class InboundCapture:
    """相容 ``services/conversations/inbound.py::receive_inbound_message`` 的不可變封包。"""

    message: Message
    raw_payload: dict[str, Any]
    raw_hash: str


@dataclass(frozen=True)
class MappedInboundText:
    """已映射的共用主線物件與 inbox capture。"""

    conversation: dict[str, Any]
    session: dict[str, Any]
    event: dict[str, Any]
    capture: InboundCapture


@dataclass(frozen=True)
class MappedDeliveryReceipt:
    """已映射的投遞事件與獨立已讀證據。"""

    event: dict[str, Any] | None
    delivery_status: str | None
    read_evidence: ReadReceiptEvidence
    reconciliation_required: bool
    next_action: str
    source_key: tuple[str, str, str, str, str]
    payload_hash: str
    read_replay: ReadReceiptReplay | None = None


class TextChannelAdapter(Connector):
    """單一租戶／帳號／環境／文字渠道的無狀態映射器。"""

    def __init__(
        self,
        *,
        tenant_id: str,
        account_id: str,
        environment: str,
        channel_type: str,
        producer: str,
        capabilities: Mapping[str, CapabilityDescriptor] | None = None,
        external_inbox_ref: str | None = None,
    ) -> None:
        normalized_channel = ensure_supported_text_channel(channel_type)
        _require_uuid(tenant_id, "tenant_id")
        _require_uuid(account_id, "account_id")
        if type(environment) is not str or environment not in ENVIRONMENTS:
            raise EnvelopeValidationError(f"unsupported environment: {environment!r}")
        _require_nonblank(producer, "producer")
        if external_inbox_ref is not None:
            _require_nonblank(external_inbox_ref, "external_inbox_ref")
        self._tenant_id = tenant_id
        self._account_id = account_id
        self._environment = environment
        self._channel_type = normalized_channel
        self._producer = producer
        self._external_inbox_ref = external_inbox_ref
        super().__init__(
            capabilities
            if capabilities is not None
            else default_text_capabilities(normalized_channel)
        )

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def environment(self) -> str:
        return self._environment

    @property
    def channel_type(self) -> str:
        return self._channel_type

    @property
    def producer(self) -> str:
        return self._producer

    @property
    def external_inbox_ref(self) -> str | None:
        return self._external_inbox_ref

    @property
    def channel_scope_id(self) -> str:
        return f"{self._channel_type}:{self._account_id}:{self._environment}"

    def ensure_capability(
        self, capability_key: str, side_effect: SideEffect
    ) -> CapabilityDescriptor:
        """以統一文字操作契約核對能力鍵、四維可用性與讀寫條件。"""
        required_side_effect = TEXT_CAPABILITY_SIDE_EFFECTS.get(capability_key)
        raw_descriptor = self._capabilities.get(capability_key)
        if raw_descriptor is None:
            raise CapabilityUnavailableError(
                capability_key, self.describe_capability(capability_key)
            )
        if required_side_effect is not None:
            if side_effect is not required_side_effect:
                raise CapabilityUnavailableError(capability_key, raw_descriptor)
            if _text_capability_mismatches(
                capability_key, raw_descriptor, required_side_effect
            ):
                raise CapabilityUnavailableError(capability_key, raw_descriptor)
            return super().ensure_capability(capability_key, required_side_effect)
        if _text_capability_mismatches(capability_key, raw_descriptor, side_effect):
            raise CapabilityUnavailableError(capability_key, raw_descriptor)
        return super().ensure_capability(capability_key, side_effect)

    def ensure_text_capability(self, capability_key: str) -> CapabilityDescriptor:
        """依文字操作統一契約驗證四項正式文字能力之一。"""
        return self.ensure_capability(
            capability_key, text_capability_side_effect(capability_key)
        )

    def capability_summary(self) -> ChannelCapabilitySummary:
        """回傳此帳號實例在共用契約下的能力與缺件摘要。"""
        return describe_channel_support(self._channel_type, self._capabilities)

    def _check_envelope_scope(
        self,
        envelope: (
            VerifiedInboundTextEnvelope
            | VerifiedDeliveryReceiptEnvelope
            | VerifiedExternalConversationCloseEnvelope
        ),
    ) -> None:
        checks = (
            ("tenant_id", envelope.tenant_id, self._tenant_id),
            ("account_id", envelope.account_id, self._account_id),
            ("environment", envelope.environment, self._environment),
            ("channel_type", envelope.channel_type.strip().upper(), self._channel_type),
            ("producer", envelope.producer, self._producer),
        )
        for field, actual, expected in checks:
            if actual != expected:
                raise ScopeMismatchError(
                    f"envelope {field} {actual!r} does not match adapter scope {expected!r}"
                )
        if envelope.external_inbox_ref != self._external_inbox_ref:
            raise ScopeMismatchError(
                f"envelope external_inbox_ref {envelope.external_inbox_ref!r} does not match "
                f"adapter external_inbox_ref {self._external_inbox_ref!r}"
            )

    def build_inbound_capture(
        self,
        envelope: VerifiedInboundTextEnvelope,
        *,
        conversation_id: str,
        case_id: str | None = None,
    ) -> InboundCapture:
        """組裝與既有耐久 inbox 邊界相容的 ``Message``、``raw_payload`` 與 ``raw_hash``。"""
        if not isinstance(envelope, VerifiedInboundTextEnvelope):
            raise EnvelopeValidationError("envelope must be VerifiedInboundTextEnvelope")
        self._check_envelope_scope(envelope)
        _require_uuid(conversation_id, "conversation_id")
        if case_id is not None:
            _require_uuid(case_id, "case_id")
        subject = Subject(self._tenant_id, self.channel_scope_id, envelope.external_actor_ref)
        message = Message(
            subject=subject,
            source_event_id=envelope.source_event_id,
            conversation_id=conversation_id,
            display_name=envelope.display_name,
            text=envelope.text,
            case_id=case_id,
        )
        receipt_data: dict[str, Any] = {
            "tenant_id": subject.tenant_id,
            "channel": subject.channel,
            "subject_id": subject.subject_id,
            "source_event_id": message.source_event_id,
            "conversation_id": message.conversation_id,
            "case_id": message.case_id,
        }
        raw_payload: dict[str, Any] = {
            "source": deepcopy(envelope.raw_source),
            "receipt": receipt_data,
        }
        if envelope.external_inbox_ref is not None:
            # Keep ``receipt`` strictly at the 6 fields required by
            # ``services.conversations.inbound._validate_receipt``.  Bind the
            # trusted inbox ref at the envelope top level (same convention as
            # ``retention``/``media`` in ingress) so it remains covered by raw_hash.
            raw_payload["external_inbox_ref"] = envelope.external_inbox_ref
        return InboundCapture(
            message=message,
            raw_payload=raw_payload,
            raw_hash=_canonical_hash(raw_payload),
        )

    def map_inbound(
        self,
        envelope: VerifiedInboundTextEnvelope,
        *,
        conversation_id: str,
        session_id: str,
        event_id: str,
        sequence: int,
        channel_sequence: int,
        actor_id: str,
        correlation_id: str,
        case_id: str | None = None,
        causation_id: str | None = None,
        session_status: str = "ACTIVE",
        source_id: str | None = None,
        scope_id: str | None = None,
        evidence_ref_id: str | None = None,
        source_revision: str | None = None,
        source_purpose: str = "INQUIRY",
        source_usage: str = "ACTIVE",
        identity_grant_id: str | None = None,
        consent_id: str | None = None,
    ) -> MappedInboundText:
        """將已驗證的入站文字及附件封套轉成共用事件結構（1.1）。"""
        self.ensure_text_capability(CAPABILITY_INBOUND)
        if not isinstance(envelope, VerifiedInboundTextEnvelope):
            raise EnvelopeValidationError("envelope must be VerifiedInboundTextEnvelope")
        self._check_envelope_scope(envelope)
        _require_uuid(session_id, "session_id")
        _require_uuid(event_id, "event_id")
        _require_pos_int(sequence, "sequence")
        _require_pos_int(channel_sequence, "channel_sequence")
        _require_uuid(actor_id, "actor_id")
        _require_uuid(correlation_id, "correlation_id")
        if causation_id is not None:
            _require_uuid(causation_id, "causation_id")
        if type(session_status) is not str or session_status not in SESSION_STATUSES:
            raise EnvelopeValidationError(f"unsupported session_status: {session_status!r}")
        if type(source_usage) is not str or source_usage not in SOURCE_USAGES:
            raise EnvelopeValidationError(f"unsupported source_usage: {source_usage!r}")
        _require_nonblank(source_purpose, "source_purpose")
        if identity_grant_id is not None:
            _require_uuid(identity_grant_id, "identity_grant_id")
        if consent_id is not None:
            _require_uuid(consent_id, "consent_id")

        source_triple = (source_id, scope_id, evidence_ref_id)
        if any(item is not None for item in source_triple):
            if not all(item is not None for item in source_triple):
                raise EnvelopeValidationError(
                    "source_id, scope_id and evidence_ref_id must be provided together"
                )
            _require_uuid(source_id, "source_id")
            _require_uuid(scope_id, "scope_id")
            _require_uuid(evidence_ref_id, "evidence_ref_id")
            if source_revision is not None:
                _require_nonblank(source_revision, "source_revision")

        capture = self.build_inbound_capture(
            envelope, conversation_id=conversation_id, case_id=case_id
        )
        content_hash = _canonical_hash(
            {
                "capture_hash": capture.raw_hash,
                "text": envelope.text,
                "visibility": envelope.visibility,
                "retention": envelope.retention,
                "attachments": [
                    {
                        "attachment_id": att.attachment_id,
                        "source_id": att.source_id,
                        "scope_id": att.scope_id,
                        "evidence_ref_id": att.evidence_ref_id,
                        "external_ref": att.external_ref,
                        "source_revision": att.source_revision,
                        "observed_at": att.observed_at,
                        "purpose": att.purpose,
                        "visibility": att.visibility,
                        "retention": att.retention,
                        "payload_hash": att.payload_hash,
                        "media_kind": att.media_kind,
                        "content_ref_id": att.content_ref_id,
                        "usage": att.usage,
                    }
                    for att in envelope.attachments
                ],
            }
        )

        conversation: dict[str, Any] = {
            "schema_version": "1.1",
            "tenant_id": self._tenant_id,
            "conversation": _tenant_ref(self._tenant_id, conversation_id),
            "channel_type": self._channel_type,
            "external_ref": envelope.external_conversation_ref,
            "account": _tenant_ref(self._tenant_id, self._account_id),
        }
        session: dict[str, Any] = {
            "schema_version": "1.0",
            "tenant_id": self._tenant_id,
            "session": _tenant_ref(self._tenant_id, session_id),
            "conversation": _tenant_ref(self._tenant_id, conversation_id),
            "provider_session_ref": envelope.provider_session_ref,
            "status": session_status,
        }
        if case_id is not None:
            session["case"] = _tenant_ref(self._tenant_id, case_id)
        if consent_id is not None:
            session["consent"] = _tenant_ref(self._tenant_id, consent_id)

        evidence_links: list[dict[str, Any]] = []
        if source_id is not None and scope_id is not None and evidence_ref_id is not None:
            evidence_links.append(
                {
                    "schema_version": "1.1",
                    "tenant_id": self._tenant_id,
                    "source": {
                        "schema_version": "1.0",
                        "tenant_id": self._tenant_id,
                        "source": _tenant_ref(self._tenant_id, source_id),
                        "account": _tenant_ref(self._tenant_id, self._account_id),
                        "scope": _tenant_ref(self._tenant_id, scope_id),
                        "external_ref": envelope.source_event_id,
                        "source_revision": source_revision or envelope.signature_ref,
                        "observed_at": envelope.occurred_at,
                        "purpose": source_purpose,
                        "usage": source_usage,
                    },
                    "payload_hash": capture.raw_hash,
                    "visibility": envelope.visibility,
                    "evidence_ref": _tenant_ref(self._tenant_id, evidence_ref_id),
                }
            )
        for att in envelope.attachments:
            evidence_links.append(
                {
                    "schema_version": "1.1",
                    "tenant_id": self._tenant_id,
                    "source": {
                        "schema_version": "1.0",
                        "tenant_id": self._tenant_id,
                        "source": _tenant_ref(self._tenant_id, att.source_id),
                        "account": _tenant_ref(self._tenant_id, self._account_id),
                        "scope": _tenant_ref(self._tenant_id, att.scope_id),
                        "external_ref": att.external_ref,
                        "source_revision": att.source_revision,
                        "observed_at": att.observed_at,
                        "purpose": att.purpose,
                        "usage": att.usage,
                    },
                    "payload_hash": att.payload_hash,
                    "visibility": att.visibility,
                    "evidence_ref": _tenant_ref(self._tenant_id, att.evidence_ref_id),
                }
            )

        event: dict[str, Any] = {
            "schema_version": "1.1",
            "tenant_id": self._tenant_id,
            "event_id": event_id,
            "session": _tenant_ref(self._tenant_id, session_id),
            "case": _tenant_ref(self._tenant_id, case_id) if case_id is not None else None,
            "sequence": sequence,
            "aggregate_version": sequence,
            "channel_sequence": channel_sequence,
            "occurred_at": envelope.occurred_at,
            "received_at": envelope.received_at,
            "causation_id": causation_id,
            "correlation_id": correlation_id,
            "actor": {"actor_kind": "CUSTOMER", "actor_id": actor_id},
            "visibility": envelope.visibility,
            "event_type": "INBOUND_MESSAGE",
            "content_ref": (
                _tenant_ref(self._tenant_id, envelope.content_ref_id)
                if envelope.content_ref_id is not None
                else None
            ),
            "content_hash": content_hash,
            "retention": envelope.retention,
            "producer": self._producer,
            "source_event_id": envelope.source_event_id,
        }
        if evidence_links:
            event["evidence_links"] = evidence_links
        if identity_grant_id is not None:
            event["identity_grant"] = _tenant_ref(self._tenant_id, identity_grant_id)
        if consent_id is not None:
            event["consent"] = _tenant_ref(self._tenant_id, consent_id)

        return MappedInboundText(
            conversation=conversation,
            session=session,
            event=event,
            capture=capture,
        )

    def read_receipt_status_without_event(self) -> ReadReceiptEvidence:
        """依帳號能力判定尚未收到已讀回執時的誠實狀態，絕不偽造已讀。"""
        expected_side_effect = TEXT_CAPABILITY_SIDE_EFFECTS[CAPABILITY_READ_RECEIPT]
        raw_desc = self._capabilities.get(CAPABILITY_READ_RECEIPT)
        if raw_desc is None:
            return ReadReceiptEvidence(
                status="UNAVAILABLE",
                reason="account lacks callable read receipt capability",
                missing_dimensions=missing_capability_dimensions(
                    self.describe_capability(CAPABILITY_READ_RECEIPT)
                ),
            )
        missing = _text_capability_mismatches(
            CAPABILITY_READ_RECEIPT, raw_desc, expected_side_effect
        )
        if missing:
            return ReadReceiptEvidence(
                status="UNAVAILABLE",
                reason="account lacks callable read receipt capability",
                missing_dimensions=missing,
            )
        return ReadReceiptEvidence(
            status="NOT_REPORTED",
            reason="no read receipt received from provider",
        )

    def map_delivery_receipt(
        self,
        envelope: VerifiedDeliveryReceiptEnvelope,
        *,
        session_id: str,
        event_id: str,
        sequence: int,
        channel_sequence: int,
        correlation_id: str,
        actor_id: str,
        case_id: str | None = None,
        actor_kind: str = "CHANNEL_PRINCIPAL",
    ) -> MappedDeliveryReceipt:
        """將已驗證投遞／已讀回執轉成共用 ``DELIVERY`` 事件與獨立已讀證據。"""
        if not isinstance(envelope, VerifiedDeliveryReceiptEnvelope):
            raise EnvelopeValidationError("envelope must be VerifiedDeliveryReceiptEnvelope")
        self._check_envelope_scope(envelope)
        _require_uuid(session_id, "session_id")
        _require_uuid(event_id, "event_id")
        _require_pos_int(sequence, "sequence")
        _require_pos_int(channel_sequence, "channel_sequence")
        _require_uuid(correlation_id, "correlation_id")
        _require_uuid(actor_id, "actor_id")
        if case_id is not None:
            _require_uuid(case_id, "case_id")
        if type(actor_kind) is not str or actor_kind not in DELIVERY_ACTOR_KINDS:
            raise EnvelopeValidationError(f"unsupported delivery actor_kind: {actor_kind!r}")

        source_key = (
            self._tenant_id,
            self._account_id,
            self._environment,
            self._producer,
            envelope.source_event_id,
        )
        payload_data: dict[str, Any] = {
            "response_event_id": envelope.response_event_id,
            "attempt": envelope.attempt,
            "receipt_kind": envelope.receipt_kind,
            "external_ref": envelope.external_ref,
            "read_at": envelope.read_at,
            "read_evidence_ref_id": envelope.read_evidence_ref_id,
            "occurred_at": envelope.occurred_at,
            "retention": envelope.retention,
            "raw_source": envelope.raw_source,
        }
        if envelope.external_inbox_ref is not None:
            payload_data["external_inbox_ref"] = envelope.external_inbox_ref
        payload_hash = _canonical_hash(payload_data)

        if envelope.receipt_kind == "READ":
            self.ensure_text_capability(CAPABILITY_READ_RECEIPT)
            read_evidence = ReadReceiptEvidence(
                status="CONFIRMED",
                reason="provider read receipt verified against account capability",
                read_at=envelope.read_at,
                external_ref=envelope.external_ref,
                evidence_ref=_tenant_ref(self._tenant_id, envelope.read_evidence_ref_id),  # type: ignore[arg-type]
            )
            replay = ReadReceiptReplay(
                source_key=source_key,
                payload_hash=payload_hash,
                session_id=session_id,
                response_event_id=envelope.response_event_id,
                attempt=envelope.attempt,
                external_ref=envelope.external_ref,
                read_evidence=read_evidence,
            )
            return MappedDeliveryReceipt(
                event=None,
                delivery_status=None,
                read_evidence=read_evidence,
                reconciliation_required=False,
                next_action="NONE",
                source_key=source_key,
                payload_hash=payload_hash,
                read_replay=replay,
            )

        if envelope.receipt_kind == "DELIVERED":
            self.ensure_text_capability(CAPABILITY_DELIVERY_RECEIPT)

        delivery: dict[str, Any] = {
            "schema_version": "1.0",
            "tenant_id": self._tenant_id,
            "attempt": envelope.attempt,
            "status": envelope.receipt_kind,
        }
        if envelope.external_ref is not None:
            delivery["external_ref"] = envelope.external_ref

        event: dict[str, Any] = {
            "schema_version": "1.1",
            "tenant_id": self._tenant_id,
            "event_id": event_id,
            "session": _tenant_ref(self._tenant_id, session_id),
            "case": _tenant_ref(self._tenant_id, case_id) if case_id is not None else None,
            "sequence": sequence,
            "aggregate_version": sequence,
            "channel_sequence": channel_sequence,
            "occurred_at": envelope.occurred_at,
            "received_at": envelope.received_at,
            "causation_id": envelope.response_event_id,
            "correlation_id": correlation_id,
            "actor": {"actor_kind": actor_kind, "actor_id": actor_id},
            "visibility": "internal",
            "event_type": "DELIVERY",
            "content_ref": (
                _tenant_ref(self._tenant_id, envelope.content_ref_id)
                if envelope.content_ref_id is not None
                else None
            ),
            "content_hash": payload_hash,
            "retention": envelope.retention,
            "producer": self._producer,
            "source_event_id": envelope.source_event_id,
            "delivery": delivery,
        }
        status = envelope.receipt_kind
        return MappedDeliveryReceipt(
            event=event,
            delivery_status=status,
            read_evidence=self.read_receipt_status_without_event(),
            reconciliation_required=(status == "UNKNOWN"),
            next_action=_NEXT_ACTION_BY_STATUS[status],
            source_key=source_key,
            payload_hash=payload_hash,
        )
