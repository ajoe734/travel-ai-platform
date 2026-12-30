"""目前登入者經既有 Application 逐次讀取事件。PG 與瀏覽器共用同一組合成案例。"""
from dataclasses import replace
import json

import psycopg
import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.voice_gateway.types import VerificationTier
from db.repository import db, full_v1, voice_repository
from db.repository.conversation_content_repository import store_content
from services.application.http import StaticSessionResolver
from services.application.threads import ThreadRuntime, create_application
from services.conversations.content_access import RetainedRecording
from services.conversations.timeline_projection import ContentRetention
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_acceptance.test_transcript_audio_access import _recording, _voice_room
from tests.db.full_v1_application.test_thread_http import login
from tests.db.full_v1_conversations.test_conversation_content_access import END, _authorize, _capture
from tests.db.full_v1_schema.test_thread import ref, stores, uid
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.application.test_thread_capture import recording_consent, with_recording
from tests.full_v1.application.test_thread_content import read_content, sample_audio


BODY = "我改成星期五出發，保留 <原單>。"


def recording_evidence(conn, key, consent, audio_id):
    session = voice_repository.get_session(conn, tenant_id=key.tenant_id, session_id=key.session_id)
    recording = _recording(
        key.tenant_id, session, key.session_id, key.event_id, expires_at=END.isoformat(),
        allowed_purposes=frozenset({"CASE_REVIEW"}), audio_ref=ref({"store": key.tenant_id}, audio_id),
        recording_consent_ref=ref({"store": key.tenant_id}, consent))
    return {"recording_access": [recording]}


class CapturedContent:
    def __init__(self, conn, admin_url, x, actor, *, voice=True):
        self.voice = voice
        self.audio_id = uid()
        self.admin_url = admin_url
        with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
            self.key, _ = _capture(conn, x, actor, voice, BODY)
            assert store_content(conn, self.key, content=BODY, retain_until=END)
            if voice:
                assert store_content(conn, self.key, content=sample_audio(), retain_until=END)
        with psycopg.connect(admin_url) as admin:
            self.consent = {"TEXT": _authorize(admin, self.key, actor, "TEXT", BODY.encode(), purpose="CASE_REVIEW")}
            if voice:
                self.consent["AUDIO"] = _authorize(admin, self.key, actor, "AUDIO", sample_audio(),
                                                    purpose="CASE_REVIEW")

    def evidence(self, conn):
        return recording_evidence(conn, self.key, self.consent["AUDIO"], self.audio_id) if self.voice else {}

    def revoke(self, kind):
        with psycopg.connect(self.admin_url) as admin:
            admin.execute("INSERT INTO conversation_consent_revocation (tenant_id,consent_id) VALUES (%s,%s)",
                          (self.key.tenant_id, self.consent[kind]))


@pytest.mark.parametrize("voice", [False, True])
def test_application_rereads_the_bound_event_after_grant_changes(conn, stores, app_database_url,
                                                               admin_database_url, voice):
    actor, x, other = stores
    content = CapturedContent(conn, admin_database_url, x, actor, voice=voice)
    merchant = login(x, actor)
    caps = merchant.capabilities | {"threads:audio", "threads:restricted", "threads:pii"}
    sessions = StaticSessionResolver({"merchant": replace(merchant, capabilities=caps),
                                      "south": replace(login(other, actor), capabilities=caps)})

    def connect():
        return db.connect(app_database_url)

    retentions = []
    target = create_application(
        sessions=sessions, repository=PostgresWorkbenchRepository(connect, actor_id=actor),
        environment="MOCK", connector=OtaDelayedPublicationMock(),
        threads=ThreadRuntime(connect, lambda *_: True, "MOCK",
                              evidence=lambda c, *_: dict(content.evidence(c), content_retentions=retentions)))
    args = target, content.key.thread_id, content.key.event_id
    status, payload, _ = read_content(*args, "text")
    assert status == 200 and json.loads(payload)["text"] == BODY
    assert read_content(*args, "text", token="south")[0] == 403
    if voice:
        assert _event_available(*args[:2], content.key.event_id)[1]["audio"]["playable"] is True
        assert read_content(*args, "audio") == (200, sample_audio(), "audio/wav")
        retentions.append(ContentRetention(tenant_id=x["store"], event_id=content.key.event_id, retention="EXPIRED"))
        avail, expired_row = _event_available(*args[:2], content.key.event_id)
        assert avail is False and expired_row["audio"]["playable"] is True
        assert read_content(*args, "text")[0] == read_content(*args, "text", method="HEAD")[0] == 403
        assert read_content(*args, "audio") == (200, sample_audio(), "audio/wav")
        assert read_content(*args, "audio", method="HEAD")[0] == 200
        assert read_content(*args, "audio", token="south")[0] == 403
        retentions.clear()
        content.revoke("AUDIO")
        assert _event_available(*args[:2], content.key.event_id)[1]["audio"] == {
            "playable": False, "audio_ref": None, "access_status": "DENIED",
        }
        assert read_content(*args, "audio", method="HEAD")[0] == 403
        assert read_content(*args, "audio")[0] == 403
        assert read_content(*args, "text")[0] == 200
    content.revoke("TEXT")
    status, payload, _ = read_content(*args, "text")
    assert status == 403 and BODY.encode() not in payload
    sessions.revoke("merchant")
    assert read_content(*args, "text")[0] == 401


@pytest.mark.parametrize("channel, recorded, separate_ref", [
    pytest.param("LINE", False, False, id="LINE"), pytest.param("VOICE", False, False, id="VOICE"),
    pytest.param("VOICE", True, False, id="VOICE-recording"),
    pytest.param("VOICE", True, True, id="VOICE-recording-separate-transcript"),
])
def test_new_inbound_requires_separate_authorization_for_workbench_content(
        conn, stores, app_database_url, admin_database_url, channel, recorded, separate_ref):
    """收件本身寫入正文。管理連線只提供正式資料庫外的政策核發與撤回。"""
    from hashlib import sha256

    from connectors.messaging import (SignedTextWebhookVerifier, TextChannelAdapter, WebhookAccountConfig,
                                      default_text_capabilities)
    from services.application.thread_channels import SignedTextRoute
    from services.conversations.ingress import ChannelAccount
    from services.conversations.text import TextThreadBinding
    from tests.db.full_v1_application.test_thread_http import Provider
    from tests.db.full_v1_conversations.test_text_channels_pg import SYNTHETIC_SECRET, _signed_headers
    from tests.db.full_v1_schema.test_thread import START, VERIFIED, grant, inbound, room

    actor, x, other = stores
    tenant, thread, content_ref = x["store"], uid(), uid()
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        session = _voice_room(conn, x, thread) if recorded else room(conn, x, channel, thread, [x["case"]])
        sid, account, conversation = session
        source = grant(conn, x, sid, conversation, uid())
        if channel == "VOICE":
            turn = uid()
            voice_repository.append_turn(conn, tenant_id=tenant, turn_id=turn, session_id=sid,
                                         demand_revision=1, status="FINAL",
                                         transcript_ref="offline-asr-fixture-1" if separate_ref else content_ref)

    if channel == "LINE":
        adapter = TextChannelAdapter(tenant_id=tenant, account_id=account, environment="MOCK", channel_type=channel,
                                     producer="signed-line", capabilities=default_text_capabilities(channel))
        binding = TextThreadBinding(tenant, "MOCK", thread, conversation, sid, actor, uid(), x["case"],
                                    identity_grant_id=source["identity_grant"]["id"])
        verifier = SignedTextWebhookVerifier({"line": WebhookAccountConfig("line", adapter, SYNTHETIC_SECRET)},
                                             resolve_binding=lambda *_: binding, clock=lambda: VERIFIED)
        route = SignedTextRoute(ChannelAccount(tenant, account, "MOCK", adapter.producer, actor),
                                channel, verifier, lambda _: None, lambda _: None)
        payload = json.dumps(dict(source_event_id=uid(), external_conversation_ref=conversation,
                                  provider_session_ref=sid, external_actor_ref="guest", occurred_at=START,
                                  text=BODY, content_ref_id=content_ref))
        request = dict(provider="line", payload=payload, signature=_signed_headers(channel, payload.encode())[
            "X-Line-Signature"])
    else:
        grant_record = recording_consent(tenant, sid, thread=thread, case=x["case"], session=sid) if recorded else None

        class Transcript(Provider):
            def normalize_event(self, source):
                normalized = super().normalize_event(source)
                if recorded:
                    normalized = with_recording(normalized, grant_record, sample_audio())
                return replace(normalized, message=replace(normalized.message, text=BODY))

        event = dict(inbound(x, sid, 1), event_type="TRANSCRIPT", visibility="restricted",
                     content_ref=ref(x, content_ref), content_hash=sha256(BODY.encode()).hexdigest(),
                     identity_grant=source["identity_grant"], segment=dict(
                         schema_version="1.0", tenant_id=tenant, turn=ref(x, turn), sequence=1,
                         start_ms=0, end_ms=1000, confidence=0.9, language="zh-TW"))
        route = Transcript(x, actor, channel, session, event)
        request = dict(provider="voice", signature="verified", payload="final transcript")

    def connect():
        return db.connect(app_database_url)

    captured = []

    def retain_until(tx, key, event_type):
        assert tx.execute("SELECT current_user").fetchone() == ("app_role",)
        assert event_type == ("TRANSCRIPT" if channel == "VOICE" else "INBOUND_MESSAGE")
        assert key.tenant_id == tenant and key.case_id == x["case"] and key.thread_id == thread
        assert key.session_id == sid and key.content_ref == content_ref
        captured.append(key)
        return END

    recording_notice, audio_id = uid(), uid()
    recordings = []

    def recording(tx, key, turn_id, manifest):
        assert recorded and tx.execute("SELECT current_user").fetchone() == ("app_role",)
        assert turn_id == turn and manifest == grant_record.manifest_ref
        recordings.append(key)
        return RetainedRecording(key=key, turn_id=turn_id, consent=grant_record, retain_until=END,
                                 tier=VerificationTier.CONTRACT_UNIT, wav=sample_audio())

    def evidence(tx, *_):
        # 此處只代表錄音目錄仍有可用檔案，另由管理端核發及撤回該員工的播放權。
        return recording_evidence(tx, key, recording_notice, audio_id) if recorded and recordings else {}

    merchant = login(x, actor)
    caps = merchant.capabilities | {"threads:restricted", "threads:pii", "threads:audio"}
    sessions = StaticSessionResolver({"merchant": replace(merchant, capabilities=caps),
                                      "south": replace(login(other, actor), capabilities=caps)})
    app = create_application(sessions=sessions, repository=PostgresWorkbenchRepository(connect, actor_id=actor),
        environment="MOCK", connector=OtaDelayedPublicationMock(),
        threads=ThreadRuntime(connect, lambda *_: True, "MOCK", channels=lambda *_: route,
                              retain_until=retain_until, recording_source=recording, evidence=evidence))
    for expected in ("CREATED", "DUPLICATE"):
        status, result, _ = call(app, "POST", f"/v1/threads/{thread}/inbound", body=request)
        assert status == 202 and result["outcome"] == expected, result
    key, = recordings if separate_ref else captured
    assert captured == ([] if separate_ref else [key])
    assert recordings == ([key] if recorded else [])
    args = app, thread, key.event_id, "text"

    def text_available():
        t_status, timeline, _ = call(app, "GET", f"/v1/threads/{thread}/timeline")
        assert t_status == 200
        return next(e for e in timeline["events"] if e["event_id"] == key.event_id)["content_available"]

    def audio_state():
        t_status, timeline, _ = call(app, "GET", f"/v1/threads/{thread}/timeline")
        assert t_status == 200
        return next(e for e in timeline["events"] if e["event_id"] == key.event_id)["audio"]

    assert text_available() is False
    assert read_content(*args)[0] == read_content(*args, method="HEAD")[0] == 403
    if separate_ref:
        with psycopg.connect(admin_database_url) as admin:
            assert admin.execute("SELECT kind FROM conversation_content WHERE tenant_id=%s AND event_id=%s",
                                 (tenant, key.event_id)).fetchall() == [("AUDIO",)]
        assert text_available() is False
    else:
        with psycopg.connect(admin_database_url) as admin:
            consent = _authorize(admin, key, actor, "TEXT", BODY.encode(), purpose="CASE_REVIEW")
        assert text_available() is True
        assert read_content(*args, method="HEAD")[0] == 200
        status, payload, _ = read_content(*args)
        assert status == 200 and json.loads(payload) == {"event_id": key.event_id, "text": BODY}
        assert read_content(*args, token="south")[0] == 403
    audio_args = app, thread, key.event_id, "audio"
    if recorded:
        assert audio_state() == {"playable": False, "audio_ref": None, "access_status": "DENIED"}
    assert read_content(*audio_args)[0] == read_content(*audio_args, method="HEAD")[0] == 403
    if recorded:
        with psycopg.connect(admin_database_url) as admin:
            playback_grant = _authorize(admin, key, actor, "AUDIO", sample_audio(), purpose="CASE_REVIEW")
        assert audio_state()["playable"] is True
        assert read_content(*audio_args, method="HEAD")[0] == 200
        assert read_content(*audio_args) == (200, sample_audio(), "audio/wav")
        assert read_content(*audio_args, token="south")[0] == 403
        with psycopg.connect(admin_database_url) as admin:
            admin.execute("INSERT INTO conversation_consent_revocation (tenant_id,consent_id) VALUES (%s,%s)",
                          (tenant, playback_grant))
        assert audio_state() == {"playable": False, "audio_ref": None, "access_status": "DENIED"}
        assert read_content(*audio_args)[0] == read_content(*audio_args, method="HEAD")[0] == 403
        assert read_content(*args)[0] == (403 if separate_ref else 200)
    if not separate_ref:
        with psycopg.connect(admin_database_url) as admin:
            admin.execute("INSERT INTO conversation_consent_revocation (tenant_id,consent_id) VALUES (%s,%s)",
                          (tenant, consent))
    assert read_content(*args)[0] == read_content(*args, method="HEAD")[0] == 403
    assert text_available() is False


def _authorize_event(admin_url, tenant_id, thread_id, case_id, session_id, event_id, content_ref,
                     content_hash, actor_id, kind, payload, *, purpose="CASE_REVIEW", sequence=1):
    from hashlib import sha256

    consent = uid()
    with psycopg.connect(admin_url) as admin:
        admin.execute("""
            INSERT INTO customer_consent
              (tenant_id,id,case_id,subject,target_type,target_id,target_revision,target_hash,
               purpose,confirmation_nonce_id,evidence_ref,issued_at,expires_at)
            VALUES (%s,%s,%s,'{"fixture":true}',%s,%s,%s,%s,%s,%s,'synthetic',now()-interval '1 day',%s)
            """, (tenant_id, consent, case_id, "CONVERSATION_" + kind, event_id, sequence,
                  sha256(payload).hexdigest(), purpose, uid(), END))
        admin.execute("""
            INSERT INTO conversation_content_grant
              (tenant_id,event_id,kind,actor_id,consent_id,valid_from,valid_until)
            VALUES (%s,%s,%s,%s,%s,now(),%s)
            """, (tenant_id, event_id, kind, actor_id, consent, END))
    return consent


def _revoke_consent(admin_url, tenant_id, consent_id):
    with psycopg.connect(admin_url) as admin:
        admin.execute("INSERT INTO conversation_consent_revocation (tenant_id,consent_id) VALUES (%s,%s)",
                      (tenant_id, consent_id))


def _event_available(app, thread_id, event_id):
    status, timeline, _ = call(app, "GET", f"/v1/threads/{thread_id}/timeline")
    assert status == 200
    row = next(e for e in timeline["events"] if e["event_id"] == event_id)
    return row["content_available"], row


@pytest.mark.parametrize("path_kind", ["knowledge", "delivery"])
def test_ai_response_from_formal_turn_paths_requires_separate_authorization(
        conn, stores, app_database_url, admin_database_url, path_kind):
    """AI_RESPONSE 由 run_turn 兩條正式路徑建立→獨立授權→GET/HEAD 200→撤權 403；未保存時不露出可用按鈕。"""
    from hashlib import sha256
    from db.repository import conversation_repository
    from db.repository.full_v1 import thread_scope
    from services.application.thread_channels import KnowledgeRoute
    from services.conversations import agent
    from services.conversations.delivery import DeliveryReceipt
    from services.conversations.text import TextReplyResult
    from tests.db.full_v1_schema.test_thread import VERIFIED, grant, inbound, room

    actor, x, other = stores
    tenant, thread = x["store"], uid()
    ai_text = "入住時間為下午三點，總價 1800 元。"
    ai_id, ai_ref, correlation = uid(), uid(), uid()
    attempt_id = uid()

    def connect():
        return db.connect(app_database_url)

    def make_ai_event(seq, grant_ref, event_id=None, content_ref=None):
        eid = event_id or uid()
        cref = content_ref or uid()
        event = dict(
            inbound(x, sid, seq), event_id=eid, event_type="AI_RESPONSE",
            visibility="traveler_visible", owner_epoch=1, correlation_id=correlation,
            identity_grant=grant_ref, content_ref=ref(x, cref),
            content_hash=sha256(ai_text.encode()).hexdigest(),
            actor=dict(actor_kind="AI_AGENT", actor_id=actor),
        )
        event.pop("source_event_id", None)
        event.pop("producer", None)
        return event

    if path_kind == "knowledge":
        import inspect
        from db.seeds import full_v1 as seed
        from services.organization.context import StoreSession
        from tests.db.full_v1_source_context.test_knowledge import REQUEST, indexed as k_indexed, install
        from tests.db.full_v1_source_context.test_ragflow_isolation import _FakeRetrievalTransport, _ret_ok
        from tests.full_v1.acceptance.test_cross_channel_knowledge import judged

        inspect.unwrap(install)(admin_database_url)
        with psycopg.connect(admin_database_url) as admin:
            admin.execute("UPDATE store_membership SET store_role='MANAGER' WHERE actor_id=%s", (actor,))
        # 以原測試的 conn/stores 在同一 tenant 建立最小 knowledge fixture。
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            org_id = conn.execute("SELECT organization_id::text FROM tenant WHERE id=%s", (tenant,)).fetchone()[0]
            sid, account, conversation = room(conn, x, "LINE", thread, [x["case"]])
            old = grant(conn, x, sid, conversation, uid())
            link = dict(old, purpose="POLICY", identity_grant=ref(x, uid()),
                        challenge=dict(old["challenge"], challenge=ref(x, uid())))
            thread_scope.issue_grant(conn, link, session_id=sid)
            lease = dict(schema_version="1.1", tenant_id=tenant, thread=ref(x, thread), owner=ref(x, actor),
                         owner_epoch=1, state="AI_ACTIVE", expires_at=END.isoformat(), handoff_attempt=None,
                         accepted_evidence=None, connected_evidence=None)
            thread_scope.append_lease(conn, lease, expected_epoch=0)
            q_event = dict(inbound(x, sid, 1), identity_grant=link["identity_grant"])
            assert conversation_repository.append_event(conn, thread_id=thread, account_id=account,
                                                        expected_revision=0, event=q_event) == "CREATED"
            binding = dict(schema_version="1.1", tenant_id=tenant, environment="MOCK", thread=lease["thread"],
                           thread_revision=1, session=ref(x, sid), conversation=ref(x, conversation),
                           subject=link["identity"]["subject"], case=link["case"],
                           identity_grant=link["identity_grant"],
                           channel_identity=link["identity"]["channel_identity"], link_revision=1,
                           owner=lease["owner"], owner_epoch=1, owner_revision=0, work=ref(x, x["work"]),
                           work_revision=1, case_revision=1, resource=link["resource"], purpose="POLICY",
                           demand_revision=1)
        with connect() as k_conn:
            store_session = StoreSession(k_conn, organization_id=org_id, actor_id=actor)
            selected = store_session.switch(tenant)
            with store_session.command(selected) as ctx:
                seed.itinerary(ctx.conn, x)
            retrieval = k_indexed(store_session, selected, x, "traveler_visible")
            chunk, = retrieval.transport._responses[0].body["data"]["chunks"]
            retrieval = replace(retrieval, transport=_FakeRetrievalTransport([_ret_ok([chunk])]))

            def make_response(ctx, turn):
                ev = make_ai_event(2, link["identity_grant"], event_id=ai_id, content_ref=ai_ref)
                return TextReplyResult(thread={}, event=ev, rendered_text=ai_text)

            knowledge_route = KnowledgeRoute(retrieval, "description", judged("FOUND", 1), make_response)
            route = dict(read=lambda c: agent.View(binding, [], [], []), model=lambda _: REQUEST,
                         holder="test", knowledge=knowledge_route)
            merchant = login(x, actor)
            caps = merchant.capabilities | {"threads:restricted", "threads:pii"}
            sessions = StaticSessionResolver({"merchant": replace(merchant, capabilities=caps),
                                              "south": replace(login(other, actor), capabilities=caps)})
            runtime = ThreadRuntime(connect, lambda *_: True, "MOCK", turns=lambda *_: route,
                                    retain_until=lambda *_: END)
            app = create_application(sessions=sessions, repository=PostgresWorkbenchRepository(connect, actor_id=actor),
                                     environment="MOCK", connector=OtaDelayedPublicationMock(), threads=runtime)
            status, result, _ = call(app, "POST", f"/v1/threads/{thread}/turn", body=dict(session_id=sid))
            assert status == 200 and result == {"status": "FOUND", "event_id": ai_id}
        seq = 2
    else:
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            sid, account, conversation = room(conn, x, "LINE", thread, [x["case"]])
            link = grant(conn, x, sid, conversation, uid())
            lease = dict(schema_version="1.1", tenant_id=tenant, thread=ref(x, thread), owner=ref(x, actor),
                         owner_epoch=1, state="AI_ACTIVE", expires_at=END.isoformat(), handoff_attempt=None,
                         accepted_evidence=None, connected_evidence=None)
            thread_scope.append_lease(conn, lease, expected_epoch=0)
            q_event = dict(inbound(x, sid, 1), identity_grant=link["identity_grant"])
            assert conversation_repository.append_event(conn, thread_id=thread, account_id=account,
                                                        expected_revision=0, event=q_event) == "CREATED"
            binding = dict(schema_version="1.1", tenant_id=tenant, environment="MOCK", thread=lease["thread"],
                           thread_revision=1, session=ref(x, sid), conversation=ref(x, conversation),
                           subject=link["identity"]["subject"], case=link["case"],
                           identity_grant=link["identity_grant"],
                           channel_identity=link["identity"]["channel_identity"], link_revision=1,
                           owner=lease["owner"], owner_epoch=1, owner_revision=0, work=ref(x, x["work"]),
                           work_revision=1, case_revision=1, resource=link["resource"], purpose="BOOK",
                           demand_revision=1)

        def deliver(c, result):
            ev = make_ai_event(2, link["identity_grant"], event_id=ai_id, content_ref=ai_ref)
            assert conversation_repository.append_event(c, thread_id=thread, account_id=account,
                                                        expected_revision=1, event=ev) == "CREATED"
            return dict(reply_event_id=ai_id, attempt_id=attempt_id, retry_key=ai_id,
                        correlation_id=correlation, payload={"text": ai_text}, occurred_at=VERIFIED,
                        rendered_text=ai_text,
                        submit=lambda: DeliveryReceipt("DELIVERED", "line-msg", "v1", VERIFIED, VERIFIED))

        route = dict(read=lambda c: agent.View(binding, [], [], []), model=lambda _: dict(response=ai_text),
                     holder="worker", delivery=deliver)
        merchant = login(x, actor)
        caps = merchant.capabilities | {"threads:restricted", "threads:pii"}
        sessions = StaticSessionResolver({"merchant": replace(merchant, capabilities=caps),
                                          "south": replace(login(other, actor), capabilities=caps)})
        runtime = ThreadRuntime(connect, lambda *_: True, "MOCK", turns=lambda *_: route,
                                retain_until=lambda *_: END)
        app = create_application(sessions=sessions, repository=PostgresWorkbenchRepository(connect, actor_id=actor),
                                 environment="MOCK", connector=OtaDelayedPublicationMock(), threads=runtime)
        status, result, _ = call(app, "POST", f"/v1/threads/{thread}/turn", body=dict(session_id=sid))
        assert status == 200 and result == {"status": "DELIVERED", "event_id": ai_id}
        seq = 2

    # 1. 未授權前：時間線回 content_available=False（不輸出不可用按鈕），GET/HEAD 回 403。
    assert _event_available(app, thread, ai_id)[0] is False
    args = app, thread, ai_id, "text"
    assert read_content(*args)[0] == read_content(*args, method="HEAD")[0] == 403

    # 2. 獨立核發 CASE_REVIEW 文字授權後：時間線回 True，GET/HEAD 回 200，跨店 403。
    consent = _authorize_event(admin_database_url, tenant, thread, x["case"], sid, ai_id, ai_ref,
                               sha256(ai_text.encode()).hexdigest(), actor, "TEXT", ai_text.encode(),
                               sequence=seq)
    assert _event_available(app, thread, ai_id)[0] is True
    assert read_content(*args, method="HEAD")[0] == 200
    status, payload, _ = read_content(*args)
    assert status == 200 and json.loads(payload) == {"event_id": ai_id, "text": ai_text}
    assert read_content(*args, token="south")[0] == 403

    # 3. 撤權後：GET/HEAD 403，時間線回復 False。
    _revoke_consent(admin_database_url, tenant, consent)
    assert read_content(*args)[0] == read_content(*args, method="HEAD")[0] == 403
    assert _event_available(app, thread, ai_id)[0] is False

    # 4. 未設定 retain_until（未保存正文）的 AI_RESPONSE：不寫入 conversation_content，按鈕不出現。
    if path_kind == "delivery":
        ai_id_2, ai_ref_2, attempt_2 = uid(), uid(), uid()
        binding_2 = dict(binding, thread_revision=2)

        def deliver_no_store(c, result):
            ev = make_ai_event(3, link["identity_grant"], event_id=ai_id_2, content_ref=ai_ref_2)
            assert conversation_repository.append_event(c, thread_id=thread, account_id=account,
                                                        expected_revision=2, event=ev) == "CREATED"
            return dict(reply_event_id=ai_id_2, attempt_id=attempt_2, retry_key=ai_id_2,
                        correlation_id=correlation, payload={"text": ai_text}, occurred_at=VERIFIED,
                        rendered_text=ai_text,
                        submit=lambda: DeliveryReceipt("DELIVERED", "line-msg-2", "v1", VERIFIED, VERIFIED))

        runtime_no_retain = replace(runtime, retain_until=None,
                                    turns=lambda *_: dict(read=lambda c: agent.View(binding_2, [], [], []),
                                                          model=lambda _: dict(response=ai_text), holder="worker",
                                                          delivery=deliver_no_store))
        app_no_retain = create_application(sessions=sessions,
                                           repository=PostgresWorkbenchRepository(connect, actor_id=actor),
                                           environment="MOCK", connector=OtaDelayedPublicationMock(),
                                           threads=runtime_no_retain)
        assert call(app_no_retain, "POST", f"/v1/threads/{thread}/turn", body=dict(session_id=sid))[0] == 200
        with psycopg.connect(admin_database_url) as admin:
            assert admin.execute("SELECT count(*) FROM conversation_content WHERE tenant_id=%s AND event_id=%s",
                                 (tenant, ai_id_2)).fetchone() == (0,)
        assert _event_available(app_no_retain, thread, ai_id_2)[0] is False
        assert read_content(app_no_retain, thread, ai_id_2, "text")[0] == 403


def test_same_case_text_voice_ai_handoff_and_audio_message_distinction(
        conn, stores, app_database_url, admin_database_url):
    """同一案件串起 LINE、AI 回覆、語音改口、斷線接回、轉接未接、AUDIO_MESSAGE 區別、接手停舊 AI、真人回覆與交還。"""
    from contextlib import contextmanager
    from hashlib import sha256
    from connectors.messaging import (
        ChannelOptIn, SignedTextWebhookVerifier, TextChannelAdapter, WebhookAccountConfig, default_text_capabilities,
    )
    from connectors.voice_gateway.types import SessionState, TransferState, TransportKind
    from db.repository import conversation_repository
    from db.repository.full_v1 import thread_scope
    from services.application.thread_channels import SignedTextRoute
    from services.conversations import agent
    from services.conversations.delivery import DeliveryReceipt
    from services.conversations.ingress import ChannelAccount
    from services.conversations.ownership import LeaseEvent, apply_thread_event
    from services.conversations.text import TextThreadBinding
    from services.voice.gateway import VoiceRoute
    from services.voice.gateway_store import GatewayStore
    from services.voice.media import MediaPolicy
    from services.voice.service import VoiceService
    from services.voice.thread_binding import TrustedVoiceBinding
    from tests.db.full_v1_application.test_thread_http import Provider
    from tests.db.full_v1_conversations.test_text_channels_pg import SYNTHETIC_SECRET, _signed_headers
    from tests.db.full_v1_schema.test_thread import START, VERIFIED, grant, inbound, room
    from tests.db.full_v1_voice.test_travel_gateway_pg import connected, send as send_media

    actor, x, other = stores
    tenant, thread, ai_owner = x["store"], uid(), uid()
    line_text = "想訂週四雙人房"
    ai_text = "目前週四尚有雙人房，總價 1800 元。"
    voice_text = "我改口成週五出發，保留 <原單>。"
    human_text = "已依週五需求為您保留。"
    line_ref, ai_id, ai_ref, voice_ref = uid(), uid(), uid(), uid()
    corr_id, attempt_id = uid(), uid()
    handoff_attempt = ref(x, uid())
    accepted_ref, bridged_ref = ref(x, uid()), ref(x, uid())

    with conn.transaction():
        login_role, = conn.execute("SELECT session_user").fetchone()
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
                      (tenant, ai_owner, login_role))
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        line_sid, line_account, line_conv = room(conn, x, "LINE", thread, [x["case"]])
        line_link = grant(conn, x, line_sid, line_conv, uid())
        voice_session = _voice_room(conn, x, thread)
        voice_sid, voice_account, voice_conv = voice_session
        voice_link = grant(conn, x, voice_sid, voice_conv, uid())
        turn_id = uid()
        voice_repository.append_turn(conn, tenant_id=tenant, turn_id=turn_id, session_id=voice_sid,
                                     demand_revision=1, status="FINAL", transcript_ref=voice_ref)
        lease = dict(schema_version="1.1", tenant_id=tenant, thread=ref(x, thread), owner=ref(x, ai_owner),
                     owner_epoch=1, state="AI_ACTIVE", expires_at=END.isoformat(), handoff_attempt=None,
                     accepted_evidence=None, connected_evidence=None)
        thread_scope.append_lease(conn, lease, expected_epoch=0)

    adapter = TextChannelAdapter(tenant_id=tenant, account_id=line_account, environment="MOCK",
                                 channel_type="LINE", producer="signed-line",
                                 capabilities=default_text_capabilities("LINE"), external_inbox_ref="inbox-line")
    text_binding = TextThreadBinding(tenant, "MOCK", thread, line_conv, line_sid, actor, uid(), x["case"],
                                     identity_grant_id=line_link["identity_grant"]["id"])
    verifier = SignedTextWebhookVerifier({"line": WebhookAccountConfig("line", adapter, SYNTHETIC_SECRET)},
                                         resolve_binding=lambda *_: text_binding, clock=lambda: VERIFIED)
    line_route = SignedTextRoute(ChannelAccount(tenant, line_account, "MOCK", adapter.producer, actor),
                                 "LINE", verifier, lambda _: None, lambda _: None)
    grant_record = recording_consent(tenant, voice_sid, thread=thread, case=x["case"], session=voice_sid)

    class Transcript(Provider):
        def normalize_event(self, source):
            normalized = with_recording(super().normalize_event(source), grant_record, sample_audio())
            return replace(normalized, message=replace(normalized.message, text=voice_text))

    voice_event = dict(inbound(x, voice_sid, 1), event_type="TRANSCRIPT", visibility="restricted",
                       content_ref=ref(x, voice_ref), content_hash=sha256(voice_text.encode()).hexdigest(),
                       identity_grant=voice_link["identity_grant"],
                       segment=dict(schema_version="1.0", tenant_id=tenant, turn=ref(x, turn_id),
                                    sequence=1, start_ms=0, end_ms=1000, confidence=0.9, language="zh-TW"))
    voice_route = Transcript(x, actor, "VOICE", voice_session, voice_event)

    def recording_src(tx, key, tid, manifest):
        return RetainedRecording(key=key, turn_id=tid, consent=grant_record, retain_until=END,
                                 tier=VerificationTier.CONTRACT_UNIT, wav=sample_audio())

    def deliver(c, result):
        ev = dict(inbound(x, line_sid, 2), event_id=ai_id, event_type="AI_RESPONSE",
                  visibility="traveler_visible", owner_epoch=1, correlation_id=corr_id,
                  identity_grant=line_link["identity_grant"], content_ref=ref(x, ai_ref),
                  content_hash=sha256(ai_text.encode()).hexdigest(),
                  actor=dict(actor_kind="AI_AGENT", actor_id=ai_owner))
        ev.pop("source_event_id", None)
        ev.pop("producer", None)
        assert conversation_repository.append_event(c, thread_id=thread, account_id=line_account,
                                                    expected_revision=1, event=ev) == "CREATED"
        return dict(reply_event_id=ai_id, attempt_id=attempt_id, retry_key=ai_id,
                    correlation_id=corr_id, payload={"text": ai_text}, occurred_at=VERIFIED,
                    rendered_text=ai_text,
                    submit=lambda: DeliveryReceipt("DELIVERED", "line-msg", "v1", VERIFIED, VERIFIED))

    def ai_turn_route(c, ctx, tid, sid):
        b = dict(schema_version="1.1", tenant_id=tenant, environment="MOCK", thread=lease["thread"],
                 thread_revision=1, session=ref(x, line_sid), conversation=ref(x, line_conv),
                 subject=line_link["identity"]["subject"], case=line_link["case"],
                 identity_grant=line_link["identity_grant"],
                 channel_identity=line_link["identity"]["channel_identity"], link_revision=1,
                 owner=lease["owner"], owner_epoch=1, owner_revision=0, work=ref(x, x["work"]),
                 work_revision=1, case_revision=1, resource=line_link["resource"], purpose="BOOK",
                 demand_revision=1)
        return dict(read=lambda _c: agent.View(b, [], [], []), model=lambda _: dict(response=ai_text),
                    holder="worker", delivery=deliver)

    opt_in = ChannelOptIn(tenant, line_account, "MOCK", "LINE", "guest", "GRANTED", "CUSTOMER_REPLY",
                          evidence_ref_id=uid(), granted_at=START, expires_at=END.isoformat(),
                          external_inbox_ref="inbox-line")
    replies = lambda c, ctx, cause: type("R", (), dict(adapter=adapter, owner_revision=0, opt_in=opt_in,
                                                       enqueue=lambda *_: None))()
    claims = lambda *_: ("INBOX", accepted_ref, bridged_ref, lambda *_: dict(
        thread=lease["thread"], attempt=handoff_attempt, actor=ref(x, actor), expected_epoch=3,
        accepted=accepted_ref, connected=bridged_ref, outcome="CLAIMED"))
    audio_id, notice_id = uid(), uid()
    evidence = lambda tx, *_: recording_evidence(tx, type("K", (), dict(
        tenant_id=tenant, session_id=voice_sid, event_id=voice_event["event_id"]))(), notice_id, audio_id)
    merchant = login(x, actor)
    caps = merchant.capabilities | {"threads:restricted", "threads:pii", "threads:audio"}
    sessions = StaticSessionResolver({"merchant": replace(merchant, capabilities=caps),
                                      "south": replace(login(other, actor), capabilities=caps)})

    def connect():
        return db.connect(app_database_url)

    vs = VoiceService(
        transfer_destinations={"desk"},
        media_policy_lookup=lambda t, c: (
            MediaPolicy(live=True, audio_message=True) if (t, c) == (tenant, x["case"]) else None
        ),
    )
    voice_binding = TrustedVoiceBinding(tenant, thread, voice_conv, voice_account, voice_conv, x["case"], voice_sid)
    gateway_route = VoiceRoute(voice_binding, voice_sid, voice_link["identity"]["subject"]["id"],
                               voice_link["identity_grant"]["id"], 1, 1, TransportKind.WEBRTC,
                               VerificationTier.CONTRACT_UNIT)

    @contextmanager
    def gateway_tx(_route):
        with connect() as fresh, full_v1.store_transaction(fresh, tenant_id=tenant, actor_id=actor):
            yield fresh

    gateway = connected(GatewayStore(voice=vs, transaction=gateway_tx, agent_options=None, segment=None), gateway_route)

    runtime = ThreadRuntime(
        connect, lambda *_: True, "MOCK",
        channels=lambda _c, _ctx, _t, provider: line_route if provider == "line" else voice_route,
        retain_until=lambda *_: END, recording_source=recording_src, turns=ai_turn_route,
        claims=claims, replies=replies, evidence=evidence,
        voice=lambda *_: (gateway, "desk"),
    )
    app = create_application(sessions=sessions, repository=PostgresWorkbenchRepository(connect, actor_id=actor),
                             environment="MOCK", connector=OtaDelayedPublicationMock(), threads=runtime)

    def _assert_timeline_and_content(expected_raw_status, expected_conn_status):
        t_status, timeline, _ = call(app, "GET", f"/v1/threads/{thread}/timeline")
        assert t_status == 200
        v_session = next(s for s in timeline["sessions"] if s["session_id"] == voice_sid)
        assert v_session["raw_status"] == expected_raw_status
        assert v_session["connection_status"] == expected_conn_status
        assert v_session["case"]["id"] == x["case"]
        events_by_id = {e["event_id"]: e for e in timeline["events"]}
        for eid, expected_text in ((line_event_id, line_text), (ai_id, ai_text), (voice_event_id, voice_text)):
            assert events_by_id[eid]["content_available"] is True
            st_text, payload, _ = read_content(app, thread, eid, "text")
            assert st_text == 200 and json.loads(payload)["text"] == expected_text
        assert events_by_id[voice_event_id]["audio"]["playable"] is True
        assert read_content(app, thread, voice_event_id, "audio") == (200, sample_audio(), "audio/wav")

    # 1. 同案收進 LINE 文字訊息
    line_payload = json.dumps(dict(source_event_id=uid(), external_conversation_ref=line_conv,
                                   provider_session_ref=line_sid, external_actor_ref="guest",
                                   external_inbox_ref="inbox-line", occurred_at=START,
                                   text=line_text, content_ref_id=line_ref))
    st, r1, _ = call(app, "POST", f"/v1/threads/{thread}/inbound", body=dict(
        provider="line", payload=line_payload,
        signature=_signed_headers("LINE", line_payload.encode())["X-Line-Signature"]))
    assert st == 202 and r1["outcome"] == "CREATED"
    line_event_id = r1["inbox_event_id"]

    # 2. 同案由正式 AI turn（delivery）建立 AI_RESPONSE 並留存正文
    st, r2, _ = call(app, "POST", f"/v1/threads/{thread}/turn", body=dict(session_id=line_sid))
    assert st == 200 and r2["event_id"] == ai_id

    # 3. 同案語音改口 TRANSCRIPT + 受管錄音 WAV
    st, r3, _ = call(app, "POST", f"/v1/threads/{thread}/inbound", body=dict(
        provider="voice", signature="verified", payload="changed to friday"))
    assert st == 202 and r3["outcome"] == "CREATED"
    voice_event_id = voice_event["event_id"]

    # 4. 同案接收非同步音訊留言（AUDIO_MESSAGE），與即時語音通話分離
    audio_msg_event = uid()
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert vs.receive_asynchronous_media(
            conn, tenant_id=tenant, case_id=x["case"], producer_ref="line",
            source_event_id=audio_msg_event, media_kind="AUDIO_MESSAGE",
            asset_ref="quarantine://" + audio_msg_event,
        )
        assert conn.execute(
            "SELECT media_kind, status FROM asynchronous_media_intake WHERE tenant_id=%s AND source_event_id=%s",
            (tenant, audio_msg_event),
        ).fetchone() == ("AUDIO_MESSAGE", "RECEIVED")
        assert conn.execute("SELECT count(*) FROM voice_session WHERE tenant_id=%s AND case_id=%s",
                            (tenant, x["case"])).fetchone() == (1,)
        case_count_before, = conn.execute("SELECT count(*) FROM case_record WHERE tenant_id=%s", (tenant,)).fetchone()

    # 核發前三則文字與語音錄音授權
    _authorize_event(admin_database_url, tenant, thread, x["case"], line_sid, line_event_id, line_ref,
                     sha256(line_text.encode()).hexdigest(), actor, "TEXT", line_text.encode(), sequence=1)
    _authorize_event(admin_database_url, tenant, thread, x["case"], line_sid, ai_id, ai_ref,
                     sha256(ai_text.encode()).hexdigest(), actor, "TEXT", ai_text.encode(), sequence=2)
    voice_text_consent = _authorize_event(admin_database_url, tenant, thread, x["case"], voice_sid,
                                          voice_event_id, voice_ref, sha256(voice_text.encode()).hexdigest(),
                                          actor, "TEXT", voice_text.encode(), sequence=3)
    voice_audio_consent = _authorize_event(admin_database_url, tenant, thread, x["case"], voice_sid,
                                           voice_event_id, voice_ref, sha256(sample_audio()).hexdigest(),
                                           actor, "AUDIO", sample_audio(), sequence=3)

    # 4a. 同案斷線與認證接回（改口後、真人接手前），期間與接回後重讀時間線、逐字稿與錄音
    send_media(gateway, gateway_route, 1, "disconnected")
    assert gateway.boundary.get_session(**gateway_route.gateway()).state is SessionState.DISCONNECTED
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert voice_repository.get_session(conn, tenant_id=tenant, session_id=voice_sid)["status"] == "DISCONNECTED"
    _assert_timeline_and_content("DISCONNECTED", "DISCONNECTED")

    with gateway.store.control(gateway_route) as (tx, voice_svc):
        challenge_id = voice_svc.issue_resume_challenge(tx, **gateway_route.local(), proof="verified", expires_at="infinity")
    reconnected, resumed = gateway.reconnect(tenant, voice_sid, challenge_id=challenge_id, proof="verified")
    assert reconnected.state is SessionState.ACTIVE and reconnected.connection_generation == 2
    assert resumed["id"] == voice_sid and resumed["status"] == "ACTIVE"
    assert resumed["continuation"]["case_id"] == x["case"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("SELECT count(*) FROM case_record WHERE tenant_id=%s", (tenant,)).fetchone() == (case_count_before,)
        assert conn.execute("SELECT count(*) FROM voice_session WHERE tenant_id=%s AND case_id=%s",
                            (tenant, x["case"])).fetchone() == (1,)
    _assert_timeline_and_content("ACTIVE", "UNKNOWN")

    # 4b. 同案轉接未接（FAILED_NO_AGENT）：案件未移交、跟催留在原案，重讀時間線、逐字稿與錄音
    missed = gateway.request_transfer(tenant, voice_sid, "desk")
    _assert_timeline_and_content("TRANSFERRING", "TRANSFERRING")
    failed_record = gateway.transfer_result(tenant, voice_sid, missed.transfer_id, TransferState.FAILED_NO_AGENT)
    assert failed_record.state is TransferState.FAILED_NO_AGENT and failed_record.followup_preserved is True
    with gateway.store.control(gateway_route) as (tx, _):
        local_transfer_id = gateway.store.transfer_id(tx, gateway_route, missed.transfer_id)
        assert tx.execute("SELECT status, provider_result_ref FROM voice_transfer WHERE tenant_id=%s AND id=%s",
                          (tenant, local_transfer_id)).fetchone() == ("FAILED", missed.transfer_id)
        assert voice_repository.get_session(tx, tenant_id=tenant, session_id=voice_sid)["status"] == "ACTIVE"
        assert tx.execute("SELECT current_owner->>'actor_kind', owner_revision FROM case_record WHERE tenant_id=%s AND id=%s",
                          (tenant, x["case"])).fetchone() == ("AI_AGENT", 0)
        assert tx.execute(
            """SELECT w.id::text, w.case_id::text, w.work_type, w.status, e.event_type
               FROM work w JOIN work_event e ON (e.tenant_id, e.work_id) = (w.tenant_id, w.id)
               WHERE w.tenant_id=%s AND w.id=%s""",
            (tenant, local_transfer_id),
        ).fetchall() == [(local_transfer_id, x["case"], "VOICE_TRANSFER_FOLLOWUP", "RUNNING", "VoiceTransferFollowupRequested")]
        assert tx.execute("SELECT count(*) FROM case_record WHERE tenant_id=%s", (tenant,)).fetchone() == (case_count_before,)
        assert tx.execute("SELECT count(*) FROM voice_session WHERE tenant_id=%s AND case_id=%s",
                          (tenant, x["case"])).fetchone() == (1,)
    ev_st, ev_res, _ = call(app, "POST", f"/v1/threads/{thread}/transfer-evidence",
                            body=dict(case_id=x["case"], session_id=voice_sid, attempt_id=local_transfer_id))
    assert ev_st == 200 and ev_res["status"] == "FAILED" and ev_res["connected"] is False
    _assert_timeline_and_content("ACTIVE", "UNKNOWN")

    # 5. 接手前（HUMAN_QUEUED）：三則文字與錄音皆可實讀
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        req = LeaseEvent(event_id=uid(), thread=lease["thread"], expected_epoch=1, kind="REQUEST",
                         attempt=handoff_attempt)
        apply_thread_event(conn, req)
        apply_thread_event(conn, replace(req, kind="QUEUE", expected_epoch=2, event_id=uid()))
    for eid, expected_text in ((line_event_id, line_text), (ai_id, ai_text), (voice_event_id, voice_text)):
        assert _event_available(app, thread, eid)[0] is True
        st, payload, _ = read_content(app, thread, eid, "text")
        assert st == 200 and json.loads(payload)["text"] == expected_text
    assert _event_available(app, thread, voice_event_id)[1]["audio"]["playable"] is True
    assert read_content(app, thread, voice_event_id, "audio") == (200, sample_audio(), "audio/wav")

    # 6. 真人接手後停舊 AI：舊 turn 被拒，舊 AI_RESPONSE 標記 STALE 且真人仍可讀原文
    st, claim_res, _ = call(app, "POST", f"/v1/threads/{thread}/claim", body={"expected_epoch": 3},
                            headers={"HTTP_IDEMPOTENCY_KEY": uid()})
    assert st == 200 and claim_res == {"state": "HUMAN_ACTIVE", "owner_epoch": 4}
    assert call(app, "POST", f"/v1/threads/{thread}/turn", body=dict(session_id=line_sid))[0] in (403, 409)
    avail, ai_row = _event_available(app, thread, ai_id)
    assert avail is True and ai_row["owner_epoch_status"] == "STALE"
    assert json.loads(read_content(app, thread, ai_id, "text")[1])["text"] == ai_text
    assert json.loads(read_content(app, thread, voice_event_id, "text")[1])["text"] == voice_text

    # 7. 真人回覆：未授權前無可用按鈕，授權後 200
    reply_key = uid()
    st, reply_res, _ = call(app, "POST", f"/v1/threads/{thread}/reply",
                            body=dict(expected_epoch=4, causation_id=line_event_id, text=human_text),
                            headers={"HTTP_IDEMPOTENCY_KEY": reply_key})
    assert st == 200 and reply_res["event_id"] == reply_key
    assert _event_available(app, thread, reply_key)[0] is False
    assert read_content(app, thread, reply_key, "text")[0] == 403
    _authorize_event(admin_database_url, tenant, thread, x["case"], line_sid, reply_key, reply_key,
                     sha256(human_text.encode()).hexdigest(), actor, "TEXT", human_text.encode(), sequence=4)
    assert _event_available(app, thread, reply_key)[0] is True
    assert json.loads(read_content(app, thread, reply_key, "text")[1])["text"] == human_text

    # 8. 交還並獨立撤銷錄音與文字
    st, rel_res, _ = call(app, "POST", f"/v1/threads/{thread}/release", body={"expected_epoch": 4},
                          headers={"HTTP_IDEMPOTENCY_KEY": uid()})
    assert st == 200 and rel_res["state"] == "AI_RESUME_PENDING"
    _revoke_consent(admin_database_url, tenant, voice_audio_consent)
    assert _event_available(app, thread, voice_event_id)[1]["audio"] == {
        "playable": False, "audio_ref": None, "access_status": "DENIED",
    }
    assert read_content(app, thread, voice_event_id, "audio")[0] == 403
    assert read_content(app, thread, voice_event_id, "text")[0] == 200
    _revoke_consent(admin_database_url, tenant, voice_text_consent)
    assert read_content(app, thread, voice_event_id, "text")[0] == 403
    assert _event_available(app, thread, voice_event_id)[0] is False
