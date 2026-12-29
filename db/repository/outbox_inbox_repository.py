"""Transactional outbox/inbox (docs/sd/connector-result-and-reconciliation.md §6-7).

append_outbox_event must always be called inside the same transaction as the
business write it describes -- this module does not open its own
transaction, by design, so that invariant is visible at every call site via
db.tenant_transaction(...).
"""
from __future__ import annotations

import json
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    import psycopg
from .rows import row_as_dict

_INBOX_COLUMNS = [
    "tenant_id", "id", "connector_account_id", "environment", "producer", "source_event_id",
    "raw_hash", "raw_payload", "received_at", "processing_status", "processed_at",
]


def append_outbox_event(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    event_id: str,
    aggregate_type: str,
    aggregate_id: str,
    sequence: int,
    event_type: str,
    schema_version: str,
    payload: dict[str, Any],
    occurred_at: str,
    causation_id: str | None = None,
    correlation_id: str | None = None,
    resource_revision: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO outbox_event
            (tenant_id, id, aggregate_type, aggregate_id, sequence, event_type, schema_version,
             causation_id, correlation_id, resource_revision, payload, occurred_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            tenant_id, event_id, aggregate_type, aggregate_id, sequence, event_type, schema_version,
            causation_id, correlation_id, resource_revision, json.dumps(payload, default=str), occurred_at,
        ),
    )


def mark_outbox_published(conn: psycopg.Connection, *, tenant_id: str, event_id: str) -> None:
    conn.execute(
        """
        UPDATE outbox_event
        SET published_at = now(), dispatch_attempts = dispatch_attempts + 1
        WHERE tenant_id = %s AND id = %s
        """,
        (tenant_id, event_id),
    )


class InboxOutcome:
    CREATED = "created"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"

    def __init__(self, outcome: str, row: dict[str, Any] | None):
        self.outcome = outcome
        self.row = row

    def require_row(self) -> dict[str, Any]:
        """只有能追溯原事件的收件結果可套用或重播。"""
        row = self.row
        if row is None or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise RuntimeError("inbox receipt has no event id")
        return row


def record_inbound_event(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    event_id: str,
    connector_account_id: str | None,
    environment: str | None,
    producer: str,
    source_event_id: str,
    raw_hash: str,
    raw_payload: dict[str, Any],
) -> InboxOutcome:
    """同一來源鍵與 hash 重送時回傳原事件。異內容則保留原文、追加證據並隔離。"""
    payload = json.dumps(raw_payload, default=str)
    inserted = conn.execute(
        """
        INSERT INTO inbox_event
            (tenant_id, id, connector_account_id, environment, producer, source_event_id, raw_hash, raw_payload)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (tenant_id, connector_account_id, environment, producer, source_event_id)
        DO NOTHING
        RETURNING tenant_id, id, connector_account_id, environment, producer, source_event_id,
                  raw_hash, raw_payload, received_at, processing_status, processed_at
        """,
        (tenant_id, event_id, connector_account_id, environment, producer, source_event_id, raw_hash, payload),
    ).fetchone()
    if inserted is not None:
        return InboxOutcome(InboxOutcome.CREATED, row_as_dict(_INBOX_COLUMNS, inserted))

    # READ COMMITTED 下另起查詢才能看見等待期間提交的原事件，並鎖住它再判斷。
    existing = conn.execute(
        """
        SELECT tenant_id, id, connector_account_id, environment, producer, source_event_id,
               raw_hash, raw_payload, received_at, processing_status, processed_at
        FROM inbox_event
        WHERE tenant_id = %s AND connector_account_id IS NOT DISTINCT FROM %s
          AND environment IS NOT DISTINCT FROM %s
          AND producer = %s AND source_event_id = %s
        FOR UPDATE
        """,
        (tenant_id, connector_account_id, environment, producer, source_event_id),
    ).fetchone()
    if existing is None:
        raise RuntimeError("Conflicting inbox event is missing after insert")
    row = row_as_dict(_INBOX_COLUMNS, existing)
    if row["raw_hash"] == raw_hash:
        return InboxOutcome(InboxOutcome.DUPLICATE, row)
    conn.execute(
        """
        INSERT INTO inbox_event_conflict (tenant_id, id, inbox_event_id, conflicting_hash, conflicting_payload)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (tenant_id, event_id, row["id"], raw_hash, payload),
    )
    conn.execute(
        "UPDATE inbox_event SET processing_status = 'QUARANTINED' WHERE tenant_id = %s AND id = %s",
        (tenant_id, row["id"]),
    )
    return InboxOutcome(InboxOutcome.CONFLICT, row)


def mark_inbox_processed(conn: psycopg.Connection, *, tenant_id: str, event_id: str, processed_at: str) -> None:
    """RECEIVED -> PROCESSED once the event has actually been applied to a
    task/order. A QUARANTINED row is never touched by this (its application
    was refused, not completed), and a second call against an
    already-PROCESSED row is a harmless no-op (its WHERE clause matches zero
    rows), matching the duplicate-webhook replay path."""
    conn.execute(
        """
        UPDATE inbox_event
        SET processing_status = 'PROCESSED', processed_at = %s
        WHERE tenant_id = %s AND id = %s AND processing_status = 'RECEIVED'
        """,
        (processed_at, tenant_id, event_id),
    )


_OUTBOX_COLUMNS = [
    "tenant_id", "id", "aggregate_type", "aggregate_id", "sequence", "event_type",
    "schema_version", "causation_id", "correlation_id", "resource_revision",
    "payload", "occurred_at", "created_at", "published_at", "dispatch_attempts",
]


def append_next_outbox_event(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    event_id: str,
    aggregate_type: str,
    aggregate_id: str,
    event_type: str,
    schema_version: str,
    payload: dict[str, Any],
    occurred_at: str,
    causation_id: str | None = None,
    correlation_id: str | None = None,
    resource_revision: int | None = None,
) -> int:
    """Append an outbox event with the next sequence for (tenant, aggregate)."""
    row = conn.execute(
        """
        INSERT INTO outbox_event
            (tenant_id, id, aggregate_type, aggregate_id, sequence, event_type, schema_version,
             causation_id, correlation_id, resource_revision, payload, occurred_at)
        SELECT %s, %s, %s, %s, COALESCE(MAX(sequence), 0) + 1, %s, %s, %s, %s, %s, %s, %s
        FROM outbox_event
        WHERE tenant_id = %s AND aggregate_type = %s AND aggregate_id = %s
        RETURNING sequence
        """,
        (
            tenant_id, event_id, aggregate_type, aggregate_id, event_type, schema_version,
            causation_id, correlation_id, resource_revision, json.dumps(payload, default=str), occurred_at,
            tenant_id, aggregate_type, aggregate_id,
        ),
    ).fetchone()
    return row[0]


def list_outbox_events(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    aggregate_type: str | None = None,
    aggregate_id: str | None = None,
    unpublished_only: bool = False,
) -> list[dict[str, Any]]:
    clauses = ["tenant_id = %s"]
    params: list[Any] = [tenant_id]
    if aggregate_type is not None:
        clauses.append("aggregate_type = %s")
        params.append(aggregate_type)
    if aggregate_id is not None:
        clauses.append("aggregate_id = %s")
        params.append(aggregate_id)
    if unpublished_only:
        clauses.append("published_at IS NULL")
    rows = conn.execute(
        f"""
        SELECT {", ".join(_OUTBOX_COLUMNS)}
        FROM outbox_event
        WHERE {" AND ".join(clauses)}
        ORDER BY created_at, sequence ASC
        """,
        params,
    ).fetchall()
    return [row_as_dict(_OUTBOX_COLUMNS, row) for row in rows]


def list_inbox_events(
    conn: psycopg.Connection, *, tenant_id: str, producer: str | None = None
) -> list[dict[str, Any]]:
    if producer is not None:
        rows = conn.execute(
            f"""
            SELECT {", ".join(_INBOX_COLUMNS)}
            FROM inbox_event
            WHERE tenant_id = %s AND producer = %s
            ORDER BY received_at, id
            """,
            (tenant_id, producer),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT {", ".join(_INBOX_COLUMNS)}
            FROM inbox_event
            WHERE tenant_id = %s
            ORDER BY received_at, id
            """,
            (tenant_id,),
        ).fetchall()
    return [row_as_dict(_INBOX_COLUMNS, row) for row in rows]
