"""Durable multi-channel text receipt boundary.

The channel adapter supplies an authenticated ``Subject`` and the untouched
source event.  This module first records that event in the shared inbox, then
performs the deliberately narrow identity/case continuation decision.  It
does not turn message text into identity proof, ownership, or tool authority.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Literal

from db.repository import outbox_inbox_repository
from db.repository.outbox_inbox_repository import InboxOutcome
from services.conversations.identity_resolution import CaseView, IdentityResolver, Message


@dataclass(frozen=True)
class InboundReceipt:
    """Result of recording and applying one channel source event.

    A duplicate or conflict intentionally has no continuation.  In particular,
    callers must never use a previously returned CaseView when retrying a
    transport delivery.
    """

    outcome: Literal["CREATED", "DUPLICATE", "CONFLICT"]
    inbox_event_id: str
    continuation: CaseView | None = None


_ENVIRONMENTS = frozenset({"PRODUCTION", "SANDBOX", "MOCK"})
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def receipt_payload_hash(payload: Mapping[str, Any]) -> str:
    """收件與投遞沿用歷史 UTF-8 JSON 位元組，無批准摘要前綴。"""
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _canonical_hash(payload: dict[str, Any]) -> str:
    """維持收件入口及現有 adapter 的錯誤契約。"""
    try:
        return receipt_payload_hash(payload)
    except (TypeError, ValueError) as exc:
        raise ValueError("raw_payload must be canonical JSON data") from exc


def _validate_receipt(
    *, message: Message, environment: str | None, producer: str,
    raw_hash: str, raw_payload: dict[str, Any],
) -> None:
    """Reject an adapter envelope that cannot be tied to its stored event.

    ``raw_payload`` is an immutable capture envelope.  Its ``source`` member
    is the untouched channel body; ``receipt`` is adapter-authenticated
    routing metadata, copied before this boundary.  Binding it here prevents
    the inbox unique key from silently deduplicating a different Subject.
    """
    if environment is not None and environment not in _ENVIRONMENTS:
        raise ValueError("unsupported inbox environment")
    if type(producer) is not str or not producer.strip():
        raise ValueError("producer must be a non-blank authenticated adapter id")
    if type(raw_payload) is not dict:
        raise ValueError("raw_payload must be an object")
    expected = {
        "tenant_id": message.subject.tenant_id,
        "channel": message.subject.channel,
        "subject_id": message.subject.subject_id,
        "source_event_id": message.source_event_id,
        # These values are not identity proof.  They bind an interrupted
        # RECEIVED replay to the exact case/conversation routing decision
        # which was durably captured by the authenticated adapter.
        "conversation_id": message.conversation_id,
        "case_id": message.case_id,
    }
    if raw_payload.get("receipt") != expected or "source" not in raw_payload:
        raise ValueError("raw_payload receipt binding does not match authenticated message")
    if type(raw_hash) is not str or _SHA256.fullmatch(raw_hash) is None:
        raise ValueError("raw_hash must be a lower-case SHA-256 digest")
    if raw_hash != _canonical_hash(raw_payload):
        raise ValueError("raw_hash does not match raw_payload")


def _inbox_replay(
    result: InboxOutcome, *, event_name: Literal["event", "close event"] = "event",
) -> tuple[str, Literal["DUPLICATE", "CONFLICT"] | None]:
    """訊息與外部關單都只套用新收件或中斷的 RECEIVED，已隔離者不可重播。"""
    # 先以 repository 契約取得原識別，連衝突與已處理的收據也不能拿重送 ID 代替。
    row = InboxOutcome.require_row(result)
    recorded_id = row["id"]
    if result.outcome == InboxOutcome.CONFLICT:
        return recorded_id, "CONFLICT"
    status = row.get("processing_status")
    if result.outcome == InboxOutcome.DUPLICATE:
        if status == "QUARANTINED":
            return recorded_id, "CONFLICT"
        if status == "PROCESSED":
            return recorded_id, "DUPLICATE"
    elif result.outcome != InboxOutcome.CREATED:
        raise RuntimeError("unknown inbox outcome")
    if status != "RECEIVED":
        raise RuntimeError(f"inbox {event_name} is not eligible for recovery")
    return recorded_id, None


def receive_inbound_message(
    conn: Any,
    *,
    resolver: IdentityResolver,
    message: Message,
    inbox_event_id: str,
    connector_account_id: str | None,
    environment: str | None,
    producer: str,
    raw_hash: str,
    raw_payload: dict[str, Any],
    processed_at: str,
    before_processed: Callable[[InboundReceipt], None] | None = None,
) -> InboundReceipt:
    """Store a channel event and apply it once in the caller's transaction.

    ``producer`` must identify the authenticated channel adapter/account, not
    an untrusted message field.  The repository provides durable dedupe and
    conflict quarantine across processes.  The resolver is deliberately
    read-only here: a caller transaction can roll back after this function,
    whereas a process-local replay cache cannot.  Exceptions propagate so a
    RECEIVED event is never falsely marked processed.
    """
    if type(inbox_event_id) is not str or not inbox_event_id.strip():
        raise ValueError("inbox_event_id must be non-blank")
    if type(processed_at) is not str or not processed_at.strip():
        raise ValueError("processed_at must be non-blank")
    _validate_receipt(
        message=message, environment=environment, producer=producer,
        raw_hash=raw_hash, raw_payload=raw_payload,
    )
    result = outbox_inbox_repository.record_inbound_event(
        conn,
        tenant_id=message.subject.tenant_id,
        event_id=inbox_event_id,
        connector_account_id=connector_account_id,
        environment=environment,
        producer=producer,
        source_event_id=message.source_event_id,
        raw_hash=raw_hash,
        raw_payload=raw_payload,
    )
    recorded_id, replay = _inbox_replay(result)
    if replay is not None:
        return InboundReceipt(replay, recorded_id)

    continuation = resolver.resolve(message)
    # Keep an optional canonical projection inside the same durable receipt
    # transaction.  It must reuse this inbox capture; it must not create a
    # second source-event record from parsed message content.
    receipt = InboundReceipt("CREATED", recorded_id, continuation)
    if before_processed is not None:
        before_processed(receipt)
    outbox_inbox_repository.mark_inbox_processed(
        conn,
        tenant_id=message.subject.tenant_id,
        event_id=recorded_id,
        processed_at=processed_at,
    )
    return receipt
