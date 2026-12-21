"""FV1-ACCEPT-CROSS 與時間軸接回點為 read_transfer_attempt_evidence。

正式 Thread 綁定、租戶交易與 VoiceService 寫入。供應商回覆與接通後的
其他嘗試為合成資料，不代替應用入口串接或實際通話驗收。
"""
from uuid import uuid4

import pytest

from db.repository import case_repository, db, outbox_inbox_repository, voice_repository
from services.conversations.transfer_evidence import (
    read_transfer_attempt_evidence,
    read_transfer_connection_evidence,
)
from tests.db.full_v1_voice.test_travel_gateway_pg import call


def uid():
    return str(uuid4())


@pytest.fixture
def ringing(call):
    gateway, route = call
    voice = gateway.store.voice
    with gateway.store.transaction(route) as conn:
        attempt = voice.request_transfer(conn, **route.local(), destination_ref="desk")
        voice.apply_transfer_result(conn, tenant_id=route.binding.tenant_id, transfer_id=attempt,
                                    status="RINGING", provider_result_ref=uid())
    return dict(**route.local(), thread_id=route.binding.thread_id, case_id=route.binding.case_id,
                transfer_id=attempt)


@pytest.fixture
def connected(call, ringing):
    gateway, route = call
    with gateway.store.transaction(route) as conn:
        gateway.store.voice.apply_transfer_result(
            conn, tenant_id=ringing["tenant_id"], transfer_id=ringing["transfer_id"],
            status="CONNECTED", provider_result_ref=uid(),
        )
    return ringing


def test_attempts_in_reverse_order(call, connected):
    gateway, route = call
    with gateway.store.transaction(route) as conn:
        previous = read_transfer_connection_evidence(
            conn, tenant_id=connected["tenant_id"], transfer_id=connected["transfer_id"],
        )
        assert previous.verified
        attempts = [(uid(), state) for state in ("FAILED", "RINGING", "REQUESTED")]
        for attempt, state in attempts:
            conn.execute("""INSERT INTO voice_transfer
                (tenant_id,id,session_id,destination_ref,status,provider_result_ref)
                VALUES (%s,%s,%s,'desk',%s,%s)""",
                (connected["tenant_id"], attempt, route.session_id, state, previous.provider_result_ref))
        for attempt, state in reversed(attempts):
            result = read_transfer_attempt_evidence(conn, **dict(connected, transfer_id=attempt))
            assert (result.transfer_id, result.status, result.connection) == (attempt, state, None)
        original = read_transfer_attempt_evidence(conn, **connected)
        assert original.transfer_id == connected["transfer_id"]
        assert original.status == "CONNECTED" and original.connection == previous


def test_scope_and_transaction(call, connected, conn, tenant_b):
    gateway, route = call
    with pytest.raises(ValueError, match="transaction required"):
        read_transfer_attempt_evidence(conn, **connected)
    with gateway.store.transaction(route):
        assert read_transfer_attempt_evidence(conn, **connected).connection.verified
        for key in ("thread_id", "case_id", "session_id", "transfer_id"):
            assert read_transfer_attempt_evidence(conn, **dict(connected, **{key: uid()})) is None
            with pytest.raises(ValueError, match="UUID"):
                read_transfer_attempt_evidence(conn, **dict(connected, **{key: None}))
        with pytest.raises(ValueError, match="tenant mismatch"):
            read_transfer_attempt_evidence(conn, **dict(connected, tenant_id=tenant_b))
    with db.tenant_transaction(conn, tenant_b):
        assert read_transfer_attempt_evidence(conn, **dict(connected, tenant_id=tenant_b)) is None


@pytest.mark.parametrize("fault", [None, "missing", "correlation", "case", "session", "duplicate", "status"])
def test_event_integrity(call, ringing, fault):
    gateway, route = call
    tenant, attempt = ringing["tenant_id"], ringing["transfer_id"]
    with gateway.store.transaction(route) as conn:
        # 接通前已有別人接管。依正式快照追加事件，保留 outbox 不可變性。
        case_repository.take_over_ownership(
            conn, tenant_id=tenant, case_id=ringing["case_id"],
            new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": uid()},
        )
        result = voice_repository.set_transfer_status(
            conn, tenant_id=tenant, transfer_id=attempt, status="CONNECTED", provider_result_ref=uid(),
        )
        assert not result["can_transfer_case"]
        payload = dict(case_id=ringing["case_id"], session_id=route.session_id,
                       ownership="SKIPPED_OWNER_CHANGED", case_owner_revision=result["case_owner_revision"],
                       owner_revision=result["owner_revision"])
        if fault in ("case", "session"):
            payload[fault + "_id"] = uid()
        if fault == "status":
            conn.execute("UPDATE voice_transfer SET status='FAILED' WHERE tenant_id=%s AND id=%s",
                         (tenant, attempt))
        sequences = () if fault == "missing" else (1, 2) if fault == "duplicate" else (1,)
        for sequence in sequences:
            outbox_inbox_repository.append_outbox_event(
                conn, tenant_id=tenant, event_id=uid(), aggregate_type="VoiceTransfer",
                aggregate_id=attempt, sequence=sequence, event_type="VoiceTransferConnected",
                schema_version="1", correlation_id=uid() if fault == "correlation" else route.session_id,
                occurred_at=conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat(),
                payload=payload,
            )
        evidence = read_transfer_attempt_evidence(conn, **ringing)
        if fault is None:
            assert evidence.connection.verified
        else:
            assert evidence is None
