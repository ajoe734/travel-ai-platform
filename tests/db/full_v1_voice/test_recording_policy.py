"""合成通話透過 app_role 與正式 migration 驗證錄音政策。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db, voice_repository
from services.voice.errors import VoiceSessionNotFound, VoiceStateConflict
from services.voice.service import VoiceService


@pytest.fixture
def open_call(conn, tenant_a, case_factory):
    def create(policy, notice=True):
        case_id = case_factory(tenant_a)
        voice = VoiceService()
        with db.tenant_transaction(conn, tenant_a):
            session = voice.create_session(
                conn, tenant_id=tenant_a, case_id=case_id, transport="WEBRTC",
                provider_session_ref=str(uuid4()), recording_policy=policy,
                recording_notice_given=notice,
            )
            scope = dict(tenant_id=tenant_a, session_id=session["id"])
            assert session["status"] == "CONNECTING"
            assert voice.start_session(conn, **scope)["status"] == "ACTIVE"
        return voice, scope
    return create


@pytest.mark.parametrize("policy", [{"recording": False}, {}, {"notice_version": "v1"}])
def test_notice_alone_cannot_start(conn, tenant_a, open_call, policy):
    voice, scope = open_call(policy)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_recording_status(conn, **scope, status="RECORDING")
        session = voice_repository.get_session(conn, **scope)
        assert (session["status"], session["recording_status"]) == ("ACTIVE", "NOTICE_GIVEN")
