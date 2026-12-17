"""首送交易內核對訂位資源。資源一致本身不授予執行權。"""
from connectors.idempotency import request_hash

from .errors import WorkPhaseMismatchError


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
         WHERE w.tenant_id=%s AND w.id=%s AND w.work_type='BOOKING' AND w.status='RUNNING'
           AND q.id=%s AND o.id=%s AND o.status='PENDING' AND o.supplier_booking_status='NOT_REQUESTED'
           AND (o.total_amount_minor_units,o.total_currency,o.total_currency_scale_ref)
              =(q.total_amount_minor_units,q.total_currency,q.total_currency_scale_ref)
           AND q.total_amount_minor_units=q.content->>'total_amount_minor_units'
           AND q.total_currency=q.content->>'currency'
           AND q.total_currency_scale_ref=q.content->>'currency_scale_ref'
           AND q.expires_at=(q.content->>'expires_at')::timestamptz
         FOR SHARE OF w,c,qc,oc,o
    """, (tenant_id, task["work_id"], snapshot["quote_id"], snapshot["order_id"])).fetchall()
    if len(rows) != 1:
        raise WorkPhaseMismatchError("missing or inconsistent booking resources")
    owner_revision, quote, digest, principal, case_id = rows[0]
    if principal != snapshot["subject"] or str(case_id) != snapshot["case_id"]:
        raise WorkPhaseMismatchError("booking subject or case changed before dispatch")
    if owner_revision != task["owner_revision"] or digest != snapshot["quote_hash"] or request_hash(quote) != digest:
        raise WorkPhaseMismatchError("booking resources changed before dispatch")
