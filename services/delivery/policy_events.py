"""用途同意及渠道權威端的交易內寫入入口，不接收模型或回執 payload。"""
from datetime import datetime, timezone
from uuid import uuid4

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from db.repository.outbox_inbox_repository import append_outbox_event
from services.delivery.notification_state import _text
from services.delivery.receipt_replay import _expected_source, _uuid
from services.delivery.resend_policy import _history, _stream_id

CONSENT = "notification.consent"
CHANNEL = "notification.channel"


def _expiry(value):
    until = datetime.fromisoformat(_text(value))
    if until.tzinfo is None:
        raise ValueError("timezone required")
    return until.astimezone(timezone.utc).isoformat()


def _lock(conn, tenant, stream, key):
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                 (f"{stream}:{tenant}:{key}",))


def append_policy_event(
    conn: psycopg.Connection, *, tenant_id: str, subject_id: str, channel_id: str,
    connector_account_id: str, environment: str, producer: str, resource_revision: int,
    event_type: str, purpose: str | None = None, expires_at: str | None = None,
) -> str:
    """由已驗證異動的內部服務在同一 tenant_transaction 呼叫，回傳原或新事件 ID。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller transaction required")
    tenant, isolation = conn.execute(
        "SELECT current_setting('app.tenant_id', true), current_setting('transaction_isolation')"
    ).fetchone()
    if not tenant or tenant != tenant_id or _uuid(tenant) != tenant:
        raise ValueError("tenant mismatch")
    if isolation != "read committed":
        raise ValueError("read committed required")
    if type(resource_revision) is not int or not 1 <= resource_revision <= 2147483647:
        raise ValueError("invalid revision")
    binding = dict(subject_id=_text(subject_id), channel_id=_text(channel_id),
                   connector_account_id=_text(connector_account_id),
                   environment=_text(environment), producer=_text(producer))
    binding["connector_account_id"] = _expected_source(binding)[0]
    channel_key = _stream_id(channel_id)
    if event_type in ("GRANTED", "WITHDRAWN") and purpose in ("SERVICE", "MARKETING"):
        stream, key = CONSENT, _stream_id(subject_id, channel_id, purpose)
        scope = dict(binding, purpose=purpose)
        kinds = ("GRANTED", "WITHDRAWN")
    elif event_type in ("ACTIVE", "INVALID") and purpose is None:
        stream, key, scope = CHANNEL, channel_key, binding
        kinds = ("ACTIVE", "INVALID")
    else:
        raise ValueError("invalid policy event or purpose")
    body = scope.copy()
    if event_type == kinds[0] or expires_at is not None:
        body["expires_at"] = _expiry(expires_at)

    # 同意可能早於首筆渠道事件。先鎖共同渠道，避免不同用途或收件人搶先換綁。
    _lock(conn, tenant, CHANNEL, channel_key)
    if stream == CONSENT:
        _lock(conn, tenant, stream, key)
        _history(conn, tenant, CHANNEL, binding, [])
    conflict = conn.execute(
        """SELECT id FROM outbox_event WHERE tenant_id = %s AND aggregate_type = %s
           AND payload->>'channel_id' = %s AND NOT (payload @> %s::jsonb) LIMIT 1""",
        (tenant, CONSENT, channel_id, Jsonb(binding)),
    ).fetchone()
    if conflict:
        raise ValueError(f"channel binding conflict: {conflict[0]}")

    evidence = []
    events = _history(conn, tenant, stream, scope, evidence)
    versions = {}
    for event, identity in zip(events, evidence):
        revision = event["resource_revision"]
        if event["event_type"] not in kinds or versions.setdefault(revision, event) != event:
            raise ValueError(f"invalid policy history: {identity}")
        if event["event_type"] == kinds[0]:
            _expiry(event.get("expires_at"))
    for event, identity in zip(events, evidence):
        if event["resource_revision"] == resource_revision:
            prior = event.copy()
            if "expires_at" in prior:
                prior["expires_at"] = _expiry(prior["expires_at"])
            if prior != dict(body, tenant_id=tenant, resource_revision=resource_revision,
                             event_type=event_type):
                raise ValueError(f"conflicting policy revision: {identity}")
            return identity
    if versions and resource_revision < max(versions):
        raise ValueError("obsolete policy revision")
    identity = str(uuid4())
    append_outbox_event(
        conn, tenant_id=tenant, event_id=identity, aggregate_type=stream, aggregate_id=key,
        sequence=len(events) + 1, event_type=event_type, schema_version="v1", payload=body,
        occurred_at=datetime.now(timezone.utc).isoformat(), resource_revision=resource_revision,
    )
    return identity
