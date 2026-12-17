"""合成通話驗證續接與延遲起播的交易邊界。"""
from datetime import datetime, timedelta, timezone

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import VoiceSessionNotFound, VoiceStateConflict
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_connected_receipt_replay import compete
from tests.db.full_v1_voice.test_playback_start_guard import active, queued, state


def disconnect(voice, conn, scope):
    voice.disconnect_session(conn, **scope)
    challenge = voice.issue_resume_challenge(
        conn, **scope, proof="otp",
        expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
    )
    return dict(**scope, challenge_id=challenge, proof="otp")


def test_delayed_start(conn, tenant_a, queued):
    voice, case, scope, key = queued
    with db.tenant_transaction(conn, tenant_a):
        before = case_repository.get_case(conn, **case)
        resume = disconnect(voice, conn, scope)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **key, status="PLAYING")
        assert state(conn, key) == "QUEUED"
        assert voice.resume_session(conn, **resume)["status"] == "ACTIVE"
    with db.tenant_transaction(conn, tenant_a):
        after = case_repository.get_case(conn, **case)
        for field in ("owner_revision", "demand_revision"):
            assert after[field] == before[field]
        try:
            voice.set_playback_status(conn, **key, status="PLAYING")
        except VoiceStateConflict:
            rejected = True
        else:
            rejected = False
    with db.tenant_transaction(conn, tenant_a):
        assert (rejected, state(conn, key)) == (True, "INTERRUPTED")
        new = dict(tenant_id=tenant_a, playback_id=voice.create_playback(
            conn, **scope, demand_revision=1,
        ))
        voice.set_playback_status(conn, **new, status="PLAYING")
        assert state(conn, new) == "PLAYING"
