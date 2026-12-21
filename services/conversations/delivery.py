"""Durable customer-reply delivery boundary.

Reply intent and every provider delivery attempt are separate outbox facts.
The boundary deliberately reads the current identity grant and reply lease at
each submit/retry; a draft or an earlier successful check is never authority.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
from typing import Any

from db.repository import outbox_inbox_repository
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.conversations.identity_link import submit_or_deliver


@dataclass(frozen=True)
class DeliveryReceipt:
    """Provider result retained independently from the customer reply event."""

    status: str
    provider_message_id: str | None
    provider_version: str | None
    occurred_at: str
    received_at: str


def _payload_hash(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _require_reply_lease(conn: Any, binding: Mapping[str, Any]) -> None:
    """Lock and compare the current epoch immediately before a provider effect."""
    row = conn.execute(
        """SELECT owner_id::text,owner_epoch,state,expires_at>clock_timestamp()
             FROM reply_lease WHERE tenant_id=%s AND thread_id=%s
             ORDER BY owner_epoch DESC LIMIT 1 FOR UPDATE""",
        (binding["tenant_id"], binding["thread"]["id"]),
    ).fetchone()
    expected = (binding["owner"]["id"], binding["owner_epoch"], "AI_ACTIVE", True)
    if row != expected:
        raise PermissionError("reply lease is no longer active for this delivery")


def submit_customer_reply(
    conn: Any,
    *,
    binding: Mapping[str, Any],
    reply_event_id: str,
    attempt_id: str,
    retry_key: str,
    correlation_id: str,
    payload: Mapping[str, Any],
    occurred_at: str,
    submit: Callable[[], DeliveryReceipt],
) -> DeliveryReceipt:
    """Revalidate grant + owner epoch, submit once, then append attempt receipt.

    An UNKNOWN result remains an attempt receipt and must be reconciled by the
    caller; this function never substitutes a resend or infers READ.
    """
    required = (reply_event_id, attempt_id, retry_key, correlation_id, occurred_at)
    if any(type(value) is not str or not value.strip() for value in required):
        raise ValueError("delivery identifiers and occurred_at must be non-blank")
    if not callable(submit):
        raise TypeError("submit must be callable")
    tenant_id = binding.get("tenant_id")
    if type(tenant_id) is not str or not tenant_id:
        raise ValueError("binding tenant_id is required")

    def perform() -> DeliveryReceipt:
        _require_reply_lease(conn, binding)
        return submit()

    receipt = submit_or_deliver(
        binding, tenant_id=tenant_id,
        read_current=PostgresIdentityLinkReader(conn, binding), perform=perform,
    )
    if not isinstance(receipt, DeliveryReceipt):
        raise TypeError("submit must return DeliveryReceipt")
    if receipt.status not in {"QUEUED", "ACCEPTED", "DELIVERED", "FAILED", "UNKNOWN"}:
        raise ValueError("unsupported delivery receipt status")
    body = {
        "reply_event_id": reply_event_id, "attempt_id": attempt_id, "retry_key": retry_key,
        "correlation_id": correlation_id, "payload_hash": _payload_hash(payload),
        "provider_message_id": receipt.provider_message_id, "provider_version": receipt.provider_version,
        "status": receipt.status, "occurred_at": receipt.occurred_at,
        "received_at": receipt.received_at,
    }
    outbox_inbox_repository.append_next_outbox_event(
        conn, tenant_id=tenant_id, event_id=attempt_id, aggregate_type="CustomerReplyDelivery",
        aggregate_id=reply_event_id, event_type="Conversation.DeliveryAttemptRecorded",
        schema_version="1.0", payload=body, occurred_at=receipt.received_at,
        causation_id=reply_event_id, correlation_id=correlation_id,
    )
    return receipt
