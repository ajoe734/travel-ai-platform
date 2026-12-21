"""RAG-VOICE-TOOL-01 的文字與語音共用唯讀入口。"""
from dataclasses import dataclass

from connectors.ragflow import ServerRetrievalScope

from services.conversations.context import build_agent_context
from services.source_context.knowledge import search
from services.source_context.model import STATIC
from specs.full_v1.shared.thread_scope import _validate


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

    actor_role = "TRAVELER"

    def scope(self, tenant_id, environment):
        build_agent_context(tenant_id=tenant_id, environment=environment,
                            binding=self.binding, link=self.link, lease=self.lease, now=self.now)
        _validate("TenantScopedRef", self.store, tenant_id)
        purpose = self.binding["purpose"]
        if (purpose not in ("FAQ", "POLICY") or self.visibility != "traveler_visible"
                or self.channel not in ("WEB", "LINE", "EMAIL", "VOICE")
                or self.predicate not in STATIC):
            raise PermissionError("knowledge scope")
        return dict(tenant_id=tenant_id, store=self.store, channel=self.channel,
                    purpose=purpose, visibility=self.visibility)


def read_tools(*, current, quote_request, knowledge_access, connector, allow_evidence):
    """注入 agent.run_turn 的 read_tool，保留原 session binding 與正式報價路徑。"""
    from services.execution.travel_tools import ReadTools

    return ReadTools(current, quote_request, knowledge_access,
                     dict(scope_factory=ServerRetrievalScope, retrieve=connector.retrieve,
                          allow_evidence=allow_evidence))
