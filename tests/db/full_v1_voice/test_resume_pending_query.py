"""合成 WEBRTC 通話，跨交易重建服務並控制查詢時鐘。"""
from datetime import datetime, timedelta, timezone

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_connected_receipt_replay import compete
from tests.db.full_v1_voice.test_playback_start_guard import active
from tests.db.full_v1_voice.test_query_progress import playbacks
from tests.db.full_v1_voice.test_resume_playback_fence import disconnect


def events(conn, scope):
    return conn.execute(
        """SELECT sequence, event_type FROM outbox_event
           WHERE tenant_id=%s AND correlation_id=%s AND aggregate_type='VoiceQuery'
           ORDER BY aggregate_id, sequence""", (scope["tenant_id"], scope["session_id"]),
    ).fetchall()


@pytest.mark.parametrize("audio", [True, False])
def test_first_wait_after_resume(conn, tenant_a, case_factory, audio):
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    voice = VoiceService()

    def emit(event, query="price", available=audio):
        return VoiceService(clock=lambda: now).query_progress(
            conn, **scope, demand_revision=1, query_id=query, event=event, audio_available=available,
        )

    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, case)
        assert emit("STARTED") is None
        resume = disconnect(voice, conn, scope)
    with db.tenant_transaction(conn, tenant_a):
        assert voice.resume_session(conn, **resume)["status"] == "ACTIVE"
        assert case_repository.get_case(conn, **case)["demand_revision"] == 1
    with db.tenant_transaction(conn, tenant_a):
        now += timedelta(seconds=2)
        result = emit("WAITING")
        assert (result, playbacks(conn, scope), events(conn, scope)) == (
            None, [], [(1, "VoiceQueryStarted")],
        )
        assert emit("STARTED") is None
        now += timedelta(seconds=2)
        assert emit("WAITING", available=True) is None
        assert emit("COMPLETED") is None
        assert emit("COMPLETED") is None
        assert events(conn, scope) == [(1, "VoiceQueryStarted"), (2, "VoiceQueryCompleted")]
        assert emit("COMPLETED", "early") is None
        assert emit("STARTED", "early") is None
        assert emit("STARTED", "new") is None
    with db.tenant_transaction(conn, tenant_a):
        now += timedelta(seconds=2)
        assert emit("WAITING", "early") is None
        prompt = emit("WAITING", "new")
        assert prompt["text"] == "正在查詢，請稍候。"
        assert prompt["speech"] == (prompt["text"] if audio else None)
        assert bool(prompt["playback_id"]) == audio
        assert emit("WAITING", "new", True) is None
        assert playbacks(conn, scope) == ([(prompt["playback_id"], 1, "QUEUED")] if audio else [])
        assert events(conn, scope).count((2, "VoiceQueryWaiting")) == 1


def test_failed_and_rolled_back_resume(conn, tenant_a, case_factory):
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    now = datetime.now(timezone.utc)
    voice = VoiceService(clock=lambda: now)
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, case)
        sibling = active(voice, conn, case)
        for session in (scope, sibling):
            voice.query_progress(conn, **session, demand_revision=1, query_id="price", event="STARTED")
        resume = disconnect(voice, conn, scope)
    with db.tenant_transaction(conn, tenant_a):
        assert voice.resume_session(conn, **dict(resume, proof="wrong")) is None
        assert voice_repository.resume_count(conn, **scope) == 0
    with pytest.raises(RuntimeError, match="rollback probe"):
        with db.tenant_transaction(conn, tenant_a):
            assert voice.resume_session(conn, **resume)["status"] == "ACTIVE"
            assert voice_repository.resume_count(conn, **scope) == 1
            raise RuntimeError("rollback probe")
    with db.tenant_transaction(conn, tenant_a):
        assert voice_repository.resume_count(conn, **scope) == 0
        assert events(conn, scope) == [(1, "VoiceQueryStarted")]
        assert voice.resume_session(conn, **resume)["status"] == "ACTIVE"
        now += timedelta(seconds=2)
        assert voice.query_progress(
            conn, **sibling, demand_revision=1, query_id="price", event="WAITING",
        )["playback_id"]


def test_wait_blocked_by_resume(conn, tenant_a, case_factory, app_database_url):
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    now = datetime.now(timezone.utc)
    voice = VoiceService(clock=lambda: now)
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, case)
        query = dict(**scope, demand_revision=1, query_id="price")
        voice.query_progress(conn, **query, event="STARTED")
        now += timedelta(seconds=2)
        resume = disconnect(voice, conn, scope)

    def first(worker):
        assert voice.resume_session(worker, **resume)["status"] == "ACTIVE"

    def second(worker):
        return voice.query_progress(worker, **query, event="WAITING")

    assert compete(conn, app_database_url, tenant_a, first, second) is None
    with db.tenant_transaction(conn, tenant_a):
        assert playbacks(conn, scope) == []
        assert events(conn, scope) == [(1, "VoiceQueryStarted")]
