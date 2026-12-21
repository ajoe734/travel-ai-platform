"""共用 HTTP Agent、正式 RAG 授權與跨連線引用。僅使用合成引擎、內容與登入。"""
from db.repository import db, conversation_repository as threads
from db.repository.full_v1 import thread_scope
from services.application.http import Application, StaticSessionResolver
from services.application.thread_channels import KnowledgeRoute
from services.application.threads import ThreadRuntime
from services.conversations import agent
from tests.db.full_v1_application.test_thread_http import login
from tests.db.full_v1_schema.test_thread import END, grant, inbound, ref, room, uid
from tests.db.full_v1_source_context.test_knowledge import REQUEST, indexed, install, stores
from tests.full_v1.application.test_http_entrypoint import call


def test_http_citations(stores, app_database_url):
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


    def response(ctx, turn):
        return dict(inbound(x, sid, 2), event_type="AI_RESPONSE", owner_epoch=1,
                    identity_grant=link["identity_grant"], actor=dict(actor_kind="AI_AGENT", actor_id=session.actor))

    knowledge = KnowledgeRoute(retrieval, "description", lambda *_: True, response)
    revoked = True

    def authorize(conn, context, resource, action):
        return not (revoked and action == "turn" and conn is session.conn)

    runtime = ThreadRuntime(lambda: db.connect(app_database_url), authorize, "MOCK",
        turns=lambda *_: dict(read=read, model=lambda _: REQUEST, holder="test", knowledge=knowledge))
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, session.actor)}),
                      workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"
    assert call(app, "POST", path + "turn", body=dict(session_id=sid))[0] == 403
    assert not retrieval.transport.requests
    revoked = False
    status, result, _ = call(app, "POST", path + "turn", body=dict(session_id=sid))
    assert status == 200 and result["status"] == "FOUND"
    status, body, _ = call(app, "GET", path + "citations")
    assert status == 200 and len(retrieval.transport.requests) == 1
    citation, = body["citations"]
    assert citation["event_id"] == result["event_id"]
    with session.command(selected) as ctx:
        assert ctx.conn.execute("SELECT evidence_id::text,payload_hash FROM evidence_link WHERE id=%s",
            (result["event_id"],)).fetchone() == (citation["links"][0]["evidence_ref"]["id"],
                                                 citation["links"][0]["payload_hash"])
