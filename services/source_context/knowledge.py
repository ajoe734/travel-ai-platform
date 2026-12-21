"""共用檢索邊界。授權快照、用途及內容政策只由服務端注入。"""
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256

from jsonschema import ValidationError

from connectors.errors import CapabilityUnavailableError, ProviderNotConfiguredError
from connectors.ragflow import RagflowError, ServerRetrievalScope
from services.source_context.model import STATIC
from specs.full_v1.shared.thread_scope import _time, _validate, check_agent_output, check_knowledge


def check_chunks(result):
    for item in result["citations"]:
        if sha256(item["chunk"].encode()).hexdigest() != item["chunk_hash"]:
            raise ValueError("chunk hash")


def search(request, *, tenant_id, environment, current, scope_factory, retrieve, allow_evidence):
    """同一輪的兩次快照須一致。外部結果只可作引用，不能改寫授權或觸發操作。"""
    check_agent_output(request)
    if request.get("tool") != "knowledge.search":
        raise ValueError("knowledge.search")
    query = request["query"]
    unknown = dict(schema_version="1.1", tenant_id=tenant_id, status="UNKNOWN", citations=[])
    try:
        before = deepcopy(current())
        scope = before.scope(tenant_id, environment)
        if before.predicate not in STATIC or not before.mappings:
            return unknown
        for mapping in before.mappings:
            _validate("DatasetMapping", mapping, tenant_id)
            if (any(mapping[k] != v for k, v in scope.items()) or mapping["revoked_at"]
                    or not max(_time(mapping["approved_at"]), _time(mapping["effective_from"]))
                    <= _time(before.now) < _time(mapping["effective_until"])):
                return unknown
        target = scope_factory(**deepcopy(scope), actor_role=before.actor_role,
                               predicate=before.predicate)
        outcome = retrieve(target, query)
        result = deepcopy(outcome.knowledge_result)
        if (outcome.fallback_used is not False or outcome.isolation_breach is not False
                or outcome.status != result["status"]
                or result["citations"] != [c.to_thread_scope_citation() for c in outcome.verified_citations]):
            return unknown
        _validate("KnowledgeResult", result, tenant_id)
        check_chunks(result)
        if any(c["mapping"] not in before.mappings for c in result["citations"]):
            return unknown
        if result["citations"] and allow_evidence(query, deepcopy(result)) is not True:
            return unknown
        after = current()
        if (after.scope(tenant_id, environment) != scope or _time(after.now) < _time(before.now)
                or after != replace(before, now=after.now)):
            return unknown
        check_knowledge(result, mapping=after.mappings, now=after.now, **scope)
        return result
    except (CapabilityUnavailableError, ProviderNotConfiguredError, RagflowError,
            OSError, ValueError, ValidationError, TypeError, KeyError, AttributeError):
        return unknown


@dataclass(frozen=True)
class WorkPolicy:
    """由商家工作服務依當前登入、工作及問題核發，僅含本次允許的 DatasetMapping。"""

    channel: str
    purpose: str
    visibility: str
    predicate: str
    mappings: list[dict]


@dataclass(frozen=True)
class _WorkAccess(WorkPolicy):
    tenant: str
    actor: str
    actor_role: str
    case_id: str
    work_id: str
    revision: int
    now: str

    def scope(self, tenant_id, environment):
        if (tenant_id != self.tenant or self.actor_role not in ("OPERATOR", "MANAGER")
                or self.visibility == "restricted" and self.actor_role != "MANAGER"):
            raise PermissionError("work scope")
        return dict(tenant_id=tenant_id, store=dict(tenant_id=tenant_id, id=tenant_id),
                    channel=self.channel, purpose=self.purpose, visibility=self.visibility)


def search_work(request, *, session, selected, case_id, work_id, authorize, connector, allow_evidence):
    """商家工作不冒用旅客 grant。每次重新驗證登入與工作，HTTP 在命令交易外。"""
    def current():
        with session.command(selected) as ctx:
            ctx.require("OPERATOR", "MANAGER")
            row = ctx.conn.execute(
                """SELECT revision,clock_timestamp() FROM work
                   WHERE tenant_id=%s AND case_id=%s AND id=%s
                   AND status NOT IN ('FAILED','CANCELLED','COMPLETED')""",
                (ctx.tenant, case_id, work_id)).fetchone()
            if not row:
                raise PermissionError("work")
            policy = authorize(ctx, case_id, work_id, request["query"])
            if not isinstance(policy, WorkPolicy):
                raise PermissionError("work policy")
            return _WorkAccess(**vars(policy), tenant=ctx.tenant, actor=ctx.actor, actor_role=ctx.role,
                               case_id=case_id, work_id=work_id, revision=row[0], now=row[1].isoformat())

    return search(request, tenant_id=selected.principal.tenant_id, environment=None,
                  current=current, scope_factory=ServerRetrievalScope,
                  retrieve=connector.retrieve, allow_evidence=allow_evidence)
