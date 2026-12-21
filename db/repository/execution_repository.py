"""Repository for ExecutionTask/ExecutionAttempt (specs/domain/execution-task.schema.json,
specs/domain/execution-attempt.schema.json).

create_execution_task implements SD work-execution-contract.md §6.1's two-tier
dedupe for the *business* key: same (tenant_id, operation, business_key) with
the same request_hash returns the existing task (idempotent replay); a
different request_hash is rejected with IDEMPOTENCY_CONFLICT rather than
silently overwriting what a different client retry believed it was creating
(backlog ENG-02 acceptance: "operation key 相同但 payload 不同會拒絕").
"""
from __future__ import annotations

import json
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    import psycopg

from .errors import IdempotencyConflict, VersionConflict
from .rows import row_as_dict

_COLUMNS = [
    "tenant_id", "id", "work_id", "kind", "parent_task_id", "operation", "business_key",
    "request_hash", "request_snapshot", "status", "revision", "owner_revision",
    "postcondition_version", "postcondition", "authorization_use_id", "manifest_item_id",
    "deadline", "next_run_at", "created_at", "updated_at",
]

_LEASE_COLUMNS = _COLUMNS + ["lease_holder", "lease_fence_token", "lease_until"]


def create_execution_task(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    task_id: str,
    work_id: str,
    kind: str,
    operation: str,
    business_key: str,
    request_hash: str,
    request_snapshot: dict[str, Any],
    postcondition_version: str,
    postcondition: dict[str, Any],
    parent_task_id: str | None = None,
    deadline: str | None = None,
    owner_revision: int = 0,
    status: str = "NEW",
    next_run_at: str | None = None,
) -> dict[str, Any]:
    allowed_initial = ("NEW", "VALIDATING", "READY", "EXECUTING") if kind == "GROUP" else ("NEW", "VALIDATING", "READY")
    if status not in allowed_initial:
        raise ValueError(f"invalid initial status {status!r} for kind={kind!r}")
    existing = conn.execute(
        """
        SELECT tenant_id, id, work_id, kind, parent_task_id, operation, business_key,
               request_hash, request_snapshot, status, revision, owner_revision,
               postcondition_version, postcondition, authorization_use_id, manifest_item_id,
               deadline, next_run_at, created_at, updated_at
        FROM execution_task
        WHERE tenant_id = %s AND operation = %s AND business_key = %s
        FOR UPDATE
        """,
        (tenant_id, operation, business_key),
    ).fetchone()
    if existing is not None:
        row = row_as_dict(_COLUMNS, existing)
        if row["request_hash"] != request_hash:
            raise IdempotencyConflict(
                f"business_key {business_key!r} already bound to a different request_hash"
            )
        return row

    row = conn.execute(
        """
        INSERT INTO execution_task
            (tenant_id, id, work_id, kind, parent_task_id, operation, business_key,
             request_hash, request_snapshot, status, revision, owner_revision,
             postcondition_version, postcondition, deadline, next_run_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s, %s, %s, %s, %s)
        RETURNING tenant_id, id, work_id, kind, parent_task_id, operation, business_key,
                  request_hash, request_snapshot, status, revision, owner_revision,
                  postcondition_version, postcondition, authorization_use_id, manifest_item_id,
                  deadline, next_run_at, created_at, updated_at
        """,
        (
            tenant_id, task_id, work_id, kind, parent_task_id, operation, business_key,
            # A snapshot may carry identifiers read back by psycopg as
            # uuid.UUID (for example notification order_id/work_id).  JSONB
            # persists the canonical wire representation, never driver
            # objects.
            request_hash, json.dumps(request_snapshot, default=str), status, owner_revision,
            postcondition_version, json.dumps(postcondition, default=str),
            deadline, next_run_at,
        ),
    ).fetchone()
    return row_as_dict(_COLUMNS, row)


def next_attempt_no(conn: psycopg.Connection, *, tenant_id: str, task_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM execution_attempt WHERE tenant_id = %s AND task_id = %s",
        (tenant_id, task_id),
    ).fetchone()
    return row[0]


def record_attempt(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    attempt_id: str,
    task_id: str,
    attempt_no: int,
    attempt_kind: str,
    fence_token: int,
    request_hash: str,
    started_at: str,
    request_ref: str | None = None,
) -> None:
    """Append one ExecutionAttempt. A retry increments attempt_no; it never
    allocates a new ExecutionTask (ADR 0001)."""
    conn.execute(
        """
        INSERT INTO execution_attempt
            (tenant_id, id, task_id, attempt_no, attempt_kind, fence_token, request_hash, request_ref, started_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (tenant_id, attempt_id, task_id, attempt_no, attempt_kind, fence_token, request_hash, request_ref, started_at),
    )


def get_execution_task(conn: psycopg.Connection, *, tenant_id: str, task_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        f"""
        SELECT {", ".join(_LEASE_COLUMNS)}
        FROM execution_task
        WHERE tenant_id = %s AND id = %s
        """,
        (tenant_id, task_id),
    ).fetchone()
    if row is None:
        return None
    return row_as_dict(_LEASE_COLUMNS, row)


def get_execution_task_by_business_key(
    conn: psycopg.Connection, *, tenant_id: str, operation: str, business_key: str
) -> dict[str, Any] | None:
    row = conn.execute(
        f"""
        SELECT {", ".join(_LEASE_COLUMNS)}
        FROM execution_task
        WHERE tenant_id = %s AND operation = %s AND business_key = %s
        """,
        (tenant_id, operation, business_key),
    ).fetchone()
    if row is None:
        return None
    return row_as_dict(_LEASE_COLUMNS, row)


def list_tasks_for_work(conn: psycopg.Connection, *, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        SELECT {", ".join(_LEASE_COLUMNS)}
        FROM execution_task
        WHERE tenant_id = %s AND work_id = %s
        ORDER BY created_at
        """,
        (tenant_id, work_id),
    ).fetchall()
    return [row_as_dict(_LEASE_COLUMNS, row) for row in rows]


def list_tasks_due_for_reconciliation(
    conn: psycopg.Connection, *, tenant_id: str, now: str
) -> list[dict[str, Any]]:
    """Tasks a scheduler should tick: WAITING/UNKNOWN whose next_run_at has
    arrived (or was never set) and whose lease is free (SD §5 reconciliation
    algorithm step 2 "取得該 task 的 reconciliation lease/fence")."""
    rows = conn.execute(
        f"""
        SELECT {", ".join(_LEASE_COLUMNS)}
        FROM execution_task
        WHERE tenant_id = %s
          AND (status IN ('WAITING', 'UNKNOWN')
               OR (status = 'EXECUTING' AND (lease_until IS NULL OR lease_until <= %s)))
          AND (next_run_at IS NULL OR next_run_at <= %s)
          AND (lease_until IS NULL OR lease_until <= %s)
        ORDER BY created_at
        """,
        (tenant_id, now, now, now),
    ).fetchall()
    return [row_as_dict(_LEASE_COLUMNS, row) for row in rows]


def list_tasks_overdue_for_escalation(
    conn: psycopg.Connection, *, tenant_id: str, now: str
) -> list[dict[str, Any]]:
    """Tasks past their deadline while still WAITING/UNKNOWN (SD §5 step 6:
    "deadline 超過建立 Escalation、保留核對責任；不自動變 FAILED")."""
    rows = conn.execute(
        f"""
        SELECT {", ".join(_LEASE_COLUMNS)}
        FROM execution_task
        WHERE tenant_id = %s
          AND (status IN ('WAITING', 'UNKNOWN')
               OR (status = 'EXECUTING' AND (lease_until IS NULL OR lease_until <= %s)))
          AND deadline IS NOT NULL AND deadline <= %s
        ORDER BY created_at
        """,
        (tenant_id, now, now),
    ).fetchall()
    return [row_as_dict(_LEASE_COLUMNS, row) for row in rows]


def acquire_lease(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    task_id: str,
    holder: str,
    now: str,
    lease_until: str,
    allowed_statuses: tuple[str, ...],
) -> dict[str, Any] | None:
    """Atomically claim the task's lease and bump its fence (SD §6.3: "每次
    取租約原子增加 fence_token"). Returns None -- without raising -- when the
    lease is currently held by someone else and has not expired yet (lost the
    race / contention), so a scheduler can simply skip this task this tick
    rather than treat contention as an error.

    ``now``/``lease_until`` are caller-supplied ISO timestamps (not the DB's
    wall clock), matching this codebase's convention of passing explicit
    times through business logic so tests stay deterministic.
    """
    row = conn.execute(
        f"""
        UPDATE execution_task
        SET lease_holder = %s,
            lease_fence_token = COALESCE(lease_fence_token, 0) + 1,
            lease_until = %s
        WHERE tenant_id = %s AND id = %s
          AND status = ANY(%s)
          AND (lease_until IS NULL OR lease_until <= %s)
        RETURNING {", ".join(_LEASE_COLUMNS)}
        """,
        (holder, lease_until, tenant_id, task_id, list(allowed_statuses), now),
    ).fetchone()
    if row is None:
        return None
    return row_as_dict(_LEASE_COLUMNS, row)


def claim_new_task_for_dispatch(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    task_id: str,
    holder: str,
    now: str,
    lease_until: str,
) -> dict[str, Any] | None:
    """Atomically turn a still-NEW task into EXECUTING and obtain its fence.

    This is deliberately one conditional write: cancellation and dispatch
    race on the same ``status='NEW'`` predicate, so a cancelled task cannot
    acquire a lease or receive a durable DISPATCH attempt afterwards.
    """
    row = conn.execute(
        f"""
        UPDATE execution_task
        SET status = 'EXECUTING', revision = revision + 1,
            lease_holder = %s,
            lease_fence_token = COALESCE(lease_fence_token, 0) + 1,
            lease_until = %s
        WHERE tenant_id = %s AND id = %s AND status = 'NEW'
          AND (lease_until IS NULL OR lease_until <= %s)
        RETURNING {", ".join(_LEASE_COLUMNS)}
        """,
        (holder, lease_until, tenant_id, task_id, now),
    ).fetchone()
    return row_as_dict(_LEASE_COLUMNS, row) if row is not None else None


def release_lease(conn: psycopg.Connection, *, tenant_id: str, task_id: str, fence_token: int) -> None:
    """Release a lease this holder still owns. A no-op (zero rows) if the
    fence has already moved on -- an expired holder releasing late must never
    clear a newer holder's lease out from under it."""
    conn.execute(
        """
        UPDATE execution_task
        SET lease_holder = NULL, lease_until = NULL
        WHERE tenant_id = %s AND id = %s AND lease_fence_token = %s
        """,
        (tenant_id, task_id, fence_token),
    )


_STATUS_COLUMNS = _COLUMNS


def update_task_status(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    task_id: str,
    expected_revision: int,
    new_status: str,
    fence_token: int | None = None,
    next_run_at: str | None = None,
    deadline: str | None = None,
) -> dict[str, Any]:
    """Transition ExecutionTask.status, guarded by optimistic revision and
    (when supplied) the lease fence a dispatch/reconcile attempt was made
    under -- a worker whose lease has since been superseded must not be able
    to write a status change (SD §6.3: "過期 worker 不得建立新外部動作").

    ``deadline`` only *sets* a deadline the first time (COALESCE keeps any
    existing value when omitted); ``next_run_at`` is always overwritten
    (NULL clears a schedule, e.g. once a task reaches a terminal state).
    """
    row = conn.execute(
        f"""
        UPDATE execution_task
        SET status = %s, revision = revision + 1,
            next_run_at = %s, deadline = COALESCE(%s, deadline)
        WHERE tenant_id = %s AND id = %s AND revision = %s
          AND (%s::bigint IS NULL OR lease_fence_token = %s)
        RETURNING {", ".join(_STATUS_COLUMNS)}
        """,
        (
            new_status, next_run_at, deadline,
            tenant_id, task_id, expected_revision,
            fence_token, fence_token,
        ),
    ).fetchone()
    if row is None:
        raise VersionConflict(
            f"execution_task {task_id!r} is not at revision {expected_revision} "
            f"under fence {fence_token!r} (stale lease, concurrent update, or wrong revision)"
        )
    return row_as_dict(_STATUS_COLUMNS, row)


def append_observation(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    attempt_id: str,
    sequence: int,
    observed_at: str,
    transport_result: str,
    outcome: str,
    external_ref: str | None = None,
    evidence_ref: str | None = None,
) -> None:
    """Append one observation. A timeout followed by a late result is two
    rows, never an overwrite of the first (SD §2)."""
    conn.execute(
        """
        INSERT INTO execution_attempt_observation
            (tenant_id, attempt_id, sequence, observed_at, transport_result, external_ref, evidence_ref, outcome)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (tenant_id, attempt_id, sequence, observed_at, transport_result, external_ref, evidence_ref, outcome),
    )


def cancel_unsent_task(
    conn: psycopg.Connection, *, tenant_id: str, task_id: str,
) -> dict[str, Any] | None:
    """停止：只取消尚未送出的任務，單一條件式寫入與派送競爭同一列。

    `status` 已離開 NEW/VALIDATING/READY（含 EXECUTING）或持有租約時回傳 None；
    呼叫端不得因此重送或改標失敗，只能改走查核。
    """
    row = conn.execute(
        f"""
        UPDATE execution_task
        SET status = 'CANCELLED', revision = revision + 1, next_run_at = NULL
        WHERE tenant_id = %s AND id = %s
          AND status IN ('NEW', 'VALIDATING', 'READY')
          AND lease_holder IS NULL
        RETURNING {", ".join(_LEASE_COLUMNS)}
        """,
        (tenant_id, task_id),
    ).fetchone()
    return row_as_dict(_LEASE_COLUMNS, row) if row is not None else None


def claim_unsent_task_for_dispatch(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    task_id: str,
    holder: str,
    now: str,
    lease_until: str,
    expected_owner_revision: int | None = None,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """Atomically transition a still-unsent ACTION task (NEW/VALIDATING/READY)
    to EXECUTING and acquire a monotonic lease fence token.

    Enforces ``next_run_at <= effective_as_of`` and, when an ``operation_schedule``
    row exists, requires ``state = 'SCHEDULED'``, ``due_at <= effective_as_of``,
    and the bound ``source_version`` to still be the latest confirmed ACTIVE
    version in the same SQL statement.
    """
    effective_as_of = as_of or now
    row = conn.execute(
        f"""
        UPDATE execution_task
        SET status = 'EXECUTING', revision = revision + 1,
            lease_holder = %s,
            lease_fence_token = COALESCE(lease_fence_token, 0) + 1,
            lease_until = %s
        WHERE tenant_id = %s AND id = %s
          AND status IN ('NEW', 'VALIDATING', 'READY')
          AND (lease_until IS NULL OR lease_until <= %s)
          AND (%s::int IS NULL OR owner_revision = %s)
          AND (next_run_at IS NULL OR next_run_at <= %s)
          AND NOT EXISTS (
              SELECT 1
              FROM operation_schedule s
              JOIN source_version v
                ON (s.tenant_id, s.source_version_id, s.source_version_revision)
                 = (v.tenant_id, v.id, v.revision)
              WHERE s.tenant_id = execution_task.tenant_id
                AND s.task_id = execution_task.id
                AND (
                    s.state <> 'SCHEDULED'
                    OR s.due_at > %s
                    OR v.usage <> 'ACTIVE'
                    OR NOT v.confirmed
                    OR (v.valid_until IS NOT NULL AND v.valid_until <= %s)
                    OR v.observed_at > %s
                    OR EXISTS (
                        SELECT 1 FROM source_version n
                        WHERE n.tenant_id = v.tenant_id
                          AND n.id = v.id
                          AND n.revision > v.revision
                    )
                )
          )
        RETURNING {", ".join(_LEASE_COLUMNS)}
        """,
        (
            holder, lease_until, tenant_id, task_id, now,
            expected_owner_revision, expected_owner_revision,
            effective_as_of,
            effective_as_of, effective_as_of, effective_as_of,
        ),
    ).fetchone()
    return row_as_dict(_LEASE_COLUMNS, row) if row is not None else None


def list_dispatchable_tasks(
    conn: psycopg.Connection, *, tenant_id: str, now: str, work_id: str | None = None
) -> list[dict[str, Any]]:
    if work_id is not None:
        rows = conn.execute(
            f"""
            SELECT {", ".join(_LEASE_COLUMNS)}
            FROM execution_task
            WHERE tenant_id = %s AND work_id = %s AND kind = 'ACTION'
              AND status IN ('NEW', 'VALIDATING', 'READY')
              AND (next_run_at IS NULL OR next_run_at <= %s)
              AND (lease_until IS NULL OR lease_until <= %s)
            ORDER BY created_at, id
            """,
            (tenant_id, work_id, now, now),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT {", ".join(_LEASE_COLUMNS)}
            FROM execution_task
            WHERE tenant_id = %s AND kind = 'ACTION'
              AND status IN ('NEW', 'VALIDATING', 'READY')
              AND (next_run_at IS NULL OR next_run_at <= %s)
              AND (lease_until IS NULL OR lease_until <= %s)
            ORDER BY created_at, id
            """,
            (tenant_id, now, now),
        ).fetchall()
    return [row_as_dict(_LEASE_COLUMNS, row) for row in rows]


_ATTEMPT_COLUMNS = [
    "tenant_id", "id", "task_id", "attempt_no", "attempt_kind",
    "fence_token", "request_hash", "request_ref", "started_at", "created_at",
]

_OBSERVATION_COLUMNS = [
    "tenant_id", "attempt_id", "sequence", "observed_at", "transport_result",
    "external_ref", "evidence_ref", "outcome", "created_at",
]


def list_attempts_for_task(
    conn: psycopg.Connection, *, tenant_id: str, task_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        SELECT {", ".join(_ATTEMPT_COLUMNS)}
        FROM execution_attempt
        WHERE tenant_id = %s AND task_id = %s
        ORDER BY attempt_no ASC
        """,
        (tenant_id, task_id),
    ).fetchall()
    return [row_as_dict(_ATTEMPT_COLUMNS, row) for row in rows]


def list_observations_for_attempt(
    conn: psycopg.Connection, *, tenant_id: str, attempt_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        SELECT {", ".join(_OBSERVATION_COLUMNS)}
        FROM execution_attempt_observation
        WHERE tenant_id = %s AND attempt_id = %s
        ORDER BY sequence ASC
        """,
        (tenant_id, attempt_id),
    ).fetchall()
    return [row_as_dict(_OBSERVATION_COLUMNS, row) for row in rows]


def get_last_applied_event_sequence(
    conn: psycopg.Connection, *, tenant_id: str, work_id: str, task_id: str
) -> int | None:
    row = conn.execute(
        """
        SELECT MAX((payload->>'source_sequence')::bigint)
        FROM work_event
        WHERE tenant_id = %s AND work_id = %s
          AND event_type = 'execution.inbound_event_applied'
          AND payload->>'task_id' = %s
          AND payload ? 'source_sequence'
          AND payload->>'source_sequence' IS NOT NULL
        """,
        (tenant_id, work_id, task_id),
    ).fetchone()
    return row[0] if row is not None else None


def list_trusted_external_refs_for_work(
    conn: psycopg.Connection, *, tenant_id: str, work_id: str
) -> dict[str, list[str]]:
    """Return persisted external_refs from trusted DISPATCH/RECONCILE observations per task.

    Excludes ``VERIFY`` attempts (inbound events), any attempt linked to
    ``execution.verification_incomplete``, and unverified ``RECONCILE`` PENDING
    observations without a matching ``execution.waiting_external`` event so rejected
    or untrusted clues can never establish a task's correlation anchor.
    """
    rows = conn.execute(
        """
        SELECT a.task_id::text, o.external_ref
        FROM execution_task t
        JOIN execution_attempt a
          ON a.tenant_id = t.tenant_id AND a.task_id = t.id
        JOIN execution_attempt_observation o
          ON o.tenant_id = a.tenant_id AND o.attempt_id = a.id
        WHERE t.tenant_id = %s AND t.work_id = %s
          AND o.external_ref IS NOT NULL
          AND NOT EXISTS (
              SELECT 1
              FROM work_event we
              WHERE we.tenant_id = t.tenant_id
                AND we.work_id = t.work_id
                AND we.event_type = 'execution.verification_incomplete'
                AND we.payload->>'attempt_id' = a.id::text
          )
          AND (
              (
                  a.attempt_kind = 'DISPATCH'
                  AND (o.outcome = 'PENDING' OR (o.outcome = 'SUCCEEDED' AND o.evidence_ref IS NOT NULL))
              )
              OR (
                  a.attempt_kind = 'RECONCILE'
                  AND (
                      (o.outcome = 'SUCCEEDED' AND o.evidence_ref IS NOT NULL)
                      OR (
                          o.outcome = 'PENDING'
                          AND EXISTS (
                              SELECT 1
                              FROM work_event we
                              WHERE we.tenant_id = t.tenant_id
                                AND we.work_id = t.work_id
                                AND we.event_type = 'execution.waiting_external'
                                AND we.payload->>'attempt_id' = a.id::text
                          )
                      )
                  )
              )
          )
        ORDER BY a.attempt_no ASC, o.sequence ASC
        """,
        (tenant_id, work_id),
    ).fetchall()
    out: dict[str, list[str]] = {}
    for task_id, ext_ref in rows:
        if ext_ref:
            out.setdefault(str(task_id), []).append(str(ext_ref))
    return out


def assert_thread_revision(conn, *, tenant_id, thread_id, revision):
    """在持有主線鎖時核對完整版本，包含沒有文字投影的事件。"""
    if conn.execute("""SELECT coalesce(max(sequence),0) FROM conversation_event
                       WHERE tenant_id=%s AND thread_id=%s""",
                    (tenant_id, thread_id)).fetchone() != (revision,):
        raise ValueError("stale thread revision")


def tool_receipt_history(conn, *, tenant_id, thread_id, case_id, work_id, revision, operation):
    """呼叫端已鎖定主線。保留缺少 outbox 的事件，避免退回舊狀態。"""
    assert_thread_revision(conn, tenant_id=tenant_id, thread_id=thread_id, revision=revision)
    return conn.execute(
        """SELECT e.envelope, o.payload
           FROM conversation_event e LEFT JOIN outbox_event o
             ON (o.tenant_id,o.aggregate_id,o.causation_id,o.correlation_id)
              = (e.tenant_id,e.thread_id,e.id,e.task_id)
            AND o.aggregate_type='Thread' AND o.event_type='Thread.ToolResult'
            AND o.schema_version='1.1'
           WHERE e.tenant_id=%s AND e.thread_id=%s AND e.case_id=%s AND e.work_id=%s
             AND e.event_type='TOOL_RECEIPT' AND e.envelope->>'operation'=%s
             AND e.envelope->>'schema_version'='1.1'
           ORDER BY e.sequence""", (tenant_id, thread_id, case_id, work_id, operation)).fetchall()


def agent_event_envelopes(conn, *, tenant_id, thread_id, case_id, event_ids):
    """僅取主線 replay 允許的不可變事件，供 Agent 核對 Work、同意與批准欄位。"""
    return [row[0] for row in conn.execute(
        """SELECT envelope FROM conversation_event
           WHERE tenant_id=%s AND thread_id=%s AND case_id=%s AND id=ANY(%s::uuid[])
           ORDER BY sequence""", (tenant_id, thread_id, case_id, list(event_ids))).fetchall()]


def assert_agent_revisions(conn, binding):
    """主線沒有新增事件時，案件需求、執行權或 Work 仍可能獨立改版。"""
    row = conn.execute(
        """SELECT c.revision, c.demand_revision, c.owner_revision, w.revision
           FROM case_record c JOIN work w ON (w.tenant_id,w.case_id)=(c.tenant_id,c.id)
           WHERE c.tenant_id=%s AND c.id=%s AND w.id=%s""",
        (binding["tenant_id"], binding["case"]["id"], binding["work"]["id"])).fetchone()
    if row != (binding["case_revision"], binding["demand_revision"],
               binding["owner_revision"], binding["work_revision"]):
        raise ValueError("stale case or work")


def accepted_thread_operation(conn, *, tenant_id, task_id):
    """Agent 受理事件以原 task ID 識別。非渠道任務沒有此事件。"""
    rows = conn.execute(
        """SELECT e.envelope->>'content_hash', o.payload
           FROM conversation_event e LEFT JOIN outbox_event o
             ON (o.tenant_id,o.aggregate_id,o.causation_id,o.correlation_id)
              = (e.tenant_id,e.thread_id,e.id,e.task_id)
            AND o.aggregate_type='Thread' AND o.event_type='Thread.ToolResult'
            AND o.schema_version='1.1'
           WHERE e.tenant_id=%s AND e.task_id=%s AND e.id=e.task_id
             AND e.event_type='TOOL_RECEIPT'""", (tenant_id, task_id)).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or not rows[0][1]:
        raise ValueError("missing or ambiguous accepted receipt")
    return rows[0]
