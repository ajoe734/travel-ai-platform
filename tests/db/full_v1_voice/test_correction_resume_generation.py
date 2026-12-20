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


def test_delayed_correction(conn, tenant_a, calls):
    voice, first, second = calls
    with db.tenant_transaction(conn, tenant_a):
        event = dict(**first, expected_demand_revision=1)
        resume = disconnect(voice, conn, first)
    with db.tenant_transaction(conn, tenant_a):
        assert voice.resume_session(conn, **resume)["status"] == "ACTIVE"
        live = play(voice, conn, first)
        waiting = queue(voice, conn, second)
    with db.tenant_transaction(conn, tenant_a):
        try:
            voice.interrupt_for_correction(conn, **event)
        except VoiceStateConflict:
            rejected = True
        else:
            rejected = False
    with db.tenant_transaction(conn, tenant_a):
        assert (rejected, *snapshot(conn, first, live, waiting)) == (True, 1, 0, "FINAL", "PLAYING", "QUEUED")
