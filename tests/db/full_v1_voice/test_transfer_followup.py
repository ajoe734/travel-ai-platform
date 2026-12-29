"""以正式租戶交易驗證轉接失敗接續。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import Mock, call
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository, work_repository
from services.voice.service import VoiceService
from services.voice.errors import VoiceStateConflict
from services.voice.transfer_followup import ContactGrant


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
        saved = voice_repository.get_transfer_followup(conn, tenant_id=tenant_a, transfer_id=transfer)
        assert saved["reason"] == "TRANSFER_FAILED"
        assert saved["next_step"] == case["next_step"]
        assert saved["responsible"] == case["current_owner"]
        assert saved["reply_plan"] == {"mode": "IN_SESSION_ONLY"}
        assert not conn.execute("SELECT 1 FROM outbox_event WHERE tenant_id=%s", (tenant_a,)).fetchone()


def test_no_duty_has_no_provider_receipt(conn, tenant_a, active):
    _, scope, case = active
    grant = ContactGrant(**scope, case_id=case["id"], channel="MESSAGE", contact_ref="contact-1",
                         grant_ref="permission-1", expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    voice = VoiceService(transfer_destinations={"desk"}, on_duty=lambda tenant, dest: False,
                         contact_grant_lookup=lambda tenant, case_id, session: grant)
    with db.tenant_transaction(conn, tenant_a):
        transfer = voice.request_transfer(conn, **scope, destination_ref="desk")
        key = dict(tenant_id=tenant_a, transfer_id=transfer)
        saved = voice_repository.get_transfer_followup(conn, **key)
        assert saved["reason"] == "NO_ON_DUTY"
        assert saved["provider_result_ref"] is None
        assert saved["reply_plan"]["mode"] == "MESSAGE"
        assert saved["reply_plan"]["grant_ref"] == grant.grant_ref
        assert voice_repository.get_session(conn, **scope)["status"] == "ACTIVE"
        assert case_repository.get_case(conn, tenant_id=tenant_a, case_id=case["id"]) == case
        assert conn.execute("SELECT status,provider_result_ref FROM voice_transfer WHERE tenant_id=%s AND id=%s",
                            (tenant_a, transfer)).fetchone() == ("FAILED", None)
        with pytest.raises(VoiceStateConflict):
            voice.apply_transfer_result(conn, **key, status="CONNECTED")


def test_concurrent_replay_reconnect_and_tenant_isolation(conn, tenant_a, tenant_b, active, app_database_url):
    voice, scope, case = active
    with db.tenant_transaction(conn, tenant_a):
        transfer = voice.request_transfer(conn, **scope, destination_ref="desk")
    key = dict(tenant_id=tenant_a, transfer_id=transfer)
    barrier = Barrier(2)

    def fail():
        with db.connect(app_database_url) as worker, db.tenant_transaction(worker, tenant_a):
            barrier.wait(timeout=10)
            return VoiceService().apply_transfer_result(worker, **key, status="FAILED", provider_result_ref="r1")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fail) for _ in range(2)]
        assert [f.result(timeout=20) for f in futures] == [{"status": "FAILED", "provider_result_ref": "r1"}] * 2

    with db.connect(app_database_url) as fresh, db.tenant_transaction(fresh, tenant_a):
        voice.apply_transfer_result(fresh, **key, status="FAILED", provider_result_ref="r1")
        with pytest.raises(VoiceStateConflict):
            voice.apply_transfer_result(fresh, **key, status="FAILED", provider_result_ref="other")
        saved = voice_repository.get_transfer_followup(fresh, **key)
        assert saved["case_id"] == case["id"] and saved["transfer_id"] == transfer
        assert saved["session_id"] == scope["session_id"] and saved["provider_result_ref"] == "r1"
        assert saved["work_status"] == "RUNNING"
        assert fresh.execute("SELECT count(*) FROM work WHERE tenant_id=%s AND case_id=%s",
                             (tenant_a, case["id"])).fetchone() == (1,)
        assert fresh.execute("SELECT count(*) FROM work_event WHERE tenant_id=%s AND work_id=%s",
                             (tenant_a, transfer)).fetchone() == (1,)
    with db.tenant_transaction(conn, tenant_b):
        assert voice_repository.get_transfer_followup(conn, **key) is None
        assert voice_repository.get_transfer_followup(conn, tenant_id=tenant_b, transfer_id=transfer) is None
        with pytest.raises(VoiceStateConflict):
            voice.apply_transfer_result(conn, **key, status="FAILED", provider_result_ref="r1")


def test_connected_cannot_acquire_failure_work(conn, tenant_a, active):
    voice, scope, case = active
    with db.tenant_transaction(conn, tenant_a):
        key = dict(tenant_id=tenant_a, transfer_id=voice.request_transfer(conn, **scope, destination_ref="desk"))
        for status in ("RINGING", "CONNECTED", "CONNECTED"):
            voice.apply_transfer_result(conn, **key, status=status)
        with pytest.raises(VoiceStateConflict):
            voice.apply_transfer_result(conn, **key, status="FAILED", provider_result_ref="late")
        assert voice_repository.get_transfer_followup(conn, **key) is None
        assert voice_repository.get_session(conn, **scope)["status"] == "CLOSED"
        owner = case_repository.get_case(conn, tenant_id=tenant_a, case_id=case["id"])
        assert owner["owner_revision"] == case["owner_revision"] + 1
        assert owner["current_owner"]["actor_kind"] == "HUMAN_MERCHANT"


def test_failed_lookup_rolls_back_transition_and_retry_does_not_use_ringing_ref(conn, tenant_a, active):
    voice, scope, _ = active

    def unavailable(*args):
        raise LookupError("grant store unavailable")

    with db.tenant_transaction(conn, tenant_a):
        key = dict(tenant_id=tenant_a, transfer_id=voice.request_transfer(conn, **scope, destination_ref="desk"))
        voice.apply_transfer_result(conn, **key, status="RINGING", provider_result_ref="ringing-only")
        with pytest.raises(LookupError):
            VoiceService(contact_grant_lookup=unavailable).apply_transfer_result(conn, **key, status="FAILED")
        assert voice_repository.get_session(conn, **scope)["status"] == "TRANSFERRING"
        assert voice_repository.get_transfer_followup(conn, **key) is None
        assert voice.apply_transfer_result(conn, **key, status="FAILED")["provider_result_ref"] is None
        assert voice_repository.get_transfer_followup(conn, **key)["provider_result_ref"] is None


def test_pending_transfer_rechecks_contact_scope_on_resume_and_failure(conn, tenant_a, tenant_b, active):
    _, scope, case = active
    grant = ContactGrant(**scope, case_id=case["id"], channel="CALLBACK", contact_ref="contact-1",
                         grant_ref="permission-1", expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    # 斷線時可回撥，恢復時只剩別店的授權，轉接失敗時原店已改授權為訊息。
    lookup = Mock(side_effect=[grant, replace(grant, tenant_id=tenant_b),
                               replace(grant, channel="MESSAGE", grant_ref="permission-2")])
    voice = VoiceService(transfer_destinations={"desk"}, contact_grant_lookup=lookup)
    with db.tenant_transaction(conn, tenant_a):
        transfer = voice.request_transfer(conn, **scope, destination_ref="desk")
        key = dict(tenant_id=tenant_a, transfer_id=transfer)
        disconnected = voice.disconnect_session(conn, **scope)["continuation"]
        assert disconnected["reply_plan"] == dict(mode="CALLBACK", contact_ref=grant.contact_ref,
                                                   grant_ref=grant.grant_ref, expires_at=grant.expires_at.isoformat())
        challenge = voice.issue_resume_challenge(conn, **scope, proof="otp", expires_at="infinity")
        resume = dict(**scope, challenge_id=challenge, proof="otp")
    with db.tenant_transaction(conn, tenant_a):
        resumed = voice.resume_session(conn, **resume)
        assert resumed["status"] == "TRANSFERRING"
        assert resumed["continuation"] == dict(disconnected, reason="RESUMED", reply_plan={"mode": "IN_SESSION_ONLY"})
        assert voice.resume_session(conn, **resume) is None
        assert voice_repository.get_transfer_followup(conn, **key) is None
        receipt = dict(status="FAILED", provider_result_ref="failed-1")
        assert voice.apply_transfer_result(conn, **key, **receipt) == receipt
    with db.tenant_transaction(conn, tenant_a):
        assert voice.apply_transfer_result(conn, **key, **receipt) == receipt
        saved = voice_repository.get_transfer_followup(conn, **key)
        assert saved["reply_plan"] == dict(disconnected["reply_plan"], mode="MESSAGE", grant_ref="permission-2")
        assert saved["responsible"] == case["current_owner"]
        assert not conn.execute("SELECT 1 FROM outbox_event WHERE tenant_id=%s", (tenant_a,)).fetchone()
    assert lookup.call_args_list == [call(tenant_a, case["id"], scope["session_id"])] * 3
