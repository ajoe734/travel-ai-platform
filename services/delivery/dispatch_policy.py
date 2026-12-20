"""新增派送及唯讀補送判定共用的政策證據。交易鎖由寫入端取得。"""
import json
from datetime import datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from services.delivery.notification_state import current_reminder


def _stream_id(*scope: str) -> str:
    return str(uuid5(NAMESPACE_URL, json.dumps(scope, separators=(",", ":"))))


def _history(conn: Any, tenant: str, stream: str, scope: dict, evidence: list[str]) -> list[dict]:
    if stream == "notification.reminder":
        key = _stream_id(scope["transaction_id"], scope["purpose"])
    elif stream == "notification.consent":
        key = _stream_id(scope["subject_id"], scope["channel_id"], scope["purpose"])
    else:
        key = _stream_id(scope["channel_id"])
    rows = conn.execute(
        """
        SELECT id, sequence, schema_version, event_type, resource_revision, payload
        FROM outbox_event
        WHERE tenant_id = %s AND aggregate_type = %s AND aggregate_id = %s
        ORDER BY sequence
        """,
        (tenant, stream, key),
    ).fetchall()
    events = []
    for index, (identity, sequence, schema, kind, revision, body) in enumerate(rows, 1):
        evidence.append(str(identity))
        if (sequence != index or schema != "v1" or type(revision) is not int or revision < 1
                or not isinstance(body, dict) or body.get("tenant_id", tenant) != tenant
                or any(body.get(k) != v for k, v in scope.items())):
            raise ValueError("invalid policy stream")
        events.append({**body, "tenant_id": tenant, "event_type": kind, "resource_revision": revision})
    return events


def _active(events: list[dict], allowed: str, denied: str, now: datetime) -> bool:
    versions = {}
    for event in events:
        if event["event_type"] not in (allowed, denied):
            return False
        if versions.setdefault(event["resource_revision"], event) != event:
            return False
    if not versions:
        return False
    latest = versions[max(versions)]
    expiry = latest.get("expires_at")
    if latest["event_type"] != allowed or not isinstance(expiry, str):
        return False
    until = datetime.fromisoformat(expiry)
    return until.tzinfo is not None and now < until


def dispatch_denial(conn: Any, *, tenant: str, notification_id: str, transaction_id: str,
                    route: dict, source: tuple[str, str, str], evidence: list[str]) -> str | None:
    """回傳拒絕原因，通過僅代表目前政策允許，執行授權仍須獨立驗證。"""
    subject, channel, purpose = (route.get(k) for k in ("subject_id", "channel_id", "purpose"))
    if not all(isinstance(x, str) and x.strip() for x in (subject, channel)):
        return "INVALID_ROUTE"
    if purpose not in ("SERVICE", "MARKETING") or route.get("kind") not in ("NOTICE", "REMINDER"):
        return "INVALID_PURPOSE_OR_KIND"
    binding = dict(subject_id=subject, channel_id=channel, connector_account_id=source[0],
                   environment=source[1], producer=source[2])
    try:
        if route["kind"] == "REMINDER":
            slot, revision = route.get("slot"), route.get("revision")
            if not isinstance(slot, str) or not slot.strip() or type(revision) is not int:
                return "INVALID_REMINDER"
            scope = dict(transaction_id=transaction_id, purpose=slot)
            events = _history(conn, tenant, "notification.reminder", scope, evidence)
            latest = current_reminder(events, tenant_id=tenant, **scope)
            if not latest or latest.notification_id != notification_id or latest.revision != revision:
                return "REMINDER_NOT_CURRENT"
        elif "revision" in route or "slot" in route:
            return "INVALID_REMINDER"
        grants = _history(conn, tenant, "notification.consent", dict(**binding, purpose=purpose), evidence)
        channels = _history(conn, tenant, "notification.channel", binding, evidence)
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        if not _active(grants, "GRANTED", "WITHDRAWN", now):
            return "CONSENT_NOT_CURRENT"
        if not _active(channels, "ACTIVE", "INVALID", now):
            return "CHANNEL_NOT_CURRENT"
    except ValueError:
        return "INVALID_POLICY_EVIDENCE"
    return None
