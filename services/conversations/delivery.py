"""Durable customer-reply delivery boundary.

Reply intent and every provider delivery attempt are separate outbox facts.
The boundary deliberately reads the current identity grant and reply lease at
each submit/retry; a draft or an earlier successful check is never authority.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from typing import Any
from uuid import uuid4

from db.repository import outbox_inbox_repository
from db.repository.full_v1 import store_transaction
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.conversations.identity_link import submit_or_deliver
from services.conversations.ownership import check_ai_reply, database_now, locked_lease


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
    """Use the immutable-thread advisory lock, not forbidden row locking."""
    lease = locked_lease(conn, binding["thread"]["id"])
    try:
        check_ai_reply(lease, tenant_id=binding["tenant_id"], now=database_now(conn),
                       thread=binding["thread"], owner=binding["owner"],
                       expected_epoch=binding["owner_epoch"])
    except ValueError as exc:
        raise PermissionError("reply lease is no longer active for this delivery") from exc


def _timestamp(value: object, name: str) -> None:
    if type(value) is not str:
        raise ValueError(f"{name} must be an RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be an RFC3339 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must include timezone")


def _uuid(value: object, name: str) -> None:
    from uuid import UUID
    try:
        UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"{name} must be a UUID") from exc


def _authorize_delivery(conn: Any, binding: Mapping[str, Any], tenant_id: str) -> None:
    """Short durable preflight; caller must leave this transaction before I/O."""
    # Keep the current-link check at the standard effect gate.  ``perform``
    # does only the lease check here; provider I/O happens after this short
    # transaction has committed.
    submit_or_deliver(
        binding, tenant_id=tenant_id,
        read_current=PostgresIdentityLinkReader(conn, binding),
        perform=lambda: _require_reply_lease(conn, binding),
    )


def _recorded_attempt(conn: Any, *, tenant_id: str, attempt_id: str, reply_event_id: str,
                      retry_key: str, correlation_id: str, payload: Mapping[str, Any]) -> DeliveryReceipt | None:
    """Read an immutable prior attempt before any provider call.

    Reusing an attempt id is replay, not permission to call a provider again.
    A different binding or body is an auditable conflict and fails closed.
    """
    row = conn.execute(
        """SELECT payload FROM outbox_event
             WHERE tenant_id=%s AND id=%s AND aggregate_type='CustomerReplyDelivery'
               AND aggregate_id=%s AND event_type='Conversation.DeliveryAttemptRecorded'""",
        (tenant_id, attempt_id, reply_event_id),
    ).fetchone()
    if row is None:
        return None
    prior = row[0]
    if isinstance(prior, str):
        prior = json.loads(prior)
    expected = {"reply_event_id": reply_event_id, "attempt_id": attempt_id,
                "retry_key": retry_key, "correlation_id": correlation_id,
                "payload_hash": _payload_hash(payload)}
    if not isinstance(prior, dict) or any(prior.get(key) != value for key, value in expected.items()):
        raise ValueError("delivery attempt replay conflict")
    return DeliveryReceipt(prior["status"], prior.get("provider_message_id"), prior.get("provider_version"),
                           prior["occurred_at"], prior["received_at"])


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
    reconcile_unknown: Callable[[], DeliveryReceipt | None] | None = None,
) -> DeliveryReceipt:
    """Revalidate grant + owner epoch, submit once, then append attempt receipt.

    An UNKNOWN result remains an attempt receipt and must be reconciled by the
    caller; this function never substitutes a resend or infers READ.
    """
    required = (reply_event_id, attempt_id, retry_key, correlation_id)
    if any(type(value) is not str or not value.strip() for value in required):
        raise ValueError("delivery identifiers must be non-blank")
    for value, name in ((reply_event_id, "reply_event_id"), (attempt_id, "attempt_id"),
                        (correlation_id, "correlation_id"), (binding.get("tenant_id"), "tenant_id"),
                        (binding.get("owner", {}).get("id"), "owner id"),
                        (binding.get("thread", {}).get("id"), "thread id")):
        _uuid(value, name)
    _timestamp(occurred_at, "occurred_at")
    if not callable(submit):
        raise TypeError("submit must be callable")
    tenant_id = binding.get("tenant_id")
    if type(tenant_id) is not str or not tenant_id:
        raise ValueError("binding tenant_id is required")

    # Do not retain a DB lock over provider I/O.  Each side gets a short
    # store transaction; a handoff/revocation between them is recorded by the
    # receipt, never hidden by a long-lived row lock.
    with store_transaction(conn, tenant_id=tenant_id, actor_id=binding["owner"]["id"]):
        recorded = _recorded_attempt(
            conn, tenant_id=tenant_id, attempt_id=attempt_id, reply_event_id=reply_event_id,
            retry_key=retry_key, correlation_id=correlation_id, payload=payload,
        )
        if recorded is not None:
            # An UNKNOWN receipt is never a resend signal.  The optional
            # callback is a provider receipt lookup, not a delivery callback.
            # Its result is appended below as a reconciliation fact.
            pass
        else:
            _authorize_delivery(conn, binding, tenant_id)
    if recorded is not None:
        if recorded.status != "UNKNOWN" or reconcile_unknown is None:
            return recorded
        reconciled = reconcile_unknown()
        if reconciled is None:
            return recorded
        if not isinstance(reconciled, DeliveryReceipt) or reconciled.status == "UNKNOWN":
            raise ValueError("UNKNOWN delivery reconciliation must return a final receipt")
        _timestamp(reconciled.occurred_at, "reconciled occurred_at")
        _timestamp(reconciled.received_at, "reconciled received_at")
        with store_transaction(conn, tenant_id=tenant_id, actor_id=binding["owner"]["id"]):
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=tenant_id, event_id=str(uuid4()), aggregate_type="CustomerReplyDelivery",
                aggregate_id=reply_event_id, event_type="Conversation.DeliveryAttemptReconciled",
                schema_version="1.0", payload={"attempt_id": attempt_id, "status": reconciled.status,
                                                "provider_message_id": reconciled.provider_message_id,
                                                "provider_version": reconciled.provider_version,
                                                "occurred_at": reconciled.occurred_at,
                                                "received_at": reconciled.received_at},
                occurred_at=reconciled.received_at, causation_id=attempt_id, correlation_id=correlation_id,
            )
        return reconciled
    receipt = submit()
    if not isinstance(receipt, DeliveryReceipt):
        raise TypeError("submit must return DeliveryReceipt")
    if receipt.status not in {"QUEUED", "ACCEPTED", "DELIVERED", "FAILED", "UNKNOWN"}:
        raise ValueError("unsupported delivery receipt status")
    _timestamp(receipt.occurred_at, "receipt occurred_at")
    _timestamp(receipt.received_at, "receipt received_at")
    if receipt.status == "UNKNOWN":
        if reconcile_unknown is None:
            raise ValueError("UNKNOWN delivery receipt requires reconciliation before retry")
        reconciled = reconcile_unknown()
        if reconciled is not None:
            receipt = reconciled
    body = {
        "reply_event_id": reply_event_id, "attempt_id": attempt_id, "retry_key": retry_key,
        "correlation_id": correlation_id, "payload_hash": _payload_hash(payload),
        "provider_message_id": receipt.provider_message_id, "provider_version": receipt.provider_version,
        "status": receipt.status, "occurred_at": receipt.occurred_at,
        "received_at": receipt.received_at,
    }
    with store_transaction(conn, tenant_id=tenant_id, actor_id=binding["owner"]["id"]):
        outbox_inbox_repository.append_next_outbox_event(
            conn, tenant_id=tenant_id, event_id=attempt_id, aggregate_type="CustomerReplyDelivery",
            aggregate_id=reply_event_id, event_type="Conversation.DeliveryAttemptRecorded",
            schema_version="1.0", payload=body, occurred_at=receipt.received_at,
            causation_id=reply_event_id, correlation_id=correlation_id,
        )
    return receipt
