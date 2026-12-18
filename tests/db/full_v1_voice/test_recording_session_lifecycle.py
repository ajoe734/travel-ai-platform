"""正式語音會話終止與錄音啟動共用同一筆會話鎖。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db, voice_repository
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService


@pytest.fixture
def call(conn, tenant_a, case_factory):
    voice = VoiceService(transfer_destinations={"desk"})
    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, tenant_id=tenant_a, case_id=case_id, transport="WEBRTC",
            provider_session_ref=str(uuid4()), recording_policy={"recording": True},
            recording_notice_given=True,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        assert (session["status"], session["recording_status"]) == ("CONNECTING", "NOTICE_GIVEN")
    return voice, scope


@pytest.fixture
def active_call(conn, tenant_a, call):
    voice, scope = call
    with db.tenant_transaction(conn, tenant_a):
        assert voice.start_session(conn, **scope)["status"] == "ACTIVE"
    return call


@pytest.fixture(params=["CLOSED", "DISCONNECTED"])
def termination(request, active_call):
    voice, _ = active_call
    command = voice.close_session if request.param == "CLOSED" else voice.disconnect_session
    return command, request.param


def assert_state(conn, scope, expected, recording):
    row = voice_repository.get_session(conn, **scope)
    assert (row["status"], row["recording_status"]) == (expected, recording)


def test_no_recording_after_termination(conn, tenant_a, active_call, termination):
    voice, scope = active_call
    end, expected = termination
    with db.tenant_transaction(conn, tenant_a):
        assert end(conn, **scope)["status"] == expected
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_recording_status(conn, **scope, status="RECORDING")
        assert_state(conn, scope, expected, "NOTICE_GIVEN")


def test_waiter_rechecks_session_after_commit(conn, tenant_a, app_database_url, active_call, termination):
    voice, scope = active_call
    end, expected = termination

    def start_recording(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '10s'")
            voice.set_recording_status(other, **scope, status="RECORDING")

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            assert end(conn, **scope)["status"] == expected
            pending = pool.submit(start_recording, other)
            deadline = monotonic() + 5
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (other.info.backend_pid,),
            ).fetchone()[0]:
                assert monotonic() < deadline, "錄音啟動未等待會話交易"
                sleep(0.01)
        with pytest.raises(VoiceStateConflict):
            pending.result(timeout=10)
        with db.tenant_transaction(other, tenant_a):
            assert_state(other, scope, expected, "NOTICE_GIVEN")


@pytest.mark.parametrize("state", ["CONNECTING", "ACTIVE", "TRANSFERRING"])
def test_recording_before_termination(conn, tenant_a, call, state):
    voice, scope = call
    with db.tenant_transaction(conn, tenant_a):
        if state != "CONNECTING":
            voice.start_session(conn, **scope)
        if state == "TRANSFERRING":
            voice.request_transfer(conn, **scope, destination_ref="desk")
        voice.set_recording_status(conn, **scope, status="RECORDING")
        assert_state(conn, scope, state, "RECORDING")


def test_redaction_after_termination(conn, tenant_a, active_call, termination):
    voice, scope = active_call
    end, expected = termination
    with db.tenant_transaction(conn, tenant_a):
        voice.set_recording_status(conn, **scope, status="RECORDING")
        end(conn, **scope)
    with db.tenant_transaction(conn, tenant_a):
        voice.set_recording_status(conn, **scope, status="REDACTED")
        with pytest.raises(VoiceStateConflict):
            voice.set_recording_status(conn, **scope, status="RECORDING")
        assert_state(conn, scope, expected, "REDACTED")
