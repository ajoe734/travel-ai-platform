"""旅行社受理與組合報價分兩個交易。只消費本入口的合成詢價，不接受外來供應結果。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from db.repository import full_v1, outbox_inbox_repository, work_repository
from services.agency import service
from .offers import offers

REQUEST = "OfflineAgencyInquiryRequested"


def enqueue(conn, store, customer, party, now):
    wid = str(uuid4())
    work_repository.create_work(
        conn, tenant_id=store["store"], work_id=wid, case_id=store["case"], work_type="BOOKING",
        objective="旅行社五項組合詢價", principal=dict(customer), completion_contract_version="v1",
        completion_conditions=[dict(condition_id="itinerary", description="逐項核實供應與通知", satisfied=False)])
    outbox_inbox_repository.append_outbox_event(
        conn, tenant_id=store["store"], event_id=str(uuid4()), aggregate_type="OfflineAgencyInquiry",
        aggregate_id=wid, sequence=1, event_type=REQUEST, schema_version="1.0",
        correlation_id=store["case"], occurred_at=now.isoformat(), payload={"party": party})
    return dict(work_id=wid, status="RUNNING")


def consume(url, store, actor, currency):
    from db.repository import db
    tenant, case = store["store"], store["case"]
    scope = dict(tenant_id=tenant, actor_id=actor)
    with db.connect(url) as conn:
        with full_v1.store_transaction(conn, **scope):
            requests = conn.execute("""SELECT id::text,aggregate_id::text,payload FROM outbox_event
                WHERE tenant_id=%s AND aggregate_type='OfflineAgencyInquiry' AND correlation_id=%s
                AND schema_version='1.0' AND event_type=%s AND published_at IS NULL ORDER BY created_at,id""",
                (tenant, case, REQUEST)).fetchall()
        for event, work, payload in requests:
            # 若上輪已提交組合後才中斷，直接確認原事件，避免另開一版。
            with full_v1.store_transaction(conn, **scope):
                issued = conn.execute("""SELECT 1 FROM work_event WHERE tenant_id=%s AND work_id=%s
                                         AND event_type=%s""", (tenant, work, service.PACKAGE)).fetchone()
            if not issued:
                catalog, requirements, deadline = offers(store, datetime.now(timezone.utc), currency)
                with full_v1.store_transaction(conn, **scope):
                    for reading in catalog.readings.values():
                        full_v1.record_source(conn, reading.ref, version_id=str(uuid4()), revision=1,
                                              fragment_ref=event, confirmed=True, valid_until=reading.expires_at)
                service.process(conn, **scope, case_id=case, work_id=work, lead=timedelta(minutes=5),
                    issue=dict(catalog=catalog, requirements=requirements, party=payload["party"],
                               deadline=deadline, policy_ref="offline-v1", reason="首次詢價", expected_revision=0))
            with full_v1.store_transaction(conn, **scope):
                outbox_inbox_repository.mark_outbox_published(conn, tenant_id=tenant, event_id=event)
    return len(requests)
