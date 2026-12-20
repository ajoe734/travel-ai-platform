"""每渠道一筆 ExecutionTask。所有異動都在 StoreSession 的短交易內。"""
from uuid import uuid4

from db.repository import approval_repository, execution_repository as tasks
from db.repository import publication_repository as repo, work_repository as works
from services.authorization.canonical_json import payload_hash
from services.source_context.service import order_terms
from .plan import requested, summarize, target
from .service import PublicationError, PublicationService, _parse_instant


def event(ctx, task, kind, now, **payload):
    works.append_work_event(ctx.conn, tenant_id=ctx.tenant, work_id=task["work_id"],
        correlation_id=task["id"], event_type=kind, schema_version="1.0",
        payload=dict(payload, actor=str(ctx.actor), scope=str(ctx.scope.revision)), occurred_at=now.isoformat())


def latest(ctx, task, kind):
    return repo.last_channel_event(ctx.conn, ctx.tenant, task["work_id"], task["id"], kind)


def register(ctx, publication_id):
    """在 InsightService 完成提案批准後，以持久化分項 ID 註冊，可安全重播。"""
    ctx.require("MANAGER", "OPERATOR")
    conn, tenant = ctx.conn, ctx.tenant
    approval_repository.lock_authority(conn, tenant)
    row = repo.get_publication_service_version(conn, tenant_id=tenant, publication_id=publication_id)
    if not row:
        raise PublicationError("PUBLICATION_NOT_FOUND")
    plan = target(row)
    work = row["content"]["publication_sources"]["work_id"]
    operation = "publication.update" if plan["mode"] == "UPDATE" else "publication.read"
    existing = tasks.get_execution_task_by_business_key(conn, tenant_id=tenant,
        operation=operation, business_key=row["business_key"])
    if existing:
        if existing["work_id"] != work or existing["request_hash"] != payload_hash(plan):
            raise PublicationError("SCHEDULE_CONFLICT")
        return existing["id"]
    if row["status"] not in ("NOT_STARTED", "BLOCKED"):
        raise PublicationError("ALREADY_DISPATCHED")
    now = conn.execute("SELECT clock_timestamp()").fetchone()[0]
    PublicationService(ctx)._check_dispatch(conn, tenant, row, now.isoformat())
    source, revision = repo.channel_source(conn, tenant, row, plan)
    task = tasks.create_execution_task(conn, tenant_id=tenant, task_id=str(uuid4()), work_id=work,
        kind="ACTION", operation=operation, business_key=row["business_key"], request_hash=payload_hash(plan),
        request_snapshot=plan, postcondition_version="v1", postcondition={"external_ref": plan["external_ref"], "content": requested(plan)},
        deadline=plan["expires_at"])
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
    plan = task["request_snapshot"]
    row = repo.get_publication_service_version(conn, tenant_id=tenant, publication_id=plan["publication_id"])
    if (not row or task["business_key"] != row["business_key"]
            or row["content"]["publication_sources"]["work_id"] != task["work_id"]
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
        if not tasks.cancel_unsent_task(ctx.conn, tenant_id=ctx.tenant, task_id=task_id):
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
    if last.get("reason") and last.get("action") and not last.get("attempt"):
        view.update(reason=last["reason"])
        if row["status"] not in ("PENDING", "UNKNOWN", "DISPATCHING", "BLOCKED"):
            view.update(state="RESTRICTED")
    if last.get("check") and row["status"] != "BLOCKED":
        view["state"] = last["check"]
    if row["status"] == "LIVE" and plan["patch"].get("listed") is False and not last.get("check") and view["state"] == "LIVE":
        view["state"] = "VERIFIED"
    if view["state"] in ("MANUAL_REQUIRED", "AWAITING_VERIFICATION"):
        try:
            if control_state != "ACTIVE" or expired or due > now or plan["mode"] != "UPDATE":
                raise PublicationError("SCHEDULE_INACTIVE")
            PublicationService(ctx)._check_dispatch(ctx.conn, ctx.tenant, row, now.isoformat())
            if view["source"] != plan["external_ref"]:
                raise PublicationError("CHANNEL_SOURCE_MISMATCH")
            view["copy"] = requested(plan)
        except PublicationError as exc:
            view.update(state="RESTRICTED", source=None, reason=str(exc))
    if row["status"] == "BLOCKED" and last.get("check") == "DIFFERENT":
        view.update(state="DIFFERENT", readback=None)
        view.pop("copy", None)
    if view["state"] == "NOT_STARTED" and (control_state == "STOPPED" or expired):
        view["state"] = "STOPPED" if control_state == "STOPPED" else "EXPIRED"
    return view


def summary(ctx, work_id):
    ctx.require("MANAGER", "OPERATOR")
    return summarize([detail(ctx, t["id"]) for t in tasks.list_tasks_for_work(
        ctx.conn, tenant_id=ctx.tenant, work_id=work_id)
        if t["operation"] in ("publication.update", "publication.read") and "publication_id" in t["request_snapshot"]])


def follow_order_change(ctx, task_id, order_id, evidence_ref):
    """只接續同一案件的既有訂單，不從新銷售條件回推已成交內容。"""
    task, _, _, _, _, now = load(ctx, task_id)
    work = works.get_work(ctx.conn, tenant_id=ctx.tenant, work_id=task["work_id"])
    order = order_terms(ctx, order_id)
    if str(order["case_id"]) != work["case_id"] or not isinstance(evidence_ref, str) or not evidence_ref.strip():
        raise PublicationError("ORDER_CHANGE_MISMATCH")
    event(ctx, task, "publication.order_change", now, order_id=str(order["id"]),
          quote_id=str(order["quote_id"]), evidence_ref=evidence_ref, action="REVIEW_ORDER_AND_NOTIFY")
    return order
