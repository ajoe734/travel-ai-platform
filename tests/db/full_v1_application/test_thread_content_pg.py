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
        assert read_content(*args, "audio") == (200, sample_audio(), "audio/wav")
        retentions.append(ContentRetention(tenant_id=x["store"], event_id=content.key.event_id, retention="EXPIRED"))
        assert read_content(*args, "text")[0] == read_content(*args, "text", method="HEAD")[0] == 403
        assert read_content(*args, "audio") == (200, sample_audio(), "audio/wav")
        assert read_content(*args, "audio", method="HEAD")[0] == 200
        assert read_content(*args, "audio", token="south")[0] == 403
        retentions.clear()
        content.revoke("AUDIO")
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
    from tests.db.full_v1_schema.test_thread import START, grant, inbound, room
    from tests.full_v1.application.test_http_entrypoint import call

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
                                             resolve_binding=lambda *_: binding)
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
    assert read_content(*args)[0] == read_content(*args, method="HEAD")[0] == 403
    if separate_ref:
        with psycopg.connect(admin_database_url) as admin:
            assert admin.execute("SELECT kind FROM conversation_content WHERE tenant_id=%s AND event_id=%s",
                                 (tenant, key.event_id)).fetchall() == [("AUDIO",)]
    else:
        with psycopg.connect(admin_database_url) as admin:
            consent = _authorize(admin, key, actor, "TEXT", BODY.encode(), purpose="CASE_REVIEW")
        assert read_content(*args, method="HEAD")[0] == 200
        status, payload, _ = read_content(*args)
        assert status == 200 and json.loads(payload) == {"event_id": key.event_id, "text": BODY}
        assert read_content(*args, token="south")[0] == 403
    audio_args = app, thread, key.event_id, "audio"
    assert read_content(*audio_args)[0] == read_content(*audio_args, method="HEAD")[0] == 403
    if recorded:
        with psycopg.connect(admin_database_url) as admin:
            playback_grant = _authorize(admin, key, actor, "AUDIO", sample_audio(), purpose="CASE_REVIEW")
        assert read_content(*audio_args, method="HEAD")[0] == 200
        assert read_content(*audio_args) == (200, sample_audio(), "audio/wav")
        assert read_content(*audio_args, token="south")[0] == 403
        with psycopg.connect(admin_database_url) as admin:
            admin.execute("INSERT INTO conversation_consent_revocation (tenant_id,consent_id) VALUES (%s,%s)",
                          (tenant, playback_grant))
        assert read_content(*audio_args)[0] == read_content(*audio_args, method="HEAD")[0] == 403
        assert read_content(*args)[0] == (403 if separate_ref else 200)
    if not separate_ref:
        with psycopg.connect(admin_database_url) as admin:
            admin.execute("INSERT INTO conversation_consent_revocation (tenant_id,consent_id) VALUES (%s,%s)",
                          (tenant, consent))
    assert read_content(*args)[0] == read_content(*args, method="HEAD")[0] == 403
