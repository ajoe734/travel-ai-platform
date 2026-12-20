"""ENG-08 persistence primitives for independent channel publication.

The projection deliberately has one row and one stable business key per
channel. A successful website readback never updates an OTA row.
"""
from __future__ import annotations

import json
import uuid
from typing import Any, TYPE_CHECKING
if TYPE_CHECKING:
    import psycopg
from .rows import row_as_dict

_PUBLICATION_COLUMNS = [
    "tenant_id", "id", "service_version_id", "channel", "connector_account_id", "environment",
    "business_key", "desired_version", "submitted_version", "observed_version", "status",
    "external_reference", "reconciliation_token", "observed_at", "failure_reason", "revision",
    "created_at", "updated_at",
]

DISPATCH_RECOVERY_IN_FLIGHT_REASON = "DISPATCH_RECOVERY_REQUIRED"
RECONCILIATION_IN_FLIGHT_REASON = "RECONCILIATION_IN_FLIGHT"
IN_FLIGHT_RECONCILIATION_REASONS = (
    DISPATCH_RECOVERY_IN_FLIGHT_REASON,
    RECONCILIATION_IN_FLIGHT_REASON,
)
PUBLICATION_EVIDENCE_AGGREGATE_TYPE = "channel_publication"
PUBLICATION_EVIDENCE_EVENT_TYPE = "ChannelPublication.LIVE_VERIFIED"
PUBLICATION_EVIDENCE_SCHEMA_VERSION = "v1"


def _normalize_evidence_refs(
    evidence_refs: tuple[str, ...] | list[str] | None,
    *,
    required: bool,
) -> tuple[str, ...] | None:
    """Validate opaque verification evidence references without stripping them."""
    if evidence_refs is None:
        if required:
            raise ValueError("LIVE_EVIDENCE_REFS_REQUIRED")
        return None
    if not isinstance(evidence_refs, (tuple, list)) or not evidence_refs:
        raise ValueError("INVALID_EVIDENCE_REFS")
    if not all(isinstance(ref, str) and ref.strip() for ref in evidence_refs):
        raise ValueError("INVALID_EVIDENCE_REFS")
    return tuple(evidence_refs)

def create_service_version(conn: Any, *, tenant_id: str, version_id: str, service_id: str,
                           version: int, base_version: int | None, content: dict[str, Any], change_diff: dict[str, Any],
                           content_hash: str, approval_id: str, approved_at: str) -> None:
    conn.execute("""INSERT INTO service_version
      (tenant_id,id,service_id,version,base_version,content,change_diff,content_hash,approval_id,approved_at)
      VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
      (tenant_id, version_id, service_id, version, base_version, json.dumps(content, default=str),
       json.dumps(change_diff, default=str), content_hash, approval_id, approved_at))

def get_service_version(conn: Any, *, tenant_id: str, service_version_id: str) -> dict[str, Any] | None:
    columns = ["tenant_id", "id", "service_id", "version", "base_version", "content", "change_diff", "content_hash", "approval_id", "approved_at"]
    row = conn.execute("SELECT " + ", ".join(columns) + " FROM service_version WHERE tenant_id=%s AND id=%s", (tenant_id, service_version_id)).fetchone()
    return row_as_dict(columns, row) if row else None

def publication_summary(conn: Any, *, tenant_id: str, service_version_id: str) -> dict[str, int]:
    rows = conn.execute("""SELECT status, count(*) FROM channel_publication
        WHERE tenant_id=%s AND service_version_id=%s GROUP BY status""", (tenant_id, service_version_id)).fetchall()
    return {status: count for status, count in rows}

def set_channel_access(conn: Any, *, tenant_id: str, channel: str, connector_account_id: str,
                       environment: str, publication_enabled: bool, reason: str | None) -> None:
    conn.execute("""INSERT INTO channel_publication_access
      (tenant_id,channel,connector_account_id,environment,publication_enabled,reason)
      VALUES (%s,%s,%s,%s,%s,%s)
      ON CONFLICT (tenant_id,channel,connector_account_id,environment) DO UPDATE
      SET publication_enabled=EXCLUDED.publication_enabled, reason=EXCLUDED.reason,
          revision=channel_publication_access.revision+1""",
      (tenant_id,channel,connector_account_id,environment,publication_enabled,reason))

def get_channel_access(conn: Any, *, tenant_id: str, channel: str, connector_account_id: str,
                       environment: str) -> dict[str, Any] | None:
    row=conn.execute("SELECT tenant_id,channel,connector_account_id,environment,publication_enabled,reason,revision,updated_at FROM channel_publication_access WHERE tenant_id=%s AND channel=%s AND connector_account_id=%s AND environment=%s",(tenant_id,channel,connector_account_id,environment)).fetchone()
    return row_as_dict(["tenant_id","channel","connector_account_id","environment","publication_enabled","reason","revision","updated_at"],row) if row else None

def create_publication(conn: Any, *, tenant_id: str, publication_id: str, service_version_id: str,
                       channel: str, connector_account_id: str, environment: str, business_key: str,
                       desired_version: int) -> dict[str, Any]:
    row=conn.execute("""INSERT INTO channel_publication
      (tenant_id,id,service_version_id,channel,connector_account_id,environment,business_key,desired_version,status)
      VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'NOT_STARTED') RETURNING """+", ".join(_PUBLICATION_COLUMNS),
      (tenant_id,publication_id,service_version_id,channel,connector_account_id,environment,business_key,desired_version)).fetchone()
    return row_as_dict(_PUBLICATION_COLUMNS,row)

def get_publication(conn: Any, *, tenant_id: str, publication_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT " + ", ".join(_PUBLICATION_COLUMNS) + """,
        EXISTS (SELECT FROM service_version v WHERE v.tenant_id=p.tenant_id
                AND v.id=p.service_version_id AND v.content ? 'channel_changes')
        FROM channel_publication p WHERE tenant_id=%s AND id=%s""", (tenant_id, publication_id)).fetchone()
    if not row:
        return None
    result = row_as_dict(_PUBLICATION_COLUMNS, row)
    if row[-1]:
        result["conditional"] = True
    return result

def get_publication_service_version(conn: Any, *, tenant_id: str, publication_id: str) -> dict[str, Any] | None:
    """Read the immutable version and its approval alongside a publication.

    Dispatch-time authorization must be re-evaluated from persisted state,
    rather than trusting an intent which may have waited in an outbox.
    """
    columns = _PUBLICATION_COLUMNS + ["service_id", "base_version", "approval_id", "content", "content_hash"]
    row = conn.execute("""SELECT p.tenant_id, p.id, p.service_version_id, p.channel,
      p.connector_account_id, p.environment, p.business_key, p.desired_version,
      p.submitted_version, p.observed_version, p.status, p.external_reference,
      p.reconciliation_token, p.observed_at, p.failure_reason, p.revision,
      p.created_at, p.updated_at, sv.service_id, sv.base_version, sv.approval_id, sv.content, sv.content_hash
      FROM channel_publication p
      JOIN service_version sv ON (sv.tenant_id=p.tenant_id AND sv.id=p.service_version_id
                                  AND sv.version=p.desired_version)
      WHERE p.tenant_id=%s AND p.id=%s""", (tenant_id, publication_id)).fetchone()
    return row_as_dict(columns, row) if row else None

def observe_publication(conn: Any, *, tenant_id: str, publication_id: str, expected_revision: int,
                        status: str, submitted_version: int | None = None, observed_version: int | None = None,
                        external_reference: str | None = None, reconciliation_token: str | None = None,
                        observed_at: str | None = None, failure_reason: str | None = None,
                        evidence_refs: tuple[str, ...] | list[str] | None = None) -> dict[str, Any] | None:
    normalized_refs = _normalize_evidence_refs(evidence_refs, required=(status == "LIVE"))
    row = conn.execute("""UPDATE channel_publication SET status=%s,
      submitted_version=COALESCE(%s,submitted_version), observed_version=COALESCE(%s,observed_version),
      external_reference=COALESCE(%s,external_reference),
      reconciliation_token=COALESCE(NULLIF(%s, ''), reconciliation_token, %s),
      observed_at=COALESCE(%s,observed_at),
      failure_reason=CASE
        WHEN %s IN ('LIVE','PENDING') THEN NULL
        ELSE COALESCE(
          %s,
          CASE
            WHEN failure_reason IN ('DISPATCH_RECOVERY_REQUIRED','RECONCILIATION_IN_FLIGHT') THEN NULL
            ELSE failure_reason
          END
        )
      END,
      revision=revision+1
      WHERE tenant_id=%s AND id=%s AND revision=%s
        AND status NOT IN ('LIVE','BLOCKED','FAILED')
      RETURNING """ + ", ".join(_PUBLICATION_COLUMNS),
      (status, submitted_version, observed_version, external_reference, reconciliation_token,
       reconciliation_token, observed_at, status, failure_reason,
       tenant_id, publication_id, expected_revision)).fetchone()
    if not row:
        return None
    updated = row_as_dict(_PUBLICATION_COLUMNS, row)
    if normalized_refs is not None:
        observed_at_val = updated.get("observed_at") or observed_at
        if observed_at_val is None:
            raise ValueError("PUBLICATION_EVIDENCE_OBSERVED_AT_REQUIRED")
        observed_at_iso = (
            observed_at_val.isoformat()
            if hasattr(observed_at_val, "isoformat")
            else str(observed_at_val)
        )
        event_type = (
            PUBLICATION_EVIDENCE_EVENT_TYPE
            if updated["status"] == "LIVE"
            else f"ChannelPublication.{updated['status']}"
        )
        payload = {
            "tenant_id": updated["tenant_id"],
            "publication_id": updated["id"],
            "service_version_id": updated["service_version_id"],
            "business_key": updated["business_key"],
            "channel": updated["channel"],
            "connector_account_id": updated["connector_account_id"],
            "environment": updated["environment"],
            "desired_version": updated["desired_version"],
            "observed_version": updated["observed_version"],
            "source_revision": (
                str(updated["observed_version"])
                if updated["observed_version"] is not None
                else None
            ),
            "status": updated["status"],
            "external_reference": updated["external_reference"],
            "observed_at": observed_at_iso,
            "publication_revision": updated["revision"],
            "evidence_refs": list(normalized_refs),
        }
        conn.execute(
            """INSERT INTO outbox_event
               (tenant_id, id, aggregate_type, aggregate_id, sequence, event_type,
                schema_version, causation_id, correlation_id, resource_revision, payload, occurred_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                updated["tenant_id"],
                str(uuid.uuid4()),
                PUBLICATION_EVIDENCE_AGGREGATE_TYPE,
                updated["id"],
                updated["revision"],
                event_type,
                PUBLICATION_EVIDENCE_SCHEMA_VERSION,
                None,
                updated["service_version_id"],
                updated["revision"],
                json.dumps(payload, default=str),
                observed_at_iso,
            ),
        )
        updated["evidence_refs"] = normalized_refs
    return updated


def list_publication_evidence(
    conn: Any,
    *,
    tenant_id: str,
    publication_id: str,
) -> list[dict[str, Any]]:
    """Return immutable LIVE verification evidence records linked to one publication."""
    columns = [
        "tenant_id", "id", "aggregate_id", "sequence", "event_type",
        "schema_version", "correlation_id", "resource_revision", "payload",
        "occurred_at", "created_at",
    ]
    rows = conn.execute(
        """SELECT tenant_id, id, aggregate_id, sequence, event_type,
                  schema_version, correlation_id, resource_revision, payload,
                  occurred_at, created_at
           FROM outbox_event
           WHERE tenant_id=%s
             AND aggregate_type=%s
             AND aggregate_id=%s
             AND event_type=%s
           ORDER BY sequence ASC, id ASC""",
        (
            tenant_id,
            PUBLICATION_EVIDENCE_AGGREGATE_TYPE,
            publication_id,
            PUBLICATION_EVIDENCE_EVENT_TYPE,
        ),
    ).fetchall()
    records: list[dict[str, Any]] = []
    for raw in rows:
        item = row_as_dict(columns, raw)
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        refs = payload.get("evidence_refs")
        normalized_refs = tuple(refs) if isinstance(refs, (list, tuple)) else ()
        records.append({
            "event_id": item["id"],
            "tenant_id": item["tenant_id"],
            "publication_id": item["aggregate_id"],
            "service_version_id": item["correlation_id"],
            "business_key": payload.get("business_key"),
            "channel": payload.get("channel"),
            "connector_account_id": payload.get("connector_account_id"),
            "environment": payload.get("environment"),
            "desired_version": payload.get("desired_version"),
            "observed_version": payload.get("observed_version"),
            "source_revision": payload.get("source_revision"),
            "status": payload.get("status"),
            "external_reference": payload.get("external_reference"),
            "publication_revision": (
                item["resource_revision"]
                if item["resource_revision"] is not None
                else item["sequence"]
            ),
            "evidence_refs": normalized_refs,
            "observed_at": item["occurred_at"],
            "event_type": item["event_type"],
            "schema_version": item["schema_version"],
            "created_at": item["created_at"],
        })
    return records

def claim_publication_dispatch(conn: Any, *, tenant_id: str, publication_id: str,
                               expected_revision: int) -> dict[str, Any] | None:
    """Atomically reserve a NOT_STARTED row before connector I/O.

    ``DISPATCHING`` is deliberately a durable local state: after commit, one
    worker owns the business key and any crash after an external write is
    reconciled, never blindly re-sent.
    """
    row = conn.execute("""UPDATE channel_publication SET status='DISPATCHING',
      revision=revision+1 WHERE tenant_id=%s AND id=%s AND revision=%s AND status='NOT_STARTED'
      RETURNING """ + ", ".join(_PUBLICATION_COLUMNS),
      (tenant_id, publication_id, expected_revision)).fetchone()
    return row_as_dict(_PUBLICATION_COLUMNS, row) if row else None

def claim_publication_reconciliation(
    conn: Any,
    *,
    tenant_id: str,
    publication_id: str,
    expected_revision: int,
    dispatch_stale_before: str | None = None,
) -> dict[str, Any] | None:
    """CAS-reserve one PENDING/UNKNOWN row, or transition an expired DISPATCHING row to UNKNOWN.

    When ``dispatch_stale_before`` is provided, it must be strictly earlier
    than PostgreSQL's transaction timestamp ``now()`` (the same value written
    by ``set_updated_at()`` in migration 0001), guaranteeing that every newly
    claimed row commits with ``updated_at > dispatch_stale_before`` and cannot
    be preempted by reusing the same cutoff.
    """
    if dispatch_stale_before is None:
        row = conn.execute("""UPDATE channel_publication
          SET failure_reason='RECONCILIATION_IN_FLIGHT',
              revision=revision+1
          WHERE tenant_id=%s AND id=%s AND revision=%s
            AND status IN ('PENDING','UNKNOWN')
            AND COALESCE(failure_reason, '') NOT IN ('DISPATCH_RECOVERY_REQUIRED','RECONCILIATION_IN_FLIGHT')
          RETURNING """ + ", ".join(_PUBLICATION_COLUMNS),
          (tenant_id, publication_id, expected_revision)).fetchone()
    else:
        row = conn.execute("""UPDATE channel_publication
          SET status=CASE WHEN status='DISPATCHING' THEN 'UNKNOWN' ELSE status END,
              submitted_version=CASE WHEN status='DISPATCHING' THEN COALESCE(submitted_version, desired_version) ELSE submitted_version END,
              reconciliation_token=CASE WHEN status='DISPATCHING' THEN COALESCE(reconciliation_token, '') ELSE reconciliation_token END,
              failure_reason=CASE
                WHEN status='DISPATCHING' THEN 'DISPATCH_RECOVERY_REQUIRED'
                WHEN failure_reason='DISPATCH_RECOVERY_REQUIRED' THEN 'DISPATCH_RECOVERY_REQUIRED'
                ELSE 'RECONCILIATION_IN_FLIGHT'
              END,
              revision=revision+1
          WHERE tenant_id=%s AND id=%s AND revision=%s
            AND %s::timestamptz < now()
            AND updated_at <= %s::timestamptz
            AND status IN ('DISPATCHING','PENDING','UNKNOWN')
          RETURNING """ + ", ".join(_PUBLICATION_COLUMNS),
          (tenant_id, publication_id, expected_revision,
           dispatch_stale_before, dispatch_stale_before)).fetchone()
    return row_as_dict(_PUBLICATION_COLUMNS, row) if row else None

def has_newer_live_publication(conn: Any, *, tenant_id: str, publication_id: str) -> bool:
    """Whether this target already has a later live service revision."""
    row = conn.execute("""SELECT 1 FROM channel_publication current_p
      JOIN service_version current_sv
        ON (current_sv.tenant_id=current_p.tenant_id AND current_sv.id=current_p.service_version_id)
      JOIN service_version later_sv
        ON (later_sv.tenant_id=current_sv.tenant_id AND later_sv.service_id=current_sv.service_id
            AND later_sv.version > current_sv.version)
      JOIN channel_publication later_p
        ON (later_p.tenant_id=later_sv.tenant_id AND later_p.service_version_id=later_sv.id
            AND later_p.channel=current_p.channel
            AND later_p.connector_account_id=current_p.connector_account_id
            AND later_p.environment=current_p.environment AND later_p.status='LIVE')
      WHERE current_p.tenant_id=%s AND current_p.id=%s LIMIT 1""",
      (tenant_id, publication_id)).fetchone()
    return row is not None

def retry_failed_publication(conn: Any, *, tenant_id: str, publication_id: str, expected_revision: int) -> dict[str, Any] | None:
    """Only a FAILED channel is reopened; LIVE/PENDING/UNKNOWN channels are never re-dispatched."""
    row = conn.execute("""UPDATE channel_publication
       SET status='NOT_STARTED', failure_reason=NULL, reconciliation_token=NULL, revision=revision+1
       WHERE tenant_id=%s AND id=%s AND revision=%s AND status='FAILED'
       RETURNING """ + ", ".join(_PUBLICATION_COLUMNS),
       (tenant_id, publication_id, expected_revision)).fetchone()
    return row_as_dict(_PUBLICATION_COLUMNS, row) if row else None


def channel_source(conn, tenant, row, plan):
    """原系統版本必須來自該渠道已引用的 SYSTEM 來源。"""
    fields = row["content"]["publication_sources"]["channels"][row["channel"]]
    refs = [pair for pairs in fields.values() for pair in pairs]
    records = conn.execute("""
        SELECT DISTINCT v.id::text, v.revision FROM source_version v
        JOIN source_account a ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
        JOIN tenant t ON t.id=v.tenant_id
        JOIN context_fact f ON (f.tenant_id,f.source_id,f.revision)=(v.tenant_id,v.id,v.revision)
        WHERE v.tenant_id=%s AND a.id::text=%s AND a.channel=%s AND v.external_ref=%s
          AND v.source_revision=%s AND f.kind='SYSTEM'
          AND CASE WHEN t.environment='TEST' THEN 'MOCK' ELSE t.environment END=%s
        """, (tenant, plan["account"], plan["channel"], plan["external_ref"],
              plan["if_match"], plan["environment"])).fetchall()
    selected = [pair for pair in records if list(pair) in refs]
    if len(selected) != 1:
        raise ValueError("CHANNEL_SOURCE_MISMATCH")
    return selected[0]


def schedule_row(conn, tenant, task_id):
    row = conn.execute("""SELECT state,due_at,clock_timestamp() FROM operation_schedule
        WHERE tenant_id=%s AND task_id=%s FOR UPDATE""", (tenant, task_id)).fetchone()
    if not row:
        raise ValueError("SCHEDULE_NOT_FOUND")
    return row


def advance_schedule(conn, tenant, task_id, state, due):
    conn.execute("""UPDATE operation_schedule SET state=%s,due_at=%s
        WHERE tenant_id=%s AND task_id=%s""", (state, due, tenant, task_id))


def last_channel_event(conn, tenant, work, task, kind):
    row = conn.execute("""SELECT payload FROM work_event WHERE tenant_id=%s AND work_id=%s
        AND correlation_id=%s AND event_type=%s ORDER BY sequence DESC LIMIT 1""",
        (tenant, work, task, kind)).fetchone()
    return row[0] if row else {}


def reopen_restricted(conn, tenant, row):
    """呼叫端已重驗批准、版本、帳號及能力。唯讀人工分項不可自動改走寫入。"""
    return conn.execute("""UPDATE channel_publication SET status='NOT_STARTED',
        failure_reason=NULL, revision=revision+1 WHERE tenant_id=%s AND id=%s AND revision=%s
        AND status='BLOCKED' AND (submitted_version IS NULL OR (
            submitted_version=desired_version AND observed_version IS NULL AND reconciliation_token IS NULL
            AND EXISTS (SELECT 1 FROM execution_task t
                WHERE t.tenant_id=channel_publication.tenant_id AND t.operation='publication.update'
                  AND t.business_key=channel_publication.business_key AND t.status='READY'
                  AND t.request_snapshot->>'publication_id'=channel_publication.id::text)))
        AND failure_reason NOT LIKE 'CAPABILITY_UNAVAILABLE:UNSUPPORTED:%%'
        RETURNING revision""", (tenant, row["id"], row["revision"])).fetchone()


def due_channels(conn, tenant, work):
    return [str(r[0]) for r in conn.execute("""SELECT t.id FROM execution_task t
        JOIN operation_schedule s ON (t.tenant_id,t.id)=(s.tenant_id,s.task_id)
        WHERE t.tenant_id=%s AND t.work_id=%s AND t.operation IN ('publication.update','publication.read')
          AND t.request_snapshot ? 'publication_id' AND s.state <> 'CANCELLED' AND s.due_at<=clock_timestamp()
        ORDER BY CASE s.state WHEN 'UNKNOWN' THEN 0 WHEN 'SENT' THEN 1 WHEN 'PENDING' THEN 2 ELSE 3 END,
            s.due_at,t.id""", (tenant, work)).fetchall()]
