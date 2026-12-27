"""旅客工作投影。身分及訂單取自同一次短交易，不載入商家工作台資料。"""
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from db.repository import work_repository
from services.workbench.errors import WorkNotFoundError
from services.workbench.repository import PostgresWorkbenchRepository
from .http import check_traveler_binding


def project_work(repository, authorize, context, work_id):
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
        orders = conn.execute("""SELECT o.id::text FROM work_context x
            LEFT JOIN order_record o ON (o.tenant_id,o.id)=(x.target_tenant_id,x.target_id)
                AND o.tenant_id=x.tenant_id AND o.case_id=%s
            WHERE x.tenant_id=%s AND x.work_id=%s AND x.ref_kind='ORDER' LIMIT 2""",
            (work["case_id"], tenant, work_id)).fetchall()
        if len(orders) > 1 or (orders and not orders[0][0]):
            raise PermissionError("訂單關聯不明")
        order_id = orders[0][0] if orders else None
        if authorize(conn, context, work, order_id) is not True:
            raise PermissionError
        return dict(status=work["status"], order_ref=order_id, next_step="請依通知接續")


@dataclass(frozen=True)
class TravelerWork:
    """受管登入目錄僅提供 Binding，不能指定回傳內容或替資料庫判定授權。"""
    repository: PostgresWorkbenchRepository
    binding: Callable
    environment: str

    def __call__(self, context, work_id):
        return project_work(self.repository, self._authorize, context, work_id)

    def _authorize(self, conn, context, work, order_id):
        if not context.session_id:
            raise PermissionError
        try:
            binding = self.binding(conn, context, work["id"])
            if binding["work_revision"] != work["revision"]:
                raise PermissionError
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise PermissionError("旅客授權不符或失效") from exc
        check_traveler_binding(conn, context, binding, self.environment,
                               work=work["id"], case=work["case_id"], principal=work["principal"],
                               resource=order_id or work["id"], purposes={"traveler:work:read"})
        return True
