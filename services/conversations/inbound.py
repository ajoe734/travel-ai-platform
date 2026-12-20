"""Durable multi-channel text receipt boundary.

The channel adapter supplies an authenticated ``Subject`` and the untouched
source event.  This module first records that event in the shared inbox, then
performs the deliberately narrow identity/case continuation decision.  It
does not turn message text into identity proof, ownership, or tool authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from db.repository import outbox_inbox_repository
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
) -> InboundReceipt:
    """Store a channel event and apply it once in the caller's transaction.

    ``producer`` must identify the authenticated channel adapter/account, not
    an untrusted message field.  The repository provides durable dedupe and
    conflict quarantine across processes; the resolver applies the verified
    identity/case rule only for a newly accepted inbox row.  Exceptions from
    either step propagate so the surrounding transaction rolls back and a
    RECEIVED event is never falsely marked processed.
    """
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
    if result.outcome == outbox_inbox_repository.InboxOutcome.DUPLICATE:
        return InboundReceipt("DUPLICATE", str(result.row["id"]))
    if result.outcome == outbox_inbox_repository.InboxOutcome.CONFLICT:
        return InboundReceipt("CONFLICT", str(result.row["id"]))

    receipt = resolver.receive(message)
    if receipt.outcome != "CREATED":
        # A resolver conflict means the process has inconsistent volatile
        # state.  Leave the durable inbox row RECEIVED for explicit recovery;
        # never acknowledge it as a successfully applied message.
        raise RuntimeError(f"inbox/resolver receipt mismatch: {receipt.outcome}")
    outbox_inbox_repository.mark_inbox_processed(
        conn,
        tenant_id=message.subject.tenant_id,
        event_id=inbox_event_id,
        processed_at=processed_at,
    )
    return InboundReceipt("CREATED", inbox_event_id, receipt.continuation)
