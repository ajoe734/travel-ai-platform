"""首送交易內核對訂位資源。資源一致本身不授予執行權。"""
from connectors.idempotency import request_hash

from .errors import WorkPhaseMismatchError


def lock_booking_owner(conn, tenant_id, case_id, expected_revision, expected_demand_revision):
    """兩個版本均為樂觀鎖前提，須由同一次案件列鎖證實。"""
    row = None
    if type(expected_revision) is int and expected_revision >= 0:
        row = conn.execute("""
            SELECT demand_revision FROM case_record
             WHERE tenant_id=%s AND id=%s AND owner_revision=%s FOR SHARE
        """, (tenant_id, case_id, expected_revision)).fetchone()
    if row is None:
        raise WorkPhaseMismatchError("booking owner revision changed")
    if type(expected_demand_revision) is not int or expected_demand_revision != row[0]:
        raise WorkPhaseMismatchError("booking demand revision changed, new quote required")


def booking_demand_is_current(conn, tenant_id, payload):
    """鎖住案件後核對報價當時的需求版本。缺少版本的舊決策不推測，一律視為過期。"""
    row = conn.execute("""
        SELECT demand_revision FROM case_record WHERE tenant_id=%s AND id=%s FOR SHARE
    """, (tenant_id, payload["case_id"])).fetchone()
    revision = payload.get("demand_revision")
    return row is not None and type(revision) is int and revision == row[0]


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


def booking_authorization(conn, tenant_id, factory):
    from services.authorization.repository import PostgresAuthorizationRepository
    from services.authorization.service import AuthorizationService

    if factory is None:
        raise WorkPhaseMismatchError("booking authority unavailable")
    return AuthorizationService(PostgresAuthorizationRepository(
        conn, tenant_id=tenant_id, authority=factory(conn, tenant_id),
    ))


def authorize_booking(service, snapshot, evidence_ref, now, merchant_approval_id):
    from services.authorization.errors import policy_approval_required
    from services.authorization.repository import ref

    tenant = snapshot["tenant_id"]
    consent = service.record_customer_consent(tenant_id=tenant, evidence_ref=evidence_ref)
    snapshot["required_consent_refs"] = [ref(tenant, consent["id"])]
    request = dict(
        tenant_id=tenant, work_id=snapshot["work_id"], root_business_key=snapshot["root_business_key"],
        capabilities=["booking.create"], manifest=snapshot["manifest_items"],
        consent_refs=snapshot["required_consent_refs"], expiry=snapshot["expires_at"],
        issued_at=now, now=now,
    )
    if merchant_approval_id is not None:
        # 指標只選擇待核驗的逐筆依據。共用服務仍須驗證 EMPLOYEE、版本與完整內容。
        authorization = service.issue_execution_authorization(
            **request, approval_refs=[ref(tenant, merchant_approval_id)],
        )
    else:
        authorization = service.try_issue_policy_covered_authorization(**request)
    if authorization is None:
        raise policy_approval_required("訂位缺少適用的商家政策，須取得商家批准")
    return authorization["id"]


def mark_booking_dispatched(service, tenant, task, now):
    from services.authorization.repository import ref

    repo = service.repository
    # 呼叫端已取得與撤回共用的交易鎖，不能以舊的 worker 時間避開撤回。
    at = repo.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
    if not repo.is_approval_effective(tenant, task["request_snapshot"]["approval_id"], at):
        raise WorkPhaseMismatchError("booking customer approval no longer effective")
    issue = repo.get_idempotency(tenant, str(task["work_id"]), "issue", task["business_key"])
    if not issue or issue["request_hash"] != task["request_hash"]:
        raise WorkPhaseMismatchError("booking authorization missing or changed")
    key = issue["result_ref"]["id"]
    use = repo.get_authorization_use(tenant, key)
    if (not use or use["id"] != str(task.get("authorization_use_id"))
            or use["root_task_id"] != ref(tenant, task["id"])
            or use["root_business_key"] != task["business_key"]
            or use["request_hash"] != task["request_hash"] or task.get("manifest_item_id") != "booking"):
        raise WorkPhaseMismatchError("booking authorization use mismatch")
    service.mark_dispatched(tenant_id=tenant, authorization_id=key, now=now)
