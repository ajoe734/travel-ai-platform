"""Durable customer-reply delivery boundary.

Reply intent and every provider delivery attempt are separate outbox facts.
The boundary deliberately reads the current identity grant and reply lease at
each submit/retry; a draft or an earlier successful check is never authority.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime
import json
from typing import Any
from uuid import UUID, uuid4

from db.repository import outbox_inbox_repository
from db.repository.full_v1 import store_transaction
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.conversations.identity_link import submit_or_deliver
from services.conversations.inbound import receipt_payload_hash
from services.conversations.ownership import check_ai_reply, database_now, locked_lease


@dataclass(frozen=True)
class DeliveryReceipt:
    """Provider result retained independently from the customer reply event."""

    status: str
    provider_message_id: str | None
    provider_version: str | None
    occurred_at: str
    received_at: str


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


def _same_id(value: object, expected: str) -> bool:
    """PostgreSQL 的 uuid 會正規化，既有 JSON 仍保留原字串。"""
    if not isinstance(value, (str, UUID)):
        return False
    if str(value) == expected:
        return True
    try:
        return UUID(str(value)) == UUID(expected)
    except ValueError:
        return False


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


def _attempt_payload(prior: Any, claim: Mapping[str, str], *, require_session: bool) -> dict[str, Any]:
    if isinstance(prior, str):
        prior = json.loads(prior)
    if (not isinstance(prior, dict)
            or any(not _same_id(prior.get(key), claim[key])
                   for key in ("reply_event_id", "attempt_id", "correlation_id"))
            or prior.get("retry_key") != claim["retry_key"] or prior.get("payload_hash") != claim["payload_hash"]
            or (("session_id" in prior or require_session)
                and not _same_id(prior.get("session_id"), claim["session_id"]))):
        raise ValueError("delivery attempt replay conflict")
    return prior


def _recorded_attempt(conn: Any, *, tenant_id: str, claim: Mapping[str, str],
                      require_session: bool = False) -> DeliveryReceipt | None:
    """以 attempt 為事件 ID 讀取首次收據，保留無 Started 的舊資料。"""
    row = conn.execute(
        """SELECT aggregate_type,aggregate_id,event_type,payload,causation_id,correlation_id FROM outbox_event
             WHERE tenant_id=%s AND id=%s""",
        (tenant_id, claim["attempt_id"]),
    ).fetchone()
    if row is None:
        return None
    aggregate_type, aggregate_id, event_type, prior, cause, correlation = row
    if (aggregate_type != "CustomerReplyDelivery" or event_type != "Conversation.DeliveryAttemptRecorded"
            or not _same_id(aggregate_id, claim["reply_event_id"]) or not _same_id(cause, claim["reply_event_id"])
            or not _same_id(correlation, claim["correlation_id"])):
        raise ValueError("delivery attempt replay conflict")
    return _stored_receipt(_attempt_payload(prior, claim, require_session=require_session))


def _read_attempt(conn: Any, *, tenant_id: str, claim: Mapping[str, str],
                  require_session: bool = False) -> DeliveryReceipt | None:
    """重播、新嘗試與查核寫回均需核對原始派送、投遞及查核三種事實。"""
    recorded = _recorded_attempt(conn, tenant_id=tenant_id, claim=claim, require_session=require_session)
    starts = conn.execute(
        """SELECT payload,causation_id,correlation_id FROM outbox_event
           WHERE tenant_id=%s AND aggregate_type='CustomerReplyDispatch'
             AND aggregate_id=%s AND event_type='Conversation.DeliveryAttemptStarted'""",
        (tenant_id, claim["attempt_id"]),
    ).fetchall()
    for prior, cause, correlation in starts:
        if (len(starts) != 1 or not _same_id(cause, claim["reply_event_id"])
                or not _same_id(correlation, claim["correlation_id"])):
            raise ValueError("delivery attempt replay conflict")
        start = _attempt_payload(prior, claim, require_session=require_session)
        if {"status", "provider_message_id", "provider_version"} & start.keys():
            raise ValueError("unexpected receipt fields in delivery start")
        pending = _stored_receipt(dict(start, status="UNKNOWN"))
        if recorded is None:
            recorded = pending
    return _reconciled_attempt(conn, recorded, tenant_id=tenant_id, attempt_id=claim["attempt_id"],
                               reply_event_id=claim["reply_event_id"], correlation_id=claim["correlation_id"])


def _reconciled_attempt(conn: Any, recorded: DeliveryReceipt | None, *, tenant_id: str, attempt_id: str,
                        reply_event_id: str, correlation_id: str) -> DeliveryReceipt | None:
    """外呼與查核可能交錯。任一方已證實送達就不可再降為失敗。"""
    # 以兩處 attempt 識別找回紀錄，再核對兩者與 correlation。若只用
    # payload 篩選，損壞的查核結果會被當作缺件，觸發另一次供應商查詢。
    rows = conn.execute(
        """SELECT payload,causation_id,correlation_id FROM outbox_event
             WHERE tenant_id=%s AND aggregate_type='CustomerReplyDelivery'
               AND aggregate_id=%s AND event_type='Conversation.DeliveryAttemptReconciled'
               AND (causation_id=%s OR lower(payload->>'attempt_id')=%s)
             ORDER BY sequence""",
        (tenant_id, reply_event_id, attempt_id, str(UUID(attempt_id))),
    ).fetchall()
    for prior, cause, correlation in rows:
        if recorded is None:
            raise ValueError("delivery reconciliation has no matching attempt")
        if isinstance(prior, str):
            prior = json.loads(prior)
        if not isinstance(prior, dict):
            raise ValueError("delivery reconciliation receipt is malformed")
        if (not _same_id(prior.get("attempt_id"), attempt_id) or not _same_id(cause, attempt_id)
                or not _same_id(correlation, correlation_id)):
            raise ValueError("delivery reconciliation replay conflict")
        recorded = _combine_receipts(recorded, _stored_receipt(prior, reconciliation=True))
    return recorded


def _combine_receipts(known: DeliveryReceipt, incoming: DeliveryReceipt) -> DeliveryReceipt:
    """相互矛盾時保留送達與在途證據，不能僅憑失敗就再送一遍。"""
    if known.status == "DELIVERED":
        return known
    if incoming.status == "DELIVERED" or known.status in {"UNKNOWN", "FAILED"}:
        return incoming
    return known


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


def _channel_failures(conn: Any, tenant_id: str, claim: Mapping[str, str]) -> dict[int, str]:
    """依主線順序核對同次回執。缺少或隔離的來源亦須看得見，不能在 JOIN 時濾掉。"""
    rows = conn.execute(
        """SELECT d.session_id,d.attempt,d.status,d.external_ref,r.session_id,i.processing_status
           FROM response_delivery d
           JOIN conversation_event e ON e.tenant_id=d.tenant_id AND e.id=d.id
           LEFT JOIN conversation_event r ON r.tenant_id=d.tenant_id AND r.id=d.cause
             AND r.correlation_id=%s AND r.visibility='traveler_visible' AND r.event_type='AI_RESPONSE'
           LEFT JOIN inbox_event i ON i.tenant_id=e.tenant_id AND i.id=e.inbox_id
             AND i.connector_account_id=e.account_id AND i.source_event_id=e.envelope->>'source_event_id'
             AND i.producer=e.envelope->>'producer' AND i.raw_hash=e.envelope->>'content_hash'
           WHERE d.tenant_id=%s AND d.cause=%s ORDER BY e.sequence""",
        (claim["correlation_id"], tenant_id, claim["reply_event_id"]),
    ).fetchall()
    statuses: dict[int, str] = {}
    references: dict[int, str] = {}
    for session, number, status, reference, reply_session, source in rows:
        if (not _same_id(session, claim["session_id"]) or not _same_id(reply_session, claim["session_id"])
                or source != "PROCESSED" or type(number) is not int or number < 1
                or status not in {"QUEUED", "ACCEPTED", "UNKNOWN", "FAILED"}
                or statuses.get(number) == "FAILED"):
            raise ValueError("delivery attempt replay conflict")
        # FAILED 本身可省略 external_ref，僅能沿用同次已核對的渠道識別。
        if reference is not None:
            if not reference.strip() or references.setdefault(number, reference) != reference:
                raise ValueError("delivery attempt replay conflict")
        statuses[number] = status
    if (any(status != "FAILED" for status in statuses.values()) or statuses.keys() != references.keys()
            or len(set(references.values())) != len(references)):
        raise ValueError("delivery attempt replay conflict")
    return references


def _check_previous_dispatches(conn: Any, *, tenant_id: str, claim: Mapping[str, str],
                               check_resend_policy: Callable[[Any, Mapping[str, Any]], bool] | None) -> None:
    # 啟動的 sequence 屬於個別 attempt。以各次第一筆回覆結果排序，查核不另算派送次數。
    # 只有啟動、只有查核的異常歷史也要納入，不能因缺少 Recorded 而重發。
    reply = claim["reply_event_id"]
    rows = conn.execute(
        """SELECT attempt_id FROM (
             SELECT aggregate_id AS attempt_id, NULL AS result_sequence FROM outbox_event
             WHERE tenant_id=%s AND aggregate_type='CustomerReplyDispatch'
               AND (causation_id=%s OR lower(payload->>'reply_event_id')=%s)
               AND event_type='Conversation.DeliveryAttemptStarted'
             UNION ALL
             SELECT CASE event_type WHEN 'Conversation.DeliveryAttemptRecorded' THEN id
                                    ELSE causation_id END, sequence
             FROM outbox_event WHERE tenant_id=%s AND aggregate_type='CustomerReplyDelivery'
               AND aggregate_id=%s AND event_type IN ('Conversation.DeliveryAttemptRecorded',
                                                     'Conversation.DeliveryAttemptReconciled')
           ) AS attempts GROUP BY attempt_id ORDER BY MIN(result_sequence)""",
        (tenant_id, reply, str(UUID(reply)), tenant_id, reply),
    ).fetchall()
    failed = _channel_failures(conn, tenant_id, claim)
    if any(number > len(rows) for number in failed):
        raise ValueError("delivery attempt replay conflict")
    previous_ids = []
    for number, (previous_id,) in enumerate(rows, 1):
        if previous_id is None:
            raise ValueError("delivery reconciliation has no matching attempt")
        previous_ids.append(str(previous_id))
        # 舊收據可原鍵重播。補發時若缺 session，只能由同一回覆與渠道正式證據補足。
        receipt = _read_attempt(conn, tenant_id=tenant_id, claim=dict(claim, attempt_id=str(previous_id)),
                                require_session=number not in failed)
        if receipt is None or receipt.status in {"UNKNOWN", "DELIVERED"}:
            raise ValueError("delivery attempt replay conflict")
        if number in failed:
            if receipt.provider_message_id != failed[number]:
                raise ValueError("delivery attempt replay conflict")
        elif receipt.status != "FAILED" or receipt.provider_message_id in failed.values():
            raise ValueError("delivery attempt replay conflict")
    if previous_ids:
        request = dict(claim, tenant_id=tenant_id, failed_attempt_ids=tuple(previous_ids))
        if not callable(check_resend_policy) or check_resend_policy(conn, request) is not True:
            raise PermissionError("customer reply resend policy denied")


def _reserve_io(conn: Any, reply_key: str, cleanup: ExitStack) -> bool:
    """同一回覆只允許一次外呼或查核。會話鎖不留交易，程序中斷由連線釋放。"""
    # PostgreSQL 會話鎖可重入，需一併拒絕同連線的巢狀回呼。
    acquired = conn.execute(
        """SELECT CASE WHEN EXISTS (
               SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'
                 AND objsubid=2 AND classid=hashtext('CustomerReplyDelivery')::oid
                 AND objid=hashtext(%s)::oid
           ) THEN false ELSE pg_try_advisory_lock(hashtext('CustomerReplyDelivery'),hashtext(%s)) END""",
        (reply_key, reply_key),
    ).fetchone()
    if acquired is None or acquired[0] is not True:
        return False

    @cleanup.callback
    def release() -> None:
        if conn.closed:
            return
        with conn.transaction():
            unlocked = conn.execute(
                "SELECT pg_advisory_unlock(hashtext('CustomerReplyDelivery'),hashtext(%s))", (reply_key,)
            ).fetchone()
            if not unlocked or unlocked[0] is not True:
                raise RuntimeError("delivery session lock lost")

    return True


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
    check_resend_policy: Callable[[Any, Mapping[str, Any]], bool] | None = None,
) -> DeliveryReceipt:
    """Revalidate grant + owner epoch, submit once, then append attempt receipt.

    An UNKNOWN result remains an attempt receipt and must be reconciled by the
    caller. A new attempt requires confirmed failure and an explicit True
    from the server's local policy reader in the locked preflight transaction.
    The reader receives the connection and the bound claim with failed attempt
    IDs. It must not perform provider I/O.
    """
    required = (reply_event_id, attempt_id, retry_key, correlation_id)
    if any(type(value) is not str or not value.strip() for value in required):
        raise ValueError("delivery identifiers must be non-blank")
    for value, name in ((reply_event_id, "reply_event_id"), (attempt_id, "attempt_id"),
                        (correlation_id, "correlation_id"), (binding.get("tenant_id"), "tenant_id"),
                        (binding.get("owner", {}).get("id"), "owner id"),
                        (binding.get("thread", {}).get("id"), "thread id"),
                        (binding.get("session", {}).get("id"), "session id")):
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
            "session_id": binding["session"]["id"], "payload_hash": receipt_payload_hash(payload)}

    def lock(key: str) -> None:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    # 交易鎖只用於操作帳本。外部呼叫與查核互斥，在帳本交易提交後執行。
    with ExitStack() as cleanup:
        with store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
            lock(attempt_key)
            lock(reply_key)
            recorded = _read_attempt(conn, tenant_id=tenant_id, claim=body)
            if recorded is not None and (recorded.status != "UNKNOWN" or reconcile_unknown is None):
                return recorded
            if not _reserve_io(conn, reply_key, cleanup):
                if recorded is not None:
                    return recorded
                raise ValueError("delivery attempt replay conflict")
            if recorded is None:
                # 與 append_event 共用 Thread 鎖，在鎖內讀取最新渠道回執。
                _authorize_delivery(conn, binding, tenant_id)
                _check_previous_dispatches(conn, tenant_id=tenant_id, claim=body,
                                           check_resend_policy=check_resend_policy)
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
                recorded = _reconciled_attempt(conn, recorded, **identifiers)

        if recorded is None:
            raise ValueError("delivery attempt replay conflict")
        if recorded.status != "UNKNOWN" or reconcile_unknown is None:
            return recorded
        result = reconcile_unknown()
        if result is None:
            return recorded
        reconciled = _validate_receipt(result, reconciliation=True)
        with store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
            lock(reply_key)
            current = _read_attempt(conn, tenant_id=tenant_id, claim=body)
            if current is None:
                raise ValueError("delivery attempt replay conflict")
            if _combine_receipts(current, reconciled) == current:
                return current
            _append_reconciliation(conn, **identifiers, receipt=reconciled)
        return reconciled
