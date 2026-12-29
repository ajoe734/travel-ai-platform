"""UI-01。由登入端為每次登入持有一份，選項和原有 StoreSession 同生共滅。"""
from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock
from time import monotonic
from uuid import UUID, uuid4

from connectors.idempotency import request_hash
from db.repository import conversation_repository
from services.organization.context import StoreSession
from services.organization.effective_scope import Principal, Scope
from services.workbench.errors import VersionConflictError


def snapshot(scope):
    # revision 是 StoreSession.switch 每次重新產生的隨機值，前端僅取得可比對的摘要。
    return request_hash([scope.principal.tenant_id, scope.revision])


def current_scope(store, context):
    """在業務路由前核對登入端保留的選店、組織、角色與環境。不可補發原快照。"""
    if (context.subject_kind != "MERCHANT_USER" or "workbench:read" not in context.capabilities
            or not context.session_id or store.selected_store is None):
        raise PermissionError
    with store.session(context) as (session, scope), session.command(scope) as command:
        if (conversation_repository.scope(command.conn) != (context.tenant_id, store.environment)
                or command.role == "VIEWER" and "workbench:write" in context.capabilities):
            raise PermissionError
        return scope


@dataclass(frozen=True)
class StoreChoice:
    tenant_id: str
    label: str
    selection_id: str
    expires: float


@dataclass(frozen=True)
class StoreMenu:
    scope: Scope
    login_ref: str
    label: str
    choices: tuple[StoreChoice, ...]

    def public(self):
        return dict(store_label=self.label, login_ref=self.login_ref, store_snapshot=snapshot(self.scope),
                    store_choices=[dict(tenant_id=c.tenant_id, label=c.label, selection_id=c.selection_id)
                                   for c in self.choices])

    def target(self, selection_id):
        for choice in self.choices:
            if choice.selection_id == selection_id:
                return choice.tenant_id
        raise VersionConflictError("選店清單已失效，請重新查核")


class StoreSelection:
    """登入目錄只提供候選店名。沿用 StoreSession 的組織和有效成員查核。"""

    def __init__(self, context, session: StoreSession, scope: Scope, *, directory, clock=monotonic):
        self._session, self.scope = session, scope
        self._session_id, self._login_ref = context.session_id, uuid4().hex
        self._directory, self._clock, self._lock = directory, clock, RLock()
        self._options: dict[tuple[Scope, str, str], StoreChoice] = {}
        with self.selected_store(context), session.command(scope):
            pass

    @contextmanager
    def selected_store(self, context):
        with self._lock:
            session = self._session
            if (not self._session_id or context.session_id != self._session_id
                    or context.subject_kind != "MERCHANT_USER" or "workbench:read" not in context.capabilities
                    or context.actor["actor_kind"] != "EMPLOYEE" or context.actor["actor_id"] != session.actor
                    or self.scope.principal != Principal(context.tenant_id, session.org, session.actor)
                    or self.scope.location_ids != frozenset({context.tenant_id})):
                raise PermissionError
            yield session, self.scope

    def store_choices(self, context):
        with self.selected_store(context) as (session, scope):
            names = self._directory(context)
            with session.command(scope) as current:
                _, environment = conversation_repository.scope(current.conn)
            label = names.get(context.tenant_id)
            if not _label(label):
                raise PermissionError
            valid = {}
            for tenant, name in names.items():
                if tenant == context.tenant_id or not _label(name):
                    continue
                try:
                    if not isinstance(tenant, str) or str(UUID(tenant)) != tenant:
                        continue
                    # 使用 switch 的同一個據點交易。列出選項時不改變已選店，也不讀取營運資料。
                    with session._store(tenant):
                        if conversation_repository.scope(session.conn) != (tenant, environment):
                            continue
                except (PermissionError, ValueError):
                    continue
                now = self._clock()
                key = (scope, tenant, name)
                option = self._options.get(key)
                if not option or option.expires <= now:
                    option = StoreChoice(tenant, name, uuid4().hex, now + 120)
                valid[key] = option
            self._options = valid
            return StoreMenu(scope, self._login_ref, label, tuple(valid.values()))

    def select_store(self, context, selection_id):
        # 同一登入序列化選取。重讀目錄及原授權，消耗後即使切換失敗也不得重送舊選項。
        with self.selected_store(context) as (session, scope):
            option = next((item for (original, _, _), item in self._options.items()
                           if original == scope and item.selection_id == selection_id), None)
            if option is None:
                raise VersionConflictError("選店清單已失效，請重新查核")
            self._options.clear()
            names = self._directory(context)
            with session.command(scope):
                if self._clock() >= option.expires or names.get(option.tenant_id) != option.label:
                    raise VersionConflictError("選店清單已失效，請重新查核")
            self.scope = session.switch(option.tenant_id)
            return self.scope


def _label(value):
    return isinstance(value, str) and 0 < len(value) <= 120 and value.strip() == value and value.isprintable()
