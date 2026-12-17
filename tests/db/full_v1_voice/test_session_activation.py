"""透過正式服務與 app_role 驗證會話啟動邊界。"""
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
            provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        assert session["status"] == "CONNECTING"
        assert voice.start_session(conn, **scope)["status"] == "ACTIVE"
    return voice, scope


@pytest.mark.parametrize("state", ["DISCONNECTED", "TRANSFERRING", "ACTIVE", "CLOSED"])
def test_start_only_connecting(conn, tenant_a, call, state):
    voice, scope = call
    with db.tenant_transaction(conn, tenant_a):
        if state == "DISCONNECTED":
            voice.disconnect_session(conn, **scope)
        elif state == "TRANSFERRING":
            voice.request_transfer(conn, **scope, destination_ref="desk")
        elif state == "CLOSED":
            voice.close_session(conn, **scope)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            result = voice.start_session(conn, **scope)
            pytest.fail(f"unexpected {state} -> {result['status']}")
        assert voice_repository.get_session(conn, **scope)["status"] == state
