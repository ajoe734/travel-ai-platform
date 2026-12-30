"""受管據點復原。收據只代表受理，結果一律從原 Work 與不可變嘗試重讀。"""
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from db.repository.execution_repository import get_execution_task
from db.repository.ops_repository import assemble_trace, recovery_backlog
from services.workbench.errors import VersionConflictError

from .http import AuthenticatedContext, InvalidApplicationRequest, _HttpError, require_store_session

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
            self.task(conn, task["id"], original=task)
            self.require(conn, work)
            return detail

    def request(self, action, payload, key):
        if (payload.keys() != {"task_id", "expected_revision"} or action not in {"reconcile", "resend"}
                or type(payload["expected_revision"]) is not int or payload["expected_revision"] < 1):
            raise InvalidApplicationRequest("查核或補送需要原操作及其版本")
        identifier(payload["task_id"])
        raise VersionConflictError("原操作目前不適用此復原方式")
