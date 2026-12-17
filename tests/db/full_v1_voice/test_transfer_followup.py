"""以正式租戶交易驗證轉接失敗接續。"""
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository, work_repository
from services.voice.service import VoiceService


@pytest.fixture
def active(conn, tenant_a, case_factory):
    case_id = case_factory(tenant_a)
    voice = VoiceService(transfer_destinations={"desk"})
    with db.tenant_transaction(conn, tenant_a):
        case = case_repository.get_case(conn, tenant_id=tenant_a, case_id=case_id)
        session = voice.create_session(
            conn, tenant_id=tenant_a, case_id=case_id, transport="WEBRTC",
            provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)
    return voice, scope, case


def test_failed_retains_original_case(conn, tenant_a, active):
    voice, scope, case = active
    with db.tenant_transaction(conn, tenant_a):
        transfer = voice.request_transfer(conn, **scope, destination_ref="desk")
        result = voice.apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=transfer,
                                             status="FAILED", provider_result_ref="failed-1")
        assert result == {"status": "FAILED", "provider_result_ref": "failed-1"}
        assert voice_repository.get_session(conn, **scope)["status"] == "ACTIVE"
        assert case_repository.get_case(conn, tenant_id=tenant_a, case_id=case["id"]) == case
        work = work_repository.get_work(conn, tenant_id=tenant_a, work_id=transfer)
        assert work is not None
        assert work["case_id"] == case["id"]
        assert work["principal"] == case["current_owner"]
