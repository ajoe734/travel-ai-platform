"""同一 Work 一條組合報價鏈。所有寫入共用據點交易及 Work 列鎖。"""
from uuid import NAMESPACE_URL, uuid5

from connectors.idempotency import request_hash
from db.repository import approval_repository as approvals, execution_repository, full_v1
from db.repository import fulfillment_repository, work_repository
from services.authorization.canonical_json import payload_hash
from services.authorization.temporal import parse_timestamp
from services.agency import hold_followup as holds
from services.agency.itinerary_state import Scope
from services.agency.package import compose, detail, impacts
from services.fulfillment.booking_authority import booking_demand_is_current

PACKAGE = "AgencyQuoteIssued"
RESULT = "AgencyObservation"
SUPPLY = {"CONFIRMED", "HELD", "CANCELLED", "DECLINED", "EXPIRED", "PENDING", "UNKNOWN"}
CHANGES = {"FLIGHT_CHANGED", "WEATHER_CANCELLED", "CANCELLED"}
FACTS = {"IMPACT_VERIFIED", "CONTACT_SENT", "VERBAL", "FULFILLED", "PAYMENT", "VOUCHER", "PROMISED"}


class StaleDemandError(ValueError):
    """受理或報價後需求已改版，或舊紀錄沒有可用的版本。只能重新報價，不能重試。"""

    def __init__(self):
        super().__init__("需求已變更或缺少版本，須重新報價")


def _id(*parts):
    return str(uuid5(NAMESPACE_URL, "agency:" + request_hash(parts)))


def lock_work(conn, tenant_id, case_id, work_id):
    """授權、案件、Work 依序上鎖。真人接手先鎖案件再寫 Work，次序相反會互等。"""
    approvals.lock_authority(conn, tenant_id)
    conn.execute("SELECT 1 FROM case_record WHERE tenant_id=%s AND id=%s FOR SHARE", (tenant_id, case_id))
    if not conn.execute("""SELECT 1 FROM work WHERE tenant_id=%s AND case_id=%s AND id=%s
                           AND work_type='BOOKING' FOR UPDATE""", (tenant_id, case_id, work_id)).fetchone():
        raise PermissionError("無此案件工作")


def demand_is_current(conn, package):
    """共用訂位的版本判定，並持有案件共享鎖到交易結束。"""
    binding = package["binding"]
    return booking_demand_is_current(conn, binding["tenant_id"], dict(
        case_id=binding["case_id"], demand_revision=package.get("demand_revision")))


def _source(conn, ref):
    row = conn.execute("""
        SELECT v.id, v.revision FROM source_version v JOIN source_account a
          ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
        WHERE v.tenant_id=%s AND a.source_id=%s AND v.account_id=%s AND v.external_ref=%s
          AND v.purpose=%s AND v.source_revision=%s AND v.observed_at=%s
          AND v.confirmed AND v.usage='ACTIVE'
          AND (v.valid_until IS NULL OR v.valid_until>statement_timestamp())
          AND NOT EXISTS (SELECT FROM source_version n WHERE n.tenant_id=v.tenant_id
                          AND n.id=v.id AND n.revision>v.revision)
        """, (ref["tenant_id"], ref["source"]["id"], ref["account"]["id"], ref["external_ref"],
              ref["purpose"], ref["source_revision"], ref["observed_at"])).fetchone()
    if not row:
        raise ValueError("來源已失效或不屬本據點")
    return str(row[0]), row[1]


def _append(conn, work, kind, payload, now):
    work_repository.append_work_event(conn, tenant_id=work["tenant_id"], work_id=work["id"],
                                      event_type=kind, schema_version="1.0", payload=payload,
                                      occurred_at=now, correlation_id=work["case_id"])


def _supply(conn, package, item, result):
    binding = package["binding"]
    full_v1.append_supply(
        conn, tenant_id=binding["tenant_id"], work_id=binding["work_id"], case_id=binding["case_id"],
        supplier_id=result["supplier"], item_id=result["id"], revision=result["revision"],
        source_version_id=result["source_id"], source_version_revision=result["source_revision"],
        quote_id=result["snapshot"], quote_revision=result["quote_revision"], status=result["status"],
        evidence_id=result.get("evidence_id"), hold_until=result.get("hold_until"),
        external_ref=package["lines"][item]["offer"]["inventory_source"]["external_ref"])


def _issue(conn, work, previous, results, now, catalog, requirements, party, deadline,
           policy_ref, reason, expected_revision, demand_revision):
    tenant, case, wid = work["tenant_id"], work["case_id"], work["id"]
    if expected_revision != (previous["revision"] if previous else 0):
        raise ValueError("報價版本已更新")
    if not booking_demand_is_current(conn, tenant, dict(case_id=case, demand_revision=demand_revision)):
        raise StaleDemandError
    scope = Scope(tenant, wid, _id(tenant, case, wid))
    package = compose(catalog, scope, case, requirements, party, now, deadline,
                      demand_revision=demand_revision, policy_ref=policy_ref, reason=reason, previous=previous)
    for item, line in package["lines"].items():
        offer = line["offer"]
        _source(conn, offer["price_source"])
        source_id, revision = _source(conn, offer["inventory_source"])
        snapshot = _id(scope.quote_id, package["revision"], item)
        fulfillment_repository.create_quote_snapshot(
            conn, tenant_id=tenant, quote_id=snapshot, case_id=case, content=line,
            content_hash=request_hash(line), total_amount_minor_units=offer["total_amount_minor_units"],
            total_currency=offer["currency"], total_currency_scale_ref=offer["currency_scale_ref"],
            expires_at=offer["expires_at"])
        old = results.get(item)
        if old:
            results[item] = old = old.copy()
            old.pop("PROMISED", None)  # 舊承諾保留在原版事件，不繼承到新版本。
            before = previous["lines"][item]
            if old["status"] in {"REQUESTED", "PENDING", "UNKNOWN", "HELD"}:
                # 新結果對應目前的完整報價，原查核與跟催仍使用同一操作鍵。
                old.update(snapshot=snapshot, quote_revision=package["revision"],
                           source_id=source_id, source_revision=revision)
            if before == line:
                continue
            if old["status"] not in {"DECLINED", "CANCELLED", "EXPIRED"}:
                if (before["offer"]["product_id"] != offer["product_id"]
                        or before["offer"]["inventory_source"]["account"] != offer["inventory_source"]["account"]
                        or before["offer"]["inventory_source"]["external_ref"] != offer["inventory_source"]["external_ref"]
                        or before["offer"]["party_size"] != party
                        or before["offer"]["terms"] != offer["terms"]
                        or before["detail"] != line["detail"]):
                    raise ValueError("先查核原安排，再更換供應")
                # 既有接受只對應原供應安排，保留其原快照與操作鍵。
                continue
        supplier = offer["inventory_source"]["account"]["id"]
        new_id = _id(snapshot, supplier)
        results[item] = dict(id=new_id, supplier=supplier, source_id=source_id,
                             source_revision=revision, snapshot=snapshot, revision=1,
                             quote_revision=package["revision"],
                             operation="agency.inquiry:" + new_id, status="REQUESTED")
        # DECLINED、EXPIRED 改由新詢價接續時，同供應商沿用原分段版鏈。
        if old and old["supplier"] == supplier:
            results[item].update(id=old["id"], revision=old["revision"] + 1)
        elif old and old["status"] != "CANCELLED":
            raise ValueError("跨供應商替代前須核實舊段已取消")
        _supply(conn, package, item, results[item])
    decision = _id(scope.quote_id, package["revision"])
    approvals.create_decision_request(
        conn, tenant_id=tenant, work_id=wid, decision_id=decision, revision=1,
        decision_type="AGENCY_QUOTE_APPROVAL", requested_role="CUSTOMER",
        options=[{"option_id": "approve", "description": "接受組合報價"},
                 {"option_id": "decline", "description": "不同意"}],
        display_payload=package, payload_hash=payload_hash(package),
        target_revision=package["revision"], expires_at=package["expires_at"])
    _append(conn, work, PACKAGE, dict(package=package, results=results, decision=decision), now)
    return package, decision


def _travel_change(kind, status):
    # 拒絕或到期後的核實結清只解除舊詢價責任。
    return kind in CHANGES and not (kind == "CANCELLED" and status in {"DECLINED", "EXPIRED"})


def apply_result(package, results, event):
    """只接受已驗證的事實。重播去重、證據與儲存在交易邊界處理。"""
    item, kind = event["item"], event["kind"]
    result = results[item].copy()
    if type(event["revision"]) is not int or not event["evidence_id"].strip():
        raise ValueError("無效分項版本或證據")
    if (kind not in SUPPLY | FACTS | CHANGES or event["operation"] != result["operation"]
            or event["revision"] != result["revision"] or event["quote_hash"] != request_hash(package)):
        raise ValueError("事件不屬目前組合或分項")
    if (kind == "HELD") != (event.get("hold_until") is not None):
        raise ValueError("保留期限不符")
    if kind == "HELD":
        parse_timestamp(event["hold_until"])
    status = result["status"]
    if kind in SUPPLY or kind == "WEATHER_CANCELLED":
        if status == "CANCELLED" or (
            status in {"DECLINED", "EXPIRED"} and kind != "CANCELLED"
        ) or (
            status == "CONFIRMED" and kind not in {"CANCELLED", "WEATHER_CANCELLED"}
        ) or (status == "UNKNOWN" and (not (event.get("lookup_ref") or "").strip() or kind == "PENDING")):
            raise ValueError("不可覆寫已知結果或跳過查核")
        result.pop("contact_at_hold", None)
        if kind == "HELD":
            result["contact_at_hold"] = bool(result.get("contact"))
        result.update(status="CANCELLED" if kind == "WEATHER_CANCELLED" else kind,
                      revision=result["revision"] + 1, hold_until=event.get("hold_until"),
                      evidence_id=None if kind in {"PENDING", "UNKNOWN"} else event["evidence_id"])
    elif kind in FACTS:
        if kind == "IMPACT_VERIFIED":
            if not result.get("change_evidence") or event.get("change_ref") != result["change_evidence"]:
                raise ValueError("查核不屬目前異動")
            del result["change_evidence"]
        if kind in {"FULFILLED", "PROMISED"} and status != "CONFIRMED":
            raise ValueError("供應未確認")
        result["contact" if kind == "CONTACT_SENT" else kind] = event["evidence_id"]
    if _travel_change(kind, status):
        result["change_evidence"] = event["evidence_id"]
    return result


def _observe(conn, work, package, results, event, now, consent):
    item, kind = event["item"], event["kind"]
    result = apply_result(package, results, event)
    if kind == "PROMISED":
        if not consent or any(r["status"] != "CONFIRMED" or r.get("change_evidence") for r in results.values()):
            raise ValueError("缺少本版旅客同意或完整供應確認")
        for line in package["lines"].values():
            _source(conn, line["offer"]["price_source"])
            _source(conn, line["offer"]["inventory_source"])
    travel_change = _travel_change(kind, results[item]["status"])
    if travel_change and not event.get("channel", "").strip():
        raise ValueError("缺少異動通知渠道")
    evidence_type = "SUPPLY_" + result["status"] if kind in SUPPLY | {"WEATHER_CANCELLED"} else kind
    ref = package["lines"][item]["offer"]["inventory_source"]["external_ref"]
    if not conn.execute("""
        SELECT 1 FROM completion_evidence e JOIN tenant t ON t.id=e.tenant_id
        WHERE e.tenant_id=%s AND e.work_id=%s AND e.id=%s AND e.evidence_type=%s
        AND e.external_ref=%s AND e.source_account=%s AND e.payload_hash=%s
        AND e.source_revision<>'' AND e.verifier_version<>'' AND e.observed_at<=e.verified_at
        AND e.verified_at<=%s AND e.environment=CASE WHEN t.environment='TEST' THEN 'MOCK'
                                                   ELSE t.environment END
        """, (work["tenant_id"], work["id"], event["evidence_id"], evidence_type, ref,
              result["supplier"], request_hash(event), now)).fetchone():
        raise ValueError("缺少同案分項核實證據")
    if result["revision"] != results[item]["revision"]:
        _supply(conn, package, item, result)
    payload = dict(event=event, result=result)
    if travel_change:
        payload["impacts"] = impacts(package, item)
        payload["affected_results"] = {key: results[key] for key in payload["impacts"]}
        key = "agency.change:" + request_hash([work["tenant_id"], work["id"], event["event_id"]])
        payload["notification"] = full_v1.queue_notification(
            conn, tenant_id=work["tenant_id"], work_id=work["id"], notification_id=_id(key),
            contract_version=work["completion_contract_version"], condition_id=key,
            required=True, business_key=key, channel=event["channel"], external_ref=event["event_id"])
    _append(conn, work, RESULT, payload, now)
    return payload


def _consent(conn, work, package, decision, now):
    if not demand_is_current(conn, package):
        return None
    tenant = work["tenant_id"]
    row = conn.execute("""SELECT id FROM approval_record WHERE tenant_id=%s AND decision_id=%s
                          AND reviewed_revision=1""", (tenant, decision)).fetchone()
    if not row:
        return None
    key = dict(tenant_id=tenant, approval_id=str(row[0]))
    approval = approvals.get_approval_record(conn, **key)
    request = approvals.get_decision_request(conn, tenant_id=tenant, decision_id=decision)
    if approval is None or request is None:
        return None
    subject = work["principal"]
    if (subject.get("actor_kind") == "CUSTOMER" and subject.get("actor_id")
            and approval["approved_by"] == subject and approval["verified_actor_ref"]
            and approval["policy_version"] == package["policy_ref"]
            and approval["payload_hash"] == payload_hash(package) == request["payload_hash"]
            and request["selected_option_id"] == "approve" and request["work_id"] == work["id"]
            and request["target_revision"] == package["revision"]
            and parse_timestamp(now) < parse_timestamp(package["expires_at"])
            and approvals.approval_is_effective(conn, now=now, **key)):
        return request_hash(package)
    return None


def _schedule(conn, work, state, results, now):
    """依各段風險點及到期點預排，執行前仍須用最新投影核對 is_actionable。"""
    origins = {i: row["operation"] for i, row in results.items()}
    wanted = {}
    for item, segment in state.segments.items():
        if segment.risk_at is None:
            continue
        for at in (segment.risk_at, segment.source.hold_until):
            if at == segment.risk_at and now >= segment.source.hold_until:
                continue
            for spec in holds.plan_work(state, case_id=work["case_id"], origins=origins, now=at):
                if spec.item == item:
                    wanted[spec.identity_key] = spec
    existing = execution_repository.list_tasks_for_work(
        conn, tenant_id=work["tenant_id"], work_id=work["id"])
    stale = []
    for task in existing:
        if task["operation"] in holds.HOLD_OPERATIONS and task["status"] != "CANCELLED":
            spec = holds.spec_from_task(task)
            if spec.identity_key in wanted:
                # 任務快照保存產生時的聯絡事實，事後送達不重建同一工作。
                del wanted[spec.identity_key]
            else:
                stale.append(spec)
    cancelled = holds.cancel_stale(conn, stale)
    for spec in stale:
        if spec.business_key in cancelled["cancelled"]:
            conn.execute("""UPDATE operation_schedule SET state='CANCELLED'
                            WHERE tenant_id=%s AND work_id=%s AND task_id=%s AND state='SCHEDULED'""",
                         (work["tenant_id"], work["id"], spec.task_id))
    for spec, task in zip(wanted.values(), holds.persist_work(conn, wanted.values()), strict=True):
        result = results[spec.item]
        conn.execute("""INSERT INTO operation_schedule
            (tenant_id,work_id,task_id,source_version_id,source_version_revision,due_at,state)
            VALUES (%s,%s,%s,%s,%s,%s,'SCHEDULED')
            ON CONFLICT (tenant_id,task_id) DO UPDATE SET due_at=EXCLUDED.due_at,state='SCHEDULED'""",
                     (work["tenant_id"], work["id"], task["id"], result["source_id"],
                      result["source_revision"], spec.run_at))
    due = holds.plan_work(state, case_id=work["case_id"], origins=origins, now=now)
    return cancelled, due


def read_itinerary(conn, *, tenant_id, work_id):
    """在原交易重播同據點、同工作事件。讀取不建立詢價、排程或同意。"""
    package = previous = decision = None
    results, history, snapshot_versions = {}, {}, {}
    for entry in work_repository.list_work_events(conn, tenant_id=tenant_id, work_id=work_id):
        data = entry["payload"]
        if entry["event_type"] == PACKAGE:
            previous, package = package, data["package"]
            results, decision = data["results"].copy(), data["decision"]
            for row in results.values():
                snapshot_versions.setdefault(row["snapshot"], package["revision"])
        elif entry["event_type"] == RESULT:
            fact = data["event"]
            history[fact["event_id"]] = data
            results[fact["item"]] = data["result"]
    # 舊事件未記錄快照版號，以該快照首次出現的組合版還原。
    results = {item: dict(row, quote_revision=snapshot_versions[row["snapshot"]])
               for item, row in results.items()}
    return package, previous, decision, results, history


def process(conn, *, tenant_id, actor_id, case_id, work_id, lead, issue=None, event=None):
    """可信後端入口。issue 為伺服器選定的詢價參數，event 為查核流程回傳的事實。"""
    if issue is not None and event is not None:
        raise ValueError("一次處理一項變更")
    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        lock_work(conn, tenant_id, case_id, work_id)
        key = dict(tenant_id=tenant_id, work_id=work_id)
        work = work_repository.get_work(conn, **key)
        if work is None:
            raise PermissionError("無此案件工作")
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        package, previous, decision, results, history = read_itinerary(conn, **key)
        closed = work["status"] in {"COMPLETED", "CANCELLED", "FAILED"}
        if issue is not None:
            if closed:
                raise ValueError("工作已結束")
            previous = package
            package, decision = _issue(conn, work, previous, results, now, **issue)
        if not package:
            raise ValueError("尚無組合報價")
        consent = _consent(conn, work, package, decision, now)
        if event is not None:
            eid = event["event_id"]
            if not eid.strip():
                raise ValueError("缺少事件識別")
            if eid in history:
                if request_hash(history[eid]["event"]) != request_hash(event):
                    raise ValueError("同一事件內容衝突")
            else:
                if closed:
                    raise ValueError("工作已結束")
                history[eid] = _observe(conn, work, package, results, event, now, consent)
                results[event["item"]] = history[eid]["result"]
        state, wake, _, _ = detail(package, results, now, lead, previous=previous, consent_hash=consent)
        cancelled, due = ({}, []) if closed else _schedule(conn, work, state, results, parse_timestamp(now))
        notifications = {str(nid): {"status": status, "evidence_id": str(proof) if proof else None}
                         for nid, status, proof in conn.execute(
                             """SELECT id,status,evidence_id FROM notification_condition
                                WHERE tenant_id=%s AND work_id=%s""", (tenant_id, work_id))}
        return dict(package=package, previous=previous, decision_id=decision, results=results,
                    history=history, state=state, next_wakeup=wake, stale=cancelled,
                    notifications=notifications, due=due,
                    completion_conditions=work["completion_conditions"])
