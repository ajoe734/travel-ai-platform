"""用兩條 PostgreSQL 連線固定人工接手與接通的提交順序。"""
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import TransferDestinationRejected, VoiceStateConflict
from services.voice.service import VoiceService


HUMAN = {"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk-agent"}


@pytest.fixture
def call(conn, tenant_a, case_factory):
    case_key = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    voice = VoiceService(transfer_destinations={"desk"})
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, **case_key, transport="WEBRTC", provider_session_ref=str(uuid4()),
            recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)
    return voice, scope, case_key, session["case_owner_revision"]


def take_over(url, case_key):
    with db.connect(url) as other, db.tenant_transaction(other, case_key["tenant_id"]):
        return case_repository.take_over_ownership(other, **case_key, new_owner=HUMAN)


def test_stale_request(conn, tenant_a, app_database_url, call):
    voice, scope, case_key, revision = call
    assert take_over(app_database_url, case_key) == revision + 1
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(TransferDestinationRejected):
            voice.request_transfer(conn, **scope, destination_ref="desk")
        case = case_repository.get_case(conn, **case_key)
        assert (case["current_owner"], case["owner_revision"]) == (HUMAN, revision + 1)
        assert voice_repository.get_session(conn, **scope)["status"] == "ACTIVE"
        assert not conn.execute(
            "SELECT id FROM voice_transfer WHERE tenant_id=%s AND session_id=%s",
            (tenant_a, scope["session_id"]),
        ).fetchall()


@pytest.mark.parametrize("human_first", [True, False])
def test_connected_order(conn, tenant_a, tenant_b, app_database_url, call, human_first):
    voice, scope, case_key, revision = call
    with db.tenant_transaction(conn, tenant_a):
        transfer = voice.request_transfer(conn, **scope, destination_ref="desk")
        key = dict(tenant_id=tenant_a, transfer_id=transfer)
        voice.apply_transfer_result(conn, **key, status="RINGING", provider_result_ref="ring")
    receipt = dict(status="CONNECTED", provider_result_ref="answered")
    if human_first:
        assert take_over(app_database_url, case_key) == revision + 1
    with db.tenant_transaction(conn, tenant_a):
        assert voice.apply_transfer_result(conn, **key, **receipt) == receipt
        case = case_repository.get_case(conn, **case_key)
        assert case["owner_revision"] == revision + 1
        assert case["current_owner"] == (HUMAN if human_first else {
            "actor_kind": "HUMAN_MERCHANT", "actor_id": "transfer:" + transfer,
        })
        assert conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
               AND aggregate_type='VoiceTransfer' AND event_type='VoiceTransferConnected'""",
            (tenant_a, transfer),
        ).fetchone() == (1,)
    if not human_first:
        assert take_over(app_database_url, case_key) == revision + 2

    with db.tenant_transaction(conn, tenant_a):
        assert voice.apply_transfer_result(conn, **key, **receipt) == receipt
        case = case_repository.get_case(conn, **case_key)
        assert case["current_owner"] == HUMAN
        assert case["owner_revision"] == revision + (1 if human_first else 2)
        assert voice_repository.get_session(conn, **scope)["status"] == "CLOSED"
        assert voice_repository.get_transfer_followup(conn, **key) is None
        assert conn.execute(
            "SELECT status,provider_result_ref FROM voice_transfer WHERE tenant_id=%s AND id=%s",
            (tenant_a, transfer),
        ).fetchone() == ("CONNECTED", "answered")
        assert conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
               AND aggregate_type='VoiceTransfer' AND event_type='VoiceTransferConnected'""",
            (tenant_a, transfer),
        ).fetchall() == [({
            "case_id": case_key["case_id"], "session_id": scope["session_id"],
            "case_owner_revision": revision, "owner_revision": revision + int(human_first),
            "ownership": "SKIPPED_OWNER_CHANGED" if human_first else "TRANSFERRED",
        },)]
    with db.tenant_transaction(conn, tenant_b):
        assert not conn.execute(
            "SELECT payload FROM outbox_event WHERE aggregate_id=%s", (transfer,),
        ).fetchall()
        with pytest.raises(VoiceStateConflict):
            voice.apply_transfer_result(conn, **key, **receipt)
        assert case_repository.get_case(conn, **case_key) is None


def test_connected_evidence_failure_rolls_back(conn, tenant_a, call):
    voice, scope, case_key, _ = call
    with db.tenant_transaction(conn, tenant_a):
        before = case_repository.get_case(conn, **case_key)
        transfer = voice.request_transfer(conn, **scope, destination_ref="desk")
        key = dict(tenant_id=tenant_a, transfer_id=transfer)
        voice.apply_transfer_result(conn, **key, status="RINGING", provider_result_ref="ring")

        def unavailable():
            raise RuntimeError("clock unavailable")

        with pytest.raises(RuntimeError, match="clock unavailable"):
            VoiceService(clock=unavailable).apply_transfer_result(conn, **key, status="CONNECTED")
        assert voice_repository.get_session(conn, **scope)["status"] == "TRANSFERRING"
        assert case_repository.get_case(conn, **case_key) == before
        assert conn.execute(
            "SELECT status,provider_result_ref FROM voice_transfer WHERE tenant_id=%s AND id=%s",
            (tenant_a, transfer),
        ).fetchone() == ("RINGING", "ring")
        assert voice.apply_transfer_result(conn, **key, status="CONNECTED")["status"] == "CONNECTED"
