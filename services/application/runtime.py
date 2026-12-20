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


def identity(store):
    def ref(name):
        return str(uuid5(UUID(store["store"]), name))
    return IdentityIds(ref("link"), store["conversation"], ref("direct"), ref("subject"), CUSTOMER, ref("proof"))


def prepare(url, label):
    store = seed.ids(seed.DEFAULT, label)
    tenant = store["store"]
    with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
        row = conn.execute("""SELECT t.environment,t.organization_id FROM tenant t JOIN work w
                              ON t.id=w.tenant_id WHERE t.id=%s AND w.id=%s AND w.case_id=%s
                              FOR UPDATE OF w""", (tenant, store["work"], store["case"])).fetchone()
        if row != ("TEST", seed.DEFAULT):
            raise PermissionError("合成工作或據點不符")
        ids = identity(store)
        if not conn.execute("SELECT 1 FROM identity_link WHERE tenant_id=%s AND id=%s",
                            (tenant, ids.link_id)).fetchone():
            append_verified_identity(conn, tenant_id=tenant, case_id=store["case"], ids=ids)
        if not conn.execute("SELECT 1 FROM billing_contract_version WHERE tenant_id=%s AND contract_id=%s",
                            (tenant, CONTRACT)).fetchone():
            from .receipts import Delivery
            Delivery(store).configure(conn)
            terms = {"rates": {"WORK_COMPLETED": {"unit": "work", "minor_units": 3},
                               "NOTIFICATION_DELIVERED": {"unit": "notification", "minor_units": 1}}}
            currency = "TWD" if label == "north" else "JPY"
            billing_repository.create_contract_version(
                conn, tenant_id=tenant, contract_version_id=str(uuid5(UUID(tenant), CONTRACT)),
                contract_id=CONTRACT, version=1, terms=terms, terms_hash=digest(terms),
                currency=currency, currency_scale_ref="iso4217-" + currency, effective_at=seed.OBSERVED)
    return store


def tick(repository, workbench, tenant):
    with repository.short_tx(tenant) as conn:
        works = conn.execute("""SELECT id::text FROM work WHERE tenant_id=%s AND work_type='SERVICE_REVISION'
                                AND status IN ('RUNNING','WAITING_EXTERNAL','VERIFYING') ORDER BY id""",
                             (tenant,)).fetchall()
        due = due_notifications(conn, tenant_id=tenant)
    for (wid,) in works:
        workbench.run_worker_tick(tenant, wid, datetime.now(timezone.utc).isoformat())
    for note in due:
        with repository.short_tx(tenant) as conn:
            review(conn, **note)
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
