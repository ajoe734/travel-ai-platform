"""斷線續接只能處置原本唯一未決的轉接。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import TransferDestinationRejected, VoiceStateConflict
from services.voice.service import VoiceService


@pytest.fixture
def disconnected(conn, tenant_a, case_factory):
    voice = VoiceService(transfer_destinations={"A", "B"})
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, **case, transport="WEBRTC", provider_session_ref=str(uuid4()),
            recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)
        a = voice.request_transfer(conn, **scope, destination_ref="A")
        key = dict(tenant_id=tenant_a, transfer_id=a)
        voice.apply_transfer_result(conn, **key, status="RINGING", provider_result_ref="ring")
        voice.disconnect_session(conn, **scope)
        challenge = voice.issue_resume_challenge(
            conn, **scope, proof="otp",
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )
    return voice, case, scope, key, dict(**scope, challenge_id=challenge, proof="otp")


def snapshot(conn, case, scope):
    owner = case_repository.get_case(conn, **case)
    return (
        voice_repository.get_session(conn, **scope)["status"],
        owner["current_owner"], owner["owner_revision"],
        conn.execute("SELECT destination_ref,status,provider_result_ref FROM voice_transfer "
                     "WHERE tenant_id=%s AND session_id=%s ORDER BY destination_ref",
                     (scope["tenant_id"], scope["session_id"])).fetchall(),
        conn.execute("SELECT w.status,e.event_type FROM work w JOIN work_event e "
                     "ON (w.tenant_id,w.id)=(e.tenant_id,e.work_id) WHERE w.tenant_id=%s AND w.case_id=%s",
                     (case["tenant_id"], case["case_id"])).fetchall(),
        conn.execute("SELECT event_type FROM outbox_event WHERE tenant_id=%s AND correlation_id=%s",
                     (scope["tenant_id"], scope["session_id"])).fetchall(),
    )


@pytest.mark.parametrize("status", ["CONNECTED", "FAILED"])
def test_resume_identity(conn, tenant_a, disconnected, status):
    voice, case, scope, key, resume = disconnected
    with db.tenant_transaction(conn, tenant_a):
        resumed = voice.resume_session(conn, **resume)
        try:
            voice.request_transfer(conn, **scope, destination_ref="B")
        except TransferDestinationRejected:
            pass
        else:
            before = snapshot(conn, case, scope)
            voice.apply_transfer_result(conn, **key, status=status, provider_result_ref="late")
            pytest.fail(f"B accepted: {before} -> {snapshot(conn, case, scope)}")
        assert resumed["status"] == "TRANSFERRING"
