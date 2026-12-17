"""由原交易服務與派送 worker 在各自的租戶交易內寫入通知事實。"""
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from db.repository.outbox_inbox_repository import append_outbox_event
from services.delivery.notification_state import _text
from services.delivery.dispatch_policy import _stream_id, dispatch_denial
from services.delivery.policy_events import CHANNEL, CONSENT, _lock
from services.delivery.receipt_replay import (
    NOTIFICATION_OPERATION, OUTBOX_AGGREGATE, OUTBOX_SCHEMA, SOURCE_FIELDS,
    _expected_source, _outbox_events, _uuid, replay_notification,
)
from services.delivery.reminder_events import STREAM as REMINDER


def _identity(value):
    identity = _uuid(_text(value))
    if not identity:
        raise ValueError("invalid UUID")
    return identity


def _result(transaction_id, voucher_ref, required, route):
    if type(required) is not bool or not isinstance(route, dict):
        raise ValueError("invalid delivery policy or route")
    fields = {"subject_id", "channel_id", "purpose", "kind"}
    if route.get("kind") == "REMINDER":
        fields.update(("slot", "revision"))
        _text(route.get("slot"))
        revision = route.get("revision")
        if type(revision) is not int or not 1 <= revision <= 2147483647:
            raise ValueError("invalid reminder revision")
    elif route.get("kind") != "NOTICE":
        raise ValueError("invalid route kind")
    if set(route) != fields or route.get("purpose") not in ("SERVICE", "MARKETING"):
        raise ValueError("invalid route")
    _text(route["subject_id"])
    _text(route["channel_id"])
    return dict(transaction_id=_text(transaction_id), voucher_ref=_text(voucher_ref),
                required=required, route=route.copy())


def _stream(conn, tenant, notification):
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller transaction required")
    current, isolation = conn.execute(
        "SELECT current_setting('app.tenant_id', true), current_setting('transaction_isolation')"
    ).fetchone()
    if current != tenant or _identity(tenant) != tenant:
        raise ValueError("tenant mismatch")
    if isolation != "read committed":
        raise ValueError("read committed required")
    # 空串流也要序列化，等鎖後才取得新快照。
    _lock(conn, tenant, OUTBOX_AGGREGATE, notification)
    events = _outbox_events(conn, tenant, notification)
    if events and (events[0]["event_type"] != "RESULT"
                   or any(e["event_type"] != "DISPATCH" for e in events[1:])):
        raise ValueError("invalid notification history")
    return events


def _append(conn, tenant, notification, events, kind, body):
    identity = str(uuid4())
    append_outbox_event(
        conn, tenant_id=tenant, event_id=identity, aggregate_type=OUTBOX_AGGREGATE,
        aggregate_id=notification, sequence=len(events) + 1, event_type=kind,
        schema_version=OUTBOX_SCHEMA, payload=body, correlation_id=notification,
        causation_id=body.get("attempt_id"), occurred_at=datetime.now(timezone.utc).isoformat(),
    )
    return identity


def _original(conn, tenant, notification, sequence, body):
    identity, matches = conn.execute(
        """SELECT id, payload = %s FROM outbox_event
           WHERE tenant_id = %s AND aggregate_type = %s AND aggregate_id = %s AND sequence = %s""",
        (Jsonb(body), tenant, OUTBOX_AGGREGATE, notification, sequence),
    ).fetchone()
    if not matches:
        raise ValueError(f"conflicting notification event: {identity}")
    return str(identity)


def append_notification_result(
    conn: psycopg.Connection, *, tenant_id: str, notification_id: str, transaction_id: str,
    voucher_ref: str, required: bool, route: dict,
) -> str:
    """原交易權威服務傳入已核實的不可變憑證版本與收件路由。"""
    notification = _identity(notification_id)
    body = _result(transaction_id, voucher_ref, required, route)
    events = _stream(conn, tenant_id, notification)
    if events:
        return _original(conn, tenant_id, notification, 1, body)
    return _append(conn, tenant_id, notification, events, "RESULT", body)


def append_notification_dispatch(
    conn: psycopg.Connection, *, tenant_id: str, notification_id: str, task_id: str, attempt_id: str,
) -> str:
    """只接受識別，從正式任務及渠道綁定取得預期回執來源。"""
    notification, task, attempt = map(_identity, (notification_id, task_id, attempt_id))
    events = _stream(conn, tenant_id, notification)
    if not events:
        raise ValueError("missing original result")
    row = conn.execute(
        """SELECT t.request_snapshot FROM execution_attempt a
           JOIN execution_task t ON t.tenant_id = a.tenant_id AND t.id = a.task_id
           WHERE a.tenant_id = %s AND a.id = %s AND t.id = %s AND t.kind = 'ACTION'
             AND t.operation = %s AND a.attempt_kind = 'DISPATCH'
             AND a.request_hash = t.request_hash""",
        (tenant_id, attempt, task, NOTIFICATION_OPERATION),
    ).fetchone()
    if not row or not isinstance(row[0], dict) or _uuid(row[0].get("notification_id")) != notification:
        raise ValueError("notification attempt mismatch")
    snapshot = row[0]
    result = _result(snapshot.get("transaction_id"), snapshot.get("voucher_ref"),
                     snapshot.get("required"), snapshot.get("route"))
    _original(conn, tenant_id, notification, 1, result)
    source = {key: _text(snapshot.get(key)) for key in SOURCE_FIELDS}
    expected = _expected_source(source)
    source["connector_account_id"] = expected[0]
    body = dict(source, task_id=task, attempt_id=attempt)
    for sequence, event in enumerate(events[1:], 2):
        if _uuid(event.get("attempt_id")) == attempt:
            return _original(conn, tenant_id, notification, sequence, body)

    if any(_expected_source(event) != expected for event in events[1:]):
        raise ValueError("CHANNEL_CHANGED")
    route = result["route"]
    transaction = result["transaction_id"]
    # 與權威寫入端共用交易鎖。等鎖完成後才在新快照讀取政策及資料庫時鐘。
    if route["kind"] == "REMINDER":
        _lock(conn, tenant_id, REMINDER, _stream_id(transaction, route["slot"]))
    _lock(conn, tenant_id, CHANNEL, _stream_id(route["channel_id"]))
    _lock(conn, tenant_id, CONSENT,
          _stream_id(route["subject_id"], route["channel_id"], route["purpose"]))
    reason = dispatch_denial(conn, tenant=tenant_id, notification_id=notification,
                             transaction_id=transaction, route=route, source=expected, evidence=[])
    if reason:
        raise ValueError(reason)

    # 正式嘗試已在外層交易內，重播前必須先補齊對應事件。拒絕時撤銷暫寫。
    with conn.transaction():
        identity = _append(conn, tenant_id, notification, events, "DISPATCH", body)
        replay = replay_notification(conn, tenant_id=tenant_id, notification_id=notification)
        if any(status != "FAILED" for key, status in replay.state.attempts.items() if key != attempt):
            raise ValueError("prior dispatch has not failed")
        if len(events) > 1 and (replay.unlinked or replay.quarantined):
            raise ValueError("unresolved receipt")
        return identity
