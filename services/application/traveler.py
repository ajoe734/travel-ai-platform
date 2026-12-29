"""旅客工作投影。身分及訂單取自同一次短交易，不載入商家工作台資料。"""
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from jsonschema import ValidationError
from psycopg.types.json import Jsonb

from db.repository import remedy_repository, work_repository
from services.aftercare.decision import MESSAGES
from services.conversations import ownership, text
from services.workbench.errors import VersionConflictError, WorkNotFoundError
from services.workbench.repository import PostgresWorkbenchRepository
from specs.full_v1.shared.thread_scope import check_lease
from . import complaints
from .http import InvalidApplicationRequest, check_traveler_binding

if TYPE_CHECKING:
    from .threads import ThreadRuntime


CONTACT_READ = "traveler:contact:read"
CONTACT_HUMAN = "traveler:contact:human"
AFTERCARE_READ = "traveler:aftercare:read"


def _refunds(conn, tenant, case, order_id):
    """只用原單實收交易接回原路退款。通知狀態與金流狀態分列。"""
    rows = conn.execute("""SELECT r.state,r.amount_minor_units::text,r.currency,r.currency_scale_ref,n.state,n.evidence
        FROM order_record o JOIN tenant t ON t.id=o.tenant_id
        JOIN payment p ON (p.tenant_id,p.order_id,p.collector_account,p.external_transaction_id)=
            (o.tenant_id,o.id,o.payment_collector_account,o.payment_external_transaction_id)
            AND (p.currency,p.currency_scale_ref,p.captured_amount_minor_units::text)=
                (o.payment_captured_currency,o.total_currency_scale_ref,o.payment_captured_amount_minor_units)
            AND p.environment=CASE t.environment WHEN 'TEST' THEN 'MOCK' ELSE t.environment END
        JOIN refund r ON (r.tenant_id,r.payment_id,r.currency,r.currency_scale_ref)=
            (p.tenant_id,p.id,p.currency,p.currency_scale_ref)
            AND (r.environment=p.environment OR (r.environment IS NULL AND r.state='RESERVED'))
        LEFT JOIN remedy_notification n ON (n.tenant_id,n.remedy_action_id)=(r.tenant_id,r.remedy_action_id)
            AND r.id=r.remedy_action_id AND n.business_key='result:'||r.remedy_action_id::text
        WHERE o.tenant_id=%s AND o.case_id=%s AND o.id=%s AND o.payment_status='CAPTURED'
        ORDER BY r.created_at,r.id""", (tenant, case, order_id)).fetchall()
    return [dict(state=state, amount_minor_units=amount, currency=currency,
                 currency_scale_ref=scale, notification=remedy_repository.result_notification_state(notice, evidence))
            for state, amount, currency, scale, notice, evidence in rows]


@contextmanager
def _authorized_work(repository, authorize, context, work_id):
    tenant = context.tenant_id
    if (context.subject_kind != "TRAVELER" or context.actor.get("actor_kind") != "CUSTOMER"
            or "traveler:work:read" not in context.capabilities):
        raise PermissionError
    try:
        if str(UUID(work_id)) != work_id:
            raise ValueError
    except ValueError:
        raise WorkNotFoundError("旅客不可存取此工作") from None
    with repository.short_tx(tenant) as conn:
        work = work_repository.get_work(conn, tenant_id=tenant, work_id=work_id)
        if (not work or work["tenant_id"] != tenant or work["id"] != work_id
                or work["principal"] != dict(context.actor)):
            raise WorkNotFoundError("旅客不可存取此工作")
        orders = conn.execute("""SELECT o.id::text,o.status,o.supplier_booking_status,o.payment_status,
                EXISTS (SELECT 1 FROM decision_request d WHERE (d.tenant_id,d.work_id)=(x.tenant_id,x.work_id)
                        AND d.decision_type='BOOKING_QUOTE_APPROVAL')
            FROM work_context x
            LEFT JOIN order_record o ON (o.tenant_id,o.id)=(x.target_tenant_id,x.target_id)
                AND o.tenant_id=x.tenant_id AND o.case_id=%s
            WHERE x.tenant_id=%s AND x.work_id=%s AND x.ref_kind='ORDER' LIMIT 2""",
            (work["case_id"], tenant, work_id)).fetchall()
        if len(orders) > 1 or (orders and not orders[0][0]):
            raise PermissionError("訂單關聯不明")
        order_id = orders[0][0] if orders else None
        if authorize(conn, context, work, order_id) is not True:
            raise PermissionError
        yield conn, work, orders


def project_work(repository, authorize, context, work_id, *, contact=None, refund_review=None, aftercare=None):
    tenant = context.tenant_id
    with _authorized_work(repository, authorize, context, work_id) as (conn, work, orders):
        order_id = orders[0][0] if orders else None
        result = dict(work_id=work_id, status=work["status"], order_ref=order_id, next_step="請依通知接續")
        if order_id:
            _, status, supply, payment, has_quote = orders[0]
            result["order"] = dict(status=status, supplier_booking_status=supply, payment_status=payment,
                                   refunds=_refunds(conn, tenant, work["case_id"], order_id)
                                   if payment == "CAPTURED" else [])
            if aftercare:
                progress, complaint = aftercare(conn, context, work, order_id)
                if progress:
                    result["order"]["aftercare"] = progress
                if complaint:
                    result["complaint"] = complaint
            if payment == "CAPTURED" and refund_review and "traveler:refund:confirm" in context.capabilities:
                review = refund_review(conn, context, work, order_id)
                if review:
                    result["refund_preview"] = review
            if has_quote:
                from .booking import BookingQuote
                quote = BookingQuote(conn, context, work_id)
                if (quote.target["order_id"] != order_id or quote.target["case_id"] != work["case_id"]
                        or quote.revision != work["revision"]):
                    raise PermissionError
                result["booking"] = quote.summary()
        elif work["work_type"] == "BOOKING":
            from .package_consent import PackageConsent
            package = PackageConsent.read(conn, context, work)
            if package:
                result["booking"] = package.summary()
        if contact and CONTACT_READ in context.capabilities:
            # 聯絡權限到期或未配置時，仍保留另行授權的原單查詢。
            try:
                result["contact"] = contact(conn, context, work)
            except PermissionError:
                pass
        return result


@dataclass(frozen=True)
class TravelerWork:
    """受管登入目錄僅提供 Binding，不能指定回傳內容或替資料庫判定授權。"""
    repository: PostgresWorkbenchRepository
    binding: Callable
    environment: str
    threads: "ThreadRuntime"
    brands: Mapping[str, str]
    refund_review: Callable | None = None
    complaint_deadline: Callable | None = None

    def __call__(self, context, work_id):
        return project_work(self.repository, self._authorize, context, work_id, contact=self._contact,
                            refund_review=self.refund_review, aftercare=self._aftercare)

    def _binding(self, conn, context, work, purpose, resource):
        if not context.session_id or purpose not in context.capabilities:
            raise PermissionError
        return self.verified_binding(conn, context, work, purpose, resource)

    def verified_binding(self, conn, context, work, purpose, resource):
        """商家、旅客各驗登入後，以同一目錄核對原工作旅客及指定用途。"""
        try:
            binding = self.binding(conn, context, work["id"], purpose=purpose)
            if binding["work_revision"] != work["revision"]:
                raise PermissionError
            if purpose in {complaints.READ, complaints.MERCHANT_READ}:
                # 只有受管目錄可指向一筆客訴，仍需於同交易核對原單與當事人。
                resource = str(UUID(binding["resource"]["id"]))
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise PermissionError("旅客授權不符或失效") from exc
        check_traveler_binding(conn, context, binding, self.environment,
                               work=work["id"], case=work["case_id"], principal=work["principal"],
                               resource=resource, purposes={purpose})
        return binding

    def _authorize(self, conn, context, work, order_id):
        self._binding(conn, context, work, "traveler:work:read", order_id or work["id"])
        return True

    def _contact_scope(self, conn, context, work):
        """聯絡限原渠道、單一案件和現行訂位工作。不能從歷史訂單接管其他對話。"""
        if (not self.threads or work["work_type"] != "BOOKING"
                or work["status"] not in {"RUNNING", "WAITING_INPUT", "WAITING_DECISION", "WAITING_EXTERNAL"}):
            raise PermissionError
        binding = self._binding(conn, context, work, CONTACT_READ, work["id"])
        return self.current_channel(conn, context, work, binding)

    def current_channel(self, conn, context, work, binding):
        tenant = context.tenant_id
        thread = binding["thread"]["id"]
        lease = ownership.locked_lease(conn, thread, required=False)
        if (not lease or lease["state"] in {"CLOSED", "SUSPENDED"}
                or self.threads.authorize(conn, context, thread, binding["purpose"]) is not True):
            raise PermissionError
        # channel_session 的列不可變。重讀正式主線才包括渠道關單及語音斷線。
        try:
            history = text.load_text_thread_state(conn, thread_id=thread)
            check_lease(lease, tenant_id=tenant, now=ownership.database_now(conn))
        except (ValueError, ValidationError) as exc:
            raise PermissionError from exc
        active = [s for s in history["sessions"] if s["status"] in {"ACTIVE", "TRANSFERRING", "CONNECTING"}]
        channel = next((room["channel_type"] for room in history["conversations"]
                        if room["conversation"] == binding["conversation"]), None)
        if (not channel or history["thread"] != binding["thread"] or history["cases"] != [binding["case"]]
                or history["revision"] != binding["thread_revision"] or len(active) != 1
                or active[0]["status"] != "ACTIVE" or active[0]["session"] != binding["session"]
                or active[0]["conversation"] != binding["conversation"]
                or active[0].get("case", binding["case"]) != binding["case"]):
            raise PermissionError
        if not conn.execute("""SELECT 1 FROM work w JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
            WHERE w.tenant_id=%s AND w.id=%s AND w.revision=%s AND w.work_type='BOOKING' AND w.status=%s
                AND c.id=%s AND c.status='OPEN' AND c.revision=%s
            FOR UPDATE OF c,w""", (tenant, work["id"], work["revision"], work["status"],
                                    work["case_id"], binding["case_revision"])).fetchone():
            raise PermissionError
        return binding, channel, lease

    def _aftercare(self, conn, context, work, order):
        """客訴和一般售後各有授權。任一方失權，不影響仍可讀的原訂單。"""
        progress, complaint = [], None
        if self.threads and work["work_type"] == "BOOKING" and AFTERCARE_READ in context.capabilities:
            try:
                binding = self._binding(conn, context, work, AFTERCARE_READ, order)
                if self.threads.authorize(conn, context, binding["thread"]["id"], AFTERCARE_READ) is True:
                    progress = self._order_progress(conn, context, work, order)
            except PermissionError:
                pass
        if complaints.READ in context.capabilities:
            try:
                complaint = self._complaint(conn, context, work, order)
            except PermissionError:
                pass
        return progress, complaint

    def _order_progress(self, conn, context, work, order):
        # 已完成訂位的同案售後可由另一個 Work 承接，仍須核對當事人、原單及受理時的試算。
        rows = conn.execute("""SELECT a.id::text FROM remedy_action a
            JOIN remedy_preview p ON (p.tenant_id,p.id,p.work_id)=(a.tenant_id,a.preview_id,a.work_id)
            JOIN work w ON (w.tenant_id,w.id,w.case_id)=(p.tenant_id,p.work_id,p.case_id)
            JOIN execution_task t ON (t.tenant_id,t.id,t.work_id)=(a.tenant_id,a.root_task_id,a.work_id)
            WHERE a.tenant_id=%s AND p.case_id=%s AND p.order_id=%s
              AND a.complaint_id IS NULL AND p.complaint_id IS NULL
              AND w.principal=%s AND p.preview_payload#>'{source,subject}'=w.principal
              AND p.preview_payload->>'operation'=ANY(%s)
              AND p.preview_payload#>>'{order,order_id}'=p.order_id::text
              AND t.operation='aftercare.'||lower(p.preview_payload->>'operation')
              AND t.business_key=a.business_key AND t.request_hash=p.payload_hash
              AND t.request_snapshot->'plan'=p.preview_payload
            ORDER BY t.created_at,t.id""", (context.tenant_id, work["case_id"], order, Jsonb(work["principal"]),
                sorted(MESSAGES | {"CANCEL", "RESCHEDULE"}))).fetchall()
        return complaints.ProgressAccess(context, self.threads).progress(conn, ((action, None) for action, in rows))

    def _complaint_scope(self, conn, context, work, order):
        if not self.threads or not order or work["work_type"] != "BOOKING":
            raise PermissionError
        binding = self._binding(conn, context, work, complaints.READ, None)
        _, channel, lease = self.current_channel(conn, context, work, binding)
        if channel not in {"WEB", "LINE", "EMAIL"}:
            raise PermissionError
        access = complaints.ComplaintAccess(context, self.threads, binding["thread"]["id"], binding["resource"]["id"])
        return access, access.detail(conn, work, order, channel), binding, lease

    def _allow_reopen(self, conn, access, work, read, lease):
        context = access.context
        grant = self._binding(conn, context, work, complaints.REOPEN, access.complaint)
        if (not self.complaint_deadline or grant["owner"] != lease["owner"]
                or grant["owner_epoch"] != lease["owner_epoch"]
                or any(grant[k] != read[k] for k in ("thread", "thread_revision", "conversation", "channel_identity"))
                or not access.permits(conn, context.actor, "REOPEN", access.complaint)):
            raise PermissionError

    def _complaint(self, conn, context, work, order):
        access, view, read, lease = self._complaint_scope(conn, context, work, order)
        view["remedies"] = access.remedies(conn, work, order)
        if view["status"] in complaints.RESOLVED and complaints.REOPEN in context.capabilities:
            try:
                self._allow_reopen(conn, access, work, read, lease)
                due = complaints.follow_up_deadline(conn, self.complaint_deadline, context, work["id"], access.complaint)
            except (PermissionError, VersionConflictError):
                return view
            if self.threads.canary_open(conn, context, access.thread, session_id=context.session_id,
                                        case_id=work["case_id"]):
                view.update(available_actions=["reopen"], reopen_due_at=due.isoformat())
        return view

    def reopen(self, context, work_id, body, key):
        with _authorized_work(self.repository, self._authorize, context, work_id) as (conn, work, orders):
            if not orders:
                raise PermissionError
            order = orders[0][0]
            access, _, read, lease = self._complaint_scope(conn, context, work, order)
            self._allow_reopen(conn, access, work, read, lease)
            self.threads.require_canary(conn, context, access.thread,
                                        session_id=context.session_id, case_id=work["case_id"])
            return complaints.reopen(conn, access, work_id, order, body, key, self.complaint_deadline)

    def _human_binding(self, conn, context, work, read, channel):
        if channel not in {"WEB", "LINE", "EMAIL"} or not callable(self.threads.claims):
            raise PermissionError
        grant = self._binding(conn, context, work, CONTACT_HUMAN, work["id"])
        if (any(grant[k] != read[k] for k in ("thread", "thread_revision", "conversation", "channel_identity"))
                or self.threads.authorize(conn, context, read["thread"]["id"], CONTACT_HUMAN) is not True):
            raise PermissionError
        return grant

    def _contact(self, conn, context, work):
        read, channel, lease = self._contact_scope(conn, context, work)
        actions = []
        view = dict(channel=channel, status=lease["state"], owner_epoch=lease["owner_epoch"],
                    available_actions=actions)
        if brand := self.brands.get(context.tenant_id):
            view["brand"] = brand
        if lease["state"] == "AI_ACTIVE" and CONTACT_HUMAN in context.capabilities:
            try:
                grant = self._human_binding(conn, context, work, read, channel)
            except PermissionError:
                return view
            if (grant["owner_epoch"] == lease["owner_epoch"] and grant["owner"] == lease["owner"]
                    and self.threads.canary_open(conn, context, read["thread"]["id"],
                                                 session_id=context.session_id, case_id=work["case_id"])):
                actions.append("human")
        return view

    def request_human(self, context, work_id, body, key):
        from .journey import _request, _save

        epoch = body.get("expected_epoch")
        if set(body) != {"expected_epoch"} or type(epoch) is not int or epoch < 1:
            raise InvalidApplicationRequest("需要目前的對話版本")
        with _authorized_work(self.repository, self._authorize, context, work_id) as (conn, work, _):
            read, channel, lease = self._contact_scope(conn, context, work)
            grant = self._human_binding(conn, context, work, read, channel)
            tenant, thread = context.tenant_id, read["thread"]
            identity, digest, prior = _request(conn, tenant, context.actor["actor_id"], CONTACT_HUMAN, work_id,
                dict(body, session_id=context.session_id, thread_id=thread["id"]), key)
            if prior:
                return prior
            if lease["state"] != "AI_ACTIVE" or epoch != lease["owner_epoch"]:
                raise VersionConflictError("對話已更新，請先查核")
            if grant["owner"] != lease["owner"] or grant["owner_epoch"] != epoch:
                raise PermissionError
            self.threads.require_canary(conn, context, thread["id"], session_id=context.session_id,
                                        case_id=work["case_id"])
            event = ownership.LeaseEvent(event_id=str(uuid4()), thread=thread, expected_epoch=epoch,
                kind="REQUEST", actor=grant["subject"], attempt=dict(tenant_id=tenant, id=str(uuid4())))
            try:
                result = ownership.apply_thread_event(conn, event)
            except ValueError as exc:
                raise VersionConflictError("對話已更新，請先查核") from exc
            return _save(conn, identity, digest, dict(work_id=work_id, status=result["state"],
                                                      owner_epoch=result["owner_epoch"]))
