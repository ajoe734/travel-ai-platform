"""受管據點的導入、營運與通知。每次重新查核身分，僅使用當前據點的資料。"""
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

from db.repository.ops_repository import recovery_backlog
from services.delivery.service import notification_center
from services.insights import build_store_sources_for_context, build_four_axis_overview
from services.insights.improvement_metrics import calculate_observations, source_zone
from services.onboarding.service import Onboarding
from services.organization.context import StoreSession
from services.organization.effective_scope import Principal, ResourceKind, Scope
from .http import InvalidApplicationRequest, _HttpError
from .threads import _production_account

# 需要題庫派送協作器才能執行的來源索引與撤回命令。
_SOURCE_DISPATCH_ACTIONS = frozenset({
    "SOURCE", "SOURCE_REPLAY", "SOURCE_WITHDRAW", "REPLAY_SOURCE", "WITHDRAW_SOURCE",
})
_UNTRUSTED_ONBOARDING_ARGS = frozenset({
    "organization_id", "actor_id", "run_id", "vertical_key", "question_bank",
    "source_dispatcher", "ingestion_connector", "source_resolver", "authority",
})


def build_onboarding_runtime(onboarding, *, environment: str, source_dispatcher=None):
    """導入服務唯一建構點：驗證連接器環境與題庫派送協作器綁定。

    題庫母卡後續由此介面（或 ``create_application(..., onboarding=..., onboarding_dispatcher=...)``）
    注入負責來源索引與撤回的 ``source_dispatcher``。尚未注入時回傳 ``(onboarding, None)``；
    受管入口對需要題庫派送的命令明確回報 422 ``CAPABILITY_UNAVAILABLE``，不靜默略過。
    """
    if not isinstance(onboarding, Onboarding) or not isinstance(onboarding.connectors, Mapping):
        raise ValueError("導入需要組織與導入服務")
    if any(_production_account(c) != (environment == "PRODUCTION") for c in onboarding.connectors.values()):
        raise ValueError("導入連接器環境不符")
    attached = getattr(onboarding, "source_dispatcher", None)
    if source_dispatcher is not None:
        if attached is not None and attached is not source_dispatcher:
            raise ValueError("題庫與來源派送器必須來自同一受管組裝")
        if attached is None:
            raise ValueError("導入服務尚未綁定指定的來源派送器")
        dispatcher = source_dispatcher
    else:
        dispatcher = attached
    bank = getattr(onboarding, "question_bank", None)
    if bank is not None or dispatcher is not None:
        if (bank is None or dispatcher is None
                or getattr(dispatcher, "index_change_coordinator", None) is not bank
                or not callable(getattr(onboarding, "change_with_question_bank", None))):
            raise ValueError("題庫與來源派送器必須來自同一受管組裝")
    return onboarding, dispatcher


@dataclass(frozen=True)
class ReportingScope:
    """部署端指定報表歸屬案件與營業時區。案件的存取權仍由當次交易判定。"""

    case_id: str
    timezone: str

    def __post_init__(self):
        if str(UUID(str(self.case_id))) != self.case_id:
            raise ValueError("報表案件必須是標準 UUID")
        try:
            source_zone(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("無效的據點時區") from exc


def read_notifications(repository, tenant_id, work_id):
    with repository.short_tx(tenant_id) as conn:
        return notification_center(conn, tenant_id=tenant_id, work_id=work_id)


class StoreServices:
    def __init__(self, repository, organization_id, onboarding, reporting, *,
                 environment: str = "PRODUCTION", source_dispatcher=None,
                 selected_store=None, threads=None):
        self.repository = repository
        self.environment = environment
        if selected_store is not None and not callable(selected_store):
            raise ValueError("須由登入服務提供選店範圍")
        self.selected_store = selected_store
        self.threads = threads
        self.organization_id = str(UUID(str(organization_id)))
        self.onboarding, self.dispatcher = build_onboarding_runtime(
            onboarding, environment=environment, source_dispatcher=source_dispatcher,
        )
        if reporting is None:
            reporting = {}
        if not isinstance(reporting, Mapping) or any(
            str(UUID(str(tenant))) != tenant or not isinstance(scope, ReportingScope)
            for tenant, scope in reporting.items()
        ):
            raise ValueError("報表須依據點設定案件和時區")
        self.reporting = dict(reporting)

    @contextmanager
    def session(self, context):
        actor = context.actor
        if actor["actor_kind"] != "EMPLOYEE" or actor["actor_id"] != self.repository._actor_id:
            raise PermissionError
        if self.selected_store is not None and context.subject_kind == "MERCHANT_USER":
            if not context.session_id:
                raise PermissionError
            # 登入服務持有原選店與當次快照。換店或撤權後不能補發原範圍。
            with self.selected_store(context) as (session, scope):
                if (not isinstance(session, StoreSession) or not isinstance(scope, Scope)
                        or session.org != self.organization_id or session.actor != actor["actor_id"]
                        or scope.principal != Principal(context.tenant_id, session.org, session.actor)
                        or scope.location_ids != frozenset({context.tenant_id})):
                    raise PermissionError
                yield session, scope
            return
        # switch 和 command 分別在閒置連線開始新交易，重驗組織及成員。
        with self.repository._connection_factory() as conn:
            try:
                session = StoreSession(conn, organization_id=self.organization_id, actor_id=actor["actor_id"])
                scope = session.switch(context.tenant_id)
            except ValueError as exc:
                raise PermissionError from exc
            yield session, scope

    _session = session

    def available_views(self, context):
        """只回傳此版本已接通且可讀取的據點功能。清單不構成後續操作的授權。"""
        if context.subject_kind != "MERCHANT_USER" or "workbench:read" not in context.capabilities:
            return []
        try:
            with self.session(context) as (session, scope), session.command(scope) as command:
                command.require("MANAGER", "OPERATOR")
                views = ["support"]
                if command.role == "MANAGER":
                    views.append("onboarding")
                report = self.reporting.get(command.tenant)
                if report:
                    try:
                        command.bind(ResourceKind.QUERY, report.case_id)
                    except PermissionError:
                        pass
                    else:
                        views.append("metrics")
                return views
        except PermissionError:
            return []

    def view(self, context, group):
        with self._session(context) as (session, scope), session.command(scope) as command:
            command.require("MANAGER", "OPERATOR")
            if group == "support":
                return {"items": recovery_backlog(command.conn, tenant_id=command.tenant)}
            report = self.reporting.get(command.tenant)
            if group != "metrics" or report is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未設定此據點的報表")
            case = command.bind(ResourceKind.QUERY, report.case_id)
            now = command.conn.execute("SELECT clock_timestamp()").fetchone()[0]
            as_of = now.isoformat()
            sources = build_store_sources_for_context(
                command, timezone=report.timezone, as_of=as_of, version="db-v1",
                required_cost_kinds=("fulfillment",))
            end = now.astimezone(source_zone(report.timezone)).date() + timedelta(days=1)
            start = end - timedelta(days=30)
            observations = calculate_observations(
                sources, tenant_id=command.tenant, store_id=command.tenant,
                case_id=case.resource_id, start=start, end=end)
            return dict(build_four_axis_overview(observations, as_of=as_of), start=start.isoformat(),
                        end=end.isoformat(), timezone=report.timezone, as_of=as_of)

    def onboard(self, context, payload):
        service, dispatcher = self.onboarding, self.dispatcher
        if not isinstance(payload, dict):
            raise InvalidApplicationRequest("導入命令必須是物件")
        action, channel = payload.get("action"), payload.get("channel")
        revision, args = payload.get("expected_revision"), payload.get("args", {})
        if (payload.keys() - {"action", "channel", "expected_revision", "args"}
                or not isinstance(action, str) or not action.strip()
                or not isinstance(channel, str) or not channel.strip()
                or type(revision) is not int or revision < 0 or not isinstance(args, dict)
                or args.keys() & _UNTRUSTED_ONBOARDING_ARGS):
            raise InvalidApplicationRequest("導入命令的欄位或型別無效")
        if action == "START" and any(key in args and not isinstance(args[key], list) for key in ("services", "work")):
            raise InvalidApplicationRequest("導入服務與工作必須使用清單")
        if (getattr(service, "source_dispatcher", None) is not dispatcher
                or getattr(dispatcher, "index_change_coordinator", None) is not getattr(service, "question_bank", None)):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "受管來源與題庫綁定已變更")
        if dispatcher is None and (action in _SOURCE_DISPATCH_ACTIONS
                                   or (action == "START" and args.get("sources"))):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝受管來源與題庫")
        if (dispatcher is not None and action != "RESUME"
                and (not context.session_id or "journeys:offline" in context.capabilities)):
            # 登記受管題庫不授予隔離旅程帳號寫入權。實際操作仍須在交易內重驗角色。
            raise PermissionError

        with self._session(context) as (session, scope):
            try:
                if action != "RESUME" and dispatcher is not None:
                    # 受管導入服務會在自己的交易提交後透過同一派送器更新題庫。
                    return service.change_with_question_bank(session, scope, channel, revision, action, **args)
                with session.command(scope) as command:
                    if action == "RESUME":
                        return service.resume(command, channel)
                    return service.change(command, channel, revision, action, **args)
            except (KeyError, TypeError, ValueError) as exc:
                raise InvalidApplicationRequest(str(exc)) from exc
