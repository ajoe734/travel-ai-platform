"""斷線續接只能處置原本唯一未決的轉接。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import TransferDestinationRejected, VoiceStateConflict
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_connected_receipt_replay import compete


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
        assert resumed["status"] == "TRANSFERRING"
        before = snapshot(conn, case, scope)
        assert before[3:] == ([("A", "RINGING", "ring")], [], [])
        with pytest.raises(TransferDestinationRejected):
            voice.request_transfer(conn, **scope, destination_ref="B")
        assert snapshot(conn, case, scope) == before
        receipt = dict(status=status, provider_result_ref="late")
        assert voice.apply_transfer_result(conn, **key, **receipt) == receipt
        if status == "FAILED":
            assert snapshot(conn, case, scope) == (
                "ACTIVE", *before[1:3], [("A", "FAILED", "late")],
                [("RUNNING", "VoiceTransferFollowupRequested")], [],
            )
            b = voice.request_transfer(conn, **scope, destination_ref="B")
            voice.apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=b, status="RINGING")
        else:
            assert snapshot(conn, case, scope) == (
                "CLOSED", {"actor_kind": "HUMAN_MERCHANT", "actor_id": "transfer:" + key["transfer_id"]},
                before[2] + 1, [("A", "CONNECTED", "late")], [], [("VoiceTransferConnected",)],
            )
        stable = snapshot(conn, case, scope)
        assert voice.apply_transfer_result(conn, **key, **receipt) == receipt
        with pytest.raises(VoiceStateConflict):
            voice.apply_transfer_result(conn, **key, status=status, provider_result_ref="different")
        opposite = "FAILED" if status == "CONNECTED" else "CONNECTED"
        with pytest.raises(VoiceStateConflict):
            voice.apply_transfer_result(conn, **key, status=opposite, provider_result_ref="late")
        assert snapshot(conn, case, scope) == stable
        if status == "FAILED":
            voice.apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=b, status="CONNECTED")
            assert snapshot(conn, case, scope)[1]["actor_id"] == "transfer:" + b


@pytest.mark.parametrize("status", ["CONNECTED", "FAILED"])
def test_legacy_overlap(conn, tenant_a, disconnected, status):
    voice, case, scope, key, resume = disconnected
    with db.tenant_transaction(conn, tenant_a):
        # 舊版續接後的 ACTIVE 仍有 A，另模擬已寫入 B 的歷史資料。
        conn.execute("UPDATE voice_session SET status='ACTIVE' WHERE tenant_id=%s AND id=%s",
                     (tenant_a, scope["session_id"]))
        with pytest.raises(TransferDestinationRejected, match="unresolved"):
            voice.request_transfer(conn, **scope, destination_ref="B")
        conn.execute("""INSERT INTO voice_transfer (tenant_id,id,session_id,destination_ref,status)
                        VALUES (%s,%s,%s,'B','REQUESTED')""", (tenant_a, uuid4(), scope["session_id"]))
        conn.execute("UPDATE voice_session SET status='TRANSFERRING' WHERE tenant_id=%s AND id=%s",
                     (tenant_a, scope["session_id"]))
        before = snapshot(conn, case, scope)
        with pytest.raises(VoiceStateConflict, match="multiple unresolved"):
            voice.apply_transfer_result(conn, **key, status=status, provider_result_ref="late")
        assert snapshot(conn, case, scope) == before
        voice.disconnect_session(conn, **scope)
        with pytest.raises(VoiceStateConflict, match="multiple unresolved"):
            voice.resume_session(conn, **resume)
        assert conn.execute("SELECT consumed_at FROM voice_resume_challenge WHERE tenant_id=%s AND id=%s",
                            (tenant_a, resume["challenge_id"])).fetchone() == (None,)


@pytest.mark.parametrize("status", ["CONNECTED", "FAILED"])
def test_resume_races_receipt(conn, tenant_a, app_database_url, disconnected, status):
    voice, case, scope, key, resume = disconnected

    def first(worker):
        assert voice.resume_session(worker, **resume)["status"] == "TRANSFERRING"

    def second(worker):
        return voice.apply_transfer_result(worker, **key, status=status, provider_result_ref="late")

    assert compete(conn, app_database_url, tenant_a, first, second)["status"] == status
    with db.tenant_transaction(conn, tenant_a):
        assert snapshot(conn, case, scope)[0] == ("ACTIVE" if status == "FAILED" else "CLOSED")


def test_tenant_and_no_duty(conn, tenant_a, tenant_b, disconnected):
    voice, case, scope, key, resume = disconnected
    with db.tenant_transaction(conn, tenant_b):
        for tenant in (tenant_a, tenant_b):
            with pytest.raises(VoiceStateConflict, match="not found"):
                voice.apply_transfer_result(conn, tenant_id=tenant, transfer_id=key["transfer_id"], status="FAILED")
    off = VoiceService(transfer_destinations={"B"}, on_duty=lambda *_: False)
    with db.tenant_transaction(conn, tenant_a):
        voice.resume_session(conn, **resume)
        with pytest.raises(TransferDestinationRejected):
            off.request_transfer(conn, **scope, destination_ref="B")
        assert snapshot(conn, case, scope)[3:] == ([("A", "RINGING", "ring")], [], [])
        voice.apply_transfer_result(conn, **key, status="FAILED", provider_result_ref="verified")
        b = off.request_transfer(conn, **scope, destination_ref="B")
        followup = voice_repository.get_transfer_followup(conn, tenant_id=tenant_a, transfer_id=b)
        assert followup["reason"] == "NO_ON_DUTY"
        assert snapshot(conn, case, scope)[0] == "ACTIVE"


@pytest.mark.parametrize("failure_first", [True, False])
def test_failure_races_new_request(conn, tenant_a, app_database_url, disconnected, failure_first):
    voice, case, scope, key, resume = disconnected
    with db.tenant_transaction(conn, tenant_a):
        voice.resume_session(conn, **resume)

    def fail(worker):
        voice.apply_transfer_result(worker, **key, status="FAILED", provider_result_ref="verified")

    def request(worker):
        return voice.request_transfer(worker, **scope, destination_ref="B")

    def reject(worker):
        # 先取得會話鎖，讓回執持有 A 的鎖並等待會話。
        voice_repository.lock_session_and_case(worker, **scope)
        with pytest.raises(TransferDestinationRejected):
            request(worker)

    if failure_first:
        compete(conn, app_database_url, tenant_a, fail, request)
    else:
        compete(conn, app_database_url, tenant_a, reject, fail)
    with db.tenant_transaction(conn, tenant_a):
        state = snapshot(conn, case, scope)
        assert state[0] == ("TRANSFERRING" if failure_first else "ACTIVE")
        assert state[3] == [("A", "FAILED", "verified")] + ([("B", "REQUESTED", None)] if failure_first else [])
        assert state[4:] == ([("RUNNING", "VoiceTransferFollowupRequested")], [])


def test_requested_resume(conn, tenant_a, disconnected):
    voice, case, scope, key, resume = disconnected
    with db.tenant_transaction(conn, tenant_a):
        voice.resume_session(conn, **resume)
        voice.apply_transfer_result(conn, **key, status="FAILED")
        b = voice.request_transfer(conn, **scope, destination_ref="B")
        voice.disconnect_session(conn, **scope)
        challenge = voice.issue_resume_challenge(
            conn, **scope, proof="second",
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )
        assert voice.resume_session(conn, **resume) is None
        assert voice.resume_session(conn, **scope, challenge_id=challenge, proof="second")["status"] == "TRANSFERRING"
        voice.apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=b, status="RINGING")
        assert snapshot(conn, case, scope)[3] == [("A", "FAILED", None), ("B", "RINGING", None)]
