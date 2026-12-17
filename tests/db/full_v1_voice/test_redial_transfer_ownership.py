"""真人接手後的新會話可啟用，但版本相同不代表 AI 持有案件。"""
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import TransferDestinationRejected, VoiceSessionNotFound, VoiceStateConflict
from services.voice.service import VoiceService


HUMAN = {"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk-agent"}


def active(conn, voice, case):
    session = voice.create_session(
        conn, **case, transport="WEBRTC", provider_session_ref=str(uuid4()),
        recording_policy={}, recording_notice_given=False,
    )
    scope = dict(tenant_id=case["tenant_id"], session_id=session["id"])
    voice.start_session(conn, **scope)
    return scope


@pytest.fixture
def redial(conn, tenant_a, case_factory, app_database_url):
    voice = VoiceService(transfer_destinations={"desk"})
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        original = case_repository.get_case(conn, **case)["current_owner"]
        voice.disconnect_session(conn, **active(conn, voice, case))
    with db.connect(app_database_url) as other, db.tenant_transaction(other, tenant_a):
        revision = case_repository.take_over_ownership(other, **case, new_owner=HUMAN)
    with db.tenant_transaction(conn, tenant_a):
        scope = active(conn, voice, case)
        session = voice_repository.get_session(conn, **scope)
        assert (session["status"], session["case_owner_revision"]) == ("ACTIVE", revision)
        assert case_repository.get_case(conn, **case)["owner_revision"] == revision
    return voice, case, scope, original, revision


def events(conn, scope):
    return conn.execute(
        """SELECT payload FROM outbox_event WHERE tenant_id=%s AND correlation_id=%s
           AND aggregate_type='VoiceTransfer' AND event_type='VoiceTransferConnected'""",
        (scope["tenant_id"], scope["session_id"]),
    ).fetchall()


def test_same_revision_request(conn, tenant_a, redial):
    voice, case, scope, _, revision = redial
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(TransferDestinationRejected):
            voice.request_transfer(conn, **scope, destination_ref="desk")
        assert voice_repository.get_session(conn, **scope)["status"] == "ACTIVE"
        assert not conn.execute(
            "SELECT id FROM voice_transfer WHERE tenant_id=%s AND session_id=%s",
            (tenant_a, scope["session_id"]),
        ).fetchall()
        owner = case_repository.get_case(conn, **case)
        assert (owner["current_owner"], owner["owner_revision"]) == (HUMAN, revision)
        assert events(conn, scope) == []


def test_legacy_connected(conn, tenant_a, tenant_b, redial):
    voice, case, scope, _, revision = redial
    transfer = str(uuid4())
    key = dict(tenant_id=tenant_a, transfer_id=transfer)
    receipt = dict(status="CONNECTED", provider_result_ref="answered")
    with db.tenant_transaction(conn, tenant_a):
        # 僅準備舊版已送出的請求，響鈴及接通均走正式服務。
        conn.execute(
            """INSERT INTO voice_transfer (tenant_id,id,session_id,destination_ref,status)
               VALUES (%s,%s,%s,'desk','REQUESTED')""", (tenant_a, transfer, scope["session_id"]),
        )
        conn.execute(
            "UPDATE voice_session SET status='TRANSFERRING' WHERE tenant_id=%s AND id=%s",
            (tenant_a, scope["session_id"]),
        )
        voice.apply_transfer_result(conn, **key, status="RINGING", provider_result_ref="ring")
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VoiceStateConflict):
            voice.apply_transfer_result(conn, tenant_id=tenant_b, transfer_id=transfer, **receipt)
    for _ in range(2):
        with db.tenant_transaction(conn, tenant_a):
            assert voice.apply_transfer_result(conn, **key, **receipt) == receipt
            assert voice_repository.get_session(conn, **scope)["status"] == "CLOSED"
            owner = case_repository.get_case(conn, **case)
            assert (owner["current_owner"], owner["owner_revision"]) == (HUMAN, revision)
            assert events(conn, scope) == [({
                "case_id": case["case_id"], "session_id": scope["session_id"],
                "case_owner_revision": revision, "owner_revision": revision,
                "ownership": "SKIPPED_OWNER_CHANGED",
            },)]


def test_handback_requires_fresh_session(conn, tenant_a, tenant_b, app_database_url, redial):
    voice, case, stale, original, revision = redial
    with db.connect(app_database_url) as other, db.tenant_transaction(other, tenant_a):
        assert case_repository.take_over_ownership(other, **case, new_owner=original) == revision + 1
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(TransferDestinationRejected):
            voice.request_transfer(conn, **stale, destination_ref="desk")
        fresh = active(conn, voice, case)
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VoiceSessionNotFound):
            voice.request_transfer(conn, tenant_id=tenant_b, session_id=fresh["session_id"],
                                   destination_ref="desk")
    with db.tenant_transaction(conn, tenant_a):
        transfer = voice.request_transfer(conn, **fresh, destination_ref="desk")
        key = dict(tenant_id=tenant_a, transfer_id=transfer)
        voice.apply_transfer_result(conn, **key, status="RINGING")
    receipt = dict(status="CONNECTED", provider_result_ref="answered")
    for _ in range(2):
        with db.tenant_transaction(conn, tenant_a):
            assert voice.apply_transfer_result(conn, **key, **receipt) == receipt
            owner = case_repository.get_case(conn, **case)
            assert owner["owner_revision"] == revision + 2
            assert owner["current_owner"] == {
                "actor_kind": "HUMAN_MERCHANT", "actor_id": "transfer:" + transfer,
            }
            assert events(conn, fresh) == [({
                "case_id": case["case_id"], "session_id": fresh["session_id"],
                "case_owner_revision": revision + 1, "owner_revision": revision + 1,
                "ownership": "TRANSFERRED",
            },)]
