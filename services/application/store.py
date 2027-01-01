"""受管據點的導入與營運。每次重新查核身分，僅使用當前據點的資料。"""
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

from psycopg import OperationalError

from services.authorization.temporal import parse_timestamp
from services.insights import (
    FxRate,
    InsightError,
    InsightService,
    build_four_axis_overview,
    summarize_cost_provenance,
    summarize_currency_comparison,
    summarize_customer_breakdown,
    summarize_operations_breakdown,
)
from services.insights.improvement_metrics import (
    Source,
    calculate_observations,
    local_cutoffs,
    source_zone,
)
from services.onboarding.service import Onboarding
from services.ops.recovery import inspect_connection
from services.organization.context import StoreSession
from services.organization.effective_scope import Principal, ResourceKind, Scope
from services.source_context import ragflow_sync as sync
from services.workbench.errors import VersionConflictError
from .connection import connection_command, connections
from .http import InvalidApplicationRequest, _HttpError, require_store_session, store_session_time
from .improvement import ImprovementPlan, STORE_REFS, delegate, planning, validate_plans
from .recovery import Recovery, identifier
from .journey import _request, _save
from .knowledge import SourceKnowledge
from .rules import Rules
from .settings import export_source, member_command, notification_command, settings
from .terms import MerchantTerms, TERM_ACTIONS
from .threads import _production_account

# 需要題庫派送協作器才能執行的來源索引與撤回命令。
_REPLAY_ACTIONS = frozenset({"SOURCE_REPLAY", "REPLAY_SOURCE", "REFRESH_QUESTIONS"})
_WITHDRAW_ACTIONS = frozenset({"SOURCE_WITHDRAW", "WITHDRAW_SOURCE"})
DOCUMENT_ACTIONS = _REPLAY_ACTIONS | _WITHDRAW_ACTIONS | {"RECONCILE_SOURCE"}
_UNTRUSTED_ONBOARDING_ARGS = frozenset({
    "organization_id", "actor_id", "run_id", "vertical_key", "question_bank",
    "require_index_change", "on_index_change", "withdraw_governance",
    "source_dispatcher", "ingestion_connector", "source_resolver", "authority", "document_guard",
})


def _source_receipt(result):
    """只投影商家可見的來源狀態與題庫收據，排除供應商識別及原文。"""
    visible = {k: result[k] for k in ("source_id", "revision", "index_state", "status", "retryable",
                                      "index_change_error") if k in result}
    if "index_change" in result:
        change = result["index_change"]
        if isinstance(change, Mapping):
            sanitized = {k: change[k] for k in ("bank_id", "status", "retryable", "refresh_status",
                                                "measurement") if k in change}
            if "merchant" in change and isinstance(change["merchant"], Mapping):
                merchant = change["merchant"]
                sanitized["merchant"] = {k: merchant[k] for k in (
                    "schema_version", "tenant_id", "status", "can_answer", "unreliable",
                    "not_measured", "missing", "conflicts", "questions", "coverage", "quality",
                ) if k in merchant}
            visible["index_change"] = sanitized
        else:
            visible["index_change"] = change
    return visible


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
    target_currency: str | None = None
    target_scale_ref: str | None = None
    fx_rates: tuple[FxRate, ...] = ()
    minimum_sample: int = 1
    plans: tuple[ImprovementPlan, ...] = ()

    def __post_init__(self):
        if str(UUID(str(self.case_id))) != self.case_id:
            raise ValueError("報表案件必須是標準 UUID")
        try:
            source_zone(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("無效的據點時區") from exc
        if (type(self.minimum_sample) is not int or self.minimum_sample < 1 or not isinstance(self.fx_rates, tuple)
                or any(not isinstance(rate, FxRate) or not rate.expires_at for rate in self.fx_rates)):
            raise ValueError("樣本門檻或匯率期限無效")
        summarize_currency_comparison((), target_currency=self.target_currency,
                                      target_scale_ref=self.target_scale_ref, fx_rates=self.fx_rates)
        validate_plans(self)


def _window(query, now, timezone):
    zone = source_zone(timezone)
    tomorrow = now.astimezone(zone).date() + timedelta(days=1)
    start, end = tomorrow - timedelta(days=30), tomorrow
    if query:
        try:
            if set(query) != {"start", "end"}:
                raise ValueError
            start, end = date.fromisoformat(query["start"]), date.fromisoformat(query["end"])
            if (not start < end <= tomorrow or start.isoformat() != query["start"]
                    or end.isoformat() != query["end"]):
                raise ValueError
            local_cutoffs((start, end), zone)
        except (TypeError, ValueError) as exc:
            raise InvalidApplicationRequest("期間須指定據點當地起日及不包含的迄日") from exc
    return start, end


def _breakdown(kind, records, lower, upper):
    if kind == "order":
        result = summarize_cost_provenance(records, period_start=lower.isoformat(), period_end=upper.isoformat())
        # 成本類別及渠道只顯示金額和缺口，明細中的原始 thread、來源或費用識別不出站。
        visible = ("actual_by_unit", "estimated_by_unit", "incomplete_count", "manual_remediation_count")
        totals = {group: {key: {k: row[k] for k in visible if k in row} for key, row in result[group].items()}
                  for group in ("costs_by_kind", "costs_by_channel")}
        return dict(totals, settlement_by_unit=result["settlement_by_unit"],
                    missing_count=len(result["missing_cost_ids"]), missing_cost_is_not_zero=True)
    rows = [row for row in records if lower <= row["created_at"] < upper]
    return summarize_operations_breakdown(rows) if kind == "work" else summarize_customer_breakdown(rows)


def _read_source(command, kind, ref, *, timezone, as_of, required_cost_kinds=("fulfillment",)):
    from services.insights import sources as insight_sources

    command.require("MANAGER", "OPERATOR")
    source_zone(timezone)
    parse_timestamp(as_of)
    tenant, conn = command.tenant, command.conn
    if kind == "order":
        records = insight_sources.repo.read_improvement_order_rows(conn, tenant_id=tenant, as_of=as_of)
        rows = insight_sources._build_order_rows(records, date_basis="order", required_cost_kinds=required_cost_kinds)
    elif kind == "work":
        records = insight_sources.repo.read_improvement_work_rows(conn, tenant_id=tenant, as_of=as_of)
        rows = insight_sources._build_work_rows(records)
    else:
        records = insight_sources.repo.read_improvement_case_rows(conn, tenant_id=tenant, as_of=as_of)
        rows = insight_sources._build_case_rows(records)
    snapshot = Source(
        tenant_id=tenant,
        store_id=tenant,
        ref=ref,
        version="db-v1",
        updated_at=as_of,
        timezone=timezone,
        kind=kind,
        rows=rows,
        status="ok",
        promotion=False,
        date_basis="order" if kind == "order" else f"{kind}_created",
    )
    return (snapshot,), records


def _report(command, scope, query, context):
    case = command.bind(ResourceKind.QUERY, scope.case_id)
    tenant, conn = command.tenant, command.conn
    now = store_session_time(conn, context)
    start, end = _window(query, now, scope.timezone)
    lower, upper = local_cutoffs((start, end), source_zone(scope.timezone))
    as_of = now.isoformat()
    observations, breakdown = [], {}
    calculate = partial(calculate_observations, tenant_id=tenant, store_id=tenant, case_id=case.resource_id,
                        start=start, end=end, minimum_sample=scope.minimum_sample)
    for kind, ref in STORE_REFS.items():
        try:
            with conn.transaction():
                snapshots, records = _read_source(
                    command, kind, ref, timezone=scope.timezone, as_of=as_of,
                    required_cost_kinds=("fulfillment",))
                values = calculate(snapshots)
                breakdown[kind] = _breakdown(kind, records, lower, upper)
        except (OperationalError, TimeoutError, ConnectionError, ValueError):
            # 各來源在獨立 savepoint 回讀。缺失資料不得假作空集合或零值。
            failed = Source(tenant, tenant, ref, "db-v1", as_of, scope.timezone, kind, status="failed")
            values = calculate((failed,))
            breakdown[kind] = None
        observations.extend(values)
    overview = build_four_axis_overview(observations, target_currency=scope.target_currency,
        target_scale_ref=scope.target_scale_ref, fx_rates=scope.fx_rates, as_of=as_of)
    return dict(overview, start=start.isoformat(), end=end.isoformat(), timezone=scope.timezone,
                as_of=as_of, breakdown=breakdown)


class StoreServices:
    def __init__(self, repository, organization_id, onboarding, reporting, *,
                 environment: str = "PRODUCTION", source_dispatcher=None,
                 selected_store=None, threads=None, member_login=None, operation_policies=None,
                 booking=None, refunds=None, onboarding_terms=None):
        self.repository = repository
        self.environment = environment
        if selected_store is not None and not callable(selected_store):
            raise ValueError("須由登入服務提供選店範圍")
        if member_login is not None and not callable(member_login):
            raise ValueError("據點成員須使用受管登入目錄")
        if onboarding_terms is not None and not callable(onboarding_terms):
            raise ValueError("商家補充須使用受管授權來源")
        if operation_policies is not None and not isinstance(operation_policies, Mapping):
            raise ValueError("操作政策須依據點、帳號、環境及操作設定")
        self.selected_store = selected_store
        self.member_login = member_login
        self.onboarding_terms = onboarding_terms
        self.operation_policies = operation_policies if operation_policies is not None else {}
        self.threads = threads
        self.booking, self.refunds = booking, refunds
        self.organization_id = str(UUID(str(organization_id)))
        self.onboarding, self.dispatcher = build_onboarding_runtime(
            onboarding, environment=environment, source_dispatcher=source_dispatcher,
        )
        self.knowledge = SourceKnowledge(self)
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
                        or (context.store_revision is not None and context.store_revision != scope.revision)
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
                if context.session_id:
                    try:
                        require_store_session(command.conn, context, self.repository, self.environment, write=False)
                    except PermissionError:
                        return views
                    views.append("connection")
                    if command.role == "MANAGER":
                        views.append("settings")
                        if callable(getattr(self.onboarding.authority, "permits", None)):
                            views.append("rules")
                return views
        except PermissionError:
            return []

    def inspect(self, context, body, refresh):
        """支援票沒有商家成員權限。進入、查閱、退出各自提交稽核。"""
        if (context.subject_kind != "SUPPORT" or context.capabilities != {"support.inspect"}
                or not context.session_id or context.actor["actor_kind"] != "EMPLOYEE"
                or context.actor["actor_id"] != self.repository._actor_id):
            raise PermissionError
        if body.keys() != {"approval_id"}:
            raise InvalidApplicationRequest("支援票只接受批准識別")
        approval = identifier(body["approval_id"])
        with self.repository._connection_factory() as conn:
            refresh()
            with conn.transaction():
                store_session_time(conn, context)
            result = inspect_connection(conn, tenant_id=context.tenant_id, actor_id=context.actor["actor_id"],
                                        approval_id=approval)
            refresh()
            with conn.transaction():
                store_session_time(conn, context)
            if not result:
                raise PermissionError
            return {key: result[key] for key in ("channel", "checked_at")}

    def view(self, context, group, *, query=None, refresh=None):
        if group == "support":
            return Recovery(self, context, refresh).view(query or {})
        query = query or {}
        if group == "metrics" and query and set(query) != {"start", "end"}:
            raise InvalidApplicationRequest("報表只接受起迄日")
        if group != "metrics" and query:
            raise InvalidApplicationRequest("目前僅提供據點預設範圍")
        if group == "settings":
            with self.session(context) as (session, scope):
                return settings(session, scope, context, self)
        with self.session(context) as (session, scope), session.command(scope) as command:
            command.require("MANAGER", "OPERATOR")
            if group in ("connection", "rules"):
                require_store_session(command.conn, context, self.repository, self.environment, write=False)
                if group == "connection":
                    return connections(command, context, self)
                return Rules(command, context, self.onboarding.authority).view()
            report = self.reporting.get(command.tenant)
            if group != "metrics" or report is None:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未設定此據點的報表")
            result = _report(command, report, query, context)
            writable = False
            if report.plans and self.threads and command.role == "MANAGER":
                try:
                    require_store_session(command.conn, context, self.repository, self.environment, manager=True)
                except PermissionError:
                    pass
                else:
                    writable = True
            result.update(planning(
                command, report, self.environment, parse_timestamp(result["as_of"]), writable,
                can_trace=partial(self._can_trace, command, context),
                store_revision=context.view_session if context.store_revision is not None else None,
            ))
            # 等待來源、工作授權或簽收證據期間，登入可能已過期。
            if context.expires_at is not None:
                store_session_time(command.conn, context)
            return result

    def _can_trace(self, command, context, work_id):
        if not self.threads:
            return self.environment == "MOCK" and "journeys:offline" in context.capabilities
        return self.threads.authorize(command.conn, context, work_id, "work.trace") is True

    def _improvement_scope(self, command, context, work_id, proposal_id=None, *, observe=False, lock=False):
        report = self.reporting.get(command.tenant)
        if report is None or not self.threads:
            raise PermissionError
        command.bind(ResourceKind.QUERY, report.case_id)
        # 觀察命令沿用 control_observation 的提案列鎖。先等鎖，再查讀權與時鐘。
        query = """SELECT w.status FROM work w
            JOIN change_proposal p ON (p.tenant_id,p.case_id,p.work_id)=(w.tenant_id,w.case_id,w.id)
            WHERE w.tenant_id=%s AND w.case_id=%s AND w.id=%s AND w.work_type='IMPROVEMENT'
              AND (%s::uuid IS NULL OR p.id=%s)"""
        if lock:
            query += " FOR UPDATE OF p"
        row = command.conn.execute(query, (command.tenant, report.case_id, work_id, proposal_id, proposal_id)).fetchone()
        if not row or not self._can_trace(command, context, work_id):
            raise PermissionError
        if observe and self.threads.authorize(command.conn, context, work_id, "metrics.observe") is not True:
            raise PermissionError
        require_store_session(command.conn, context, self.repository, self.environment, manager=True)
        return report.case_id, row[0]

    def can_track(self, context, work_id):
        try:
            with self.session(context) as (session, scope), session.command(scope) as command:
                command.require("MANAGER")
                require_store_session(command.conn, context, self.repository, self.environment, manager=True)
                self._improvement_scope(command, context, work_id, observe=True)
        except PermissionError:
            return False
        return True

    def _observe(self, command, context, payload, prior):
        fields = {"work_id", "proposal_id", "expected_revision", "sequence", "control"}
        if payload.get("control") == "EXTEND":
            fields.add("end")
        if (set(payload) != fields or payload["control"] not in ("STOP", "EXTEND")
                or type(payload["sequence"]) is not int or payload["sequence"] < 0
                or type(payload["expected_revision"]) is not int or payload["expected_revision"] < 1):
            raise InvalidApplicationRequest("請指定原改善版本、追蹤版本及動作")
        work_id, proposal_id = identifier(payload["work_id"]), identifier(payload["proposal_id"])
        case_id, _ = self._improvement_scope(command, context, work_id, proposal_id,
                                             observe=True, lock=prior is None)
        if prior is not None:
            return dict(prior, replayed=True)
        now = command.conn.execute("SELECT clock_timestamp()").fetchone()[0]
        try:
            result = InsightService().control_observation(
                command.conn, tenant_id=command.tenant, case_id=case_id,
                work_id=work_id, proposal_id=proposal_id, expected_revision=payload["expected_revision"],
                actor_id=command.actor, control=payload["control"], sequence=payload["sequence"],
                end=payload.get("end"), now=now.isoformat())
        except InsightError as exc:
            if str(exc) in ("PROPOSAL_NOT_FOUND", "OBSERVATION_SCOPE_MISMATCH"):
                raise PermissionError from exc
            if str(exc) == "INVALID_OBSERVATION_WINDOW":
                raise InvalidApplicationRequest("新迄日須晚於原迄日，且該時區的觀察期尚未結束") from exc
            raise VersionConflictError("觀察期間或改善版本已變更，請查核原工作") from exc
        return {k: result[k] for k in ("work_id", "proposal_id", "revision", "control", "sequence", "end")}

    def command(self, context, group, action, payload, key, *, nonce=None, refresh=None):
        if group == "support":
            return Recovery(self, context, refresh).request(action, payload, key)
        with self.session(context) as (session, scope), session.command(scope) as command:
            command.require("MANAGER")
            recheck_session = partial(require_store_session, command.conn, context, self.repository,
                                      self.environment, manager=True)
            recheck_session()
            # 營運收據仍依原登入和完整內容查回，切店不另建一筆業務操作。
            session_ref = context.session_id if group == "metrics" else context.view_session
            request = {"session_id": session_ref, "payload": payload}
            if group == "rules":
                request["nonce"] = nonce
            binding, digest, prior = _request(command.conn, command.tenant, command.actor, f"store.{group}.{action}",
                                              None, request, key)
            # 原請求鍵的交易鎖可能等待至登入失效，包含只重讀原收據的請求。
            recheck_session()
            if group == "settings" and action == "export":
                result = export_source(command, context, payload)
                if prior is None:
                    _save(command.conn, binding, digest, {"id": result["id"], "revision": result["revision"]})
                return result
            if group == "settings" and action == "notifications":
                result = notification_command(command, context, self, payload, prior)
                return prior if prior is not None else _save(command.conn, binding, digest, result)
            if group == "rules":
                rules = Rules(command, context, self.onboarding.authority)
                result = rules.command(action, payload, key, nonce, prior)
                recheck_session()
                if action == "preview":
                    if prior is None:
                        _save(command.conn, binding, digest, {"rule": result["rule"], "version": result["version"]})
                    return result
                return prior if prior is not None else _save(command.conn, binding, digest, result)
            if group == "metrics" and action == "observe":
                result = self._observe(command, context, payload, prior)
                if prior is not None:
                    return result
            elif group == "metrics" and action == "plan":
                if not self.threads:
                    raise PermissionError
                if prior is not None:
                    # 收據保留交辦時的授權模式與決策，重播只查同一提案的原工作。
                    _, status = self._improvement_scope(command, context, prior["work_id"], prior["proposal_id"])
                    return dict(prior, status=status, replayed=True)
                result = delegate(command, self.reporting.get(command.tenant), self.environment, payload,
                                  recheck_session=recheck_session,
                                  store_revision=context.view_session if context.store_revision is not None else None)
                if not self._can_trace(command, context, result["work_id"]):
                    raise PermissionError
            elif prior is not None:
                return prior
            elif group == "settings":
                result = member_command(command, context, self.member_login, action, payload)
            elif group == "connection":
                result = connection_command(command, context, self, action, payload)
            else:
                raise InvalidApplicationRequest("不支援此據點命令")
            if group == "metrics":
                recheck_session()
            return _save(command.conn, binding, digest, result)

    def onboard(self, context, payload, *, key=""):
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
        if dispatcher is None and (action in DOCUMENT_ACTIONS or action == "SOURCE"
                                   or (action == "START" and args.get("sources"))):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未組裝受管來源與題庫")
        if (dispatcher is not None and action != "RESUME"
                and (not context.session_id or "journeys:offline" in context.capabilities)):
            # 登記受管題庫不授予隔離旅程帳號寫入權。實際操作仍須在交易內重驗角色。
            raise PermissionError

        with self.session(context) as (session, scope):
            try:
                if action in TERM_ACTIONS:
                    with session.command(scope) as command:
                        if not revision or service.resume(command, channel)["revision"] != revision:
                            raise VersionConflictError("導入版本已變更，請重新查核")
                        terms = MerchantTerms(self, command, context, channel, writing=True)
                        return terms.apply(action, revision, args, key)
                if action != "RESUME" and dispatcher is not None:
                    with session.command(scope) as command:
                        require_store_session(command.conn, context, self.repository, self.environment, manager=True)
                    if action in DOCUMENT_ACTIONS:
                        withdraw = action in _WITHDRAW_ACTIONS
                        replay_action = action in _REPLAY_ACTIONS
                        if (action in ("RECONCILE_SOURCE", "WITHDRAW_SOURCE", "SOURCE_WITHDRAW")
                                and service.ingestion_connector_for is None):
                            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未配置受管文件連接器")
                        required = {"source_id", "revision", "expected_version"}
                        if withdraw:
                            required.add("reason")
                        if set(args) != required:
                            raise InvalidApplicationRequest("來源操作欄位不符")
                        version = args.get("expected_version")
                        if (not revision or type(args.get("revision")) is not int or args["revision"] < 1
                                or not isinstance(version, str) or not version.strip()):
                            raise InvalidApplicationRequest("文件命令須帶入目前導入版本與文件版本")
                        source_id = sync._require_uuid(args["source_id"], "source_id")
                        if withdraw and (not isinstance(args["reason"], str)
                                         or not 1 <= len(args["reason"].strip()) <= 500):
                            raise InvalidApplicationRequest("撤回理由無效或過長")
                        resolved = self.knowledge.resolve(session, scope, context, channel, payload)
                        normalized = ("WITHDRAW_SOURCE" if withdraw else
                                      "REFRESH_QUESTIONS" if replay_action else "RECONCILE_SOURCE")
                        with session.command(scope) as command:
                            purpose, connector, revoked_at = self.knowledge.check_document(
                                command, context, channel, revision, normalized, args, resolved)
                        sync._assert_session_connection_idle(session)
                        target = dict(source_id=source_id, revision=args["revision"])
                        if replay_action or (withdraw and revoked_at is not None):
                            outcome = dispatcher.replay_document_index_change(session, scope, **target)
                        else:
                            if connector is None:
                                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未配置此來源的受管連接器")
                            if withdraw:
                                outcome = dispatcher.withdraw_source_document(
                                    session, scope, **target, purpose=purpose, reason=args["reason"].strip(),
                                    ingestion_connector=connector)
                            else:
                                outcome = dispatcher.reconcile_document_index(
                                    session, scope, **target, ingestion_connector=connector)
                        source = _source_receipt(outcome)
                        return dict(revision=revision, source=source,
                                    detail=dict(action=normalized, **{k: source[k] for k in (
                                        "source_id", "revision", "index_state") if k in source}))
                    # 受管導入服務會在自己的交易提交後透過同一派送器更新題庫。
                    result = service.change_with_question_bank(session, scope, channel, revision, action, **args)
                    visible = {k: result[k] for k in ("revision", "detail", "dispatched") if k in result}
                    if "source" in result:
                        source = _source_receipt(result["source"])
                        visible["source"] = source
                        visible["detail"] = dict(action=action, **{k: source[k] for k in (
                            "source_id", "revision", "index_state") if k in source})
                    if "question_bank_refresh" in result:
                        visible["question_bank_refresh"] = [_source_receipt(v) for v in result["question_bank_refresh"]]
                    return visible
                resolved = (self.knowledge.resolve(session, scope, context, channel)
                            if action == "RESUME" and dispatcher is not None else {})
                with session.command(scope) as command:
                    if action == "RESUME":
                        data = service.resume(command, channel)
                        if dispatcher is not None:
                            data.update(self.knowledge.read(command, context, channel, data, resolved))
                        if self.onboarding_terms and data["revision"]:
                            data["supplements"] = MerchantTerms(self, command, context, channel).view(data["revision"])
                        return data
                    return service.change(command, channel, revision, action, **args)
            except (KeyError, TypeError, ValueError) as exc:
                raise InvalidApplicationRequest(str(exc)) from exc
