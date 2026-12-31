"""受管據點復原。收據只代表受理，結果一律從原 Work 與不可變嘗試重讀。"""
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from db.repository.errors import VersionConflict
from db.repository.execution_repository import get_execution_task, list_tasks_for_work
from db.repository.ops_repository import assemble_trace, recovery_backlog
from db.repository.work_repository import get_work
from services.authorization.canonical_json import payload_hash
from services.delivery.orders import CONTRACT
from services.delivery.receipt_replay import NOTIFICATION_OPERATION
from services.delivery.service import review
from services.execution.policy import SENT_OPEN
from services.fulfillment.errors import FulfillmentError
from services.ops.recovery import RecoveryWorker
from services.organization.effective_scope import ResourceKind
from services.publication import schedule, worker as publications
from services.workbench.repository import parse_managed_publication_item_id
from services.workbench.service import WorkbenchService
from services.workbench.errors import VersionConflictError, WorkNotFoundError, WorkPhaseMismatchError

from .booking import BookingAuthority
from .connection import connections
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


def _identity(task):
    return {k: task[k] for k in ("id", "work_id", "operation", "request_hash", "business_key")}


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

    def require(self, conn, work=None, *, manager=False, write=False):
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
                              write=write or manager, manager=manager)

    def task(self, conn, task_id, *, original=None):
        task = get_execution_task(conn, tenant_id=self.context.tenant_id, task_id=task_id)
        if not task or (task["tenant_id"], task["id"]) != (self.context.tenant_id, task_id):
            raise _HttpError(404, "TASK_NOT_FOUND", "找不到此據點的操作")
        if original is not None and task != original:
            raise VersionConflictError("原操作已變更")
        return task

    def view(self, query, *, receipt=None, requested=None):
        if query and query.keys() != {"task_id"}:
            raise InvalidApplicationRequest("只能指定原操作")
        with self.store.session(self.context) as (session, scope), session.command(scope) as command:
            command.require("MANAGER", "OPERATOR")
            conn, tenant = command.conn, command.tenant
            if not query and self.store.threads is None and self.refresh:
                # 隔離旅程只保留原據點清單。指定操作與復原命令仍須有受管工作授權。
                check = partial(require_store_session, conn, self.context, self.store.repository,
                                self.store.environment, write=False, development=True)
                check()
                items = recovery_backlog(conn, tenant_id=tenant)
                self.refresh()
                check()
                return {"items": items}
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
            self.require(conn, work, manager=receipt is not None)
            if receipt is not None:
                # 來源 I/O 結果由原 worker 獨立落帳。若等待中撤權，不能向舊請求揭露結果。
                if _identity(task) != receipt:
                    raise VersionConflictError("原操作與受理紀錄不符")
                self.check_source(command, task, requested)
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
            detail["source"] = _source(task, self.store.environment)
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
            self.require(conn, work, manager=receipt is not None)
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
            receipt = _identity(task)
            if prior is None:
                if task["revision"] != revision:
                    raise VersionConflictError("原操作版本已變更")
                self.check(command, task, action)
                command.audit("RECOVERY_REQUESTED", task_id, operation=task["operation"], command=action,
                              revision=revision, work_id=task["work_id"])
                _save(conn, binding, digest, receipt)
            elif prior != receipt:
                raise VersionConflictError("原操作與受理紀錄不符")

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
        return self.view({"task_id": task_id}, receipt=receipt, requested=action)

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
        elif operation == "publication.update":
            run = Publication(self, task["work_id"], task).prepare(command)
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

    def check_source(self, command, task, requested):
        """重播也重驗讀取權及原來源，已結束的任務不再要求可派送或待查。"""
        conn, work, snapshot = command.conn, task["work_id"], task["request_snapshot"]
        if task["operation"] == NOTIFICATION_OPERATION:
            command.bind(ResourceKind.NOTIFICATION, identifier(snapshot["notification_id"]))
            command.bind(ResourceKind.TOOL_ACCOUNT, identifier(snapshot["connector_account_id"]))
            route = self.delivery_route(conn, task)
            if requested == "resend":
                self.authorize_delivery(conn, task, route)
        elif task["operation"] == "publication.update":
            Publication(self, work, task).account(command, task, "publication.read", replay=True)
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
        source = getattr(route.delivery, "source", None)
        if isinstance(source, Mapping) and any(source.get(key) != task["request_snapshot"].get(key)
                                               for key in ("connector_account_id", "environment", "producer")):
            raise PermissionError
        return route

    def authorize_delivery(self, conn, task, route):
        tenant = self.context.tenant_id
        work = get_work(conn, tenant_id=tenant, work_id=task["work_id"])
        self.store.threads.require_provider(conn, self.context, NOTIFICATION_OPERATION, route.delivery)
        if not work or route.delivery.authorize(conn, tenant_id=tenant, work=work, task=task,
                                                now=store_session_time(conn, self.context)) is not True:
            raise PermissionError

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
        route = self.delivery_route(conn, task)
        if task["status"] in SENT_OPEN:
            return "reconcile", partial(review, **scope)
        if state["status"] != "FAILED" or state["next_action"] != "RESEND_NOTIFICATION":
            raise PermissionError
        self.authorize_delivery(conn, task, route)
        dispatch = _Resend(self, task, route.delivery)
        service = self.store.booking.guarded_service(replace(route, delivery=dispatch), dispatch.before_commit)
        return "resend", partial(service.send_notification, **scope, holder="support")


@dataclass
class _Resend:
    """由原通知服務在保留嘗試的交易內呼叫，只接受同一筆仍明確失敗的通知。"""
    recovery: Recovery
    original: dict
    delivery: object
    permitted: bool = field(default=False, init=False)

    def authorize(self, conn, *, tenant_id, work, task, now):
        recovery = self.recovery
        if (tenant_id != recovery.context.tenant_id or work["id"] != task["work_id"]
                or task != self.original or task["status"] != "FAILED"):
            raise VersionConflictError("原通知狀態已變更")
        recovery.require(conn, task["work_id"], manager=True)
        route = recovery.delivery_route(conn, task)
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
        recovery.task(conn, task["id"], original=task)
        recovery.require(conn, task["work_id"], manager=True)
        self.permitted = True
        return True

    def before_commit(self, conn):
        # delivery.review 可能在等鎖後改判為不得派送。沒有經過本次 authorize 就沒有新嘗試。
        if not self.permitted:
            raise VersionConflictError("通知目前不適用補送")
        recovery = self.recovery
        route = recovery.delivery_route(conn, self.original)
        if route.delivery is not self.delivery:
            raise PermissionError
        recovery.store.threads.require_provider(conn, recovery.context, NOTIFICATION_OPERATION, self.delivery)
        recovery.require(conn, self.original["work_id"], manager=True)

    def send(self, *, tenant_id, business_key, snapshot, attempt_id):
        if (not self.permitted or tenant_id != self.recovery.context.tenant_id
                or business_key != self.original["business_key"] or snapshot != self.original["request_snapshot"]):
            raise PermissionError
        self.permitted = False
        return self.delivery.send(tenant_id=tenant_id, business_key=business_key, snapshot=snapshot,
                                  attempt_id=attempt_id)


def _source(task, environment):
    """即使來源失聯也只呈現耐久任務中的帳號。不得用目前替代帳號改寫歷史。"""
    data, operation = task["request_snapshot"], task["operation"]
    if operation == "booking.create":
        account = data.get("quote", {}).get("inventory_source", {}).get("account", {}).get("id")
    elif operation == "aftercare.refund":
        account = data.get("plan", {}).get("source", {}).get("connector")
    elif operation == NOTIFICATION_OPERATION:
        account = data.get("connector_account_id")
    elif operation in ("publication.update", "publication.read"):
        account = data.get("account")
    else:
        return None
    if not isinstance(account, str) or not account:
        return None
    return dict(account_id=account, environment=data.get("environment", environment))


def _scheduled(task):
    return "publication_id" in task["request_snapshot"]


def _group_dispatch(command, task, environment):
    """工作台 GROUP 沒有獨立發布單。原批准分項及派送事件必須同時指向這筆嘗試。"""
    item = task["request_snapshot"]
    if (not task["parent_task_id"] or task["postcondition_version"] != "service-revision-publication-v1"
            or item.get("operation") != task["operation"] or payload_hash(item) != task["request_hash"]):
        return False
    row = command.conn.execute("""
        SELECT w.work_type,g.business_key
          FROM execution_task t
          JOIN work w ON (w.tenant_id,w.id)=(t.tenant_id,t.work_id)
          JOIN execution_task g ON (g.tenant_id,g.work_id,g.id)=(t.tenant_id,t.work_id,t.parent_task_id)
          JOIN authorization_use u ON (u.tenant_id,u.root_task_id,u.id)=(g.tenant_id,g.id,g.authorization_use_id)
         WHERE t.tenant_id=%(tenant)s AND t.work_id=%(work)s AND t.id=%(task)s
           AND t.kind='ACTION' AND t.operation='publication.update' AND t.business_key=%(key)s
           AND t.request_hash=%(hash)s AND t.revision=%(revision)s
           AND g.kind='GROUP' AND g.parent_task_id IS NULL AND g.operation=t.operation
           AND g.business_key=u.root_business_key AND g.request_snapshot->'target_id'=t.request_snapshot->'resource_ref'
           AND g.request_hash=u.request_hash AND t.authorization_use_id=u.id
           AND t.manifest_item_id=t.request_snapshot->>'item_id'
           AND g.request_snapshot->'work_id'=jsonb_build_object('tenant_id',t.tenant_id,'id',t.work_id)
           AND EXISTS (
               SELECT FROM jsonb_array_elements(g.request_snapshot->'manifest_items') AS approved(item)
               WHERE approved.item=t.request_snapshot)
           AND NOT EXISTS (SELECT FROM channel_publication p
                           WHERE p.tenant_id=t.tenant_id AND p.business_key=t.business_key)
           AND EXISTS (
               SELECT FROM execution_attempt AS a JOIN work_event e
                 ON (e.tenant_id,e.work_id)=(t.tenant_id,t.work_id)
                AND e.event_type='execution.dispatch_started' AND e.schema_version='1.0'
                AND e.payload->>'task_id'=t.id::text AND e.payload->>'attempt_id'=a.id::text
                AND e.payload->>'business_key'=t.business_key AND e.payload->>'bound_account_id'=%(account)s
                AND e.payload->>'bound_environment'=%(environment)s
                WHERE (a.tenant_id,a.task_id)=(t.tenant_id,t.id)
                  AND a.attempt_kind='DISPATCH' AND a.request_hash=t.request_hash)
        """, dict(tenant=command.tenant, work=task["work_id"], task=task["id"], key=task["business_key"],
                  hash=task["request_hash"], revision=task["revision"], account=item["account"],
                  environment=environment)).fetchone()
    if not row:
        return False
    kind, root = row
    if kind == "IMPROVEMENT":
        parse_managed_publication_item_id(item.get("item_id"), channel=item["channel"], account=item["account"])
        return task["business_key"] == f"{root}:{item['item_id']}"
    return (kind == "SERVICE_REVISION"
            and task["business_key"] == f"publication.update:{task['work_id']}:{item['channel'].lower()}")


@dataclass
class Publication:
    """查核只認原 ACTION。排程由 publication.worker 領取，一般操作由 RecoveryWorker 領取。"""
    recovery: Recovery
    work: str
    original: dict | None = None
    resolved: dict = field(default_factory=dict, init=False)

    def require(self, conn, task, operation, connector):
        store, context = self.recovery.store, self.recovery.context
        if (task["work_id"] != self.work or task["tenant_id"] != context.tenant_id or task["kind"] != "ACTION"
                or self.original and operation != "publication.read"
                or not self.original and store.threads.authorize(conn, context, self.work, "publication.tick") is not True
                or store.threads.authorize(conn, context, self.work, operation) is not True):
            raise PermissionError
        store.threads.require_provider(conn, context, operation, connector)
        self.recovery.require(conn, self.work, manager=self.original is not None, write=True)
        if store.onboarding.connectors.get(task["request_snapshot"]["account"]) is not connector:
            raise PermissionError

    def account(self, command, task, operation, *, replay=False):
        store, context = self.recovery.store, self.recovery.context
        plan = task["request_snapshot"]
        account = identifier(plan.get("account"))
        command.bind(ResourceKind.TOOL_ACCOUNT, account)
        connector = store.onboarding.connectors.get(account)
        if (not connector or payload_hash(plan) != task["request_hash"]
                or store.threads.authorize(command.conn, context, self.work, operation) is not True):
            raise PermissionError
        accounts = connections(command, context, store, target=account)["accounts"]
        if (len(accounts) != 1 or accounts[0]["account_id"] != account or accounts[0]["channel"] != plan.get("channel")
                or not any(op["operation"] == operation and (not op["gaps"] or replay and op["gaps"] == ["RATE_LIMITED"])
                           and (operation == "publication.read" or op.get("publication_enabled") is True)
                           for op in accounts[0]["operations"])):
            raise PermissionError
        self.require(command.conn, task, operation, connector)
        return connector, accounts[0]

    def prepare(self, command):
        task = self.original
        if not command.conn.execute("""SELECT 1 FROM execution_attempt
            WHERE tenant_id=%s AND task_id=%s AND attempt_kind='DISPATCH' AND request_hash=%s""",
            (command.tenant, task["id"], task["request_hash"])).fetchone():
            raise PermissionError
        if _scheduled(task):
            if not self.recovery.store.selected_store:
                raise PermissionError
            self.in_flight(command, task)
            connector, _ = self.account(command, task, "publication.read")
            return partial(self.tick, connector)
        connector, account = self.account(command, task, "publication.read")
        if not any(item["task_id"] == task["id"] and item["work_id"] == self.work
                   and item["operation"] == task["operation"] and item["task_status"] == task["status"]
                   and item["source_status"] in ("UNKNOWN", "DISPATCHING", "PENDING")
                   for item in account["affected_works"]) and not _group_dispatch(command, task, account["environment"]):
            raise PermissionError
        return partial(self.reconcile, connector, store_session_time(command.conn, self.recovery.context).isoformat())

    def reconcile(self, connector, now):
        store, context = self.recovery.store, self.recovery.context
        worker = RecoveryWorker(store.repository._connection_factory, actor_id=context.actor["actor_id"],
                                connector=connector, policies=store.operation_policies)

        def after_quota(conn):
            self.require(conn, self.original, "publication.read", connector)
            self.recovery.guard_claim(self.original, conn)

        worker._storage = _CheckedAttempts(worker._storage, after_quota)
        result = worker.reconcile_task(context.tenant_id, self.original["id"], holder="support", now=now)
        if result and (result.get("action") == "BLOCK" or result.get("outcome") == "LEASE_CONTENDED"):
            raise VersionConflictError("原發布來源或查核條件已變更")

    def in_flight(self, command, task):
        current, row, _, _, due, now = schedule.load(command, self.original["id"])
        if (task["id"] != self.original["id"] or current["revision"] != self.original["revision"]
                or current["request_hash"] != self.original["request_hash"] or current["work_id"] != self.work
                or current["business_key"] != self.original["business_key"] or current["status"] not in SENT_OPEN
                or row["status"] not in ("PENDING", "UNKNOWN", "DISPATCHING") or due > now):
            raise VersionConflictError("排程目前無待查的原操作")

    def authorize(self, command, work, task, operation, now):
        if (not work or work["tenant_id"] != command.tenant or work["id"] != self.work
                or task["request_snapshot"].get("environment") != self.recovery.store.environment
                or operation not in {"publication.update", "publication.read"}):
            raise PermissionError
        if self.original:
            if operation != "publication.read":
                raise PermissionError
            self.in_flight(command, task)
        connector, _ = self.account(command, task, operation)
        plan = task["request_snapshot"]
        if self.resolved.get((plan["channel"], plan["account"])) is not connector:
            raise PermissionError
        if task["lease_holder"] and task["lease_until"] <= store_session_time(command.conn, self.recovery.context):
            raise VersionConflictError("等候來源期間排程租約已過期")
        return True

    def tick(self, connector):
        task = self.original
        plan = task["request_snapshot"]
        self.resolved[plan["channel"], plan["account"]] = connector
        with self.recovery.store.session(self.recovery.context) as (session, scope):
            result = publications.tick(session, scope, task["id"], connector, authorize=self.authorize)
            if result["last"].get("guard_rejected") or (
                    result["last"].get("reason") and not result["last"].get("attempt")):
                raise VersionConflictError("排程查核條件已變更")

    def resolve(self, tenant, channel, account, environment):
        store = self.recovery.store
        if tenant != self.recovery.context.tenant_id or environment != store.environment:
            raise PermissionError
        connector = store.onboarding.connectors.get(account)
        self.resolved[channel, account] = connector
        return connector


@dataclass
class _CheckedAttempts:
    """配額鎖可能等待。沿用 _Storage.record_attempt，在同一交易提交前再驗，拒絕即回滾。"""
    storage: object
    check: Callable

    def __getattr__(self, name):
        return getattr(self.storage, name)

    def record_attempt(self, conn, **args):
        self.storage.record_attempt(conn, **args)
        self.check(conn)


class ManagedWorkbench(WorkbenchService):
    """受管輪詢不能把有條件的排程誤交給一般發布流程。"""

    def run_worker_tick(self, tenant_id, work_id, now, *, context, refresh):
        recovery = Recovery(self._store, context, refresh)
        if tenant_id != context.tenant_id:
            raise PermissionError
        with self._store.session(context) as (session, scope):
            with session.command(scope) as command:
                recovery.require(command.conn, work_id, write=True)
                tasks = list_tasks_for_work(command.conn, tenant_id=tenant_id, work_id=work_id)
                actions = [task for task in tasks if task["kind"] == "ACTION"]
                if not actions or any(t["work_id"] != work_id or t["tenant_id"] != tenant_id or
                                      t["operation"] not in ("publication.update", "publication.read") for t in actions):
                    if not actions:
                        no_actions = True
                    else:
                        raise VersionConflictError("找不到原發布分項")
                else:
                    no_actions = False
                    routes = {_scheduled(t) for t in actions}
                    if len(routes) != 1:
                        raise VersionConflictError("同一工作不可混用兩種發布途徑")
                    if self._threads.authorize(command.conn, context, work_id, "publication.tick") is not True:
                        raise PermissionError
                    recovery.require(command.conn, work_id, write=True)
            if no_actions:
                work = self._repo.get_work(tenant_id, work_id)
                if work and work.get("status") and work["status"] not in ("RUNNING", "WAITING_EXTERNAL", "VERIFYING"):
                    raise WorkPhaseMismatchError(f"Work is {work['status']}, not RUNNING/WAITING_EXTERNAL")
                raise VersionConflictError("找不到原發布分項")
            if True in routes:
                if not self._store.selected_store:
                    raise PermissionError
                publication = Publication(recovery, work_id)
                publications.run_due(session, scope, work_id, publication.resolve, authorize=publication.authorize)
                result = self._repo.get_work(tenant_id, work_id)
            else:
                result = super().run_worker_tick(tenant_id, work_id, now)
            with session.command(scope) as command:
                recovery.require(command.conn, work_id, write=True)
            return result
