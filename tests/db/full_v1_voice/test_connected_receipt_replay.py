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


def assert_connected(conn, ringing, ref, *, human_first=None):
    key, scope, case_key, revision = ringing
    transfer = key["transfer_id"]
    assert conn.execute(
        "SELECT status,provider_result_ref FROM voice_transfer WHERE tenant_id=%s AND id=%s",
        (key["tenant_id"], transfer),
    ).fetchone() == ("CONNECTED", ref)
    assert voice_repository.get_session(conn, **scope)["status"] == "CLOSED"
    assert voice_repository.get_transfer_followup(conn, **key) is None
    case = case_repository.get_case(conn, **case_key)
    assert case["owner_revision"] == revision + 1 + int(human_first is False)
    assert case["current_owner"] == {
        "actor_kind": "HUMAN_MERCHANT",
        "actor_id": "desk-agent" if human_first is not None else "transfer:" + transfer,
    }
    assert conn.execute(
        """SELECT event_type,sequence,payload FROM outbox_event
           WHERE tenant_id=%s AND aggregate_type='VoiceTransfer' AND aggregate_id=%s""",
        (key["tenant_id"], transfer),
    ).fetchall() == [("VoiceTransferConnected", 1, {
        "case_id": case_key["case_id"], "session_id": scope["session_id"],
        "case_owner_revision": revision, "owner_revision": revision + int(bool(human_first)),
        "ownership": "SKIPPED_OWNER_CHANGED" if human_first else "TRANSFERRED",
    })]


@pytest.mark.parametrize("ref,other", [("A", "B"), ("A", None), (None, "A"), (None, "")])
def test_conflicting_connected_receipt(conn, tenant_a, tenant_b, ringing, ref, other):
    key = ringing[0]
    with db.tenant_transaction(conn, tenant_a):
        assert apply(conn, key, ref) == dict(status="CONNECTED", provider_result_ref=ref)
        assert_connected(conn, ringing, ref)
    with db.tenant_transaction(conn, tenant_b):
        for tenant in (tenant_a, tenant_b):
            with pytest.raises(VoiceStateConflict, match="voice transfer not found"):
                apply(conn, dict(key, tenant_id=tenant), ref)
    with db.tenant_transaction(conn, tenant_a):
        assert apply(conn, key, ref) == dict(status="CONNECTED", provider_result_ref=ref)
        with pytest.raises(VoiceStateConflict, match="conflicting transfer connection receipt"):
            apply(conn, key, other)
        assert_connected(conn, ringing, ref)


def compete(conn, url, tenant, first, second):
    """先確認另一個後端正在等鎖，再提交首筆交易。"""
    def run(other):
        with db.tenant_transaction(other, tenant):
            return second(other)

    with db.connect(url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        pid = other.info.backend_pid
        with db.tenant_transaction(conn, tenant):
            first(conn)
            pending = pool.submit(run, other)
            deadline = monotonic() + 10
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,),
            ).fetchone()[0]:
                assert monotonic() < deadline, "第二條連線未等待首筆交易"
                sleep(0.01)
        return pending.result(timeout=10)


@pytest.mark.parametrize("status", ["CONNECTED", "FAILED"])
@pytest.mark.parametrize("other", ["A", "B"])
def test_competing_receipts(conn, app_database_url, tenant_a, ringing, status, other):
    key, scope, case_key, _ = ringing
    receipt = dict(status=status, provider_result_ref="A")
    with db.tenant_transaction(conn, tenant_a):
        before = case_repository.get_case(conn, **case_key)

    def first(worker):
        assert apply(worker, key, "A", status) == receipt

    def replay(worker):
        if other == "A":
            assert apply(worker, key, other, status) == receipt
        else:
            kind = "connection" if status == "CONNECTED" else "failure"
            with pytest.raises(VoiceStateConflict, match=f"conflicting transfer {kind} receipt"):
                apply(worker, key, other, status)

    compete(conn, app_database_url, tenant_a, first, replay)
    with db.tenant_transaction(conn, tenant_a):
        if status == "CONNECTED":
            assert_connected(conn, ringing, "A")
        else:
            assert apply(conn, key, "A", status) == receipt
            assert voice_repository.get_session(conn, **scope)["status"] == "ACTIVE"
            assert case_repository.get_case(conn, **case_key) == before
            assert voice_repository.get_transfer_followup(conn, **key)["provider_result_ref"] == "A"
            assert conn.execute(
                "SELECT count(*) FROM work_event WHERE tenant_id=%s AND work_id=%s",
                (tenant_a, key["transfer_id"]),
            ).fetchone() == (1,)


@pytest.mark.parametrize("human_first", [True, False])
def test_competing_takeover(conn, app_database_url, tenant_a, ringing, human_first):
    key, _, case_key, revision = ringing

    def human(worker):
        updated = case_repository.take_over_ownership(
            worker, **case_key, new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk-agent"},
        )
        assert updated == revision + (1 if human_first else 2)

    def connect(worker):
        assert apply(worker, key, "A") == dict(status="CONNECTED", provider_result_ref="A")

    first, second = (human, connect) if human_first else (connect, human)
    compete(conn, app_database_url, tenant_a, first, second)
    with db.tenant_transaction(conn, tenant_a):
        connect(conn)
        with pytest.raises(VoiceStateConflict, match="conflicting transfer connection receipt"):
            apply(conn, key, "B")
        assert_connected(conn, ringing, "A", human_first=human_first)
