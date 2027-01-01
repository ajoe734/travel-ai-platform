"""從同店 Work 回到案件。案件關聯與工作證據分開投影。"""
import json
from uuid import UUID

from db.repository import billing_repository, ops_repository, remedy_repository, voice_repository
from services.authorization.temporal import is_at_or_before
from services.insights.workflow import review_improvement_effect
from connectors.idempotency import request_hash
from services.fulfillment.service import FulfillmentService
from services.fulfillment.quote_availability import Unavailable
from services.workbench.errors import VersionConflictError, WorkNotFoundError
from .http import InvalidApplicationRequest, _HttpError
from .offers import KINDS, inquire, offers, refresh


def _responsible_kind(actor):
    if (isinstance(actor, dict) and isinstance(actor.get("actor_id"), str) and actor["actor_id"].strip()
            and actor.get("actor_kind") in ("AI_AGENT", "EMPLOYEE", "HUMAN_MERCHANT", "SYSTEM")):
        return actor["actor_kind"]
    return None


def _followup_action(plan, call_status, now):
    if plan == {"mode": "IN_SESSION_ONLY"}:
        return "ORIGINAL_CALL" if call_status == "ACTIVE" else "WAIT_FOR_RECONTACT"
    if (plan.get("mode") not in ("CALLBACK", "MESSAGE")
            or not all(isinstance(plan.get(k), str) and plan[k].strip()
                       for k in ("contact_ref", "grant_ref", "expires_at"))):
        return None
    try:
        return "EXPIRED" if is_at_or_before(plan["expires_at"], now.isoformat()) else "RECHECK_PERMISSION"
    except (ValueError, OverflowError):
        return None


def _transfer_followup(conn, tenant, view):
    """首事件只作歷史安排。以原轉接和通話核對，絕不傳出聯絡、授權或原文。"""
    work, case = view["work_id"], view["case_id"]
    recheck = {"next_action": "RECHECK"}
    binding = conn.execute("""
        SELECT t.session_id::text,s.case_id::text,t.status,t.provider_result_ref,c.case_type,c.status,
               c.demand_revision,w.principal,e.correlation_id::text,e.causation_id::text,clock_timestamp()
        FROM voice_transfer t JOIN voice_session s ON (s.tenant_id,s.id)=(t.tenant_id,t.session_id)
        JOIN work w ON (w.tenant_id,w.id)=(t.tenant_id,t.id)
        JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
        JOIN work_event e ON (e.tenant_id,e.work_id)=(w.tenant_id,w.id) AND e.sequence=1
        WHERE t.tenant_id=%s AND t.id=%s AND w.completion_contract_version='voice-followup.v1'
          AND e.schema_version='1' AND e.resource_revision=1 AND jsonb_typeof(e.payload)='object'
          AND NOT EXISTS (SELECT 1 FROM outbox_event o WHERE (o.tenant_id,o.aggregate_id)=(t.tenant_id,t.id)
                          AND o.aggregate_type='VoiceTransfer' AND o.event_type='VoiceTransferConnected')
    """, (tenant, work)).fetchone()
    if not binding:
        return recheck
    session, original_case, status, provider, kind, case_status, demand, principal, correlation, cause, now = binding
    if original_case != case or correlation not in (session, None) or cause not in (work, None):
        raise PermissionError
    if status != "FAILED" or not correlation or not cause:
        return recheck
    saved = voice_repository.get_transfer_followup(conn, tenant_id=tenant, transfer_id=work)
    if not saved:
        return recheck
    actor, plan, reason = saved.get("responsible"), saved.get("reply_plan"), saved.get("reason")
    scope = dict(tenant_id=tenant, case_id=case, work_id=work, session_id=session)
    expected = dict(scope, transfer_id=work)
    for item in (saved, actor, plan, view["owner"]):
        if isinstance(item, dict) and any(k in item and item[k] != v for k, v in expected.items()):
            raise PermissionError
    call = next((row for row in view["voice"] if row["id"] == session), None)
    responsible = _responsible_kind(actor)
    step = saved.get("next_step")
    if (not call or not {"transfer_id", "case_id", "session_id", "provider_result_ref"} <= saved.keys()
            or saved.get("work_status") != view["work_status"] or saved.get("case_type") != kind
            or reason not in ("NO_ON_DUTY", "TRANSFER_FAILED") or saved["provider_result_ref"] != provider
            or reason == "NO_ON_DUTY" and provider is not None
            or not responsible or actor != principal or not isinstance(plan, dict)
            or not isinstance(step, dict) or not isinstance(step.get("summary"), str) or not step["summary"].strip()):
        return recheck
    action = _followup_action(plan, call["status"], now)
    if not action:
        return recheck
    if action != "EXPIRED" and (
        case_status != "OPEN" or view["work_status"] != "RUNNING" or actor != view["owner"]
        or type(saved.get("demand_revision")) is not int or saved["demand_revision"] != demand
        or type(saved.get("owner_revision")) is not int or saved["owner_revision"] != view["owner_revision"]
    ):
        action = "RECHECK_CASE"
    return dict(scope, reason=reason, responsible_kind=responsible, mode=plan["mode"], next_action=action)


def trace(conn, tenant, work_id):
    row = conn.execute("""
        SELECT w.case_id,w.status,w.revision,c.owner_revision,c.current_owner,w.objective,w.work_type
        FROM work w JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
        WHERE w.tenant_id=%s AND w.id=%s
    """, (tenant, work_id)).fetchone()
    if not row:
        raise WorkNotFoundError("查無工作")
    case, status, revision, owner_revision, owner, objective, work_type = row
    args = dict(tenant=tenant, case=case, work=work_id)

    def rows(query):
        return [r[0] for r in conn.execute("SELECT to_jsonb(item) FROM (" + query + ") item", args)]

    segments = rows("""SELECT DISTINCT ON (id) id,revision,status,evidence_id,supplier_id,
                       source_version_id,source_version_revision,quote_id
                       FROM supply_item WHERE tenant_id=%(tenant)s AND case_id=%(case)s
                       AND work_id=%(work)s ORDER BY id,revision DESC""")
    notes = rows("""SELECT id,channel,status,required_for_completion,evidence_id FROM notification_condition
                    WHERE tenant_id=%(tenant)s AND work_id=%(work)s ORDER BY id""")
    incomplete = status == "PARTIAL" or any(s["status"] != "CONFIRMED" or not s["evidence_id"] for s in segments) or any(
        n["required_for_completion"] and (n["status"] != "DELIVERED" or not n["evidence_id"]) for n in notes)
    confirmed = sum(s["status"] == "CONFIRMED" and bool(s["evidence_id"]) for s in segments)
    partial = 0 < confirmed < len(segments)
    tasks = rows("""SELECT id,operation,status,business_key,
                    request_snapshot->>'channel' AS channel FROM execution_task
                    WHERE tenant_id=%(tenant)s AND work_id=%(work)s ORDER BY id""")
    for task in tasks:
        audit = ops_repository.assemble_trace(conn, tenant_id=tenant, task_id=task["id"])
        if audit is None:
            raise WorkNotFoundError("查無原執行紀錄")
        task["observations"] = audit["attempt_observations"]
    proposals = rows("""SELECT id,work_id,status,revision,cost_impact,shared_resource_impact
                        FROM change_proposal WHERE tenant_id=%(tenant)s AND case_id=%(case)s
                        AND work_id=%(work)s ORDER BY id""")
    for proposal in proposals:
        proposal["effect"] = review_improvement_effect(
            conn, tenant_id=tenant, proposal_id=proposal["id"], revision=proposal["revision"],
            now=conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat())
    refunds = rows("""SELECT r.id,r.payment_id,r.state,r.currency,r.amount_minor_units,
                      n.state AS notification,n.evidence AS notification_evidence
                      FROM refund r JOIN payment p ON (p.tenant_id,p.id)=(r.tenant_id,r.payment_id)
                      JOIN order_record o ON (o.tenant_id,o.id)=(p.tenant_id,p.order_id)
                      LEFT JOIN remedy_notification n ON (n.tenant_id,n.remedy_action_id)=(r.tenant_id,r.remedy_action_id)
                        AND r.id=r.remedy_action_id AND n.business_key='result:'||r.remedy_action_id::text
                      WHERE o.tenant_id=%(tenant)s AND o.case_id=%(case)s ORDER BY r.id""")
    for refund in refunds:
        refund["notification"] = remedy_repository.result_notification_state(
            refund["notification"], refund.pop("notification_evidence"))
    view = dict(
        supply_label="部分確認" if partial else ("全部確認" if confirmed else "未確認") if segments else None,
        impacts={s["id"]: "尚未確認，須查核銜接與取消條件" for s in segments if s["status"] != "CONFIRMED"},
        completed=status == "COMPLETED" and not incomplete,
        decisions=rows("""SELECT id,revision,status,decision_type,expires_at FROM decision_request
                          WHERE tenant_id=%(tenant)s AND work_id=%(work)s ORDER BY id,revision"""),
        work_id=work_id, case_id=str(case), work_status=status, work_type=work_type, objective=objective,
        revision=revision, owner_revision=owner_revision, owner=owner, segments=segments, notifications=notes,
        view_state="PARTIAL" if incomplete else "READY",
        conversations=rows("""SELECT conversation_id FROM case_conversation
                              WHERE tenant_id=%(tenant)s AND case_id=%(case)s ORDER BY conversation_id"""),
        voice=rows("""SELECT id,status FROM voice_session WHERE tenant_id=%(tenant)s
                      AND case_id=%(case)s ORDER BY created_at,id"""),
        orders=rows("""SELECT id,quote_id,status,supplier_booking_status,payment_status,total_currency,
                       total_amount_minor_units FROM order_record WHERE tenant_id=%(tenant)s
                       AND case_id=%(case)s ORDER BY id"""),
        payments=rows("""SELECT p.id,p.order_id,p.currency,p.captured_amount_minor_units,p.refunded_amount_minor_units
                         FROM payment p JOIN order_record o ON (o.tenant_id,o.id)=(p.tenant_id,p.order_id)
                         WHERE o.tenant_id=%(tenant)s AND o.case_id=%(case)s ORDER BY p.id"""),
        refunds=refunds,
        settlements=rows("""SELECT s.id,s.order_id,s.refund_id,s.entry_kind,s.amount_minor_units,s.currency
                            FROM settlement_entry s JOIN order_record o ON (o.tenant_id,o.id)=(s.tenant_id,s.order_id)
                            WHERE o.tenant_id=%(tenant)s AND o.case_id=%(case)s ORDER BY s.id"""),
        costs=rows("""SELECT id,order_id,cost_kind,outcome,cost_status FROM operational_cost_record
                      WHERE tenant_id=%(tenant)s AND case_id=%(case)s ORDER BY id"""),
        complaints=rows("""SELECT id,order_id,status,verification_state FROM complaint
                           WHERE tenant_id=%(tenant)s AND case_id=%(case)s ORDER BY id"""),
        fees=rows("""SELECT id,usage_kind,amount_minor_units::text AS amount_minor_units,currency,currency_scale_ref,
                     evidence->>'source_id' AS source_id
                     FROM business_fee_charge WHERE tenant_id=%(tenant)s AND
                     (business_key='result:WORK_COMPLETED:'||%(work)s::uuid::text OR business_key IN
                     (SELECT 'result:NOTIFICATION_DELIVERED:'||id::text FROM notification_condition
                      WHERE tenant_id=%(tenant)s AND work_id=%(work)s)) ORDER BY id"""),
        improvements=proposals,
        recovery=[item for item in ops_repository.recovery_backlog(conn, tenant_id=tenant)
                  if item["work_id"] == work_id],
        publications=rows("""SELECT p.id,p.channel,p.status,p.observed_version,p.desired_version
                             FROM channel_publication p JOIN service_version v
                             ON (v.tenant_id,v.id)=(p.tenant_id,p.service_version_id)
                             JOIN approval_record a ON (a.tenant_id,a.id)=(v.tenant_id,v.approval_id)
                             JOIN decision_request d ON (d.tenant_id,d.id)=(a.tenant_id,a.decision_id) AND d.revision=a.reviewed_revision
                             WHERE d.tenant_id=%(tenant)s AND d.work_id=%(work)s ORDER BY p.id"""),
        tasks=tasks,
        events=rows("""SELECT sequence,event_type,schema_version,correlation_id FROM work_event
                       WHERE tenant_id=%(tenant)s AND work_id=%(work)s
                         AND event_type<>'work.notification_attention' ORDER BY sequence"""),
        evidence=rows("""SELECT id,task_id,evidence_type,external_ref,source_revision FROM completion_evidence
                         WHERE tenant_id=%(tenant)s AND work_id=%(work)s
                           AND evidence_type<>'CHANNEL_PUBLICATION_MANUAL_REPORT' ORDER BY id"""),
    )
    if work_type == "VOICE_TRANSFER_FOLLOWUP":
        view["transfer_followup"] = _transfer_followup(conn, tenant, view)
        role = _responsible_kind(owner)
        view["owner"] = {"actor_kind": role} if role else None
    return view


class Journey:
    def __init__(self, repository, store):
        self.repository, self.store = repository, store

    def __call__(self, context, work_id, action, body, key):
        tenant, actor = context.tenant_id, context.actor["actor_id"]
        if tenant != self.store["store"]:
            raise PermissionError
        try:
            if str(UUID(work_id)) != work_id:
                raise ValueError
        except ValueError:
            raise InvalidApplicationRequest("工作識別無效") from None
        with self.repository.short_tx(tenant) as conn:
            if action != "trace" and not conn.execute(
                """SELECT 1 FROM store_membership WHERE tenant_id=%s AND actor_id=%s
                   AND store_role IN ('MANAGER','OPERATOR')""", (tenant, actor)
            ).fetchone():
                raise PermissionError
            if action == "trace":
                return dict(trace(conn, tenant, work_id), synthetic_intake=work_id == self.store["work"])
            if work_id != self.store["work"]:
                raise WorkNotFoundError("非合成行程")
            if action not in {"call", "end", "text", "complain"}:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未組裝案件服務")
            _, _, _, _, now = _open(conn, tenant, work_id, self.store["case"])
            binding, digest, prior = _request(conn, tenant, actor, "dev.journey." + action, work_id, body, key)
            if prior:
                return prior
            from .channels import apply
            receipt = apply(conn, self.store, context, action, body, key, now)
            return _save(conn, binding, digest, receipt)


def _open(conn, tenant, work, case=None):
    row = conn.execute("""SELECT c.id::text,c.owner_revision,c.demand_revision,w.principal,clock_timestamp()
        FROM work w JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
        WHERE w.tenant_id=%s AND w.id=%s AND c.status='OPEN' AND w.status='RUNNING'
        FOR UPDATE OF c,w""", (tenant, work)).fetchone()
    if not row or (case is not None and case != row[0]):
        raise WorkNotFoundError("無可接續案件")
    return row


def _request(conn, tenant, actor, operation, work, body, key):
    if not key.strip() or len(key) > 128:
        raise InvalidApplicationRequest("寫入需要 Idempotency-Key")
    binding = tenant, actor, operation, key
    digest = request_hash(dict(work_id=work, body=body))
    # 同一請求鍵可能同時指向兩個不同案件，案件列鎖本身無法排除此競爭。
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("journey:" + request_hash(binding),))
    prior = conn.execute("""SELECT request_hash,response_snapshot FROM idempotency_key_record
        WHERE tenant_id=%s AND actor_id=%s AND operation=%s AND idempotency_key=%s""", binding).fetchone()
    if prior and prior[0] != digest:
        raise InvalidApplicationRequest("同一請求識別內容不一致")
    return binding, digest, prior and prior[1]


def _save(conn, binding, digest, receipt):
    conn.execute("""INSERT INTO idempotency_key_record
        (tenant_id,actor_id,operation,idempotency_key,request_hash,response_snapshot)
        VALUES (%s,%s,%s,%s,%s,%s)""", (*binding, digest, json.dumps(receipt)))
    return receipt


def intake(booking, context, work, action, body, key):
    tenant, actor, store = context.tenant_id, context.actor["actor_id"], booking.store
    if (action not in ("book", "inquire") or set(body) != {"requirements", "party_size"}
            or not isinstance(body["requirements"], str) or not body["requirements"].strip()
            or len(body["requirements"]) > 128):
        raise InvalidApplicationRequest("需要指定方案及人數")
    product, party = body["requirements"], body["party_size"]
    if type(party) is not int or not 1 <= party <= 100:
        raise InvalidApplicationRequest("人數必須為 1 至 100")
    if store and product not in (*KINDS, "agency"):
        raise InvalidApplicationRequest("需要指定方案及人數")
    if not store and product == "agency":
        raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "須使用已指派的確切方案")
    if store and work != store["work"]:
        raise WorkNotFoundError("非合成行程")

    def current(conn):
        booking.authorize(conn, context, work, action)
        case, owner, demand, principal, now = _open(conn, tenant, work, store and store["case"])
        if store:
            from .runtime import TRAVELER, require_traveler
            require_traveler(conn, store, work)
            principal = TRAVELER
        return (case, owner, demand, principal), now

    def resolve(conn):
        route = booking.route(conn, context, work, action, product, party)
        channel = booking.link(conn, context, route.binding, action, work, case, principal, work)
        if route.attribution_kind not in {"DIRECT_CUSTOMER", "CHANNEL_CUSTOMER", "ORIGINAL_CUSTOMER"}:
            raise PermissionError
        return route, channel

    def verify(conn):
        if current(conn)[0] != original:
            raise VersionConflictError("案件已改變，須重新詢價")
        return resolve(conn)[0]

    def request(conn):
        if action == "book":
            operation = "dev.journey.book" if store else "journey.book"
            return _request(conn, tenant, actor, operation, work, body, key)
        return None, None, None

    def submit(conn, now, catalog, requirements, deadline, attribution, channel, binding, digest):
        board = inquire(catalog, tenant, requirements, party, now.isoformat(), deadline)
        if action == "inquire":
            return board
        if board["status"] != "QUOTED":
            raise InvalidApplicationRequest("無法依指定來源報價")
        if product == "agency":
            from .packages import enqueue
            receipt = enqueue(conn, store, principal, party, now, demand)
        else:
            result = FulfillmentService(None, catalog=catalog).accept_order(
                conn, tenant_id=tenant, case_id=case, product_id=product, party_size=party,
                principal=dict(principal), decision_expires_at=board["expires_at"], now=now.isoformat(),
                expected_owner_revision=owner, expected_demand_revision=demand)
            receipt = dict(work_id=str(result["work"]["id"]), status=result["work"]["status"],
                           order_id=str(result["order"]["id"]), decision_id=result["decision_id"],
                           quote_id=str(result["quote"]["id"]))
            billing_repository.record_order_attribution(
                conn, tenant_id=tenant, order_id=receipt["order_id"], attribution_kind=attribution,
                source_channel=channel, source_customer_ref=principal["actor_id"],
                evidence={"case_id": case, "quote_id": receipt["quote_id"]}, attributed_at=now.isoformat())
        return _save(conn, binding, digest, receipt)

    with booking.repository.short_tx(tenant) as conn:
        original, now = current(conn)
        case, owner, demand, principal = original
        if not store:
            route, channel = resolve(conn)
        binding, digest, prior = request(conn)
        if prior:
            return prior
        if store:
            catalog, requirements, deadline = offers(store, now, booking.source.currency)
            selected = requirements if product == "agency" else {product: requirements[product]}
            return submit(conn, now, catalog, selected, deadline, "DIRECT_CUSTOMER", "DIRECT", binding, digest)

    try:
        catalog, before = refresh(booking.repository, tenant, route, verify)
        with booking.repository.short_tx(tenant) as conn:
            if verify(conn).snapshot(tenant) != before:
                raise VersionConflictError("來源已改變，須重新詢價")
            binding, digest, prior = request(conn)
            if prior:
                return prior
            now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
            return submit(conn, now, catalog, {product: route.requirement}, route.request.decision_expiry,
                          route.attribution_kind, channel, binding, digest)
    except Unavailable as exc:
        raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "指定來源暫時無法報價") from exc
