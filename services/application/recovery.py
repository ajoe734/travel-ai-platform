"""受管據點復原。收據只代表受理，結果一律從原 Work 與不可變嘗試重讀。"""
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from db.repository.errors import VersionConflict
from db.repository.execution_repository import get_execution_task
from db.repository.ops_repository import assemble_trace, recovery_backlog
from db.repository.work_repository import get_work
from services.delivery.orders import CONTRACT
from services.delivery.receipt_replay import NOTIFICATION_OPERATION
from services.delivery.service import review
from services.execution.policy import SENT_OPEN
from services.fulfillment.errors import FulfillmentError
from services.organization.effective_scope import ResourceKind
from services.workbench.errors import VersionConflictError, WorkNotFoundError

from .booking import BookingAuthority
from .http import AuthenticatedContext, InvalidApplicationRequest, _HttpError, require_store_session, store_session_time
from .journey import _request, _save

if TYPE_CHECKING:
    from .store import StoreServices


def identifier(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
        return value
    except ValueError as exc:
        raise InvalidApplicationRequest("原操作或批准識別無效") from exc


def _fees(conn, tenant, work):
    # 與 journey.trace 相同的工作／必要通知歸屬。bigint 以十進位字串保留原幣尺度。
    rows = conn.execute("""SELECT id::text,usage_kind,amount_minor_units::text,currency,currency_scale_ref
        FROM business_fee_charge WHERE tenant_id=%s AND (
            business_key='result:WORK_COMPLETED:'||%s::text OR business_key IN (
                SELECT 'result:NOTIFICATION_DELIVERED:'||id::text FROM notification_condition
                WHERE tenant_id=%s AND work_id=%s)) ORDER BY id""", (tenant, work, tenant, work)).fetchall()
    return [dict(id=key, usage_kind=kind, amount_minor_units=amount, currency=currency, currency_scale_ref=scale)
            for key, kind, amount, currency, scale in rows]


@dataclass(frozen=True)
class Recovery:
    store: "StoreServices"
    context: AuthenticatedContext
    refresh: Callable

    def require(self, conn, work=None, *, manager=False):
        if not self.refresh or not self.store.threads:
            raise PermissionError
        if work and self.store.threads.authorize(conn, self.context, work, "work.trace") is not True:
            raise PermissionError
        self.refresh()
        if self.store.selected_store:
            # 只比對登入目錄持有的原選店，不另切店或開啟巢狀據點交易。
            with self.store.session(self.context):
                pass
        require_store_session(conn, self.context, self.store.repository, self.store.environment,
                              write=manager, manager=manager)

    def task(self, conn, task_id, *, original=None):
        task = get_execution_task(conn, tenant_id=self.context.tenant_id, task_id=task_id)
        if not task or (task["tenant_id"], task["id"]) != (self.context.tenant_id, task_id):
            raise _HttpError(404, "TASK_NOT_FOUND", "找不到此據點的操作")
        if original is not None and task != original:
            raise VersionConflictError("原操作已變更")
        return task

    def view(self, query):
        if query and query.keys() != {"task_id"}:
            raise InvalidApplicationRequest("只能指定原操作")
        with self.store.session(self.context) as (session, scope), session.command(scope) as command:
            command.require("MANAGER", "OPERATOR")
            conn, tenant = command.conn, command.tenant
            self.require(conn)
            if not query:
                items = []
                for row in recovery_backlog(conn, tenant_id=tenant):
                    try:
                        visible = self.store.threads.authorize(conn, self.context, row["work_id"], "work.trace")
                    except PermissionError:
                        continue
                    if visible is True:
                        items.append(row)
                self.require(conn)
                return {"items": items}

            task = self.task(conn, identifier(query["task_id"]))
            work = task["work_id"]
            self.require(conn, work)
            trace = assemble_trace(conn, tenant_id=tenant, task_id=task["id"])
            if not trace or (trace["task_id"], trace["work_id"], trace["operation"], trace["business_key"],
                             trace["task_status"]) != (task["id"], work, task["operation"], task["business_key"],
                                                       task["status"]):
                raise VersionConflictError("查詢期間原操作已變更")
            attempts = [{key: row[key] for key in (
                "attempt_no", "attempt_kind", "observation_sequence", "outcome", "observed_at")}
                for row in trace["attempt_observations"]]
            detail = dict(task_id=task["id"], work_id=work, operation=task["operation"], status=task["status"],
                          revision=task["revision"], attempts=attempts, fees=_fees(conn, tenant, work),
                          available_actions=[])
            try:
                action, _ = self.prepare(command, task)
            except (PermissionError, WorkNotFoundError, VersionConflictError, FulfillmentError, ValueError):
                action = None
            except _HttpError as exc:
                if exc.status not in (403, 404, 422):
                    raise
                action = None
            if action:
                detail["available_actions"].append(action)
            self.task(conn, task["id"], original=task)
            self.require(conn, work)
            return detail

    def request(self, action, payload, key):
        if (payload.keys() != {"task_id", "expected_revision"} or action not in {"reconcile", "resend"}
                or type(payload["expected_revision"]) is not int or payload["expected_revision"] < 1):
            raise InvalidApplicationRequest("查核或補送需要原操作及其版本")
        task_id = identifier(payload["task_id"])
        revision = payload["expected_revision"]
        with self.store.session(self.context) as (session, scope), session.command(scope) as command:
            command.require("MANAGER")
            conn = command.conn
            self.require(conn, manager=True)
            request = dict(session_id=self.context.view_session, payload=payload)
            binding, digest, prior = _request(conn, command.tenant, command.actor, "store.support." + action,
                                              None, request, key)
            self.require(conn, manager=True)
            task = self.task(conn, task_id)
            self.require(conn, task["work_id"], manager=True)
            receipt = {k: task[k] for k in ("id", "work_id", "operation", "request_hash", "business_key")}
            if prior is None:
                if task["revision"] != revision:
                    raise VersionConflictError("原操作版本已變更")
                self.check(command, task, action)
                command.audit("RECOVERY_REQUESTED", task_id, operation=task["operation"], command=action,
                              revision=revision, work_id=task["work_id"])
                _save(conn, binding, digest, receipt)
            elif prior != receipt:
                raise VersionConflictError("原操作與受理紀錄不符")
            else:
                self.check_source(command, task)
                self.require(conn, task["work_id"], manager=True)

        if prior is None:
            # 收據不提供執行權。重新取得原選店與目前授權，禁止跨交易沿用第一次取得的執行器。
            try:
                with self.store.session(self.context) as (session, scope), session.command(scope) as command:
                    self.task(command.conn, task_id, original=task)
                    run = self.check(command, task, action)
                    if task["operation"] == NOTIFICATION_OPERATION and action == "reconcile":
                        # 不交付 dispatch。即使等待期間已確認失敗，這次也只能重播簽收證據。
                        run(command.conn)
                        self.require(command.conn, task["work_id"], manager=True)
                        run = None
                if run:
                    run()
            except (ValueError, VersionConflict) as exc:
                raise VersionConflictError("原操作已變更，請重新查核") from exc
        return self.view({"task_id": task_id})

    def check(self, command, task, action):
        try:
            available, run = self.prepare(command, task)
        except (ValueError, VersionConflict) as exc:
            raise VersionConflictError("無法確認原操作證據") from exc
        if available != action or not run:
            raise VersionConflictError("原操作目前不適用此復原方式")
        return run

    def guard_claim(self, original, conn):
        """領取租約後、交易提交前再核對。原工作、快照、版本及狀態均不可改變。"""
        current = self.task(conn, original["id"])
        if any(current[key] != value for key, value in original.items()
               if key not in {"lease_holder", "lease_fence_token", "lease_until", "updated_at"}):
            raise VersionConflictError("等候租約期間原操作已變更")
        self.require(conn, original["work_id"], manager=True)
        if current["lease_until"] and current["lease_until"] <= store_session_time(conn, self.context):
            raise VersionConflictError("原操作租約已過期")

    def prepare(self, command, task):
        command.require("MANAGER")
        conn = command.conn
        self.require(conn, task["work_id"], manager=True)
        now = store_session_time(conn, self.context)
        if task["kind"] != "ACTION" or any(task[k] and task[k] > now for k in ("lease_until", "next_run_at")):
            return None, None
        operation = task["operation"]
        action = "reconcile"
        if operation == NOTIFICATION_OPERATION and self.store.booking and task["status"] in SENT_OPEN | {"FAILED"}:
            action, run = self.notification(command, task)
        elif task["status"] not in SENT_OPEN:
            return None, None
        elif operation in ("booking.create", "aftercare.refund") and task["status"] != "VERIFYING":
            service = self.store.booking if operation == "booking.create" else self.store.refunds
            if not service:
                return None, None
            run = service.prepare_lookup(conn, self.context, task, guard=partial(self.guard_claim, task))
        else:
            return None, None
        self.task(conn, task["id"], original=task)
        self.require(conn, task["work_id"], manager=True)
        return action, run

    def check_source(self, command, task):
        """重播也重驗讀取權及原來源，已結束的任務不再要求可派送或待查。"""
        conn, work, snapshot = command.conn, task["work_id"], task["request_snapshot"]
        if task["operation"] == NOTIFICATION_OPERATION:
            self.delivery_route(conn, task)
        elif task["operation"] == "booking.create":
            booking = self.store.booking
            if not booking:
                raise PermissionError
            booking.authorize(conn, self.context, work, "lookup")
            booking.route(conn, self.context, work, "lookup", snapshot["quote"]["product_id"],
                          snapshot["party_size"], target=snapshot)
        elif task["operation"] == "aftercare.refund":
            refunds = self.store.refunds
            if not refunds:
                raise PermissionError
            order = snapshot["plan"]["order"]
            refunds.authorize(conn, self.context, work, "lookup")
            route = refunds._route(conn, self.context, work, order["order_id"], order["payment"]["id"], "lookup")
            refunds._check(conn, self.context, route, snapshot["plan"], lookup=True)
        else:
            raise PermissionError

    def delivery_route(self, conn, task):
        booking, work = self.store.booking, task["work_id"]
        if not booking:
            raise PermissionError
        booking.authorize(conn, self.context, work, "lookup")
        auth = BookingAuthority(conn, booking, self.context, work)
        target = auth.target
        if not auth.confirmed or target["order_id"] != task["request_snapshot"]["transaction_id"]:
            raise PermissionError
        route = booking.route(conn, self.context, work, "lookup", target["quote"]["product_id"],
                              target["party_size"], target=target)
        if not callable(getattr(route.delivery, "authorize", None)) or not callable(getattr(route.delivery, "send", None)):
            raise PermissionError
        return target, route

    def notification(self, command, task):
        conn, tenant, snapshot = command.conn, command.tenant, task["request_snapshot"]
        note = snapshot.get("notification_id")
        if (not note or task["postcondition_version"] != CONTRACT
                or task["business_key"] != f"{NOTIFICATION_OPERATION}:{note}"
                or snapshot.get("environment") != self.store.environment
                or snapshot.get("account_id") != snapshot.get("connector_account_id")):
            raise PermissionError
        command.bind(ResourceKind.NOTIFICATION, identifier(note))
        command.bind(ResourceKind.TOOL_ACCOUNT, identifier(snapshot["connector_account_id"]))
        scope = dict(tenant_id=tenant, work_id=task["work_id"], notification_id=note)
        self.store.booking.authorize(conn, self.context, task["work_id"], "lookup")
        state = review(conn, **scope, read_only=True)
        target, route = self.delivery_route(conn, task)
        if task["status"] in SENT_OPEN:
            return "reconcile", partial(review, **scope)
        if state["status"] != "FAILED" or state["next_action"] != "RESEND_NOTIFICATION":
            raise PermissionError
        work = get_work(conn, tenant_id=tenant, work_id=task["work_id"])
        self.store.threads.require_provider(conn, self.context, NOTIFICATION_OPERATION, route.delivery)
        if not work or route.delivery.authorize(conn, tenant_id=tenant, work=work, task=task,
                                                now=store_session_time(conn, self.context)) is not True:
            raise PermissionError
        route = replace(route, delivery=_Resend(self, task, route.delivery))
        service = self.store.booking._service(self.context, target, None, route, "lookup")
        return "resend", partial(service.send_notification, **scope, holder="support")


@dataclass
class _Resend:
    """由原通知服務在保留嘗試的交易內呼叫，只接受同一筆仍明確失敗的通知。"""
    recovery: Recovery
    original: dict
    delivery: object
    send: Callable = field(init=False)

    def authorize(self, conn, *, tenant_id, work, task, now):
        recovery = self.recovery
        if (tenant_id != recovery.context.tenant_id or work["id"] != task["work_id"]
                or task != self.original or task["status"] != "FAILED"):
            raise VersionConflictError("原通知狀態已變更")
        recovery.require(conn, task["work_id"], manager=True)
        _, route = recovery.delivery_route(conn, task)
        if route.delivery is not self.delivery:
            raise PermissionError
        recovery.store.threads.require_provider(conn, recovery.context, NOTIFICATION_OPERATION, self.delivery)
        if self.delivery.authorize(conn, tenant_id=tenant_id, work=work, task=task, now=now) is not True:
            raise PermissionError
        # 渠道判斷或等待期間可能撤銷同意、變更來源或失去工作權。
        current = review(conn, tenant_id=tenant_id, work_id=work["id"],
                         notification_id=task["request_snapshot"]["notification_id"], read_only=True)
        if current["status"] != "FAILED" or current["next_action"] != "RESEND_NOTIFICATION":
            raise VersionConflictError("原通知已不適用補送")
        _, fresh = recovery.delivery_route(conn, task)
        if fresh.delivery is not self.delivery:
            raise PermissionError
        recovery.store.threads.require_provider(conn, recovery.context, NOTIFICATION_OPERATION, self.delivery)
        recovery.task(conn, task["id"], original=task)
        recovery.require(conn, task["work_id"], manager=True)
        self.send = self.delivery.send
        return True
