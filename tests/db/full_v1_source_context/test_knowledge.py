"""Hosted PG16，使用正式同步、授權、Agent、主線與 RLS，僅模擬引擎 HTTP、模型與內容判定。"""
from dataclasses import replace
from hashlib import sha256

import pytest

from connectors.ragflow import DocumentPayload, RagflowIngestionConnector, ServerRetrievalScope, default_read_capability
from db.repository import conversation_repository as threads
from db.repository.full_v1 import thread_scope
from services.conversations import agent, knowledge
from services.source_context import ragflow_sync as sync
from services.source_context.evidence_judge import EvidenceJudge
from services.source_context.knowledge import EvidenceVerdict, RegisteredRetrieval, WorkPolicy, search_work
from tests.db.full_v1_schema.test_thread import END, grant, inbound, ref, room, uid
from tests.db.full_v1_source_context.test_ragflow_isolation import (
    EFF_FROM, EFF_UNTIL, _FakeRetrievalTransport, _FakeSyncTransport, _bound_cfg, _boundary,
    _remote_doc, _ret_ok, _seed_source, _seed_sync_approval, _sync_ok, install, stores,
)
from tests.full_v1.acceptance.test_cross_channel_knowledge import accept_all, consistent, found, judge_client

REQUEST = dict(tool="knowledge.search", query="幾點入住？")


def indexed(session, selected, x, visibility):
    inst, ds, doc = uid(), uid(), uid()
    cred = f"projects/ci/secrets/{ds}/versions/1"
    cfg = _bound_cfg(inst, cred)
    content = b"Check-in 15:00"
    payload = DocumentPayload(document_name="checkin.txt", source_uri="gs://travel-ci/a/checkin.txt",
                              source_hash=sha256(content).hexdigest(), mode="local", content_bytes=content)
    purpose = "guest_terms" if visibility == "traveler_visible" else "internal_note"
    fields = dict(channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
                  source_context_purpose=purpose, visibility=visibility)
    with session.command(selected) as ctx:
        sync.register_tenant_dataset(ctx, instance_id=inst, dataset_id=ds, isolation_mode="DEDICATED_DATASET",
                                     credential_ref=cred, base_url=cfg.base_url, embedding_model="BAAI/bge-m3@BAAI")
        sid, rev = _seed_source(ctx, x, purpose=purpose)
        keys = dict(source_id=sid, revision=rev, instance_id=inst, dataset_id=ds)
        approval, approved = _seed_sync_approval(ctx, x, **keys, **fields, payload=payload)
    boundary = _boundary(x["store"], inst, ds, cred)
    sync.sync_source_document(
        session, selected, **keys, **fields, document_payload=payload, approval_id=approval,
        approved_at=approved, effective_from=EFF_FROM, effective_until=EFF_UNTIL,
        ingestion_connector=RagflowIngestionConnector(boundary, transport=_FakeSyncTransport(
            [_sync_ok([{"id": doc}]), _sync_ok({"id": doc}), _sync_ok({})])))
    remote = _remote_doc(x["store"], doc, ds, sid, rev, payload, instance_id=inst, **fields)
    sync.reconcile_document_index(session, selected, require_index_change=False, source_id=sid, revision=rev,
        ingestion_connector=RagflowIngestionConnector(boundary, transport=_FakeSyncTransport(
            [_sync_ok({"docs": [remote]})])))
    chunk = dict(id="c-1", content=content.decode(), document_id=doc, document_keyword=remote["name"],
                 dataset_id=ds, similarity=0.9)
    return RegisteredRetrieval(session, selected, cfg, _FakeRetrievalTransport([_ret_ok([chunk])]),
                               default_read_capability(), "room-deluxe", "zh-TW")


def internal_policy(x, retrieval):
    def authorize(ctx, case, work, query):
        scope = ServerRetrievalScope(tenant_id=ctx.tenant, store=ref(x, ctx.tenant), actor_role=ctx.role,
                                     purpose="POLICY", channel="LINE", visibility="internal", predicate="description")
        return WorkPolicy("LINE", "POLICY", "internal", "description", retrieval.active_mappings(ctx, scope))

    return authorize


def test_work_internal_scope_and_foreign_case(stores):
    session, x, other, _ = stores
    selected = session.switch(x["store"])
    retrieval = indexed(session, selected, x, "internal")
    args = dict(session=session, selected=selected, work_id=x["work"], authorize=internal_policy(x, retrieval),
                connector=retrieval, judge_evidence=accept_all)
    assert search_work(REQUEST, case_id=other["case"], **args)["status"] == "UNKNOWN"
    assert not retrieval.transport.requests
    result = search_work(REQUEST, case_id=x["case"], **args)
    assert result["citations"][0]["mapping"]["visibility"] == "internal"
    session.switch(other["store"])
    assert search_work(REQUEST, case_id=x["case"], **args)["status"] == "UNKNOWN"
    assert len(retrieval.transport.requests) == 1


def test_work_verdict_runs_outside_transactions_and_rechecks_source(stores):
    """判定時不持有資料庫交易。判定期間來源撤回，結果不得為有答案。"""
    from services.data_governance import access as governance

    session, x, _, _ = stores
    selected = session.switch(x["store"])
    retrieval = indexed(session, selected, x, "internal")
    answer = retrieval.transport._responses[0]
    retrieval = replace(retrieval, transport=_FakeRetrievalTransport([answer] * 4))
    states = []

    def ask(verdict, during=lambda evidence: None):
        def judge(query, evidence):
            states.append(session.conn.info.transaction_status.name)
            during(evidence)
            return verdict(evidence, 1) if verdict is found else verdict

        result = search_work(REQUEST, case_id=x["case"], session=session, selected=selected, work_id=x["work"],
                             authorize=internal_policy(x, retrieval), connector=retrieval, judge_evidence=judge)
        return result["status"], len(result["citations"])

    withdrawn = []

    def withdraw(evidence):
        source = evidence["citations"][0]["mapping"]["source"]["id"]
        with session.command(selected) as ctx:
            revision, = ctx.conn.execute("SELECT max(revision) FROM source_version WHERE tenant_id=%s AND id=%s",
                                         (ctx.tenant, source)).fetchone()
            withdrawn.append(governance.withdraw(ctx, source, "internal_note", revision=revision, reason="synthetic"))

    assert ask(EvidenceVerdict("NO_ANSWER")) == ("NO_ANSWER", 0)
    assert ask(EvidenceVerdict("CONFLICT", (1,))) == ("CONFLICT", 0)
    assert ask(found) == ("FOUND", 1)
    assert ask(found, withdraw) == ("UNKNOWN", 0)
    assert len(withdrawn) == 1 and states == ["IDLE"] * 4


@pytest.mark.parametrize("withdrawn", [None, 1, 2, 3])
def test_work_judgement_rechecks_source_before_each_request(stores, withdrawn):
    """正式判定器分多次外送，每次都不持有交易。任一步送出後來源撤回，不再送出後面的步驟。"""
    from services.data_governance import access as governance

    session, x, _, _ = stores
    selected = session.switch(x["store"])
    retrieval = indexed(session, selected, x, "internal")
    states, sources = [], []

    def reply(name, sent):
        states.append(session.conn.info.transaction_status.name)
        if len(states) == withdrawn:
            with session.command(selected) as ctx:
                revision, = ctx.conn.execute("SELECT max(revision) FROM source_version WHERE tenant_id=%s AND id=%s",
                                             (ctx.tenant, sources[0])).fetchone()
                governance.withdraw(ctx, sources[0], "internal_note", revision=revision, reason="synthetic")
        return consistent("FOUND", [1])(name, sent)

    client, sent = judge_client(reply)
    formal = EvidenceJudge(client, "synthetic", 30.0)

    def judge(query, evidence):
        sources.append(evidence["citations"][0]["mapping"]["source"]["id"])
        return formal(query, evidence)

    result = search_work(REQUEST, case_id=x["case"], session=session, selected=selected, work_id=x["work"],
                         authorize=internal_policy(x, retrieval), connector=retrieval, judge_evidence=judge)
    assert (result["status"], len(result["citations"])) == (("UNKNOWN", 0) if withdrawn else ("FOUND", 1))
    assert states == ["IDLE"] * len(sent) and len(sent) == (withdrawn or 3)


def test_agent_response_reuses_verified_evidence(stores):
    session, x, _, _ = stores
    selected = session.switch(x["store"])
    retrieval = indexed(session, selected, x, "traveler_visible")
    thread = uid()
    with session.command(selected) as ctx:
        conn = ctx.conn
        sid, account, conversation = room(conn, x, "LINE", thread, [x["case"]])
        old = grant(conn, x, sid, conversation, uid())
        link = dict(old, purpose="POLICY", identity_grant=ref(x, uid()),
                    challenge=dict(old["challenge"], challenge=ref(x, uid())))
        thread_scope.issue_grant(conn, link, session_id=sid)
        lease = dict(schema_version="1.1", tenant_id=x["store"], thread=ref(x, thread), owner=ref(x, ctx.actor),
                     owner_epoch=1, state="AI_ACTIVE", expires_at=END, handoff_attempt=None,
                     accepted_evidence=None, connected_evidence=None)
        thread_scope.append_lease(conn, lease, expected_epoch=0)
        event = dict(inbound(x, sid, 1), identity_grant=link["identity_grant"])
        threads.append_event(conn, thread_id=thread, account_id=account, expected_revision=0, event=event)
        b = dict(schema_version="1.1", tenant_id=x["store"], environment="MOCK", thread=lease["thread"],
                 thread_revision=1, session=ref(x, sid), conversation=ref(x, conversation),
                 subject=link["identity"]["subject"], case=link["case"], identity_grant=link["identity_grant"],
                 channel_identity=link["identity"]["channel_identity"], link_revision=1,
                 owner=lease["owner"], owner_epoch=1, owner_revision=0, work=ref(x, x["work"]),
                 work_revision=1, case_revision=1, resource=link["resource"], purpose="POLICY", demand_revision=1)

    def read(conn):
        return agent.View(b, [], [], [])

    args = dict(read=read, retrieval=retrieval, predicate="description")

    def access():
        with session.command(selected) as ctx:
            return knowledge.session_access(ctx, **args)

    def current():
        with session.command(selected) as ctx:
            _, context, identity = agent._snapshot(ctx.conn, read)
            return context, identity.now

    from contextlib import contextmanager

    @contextmanager
    def transaction():
        with session.command(selected) as ctx:
            yield ctx.conn

    tools = knowledge.read_tools(current=current, quote_request=None, knowledge_access=access,
                                 connector=retrieval, judge_evidence=accept_all)
    turn = agent.run_turn(transaction=transaction, read=read, model=lambda _: REQUEST, holder=None, read_tool=tools)
    item, = turn["result"]["citations"]
    answer = dict(inbound(x, sid, 2), event_type="AI_RESPONSE", owner_epoch=1,
                  identity_grant=link["identity_grant"], actor=dict(actor_kind="AI_AGENT", actor_id=session.actor))
    with session.command(selected) as ctx:
        with pytest.raises(PermissionError):
            knowledge.append_response(ctx, **args, turn=turn, event=dict(answer, session=ref(x, uid())))
        assert knowledge.append_response(ctx, **args, turn=turn, event=answer) == "CREATED"
        assert ctx.conn.execute("SELECT evidence_id::text,payload_hash FROM evidence_link WHERE id=%s",
                                (answer["event_id"],)).fetchone() == (item["evidence_ref"]["id"], item["chunk_hash"])
