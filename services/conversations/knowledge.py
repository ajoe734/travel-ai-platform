"""RAG-VOICE-TOOL-01 的文字與語音共用唯讀入口。"""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from typing import Callable

from jsonschema import ValidationError

from services.conversations.context import build_agent_context
from services.source_context.model import LIVE
from specs.full_v1.shared.thread_scope import _time, check_agent_output, check_knowledge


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
        purpose = self.binding["purpose"]
        if (purpose not in ("FAQ", "POLICY") or self.visibility != "traveler_visible"
                or self.channel not in ("WEB", "LINE", "EMAIL", "VOICE")
                or self.store["tenant_id"] != tenant_id or self.predicate in LIVE
                or not self.predicate.strip()):
            raise PermissionError("knowledge scope")
        return dict(tenant_id=tenant_id, store=self.store, channel=self.channel,
                    purpose=purpose, visibility=self.visibility)


def search(request: dict, *, tenant_id: str, environment: str,
           current: Callable[[], KnowledgeAccess], scope_factory: Callable,
           retrieve: Callable, allow_evidence: Callable[[str, dict], bool]) -> dict:
    """只接受 AgentOutput 的 KnowledgeSearch 分支。"""
    check_agent_output(request)
    if request.get("tool") != "knowledge.search":
        raise ValueError("knowledge.search")
    query = request["query"]
    before = deepcopy(current())
    scope = before.scope(tenant_id, environment)
    target = scope_factory(**deepcopy(scope), actor_role="TRAVELER", predicate=before.predicate)
    outcome = retrieve(target, query)
    return outcome.knowledge_result
