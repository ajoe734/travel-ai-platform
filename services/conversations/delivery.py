"""Durable customer-reply delivery boundary.

Reply intent and every provider delivery attempt are separate outbox facts.
The boundary deliberately reads the current identity grant and reply lease at
each submit/retry; a draft or an earlier successful check is never authority.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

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
        """SELECT aggregate_type,aggregate_id,event_type,payload FROM outbox_event
             WHERE tenant_id=%s AND id=%s""",
        (tenant_id, attempt_id),
    ).fetchone()
    if row is None:
        # The first sender may still be in I/O or may have crashed before
        # recording the provider result. Only receipt lookup is safe now.
        started = conn.execute(
            """SELECT payload FROM outbox_event
               WHERE tenant_id=%s AND aggregate_type='CustomerReplyDispatch'
                 AND aggregate_id=%s AND event_type='Conversation.DeliveryAttemptStarted'""",
            (tenant_id, attempt_id),
        ).fetchone()
        if started is None:
            return None
        prior = started[0]
    else:
        aggregate_type, aggregate_id, event_type, prior = row
        if (aggregate_type != "CustomerReplyDelivery" or str(aggregate_id) != reply_event_id
                or event_type != "Conversation.DeliveryAttemptRecorded"):
            raise ValueError("delivery attempt replay conflict")
    if isinstance(prior, str):
        prior = json.loads(prior)
    expected = {"reply_event_id": reply_event_id, "attempt_id": attempt_id,
                "retry_key": retry_key, "correlation_id": correlation_id,
                "payload_hash": _payload_hash(payload)}
    if (not isinstance(prior, dict)
            or any(prior.get(key) != value for key, value in expected.items())):
        raise ValueError("delivery attempt replay conflict")
    if row is None:
        # Started 只保存派送意圖與時間，不能夾帶供應商結果。
        if {"status", "provider_message_id", "provider_version"} & prior.keys():
            raise ValueError("unexpected receipt fields in delivery start")
        return _validate_receipt(DeliveryReceipt(
            "UNKNOWN", None, None, prior.get("occurred_at"), prior.get("received_at")))
    return _stored_receipt(prior)


def _reconciled_attempt(conn: Any, *, tenant_id: str, attempt_id: str, reply_event_id: str,
                        correlation_id: str) -> DeliveryReceipt | None:
    """Return the immutable reconciliation, if an UNKNOWN attempt has one."""
    # 以兩處 attempt 識別找回紀錄，再核對兩者與 correlation。若只用
    # payload 篩選，損壞的查核結果會被當作缺件，觸發另一次供應商查詢。
    row = conn.execute(
        """SELECT payload,causation_id,correlation_id FROM outbox_event
             WHERE tenant_id=%s AND aggregate_type='CustomerReplyDelivery'
               AND aggregate_id=%s AND event_type='Conversation.DeliveryAttemptReconciled'
               AND (causation_id=%s OR payload->>'attempt_id'=%s)""",
        (tenant_id, reply_event_id, attempt_id, attempt_id),
    ).fetchone()
    if row is None:
        return None
    prior, cause, correlation = row
    if isinstance(prior, str):
        prior = json.loads(prior)
    if not isinstance(prior, dict):
        raise ValueError("delivery reconciliation receipt is malformed")
    if (prior.get("attempt_id") != attempt_id or str(cause) != str(UUID(attempt_id))
            or str(correlation) != str(UUID(correlation_id))):
        raise ValueError("delivery reconciliation replay conflict")
    return _stored_receipt(prior, reconciliation=True)


def _stored_receipt(prior: dict[str, Any], *, reconciliation: bool = False) -> DeliveryReceipt:
    """首次收據和查核收據重播時沿用各自寫入前的檢查。"""
    if not {"status", "occurred_at", "received_at"} <= prior.keys():
        raise ValueError("delivery receipt is malformed")
    receipt = DeliveryReceipt(prior["status"], prior.get("provider_message_id"),
                              prior.get("provider_version"), prior["occurred_at"], prior["received_at"])
    return _validate_receipt(receipt, reconciliation=reconciliation)


def _validate_receipt(receipt: object, *, reconciliation: bool = False) -> DeliveryReceipt:
    if not isinstance(receipt, DeliveryReceipt):
        raise TypeError("delivery receipt must be DeliveryReceipt")
    permitted = {"QUEUED", "ACCEPTED", "DELIVERED", "FAILED", "UNKNOWN"}
    if reconciliation:
        permitted -= {"UNKNOWN"}
    if type(receipt.status) is not str or receipt.status not in permitted:
        raise ValueError("unsupported delivery receipt status")
    if receipt.provider_message_id is not None and type(receipt.provider_message_id) is not str:
        raise ValueError("provider_message_id must be a string or null")
    if receipt.provider_version is not None and type(receipt.provider_version) is not str:
        raise ValueError("provider_version must be a string or null")
    _timestamp(receipt.occurred_at, "receipt occurred_at")
    _timestamp(receipt.received_at, "receipt received_at")
    return receipt


def _append_reconciliation(conn: Any, *, tenant_id: str, reply_event_id: str, attempt_id: str,
                           correlation_id: str, receipt: DeliveryReceipt) -> None:
    outbox_inbox_repository.append_next_outbox_event(
        conn, tenant_id=tenant_id, event_id=str(uuid4()), aggregate_type="CustomerReplyDelivery",
        aggregate_id=reply_event_id, event_type="Conversation.DeliveryAttemptReconciled",
        schema_version="1.0", payload={"attempt_id": attempt_id, **asdict(receipt)},
        occurred_at=receipt.received_at, causation_id=attempt_id, correlation_id=correlation_id,
    )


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

    actor_id = binding["owner"]["id"]
    attempt_key = f"delivery-attempt:{UUID(tenant_id)}:{UUID(attempt_id)}"
    reply_key = f"delivery-reply:{UUID(tenant_id)}:{UUID(reply_event_id)}"
    identifiers = dict(tenant_id=tenant_id, attempt_id=attempt_id,
                       reply_event_id=reply_event_id, correlation_id=correlation_id)
    body = {"reply_event_id": reply_event_id, "attempt_id": attempt_id,
            "retry_key": retry_key, "correlation_id": correlation_id,
            "payload_hash": _payload_hash(payload)}

    def lock(key: str) -> None:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    # Serialize the first decision even if the same attempt races with a
    # different reply. Commit the claim and release all locks before I/O.
    with store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        lock(attempt_key)
        recorded = _recorded_attempt(conn, **identifiers, retry_key=retry_key, payload=payload)
        resolved = _reconciled_attempt(conn, **identifiers)
        if resolved is not None:
            if recorded is None:
                raise ValueError("delivery reconciliation has no matching attempt")
            return resolved
        if recorded is None:
            _authorize_delivery(conn, binding, tenant_id)
            started_at = database_now(conn)
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=tenant_id, event_id=str(uuid4()), aggregate_type="CustomerReplyDispatch",
                aggregate_id=attempt_id, event_type="Conversation.DeliveryAttemptStarted",
                schema_version="1.0", payload={**body, "occurred_at": occurred_at, "received_at": started_at},
                occurred_at=started_at, causation_id=reply_event_id, correlation_id=correlation_id,
            )

    if recorded is None:
        recorded = _validate_receipt(submit())
        with store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
            # append_next_outbox_event allocates sequence per reply.
            lock(reply_key)
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=tenant_id, event_id=attempt_id, aggregate_type="CustomerReplyDelivery",
                aggregate_id=reply_event_id, event_type="Conversation.DeliveryAttemptRecorded",
                schema_version="1.0", payload={**body, **asdict(recorded)}, occurred_at=recorded.received_at,
                causation_id=reply_event_id, correlation_id=correlation_id,
            )
            resolved = _reconciled_attempt(conn, **identifiers)
            if resolved is not None:
                return resolved

    if recorded.status != "UNKNOWN" or reconcile_unknown is None:
        return recorded
    result = reconcile_unknown()
    if result is None:
        return recorded
    reconciled = _validate_receipt(result, reconciliation=True)
    with store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        lock(reply_key)
        resolved = _reconciled_attempt(conn, **identifiers)
        if resolved is not None:
            return resolved
        current = _recorded_attempt(conn, **identifiers, retry_key=retry_key, payload=payload)
        if current is not None and current.status != "UNKNOWN":
            return current
        _append_reconciliation(conn, **identifiers, receipt=reconciled)
    return reconciled
