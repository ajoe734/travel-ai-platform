"""首送交易內核對訂位資源。資源一致本身不授予執行權。"""
from connectors.idempotency import request_hash

from .errors import WorkPhaseMismatchError


def lock_booking_owner(conn, tenant_id, case_id, expected_revision):
    """版本為樂觀鎖前提，須由同租戶 Case 證實。"""
    if type(expected_revision) is not int or expected_revision < 0 or conn.execute("""
        SELECT 1 FROM case_record
         WHERE tenant_id=%s AND id=%s AND owner_revision=%s FOR SHARE
    """, (tenant_id, case_id, expected_revision)).fetchone() is None:
        raise WorkPhaseMismatchError("booking owner revision changed")


def bind_booking_owner(conn, tenant_id, task_id, task, revision):
    """共用建立入口預設 0。只可設定本交易新建、尚未消耗授權的根任務。"""
    if revision:
        row = conn.execute("""
            UPDATE execution_task SET owner_revision=%s
             WHERE tenant_id=%s AND id=%s AND status='NEW' AND revision=1
               AND owner_revision=0 AND authorization_use_id IS NULL
               AND parent_task_id IS NULL AND operation='booking.create'
             RETURNING owner_revision
        """, (revision, tenant_id, task_id)).fetchone()
        if row is None:
            raise WorkPhaseMismatchError("booking owner revision not bound")
        task["owner_revision"] = row[0]


def check_booking_resources(conn, tenant_id, task):
    """鎖住可變的 Work、Case、關聯和訂單，報價由不可變觸發器保護。"""
    snapshot = task["request_snapshot"]
    rows = conn.execute("""
        SELECT c.owner_revision, q.content, q.content_hash, w.principal, w.case_id
          FROM work w
          JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
          JOIN work_context qc ON (qc.tenant_id,qc.work_id)=(w.tenant_id,w.id)
                              AND qc.ref_kind='QUOTE'
          JOIN work_context oc ON (oc.tenant_id,oc.work_id)=(w.tenant_id,w.id)
                              AND oc.ref_kind='ORDER'
          JOIN quote_snapshot q ON (q.tenant_id,q.case_id,q.id)=(w.tenant_id,w.case_id,qc.target_id)
          JOIN order_record o ON (o.tenant_id,o.case_id,o.id,o.quote_id)
                                =(w.tenant_id,w.case_id,oc.target_id,q.id)
         WHERE w.tenant_id=%s AND w.id=%s AND w.revision=%s AND w.work_type='BOOKING' AND w.status='RUNNING'
           AND q.id=%s AND o.id=%s AND o.status='PENDING' AND o.supplier_booking_status='NOT_REQUESTED'
           AND (o.total_amount_minor_units,o.total_currency,o.total_currency_scale_ref)
              =(q.total_amount_minor_units,q.total_currency,q.total_currency_scale_ref)
           AND q.total_amount_minor_units=q.content->>'total_amount_minor_units'
           AND q.total_currency=q.content->>'currency'
           AND q.total_currency_scale_ref=q.content->>'currency_scale_ref'
           AND q.expires_at=(q.content->>'expires_at')::timestamptz
         FOR SHARE OF w,c,qc,oc,o
    """, (tenant_id, task["work_id"], snapshot["work_revision"], snapshot["quote_id"], snapshot["order_id"])).fetchall()
    if len(rows) != 1:
        raise WorkPhaseMismatchError("missing or inconsistent booking resources")
    owner_revision, quote, digest, principal, case_id = rows[0]
    if principal != snapshot["subject"] or str(case_id) != snapshot["case_id"]:
        raise WorkPhaseMismatchError("booking subject or case changed before dispatch")
    if (owner_revision != task["owner_revision"] or owner_revision != snapshot["owner_revision"]
            or digest != snapshot["quote_hash"] or request_hash(quote) != digest):
        raise WorkPhaseMismatchError("booking resources changed before dispatch")
