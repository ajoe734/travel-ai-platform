"""正式轉接回執、案件權屬與接通事件的交易邊界。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService


@pytest.fixture
def ringing(conn, tenant_a, case_factory):
    case_key = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    voice = VoiceService(transfer_destinations={"desk"})
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, **case_key, transport="WEBRTC", provider_session_ref=str(uuid4()),
            recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)
        transfer = voice.request_transfer(conn, **scope, destination_ref="desk")
        key = dict(tenant_id=tenant_a, transfer_id=transfer)
        voice.apply_transfer_result(conn, **key, status="RINGING", provider_result_ref="ring")
    return key, scope, case_key, session["case_owner_revision"]


def apply(conn, key, ref, status="CONNECTED"):
    return VoiceService().apply_transfer_result(
        conn, **key, status=status, provider_result_ref=ref,
    )


def test_conflicting_connected_receipt(conn, tenant_a, ringing):
    key, scope, case_key, revision = ringing
    with db.tenant_transaction(conn, tenant_a):
        assert apply(conn, key, "A") == dict(status="CONNECTED", provider_result_ref="A")
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict, match="conflicting transfer connection receipt"):
            apply(conn, key, "B")
