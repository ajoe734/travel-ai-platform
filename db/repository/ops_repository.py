"""Tenant-scoped operational projections and TX1 quota checks for ENG-09.

Callers must use :func:`db.repository.db.tenant_transaction`; the queries do
not set a tenant themselves.  That keeps the application role/RLS boundary
identical to normal product reads and prevents an operations console from
turning into a cross-tenant reporting bypass.
"""
from __future__ import annotations

from typing import Any

import psycopg

from connectors.idempotency import request_hash
from services.delivery.dispatch_policy import _stream_id
from services.delivery.orders import CONTRACT as DELIVERY_CONTRACT
from services.delivery.receipt_replay import (
    NOTIFICATION_OPERATION, OUTBOX_AGGREGATE, OUTBOX_SCHEMA, _expected_source,
)
from services.delivery.result_snapshot import snapshot_from

from .rows import row_as_dict


def _rows(columns: list[str], result: Any) -> list[dict[str, Any]]:
    return [row_as_dict(columns, row) for row in result.fetchall()]


def assemble_trace(conn: psycopg.Connection, *, tenant_id: str, task_id: str) -> dict[str, Any] | None:
    """Return a complete Case -> Work -> Task audit slice without secrets/PII.

    The attempt-to-observation join deliberately uses ``attempt.id`` (not the
    task ID): a task can have more than one immutable attempt.  Order/payment/
    refund refs are found through the Case, while publication refs are linked
    by the task's stable business key.
    """
    root_columns = ["case_id", "work_id", "task_id", "operation", "business_key", "task_status"]
    root = conn.execute(
        """SELECT c.id, w.id, t.id, t.operation, t.business_key, t.status
           FROM execution_task t JOIN work w ON (w.tenant_id=t.tenant_id AND w.id=t.work_id)
           JOIN case_record c ON (c.tenant_id=w.tenant_id AND c.id=w.case_id)
           WHERE t.tenant_id=%s AND t.id=%s""", (tenant_id, task_id)).fetchone()
    if root is None:
        return None
    trace = row_as_dict(root_columns, root)
    trace["attempt_observations"] = _rows(
        ["attempt_id", "attempt_no", "attempt_kind", "request_ref", "observation_sequence", "outcome", "external_ref", "evidence_ref", "observed_at"],
        conn.execute(
            """SELECT a.id,a.attempt_no,a.attempt_kind,a.request_ref,o.sequence,o.outcome,o.external_ref,o.evidence_ref,o.observed_at
               FROM execution_attempt a LEFT JOIN execution_attempt_observation o
                 ON (o.tenant_id=a.tenant_id AND o.attempt_id=a.id)
               WHERE a.tenant_id=%s AND a.task_id=%s ORDER BY a.attempt_no,o.sequence""", (tenant_id, task_id)),
    )
    trace["completion_evidence"] = _rows(
        ["evidence_id", "external_ref", "source_account", "environment", "observed_at", "verified_at"],
        conn.execute("""SELECT id,external_ref,source_account,environment,observed_at,verified_at
                        FROM completion_evidence WHERE tenant_id=%s AND (task_id=%s OR work_id=%s) ORDER BY observed_at""",
                     (tenant_id, task_id, trace["work_id"])),
    )
    trace["order_payment_refund"] = _rows(
        ["order_id", "supplier_booking_external_ref", "payment_external_transaction_id", "payment_external_transaction", "refund_external_ref"],
        conn.execute(
            """SELECT o.id,o.supplier_booking_external_ref,o.payment_external_transaction_id,p.external_transaction_id,r.provider_refund_id
               FROM order_record o LEFT JOIN payment p ON (p.tenant_id=o.tenant_id AND p.order_id=o.id)
               LEFT JOIN refund r ON (r.tenant_id=p.tenant_id AND r.payment_id=p.id)
               WHERE o.tenant_id=%s AND o.case_id=%s ORDER BY o.id,p.id,r.id""", (tenant_id, trace["case_id"])),
    )
    trace["publications"] = _rows(
        ["publication_id", "channel", "connector_account_id", "environment", "status", "external_reference", "observed_at"],
        conn.execute("""SELECT id,channel,connector_account_id,environment,status,external_reference,observed_at
                        FROM channel_publication WHERE tenant_id=%s AND business_key=%s ORDER BY id""",
                     (tenant_id, trace["business_key"])),
    )
    return trace


def operational_alerts(
    conn: psycopg.Connection, *, tenant_id: str, now: str, stale_before: str
) -> dict[str, list[dict[str, Any]]]:
    """Return read-only actionable signals; all queries retain the RLS tenant predicate."""
    queries = {
        "overdue_reconciliation": ("""SELECT id,status,deadline,next_run_at FROM execution_task WHERE tenant_id=%s AND status IN ('UNKNOWN','WAITING') AND (deadline<=%s OR next_run_at<=%s) ORDER BY created_at""", (tenant_id, now, now), ["task_id", "status", "deadline", "next_run_at"]),
        "expired_execution_lease": ("""SELECT id,status,lease_until FROM execution_task WHERE tenant_id=%s AND status='EXECUTING' AND lease_until<=%s ORDER BY lease_until""", (tenant_id, now), ["task_id", "status", "lease_until"]),
        "authorization_blockers": ("""SELECT DISTINCT t.id,t.status,'REVOCATION' FROM execution_task t JOIN work w ON (w.tenant_id=t.tenant_id AND w.id=t.work_id) JOIN execution_authorization a ON (a.tenant_id=w.tenant_id AND a.work_id=w.id) JOIN LATERAL jsonb_array_elements(COALESCE(a.approval_refs, '[]'::jsonb)) ar(ref) ON TRUE JOIN approval_revocation r ON (r.tenant_id=a.tenant_id AND r.approval_id=(ar.ref->>'id')::uuid AND ar.ref->>'tenant_id'=a.tenant_id::text) WHERE t.tenant_id=%s AND t.status IN ('NEW','VALIDATING','READY') AND r.effective_at<=%s
                                  UNION ALL SELECT DISTINCT t.id,t.status,'EXPIRED_DECISION' FROM execution_task t JOIN work w ON (w.tenant_id=t.tenant_id AND w.id=t.work_id) JOIN decision_request d ON (d.tenant_id=w.tenant_id AND d.work_id=w.id) WHERE t.tenant_id=%s AND t.status IN ('NEW','VALIDATING','READY') AND (d.status='EXPIRED' OR (d.status='PENDING' AND d.expires_at<=%s))
                                  UNION ALL SELECT DISTINCT t.id,t.status,'EXPIRED_AUTHORIZATION' FROM execution_task t JOIN work w ON (w.tenant_id=t.tenant_id AND w.id=t.work_id) JOIN execution_authorization a ON (a.tenant_id=w.tenant_id AND a.work_id=w.id) WHERE t.tenant_id=%s AND t.status IN ('NEW','VALIDATING','READY') AND a.expiry<=%s""", (tenant_id, now, tenant_id, now, tenant_id, now), ["task_id", "status", "reason"]),
        "outbox_backlog": ("""SELECT count(*),min(created_at) FROM outbox_event WHERE tenant_id=%s AND published_at IS NULL""", (tenant_id,), ["count", "oldest_created_at"]),
        "inbox_exceptions": ("""SELECT id,processing_status,received_at FROM inbox_event WHERE tenant_id=%s AND processing_status IN ('QUARANTINED','DEAD_LETTER') UNION ALL SELECT i.id,'CONFLICT',c.detected_at FROM inbox_event_conflict c JOIN inbox_event i ON (i.tenant_id=c.tenant_id AND i.id=c.inbox_event_id) WHERE c.tenant_id=%s""", (tenant_id, tenant_id), ["inbox_event_id", "status", "detected_at"]),
        "stuck_publications": ("""SELECT id,status,external_reference,updated_at FROM channel_publication WHERE tenant_id=%s AND status IN ('DISPATCHING','PENDING','UNKNOWN') AND updated_at<=%s ORDER BY updated_at""", (tenant_id, stale_before), ["publication_id", "status", "external_reference", "updated_at"]),
    }
    result: dict[str, list[dict[str, Any]]] = {}
    for name, (sql, parameters, columns) in queries.items():
        result[name] = _rows(columns, conn.execute(sql, parameters))
    return result


def _valid_notification(tenant: str, snapshot: dict, digest: str, result: dict) -> bool:
    """沿用正式通知的識別與來源規則，單筆損壞不能中斷整個帳號的查核。"""
    try:
        account, _, _ = _expected_source(snapshot)
        note = _stream_id(tenant, snapshot["transaction_id"], snapshot["slot"],
                          str(snapshot["order_revision"]))
        return (snapshot["account_id"] == account and snapshot["notification_id"] == note
                and request_hash(snapshot) == digest and snapshot_from(snapshot) == result)
    except (KeyError, ValueError):
        return False


# 正式售後的 task.operation 是 aftercare.refund，收款方操作仍是 refund。
# 僅在同一補救動作、根任務、工作與業務鍵均吻合時跨操作關聯。
_REFUND_BINDING = """
    r.tenant_id=t.tenant_id AND r.business_key=t.business_key AND (
        (r.operation=t.operation)
        OR (t.operation='aftercare.refund' AND r.operation='refund'
            AND r.id=r.remedy_action_id AND r.id=t.id AND EXISTS (
                SELECT FROM remedy_action a
                WHERE (a.tenant_id,a.id,a.root_task_id,a.work_id,a.business_key)=
                      (t.tenant_id,r.id,t.id,t.work_id,t.business_key)
                  AND a.action_type='REFUND'
            ))
    )"""


def affected_operations(
    conn: psycopg.Connection, *, tenant_id: str, source_account: str, environment: str,
    operation: str | None = None, source_revision: str | None = None,
    source_kind: str = "completion_evidence", channel: str | None = None,
) -> list[dict[str, Any]]:
    """FV1-RECOVERY 沿用 ENG-09 的 tenant_transaction，列出有來源證據的在途操作。

    失效時查帳號全域，限流可縮至 operation，已知不相容的來源修訂可指定
    source_revision。這些條件由事故查核提供，不能從證據推定即時健康或
    連接器版本。各表的帳號分屬不同命名空間。沒有 task 關聯的來源、
    僅有 Case／Work 的訂單或證據，以及發布的來源修訂均無法判定。
    notification 僅列正式排程且來源可核對的未送達通知，不支援來源修訂。
    回傳任務狀態與最近一次嘗試的觀察，保留沒有觀察的 WAITING。
    """
    if not source_account.strip() or (source_revision is not None and not source_revision.strip()):
        raise ValueError("來源帳號與指定的修訂不可空白")
    extra_columns = ""
    parameters = {}
    if source_kind == "channel_publication":
        if not channel or not channel.strip():
            raise ValueError("發布來源需指定渠道")
        if source_revision is not None:
            raise ValueError("發布版本無法判定來源修訂")
        # ENG-09 以 business_key 連接發布，但 task 的唯一鍵還包含 operation。
        # 即使指定操作，也不能排除其他操作共用此鍵的歧義。
        binding = """
            SELECT p.status FROM channel_publication p
            WHERE p.tenant_id=t.tenant_id AND p.business_key=t.business_key
              AND p.channel=%(channel)s AND p.connector_account_id=%(account)s
              AND p.environment=%(environment)s
              AND NOT EXISTS (
                  SELECT 1 FROM execution_task other
                  WHERE other.tenant_id=t.tenant_id AND other.business_key=t.business_key
                    AND other.id<>t.id
              )"""
    elif channel is not None:
        raise ValueError("僅發布來源支援渠道")
    elif source_kind == "approved_manifest":
        # 未派送的工作可能沒有完成證據。只採認原工作授權指向的批准清單。
        if source_revision is not None:
            raise ValueError("批准版本不能當作來源修訂")
        binding = """
            SELECT NULL::text FROM tenant s
            WHERE s.id=t.tenant_id AND s.environment=%(environment)s
              AND t.request_snapshot->>'account'=%(account)s
              AND t.request_snapshot->>'operation'=t.operation
              AND t.request_snapshot->'resource_ref'=jsonb_build_object('tenant_id',t.tenant_id,'id',t.work_id)
              AND EXISTS (
                  SELECT FROM work w JOIN execution_authorization x
                    ON (x.tenant_id,x.work_id)=(w.tenant_id,w.id)
                    AND w.authority_context->'execution_authorization_id'=
                        jsonb_build_object('tenant_id',x.tenant_id,'id',x.id)
                  JOIN approval_record p ON p.tenant_id=x.tenant_id
                    AND x.approval_refs @> jsonb_build_array(jsonb_build_object('tenant_id',p.tenant_id,'id',p.id))
                  CROSS JOIN LATERAL jsonb_array_elements(p.scope_manifest) item
                  WHERE (w.tenant_id,w.id)=(t.tenant_id,t.work_id) AND item=t.request_snapshot
              )"""
    elif source_kind == "notification":
        if source_revision is not None:
            raise ValueError("通知訂單版本無法判定來源修訂")
        parameters = dict(delivery=NOTIFICATION_OPERATION, contract=DELIVERY_CONTRACT,
                          aggregate=OUTBOX_AGGREGATE, schema=OUTBOX_SCHEMA)
        # _load 會鎖列，唯讀查核僅取同一 SQL 快照內的條件、訂單與原始 RESULT。
        extra_columns = ", t.request_snapshot, t.request_hash, source.result"
        binding = """
            SELECT n.status, e.payload AS result FROM notification_condition n
            JOIN tenant s ON s.id=n.tenant_id AND s.organization_id IS NOT NULL
            JOIN work w ON (w.tenant_id,w.id)=(n.tenant_id,n.work_id)
            JOIN outbox_event e ON e.tenant_id=n.tenant_id AND e.aggregate_id=n.id
              AND e.aggregate_type=%(aggregate)s AND e.sequence=1
              AND e.event_type='RESULT' AND e.schema_version=%(schema)s
            WHERE (n.tenant_id,n.work_id,n.business_key)=(t.tenant_id,t.work_id,t.business_key)
              AND t.operation=%(delivery)s AND t.postcondition_version=%(contract)s
              AND t.postcondition='{"delivery_requirement":"DELIVERED"}'::jsonb
              AND n.status IN ('QUEUED','UNKNOWN','ACCEPTED')
              AND n.business_key=t.operation || ':' || n.id::text
              AND n.id::text=t.request_snapshot->>'notification_id'
              AND n.channel=t.request_snapshot#>>'{route,channel_id}'
              AND n.external_ref=t.request_snapshot->>'voucher_ref'
              AND to_jsonb(n.required_for_completion)=t.request_snapshot->'required'
              AND t.request_snapshot->>'connector_account_id'=%(account)s
              AND t.request_snapshot->>'environment'=%(environment)s
              AND CASE WHEN s.environment='TEST' THEN 'MOCK' ELSE s.environment END=%(environment)s
              AND w.principal=jsonb_build_object('actor_kind','CUSTOMER',
                                                 'actor_id',t.request_snapshot#>>'{route,subject_id}')
              AND (
                  SELECT CASE WHEN count(*)=0 THEN n.status='QUEUED'
                              ELSE max(d.sequence)=count(*)+1
                                AND count(DISTINCT a.id)=count(*) AND bool_and((
                                  d.event_type='DISPATCH' AND d.schema_version=%(schema)s
                                  AND d.payload->>'task_id'=t.id::text
                                  AND d.payload->>'connector_account_id'=%(account)s
                                  AND d.payload->>'environment'=%(environment)s
                                  AND d.payload->>'producer'=t.request_snapshot->>'producer'
                                  AND a.id IS NOT NULL AND a.request_hash=t.request_hash
                              ) IS TRUE) END
                  FROM outbox_event d LEFT JOIN execution_attempt a
                    ON a.tenant_id=d.tenant_id AND a.task_id=t.id AND a.attempt_kind='DISPATCH'
                    AND a.id::text=d.payload->>'attempt_id'
                  WHERE d.tenant_id=n.tenant_id AND d.aggregate_id=n.id
                    AND d.aggregate_type=%(aggregate)s AND d.sequence>1
              )
              AND EXISTS (
                  SELECT 1 FROM work_context x JOIN order_record o
                    ON (o.tenant_id,o.case_id,o.id)=(w.tenant_id,w.case_id,x.target_id)
                  WHERE (x.tenant_id,x.work_id)=(w.tenant_id,w.id)
                    AND x.ref_kind='ORDER' AND x.target_tenant_id=w.tenant_id
                    AND o.id::text=t.request_snapshot->>'transaction_id'
              )"""
    elif source_kind == "refund":
        binding = f"""
            SELECT r.state FROM refund r
            WHERE {_REFUND_BINDING} AND r.connector_account_id=%(account)s::uuid
              AND r.environment=%(environment)s
              AND (%(revision)s::text IS NULL OR r.source_revision=%(revision)s)"""
    elif source_kind == "completion_evidence":
        binding = """
            SELECT DISTINCT NULL::text FROM completion_evidence e
            WHERE e.tenant_id=t.tenant_id AND e.work_id=t.work_id AND e.task_id=t.id
              AND e.source_account=%(account)s AND e.environment=%(environment)s
              AND (%(revision)s::text IS NULL OR e.source_revision=%(revision)s)"""
    else:
        raise ValueError("不支援的來源關聯")

    columns = ["work_id", "task_id", "operation", "business_key", "task_status",
               "source_status", "last_outcome", "deadline", "next_run_at"]
    result = conn.execute(
        f"""SELECT t.work_id,t.id,t.operation,t.business_key,t.status,
                   source.status,last_attempt.outcome,t.deadline,t.next_run_at{extra_columns}
            FROM execution_task t
            JOIN LATERAL ({binding}) source(status) ON TRUE
            LEFT JOIN LATERAL (
                SELECT o.outcome FROM execution_attempt a
                LEFT JOIN execution_attempt_observation o
                  ON o.tenant_id=a.tenant_id AND o.attempt_id=a.id
                WHERE a.tenant_id=t.tenant_id AND a.task_id=t.id
                ORDER BY a.attempt_no DESC,o.sequence DESC LIMIT 1
            ) last_attempt ON TRUE
            WHERE t.tenant_id=%(tenant)s AND t.kind='ACTION'
              AND t.status NOT IN ('DONE','FAILED','CANCELLED')
              AND (%(operation)s::text IS NULL OR t.operation=%(operation)s)
            ORDER BY t.work_id,t.id""",
        {"tenant": tenant_id, "account": source_account, "environment": environment,
         "operation": operation, "revision": source_revision, "channel": channel, **parameters},
    )
    if source_kind == "notification":
        return [row_as_dict(columns, row) for *row, snapshot, digest, original in result
                if _valid_notification(tenant_id, snapshot, digest, original)]
    return _rows(columns, result)


def operation_health(conn, *, tenant_id, account_id, environment, operation):
    """先選最新觀察再比版本，避免新版失效時退回舊的成功證據。"""
    result = conn.execute("""
        SELECT contract_version, api_product_version, checked_at, support,
               authorization_state, merchant_consent, operational_availability,
               production_enabled, btrim(evidence_ref) <> ''
        FROM capability_evidence
        WHERE tenant_id=%s AND account_id=%s AND environment=%s AND operation=%s
          AND checked_at <= statement_timestamp()
        ORDER BY checked_at DESC LIMIT 2
    """, (tenant_id, account_id, environment, operation))
    rows = _rows(["contract", "api", "checked_at", "support", "authorization",
                  "consent", "availability", "production_enabled", "verified"], result)
    if not rows or (len(rows) > 1 and rows[0]["checked_at"] == rows[1]["checked_at"]):
        return None
    return rows[0]


def operation_window(conn, *, tenant_id, bucket, window, limit):
    """在 worker TX1 序列化同一配額，等鎖後才讀取其他程序已提交的用量。"""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (bucket,))
    now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    row = conn.execute("""
        SELECT occurred_at FROM work_event
        WHERE tenant_id=%s AND event_type='ops.operation_reserved'
          AND payload->>'bucket'=%s AND occurred_at>%s
        ORDER BY occurred_at DESC LIMIT 1 OFFSET %s
    """, (tenant_id, bucket, now - window, limit - 1)).fetchone()
    return now, row[0] + window if row else None


def recovery_backlog(conn, *, tenant_id):
    """商家維運用的責任清單，無法歸到來源的工作也保留。"""
    # 在 JOIN 排除缺少非空 JSON 物件證據的送達列，避免把整店歷史送達證據讀進維運清單。
    # 原任務和退款狀態仍由各自的來源提供。
    result = conn.execute(f"""
        SELECT t.tenant_id,t.work_id,t.id,t.operation,t.status,t.deadline,t.next_run_at,
               t.lease_until,s.state,s.due_at,r.state,coalesce(n.status,m.state),a.state
        FROM execution_task t
        LEFT JOIN operation_schedule s ON (s.tenant_id,s.work_id,s.task_id)=(t.tenant_id,t.work_id,t.id)
        LEFT JOIN refund r ON {_REFUND_BINDING}
        LEFT JOIN remedy_action a ON (a.tenant_id,a.id,a.root_task_id,a.work_id,a.business_key)=
            (t.tenant_id,t.id,t.id,t.work_id,t.business_key) AND t.operation LIKE 'aftercare.%%'
        LEFT JOIN remedy_notification m ON (m.tenant_id,m.remedy_action_id)=(a.tenant_id,a.id)
            AND m.business_key='result:' || a.id::text
            AND (m.state<>'DELIVERED' OR (jsonb_typeof(m.evidence)='object' AND m.evidence<>'{{}}'::jsonb))
        LEFT JOIN notification_condition n ON (n.tenant_id,n.work_id,n.business_key)=
            (t.tenant_id,t.work_id,t.business_key) AND t.operation=%s
        WHERE t.tenant_id=%s AND t.kind='ACTION'
          AND (t.status NOT IN ('DONE','FAILED','CANCELLED') OR m.state IN ('PENDING','FAILED')
               OR (a.state IN ('SUCCEEDED','FAILED') AND m.state IS NULL)
               OR n.status IN ('QUEUED','ACCEPTED','UNKNOWN','FAILED'))
        ORDER BY t.deadline,t.id
    """, (NOTIFICATION_OPERATION, tenant_id))
    items = _rows(["tenant_id", "work_id", "task_id", "operation", "status", "deadline",
                   "next_run_at", "lease_until", "schedule", "due_at", "refund", "notification",
                   "remedy_state"], result)
    for item in items:
        if item.pop("remedy_state", None) in ("SUCCEEDED", "FAILED") and item["notification"] is None:
            item["notification"] = "UNKNOWN"
    return items
