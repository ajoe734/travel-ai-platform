"""僅供可拋棄資料庫的組裝及單輪耐久處理。"""
from datetime import datetime, timezone
from uuid import UUID, uuid5

from db.repository import billing_repository, db, full_v1
from db.seeds import full_v1 as seed
from services.billing.results import charge_result, digest
from services.conversations.durable import IdentityIds, append_verified_identity
from services.delivery.service import due_notifications, review

CONTRACT = "offline-results-v1"
ACTOR = str(uuid5(seed.DEFAULT, "dev-actor"))
CUSTOMER = "00000000-0000-4000-8000-000000000004"
EMPLOYEE = dict(actor_kind="EMPLOYEE", actor_id=ACTOR)
TRAVELER = dict(actor_kind="CUSTOMER", actor_id=CUSTOMER)
VERIFIED = "session:" + ACTOR


def offline_merchant(store, tenant):
    """隔離背景作業各自取得合成店員身分，執行時仍須核對在職權限。"""
    from .http import AuthenticatedContext
    if tenant != store["store"]:
        raise PermissionError
    return AuthenticatedContext(tenant, dict(EMPLOYEE), "MERCHANT_USER",
                                frozenset({"workbench:read", "workbench:write", "journeys:offline"}))


def identity(store):
    def ref(name):
        return str(uuid5(UUID(store["store"]), name))
    return IdentityIds(ref("link"), store["conversation"], ref("direct"), ref("subject"), CUSTOMER, ref("proof"))


def require_traveler(conn, store, work):
    from services.conversations.durable import PersistentIdentityResolver
    from services.conversations.identity_resolution import Subject
    ids = identity(store)
    subject = Subject(store["store"], "DIRECT", ids.subject_id)
    resolver = PersistentIdentityResolver(conn, lambda who: ids if who == subject else None)
    view = resolver.current_view(subject, store["case"])
    if not view or view.traveler_id != CUSTOMER or work not in view.work_ids:
        raise PermissionError


def prepare(url, label):
    store = seed.ids(seed.DEFAULT, label)
    tenant = store["store"]
    with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
        row = conn.execute("""SELECT t.environment,t.organization_id FROM tenant t JOIN work w
                              ON t.id=w.tenant_id WHERE t.id=%s AND w.id=%s AND w.case_id=%s
                              FOR UPDATE OF w""", (tenant, store["work"], store["case"])).fetchone()
        if row != ("TEST", seed.DEFAULT):
            raise PermissionError("合成工作或據點不符")
        from .provider import OfflinePublication
        OfflinePublication(url, store).configure(conn)
        ids = identity(store)
        if not conn.execute("SELECT 1 FROM identity_link WHERE tenant_id=%s AND id=%s",
                            (tenant, ids.link_id)).fetchone():
            append_verified_identity(conn, tenant_id=tenant, case_id=store["case"], ids=ids)
        if not conn.execute("SELECT 1 FROM billing_contract_version WHERE tenant_id=%s AND contract_id=%s",
                            (tenant, CONTRACT)).fetchone():
            from .receipts import Delivery
            Delivery(store).configure(conn)
            terms = {"settlement_bps": {"DIRECT_CUSTOMER": {"PLATFORM_REVENUE": 500, "CHANNEL_COMMISSION": 0}},
                     "rates": {"WORK_COMPLETED": {"unit": "work", "minor_units": 3},
                               "NOTIFICATION_DELIVERED": {"unit": "notification", "minor_units": 1}}}
            currency = "TWD" if label == "north" else "JPY"
            billing_repository.create_contract_version(
                conn, tenant_id=tenant, contract_version_id=str(uuid5(UUID(tenant), CONTRACT)),
                contract_id=CONTRACT, version=1, terms=terms, terms_hash=digest(terms),
                currency=currency, currency_scale_ref="iso4217-" + currency, effective_at=seed.OBSERVED)
    return store


def record_improvements(conn, tenant):
    """只連結有本人提交草稿的工作。營運成效仍需後續觀察。"""
    from services.insights.service import InsightService
    rows = conn.execute("""SELECT w.id::text,w.case_id::text,d.sequence,d.payload->'draft'
        FROM work w CROSS JOIN LATERAL (
          SELECT e.sequence,e.payload FROM work_event e
          WHERE (e.tenant_id,e.work_id)=(w.tenant_id,w.id)
          AND e.event_type='work.proposal_draft_updated' AND e.schema_version='1.0'
          ORDER BY e.sequence DESC LIMIT 1
        ) d WHERE w.tenant_id=%s AND w.work_type='SERVICE_REVISION'
        AND w.status IN ('WAITING_DECISION','RUNNING','WAITING_EXTERNAL','VERIFYING','COMPLETED','PARTIAL')
        AND NOT EXISTS (SELECT FROM change_proposal p WHERE (p.tenant_id,p.work_id)=(w.tenant_id,w.id))
        ORDER BY w.id FOR UPDATE OF w""", (tenant,)).fetchall()
    for work, case, sequence, draft in rows:
        if conn.execute("SELECT 1 FROM change_proposal WHERE tenant_id=%s AND work_id=%s",
                        (tenant, work)).fetchone():
            continue
        InsightService().propose_change(conn, tenant_id=tenant, case_id=case, work_id=work, insight_id=None,
            evidence_refs=[{"ref": f"work:{work}:{sequence}"}], hypothesis_refs=[],
            content_diff={"content": draft["content"], "channels": draft["channels"]},
            cost_impact={"estimate": "尚無成本證據"}, shared_resource_impact={"capacity": draft["capacity"]},
            required_material=[])


def tick(repository, workbench, tenant):
    with repository.short_tx(tenant) as conn:
        record_improvements(conn, tenant)
        works = conn.execute("""SELECT id::text FROM work WHERE tenant_id=%s AND work_type='SERVICE_REVISION'
                                AND status IN ('RUNNING','WAITING_EXTERNAL','VERIFYING') ORDER BY id""",
                             (tenant,)).fetchall()
        due = due_notifications(conn, tenant_id=tenant)
    for (wid,) in works:
        workbench.run_worker_tick(tenant, wid, datetime.now(timezone.utc).isoformat())
    for note in due:
        with repository.short_tx(tenant) as conn:
            review(conn, **note)
    from services.billing.settlement import settle_capture, settle_refund
    from .receipts import payment_account
    with repository.short_tx(tenant) as conn:
        rows = conn.execute("""SELECT p.id::text,r.id::text FROM payment p
            JOIN order_attribution a USING (tenant_id,order_id)
            LEFT JOIN refund r ON (r.tenant_id,r.payment_id)=(p.tenant_id,p.id) AND r.state='SUCCEEDED'
            WHERE p.tenant_id=%s AND p.collector_account=%s AND p.environment='MOCK'
            AND a.attribution_kind='DIRECT_CUSTOMER' AND NOT EXISTS (
                SELECT FROM settlement_entry s WHERE s.tenant_id=p.tenant_id AND s.order_id=p.order_id
                AND ((r.id IS NULL AND s.business_key='capture:'||p.id::text||':GMV') OR s.refund_id=r.id))
            ORDER BY p.id,r.updated_at,r.id""", (tenant, payment_account(tenant))).fetchall()
    for payment, refund in rows:
        with repository.short_tx(tenant) as conn:
            settle_capture(conn, payment_id=payment, contract_id=CONTRACT)
            if refund:
                settle_refund(conn, refund_id=refund)
    # 計費事件只喚醒既有結果核驗。已收費的業務鍵就是重啟水位。
    with repository.short_tx(tenant) as conn:
        events = conn.execute("""
            SELECT DISTINCT kind,source FROM (
              SELECT tenant_id,'WORK_COMPLETED' AS kind,work_id AS source FROM work_event
              WHERE event_type='work.completed' AND schema_version='1.0'
              UNION ALL SELECT tenant_id,'NOTIFICATION_DELIVERED',id FROM notification_condition
              WHERE status='DELIVERED'
            ) e WHERE tenant_id=%s AND NOT EXISTS (
              SELECT FROM business_fee_charge f WHERE f.tenant_id=e.tenant_id
              AND f.business_key='result:'||e.kind||':'||e.source::text)
            ORDER BY kind,source""", (tenant,)).fetchall()
    for kind, source in events:
        with repository.short_tx(tenant) as conn:
            charge_result(conn, contract_id=CONTRACT, kind=kind, source_id=str(source))
    return dict(publications_checked=len(works), notifications_reviewed=len(due), charges_checked=len(events))
