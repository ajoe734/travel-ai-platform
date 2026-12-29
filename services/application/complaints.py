"""原工作上已驗身、已連結同案訂單的客訴。狀態轉移只走既有售後服務。"""
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from db.repository import remedy_repository, work_repository
from db.repository.errors import IdempotencyConflict, VersionConflict
from services.aftercare.complaints import Complaints
from services.aftercare.service import Aftercare, clock
from services.authorization.canonical_json import payload_hash
from services.workbench.errors import VersionConflictError

from .http import AuthenticatedContext, InvalidApplicationRequest, require_store_session

if TYPE_CHECKING:
    from .threads import ThreadRuntime

READ = "traveler:complaint:read"
REOPEN = "traveler:complaint:reopen"
MERCHANT_READ = "complaint.read"
MERCHANT_COMMANDS = {"FOLLOW_UP": "complaint.follow_up", "RESOLVE": "complaint.resolve"}
RESOLVED = {"RESOLVED", "CLOSED"}


@dataclass(frozen=True)
class ProgressAccess:
    """原訂單與客訴共用售後進度，逐個動作查核並只回傳安全欄位。"""

    context: AuthenticatedContext
    threads: "ThreadRuntime"

    def permits(self, conn, actor, purpose, resource):
        return (actor == self.context.actor and purpose == "AFTERCARE_STATUS"
                and self.threads.authorize(conn, self.context, resource, purpose) is True)

    # Aftercare 共用同一權源介面。只能查核既有補救，不授予試算、同意或確認。
    def current(self, conn, actor, order, operation, option):
        raise PermissionError

    def consent_ref(self, conn, actor, digest):
        raise PermissionError

    def confirmation(self, tenant, evidence_ref):
        raise PermissionError

    def progress(self, conn, rows):
        service, results = Aftercare(self, None), []
        for action, credit in rows:
            try:
                result = service.progress(conn, actor=self.context.actor, action=action)
            except (ValueError, PermissionError):
                continue
            public = {k: result[k] for k in ("operation", "state", "delivery", "next_run_at")}
            if public["operation"] in {"REFUND", "CREDIT_GRANT"}:
                public["refund"] = result["refund"]
            if credit and public["operation"] == "CREDIT_GRANT":
                public["credit"] = credit
            results.append(public)
        return results


@dataclass(frozen=True)
class ComplaintAccess(ProgressAccess):
    """身分目錄先鎖定單一客訴。領域服務仍須按本次登入及操作重驗。"""

    thread: str
    complaint: str

    def permits(self, conn, actor, purpose, resource):
        if purpose == "AFTERCARE_STATUS":
            return super().permits(conn, actor, purpose, resource)
        if actor != self.context.actor or resource != self.complaint:
            return False
        if self.context.subject_kind == "MERCHANT_USER":
            action = MERCHANT_COMMANDS.get(purpose)
            return bool(action and self.threads.authorize(conn, self.context, resource, action) is True
                        and self.threads.authorize(conn, self.context, self.thread, action) is True)
        return (self.context.subject_kind == "TRAVELER" and purpose == "REOPEN" and REOPEN in self.context.capabilities
                and self.threads.authorize(conn, self.context, self.thread, REOPEN) is True)

    def detail(self, conn, work, order, channel):
        row = conn.execute("""SELECT c.status,c.revision,c.customer_statements->0->>'text',
            c.requested_outcome->>'description',c.resolution,e.payload FROM complaint c
            JOIN order_record o ON (o.tenant_id,o.id,o.case_id)=(c.tenant_id,c.order_id,c.case_id)
            JOIN work_context x ON (x.tenant_id,x.target_tenant_id,x.target_id)=(o.tenant_id,o.tenant_id,o.id)
            JOIN outbox_event e ON (e.tenant_id,e.aggregate_id,e.sequence)=(c.tenant_id,c.id,c.revision)
                 AND e.aggregate_type='Complaint' AND e.event_type='Complaint.'||c.status
            WHERE c.tenant_id=%s AND c.id=%s AND c.case_id=%s AND c.order_id=%s AND x.work_id=%s
              AND c.verification_state='VERIFIED' AND x.ref_kind='ORDER' FOR UPDATE OF c""",
            (self.context.tenant_id, self.complaint, work["case_id"], order, work["id"])).fetchone()
        if not row:
            raise PermissionError
        status, revision, claim, expectation, resolution, event = row
        view = dict(id=self.complaint, order_id=order, status=status, revision=revision, channel=channel,
                    available_actions=[])
        if status in RESOLVED and resolution:
            view["resolution_reason"] = resolution["resolution_reason"]
        elif status == "REOPENED":
            view["reason"] = event["reason"]
            if previous := event.get("previous_resolution"):
                view["previous_resolution"] = previous["resolution_reason"]
        if claim:
            view["claim"] = claim
        if expectation:
            view["expectation"] = expectation
        if event.get("due_at") and event.get("unresolved_items"):
            view.update(due_at=event["due_at"], unresolved_items=event["unresolved_items"])
        return view

    def remedies(self, conn, work, order):
        rows = conn.execute("""SELECT a.id::text,g.state
            FROM remedy_action a JOIN remedy_preview p
              ON (p.tenant_id,p.id,p.work_id,p.complaint_id)=(a.tenant_id,a.preview_id,a.work_id,a.complaint_id)
            JOIN execution_task t ON (t.tenant_id,t.id,t.work_id)=(a.tenant_id,a.root_task_id,a.work_id)
            LEFT JOIN credit_grant g ON (g.tenant_id,g.remedy_action_id)=(a.tenant_id,a.id)
            WHERE a.tenant_id=%s AND a.complaint_id=%s AND p.case_id=%s AND p.order_id=%s
              AND a.work_id=%s AND t.operation LIKE 'aftercare.%%' ORDER BY a.id,g.id""",
            (self.context.tenant_id, self.complaint, work["case_id"], order, work["id"])).fetchall()
        return self.progress(conn, rows)


def follow_up_deadline(conn, source, context, work, complaint):
    if not callable(source):
        raise PermissionError
    due = source(conn, context, work, complaint)
    if not isinstance(due, datetime) or due.utcoffset() is None or due <= clock(conn):
        raise VersionConflictError("沒有有效的客訴跟催期限")
    return due


def reopen(conn, access, work, order, body, key, deadline):
    from .journey import _request, _save

    if (set(body) != {"operation", "complaint_id", "expected_revision", "expected_due_at",
                      "reason", "evidence", "unresolved_items"} or body["operation"] != "REOPEN"
            or type(body["expected_revision"]) is not int or body["expected_revision"] < 1
            or not isinstance(body["unresolved_items"], list) or not body["unresolved_items"]
            or any(not isinstance(v, str) or not v.strip() or len(v) > 4000 for v in
                   (body["reason"], body["evidence"], *body["unresolved_items"]))):
        raise InvalidApplicationRequest("需要客訴版本、原因、新證據和待查項目")
    if body["complaint_id"] != access.complaint:
        raise PermissionError
    context = access.context
    binding, digest, prior = _request(conn, context.tenant_id, context.actor["actor_id"], REOPEN, work,
        dict(body, order_id=order, session_id=context.session_id), key)
    if prior:
        return prior
    due = follow_up_deadline(conn, deadline, context, work, access.complaint)
    if due.isoformat() != body["expected_due_at"]:
        raise VersionConflictError("客訴跟催期限已更新")
    try:
        revision = Complaints(access).transition(conn, actor=dict(context.actor), complaint_id=access.complaint,
            operation="REOPEN", expected_revision=body["expected_revision"], request_id=payload_hash(list(binding)),
            reason=body["reason"], evidence=body["evidence"], unresolved_items=body["unresolved_items"], due_at=due)
    except (VersionConflict, IdempotencyConflict) as exc:
        raise VersionConflictError("客訴已更新，請核對原工作") from exc
    except ValueError as exc:
        raise InvalidApplicationRequest("客訴重開內容無效") from exc
    return _save(conn, binding, digest, dict(complaint_id=access.complaint, revision=revision, status="REOPENED"))


def _merchant_scope(service, conn, context, work_id):
    require_store_session(conn, context, service.repository, service.environment, write=False)
    if (not service.threads or service.threads.authorize(conn, context, work_id, "work.trace") is not True):
        raise PermissionError
    work = work_repository.get_work(conn, tenant_id=context.tenant_id, work_id=work_id)
    if (not work or work["id"] != work_id or work["tenant_id"] != context.tenant_id
            or work["work_type"] != "BOOKING"):
        raise PermissionError
    read = service.verified_binding(conn, context, work, MERCHANT_READ, None)
    complaint = read["resource"]["id"]
    if service.threads.authorize(conn, context, complaint, MERCHANT_READ) is not True:
        raise PermissionError
    _, channel, lease = service.current_channel(conn, context, work, read)
    if channel not in {"WEB", "LINE", "EMAIL"}:
        raise PermissionError
    access = ComplaintAccess(context, service.threads, read["thread"]["id"], complaint)
    return access, work, read, channel, lease


def _merchant_authorize(service, conn, scope, operation):
    access, work, read, _, lease = scope
    context = access.context
    require_store_session(conn, context, service.repository, service.environment, manager=operation == "RESOLVE")
    grant = service.verified_binding(conn, context, work, MERCHANT_COMMANDS[operation], access.complaint)
    if (not service.complaint_deadline or grant["owner"] != lease["owner"] or grant["owner_epoch"] != lease["owner_epoch"]
            or any(grant[k] != read[k] for k in ("thread", "thread_revision", "conversation", "channel_identity", "session"))
            or not access.permits(conn, context.actor, operation, access.complaint)
            or not access.threads.canary_open(conn, context, access.thread,
                session_id=read["session"]["id"], case_id=work["case_id"])):
        raise PermissionError


def merchant_view(service, context, work_id, trace, *, detail):
    """從原工作已有的客訴摘要取得原訂單，再以最新版本核對。只回傳有權查閱的那一筆。"""
    with service.repository.short_tx(context.tenant_id) as conn:
        try:
            scope = _merchant_scope(service, conn, context, work_id)
            access, work, _, channel, _ = scope
            if (trace["work_id"], trace["case_id"], trace["revision"]) != (work_id, work["case_id"], work["revision"]):
                return []
            matches = [row for row in trace["complaints"] if row["id"] == access.complaint
                       and row["verification_state"] == "VERIFIED" and row.get("order_id")]
            if len(matches) != 1:
                return []
            order = matches[0]["order_id"]
            view = access.detail(conn, work, order, channel)
        except PermissionError:
            return []
        if not detail:
            return [dict(id=access.complaint, order_id=order, status=view["status"], verification_state="VERIFIED")]
        view.update(work_id=work_id, tenant_id=context.tenant_id)
        view["remedies"] = access.remedies(conn, work, order)
        if view["status"] in RESOLVED or "workbench:write" not in context.capabilities:
            return [view]
        for operation in MERCHANT_COMMANDS:
            try:
                _merchant_authorize(service, conn, scope, operation)
                due = follow_up_deadline(conn, service.complaint_deadline, context, work_id, access.complaint)
            except (PermissionError, VersionConflictError):
                continue
            if operation == "FOLLOW_UP":
                view["available_actions"].append("follow-up")
                view["follow_up_due_at"] = due.isoformat()
            elif remedy_repository.resolution_blockers(conn, tenant_id=context.tenant_id,
                    complaint_id=access.complaint, expected_revision=view["revision"]):
                view["pending_remedies"] = True
            else:
                view["available_actions"].append("resolve")
        return [view]


def _merchant_request(work, body):
    operation = body.get("operation")
    fields = {"operation", "complaint_id", "order_id", "expected_revision"}
    if operation == "FOLLOW_UP":
        fields.update(("expected_due_at", "unresolved_items", "waiting_for_customer"))
        if type(body.get("waiting_for_customer")) is not bool:
            raise InvalidApplicationRequest("須指明是否等待旅客回覆")
        items = body.get("unresolved_items")
    elif operation == "RESOLVE":
        fields.update(("resolution_reason", "cleared_items"))
        reason = body.get("resolution_reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
            raise InvalidApplicationRequest("須提供結案原因")
        items = body.get("cleared_items")
    else:
        raise InvalidApplicationRequest("客訴操作不符")
    if (set(body) != fields or type(body.get("expected_revision")) is not int or body["expected_revision"] < 1
            or not isinstance(items, list) or (not items and operation == "FOLLOW_UP")
            or any(not isinstance(s, str) or not s.strip() or len(s) > 4000 for s in items)):
        raise InvalidApplicationRequest("需要原客訴版本及逐項查核內容")
    try:
        if any(str(UUID(key)) != key for key in (work, body["complaint_id"], body["order_id"])):
            raise ValueError
    except (TypeError, AttributeError, ValueError) as exc:
        raise InvalidApplicationRequest("需要原工作、客訴和原訂單") from exc
    return operation


def merchant_change(service, context, work_id, body, key):
    from .journey import _request, _save

    operation = _merchant_request(work_id, body)
    with service.repository.short_tx(context.tenant_id) as conn:
        scope = _merchant_scope(service, conn, context, work_id)
        access, work, _, channel, _ = scope
        if body["complaint_id"] != access.complaint:
            raise PermissionError
        _merchant_authorize(service, conn, scope, operation)
        view = access.detail(conn, work, body["order_id"], channel)
        binding, digest, prior = _request(conn, context.tenant_id, context.actor["actor_id"], "complaint.update",
                                          work_id, dict(body, session_id=context.session_id), key)
        if prior:
            return prior
        due = follow_up_deadline(conn, service.complaint_deadline, context, work_id, access.complaint)
        if view["status"] in RESOLVED or view["revision"] != body["expected_revision"]:
            raise VersionConflictError("客訴已更新，請核對原工作")
        if operation == "FOLLOW_UP":
            if due.isoformat() != body["expected_due_at"]:
                raise VersionConflictError("客訴跟催期限已更新")
            fields = dict(unresolved_items=body["unresolved_items"], due_at=due,
                          customer_responded=False if body["waiting_for_customer"] else None)
            status = "WAITING_CUSTOMER" if body["waiting_for_customer"] else "RESOLVING"
        else:
            if body["cleared_items"] != view.get("unresolved_items", []):
                raise VersionConflictError("待查項目已變更，請逐一核對")
            fields = dict(unresolved_items=[], resolution_reason=body["resolution_reason"], customer_responded=None)
            status = "RESOLVED"
        try:
            revision = Complaints(access).transition(conn, actor=dict(context.actor), complaint_id=access.complaint,
                operation=operation, expected_revision=view["revision"], **fields)
        except (VersionConflict, ValueError) as exc:
            raise VersionConflictError("請核對客訴版本、待查項目與補救及通知狀態") from exc
        return _save(conn, binding, digest, dict(complaint_id=access.complaint, revision=revision, status=status))
