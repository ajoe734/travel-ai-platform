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
        try:
            voice.set_recording_status(conn, **scope, status="RECORDING")
        except VoiceStateConflict:
            pass
        else:
            pytest.fail(f"unexpected success: {voice_repository.get_session(conn, **scope)['recording_status']}")
        assert_state(conn, scope, expected, "NOTICE_GIVEN")
