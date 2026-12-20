"""合成通話透過正式服務排隊，跨交易驗證起播及結果回報。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService


def active(voice, conn, case):
    session = voice.create_session(
        conn, **case, transport="WEBRTC", provider_session_ref=str(uuid4()),
        recording_policy={}, recording_notice_given=False,
    )
    scope = dict(tenant_id=case["tenant_id"], session_id=session["id"])
    voice.start_session(conn, **scope)
    return scope


def state(conn, key):
    return conn.execute(
        "SELECT status FROM voice_playback WHERE tenant_id=%s AND id=%s",
        (key["tenant_id"], key["playback_id"]),
    ).fetchone()[0]


@pytest.fixture
def queued(conn, tenant_a, case_factory):
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    voice = VoiceService(transfer_destinations={"desk"})
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, case)
        pid = voice.create_playback(conn, **scope, demand_revision=1)
        key = dict(tenant_id=tenant_a, playback_id=pid)
        assert state(conn, key) == "QUEUED"
    return voice, case, scope, key


def invalidate(voice, conn, case, scope, action):
    if action == "disconnect":
        assert voice.disconnect_session(conn, **scope)["status"] == "DISCONNECTED"
    elif action == "close":
        assert voice.close_session(conn, **scope)["status"] == "CLOSED"
    elif action == "transfer":
        voice.request_transfer(conn, **scope, destination_ref="desk")
        assert voice_repository.get_session(conn, **scope)["status"] == "TRANSFERRING"
    else:
        case_repository.take_over_ownership(
            conn, **case, new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk"},
        )


@pytest.mark.parametrize("action", ["disconnect", "close", "transfer", "takeover"])
def test_committed_change(conn, tenant_a, queued, action):
    voice, case, scope, key = queued
    with db.tenant_transaction(conn, tenant_a):
        invalidate(voice, conn, case, scope, action)
    with db.tenant_transaction(conn, tenant_a):
        rejected = False
        try:
            voice.set_playback_status(conn, **key, status="PLAYING")
        except VoiceStateConflict:
            rejected = True
    with db.tenant_transaction(conn, tenant_a):
        assert state(conn, key) == "QUEUED"
        assert rejected


def test_other_session_correction(conn, tenant_a, queued):
    voice, case, scope, key = queued
    with db.tenant_transaction(conn, tenant_a):
        other = active(voice, conn, case)
        assert voice.interrupt_for_correction(conn, **other, expected_resume_count=0, expected_demand_revision=1) == 2
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **key, status="PLAYING")
        current = voice.create_playback(conn, **scope, demand_revision=2)
        voice.set_playback_status(conn, tenant_id=tenant_a, playback_id=current, status="PLAYING")
        assert state(conn, key) == "INTERRUPTED"
        assert state(conn, dict(tenant_id=tenant_a, playback_id=current)) == "PLAYING"


def test_result_scope_and_terminal_states(conn, tenant_a, tenant_b, queued):
    voice, case, scope, key = queued
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, tenant_id=tenant_b, playback_id=key["playback_id"], status="PLAYING")
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(RuntimeError):
            voice_repository.set_playback_status(conn, **key, status="PLAYING")
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **key, status="PLAYED")
        voice.set_playback_status(conn, **key, status="PLAYING")
        cancelled = dict(tenant_id=tenant_a, playback_id=voice.create_playback(
            conn, **scope, demand_revision=1,
        ))
        voice.set_playback_status(conn, **cancelled, status="INTERRUPTED")
    with db.tenant_transaction(conn, tenant_a):
        invalidate(voice, conn, case, scope, "disconnect")
        invalidate(voice, conn, case, scope, "takeover")
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **key, status="INTERRUPTED")
    with db.tenant_transaction(conn, tenant_a):
        assert state(conn, key) == "PLAYING"
        voice.set_playback_status(conn, **key, status="PLAYED")
    with db.tenant_transaction(conn, tenant_a):
        for playback in (key, cancelled):
            for status in ("PLAYING", "PLAYED", "INTERRUPTED"):
                with pytest.raises(VoiceStateConflict):
                    voice.set_playback_status(conn, **playback, status=status)
        assert state(conn, key) == "PLAYED"
        assert state(conn, cancelled) == "INTERRUPTED"


@pytest.mark.parametrize("action", ["disconnect", "takeover"])
def test_contended_start(conn, tenant_a, app_database_url, queued, action):
    voice, case, scope, key = queued

    def start(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '10s'")
            with pytest.raises(VoiceStateConflict):
                voice.set_playback_status(other, **key, status="PLAYING")

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            invalidate(voice, conn, case, scope, action)
            pid = other.info.backend_pid
            pending = pool.submit(start, other)
            deadline = monotonic() + 5
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,),
            ).fetchone()[0]:
                assert not pending.done() and monotonic() < deadline, "起播未等待前筆交易"
                sleep(0.01)
            # 起播等待會話或案件時，不可先佔住播放列。
            assert conn.execute(
                "SELECT status FROM voice_playback WHERE tenant_id=%s AND id=%s FOR UPDATE NOWAIT",
                (tenant_a, key["playback_id"]),
            ).fetchone() == ("QUEUED",)
        pending.result(timeout=10)
    with db.tenant_transaction(conn, tenant_a):
        assert state(conn, key) == "QUEUED"
        if action == "disconnect":
            assert voice_repository.get_session(conn, **scope)["status"] == "DISCONNECTED"
        else:
            assert case_repository.get_case(conn, **case)["current_owner"]["actor_id"] == "desk"
