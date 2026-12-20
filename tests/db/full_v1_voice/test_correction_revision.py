"""改口只可消耗事件所屬的案件需求版本一次。"""
import pytest

from db.repository import db, voice_repository
from services.voice.errors import VoiceStateConflict
from tests.db.full_v1_voice.test_case_wide_correction import calls, queue, run_contended, state


def test_replayed_correction(conn, tenant_a, calls):
    voice, first, second = calls
    with db.tenant_transaction(conn, tenant_a):
        assert voice.interrupt_for_correction(conn, **first, expected_resume_count=0, expected_demand_revision=1) == 2
    with db.tenant_transaction(conn, tenant_a):
        voice.record_turn(conn, **second, status="FINAL", expected_demand_revision=2,
                          expected_owner_revision=0)
        live = queue(voice, conn, second, 2)
        waiting = queue(voice, conn, first, 2)
        voice.set_playback_status(conn, **live, status="PLAYING")
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict, match="stale demand"):
            voice.interrupt_for_correction(conn, **first, expected_resume_count=0, expected_demand_revision=1)
    with db.tenant_transaction(conn, tenant_a):
        _, case = voice_repository.lock_session_and_case(conn, **first)
        turn = voice_repository.latest_turn(conn, **second)
        assert (case["demand_revision"], turn["status"], state(conn, live), state(conn, waiting)) == (
            2, "FINAL", "PLAYING", "QUEUED",
        )

        assert voice.interrupt_for_correction(conn, **second, expected_resume_count=0, expected_demand_revision=2) == 3
    with db.tenant_transaction(conn, tenant_a):
        assert voice_repository.latest_turn(conn, **second)["status"] == "SUPERSEDED"
        assert (state(conn, live), state(conn, waiting)) == ("INTERRUPTED", "INTERRUPTED")


@pytest.mark.parametrize("revision", [True, False, 1.0, "1", None, 0, -1, 2])
def test_invalid_or_future_revision(conn, tenant_a, calls, revision):
    voice, first, second = calls
    with db.tenant_transaction(conn, tenant_a):
        waiting = queue(voice, conn, second)
        with pytest.raises(VoiceStateConflict):
            voice.interrupt_for_correction(conn, **first, expected_resume_count=0, expected_demand_revision=revision)
        _, case = voice_repository.lock_session_and_case(conn, **first)
        assert (case["demand_revision"], state(conn, waiting)) == (1, "QUEUED")


@pytest.mark.parametrize("reverse", [False, True], ids=["first-wins", "second-wins"])
def test_concurrent_corrections(conn, tenant_a, calls, app_database_url, reverse):
    voice, first, second = calls
    winner, loser = (second, first) if reverse else (first, second)
    with db.tenant_transaction(conn, tenant_a):
        old = queue(voice, conn, loser)
        voice.record_turn(conn, **loser, status="FINAL", expected_demand_revision=1,
                          expected_owner_revision=0)

    def correct(connection):
        assert voice.interrupt_for_correction(connection, **winner, expected_resume_count=0, expected_demand_revision=1) == 2
        voice.record_turn(connection, **winner, status="FINAL", expected_demand_revision=2,
                          expected_owner_revision=0)
        live = queue(voice, connection, winner, 2)
        voice.set_playback_status(connection, **live, status="PLAYING")
        return live

    def contend(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '10s'")
            with pytest.raises(VoiceStateConflict, match="stale demand"):
                voice.interrupt_for_correction(other, **loser, expected_resume_count=0, expected_demand_revision=1)

    live = run_contended(conn, tenant_a, app_database_url, correct, contend)
    with db.tenant_transaction(conn, tenant_a):
        _, case = voice_repository.lock_session_and_case(conn, **winner)
        assert (case["demand_revision"], case["owner_revision"]) == (2, 0)
        assert (state(conn, old), state(conn, live)) == ("INTERRUPTED", "PLAYING")
        assert voice_repository.latest_turn(conn, **loser)["status"] == "SUPERSEDED"
        assert voice_repository.latest_turn(conn, **winner)["status"] == "FINAL"
