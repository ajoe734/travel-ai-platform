"""通話先關閉後，供應商才回報轉接結果。只補記失敗，不恢復通話，也不移交案件。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from db.repository import db, voice_repository
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_connected_receipt_replay import apply, compete
from tests.db.full_v1_voice.test_transfer_resume_identity import snapshot

LATE = dict(status="FAILED", provider_result_ref="late")
FOLLOWUP = [("RUNNING", "VoiceTransferFollowupRequested")]


@pytest.fixture(params=["REQUESTED", "RINGING"])
def pending(conn, tenant_a, case_factory, request):
    """轉接未決且通話仍在轉接中。"""
    voice = VoiceService(transfer_destinations={"desk"})
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, **case, transport="WEBRTC", provider_session_ref=str(uuid4()),
            recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)
        key = dict(tenant_id=tenant_a, transfer_id=voice.request_transfer(conn, **scope, destination_ref="desk"))
        if request.param == "RINGING":
            voice.apply_transfer_result(conn, **key, status="RINGING", provider_result_ref="ring")
    return voice, case, scope, key


@pytest.fixture
def closed(conn, tenant_a, pending):
    voice, case, scope, key = pending
    with db.tenant_transaction(conn, tenant_a):
        assert voice.close_session(conn, **scope)["status"] == "CLOSED"
    return pending


def assert_failed_once(conn, before, case, scope, key):
    """before 取自關閉後、失敗入帳前。通話、負責人與 owner_revision 都不得改變。"""
    assert snapshot(conn, case, scope) == ("CLOSED", *before[1:3], [("desk", "FAILED", "late")], FOLLOWUP, [])
    saved = voice_repository.get_transfer_followup(conn, **key)
    assert (saved["reason"], saved["provider_result_ref"]) == ("TRANSFER_FAILED", "late")
    assert (saved["responsible"], saved["owner_revision"]) == before[1:3]
    assert saved["reply_plan"] == {"mode": "IN_SESSION_ONLY"}
    assert conn.execute("SELECT work_type FROM work WHERE tenant_id=%s AND case_id=%s",
                        (case["tenant_id"], case["case_id"])).fetchall() == [("VOICE_TRANSFER_FOLLOWUP",)]


def test_late_failure_is_recorded_once(conn, tenant_a, closed):
    voice, case, scope, key = closed
    with db.tenant_transaction(conn, tenant_a):
        before = snapshot(conn, case, scope)
        assert (before[0], before[4:]) == ("CLOSED", ([], []))
        assert voice.apply_transfer_result(conn, **key, **LATE) == LATE
        assert_failed_once(conn, before, case, scope, key)
    with db.tenant_transaction(conn, tenant_a):
        assert voice.apply_transfer_result(conn, **key, **LATE) == LATE
        for status, ref in (("FAILED", "other"), ("FAILED", None), ("RINGING", "late"), ("CONNECTED", "late")):
            with pytest.raises(VoiceStateConflict):
                voice.apply_transfer_result(conn, **key, status=status, provider_result_ref=ref)
        assert_failed_once(conn, before, case, scope, key)


@pytest.mark.parametrize("status", ["RINGING", "CONNECTED"])
def test_other_late_results_stay_rejected(conn, tenant_a, closed, status):
    voice, case, scope, key = closed
    with db.tenant_transaction(conn, tenant_a):
        before = snapshot(conn, case, scope)
        with pytest.raises(VoiceStateConflict, match="invalid transfer/session transition"):
            voice.apply_transfer_result(conn, **key, status=status, provider_result_ref="late")
        assert snapshot(conn, case, scope) == before


def test_followup_error_rolls_back_late_failure(conn, tenant_a, closed):
    """失敗狀態與跟催同一交易。跟催未建立時，轉接維持未決並可重試。"""
    voice, case, scope, key = closed

    def unavailable(*_):
        raise LookupError("grant store unavailable")

    with db.tenant_transaction(conn, tenant_a):
        before = snapshot(conn, case, scope)
        with pytest.raises(LookupError):
            VoiceService(contact_grant_lookup=unavailable).apply_transfer_result(conn, **key, **LATE)
        assert snapshot(conn, case, scope) == before
        voice.apply_transfer_result(conn, **key, **LATE)
        assert_failed_once(conn, before, case, scope, key)


def test_disconnected_still_rejects_until_resumed_or_closed(conn, tenant_a, pending):
    voice, case, scope, key = pending
    with db.tenant_transaction(conn, tenant_a):
        voice.disconnect_session(conn, **scope)
        before = snapshot(conn, case, scope)
        for _ in range(2):
            with pytest.raises(VoiceStateConflict, match="invalid transfer/session transition"):
                voice.apply_transfer_result(conn, **key, **LATE)
        assert snapshot(conn, case, scope) == before
        challenge = voice.issue_resume_challenge(
            conn, **scope, proof="otp",
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )
        resumed = voice.resume_session(conn, **scope, challenge_id=challenge, proof="otp")
        assert resumed["status"] == "TRANSFERRING"
        voice.disconnect_session(conn, **scope)
        voice.close_session(conn, **scope)
        before = snapshot(conn, case, scope)
        voice.apply_transfer_result(conn, **key, **LATE)
        state = snapshot(conn, case, scope)
        assert state[:4] == ("CLOSED", *before[1:3], [("desk", "FAILED", "late")])
        assert state[4].count(FOLLOWUP[0]) == 1


def test_multiple_pending_and_other_tenant_stay_rejected(conn, tenant_a, tenant_b, closed):
    voice, case, scope, key = closed
    with db.tenant_transaction(conn, tenant_b):
        for tenant in (tenant_a, tenant_b):
            with pytest.raises(VoiceStateConflict, match="voice transfer not found"):
                voice.apply_transfer_result(conn, tenant_id=tenant, transfer_id=key["transfer_id"], **LATE)
    with db.tenant_transaction(conn, tenant_a):
        # 正式入口不會建立第二筆未決轉接，此處模擬歷史資料。
        conn.execute("""INSERT INTO voice_transfer (tenant_id,id,session_id,destination_ref,status)
                        VALUES (%s,%s,%s,'legacy','REQUESTED')""", (tenant_a, uuid4(), scope["session_id"]))
        before = snapshot(conn, case, scope)
        assert (before[0], len(before[3])) == ("CLOSED", 2)
        with pytest.raises(VoiceStateConflict, match="multiple unresolved"):
            voice.apply_transfer_result(conn, **key, **LATE)
        assert snapshot(conn, case, scope) == before


@pytest.mark.parametrize("close_first", [True, False])
def test_close_races_failure(conn, tenant_a, app_database_url, pending, close_first):
    voice, case, scope, key = pending
    with db.tenant_transaction(conn, tenant_a):
        before = snapshot(conn, case, scope)

    def close(worker):
        assert voice.close_session(worker, **scope)["status"] == "CLOSED"

    def fail(worker):
        assert apply(worker, key, "late", "FAILED") == LATE

    compete(conn, app_database_url, tenant_a, *((close, fail) if close_first else (fail, close)))
    with db.tenant_transaction(conn, tenant_a):
        fail(conn)
        assert_failed_once(conn, before, case, scope, key)
