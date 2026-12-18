"""合成 WEBRTC 通話，跨交易重建服務並控制查詢時鐘。"""
from datetime import datetime, timedelta, timezone

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.service import VoiceService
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
