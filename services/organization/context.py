"""由登入服務持有 StoreSession。每個命令都重新驗證，禁止把交易物件帶出命令。"""
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from db.repository import approval_repository, full_v1
from .effective_scope import Principal, Resource, ResourceKind, Scope, resolve_resource


@dataclass(frozen=True)
class ExecutionContext:
    _connection: object
    scope: Scope
    role: str

    @property
    def conn(self):
        if self._connection is None:
            raise PermissionError("交易已結束")
        if not self._connection.execute("""SELECT 1 FROM store_membership WHERE tenant_id=%s
            AND actor_id=%s AND store_role=%s""", (self.tenant, self.actor, self.role)).fetchone():
            raise PermissionError("據點或身分已失效")
        return self._connection

    @property
    def tenant(self):
        return self.scope.principal.tenant_id

    @property
    def actor(self):
        return self.scope.principal.actor_id

    def require(self, *roles):
        if self.role not in roles:
            raise PermissionError("據點角色不符")

    def audit(self, action, subject, **detail):
        self.conn.execute("""INSERT INTO scope_event(tenant_id,actor_id,action,subject,detail)
                             VALUES (%s,%s,%s,%s,%s)""",
                          (self.tenant, self.actor, action, subject, Jsonb(detail)))

    def bind(self, kind, key):
        """從正式儲存層取得識別，只有當前據點的資料可產生參考。"""
        if kind in (ResourceKind.TOOL_ACCOUNT, ResourceKind.DRAFT):
            self.require("MANAGER", "OPERATOR")
        query = {
            ResourceKind.DRAFT: "SELECT id FROM work WHERE id=%s AND status='DRAFT'",
            ResourceKind.QUERY: "SELECT id FROM case_record WHERE id=%s",
            ResourceKind.FILE: "SELECT id FROM asset WHERE id=%s AND scan_status='CHECKED' "
                               "AND lifecycle_status NOT IN ('REJECTED','REVOKED','EXPIRED')",
            ResourceKind.NOTIFICATION: "SELECT id FROM notification_condition WHERE id=%s",
            ResourceKind.TOOL_ACCOUNT: "SELECT id FROM source_account WHERE id=%s",
        }[kind]
        row = self.conn.execute(query, (key,)).fetchone()
        if not row:
            raise PermissionError("資源不存在或未授權")
        return Resource(kind, self.scope, self.tenant, str(row[0]))

    def resolve(self, kind, resource):
        key = resolve_resource(self.scope, self.scope, kind, resource)
        return self.bind(kind, key).resource_id


class StoreSession:
    def __init__(self, conn, *, organization_id, actor_id):
        self.conn = conn
        self.org = str(UUID(str(organization_id)))
        self.actor = str(UUID(str(actor_id)))
        self._selected = None

    @contextmanager
    def _store(self, tenant):
        with full_v1.store_transaction(self.conn, tenant_id=tenant, actor_id=self.actor):
            approval_repository.lock_authority(self.conn, tenant)
            row = self.conn.execute("""SELECT m.store_role,m.granted_at,m.login_role
                FROM store_membership m JOIN tenant t ON t.id=m.tenant_id
                WHERE t.organization_id=%s AND t.id=%s AND m.actor_id=%s
                ORDER BY m.granted_at DESC LIMIT 1""", (self.org, tenant, self.actor)).fetchone()
            if not row:
                raise PermissionError("不屬於本組織")
            yield row

    def switch(self, tenant_id):
        self._selected = None
        tenant = str(UUID(str(tenant_id)))
        with self._store(tenant) as membership:
            scope = Scope(Principal(tenant, self.org, self.actor), uuid4().int, frozenset({tenant}))
        self._selected = scope, membership
        return scope

    @contextmanager
    def command(self, expected: Scope):
        if not self._selected or self._selected[0] != expected:
            raise PermissionError("請重新選取據點")
        with self._store(expected.principal.tenant_id) as membership:
            if self._selected != (expected, membership):
                raise PermissionError("成員授權已變更")
            ctx = ExecutionContext(self.conn, expected, membership[0])
            try:
                yield ctx
            finally:
                object.__setattr__(ctx, "_connection", None)

    def overview(self, locations):
        """只合看工作數，不將多店範圍交給寫入路徑。"""
        result = {}
        for tenant in sorted({str(UUID(str(key))) for key in locations}):
            try:
                with self._store(tenant):
                    result[tenant] = self.conn.execute(
                        "SELECT count(*) FROM work WHERE status NOT IN ('FAILED','CANCELLED','COMPLETED')"
                    ).fetchone()[0]
            except PermissionError:
                continue
        if not result:
            raise PermissionError("無可用據點")
        return result


def change_member(ctx, actor_id, *, role=None, login=None, expires_at=None):
    """撤權或替換授權。失去執行權時由本次操作的主管承接未完成工作。"""
    ctx.require("MANAGER")
    target = str(UUID(str(actor_id)))
    if target == ctx.actor or (role is not None and (not login or len(login.encode()) > 63)):
        raise ValueError("成員或登入身分不符")
    ctx.conn.execute("SELECT change_member(%s,%s,%s,%s)", (target, login, role, expires_at))
    if role in ("MANAGER", "OPERATOR"):
        return []
    return _take_pending(ctx, target)


def roster(ctx):
    ctx.require("MANAGER")
    return [dict(actor_id=str(actor), role=role, expires_at=deadline, active=active)
            for actor, role, deadline, active in ctx.conn.execute("SELECT * FROM store_roster()")]


def recover_expired(ctx):
    """主管接續本店已無執行權的成員工作。重跑依最新 ownership 去重。"""
    members = roster(ctx)
    executors = {m["actor_id"] for m in members if m["active"] and m["role"] in ("MANAGER", "OPERATOR")}
    # 管理端可直接降為 VIEWER，名冊未必另有失效紀錄。
    lost = {m["actor_id"] for m in members} - executors
    return [work for target in sorted(lost) for work in _take_pending(ctx, target)]


def _take_pending(ctx, target):
    owner = dict(actor_kind="EMPLOYEE", actor_id=ctx.actor)
    rows = ctx.conn.execute("""SELECT w.case_id,w.id FROM work w
        LEFT JOIN LATERAL (SELECT actor_id,actor_kind FROM ownership o WHERE o.tenant_id=w.tenant_id
            AND o.work_id=w.id AND o.scope='EXECUTION' ORDER BY owner_revision DESC LIMIT 1) last ON true
        WHERE w.tenant_id=%s AND w.status NOT IN ('FAILED','COMPLETED','CANCELLED')
          AND coalesce(last.actor_kind,w.principal->>'actor_kind')='EMPLOYEE'
          AND coalesce(last.actor_id::text,w.principal->>'actor_id')=%s
        ORDER BY w.case_id,w.id FOR UPDATE OF w""", (ctx.tenant, target)).fetchall()
    # Case 回覆與 Work 執行可由不同人負責，保留其他仍有效的回覆人。
    for case, work in rows:
        revision = ctx.conn.execute("""UPDATE case_record SET owner_revision=owner_revision+1
            WHERE tenant_id=%s AND id=%s RETURNING owner_revision""", (ctx.tenant, case)).fetchone()[0]
        ctx.conn.execute("""INSERT INTO ownership(tenant_id,case_id,work_id,scope,owner_revision,actor_kind,actor_id)
            VALUES(%s,%s,%s,'EXECUTION',%s,'EMPLOYEE',%s)""", (ctx.tenant, case, work, revision, ctx.actor))
        ctx.audit("REASSIGN", work, previous=target)
    replies = ctx.conn.execute("""UPDATE case_record SET owner_revision=owner_revision+1,current_owner=%s
        WHERE tenant_id=%s AND status='OPEN' AND current_owner->>'actor_kind'='EMPLOYEE'
        AND current_owner->>'actor_id'=%s RETURNING id,owner_revision""", (Jsonb(owner), ctx.tenant, target))
    for case, revision in replies.fetchall():
        ctx.conn.execute("""INSERT INTO ownership(tenant_id,case_id,scope,owner_revision,actor_kind,actor_id)
            VALUES(%s,%s,'REPLY',%s,'EMPLOYEE',%s)""", (ctx.tenant, case, revision, ctx.actor))
        ctx.audit("REASSIGN_REPLY", case, previous=target)
    return [str(work) for _, work in rows]
