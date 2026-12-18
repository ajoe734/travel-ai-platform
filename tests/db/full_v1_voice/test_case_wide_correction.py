"""同案不同通話共用需求版本與案件鎖。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db, voice_repository
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService


def active(voice, conn, tenant_id, case_id):
    session = voice.create_session(
        conn, tenant_id=tenant_id, case_id=case_id, transport="WEBRTC",
        provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=False,
    )
    scope = dict(tenant_id=tenant_id, session_id=session["id"])
    assert voice.start_session(conn, **scope)["status"] == "ACTIVE"
    return scope


def queue(voice, conn, scope, revision=1):
    pid = voice.create_playback(conn, **scope, demand_revision=revision)
    return dict(tenant_id=scope["tenant_id"], playback_id=pid)


def state(conn, key):
    return conn.execute(
        "SELECT status FROM voice_playback WHERE tenant_id=%s AND id=%s",
        (key["tenant_id"], key["playback_id"]),
    ).fetchone()[0]


@pytest.fixture
def calls(conn, tenant_a, case_factory):
    voice = VoiceService()
    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        first = active(voice, conn, tenant_a, case_id)
        second = active(voice, conn, tenant_a, case_id)
        assert first != second
    return voice, first, second


def test_case_correction(conn, tenant_a, tenant_b, calls, case_factory):
    voice, first, second = calls
    controls = []
    for tenant in (tenant_a, tenant_b):
        case_id = case_factory(tenant)
        with db.tenant_transaction(conn, tenant):
            scope = active(voice, conn, tenant, case_id)
            control = queue(voice, conn, scope)
            voice.set_playback_status(conn, **control, status="PLAYING")
            controls.append((control, queue(voice, conn, scope)))

    with db.tenant_transaction(conn, tenant_a):
        voice.record_turn(conn, **second, status="FINAL", expected_demand_revision=1,
                          expected_owner_revision=voice_repository.get_session(conn, **second)["case_owner_revision"])
        playing, queued, played = [queue(voice, conn, second) for _ in range(3)]
        for key in (playing, played):
            voice.set_playback_status(conn, **key, status="PLAYING")
        voice.set_playback_status(conn, **played, status="PLAYED")
        assert [state(conn, k) for k in (playing, queued, played)] == ["PLAYING", "QUEUED", "PLAYED"]

    with db.tenant_transaction(conn, tenant_a):
        assert voice.interrupt_for_correction(conn, **first) == 2
    with db.tenant_transaction(conn, tenant_a):
        assert [state(conn, k) for k in (playing, queued, played)] == ["INTERRUPTED", "INTERRUPTED", "PLAYED"]
        assert voice_repository.latest_turn(conn, **second)["status"] == "SUPERSEDED"
        for key, status in ((playing, "PLAYED"), (queued, "PLAYING")):
            with pytest.raises(VoiceStateConflict):
                voice.set_playback_status(conn, **key, status=status)
            assert state(conn, key) == "INTERRUPTED"
        current = queue(voice, conn, second, 2)
        voice.set_playback_status(conn, **current, status="PLAYING")
        assert state(conn, current) == "PLAYING"
    for live, waiting in controls:
        with db.tenant_transaction(conn, live["tenant_id"]):
            assert (state(conn, live), state(conn, waiting)) == ("PLAYING", "QUEUED")


@pytest.mark.parametrize("start_first", [True, False], ids=["start-first", "correction-first"])
def test_contended_correction(conn, tenant_a, calls, app_database_url, start_first):
    voice, first, second = calls
    with db.tenant_transaction(conn, tenant_a):
        key = queue(voice, conn, second)

    def start(connection):
        voice.set_playback_status(connection, **key, status="PLAYING")

    def correct(connection):
        assert voice.interrupt_for_correction(connection, **first) == 2

    def contender(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '10s'")
            if start_first:
                correct(other)
            else:
                with pytest.raises(VoiceStateConflict):
                    start(other)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            (start if start_first else correct)(conn)
            pid = other.info.backend_pid
            pending = pool.submit(contender, other)
            deadline = monotonic() + 5
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,),
            ).fetchone()[0]:
                assert not pending.done() and monotonic() < deadline, "未觀察到交易等待"
                sleep(0.01)
        pending.result(timeout=12)
    with db.tenant_transaction(conn, tenant_a):
        assert state(conn, key) == "INTERRUPTED"


def test_replayed_correction(conn, tenant_a, calls):
    voice, first, second = calls
    with db.tenant_transaction(conn, tenant_a):
        assert voice.interrupt_for_correction(conn, **first) == 2
    with db.tenant_transaction(conn, tenant_a):
        voice.record_turn(conn, **second, status="FINAL", expected_demand_revision=2,
                          expected_owner_revision=0)
        live = queue(voice, conn, second, 2)
        waiting = queue(voice, conn, first, 2)
        voice.set_playback_status(conn, **live, status="PLAYING")
    with db.tenant_transaction(conn, tenant_a):
        voice.interrupt_for_correction(conn, **first)
    with db.tenant_transaction(conn, tenant_a):
        _, case = voice_repository.lock_session_and_case(conn, **first)
        turn = voice_repository.latest_turn(conn, **second)
        assert (case["demand_revision"], turn["status"], state(conn, live), state(conn, waiting)) == (
            2, "FINAL", "PLAYING", "QUEUED",
        )
