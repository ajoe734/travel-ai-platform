"""受管據點的改善選項。比較、授權、交辦和成效仍由 insights 與 Work 處理。"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from db.repository import conversation_repository, work_repository
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.authorization.temporal import parse_timestamp
from services.insights import (
    InsightError,
    InsightService,
    StoreImprovementAuthority,
    observation_window,
)
from services.insights.planning import (
    ImprovementOption,
    compare_improvement_options,
    validate_cash_savings_claim,
)
from services.organization.effective_scope import ResourceKind
from services.workbench.repository import current_publication_target

from .http import InvalidApplicationRequest, _HttpError

STORE_REFS = {"order": "platform:billing", "work": "platform:work", "case": "platform:case"}


@dataclass(frozen=True)
class ImprovementPlan:
    """受管資料只提供候選內容，正式版本、成員與政策在每次交辦時重讀。"""

    option: ImprovementOption
    service_version_id: str
    account_id: str
    policy_version: str
    description: str
    customer_impact: str
    cost_impact: dict
    expires_at: str
    observe_start: date
    observe_end: date

    def __post_init__(self):
        option = self.option
        if (not isinstance(option, ImprovementOption) or option.operation != "publication.update"
                or option.purpose != "CONTENT_UPDATE" or set(option.target_scope) != {"channel"}
                or any(str(UUID(key)) != key for key in (self.service_version_id, self.account_id))
                or not isinstance(option.steps, (tuple, list)) or not option.steps
                or not all(isinstance(s, str) and s.strip() for s in (
                    option.target_scope["channel"], option.title, option.summary, *option.steps,
                    self.policy_version, self.description, self.customer_impact))
                or not isinstance(self.cost_impact, dict) or not self.cost_impact):
            raise ValueError("改善選項須指定受管的服務版本、渠道、更新內容和成本")
        parse_timestamp(self.expires_at)
        validate_cash_savings_claim(self.cost_impact)

    def window(self, scope):
        return {"start": self.observe_start, "end": self.observe_end, "timezone": scope.timezone,
                "source_keys": list(STORE_REFS.items()), "minimum_sample": scope.minimum_sample}


def validate_plans(scope):
    if not isinstance(scope.plans, tuple) or not all(isinstance(p, ImprovementPlan) for p in scope.plans):
        raise ValueError("改善選項設定無效")
    if scope.plans:
        compare_improvement_options(p.option for p in scope.plans)
    for plan in scope.plans:
        observation_window.window(**plan.window(scope))


def _candidate(command, scope, plan, environment, compared, *, store_revision, as_of=None):
    option = plan.option
    tenant, conn = command.tenant, command.conn
    if conversation_repository.scope(conn) != (tenant, environment):
        raise PermissionError
    source = current_publication_target(conn, tenant, scope.case_id, plan.service_version_id,
                                        plan.account_id, option.target_scope["channel"], environment,
                                        lock_rows=as_of is None)
    # 比較沿用報表基準時間。交辦須等來源與渠道權限鎖定才取得執行時間。
    now = as_of or conn.execute("SELECT clock_timestamp()").fetchone()[0]
    if not source or now >= parse_timestamp(plan.expires_at):
        return None
    compared.update(content_diff={"description": plan.description}, customer_impact=plan.customer_impact,
                    cost_impact=plan.cost_impact, expires_at=plan.expires_at,
                    observation=observation_window.window(**plan.window(scope)),
                    service_revision=source["revision"], policy_version=plan.policy_version)
    # 登入或選店變更使舊畫面失效。同一份執行內容仍沿用原業務鍵。
    version = payload_hash({
        "tenant": tenant, "case": scope.case_id, "environment": environment, "account": plan.account_id,
        "version": plan.service_version_id, "source": source, "compared": compared})
    compared["option_version"] = (version if store_revision is None else
                                  payload_hash({"session": store_revision, "option": version}))
    return compared, source, now, "improvement:" + version


def planning(command, scope, environment, now, writable, *, can_trace, store_revision=None):
    plans = {"options": [], "causality": "not_established"}
    if scope.plans:
        configured = deepcopy(scope.plans)
        plans = compare_improvement_options(p.option for p in configured)
        plans["options"] = [item for plan, item in zip(configured, plans["options"], strict=True)
                            if _candidate(command, scope, plan, environment, item, store_revision=store_revision,
                                          as_of=now)]
    works = command.conn.execute("""SELECT w.id::text,w.objective,w.status FROM work w
        WHERE w.tenant_id=%s AND w.case_id=%s
          AND EXISTS (SELECT FROM change_proposal p WHERE (p.tenant_id,p.case_id,p.work_id)=(w.tenant_id,w.case_id,w.id))
        ORDER BY w.created_at DESC, w.id""", (command.tenant, scope.case_id)).fetchall()
    return {"plans": plans, "can_plan": bool(writable and plans["options"]),
            "improvements": [{"work_id": wid, "objective": goal, "status": status}
                             for wid, goal, status in works if can_trace(wid)]}


def delegate(command, scope, environment, payload, *, recheck_session, store_revision=None):
    if not scope or not scope.plans:
        raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "此據點目前未設定改善選項")
    if (set(payload) != {"option_id", "option_version", "objective"}
            or any(not isinstance(value, str) or not value.strip() for value in payload.values())
            or len(payload["objective"]) > 500):
        raise InvalidApplicationRequest("須指定已比較的選項、版本及工作目標")
    command.require("MANAGER")
    command.bind(ResourceKind.QUERY, scope.case_id)
    conn, tenant = command.conn, command.tenant
    work_repository.proposal_fence(conn, tenant, scope.case_id, None)
    # frozen dataclass 內仍含可變的渠道、成本及資源欄位。鎖定來源與建立批准須引用同一份內容。
    plan = next((deepcopy(p) for p in scope.plans if p.option.option_id == payload["option_id"]), None)
    candidate = plan and _candidate(command, scope, plan, environment,
                                    compare_improvement_options([plan.option])["options"][0],
                                    store_revision=store_revision)
    recheck_session()
    if not candidate or candidate[0]["option_version"] != payload["option_version"]:
        raise _HttpError(409, "PLAN_CHANGED", "選項或適用範圍已變更，請重新比較")
    compared, source, now, business_key = candidate
    principal, option = source["principal"], plan.option

    def permits(store, actor, action, verified, resource):
        if store != tenant:
            return False
        if action == "execute":
            return actor == principal and bool(conn.execute("""SELECT 1 FROM work
                WHERE tenant_id=%s AND case_id=%s AND id=%s AND work_type='IMPROVEMENT'""",
                (tenant, scope.case_id, resource)).fetchone())
        # 與派送時查核同一份批准。本人目前的名冊列無法證明原批准主管持續有權。
        return (action == "retain_approval" and bool(verified) and actor.get("actor_kind") == "EMPLOYEE"
                and bool(conn.execute("""SELECT 1 FROM approval_record a
                  WHERE a.tenant_id=%s AND a.decision_id=%s AND a.approved_by->>'actor_id'=%s
                    AND a.verified_actor_ref=%s AND approval_manager_retained(a.id)""",
                  (tenant, resource, actor.get("actor_id"), verified)).fetchone()))

    authority = StoreImprovementAuthority(permits_fn=permits)
    service = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))
    target = ref(tenant, source["service"])
    manifest = {"item_id": f"publish:{plan.service_version_id}:{option.target_scope['channel']}:{plan.account_id}:{source['access_revision']}",
                "operation": option.operation, "purpose": option.purpose, "account": plan.account_id,
                "channel": option.target_scope["channel"], "resource_ref": target,
                "resource_revision": source["revision"], "expires_at": plan.expires_at}
    try:
        result = InsightService().launch_improvement_work(
            conn, tenant_id=tenant, case_id=scope.case_id, objective=payload["objective"].strip(),
            business_key=business_key, insight_id=None, evidence_refs=[],
            plan_steps=[{"step_id": str(i), "description": step} for i, step in enumerate(compared["steps"], 1)],
            hypothesis_refs=[{"option_id": option.option_id, "projections": compared["projections"]}],
            content_diff=compared["content_diff"], cost_impact=plan.cost_impact,
            shared_resource_impact=option.shared_resource_impact, required_material=[], principal=principal,
            operation=option.operation, purpose=option.purpose, data_purpose="channel_update",
            target_type="SERVICE", target_id=target, target_revision=source["revision"],
            service_or_policy_version=plan.policy_version, manifest_items=[manifest], expires_at=plan.expires_at,
            now=now.isoformat(), customer_impact=plan.customer_impact,
            commercial_commitment_change=option.commercial_commitment_change,
            publication_batch=True, authorization_service=service, authority=authority, observation_window=plan.window(scope),
            decision_options=[{"option_id": "approve", "description": "核准這份改善內容"},
                              {"option_id": "defer", "description": "維持現況，不執行本次改善"}])
    except InsightError as exc:
        raise _HttpError(409, "PLAN_CHANGED", "原方案已交辦或已不適用，請查回原工作") from exc
    # 換請求鍵仍可能等候同一業務鍵。依交辦時保存的觀察計畫核對原工作與提案。
    recheck_session()
    work, proposal, original = result["work"], result["proposal"], result["observation_plan"]
    if (not work or not proposal or not original or work["work_type"] != "IMPROVEMENT"
            or work["tenant_id"] != tenant or work["case_id"] != scope.case_id
            or proposal["tenant_id"] != tenant or proposal["case_id"] != scope.case_id
            or proposal["work_id"] != work["id"] or original.get("tenant_id") != tenant
            or original.get("case_id") != scope.case_id or original.get("work_id") != work["id"]
            or original.get("proposal_id") != proposal["id"]):
        raise PermissionError
    decision = result["decision"]
    if result["mode"] == "REQUIRES_DECISION" and not decision:
        raise _HttpError(409, "PLAN_CHANGED", "無法查回原決策，請查核原工作")
    return {"work_id": work["id"], "proposal_id": proposal["id"], "status": work["status"],
            "mode": result["mode"], "replayed": result["replayed"],
            "decision_id": decision and decision["id"], "decision_reason": result["decision_reason"]}
