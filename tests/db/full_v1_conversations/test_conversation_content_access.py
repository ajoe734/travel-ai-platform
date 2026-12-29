"""PG16 合成內容驗收。只有政策核發、撤回及保留期限由管理連線提供。"""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256

import psycopg
import pytest

from db import migrate
from db.repository import conversation_repository as events, db, full_v1, voice_repository
from db.repository.conversation_content_repository import ContentKey, store_content
from services.conversations.content_access import play_audio, read_text
from services.conversations.timeline_projection import ViewerAccess, project_workbench_timeline
from tests.db.full_v1_acceptance.test_transcript_audio_access import _voice_room
from tests.db.full_v1_schema.test_thread import grant, inbound, ref, room, stores, uid
from tests.db.full_v1_voice.test_thread_binding import voice_upgrade_database

PURPOSE = "QUALITY_AUDIT"
AUDIO = b"synthetic voice bytes"
END = datetime(2099, 1, 1, tzinfo=timezone.utc)


def test_migration_round_trip(voice_upgrade_database):
    with psycopg.connect(voice_upgrade_database[0], autocommit=True) as admin:
        assert admin.info.server_version // 10000 == 16
        migrations = migrate.discover_migrations()
        migrate.upgrade(admin, migrations, "0016")
        assert migrate.upgrade(admin, migrations, "0017") == ["0017"]
        assert migrate.downgrade(admin, migrations, "0016") == ["0017"]
        assert admin.execute("SELECT to_regclass('conversation_content')").fetchone() == (None,)
        assert migrate.upgrade(admin, migrations, "0017") == ["0017"]


def _capture(conn, x, actor, voice, body):
    thread, subject = uid(), uid()
    sid, account, conversation = (_voice_room(conn, x, thread) if voice else
                                  room(conn, x, "WEB", thread, [x["case"]]))
    link = grant(conn, x, sid, conversation, subject)
    event = dict(inbound(x, sid, 1), identity_grant=link["identity_grant"],
                 content_hash=sha256(body.encode()).hexdigest())
    if voice:
        turn = uid()
        voice_repository.append_turn(conn, tenant_id=x["store"], turn_id=turn, session_id=sid,
                                     demand_revision=1, status="FINAL", transcript_ref="offline")
        event.update(event_type="TRANSCRIPT", visibility="restricted", segment=dict(
            schema_version="1.0", tenant_id=x["store"], turn=ref(x, turn), sequence=1,
            start_ms=0, end_ms=1200, confidence=0.95, language="zh-TW"))
    args = dict(thread_id=thread, account_id=account, expected_revision=0, event=event)
    assert events.append_event(conn, **args) == "CREATED"
    assert events.append_event(conn, **args) == "DUPLICATE"
    # 舊路徑最小重現。具備檢視權時仍只取得引用，事件永久不包含正文。
    if not voice:
        replay = events.replay(conn, thread_id=thread, case_id=x["case"], session_id=sid,
                               subject_id=subject, channel_identity_id=link["identity"]["channel_identity"]["id"],
                               resource_id=x["order"], purpose="BOOK")
        assert replay == [dict(event_id=event["event_id"], sequence=1, event_type="INBOUND_MESSAGE",
                               content_ref=event["content_ref"])]
    history = events._history(conn, x["store"], "MOCK", thread)
    viewer = ViewerAccess(tenant_id=x["store"], viewer_id=actor, can_view_transcript=True,
                          allowed_visibilities=frozenset({"traveler_visible", "restricted"}))
    projection = project_workbench_timeline(history, viewer=viewer, environment="MOCK",
                                            now="2026-12-21T00:00:00Z")
    assert projection["events"][0]["content_ref"] == event["content_ref"]
    assert body not in repr((history, projection))
    key = ContentKey(tenant_id=x["store"], thread_id=thread, session_id=sid, case_id=x["case"],
                     event_id=event["event_id"], content_ref=event["content_ref"]["id"],
                     content_hash=event["content_hash"])
    return key, link["identity"]


def _authorize(admin, key, actor, kind, payload, *, expires=END, purpose=PURPOSE):
    consent = uid()
    admin.execute("""
        INSERT INTO customer_consent
          (tenant_id,id,case_id,subject,target_type,target_id,target_revision,target_hash,
           purpose,confirmation_nonce_id,evidence_ref,issued_at,expires_at)
        VALUES (%s,%s,%s,'{"fixture":true}',%s,%s,1,%s,%s,%s,'synthetic',now()-interval '1 day',%s)
        """, (key.tenant_id, consent, key.case_id, "CONVERSATION_" + kind, key.event_id,
              sha256(payload).hexdigest(), purpose, uid(), expires))
    admin.execute("""
        INSERT INTO conversation_content_grant
          (tenant_id,event_id,kind,actor_id,consent_id,valid_from,valid_until)
        VALUES (%s,%s,%s,%s,%s,now(),%s)
        """, (key.tenant_id, key.event_id, kind, actor, consent, END))
    return consent


@pytest.mark.parametrize("voice", [False, True])
def test_managed_read(conn, stores, admin_database_url, app_database_url, voice):
    actor, x, other = stores
    body = "合成逐字稿" if voice else "合成正文"
    store = dict(tenant_id=x["store"], actor_id=actor)
    with full_v1.store_transaction(conn, **store):
        key, identity = _capture(conn, x, actor, voice, body)
        assert read_text(conn, key, purpose=PURPOSE) is None
        with pytest.raises(ValueError, match="hash"):
            store_content(conn, key, content="錯誤", retain_until=END)
        assert store_content(conn, key, content=body, retain_until=END)
        assert not store_content(conn, key, content=body, retain_until=END)
        if voice:
            assert store_content(conn, key, content=AUDIO, retain_until=END)
        assert read_text(conn, key, purpose=PURPOSE) is None
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute("DELETE FROM conversation_content_grant")
    with psycopg.connect(admin_database_url, autocommit=True) as admin, db.connect(app_database_url) as fresh:
        stranger = uid()
        admin.execute("""INSERT INTO store_membership (tenant_id,actor_id,login_role)
                         SELECT tenant_id,%s,login_role FROM store_membership
                         WHERE tenant_id=%s AND actor_id=%s""", (stranger, key.tenant_id, actor))
        _authorize(admin, key, actor, "TEXT", body.encode(),
                   expires=admin.execute("SELECT now()").fetchone()[0])
        _authorize(admin, key, actor, "TEXT", b"wrong digest")
        with full_v1.store_transaction(fresh, **store):
            assert read_text(fresh, key, purpose=PURPOSE) is None
        consent = _authorize(admin, key, actor, "TEXT", body.encode())
        with full_v1.store_transaction(fresh, tenant_id=key.tenant_id, actor_id=stranger):
            assert read_text(fresh, key, purpose=PURPOSE) is None
        with full_v1.store_transaction(fresh, **store):
            assert read_text(fresh, key, purpose=PURPOSE) == body
            assert play_audio(fresh, key, purpose=PURPOSE) is None
            assert read_text(fresh, key, purpose="MARKETING") is None
            assert not fresh.execute("SELECT payload FROM conversation_content").fetchall()
            if voice:
                audio = _authorize(admin, key, actor, "AUDIO", AUDIO)
                assert play_audio(fresh, key, purpose=PURPOSE) == AUDIO
                assert play_audio(fresh, key, purpose="OTHER") is None
            for field in vars(key):
                bad = replace(key, **{field: "0"*64 if field == "content_hash" else uid()})
                assert read_text(fresh, bad, purpose=PURPOSE) is None
                assert play_audio(fresh, bad, purpose=PURPOSE) is None
            admin.execute("INSERT INTO conversation_consent_revocation VALUES (%s,%s,now())",
                          (key.tenant_id, consent))
            assert read_text(fresh, key, purpose=PURPOSE) is None
            if voice:
                assert play_audio(fresh, key, purpose=PURPOSE) == AUDIO
                admin.execute("UPDATE conversation_content_grant SET revoked_at=now() WHERE consent_id=%s",
                              (audio,))
                assert play_audio(fresh, key, purpose=PURPOSE) is None
                _authorize(admin, key, actor, "AUDIO", AUDIO)
                assert play_audio(fresh, key, purpose=PURPOSE) == AUDIO
                voice_repository.set_recording_status(fresh, tenant_id=key.tenant_id,
                                                      session_id=key.session_id, status="REDACTED")
                assert play_audio(fresh, key, purpose=PURPOSE) is None
        _authorize(admin, key, actor, "TEXT", body.encode())
        with full_v1.store_transaction(fresh, tenant_id=other["store"], actor_id=actor):
            assert read_text(fresh, key, purpose=PURPOSE) is None
            assert play_audio(fresh, key, purpose=PURPOSE) is None
        with full_v1.store_transaction(fresh, **store):
            assert read_text(fresh, key, purpose=PURPOSE) == body
            with fresh.transaction(force_rollback=True):
                full_v1.append_identity(fresh, dict(identity, status="REVOKED", revision=2,
                                                   revocation=ref(x, uid())), case_id=key.case_id)
                assert read_text(fresh, key, purpose=PURPOSE) is None
            assert read_text(fresh, key, purpose=PURPOSE) == body
            admin.execute("UPDATE conversation_content SET retain_until=now() WHERE event_id=%s", (key.event_id,))
            assert read_text(fresh, key, purpose=PURPOSE) is None
