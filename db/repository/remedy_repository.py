"""ENG-07 explicit remedy notification and complaint resolution commands."""
from __future__ import annotations

import json
from datetime import datetime
from uuid import UUID, uuid4
from typing import Any

import psycopg

from services.aftercare import complaint_lifecycle as lifecycle

from .errors import IdempotencyConflict, VersionConflict
from .outbox_inbox_repository import append_outbox_event


def result_notification_state(state: str | None, evidence: object) -> str | None:
    """舊送達列缺少有效格式的證據時，沿用無法確認通知的空值。"""
    if state == "DELIVERED" and (not isinstance(evidence, dict) or not evidence):
        return None
    return state


def record_remedy_notification(
    conn: psycopg.Connection, *, tenant_id: str, notification_id: str,
    remedy_action_id: str, business_key: str, state: str, evidence: dict[str, Any] | None,
) -> None:
    if state not in ("PENDING", "DELIVERED", "FAILED"):
        raise ValueError("invalid remedy notification state")
    if result_notification_state(state, evidence) is None:
        raise ValueError("remedy notification delivery requires evidence")
    inserted = conn.execute(
        """INSERT INTO remedy_notification
                (tenant_id, id, remedy_action_id, business_key, state, evidence)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, business_key) DO NOTHING
            RETURNING id""",
        (tenant_id, notification_id, remedy_action_id, business_key, state,
         json.dumps(evidence) if evidence is not None else None),
    ).fetchone()
    if inserted is not None:
        return

    # The named unique constraint arbitrates the first write.  If another
    # transaction won it, lock and read its row only after the conflict has
    # resolved.  Do not catch general integrity errors: a duplicate primary
    # key, FK failure, or other malformed request must still abort normally.
    existing = conn.execute(
        """SELECT remedy_action_id, state FROM remedy_notification
             WHERE tenant_id = %s AND business_key = %s FOR UPDATE""",
        (tenant_id, business_key),
    ).fetchone()
    if existing is None:  # pragma: no cover - conflict winner cannot disappear in this transaction.
        raise RuntimeError("remedy notification conflict row disappeared")
    if UUID(str(existing[0])) != UUID(str(remedy_action_id)):
        raise IdempotencyConflict("notification key is already bound to another remedy action")
    # Delivery is a terminal fact. A late retry/failure must never turn a
    # successfully delivered notification back into a pending action.
    if existing[1] == state or existing[1] == "DELIVERED":
        return
    conn.execute(
        "UPDATE remedy_notification SET state = %s, evidence = %s WHERE tenant_id = %s AND business_key = %s",
        (state, json.dumps(evidence) if evidence is not None else None, tenant_id, business_key),
    )


def _now(conn: psycopg.Connection) -> datetime:
    row = conn.execute("SELECT clock_timestamp()").fetchone()
    if not row or not isinstance(row[0], datetime) or row[0].utcoffset() is None:
        raise RuntimeError("database clock unavailable")
    return row[0]


def _lock(conn, tenant_id, complaint_id, expected_revision):
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("expected_revision must be a positive integer")
    row = conn.execute(
        """SELECT revision, status, resolution, verification_state FROM complaint
            WHERE tenant_id=%s AND id=%s FOR UPDATE""", (tenant_id, complaint_id),
    ).fetchone()
    if row is None:
        raise VersionConflict("complaint unavailable")
    return row


def _active_actions(conn, tenant_id, complaint_id):
    rows = conn.execute(
        """SELECT id::text, state FROM remedy_action
            WHERE tenant_id=%s AND complaint_id=%s ORDER BY id FOR UPDATE""",
        (tenant_id, complaint_id),
    ).fetchall()
    if not rows:
        return []
    # 補救與退款各自提交結果。先鎖住動作，再讀取原付款途徑的退款。
    refunds = conn.execute(
        """SELECT remedy_action_id::text, state FROM refund
            WHERE tenant_id=%s AND remedy_action_id=ANY(%s::uuid[]) ORDER BY id FOR UPDATE""",
        (tenant_id, [key for key, _ in rows]),
    ).fetchall()
    active = {"RESERVED", "SUBMITTED", "PENDING", "UNKNOWN"}
    outstanding = {key for key, state in refunds if state in active}
    return [key for key, state in rows if state in active or key in outstanding]


def _record(conn, tenant_id, complaint_id, revision, status, payload, now, resolution=None):
    updated = conn.execute(
        """UPDATE complaint SET status=%s, resolution=%s, revision=revision+1
            WHERE tenant_id=%s AND id=%s AND revision=%s RETURNING revision""",
        (status, json.dumps(resolution) if resolution is not None else None,
         tenant_id, complaint_id, revision),
    ).fetchone()
    if not updated:
        raise VersionConflict("complaint changed")
    append_outbox_event(
        conn, tenant_id=tenant_id, aggregate_type="Complaint", aggregate_id=complaint_id,
        event_id=str(uuid4()), sequence=updated[0], resource_revision=updated[0],
        event_type=f"Complaint.{status}", schema_version="1", occurred_at=now.isoformat(),
        payload={"expected_revision": revision, **payload},
    )
    return updated[0]


def _open_actions(conn, tenant_id, complaint_id, expected_revision):
    revision, status, _, _ = _lock(conn, tenant_id, complaint_id, expected_revision)
    if revision != expected_revision or status in ("RESOLVED", "CLOSED"):
        raise VersionConflict("expected an open complaint at this revision")
    return _active_actions(conn, tenant_id, complaint_id)


def resolution_blockers(conn, *, tenant_id: str, complaint_id: str, expected_revision: int) -> list[str]:
    """以目前客訴版本鎖定補救、退款與結果通知，供投影及實際結案各自核對。"""
    actions = _open_actions(conn, tenant_id, complaint_id, expected_revision)
    # 保留缺少回執的動作。只在子查詢內鎖通知實體，外層仍可讀到沒有通知的補救。
    rows = conn.execute("""SELECT a.id::text, a.state, t.operation, notice.state, notice.evidence
        FROM remedy_action a
        LEFT JOIN execution_task t ON t.tenant_id=a.tenant_id AND t.id=a.root_task_id
        LEFT JOIN LATERAL (
            SELECT n.state, n.evidence FROM remedy_notification n
            WHERE n.tenant_id=a.tenant_id AND n.remedy_action_id=a.id
              AND n.business_key='result:' || a.id::text FOR UPDATE OF n
        ) notice ON true
        WHERE a.tenant_id=%s AND a.complaint_id=%s ORDER BY a.id""", (tenant_id, complaint_id)).fetchall()
    for key, state, operation, delivery, evidence in rows:
        # 售後服務在成功和正式失敗時都記錄結果通知。舊補救只核對原有的結果通知。
        required = state in ("SUCCEEDED", "FAILED") and (operation or "").startswith("aftercare.")
        if (required or delivery is not None) and result_notification_state(delivery, evidence) != "DELIVERED":
            actions.append(key)
    return list(dict.fromkeys(actions))


def resolve_complaint(
    conn: psycopg.Connection, *, tenant_id: str, complaint_id: str, expected_revision: int,
    resolution_reason: str, unresolved_items: list[str], customer_responded: bool | None,
) -> int:
    actions = resolution_blockers(conn, tenant_id=tenant_id, complaint_id=complaint_id,
                                  expected_revision=expected_revision)
    now = _now(conn)
    result = lifecycle.resolution(resolution_reason, unresolved_items, customer_responded, actions, now)
    return _record(conn, tenant_id, complaint_id, expected_revision, "RESOLVED",
                   {"resolution": result}, now, result)


def follow_up_complaint(
    conn: psycopg.Connection, *, tenant_id: str, complaint_id: str, expected_revision: int,
    unresolved_items: list[str], due_at: datetime, customer_responded: bool | None,
) -> int:
    todo = lifecycle.follow_up(unresolved_items, due_at)
    todo["customer_responded"] = lifecycle.response(customer_responded)
    todo["active_actions"] = _open_actions(conn, tenant_id, complaint_id, expected_revision)
    now = _now(conn)
    if due_at <= now:
        raise ValueError("follow-up deadline must be in the future")
    status = "WAITING_CUSTOMER" if customer_responded is False else "RESOLVING"
    return _record(conn, tenant_id, complaint_id, expected_revision, status, todo, now)


def reopen_complaint(
    conn: psycopg.Connection, *, tenant_id: str, complaint_id: str, expected_revision: int,
    request_id: str, reason: str, evidence: str, unresolved_items: list[str], due_at: datetime,
) -> int:
    request = {
        "request_id": lifecycle.required(request_id, "request_id"),
        "reason": lifecycle.required(reason, "reason"),
        "evidence": lifecycle.required(evidence, "evidence"),
        "expected_revision": expected_revision,
        **lifecycle.follow_up(unresolved_items, due_at),
    }
    revision, status, previous, verification = _lock(conn, tenant_id, complaint_id, expected_revision)
    replay = conn.execute(
        """SELECT sequence,payload FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
            AND aggregate_type='Complaint' AND event_type='Complaint.REOPENED'
            AND payload->>'request_id'=%s""",
        (tenant_id, complaint_id, request["request_id"]),
    ).fetchone()
    if replay:
        if any(replay[1][key] != value for key, value in request.items()):
            raise IdempotencyConflict("reopen request content changed")
        return replay[0]
    if revision != expected_revision or status not in ("RESOLVED", "CLOSED"):
        raise VersionConflict("expected a resolved complaint at this revision")
    if verification != "VERIFIED":
        raise ValueError("reopening requires verification")
    actions = _active_actions(conn, tenant_id, complaint_id)
    now = _now(conn)
    if due_at <= now:
        raise ValueError("follow-up deadline must be in the future")
    return _record(conn, tenant_id, complaint_id, revision, "REOPENED",
                   {**request, "previous_status": status, "previous_resolution": previous,
                    "active_actions": actions}, now)


def due_complaints(conn: psycopg.Connection, *, tenant_id: str, as_of: datetime) -> list[dict]:
    """只回傳目前版本已到期的待辦，舊事件保留供查核。"""
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError("as_of must include a time zone")
    rows = conn.execute(
        """SELECT c.id::text, c.revision, e.payload
             FROM complaint c JOIN outbox_event e
               ON e.tenant_id=c.tenant_id AND e.aggregate_id=c.id
              AND e.aggregate_type='Complaint' AND e.sequence=c.revision
            WHERE c.tenant_id=%s AND c.status IN ('WAITING_CUSTOMER','RESOLVING','REOPENED','CHECKING')
              AND (e.payload->>'due_at')::timestamptz <= %s
            ORDER BY (e.payload->>'due_at')::timestamptz, c.id""",
        (tenant_id, as_of),
    ).fetchall()
    return [{"complaint_id": cid, "revision": revision, "due_at": payload["due_at"],
             "unresolved_items": payload["unresolved_items"], "active_actions": payload["active_actions"]}
            for cid, revision, payload in rows]
