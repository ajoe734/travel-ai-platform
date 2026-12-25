"""旅行社受理與組合報價分兩個交易。只消費本入口的合成詢價，不接受外來供應結果。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from db.repository import full_v1, outbox_inbox_repository, work_repository
from services.agency import service
from .offers import offers

REQUEST = "OfflineAgencyInquiryRequested"


def enqueue(conn, store, customer, party, now, demand_revision):
    wid = str(uuid4())
    work_repository.create_work(
        conn, tenant_id=store["store"], work_id=wid, case_id=store["case"], work_type="BOOKING",
        objective="旅行社五項組合詢價", principal=dict(customer), completion_contract_version="v1",
        completion_conditions=[dict(condition_id="itinerary", description="逐項核實供應與通知", satisfied=False)])
    outbox_inbox_repository.append_outbox_event(
        conn, tenant_id=store["store"], event_id=str(uuid4()), aggregate_type="OfflineAgencyInquiry",
        aggregate_id=wid, sequence=1, event_type=REQUEST, schema_version="1.0",
        correlation_id=store["case"], occurred_at=now.isoformat(),
        payload=dict(party=party, demand_revision=demand_revision))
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
                        _record_reading(conn, reading, event)
                try:
                    service.process(conn, **scope, case_id=case, work_id=work, lead=timedelta(minutes=5),
                        issue=dict(catalog=catalog, requirements=requirements, party=payload["party"],
                                   demand_revision=payload.get("demand_revision"), deadline=deadline,
                                   policy_ref="offline-v1", reason="首次詢價", expected_revision=0))
                except service.StaleDemandError as exc:
                    _cancel_request(conn, scope, case, work, event, str(exc))
                    continue
            with full_v1.store_transaction(conn, **scope):
                outbox_inbox_repository.mark_outbox_published(conn, tenant_id=tenant, event_id=event)
    return len(requests)


def _record_reading(conn, reading, event):
    """同一來源只有一條版鏈。重新報價追加新讀值，不另開識別。"""
    source = reading.ref
    version, revision = conn.execute(
        """SELECT id::text,revision FROM source_version WHERE tenant_id=%s AND account_id=%s
           AND external_ref=%s AND purpose=%s ORDER BY revision DESC LIMIT 1""",
        (source["tenant_id"], source["account"]["id"], source["external_ref"], source["purpose"]),
    ).fetchone() or (str(uuid4()), 0)
    full_v1.record_source(conn, source, version_id=version, revision=revision + 1, fragment_ref=event,
                          confirmed=True, valid_until=reading.expires_at)


def _cancel_request(conn, scope, case, work, event, reason):
    """取消與結清同一交易。中斷後會整筆重做，不會留下未結清的已取消工作。"""
    args = dict(tenant_id=scope["tenant_id"], work_id=work)
    with full_v1.store_transaction(conn, **scope):
        service.lock_work(conn, scope["tenant_id"], case, work)
        current = work_repository.get_work(conn, **args)
        if current["status"] not in {"COMPLETED", "CANCELLED", "FAILED"}:
            cancelled = work_repository.update_work_status(
                conn, **args, expected_revision=current["revision"], new_status="CANCELLED",
                cancellation={"reason": reason})
            work_repository.append_work_event(
                conn, **args, event_type="work.cancelled", schema_version="1.0", payload={"reason": reason},
                occurred_at=conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat(),
                causation_id=event, correlation_id=case, resource_revision=cancelled["revision"])
        outbox_inbox_repository.mark_outbox_published(conn, tenant_id=scope["tenant_id"], event_id=event)


def _observe_supplier(url, store, view, item, *, send):
    """send 為否時只查核原操作鍵的既有紀錄，查無紀錄即回傳 None，不建立新詢價。"""
    from connectors.idempotency import request_hash
    from connectors.mocks.account import MockAccount
    from connectors.mocks.services import Offer, SupplierMock
    from connectors.types import Pending, Succeeded
    from .provider import journal
    from .runtime import ACTOR
    from db.repository import db

    tenant = store["store"]
    package, result = view["package"], view["results"][item]
    work = package["binding"]["work_id"]
    offer = package["lines"][item]["offer"]
    key, supplier = result["operation"], result["supplier"]
    external = offer["inventory_source"]["external_ref"]
    now = datetime.now(timezone.utc).isoformat()

    def contact():
        price = Offer(int(offer["unit_price_minor_units"]), offer["currency"], "v1", offer["expires_at"])
        source = SupplierMock(MockAccount(tenant, supplier, now), {external: price})
        if not isinstance(source.request(tenant, key, external, price.revision, now), Pending):
            raise ValueError("分項報價失效")
        source.respond(tenant, key, True, now)
        verified = source.lookup(tenant, "supplier.request", key)
        if (not isinstance(verified, Succeeded) or verified.data != dict(service=external, offer=price)
                or verified.source_revision != price.revision):
            raise ValueError("分項查核未通過")
        event = dict(event_id=str(uuid4()), item=item, kind="CONFIRMED", operation=key,
                     revision=result["revision"], evidence_id=str(uuid4()), quote_hash=request_hash(package))
        return dict(event=event, ref=verified.evidence_refs[0], observed=verified.observed_at,
                    revision=verified.source_revision)

    def check(conn):
        if not service.demand_is_current(conn, package):
            raise service.StaleDemandError

    proof = journal(url, tenant, supplier, "agency", key, package, contact if send else None, check)
    if not proof:
        return None
    event = proof["event"]
    with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
        conn.execute("SELECT id FROM work WHERE tenant_id=%s AND id=%s FOR UPDATE", (tenant, work))
        if not conn.execute("SELECT 1 FROM completion_evidence WHERE tenant_id=%s AND id=%s",
                            (tenant, event["evidence_id"])).fetchone():
            work_repository.create_completion_evidence(
                conn, tenant_id=tenant, work_id=work, evidence_id=event["evidence_id"],
                evidence_type="SUPPLY_CONFIRMED", environment="MOCK", external_ref=external,
                observed_at=proof["observed"], verifier_version="offline-v1", source_account=supplier,
                source_revision=proof["revision"], verified_at=datetime.now(timezone.utc).isoformat(),
                payload_ref=proof["ref"], payload_hash=request_hash(event))
    return event


def follow_up(url, store):
    """每輪處理一個待詢分項，保留部分確認。僅完成詢價工作，不代表出團或案件結案。"""
    from db.repository import db
    from .runtime import ACTOR
    tenant = store["store"]
    scope = dict(tenant_id=tenant, actor_id=ACTOR)
    with db.connect(url) as conn:
        with full_v1.store_transaction(conn, **scope):
            rows = conn.execute("""SELECT DISTINCT w.id::text FROM work w JOIN decision_request d
                ON (w.tenant_id,w.id)=(d.tenant_id,d.work_id) JOIN outbox_event o
                ON (o.tenant_id,o.aggregate_id)=(w.tenant_id,w.id)
                WHERE w.tenant_id=%s AND w.case_id=%s AND w.status='RUNNING' AND o.event_type=%s
                AND d.decision_type='AGENCY_QUOTE_APPROVAL' AND d.status='APPROVED'
                ORDER BY 1""", (tenant, store["case"], REQUEST)).fetchall()
        for (wid,) in rows:
            args = dict(**scope, case_id=store["case"], work_id=wid, lead=timedelta(minutes=5))
            view = service.process(conn, **args)
            # 改需求、撤回或報價到期後不再送出新詢價。已送出的分項仍須依原操作鍵查核並留存結果。
            send = view["state"].required_consent is None
            for item in [k for k, r in view["results"].items() if r["status"] == "REQUESTED"]:
                try:
                    event = _observe_supplier(url, store, view, item, send=send)
                except service.StaleDemandError:
                    break
                if event:
                    view = service.process(conn, **args, event=event)
                    break
            if any(r["status"] != "CONFIRMED" or not r.get("evidence_id") or r.get("change_evidence")
                   for r in view["results"].values()):
                continue
            _finish_inquiry(conn, scope, wid, view)


def _finish_inquiry(conn, scope, wid, view):
    tenant = scope["tenant_id"]
    args = dict(tenant_id=tenant, work_id=wid)
    with full_v1.store_transaction(conn, **scope):
        service.lock_work(conn, tenant, view["package"]["binding"]["case_id"], wid)
        work = work_repository.get_work(conn, **args)
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        events = work_repository.list_work_events(conn, **args)
        current = [e["payload"] for e in events if e["event_type"] == service.PACKAGE][-1]
        if (work["status"] != "RUNNING" or current["decision"] != view["decision_id"]
                or len([e for e in events if e["event_type"] == service.RESULT]) != len(view["history"])
                or not service._consent(conn, work, current["package"], current["decision"], now)
                or any(work_repository.list_outstanding_obligations(conn, **args).values())):
            return
        refs = [dict(tenant_id=tenant, id=r["evidence_id"]) for r in view["results"].values()]
        if len(refs) != len(current["package"]["lines"]) or len({r["id"] for r in refs}) != len(refs):
            return
        conditions = work["completion_conditions"]
        if [c["condition_id"] for c in conditions] != ["itinerary"]:
            return
        verifying = work_repository.update_work_status(conn, **args, expected_revision=work["revision"],
            new_status="VERIFYING", completion_conditions=[dict(conditions[0], satisfied=True)])
        record = dict(evidence_refs=refs, verifier_version="offline-v1", completed_at=now,
                      completion_contract_version=work["completion_contract_version"])
        work_repository.update_work_status(conn, **args, expected_revision=verifying["revision"],
            new_status="COMPLETED", completion_record=record)
        work_repository.append_work_event(conn, **args, event_type="work.completed", schema_version="1.0",
            payload={"completion_record": record}, occurred_at=now)
