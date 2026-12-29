"""共用檢索邊界。授權快照、用途及內容政策只由服務端注入。"""
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256

from jsonschema import ValidationError

from connectors.errors import CapabilityUnavailableError, ProviderNotConfiguredError
from connectors.ragflow import RagflowError, ServerRetrievalScope
from services.source_context.model import STATIC
from specs.full_v1.shared.thread_scope import _time, _validate, check_agent_output, check_knowledge


@dataclass(frozen=True, kw_only=True)
class _ApprovedScope(ServerRetrievalScope):
    """僅存在服務端，本次核准清單不序列化進 HTTP metadata。"""

    mappings: list[dict]


@dataclass(frozen=True)
class EvidenceVerdict:
    """整組引文的判定。supports 是本輪引用序號，從 1 起算，FOUND 與 CONFLICT 必附，其他狀態不得附。

    FOUND 列出支持答案的引用。CONFLICT 列出互相矛盾的引用，只供核對判定，不對外回傳。
    quotes 依 supports 的順序列出各筆引用中寫出答案的原句，只有 FOUND 附上。
    """

    status: str
    supports: tuple[int, ...] = ()
    quotes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PendingVerdict:
    """判定尚未完成，還要再送出請求。search 重驗授權後，以 evidence["pending"] 原樣交回同一個判定器。"""

    steps: object


def _quoted(quote, chunk):
    """原句去除空白後，須逐字出自同一筆片段。"""
    text = "".join(quote.split()) if type(quote) is str else ""
    return bool(text) and text in "".join(chunk.split())


def _apply_verdict(verdict, citations):
    """判定只能從本輪已核對的引用中挑選，FOUND 的每一筆引用都須有出自該片段的原句，不符即拒絕。只有 FOUND 保留引用。"""
    numbered = dict(enumerate(citations, 1))
    if (not isinstance(verdict, EvidenceVerdict)
            or verdict.status not in ("FOUND", "NO_ANSWER", "CONFLICT", "UNKNOWN")
            or type(verdict.supports) is not tuple
            or any(type(n) is not int or n not in numbered for n in verdict.supports)
            or len(set(verdict.supports)) != len(verdict.supports)
            or bool(verdict.supports) != (verdict.status in ("FOUND", "CONFLICT"))
            or type(verdict.quotes) is not tuple
            or len(verdict.quotes) != (len(verdict.supports) if verdict.status == "FOUND" else 0)
            or not all(_quoted(quote, numbered[n]["chunk"]) for n, quote in zip(verdict.supports, verdict.quotes))):
        raise ValueError("evidence verdict")
    kept = verdict.supports if verdict.status == "FOUND" else ()
    return dict(status=verdict.status, citations=[c for n, c in numbered.items() if n in kept])


def check_chunks(result):
    for item in result["citations"]:
        if sha256(item["chunk"].encode()).hexdigest() != item["chunk_hash"]:
            raise ValueError("chunk hash")


def _check_access(access, tenant_id, environment, before=None):
    """回傳授權範圍。檢索前、每次送出判定前與回傳結果前都須通過，後來的快照只有時間可以不同。"""
    scope = access.scope(tenant_id, environment)
    if access.predicate not in STATIC or not access.mappings:
        raise PermissionError("knowledge access")
    if before is not None and (_time(access.now) < _time(before.now) or access != replace(before, now=access.now)):
        raise PermissionError("stale knowledge access")
    for mapping in access.mappings:
        _validate("DatasetMapping", mapping, tenant_id)
        if (any(mapping[k] != v for k, v in scope.items()) or mapping["revoked_at"]
                or not max(_time(mapping["approved_at"]), _time(mapping["effective_from"]))
                <= _time(access.now) < _time(mapping["effective_until"])):
            raise PermissionError("knowledge mapping")
    return scope


def _judged(judge_evidence, query, result, confirm):
    """judge_evidence 每次呼叫最多送出一個請求，每次呼叫前都重驗授權，撤回後不再外送。"""
    pending = None
    while True:
        confirm()
        evidence = deepcopy(result)
        if pending is not None:
            evidence["pending"] = pending
        verdict = judge_evidence(query, evidence)
        if not isinstance(verdict, PendingVerdict):
            return verdict
        pending = verdict


def search(request, *, tenant_id, environment, current, scope_factory, retrieve, judge_evidence):
    """同一輪的兩次快照須一致。外部結果只可作引用，不能改寫授權或觸發操作。

    judge_evidence(query, evidence) 是外部 I/O，在快照的交易之間執行，回傳 EvidenceVerdict，
    還要再送出請求時回傳 PendingVerdict。
    """
    check_agent_output(request)
    if request.get("tool") != "knowledge.search":
        raise ValueError("knowledge.search")
    query = request["query"]
    unknown = dict(schema_version="1.1", tenant_id=tenant_id, status="UNKNOWN", citations=[])
    try:
        before = deepcopy(current())
        scope = _check_access(before, tenant_id, environment)
        target = scope_factory(**deepcopy(scope), actor_role=before.actor_role,
                               predicate=before.predicate)
        if isinstance(target, ServerRetrievalScope):
            target = _ApprovedScope(**vars(target), mappings=deepcopy(before.mappings))
        outcome = retrieve(target, query)
        result = deepcopy(outcome.knowledge_result)
        if (outcome.fallback_used is not False or outcome.isolation_breach is not False
                or outcome.status != result["status"]
                or result["citations"] != [c.to_thread_scope_citation() for c in outcome.verified_citations]):
            return unknown
        _validate("KnowledgeResult", result, tenant_id)
        check_chunks(result)
        if (bool(result["citations"]) != (result["status"] == "FOUND")
                or any(c["mapping"] not in before.mappings for c in result["citations"])):
            return unknown
        if result["status"] == "FOUND":
            try:
                verdict = _judged(judge_evidence, query, result,
                                  lambda: _check_access(current(), tenant_id, environment, before))
                result.update(_apply_verdict(verdict, result["citations"]))
            except Exception:  # 模型 SDK 的例外型別不固定，任何失敗都不能當成有答案。
                result = deepcopy(unknown)
        after = current()
        _check_access(after, tenant_id, environment, before)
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
        if tenant_id != self.tenant or self.actor_role not in ("OPERATOR", "MANAGER"):
            raise PermissionError("work scope")
        return dict(tenant_id=tenant_id, store=dict(tenant_id=tenant_id, id=tenant_id),
                    channel=self.channel, purpose=self.purpose, visibility=self.visibility)


def search_work(request, *, session, selected, case_id, work_id, authorize, connector, judge_evidence):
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
                  retrieve=connector.retrieve, judge_evidence=judge_evidence)


@dataclass(frozen=True)
class RegisteredRetrieval:
    """每次讀取以 StoreSession 重建 PG mapping store。不可跨交易保存 ctx。"""

    session: object
    selected: object
    config: object
    transport: object
    capability: object
    service_id: str
    language: str

    def _target(self, scope):
        return replace(scope, service_id=self.service_id, language=self.language)

    def list_mappings(self, scope):
        if not isinstance(scope, _ApprovedScope):
            raise PermissionError("missing authorized mappings")
        with self.session.command(self.selected) as ctx:
            rows = self._rows(ctx, scope)
        # 保留同鍵異源碰撞供 connector 偵測，但不得向引擎查詢未獲本輪授權的文件。
        return [m if m.to_dataset_mapping() in scope.mappings else replace(m, consent_granted=False)
                for m in rows]

    def _rows(self, ctx, scope):
        from services.source_context import ragflow_sync as sync

        if (ctx.scope != self.selected or scope.tenant_id != ctx.tenant
                or scope.store != dict(tenant_id=ctx.tenant, id=ctx.tenant)):
            raise PermissionError("store")
        sync._resolve_effective_actor_role(ctx.role, scope.actor_role)
        _, instance, url, credential, _ = sync._resolve_retrieval_endpoint(
            ctx, instance_id=self.config.instance_id, config=self.config,
            credential_resolver=None, timeout_seconds=self.config.timeout_seconds)
        if instance is None:
            return []
        return sync.PostgresRagflowMappingStore(
            ctx, instance_id=instance, base_url=url, credential_ref=credential
        ).list_mappings(scope)

    def active_mappings(self, ctx, scope):
        """在授權或追加引用的同一交易內重驗核准、同意、索引及來源版本。"""
        from connectors.ragflow.retrieval import _mapping_scope_and_governance_reasons

        target = self._target(scope)
        rows = self._rows(ctx, target)
        now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
        return [m.to_dataset_mapping() for m in rows
                if not _mapping_scope_and_governance_reasons(m, target, (now,))[0]
                and m.indexed_document and not m.is_index_lagging()
                and not m.provenance_mismatch_reasons()]

    def retrieve(self, scope, query, *, deadline=None):
        from connectors.ragflow import CAPABILITY_KNOWLEDGE_SEARCH, RagflowRetrievalConnector

        from services.source_context.ragflow_sync import _assert_session_connection_idle

        _assert_session_connection_idle(self.session)
        connector = RagflowRetrievalConnector(
            capabilities={CAPABILITY_KNOWLEDGE_SEARCH: self.capability},
            config=self.config, mapping_store=self, transport=self.transport)
        return connector.retrieve(self._target(scope), query, deadline=deadline)
