"""同一需求版本的改口事件只能在原通話代次生效。"""
import pytest

from db.repository import db, voice_repository
from services.voice.errors import VoiceStateConflict
from tests.db.full_v1_voice.test_case_wide_correction import calls, queue, run_contended, state
from tests.db.full_v1_voice.test_resume_playback_fence import disconnect


def play(voice, conn, scope):
    voice.record_turn(conn, **scope, status="FINAL", expected_demand_revision=1,
                      expected_owner_revision=0)
    live = queue(voice, conn, scope)
    voice.set_playback_status(conn, **live, status="PLAYING")
    return live


def snapshot(conn, scope, live, waiting):
    _, case = voice_repository.lock_session_and_case(conn, **scope)
    return (case["demand_revision"], case["owner_revision"],
            voice_repository.latest_turn(conn, **scope)["status"], state(conn, live), state(conn, waiting))


def capture(conn, scope):
    _, case = voice_repository.lock_session_and_case(conn, **scope)
    return dict(**scope, expected_demand_revision=case["demand_revision"],
                expected_resume_count=voice_repository.resume_count(conn, **scope))


@pytest.mark.parametrize("resumes", [1, 2])
def test_delayed_correction(conn, tenant_a, calls, resumes):
    voice, first, second = calls
    delayed = []
    for generation in range(resumes):
        with db.tenant_transaction(conn, tenant_a):
            event = capture(conn, first)
            assert event["expected_resume_count"] == generation
            delayed.append(event)
            resume = disconnect(voice, conn, first)
        with db.tenant_transaction(conn, tenant_a):
            assert voice.resume_session(conn, **resume)["status"] == "ACTIVE"
    with db.tenant_transaction(conn, tenant_a):
        current = capture(conn, first)
        assert current["expected_resume_count"] == resumes
        live = play(voice, conn, first)
        waiting = queue(voice, conn, second)
    with db.tenant_transaction(conn, tenant_a):
        for event in delayed:
            with pytest.raises(VoiceStateConflict, match="stale resume"):
                voice.interrupt_for_correction(conn, **event)
    with db.tenant_transaction(conn, tenant_a):
        assert snapshot(conn, first, live, waiting) == (1, 0, "FINAL", "PLAYING", "QUEUED")
        assert voice.interrupt_for_correction(conn, **current) == 2
        with pytest.raises(VoiceStateConflict, match="stale demand"):
            voice.interrupt_for_correction(conn, **current)
    with db.tenant_transaction(conn, tenant_a):
        assert snapshot(conn, first, live, waiting) == (2, 0, "SUPERSEDED", "INTERRUPTED", "INTERRUPTED")


@pytest.mark.parametrize("generation", [False, True, 0.0, "0", None, -1, 1])
def test_invalid_or_future_generation(conn, tenant_a, calls, generation):
    voice, first, _ = calls
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.interrupt_for_correction(conn, **first, expected_demand_revision=1,
                                           expected_resume_count=generation)
        assert capture(conn, first)["expected_demand_revision"] == 1


@pytest.mark.parametrize("resume_first", [True, False], ids=["resume-first", "correction-first"])
def test_resume_and_delayed_correction(conn, tenant_a, calls, app_database_url, resume_first):
    voice, first, second = calls
    with db.tenant_transaction(conn, tenant_a):
        event = capture(conn, first)
        resume = disconnect(voice, conn, first)
        waiting = queue(voice, conn, second)

    live = None

    def reconnect(connection):
        nonlocal live
        assert voice.resume_session(connection, **resume)["status"] == "ACTIVE"
        live = play(voice, connection, first)

    def correct(connection):
        with pytest.raises(VoiceStateConflict, match="stale resume" if resume_first else "ACTIVE"):
            voice.interrupt_for_correction(connection, **event)

    leader, follower = (reconnect, correct) if resume_first else (correct, reconnect)

    def contend(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '10s'")
            follower(other)

    run_contended(conn, tenant_a, app_database_url, leader, contend)
    with db.tenant_transaction(conn, tenant_a):
        assert capture(conn, first)["expected_resume_count"] == 1
        assert snapshot(conn, first, live, waiting) == (1, 0, "FINAL", "PLAYING", "QUEUED")
