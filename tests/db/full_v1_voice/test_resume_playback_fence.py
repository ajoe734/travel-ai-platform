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


def playback_version(conn, key):
    return conn.execute(
        "SELECT status, xmin::text FROM voice_playback WHERE tenant_id=%s AND id=%s",
        (key["tenant_id"], key["playback_id"]),
    ).fetchone()


@pytest.mark.parametrize("initial", ["QUEUED", "PLAYING", "PLAYED"])
def test_wait_completion(conn, tenant_a, queued, initial):
    voice, _, scope, key = queued
    now = datetime.now(timezone.utc)
    service = VoiceService(clock=lambda: now)

    def emit(event, query="price"):
        return service.query_progress(conn, **scope, demand_revision=1, query_id=query, event=event)

    with db.tenant_transaction(conn, tenant_a):
        emit("STARTED")
        now += timedelta(seconds=2)
        prompt = dict(tenant_id=tenant_a, playback_id=emit("WAITING")["playback_id"])
        if initial != "QUEUED":
            voice.set_playback_status(conn, **prompt, status="PLAYING")
        if initial == "PLAYED":
            voice.set_playback_status(conn, **prompt, status="PLAYED")
        resume = disconnect(voice, conn, scope)
    with db.tenant_transaction(conn, tenant_a):
        assert voice.resume_session(conn, **resume)["status"] == "ACTIVE"
        assert state(conn, key) == "INTERRUPTED"
        before = playback_version(conn, prompt)
        assert before[0] == ("INTERRUPTED" if initial == "QUEUED" else initial)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **prompt, status="PLAYING")
        emit("COMPLETED")
        after = playback_version(conn, prompt)
        if initial == "PLAYING":
            assert after[0] == "INTERRUPTED"
        else:
            assert after == before
    with db.tenant_transaction(conn, tenant_a):
        emit("COMPLETED")
        assert emit("WAITING") is None
        assert playback_version(conn, prompt) == after
        assert conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s
               AND correlation_id=%s AND event_type='VoiceQueryCompleted'""",
            (tenant_a, scope["session_id"]),
        ).fetchone() == (1,)
        emit("STARTED", "new")
        now += timedelta(seconds=2)
        new = dict(tenant_id=tenant_a, playback_id=emit("WAITING", "new")["playback_id"])
        voice.set_playback_status(conn, **new, status="PLAYING")
        assert state(conn, new) == "PLAYING"


@pytest.mark.parametrize("transfer", [False, True])
def test_resume_scope_and_rollback(conn, tenant_a, tenant_b, queued, transfer):
    voice, case, scope, key = queued
    with db.tenant_transaction(conn, tenant_a):
        sibling = active(voice, conn, case)
        other = dict(tenant_id=tenant_a, playback_id=voice.create_playback(
            conn, **sibling, demand_revision=1,
        ))
        playing = dict(tenant_id=tenant_a, playback_id=voice.create_playback(
            conn, **scope, demand_revision=1,
        ))
        voice.set_playback_status(conn, **playing, status="PLAYING")
        if transfer:
            voice.request_transfer(conn, **scope, destination_ref="desk")
        resume = disconnect(voice, conn, scope)
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VoiceSessionNotFound):
            voice.resume_session(conn, **dict(resume, tenant_id=tenant_b))
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, tenant_id=tenant_b, playback_id=key["playback_id"],
                                      status="PLAYING")
    with db.tenant_transaction(conn, tenant_a):
        assert voice.resume_session(conn, **dict(resume, proof="wrong")) is None
        assert state(conn, key) == "QUEUED"
    with pytest.raises(RuntimeError, match="rollback probe"):
        with db.tenant_transaction(conn, tenant_a):
            voice.resume_session(conn, **resume)
            assert state(conn, key) == "INTERRUPTED"
            raise RuntimeError("rollback probe")
    with db.tenant_transaction(conn, tenant_a):
        assert voice_repository.get_session(conn, **scope)["status"] == "DISCONNECTED"
        assert state(conn, key) == "QUEUED"
        target = "TRANSFERRING" if transfer else "ACTIVE"
        assert voice.resume_session(conn, **resume)["status"] == target
    with db.tenant_transaction(conn, tenant_a):
        assert state(conn, key) == "INTERRUPTED"
        assert state(conn, other) == "QUEUED"
        assert state(conn, playing) == "PLAYING"
        voice.set_playback_status(conn, **playing, status="PLAYED")
        assert state(conn, playing) == "PLAYED"


def test_resume_blocks_delayed_start(conn, app_database_url, tenant_a, queued):
    voice, _, scope, key = queued
    with db.tenant_transaction(conn, tenant_a):
        resume = disconnect(voice, conn, scope)

    def first(worker):
        assert voice.resume_session(worker, **resume)["status"] == "ACTIVE"

    def second(worker):
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(worker, **key, status="PLAYING")

    compete(conn, app_database_url, tenant_a, first, second)
    with db.tenant_transaction(conn, tenant_a):
        assert state(conn, key) == "INTERRUPTED"
