"""每渠道一筆 ExecutionTask。所有異動都在 StoreSession 的短交易內。"""
from uuid import uuid4

from db.repository import approval_repository, execution_repository as tasks, outbox_inbox_repository as outbox
from db.repository import publication_repository as repo, work_repository as works
from services.authorization.canonical_json import payload_hash
from services.source_context.service import order_terms
from .plan import requested, summarize, target
from .service import PublicationError, PublicationService, _assert_approval_integrity, _parse_instant


def event(ctx, task, kind, now, **payload):
    sequence = works.append_work_event(ctx.conn, tenant_id=ctx.tenant, work_id=task["work_id"],
        correlation_id=task["id"], event_type=kind, schema_version="1.0",
        payload=dict(payload, actor=str(ctx.actor), scope=str(ctx.scope.revision)), occurred_at=now.isoformat())

    # 分發端依 task、事件序號去重。只送引用，不複製內容、素材或交易條件。
    exception = (kind == "publication.result" and not payload.get("guard_rejected")
                 and task["request_snapshot"]["notify"] == "EXCEPTIONS"
                 and (payload.get("check") in ("DIFFERENT", "UNVERIFIED")
                      or payload.get("status") in ("UNKNOWN", "FAILED")
                      or (payload.get("reason") and not payload.get("attempt"))))
    if exception or kind == "publication.order_change":
        outbox.append_next_outbox_event(ctx.conn, tenant_id=ctx.tenant, event_id=str(uuid4()),
            aggregate_type="publication_schedule", aggregate_id=task["id"], correlation_id=task["work_id"],
            event_type="publication.exception" if exception else kind, schema_version="1.0",
            payload=dict(work_id=task["work_id"], task_id=task["id"], work_sequence=sequence),
            occurred_at=now.isoformat())


def latest(ctx, task, kind):
    return repo.last_channel_event(ctx.conn, ctx.tenant, task["work_id"], task["id"], kind)


def require_work(ctx, work_id, work):
    """排程與共用執行層重讀的 Work 都要符合原租戶及工作識別。"""
    if not work or work.get("tenant_id") != ctx.tenant or work.get("id") != work_id:
        raise PublicationError("SCHEDULE_CONFLICT")
    return work


def current_work(ctx, work_id):
    work = works.get_work(ctx.conn, tenant_id=ctx.tenant, work_id=work_id)
    return require_work(ctx, work_id, work)


def _source_work_id(ctx, row):
    """重播不能略過批准版本所綁定的據點與工作。"""
    source = row["content"].get("publication_sources")
    if (row.get("tenant_id") != ctx.tenant or not isinstance(source, dict)
            or source.get("tenant_id") != ctx.tenant
            or not isinstance(source.get("work_id"), str) or not source["work_id"].strip()):
        raise PublicationError("SCHEDULE_CONFLICT")
    return source["work_id"]


def prepare(ctx, **command):
    """同一交易將已批准提案的可寫與受限渠道全部接入排程。"""
    from services.insights import InsightService
    ctx.require("MANAGER", "OPERATOR")
    with ctx.conn.transaction():
        result = InsightService().create_and_prepare_publications(ctx.conn, tenant_id=ctx.tenant,
            publication_service=PublicationService(ctx), **command)
        ids = [i.publication_id for i in result["publication_intents"]]
        ids.extend(r["id"] for r in result["blocked_publications"])
        if not ids:
            raise PublicationError("CHANNEL_REQUIRED")
        return dict(service_version_id=result["service_version_id"],
                    tasks={pid: register(ctx, pid) for pid in ids})


def register(ctx, publication_id):
    """在 InsightService 完成提案批准後，以持久化分項 ID 註冊，可安全重播。"""
    ctx.require("MANAGER", "OPERATOR")
    conn, tenant = ctx.conn, ctx.tenant
    approval_repository.lock_authority(conn, tenant)
    row = repo.get_publication_service_version(conn, tenant_id=tenant, publication_id=publication_id)
    if not row:
        raise PublicationError("PUBLICATION_NOT_FOUND")
    work = _source_work_id(ctx, row)
    current_work(ctx, work)
    plan = target(row)
    operation = "publication.update" if plan["mode"] == "UPDATE" else "publication.read"
    existing = tasks.get_execution_task_by_business_key(conn, tenant_id=tenant,
        operation=operation, business_key=row["business_key"])
    if existing:
        if (existing["tenant_id"] != tenant or existing["work_id"] != work
                or existing["request_hash"] != payload_hash(plan)):
            raise PublicationError("SCHEDULE_CONFLICT")
        return existing["id"]
    if row["status"] not in ("NOT_STARTED", "BLOCKED"):
        raise PublicationError("ALREADY_DISPATCHED")
    now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    _assert_approval_integrity(conn, tenant_id=tenant, approval_id=row["approval_id"], now=now.isoformat(),
        service_id=row["service_id"], version=row["desired_version"], content=row["content"],
        base_version=row["base_version"], channel=row["channel"], account=row["connector_account_id"])
    PublicationService(ctx)._check_draft(conn, tenant, row, row["channel"])
    source, revision = repo.channel_source(conn, tenant, row, plan)
    owner = conn.execute("""SELECT c.owner_revision FROM work w
        JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
        WHERE w.tenant_id=%s AND w.id=%s FOR SHARE OF w,c""", (tenant, work)).fetchone()
    if owner is None:
        raise PublicationError("OWNER_REVISION_STALE")
    task = tasks.create_execution_task(conn, tenant_id=tenant, task_id=str(uuid4()), work_id=work,
        kind="ACTION", operation=operation, business_key=row["business_key"], request_hash=payload_hash(plan),
        request_snapshot=plan, postcondition_version="v1", postcondition={"external_ref": plan["external_ref"], "content": requested(plan)},
        deadline=plan["expires_at"], owner_revision=owner[0])
    conn.execute("""INSERT INTO operation_schedule VALUES (%s,%s,%s,%s,%s,%s,'SCHEDULED')""",
                 (tenant, work, task["id"], source, revision, plan["due_at"]))
    event(ctx, task, "publication.control", now, control="ACTIVE")
    return task["id"]


def load(ctx, task_id):
    ctx.require("MANAGER", "OPERATOR")
    conn, tenant = ctx.conn, ctx.tenant
    approval_repository.lock_authority(conn, tenant)
    task = tasks.get_execution_task(conn, tenant_id=tenant, task_id=task_id)
    if not task or task["operation"] not in ("publication.update", "publication.read"):
        raise PublicationError("PUBLICATION_TASK_NOT_FOUND")
    if task["tenant_id"] != tenant:
        raise PublicationError("SCHEDULE_CONFLICT")
    current_work(ctx, task["work_id"])
    plan = task["request_snapshot"]
    row = repo.get_publication_service_version(conn, tenant_id=tenant, publication_id=plan["publication_id"])
    if (not row or task["business_key"] != row["business_key"]
            or _source_work_id(ctx, row) != task["work_id"]
            or task["request_hash"] != payload_hash(plan) or payload_hash(target(row)) != task["request_hash"]
            or task["operation"] != ("publication.update" if plan["mode"] == "UPDATE" else "publication.read")):
        raise PublicationError("SCHEDULE_CONFLICT")
    state, due, now = repo.schedule_row(conn, tenant, task_id)
    control = latest(ctx, task, "publication.control")["control"]
    if (state == "CANCELLED" or task["status"] == "CANCELLED" or
            works.list_work_events(conn, tenant_id=tenant, work_id=task["work_id"], event_type="work.stop_requested")):
        control = "STOPPED"
    return task, row, control, state, due, now


def control(ctx, task_id, command):
    ctx.require("MANAGER")
    task, row, previous, state, due, now = load(ctx, task_id)
    if command not in ("PAUSED", "ACTIVE", "STOPPED") or previous == "STOPPED":
        raise PublicationError("INVALID_SCHEDULE_TRANSITION")
    if command == "STOPPED" and state == "SCHEDULED":
        if task["lease_holder"] and task["operation"] == "publication.read":
            # 唯讀查核已領取仍可停止，保留原 fence 供 worker 記錄拒絕及釋放。
            tasks.update_task_status(ctx.conn, tenant_id=ctx.tenant, task_id=task_id,
                expected_revision=task["revision"], fence_token=task["lease_fence_token"], new_status="CANCELLED")
        elif not tasks.cancel_unsent_task(ctx.conn, tenant_id=ctx.tenant, task_id=task_id):
            raise PublicationError("SCHEDULE_CONFLICT")
        repo.advance_schedule(ctx.conn, ctx.tenant, task_id, "CANCELLED", due)
    event(ctx, task, "publication.control", now, control=command, previous=previous)
    return detail(ctx, task_id)


def detail(ctx, task_id):
    task, row, control_state, state, due, now = load(ctx, task_id)
    plan = task["request_snapshot"]
    view = PublicationService(ctx).channel_handoff(ctx.conn, tenant_id=ctx.tenant, publication_id=row["id"])
    last = latest(ctx, task, "publication.result")
    expired = now >= _parse_instant(plan["expires_at"])
    view.update(task_id=task_id, control=control_state, expired=expired, due_at=due.isoformat(),
                interval_seconds=plan["interval_seconds"], notify=plan["notify"], mode=plan["mode"],
                submitted_version=row["submitted_version"], observed_version=row["observed_version"],
                last=last, recovery="NEW_APPROVAL_REQUIRED" if row["status"] == "LIVE" else None,
                schedule_state=state, reason=view.get("reason") or row["failure_reason"])
    if last.get("guard_rejected"):
        view.update(reason=last["reason"])
    elif last.get("reason") and last.get("action") and not last.get("attempt"):
        view.update(reason=last["reason"])
        if row["status"] not in ("PENDING", "UNKNOWN", "DISPATCHING", "BLOCKED"):
            view.update(state="RESTRICTED")
    if last.get("check") and row["status"] != "BLOCKED":
        view["state"] = last["check"]
    if row["status"] == "LIVE" and plan["patch"].get("listed") is False and not last.get("check") and view["state"] == "LIVE":
        view["state"] = "VERIFIED"
    if plan["mode"] == "CHECK" and view["state"] in ("MANUAL_REQUIRED", "AWAITING_VERIFICATION", "VERIFIED"):
        check = last.get("check")
        view.update(state=check or "AWAITING_VERIFICATION", source=None,
                    reason=last.get("reason") if last.get("reason") != row["failure_reason"] else None)
        view.pop("label", None)
        if check != "MATCH":
            view["readback"] = None
    elif view["state"] in ("MANUAL_REQUIRED", "AWAITING_VERIFICATION"):
        try:
            if control_state != "ACTIVE" or expired or _parse_instant(plan["due_at"]) > now:
                raise PublicationError("SCHEDULE_INACTIVE")
            PublicationService(ctx)._check_dispatch(ctx.conn, ctx.tenant, row, now.isoformat())
            if view["source"] != plan["external_ref"]:
                raise PublicationError("CHANNEL_SOURCE_MISMATCH")
            view["copy"] = requested(plan)
        except PublicationError as exc:
            view.update(state="RESTRICTED", source=None, reason=str(exc))
    if row["status"] == "BLOCKED" and view["state"] == "VERIFIED" and last.get("check") == "DIFFERENT":
        view.update(state="DIFFERENT", readback=None)
        view.pop("copy", None)
    if view["state"] == "NOT_STARTED" and (control_state == "STOPPED" or expired):
        view["state"] = "STOPPED" if control_state == "STOPPED" else "EXPIRED"
    if not expired and control_state == "ACTIVE":
        try:
            PublicationService(ctx)._check_dispatch(ctx.conn, ctx.tenant, row, now.isoformat())
            view["target"] = requested(plan)
            if row["submitted_version"] is not None:
                view["submitted"] = requested(plan)
        except PublicationError:
            view["last"] = {k: v for k, v in last.items() if k != "observed"}
    else:
        view["last"] = {k: v for k, v in last.items() if k != "observed"}
    return view


def report_manual(ctx, task_id, evidence_ref):
    task, row, _, state, due, now = load(ctx, task_id)
    view = detail(ctx, task_id)
    if (view["state"] != "MANUAL_REQUIRED" or not isinstance(evidence_ref, str)
            or not evidence_ref.strip()):
        raise PublicationError("MANUAL_REPORT_NOT_ALLOWED")
    works.create_completion_evidence(ctx.conn, tenant_id=ctx.tenant, task_id=task_id, work_id=task["work_id"],
        evidence_id=str(uuid4()), evidence_type="CHANNEL_PUBLICATION_MANUAL_REPORT",
        source_account=row["connector_account_id"], environment=row["environment"], external_ref=evidence_ref,
        source_revision=str(row["desired_version"]), observed_at=now.isoformat(), verifier_version="manual-v1",
        payload_ref=row["business_key"])
    event(ctx, task, "publication.reported", now, evidence_ref=evidence_ref)
    repo.advance_schedule(ctx.conn, ctx.tenant, task_id, state, min(due, now))
    return detail(ctx, task_id)


def summary(ctx, work_id):
    ctx.require("MANAGER", "OPERATOR")
    return summarize([detail(ctx, t["id"]) for t in tasks.list_tasks_for_work(
        ctx.conn, tenant_id=ctx.tenant, work_id=work_id)
        if t["operation"] in ("publication.update", "publication.read") and "publication_id" in t["request_snapshot"]])


def follow_order_change(ctx, task_id, order_id, evidence_ref):
    """只接續同一案件的既有訂單，不從新銷售條件回推已成交內容。"""
    task, _, _, _, _, now = load(ctx, task_id)
    work = current_work(ctx, task["work_id"])
    order = order_terms(ctx, order_id)
    if str(order["case_id"]) != work["case_id"] or not isinstance(evidence_ref, str) or not evidence_ref.strip():
        raise PublicationError("ORDER_CHANGE_MISMATCH")
    if ctx.conn.execute("""SELECT 1 FROM work_event WHERE tenant_id=%s AND work_id=%s
            AND correlation_id=%s AND event_type='publication.order_change'
            AND payload->>'order_id'=%s AND payload->>'evidence_ref'=%s""",
            (ctx.tenant, task["work_id"], task_id, str(order["id"]), evidence_ref)).fetchone():
        return order
    event(ctx, task, "publication.order_change", now, order_id=str(order["id"]),
          quote_id=str(order["quote_id"]), evidence_ref=evidence_ref, action="REVIEW_ORDER_AND_NOTIFY")
    return order
