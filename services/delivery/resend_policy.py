"""通知補送的唯讀判定。正式呼叫端只經 replay_notification 取得結果。"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from services.delivery.notification_state import NotificationState, current_reminder


@dataclass(frozen=True)
class ResendTarget:
    tenant_id: str
    notification_id: str
    transaction_id: str
    voucher_ref: str
    subject_id: str
    channel_id: str
    purpose: str
    source: tuple[str, str, str]
    failed_attempt_id: str


@dataclass(frozen=True)
class ResendDecision:
    action: str
    reason: str
    target: ResendTarget | None = None
    evidence: tuple[str, ...] = ()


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


def _decide_resend(conn: Any, state: NotificationState, results: list[dict],
                   sources: dict[str, tuple[str, str, str]], unresolved: bool) -> ResendDecision:
    if state.status != "FAILED":
        return ResendDecision(state.next_action, state.status)
    if unresolved:
        return ResendDecision("RECONCILE", "UNRESOLVED_RECEIPT")
    evidence: list[str] = []

    def hold(reason: str) -> ResendDecision:
        return ResendDecision("REVIEW_ALTERNATIVE", reason, evidence=tuple(evidence))

    route = results[0].get("route")
    if not isinstance(route, dict) or any(row.get("route") != route for row in results):
        return hold("MISSING_OR_CONFLICTING_ROUTE")
    subject, channel, purpose = (route.get(k) for k in ("subject_id", "channel_id", "purpose"))
    if not all(isinstance(x, str) and x.strip() for x in (subject, channel)):
        return hold("INVALID_ROUTE")
    if purpose not in ("SERVICE", "MARKETING") or route.get("kind") not in ("NOTICE", "REMINDER"):
        return hold("INVALID_PURPOSE_OR_KIND")
    attempt = next(reversed(state.attempts))
    source = sources[attempt]
    if any(value != source for value in sources.values()):
        return hold("CHANNEL_CHANGED")
    tenant = state.tenant_id
    binding = dict(subject_id=subject, channel_id=channel, connector_account_id=source[0],
                   environment=source[1], producer=source[2])
    try:
        if route["kind"] == "REMINDER":
            slot, revision = route.get("slot"), route.get("revision")
            if not isinstance(slot, str) or not slot.strip() or type(revision) is not int:
                return hold("INVALID_REMINDER")
            scope = dict(transaction_id=state.transaction_id, purpose=slot)
            events = _history(conn, tenant, "notification.reminder", scope, evidence)
            latest = current_reminder(events, tenant_id=tenant, **scope)
            if not latest or latest.notification_id != state.notification_id or latest.revision != revision:
                return hold("REMINDER_NOT_CURRENT")
        elif "revision" in route or "slot" in route:
            return hold("INVALID_REMINDER")
        grants = _history(conn, tenant, "notification.consent", dict(**binding, purpose=purpose), evidence)
        channels = _history(conn, tenant, "notification.channel", binding, evidence)
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        if not _active(grants, "GRANTED", "WITHDRAWN", now):
            return hold("CONSENT_NOT_CURRENT")
        if not _active(channels, "ACTIVE", "INVALID", now):
            return hold("CHANNEL_NOT_CURRENT")
    except ValueError:
        return hold("INVALID_POLICY_EVIDENCE")
    target = ResendTarget(tenant, state.notification_id, state.transaction_id, state.voucher_ref,
                          subject, channel, purpose, source, attempt)
    return ResendDecision("RESEND_NOTIFICATION", "VERIFIED_FAILURE", target, tuple(evidence))
