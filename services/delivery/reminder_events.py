"""權威異動在自己的 tenant_transaction 內記錄提醒，無派送副作用。"""
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
from psycopg.pq import TransactionStatus

from db.repository.outbox_inbox_repository import append_outbox_event
from services.delivery.notification_state import _text, current_reminder, project_notification
from services.delivery.receipt_replay import _outbox_events, _uuid
from services.delivery.resend_policy import _history, _stream_id

STREAM = "notification.reminder"


def _verify_result(conn, tenant, notification, transaction, slot, revision, cancel):
    events = _outbox_events(conn, tenant, notification)
    if events and events[0]["event_type"] != "RESULT":
        raise ValueError("missing original result")
    results = [event for event in events if event["event_type"] == "RESULT"]
    state = project_notification(results, tenant_id=tenant, notification_id=notification)
    if state.transaction_id != transaction:
        raise ValueError("transaction mismatch")
    for result in results:
        route = result.get("route")
        if (not isinstance(route, dict) or route != results[0].get("route")
                or route.get("kind") != "REMINDER" or route.get("slot") != slot
                or route.get("purpose") not in ("SERVICE", "MARKETING")):
            raise ValueError("reminder route mismatch")
        _text(route.get("subject_id"))
        _text(route.get("channel_id"))
        version = route.get("revision")
        if (type(version) is not int or version < 1
                or (version >= revision if cancel else version != revision)):
            raise ValueError("reminder revision mismatch")


def append_reminder_event(
    conn: psycopg.Connection, *, tenant_id: str, transaction_id: str, purpose: str,
    resource_revision: int, event_type: str, notification_id: str, due_at: str | None = None,
) -> str:
    """回傳既有或新增的事件 ID。取消時 notification_id 指向被取消的 RESULT。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller transaction required")
    tenant, isolation = conn.execute(
        "SELECT current_setting('app.tenant_id', true), current_setting('transaction_isolation')"
    ).fetchone()
    if not tenant or tenant != tenant_id or _uuid(tenant) != tenant:
        raise ValueError("tenant mismatch")
    if isolation != "read committed":
        raise ValueError("read committed required")
    scope = dict(transaction_id=_text(transaction_id), purpose=_text(purpose))
    identity = _uuid(_text(notification_id))
    if not identity or type(resource_revision) is not int or not 1 <= resource_revision <= 2147483647:
        raise ValueError("invalid notification or revision")
    cancel = event_type == "CANCELLED"
    body = scope.copy()
    if cancel:
        if due_at is not None:
            raise ValueError("cancel cannot set due_at")
    elif event_type in ("SCHEDULED", "RESCHEDULED"):
        due = datetime.fromisoformat(_text(due_at))
        if due.tzinfo is None:
            raise ValueError("timezone required")
        body.update(notification_id=identity, due_at=due.astimezone(timezone.utc).isoformat())
    else:
        raise ValueError("invalid reminder event")

    # 空串流也要互斥。取鎖後另發 SELECT，才能讀到前一筆提交。
    key = _stream_id(transaction_id, purpose)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                 (f"{STREAM}:{tenant}:{key}",))
    evidence = []
    events = _history(conn, tenant, STREAM, scope, evidence)
    latest = current_reminder(events, tenant_id=tenant, **scope)
    candidate = dict(body, tenant_id=tenant, resource_revision=resource_revision, event_type=event_type)
    duplicate = None
    versions = {}
    for event, event_id in zip(events, evidence):
        version = event["resource_revision"]
        if versions.setdefault(version, event) != event:
            raise ValueError(f"conflicting reminder revision {version}: {event_id}")
        if event["resource_revision"] == resource_revision:
            if event != candidate:
                raise ValueError(f"conflicting reminder revision {resource_revision}: {event_id}")
            duplicate = event_id

    _verify_result(conn, tenant, identity, transaction_id, purpose, resource_revision, cancel)
    if duplicate:
        if cancel:
            original = conn.execute(
                "SELECT correlation_id FROM outbox_event WHERE tenant_id = %s AND id = %s",
                (tenant, duplicate),
            ).fetchone()[0]
            if str(original) != identity:
                raise ValueError(f"conflicting cancellation: {duplicate}")
        return duplicate
    if versions and resource_revision < max(versions):
        raise ValueError("obsolete reminder revision")
    if cancel and latest and latest.notification_id != identity:
        raise ValueError("cancellation target mismatch")
    current_reminder([*events, candidate], tenant_id=tenant, **scope)
    event_id = str(uuid4())
    append_outbox_event(
        conn, tenant_id=tenant, event_id=event_id, aggregate_type=STREAM, aggregate_id=key,
        sequence=len(events) + 1, event_type=event_type, schema_version="v1", payload=body,
        occurred_at=datetime.now(timezone.utc).isoformat(), resource_revision=resource_revision,
        correlation_id=identity,
    )
    return event_id
