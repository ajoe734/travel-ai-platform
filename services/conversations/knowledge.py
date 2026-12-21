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


def append_response(ctx, *, current, retrieval, turn, event):
    """在原回覆交易內引用可信 ReadTools 結果。禁止將空結果或商家內文附到旅客主線。"""
    from db.repository import conversation_repository as threads
    from services.source_context.knowledge import check_chunks
    from specs.full_v1.shared.thread_scope import check_knowledge

    conn = ctx.conn
    binding = turn["binding"]
    thread_id = binding["thread"]["id"]
    tenant, environment = threads.lock_thread(conn, thread_id)
    access = current(ctx)
    scope = access.scope(tenant, environment)
    result = turn["result"]
    if (turn["tool"] != "knowledge.search" or result["status"] != "FOUND"
            or not isinstance(access, KnowledgeAccess) or access.binding != binding
            or event["event_type"] != "AI_RESPONSE" or event.get("evidence_links")
            or event["visibility"] != "traveler_visible" or event["session"] != binding["session"]
            or event["case"] != binding["case"] or event["owner_epoch"] != binding["owner_epoch"]
            or event["actor"] != dict(actor_kind="AI_AGENT", actor_id=binding["owner"]["id"])):
        raise PermissionError("knowledge response")
    room = conn.execute(
        """SELECT account_id FROM channel_session WHERE tenant_id=%s AND thread_id=%s AND id=%s
           AND conversation_id=%s AND channel=%s AND status='ACTIVE'""",
        (tenant, thread_id, binding["session"]["id"], binding["conversation"]["id"],
         access.channel)).fetchone()
    if not room:
        raise PermissionError("channel session")
    target = ServerRetrievalScope(**scope, actor_role="TRAVELER", predicate=access.predicate)
    active = retrieval.active_mappings(ctx, target)
    check_knowledge(result, mapping=[m for m in active if m in access.mappings], now=access.now, **scope)
    check_chunks(result)
    links = []
    for item in result["citations"]:
        mapping = item["mapping"]
        # RAG mapping.source 是 source_version.id，Thread SourceRef.source 是 source_account.source_id。
        row = conn.execute(
            """SELECT a.source_id,v.account_id,v.external_ref,v.observed_at
               FROM source_version v JOIN source_account a
                 ON (a.tenant_id,a.id)=(v.tenant_id,v.account_id)
               WHERE v.tenant_id=%s AND v.id=%s AND v.source_revision=%s
                 AND v.purpose='guest_terms' AND v.usage='ACTIVE' AND v.confirmed
                 AND source_allowed(v.id,v.revision,v.purpose,'READ')
                 AND NOT EXISTS (SELECT FROM source_version n WHERE n.tenant_id=v.tenant_id
                                 AND n.id=v.id AND n.revision>v.revision)""",
            (tenant, mapping["source"]["id"], mapping["source_revision"])).fetchone()
        if not row:
            raise PermissionError("source version")
        source = dict(schema_version="1.0", tenant_id=tenant, scope=access.store,
                      source=dict(tenant_id=tenant, id=str(row[0])),
                      account=dict(tenant_id=tenant, id=str(row[1])), external_ref=row[2],
                      observed_at=row[3].isoformat(), source_revision=mapping["source_revision"],
                      purpose="guest_terms", usage="ACTIVE")
        links.append(dict(schema_version="1.1", tenant_id=tenant, source=source,
                          payload_hash=item["chunk_hash"], visibility=access.visibility,
                          evidence_ref=item["evidence_ref"]))
    return threads.append_event(conn, thread_id=thread_id, account_id=room[0],
                                expected_revision=binding["thread_revision"],
                                event=dict(event, evidence_links=links))
