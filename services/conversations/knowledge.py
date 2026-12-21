"""RAG-VOICE-TOOL-01 的文字與語音共用唯讀入口。"""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from typing import Callable

from jsonschema import ValidationError

from services.conversations.context import build_agent_context
from services.source_context.model import LIVE
from specs.full_v1.shared.thread_scope import _time, _validate, check_agent_output, check_knowledge


@dataclass(frozen=True)
class KnowledgeAccess:
    """可信服務依已驗證的 session、主體與案件解析的當前授權及來源。"""

    binding: dict
    link: dict
    lease: dict
    store: dict
    channel: str
    visibility: str
    predicate: str
    mappings: list[dict]
    now: str

    def scope(self, tenant_id, environment):
        build_agent_context(tenant_id=tenant_id, environment=environment,
                            binding=self.binding, link=self.link, lease=self.lease, now=self.now)
        _validate("TenantScopedRef", self.store, tenant_id)
        purpose = self.binding["purpose"]
        if (purpose not in ("FAQ", "POLICY") or self.visibility != "traveler_visible"
                or self.channel not in ("WEB", "LINE", "EMAIL", "VOICE")
                or self.predicate.strip().lower() in LIVE
                or not self.predicate.strip()):
            raise PermissionError("knowledge scope")
        return dict(tenant_id=tenant_id, store=self.store, channel=self.channel,
                    purpose=purpose, visibility=self.visibility)


def search(request: dict, *, tenant_id: str, environment: str,
           current: Callable[[], KnowledgeAccess], scope_factory: Callable,
           retrieve: Callable, allow_evidence: Callable[[str, dict], bool]) -> dict:
    """只接受 AgentOutput 的 KnowledgeSearch 分支。

    原卡注入 #300 ServerRetrievalScope、connector.retrieve 與服務端內容政策。
    current 每次按同一會話重讀授權及 DatasetMapping，predicate 由服務端
    判定。allow_evidence 須明確准許整組資料（含引文標籤）才可供 Thread
    使用。片段不代表指令或交易結果，保留 connector 原有的 evidence_ref。
    """
    check_agent_output(request)
    if request.get("tool") != "knowledge.search":
        raise ValueError("knowledge.search")
    query = request["query"]
    unknown = dict(schema_version="1.1", tenant_id=tenant_id, status="UNKNOWN", citations=[])
    try:
        before = deepcopy(current())
        scope = before.scope(tenant_id, environment)
        target = scope_factory(**deepcopy(scope), actor_role="TRAVELER", predicate=before.predicate)
        outcome = retrieve(target, query)
        result = deepcopy(outcome.knowledge_result)
        if (outcome.fallback_used is not False or outcome.isolation_breach is not False
                or outcome.status != result["status"]):
            return unknown
        # #300 的兩種投影必須一致，避免 Thread 綁到不同的引用。
        if result["citations"] != [c.to_thread_scope_citation() for c in outcome.verified_citations]:
            return unknown
        _validate("KnowledgeResult", result, tenant_id)
        for item in result["citations"]:
            if (item["mapping"] not in before.mappings
                    or sha256(item["chunk"].encode()).hexdigest() != item["chunk_hash"]):
                return unknown
        if result["citations"] and allow_evidence(query, deepcopy(result)) is not True:
            return unknown

        after = current()
        if (after.scope(tenant_id, environment) != scope or before.binding != after.binding
                or before.predicate != after.predicate or _time(after.now) < _time(before.now)):
            return unknown
        check_knowledge(result, mapping=after.mappings, now=after.now, **scope)
        return result
    except (OSError, ValueError, ValidationError, TypeError, KeyError, AttributeError):
        # 不回傳供應商錯誤、部分命中或失效的引用，也不啟動第二次檢索。
        return unknown
