"""Trusted text-channel ingress over the shared durable inbox.

The transport-facing caller supplies an opaque provider event to a trusted
verifier.  It must not construct ``VerifiedInboundTextEnvelope`` from a
provider-controlled ``signature_verified`` flag.  Once verification has
selected the account and routing binding, this module maps the event with the
existing text adapter, submits its capture to the shared inbox, and only then
permits an acknowledgement to leave the process.

This is deliberately an orchestration boundary: it neither defines a webhook
signature scheme nor owns another inbox or continuation state.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
import re
from typing import Any, Protocol
from uuid import UUID

from psycopg.pq import TransactionStatus

from connectors.messaging.text import (
    EnvelopeValidationError,
    ReplayConflictError,
    ScopeMismatchError,
    TextChannelAdapter,
    VerifiedInboundTextEnvelope,
)
from db.repository import conversation_repository
from db.repository import db
from db.repository.full_v1 import store_transaction
from services.conversations.content_access import RetentionPolicy, retain_content
from services.conversations.identity_resolution import CaseView, IdentityResolver
from services.conversations.inbound import InboundReceipt, receive_inbound_message
from services.conversations.text import TextInboundResult, TextThreadBinding, ingest_text_inbound
from services.ops.inbound_metrics import observe_text_inbound


@dataclass(frozen=True)
class VerifiedTextIngress:
    """Server-side verification result for exactly one text source event.

    Only a trusted verifier may construct this result from a provider request.
    The ingress API intentionally accepts ``raw_event`` plus a verifier rather
    than accepting an envelope from the transport handler, so an untrusted
    request cannot promote its own verification flag or account scope.
    """

    adapter: TextChannelAdapter
    envelope: VerifiedInboundTextEnvelope
    binding: TextThreadBinding
    connector_account_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.adapter, TextChannelAdapter):
            raise EnvelopeValidationError("verified ingress requires a TextChannelAdapter")
        if not isinstance(self.envelope, VerifiedInboundTextEnvelope):
            raise EnvelopeValidationError("verified ingress requires a verified text envelope")
        if not isinstance(self.binding, TextThreadBinding):
            raise EnvelopeValidationError("verified ingress requires a trusted text binding")
        if self.envelope.signature_verified is not True:
            raise EnvelopeValidationError("verified ingress requires server-side signature verification")
        if self.connector_account_id != self.adapter.account_id:
            raise ScopeMismatchError("trusted connector account does not match adapter account")
        if self.binding.tenant_id != self.adapter.tenant_id:
            raise ScopeMismatchError("trusted binding tenant does not match adapter")
        if self.binding.environment != self.adapter.environment:
            raise ScopeMismatchError("trusted binding environment does not match adapter")
        # ``map_inbound`` performs the complete envelope/account/channel/
        # producer scope check before any durable write.  Check the cheap
        # fields here as well so an invalid verifier result has zero submits.
        if (
            self.envelope.tenant_id != self.adapter.tenant_id
            or self.envelope.account_id != self.adapter.account_id
            or self.envelope.environment != self.adapter.environment
            or self.envelope.channel_type.strip().upper() != self.adapter.channel_type
            or self.envelope.producer != self.adapter.producer
        ):
            raise ScopeMismatchError("trusted envelope does not match adapter scope")


class TrustedTextIngressVerifier(Protocol):
    """Server-owned verifier for a provider's opaque inbound request."""

    def verify_inbound(self, raw_event: object) -> VerifiedTextIngress:
        """Verify signature and route tenant/account/binding without trusting input flags."""


@dataclass(frozen=True)
class VerifiedIngressResult:
    """Durable ingress result returned after the optional ACK was emitted."""

    receipt: InboundReceipt
    mapped: TextInboundResult
    continuation: CaseView | None
    acknowledged: bool


Acknowledgement = Callable[[InboundReceipt], None]


@dataclass(frozen=True)
class ChannelAccount:
    """可信 verifier 所選出的單一 channel/account scope。

    這個值只能由 adapter 的伺服器端帳號路由建立；它不是 provider
    payload 中可自稱的 tenant、環境或 verified flag。
    """

    tenant_id: str
    connector_account_id: str | None
    environment: str | None
    producer: str
    # The authenticated service actor which is allowed to enter the store
    # transaction.  A provider account is not itself an application actor.
    actor_id: str


@dataclass(frozen=True)
class NormalizedInbound:
    """文字與語音 adapter 共用的耐久收件 capture。

    ``occurred_at`` 是 provider event time，``received_at`` 是本服務收到
    的時間；兩者絕不可互相覆寫。附件、音訊等內容只以 adapter 已驗證的
    reference/hash/retention metadata 留在 ``raw_payload``，而非成為身分
    或交易授權。
    """

    message: Any
    raw_payload: dict[str, Any]
    raw_hash: str
    occurred_at: str
    received_at: str
    media_references: tuple[dict[str, Any], ...] = ()
    retention: str = "METADATA_ONLY"


class ChannelAdapter(Protocol):
    """所有文字／語音 transport 的最小共用 ingress contract.

    adapter 必須按此順序實作：驗簽、正規化、伺服器端帳號解析、共用
    inbox 持久化、commit 後 ACK。它可在 ``persist_inbound`` 同一個交易
    內追加自己的 canonical projection，但不得直接執行訂位、付款或退款。
    """

    def verify_signature(self, raw_event: object) -> object: ...

    def normalize_event(self, verified_event: object) -> NormalizedInbound: ...

    def resolve_channel_account(self, normalized: NormalizedInbound) -> ChannelAccount: ...

    def persist_inbound(
        self, conn: Any, *, normalized: NormalizedInbound, account: ChannelAccount,
        resolver: IdentityResolver, inbox_event_id: str,
    ) -> InboundReceipt: ...

    def acknowledge_provider(self, receipt: InboundReceipt) -> None: ...


def receive_verified_inbound(
    conn: Any,
    *,
    adapter: ChannelAdapter,
    raw_event: object,
    resolver: IdentityResolver,
    inbox_event_id: str,
) -> InboundReceipt:
    """執行跨文字／語音一致的 verify -> persist -> ACK 編排。

    ``persist_inbound`` 必須使用 ``receive_inbound_message`` 與同一個
    tenant transaction；本函式只在已成功持久化 CREATED 或同內容
    DUPLICATE 後 ACK。衝突保留隔離證據、永不 ACK，以便 provider 查核。
    """
    for method in (
        "verify_signature", "normalize_event", "resolve_channel_account",
        "persist_inbound", "acknowledge_provider",
    ):
        if not callable(getattr(adapter, method, None)):
            raise TypeError(f"channel adapter must provide {method}")
    verified_event = adapter.verify_signature(raw_event)
    normalized = adapter.normalize_event(verified_event)
    if not isinstance(normalized, NormalizedInbound):
        raise TypeError("channel adapter must return NormalizedInbound")
    account = adapter.resolve_channel_account(normalized)
    if not isinstance(account, ChannelAccount):
        raise TypeError("channel adapter must return ChannelAccount")
    _validate_normalized_inbound(normalized)
    _validate_channel_account(account)
    _uuid(inbox_event_id, "inbox_event_id")
    if normalized.message.subject.tenant_id != account.tenant_id:
        raise ScopeMismatchError("normalized inbound tenant does not match trusted account")
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("verified ingress requires an idle connection for durable submission")
    # This is not a generic tenant transaction: the conversation repositories
    # are RLS-protected and require both the trusted tenant and actor context.
    with store_transaction(conn, tenant_id=account.tenant_id, actor_id=account.actor_id):
        receipt = adapter.persist_inbound(
            conn, normalized=normalized, account=account, resolver=resolver,
            inbox_event_id=inbox_event_id,
        )
    if not isinstance(receipt, InboundReceipt) or receipt.outcome not in {"CREATED", "DUPLICATE", "CONFLICT"}:
        raise TypeError("channel adapter must return a persisted InboundReceipt")
    if receipt.outcome in {"CREATED", "DUPLICATE"}:
        adapter.acknowledge_provider(receipt)
    return receipt


def _parse_timestamp(value: object, name: str) -> datetime:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be an RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be an RFC3339 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must include a timezone")
    return parsed


def _uuid(value: object, name: str) -> None:
    try:
        UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"{name} must be a UUID") from exc


def _validate_channel_account(account: ChannelAccount) -> None:
    _uuid(account.tenant_id, "account tenant_id")
    if account.connector_account_id is not None:
        _uuid(account.connector_account_id, "connector_account_id")
    _uuid(account.actor_id, "account actor_id")
    if account.environment not in {"PRODUCTION", "SANDBOX", "MOCK"}:
        raise ValueError("unsupported channel environment")
    if type(account.producer) is not str or not account.producer.strip():
        raise ValueError("channel producer must be non-blank")


def _validate_normalized_inbound(normalized: NormalizedInbound) -> None:
    # Do not leave the common path structurally typed at the security
    # boundary.  In particular, a provider-controlled lookalike must not
    # bypass Message's tenant/channel/source-event binding just because an
    # adapter says it normalized successfully.
    from services.conversations.identity_resolution import Message
    if not isinstance(normalized.message, Message):
        raise TypeError("normalized inbound message must be a Message")
    if not isinstance(normalized.raw_payload, dict):
        raise ValueError("normalized raw_payload must be an object")
    from services.conversations.inbound import _canonical_hash
    if normalized.raw_hash != _canonical_hash(normalized.raw_payload):
        raise ValueError("normalized raw_hash does not match raw_payload")
    occurred, received = (_parse_timestamp(normalized.occurred_at, "occurred_at"),
                          _parse_timestamp(normalized.received_at, "received_at"))
    if occurred > received:
        raise ValueError("occurred_at cannot be after received_at")
    if normalized.retention not in {"RETAINED", "METADATA_ONLY"}:
        raise ValueError("unsupported media retention")
    if not isinstance(normalized.media_references, tuple) or any(not isinstance(item, dict) for item in normalized.media_references):
        raise ValueError("media_references must be immutable metadata objects")
    if normalized.media_references:
        media = normalized.raw_payload.get("media")
        if not isinstance(media, list) or len(media) != len(normalized.media_references):
            raise ValueError("media references must be bound into the durable capture")
        required = {"content_ref", "content_hash", "purpose", "retention"}
        for reference, captured in zip(normalized.media_references, media, strict=True):
            if (not required.issubset(reference) or not isinstance(captured, dict)
                    or any(captured.get(key) != reference[key] for key in required)):
                raise ValueError("media references must exactly match the durable capture")
            if (any(type(reference[key]) is not str or not reference[key].strip()
                    for key in ("content_ref", "purpose"))
                    or not re.fullmatch(r"[0-9a-f]{64}", reference["content_hash"])
                    or reference["retention"] not in {"RETAINED", "METADATA_ONLY"}):
                raise ValueError("media references contain invalid metadata")
    if normalized.raw_payload.get("retention") != normalized.retention:
        raise ValueError("retention must be bound into the durable capture")


def receive_verified_text_inbound(
    conn: Any,
    *,
    verifier: TrustedTextIngressVerifier,
    raw_event: object,
    resolver: IdentityResolver,
    inbox_event_id: str,
    processed_at: str,
    acknowledge: Acknowledgement,
    previous_thread: dict[str, Any] | None = None,
    event_id: str | None = None,
    canonical_projection: bool = True,
    retain_until: RetentionPolicy | None = None,
) -> VerifiedIngressResult:
    """Verify, durably submit, then acknowledge one inbound text event.

    ``resolver`` is deliberately passed only to ``receive_inbound_message``.
    ``ingest_text_inbound`` is used for its canonical mapping and capture with
    ``resolver=None``; this prevents a pre-persistence continuation lookup and
    ensures a duplicate inbox replay cannot resume a Case again.  A supplied
    ``previous_thread`` remains authoritative for conversation/session scope
    validation and for a legitimate projection append.  Only its in-memory
    changed-content replay result yields to the durable inbox, which records
    the canonical source-key/raw-hash conflict.

    ``acknowledge`` runs for both a newly submitted event and a same-content
    durable duplicate.  If it fails, the durable submission remains available
    for a provider retry, which will re-ACK without re-running continuation.
    Conflicts are quarantined by the shared inbox and are never acknowledged.
    """
    # Protocols are intentionally structural here; retain an explicit boundary
    # error rather than reading a provider field as verification.
    if not callable(getattr(verifier, "verify_inbound", None)):
        raise TypeError("verifier must provide verify_inbound(raw_event)")
    if not callable(acknowledge):
        raise TypeError("acknowledge must be callable")

    verified = verifier.verify_inbound(raw_event)
    if not isinstance(verified, VerifiedTextIngress):
        raise TypeError("trusted verifier must return VerifiedTextIngress")

    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("verified text ingress requires an idle connection for durable submission")

    # This invokes adapter scope/capability checks and produces the immutable
    # capture consumed by the pre-existing durable inbox boundary.  It never
    # resolves a Case before that submission succeeds.
    projection_conflict: ReplayConflictError | None = None
    try:
        mapped = ingest_text_inbound(
            adapter=verified.adapter,
            envelope=verified.envelope,
            binding=verified.binding,
            event_id=event_id or inbox_event_id,
            previous_thread=previous_thread,
            resolver=None,
        )
    except ReplayConflictError as exc:
        # Scope validation above must not be bypassed.  The sole exception is
        # an in-memory changed-content replay: remap its trusted capture with
        # no prior projection so the shared durable inbox can quarantine the
        # source-key/raw-hash conflict under its transaction.
        projection_conflict = exc
        mapped = ingest_text_inbound(
            adapter=verified.adapter,
            envelope=verified.envelope,
            binding=verified.binding,
            event_id=event_id or inbox_event_id,
            previous_thread=None,
            resolver=None,
        )
    resolver_for_submission = resolver
    if projection_conflict is not None:
        # ``receive_inbound_message`` is also responsible for recovering a
        # durable RECEIVED event.  Do not let an already-rejected projection
        # reach that recovery path: for a new/RECEIVED same-hash capture this
        # raises inside the outer transaction and rolls back the attempted
        # insert or status transition.  A different raw capture is returned
        # as a durable CONFLICT before ``resolve`` is called, so its evidence
        # and quarantine still commit.
        class RejectProjectionContinuation:
            def resolve(self, message: object) -> CaseView:
                raise projection_conflict

        resolver_for_submission = RejectProjectionContinuation()  # type: ignore[assignment]
    # Keep the legacy text facade on the same app-role transaction boundary as
    # the common receiver.  ``TextThreadBinding.actor_id`` is selected by the
    # trusted verifier/session binding, rather than by the transport payload.
    # This is intentionally one transaction: inbox capture, continuation
    # decision and PROCESSED marker either commit together or leave a
    # recoverable RECEIVED row.  In particular, do not fall back to the old
    # tenant-only context; it bypasses the membership/actor fence used by the
    # canonical conversation repositories.
    def project(receipt: InboundReceipt) -> None:
        # Repository state assigns durable thread/session sequence values;
        # source capture remains the one already stored in this inbox receipt.
        if conversation_repository.project_inbound_event(
            conn, thread_id=verified.binding.thread_id, account_id=verified.adapter.account_id,
            inbox_event_id=receipt.inbox_event_id, raw_hash=mapped.capture.raw_hash,
            event=mapped.event,
        ) != "CREATED":
            raise RuntimeError("canonical inbound projection already exists")
        retain_content(conn, policy=retain_until, tenant_id=verified.adapter.tenant_id,
                       thread_id=verified.binding.thread_id, event=mapped.event, text=verified.envelope.text,
                       attachments=(asdict(item) for item in verified.envelope.attachments))

    # A migration-only compatibility caller may deliberately use the durable
    # inbox without a registered Full V1 thread/session.  It is explicitly
    # opt-in, cannot project a conversation event, and is retained solely for
    # prior inbox clients while they migrate.  All new thread-capable ingress
    # must keep the default app-role canonical path.
    transaction = (
        store_transaction(conn, tenant_id=verified.adapter.tenant_id, actor_id=verified.binding.actor_id)
        if canonical_projection else db.tenant_transaction(conn, verified.adapter.tenant_id)
    )
    with transaction:
        receipt = receive_inbound_message(
            conn,
            resolver=resolver_for_submission,
            message=mapped.capture.message,
            inbox_event_id=inbox_event_id,
            connector_account_id=verified.connector_account_id,
            environment=verified.adapter.environment,
            producer=verified.adapter.producer,
            raw_hash=mapped.capture.raw_hash,
            raw_payload=mapped.capture.raw_payload,
            processed_at=processed_at,
            before_processed=project if canonical_projection else None,
        )
    if receipt.outcome == "CONFLICT":
        return VerifiedIngressResult(receipt, mapped, None, False)
    if projection_conflict is not None:
        # The durable inbox can only compare its capture hash.  A changed
        # message text or binding may retain that hash, yet still conflict
        # with the known conversation projection.  Preserve that formal
        # mapping rejection rather than turning it into a durable duplicate
        # response (and ACK).  Different raw content has already returned
        # above through the shared inbox conflict/quarantine path.
        raise projection_conflict

    # The shared inbox has either committed this source event or proven it is
    # the same durable event.  Only now may the transport response be sent.
    tenant_id = verified.adapter.tenant_id
    case_id = mapped.capture.message.case_id
    view = receipt.continuation
    continued = None
    if receipt.outcome == "CREATED" and case_id is not None:
        if view is None:
            continued = False
        elif type(view) is CaseView and view.tenant_id == tenant_id and view.case_id == case_id:
            continued = True
    observe_text_inbound(tenant_id, receipt.outcome, continued=continued)
    acknowledge(receipt)
    return VerifiedIngressResult(receipt, mapped, receipt.continuation, True)
