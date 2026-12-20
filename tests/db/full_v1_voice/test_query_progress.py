"""使用正式 tenant 交易、播放列與 outbox，僅控制時間與合成來電。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from db.repository import db, voice_repository
from services.voice.errors import VoiceSessionNotFound, VoiceStateConflict
from services.voice.service import VoiceService


@pytest.fixture
def scope(conn, tenant_a, case_factory):
    case_id = case_factory(tenant_a)
    voice = VoiceService()
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, tenant_id=tenant_a, case_id=case_id, transport="WEBRTC",
            provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=True,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)
        voice.set_recording_status(conn, **scope, status="DECLINED")
    return scope


def playbacks(conn, scope):
    return conn.execute(
        """SELECT id::text, demand_revision, status FROM voice_playback
           WHERE tenant_id=%s AND session_id=%s ORDER BY id""",
        (scope["tenant_id"], scope["session_id"]),
    ).fetchall()


@pytest.mark.parametrize("audio", [True, False])
def test_declined_recording_and_completion(conn, tenant_a, tenant_b, scope, audio):
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)

    def emit(event, available=audio):
        return VoiceService(clock=lambda: now).query_progress(
            conn, **scope, query_id="price", demand_revision=1, event=event, audio_available=available,
        )

    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VoiceSessionNotFound):
            VoiceService().query_progress(conn, tenant_id=tenant_b, session_id=scope["session_id"],
                                          query_id="price", demand_revision=1, event="STARTED")
    with db.tenant_transaction(conn, tenant_a):
        assert emit("STARTED") is None
        now += timedelta(seconds=1)
        assert emit("WAITING") is None
        assert playbacks(conn, scope) == []
    with db.tenant_transaction(conn, tenant_a):
        now += timedelta(seconds=1)
        result = emit("WAITING")
        assert result["text"] == "正在查詢，請稍候。"
        assert result["speech"] == (result["text"] if audio else None)
        pid = result["playback_id"]
        assert bool(pid) == audio
        assert playbacks(conn, scope) == ([(pid, 1, "QUEUED")] if audio else [])
    with db.tenant_transaction(conn, tenant_a):
        assert emit("WAITING", True) is None
        assert emit("COMPLETED") is None
        assert emit("STARTED") is None
        now += timedelta(seconds=10)
        assert emit("WAITING", True) is None
        assert playbacks(conn, scope) == ([(pid, 1, "INTERRUPTED")] if audio else [])
        assert voice_repository.get_session(conn, **scope)["recording_status"] == "DECLINED"
        assert conn.execute(
            "SELECT transcript_ref FROM voice_turn WHERE tenant_id=%s AND session_id=%s",
            (tenant_a, scope["session_id"]),
        ).fetchall() == []


def test_correction_and_out_of_order_completion(conn, tenant_a, scope):
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    voice = VoiceService(clock=lambda: now)

    def emit(event, revision, query="price"):
        return voice.query_progress(conn, **scope, query_id=query, demand_revision=revision, event=event)

    with db.tenant_transaction(conn, tenant_a):
        emit("STARTED", 1)
        emit("STARTED", 1, "late")
        now += timedelta(seconds=3)
        old = emit("WAITING", 1)["playback_id"]
        voice.set_playback_status(conn, tenant_id=tenant_a, playback_id=old, status="PLAYING")
        assert voice.interrupt_for_correction(conn, **scope, expected_resume_count=0, expected_demand_revision=1) == 2
        assert emit("WAITING", 1, "late") is None
        with pytest.raises(VoiceStateConflict):
            voice.create_playback(conn, **scope, demand_revision=1)
        emit("STARTED", 2)
        emit("COMPLETED", 1)
        emit("COMPLETED", 2, "early")
        emit("STARTED", 2, "early")
        emit("STARTED", 2, "quick")
        emit("COMPLETED", 2, "quick")
        now += timedelta(seconds=3)
        assert emit("WAITING", 2, "early") is None
        assert emit("WAITING", 2, "quick") is None
        new = emit("WAITING", 2)["playback_id"]
        assert emit("WAITING", 1) is None
        assert playbacks(conn, scope) == sorted([(old, 1, "INTERRUPTED"), (new, 2, "QUEUED")])
