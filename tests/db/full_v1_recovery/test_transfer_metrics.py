"""PG/RLS 下從正式 VoiceService 收據量測轉接結果，完全唯讀。"""
from uuid import uuid4

import pytest

from db.repository import db
from services.ops.transfer_metrics import measure_transfer_metrics
from services.voice.service import VoiceService


def _metrics(conn, tenant):
    with db.tenant_transaction(conn, tenant):
        return measure_transfer_metrics(conn, tenant_id=tenant)


def _transfer_count(conn, tenant):
    with db.tenant_transaction(conn, tenant):
        return conn.execute("SELECT count(*) FROM voice_transfer WHERE tenant_id=%s", (tenant,)).fetchone()[0]


def _active_session(voice, conn, tenant, case_factory):
    with db.tenant_transaction(conn, tenant):
        session = voice.create_session(
            conn, tenant_id=tenant, case_id=case_factory(tenant), transport="WEBRTC",
            provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=False,
        )
        voice.start_session(conn, tenant_id=tenant, session_id=session["id"])
        return session["id"]


def test_tenant_scoped_transfer_metrics_replay_and_query_order(
    conn, tenant_a, tenant_b, case_factory
):
    voice = VoiceService(transfer_destinations={"desk"})
    a_connected_session = _active_session(voice, conn, tenant_a, case_factory)
    # request_transfer needs its own tenant transaction in the formal service caller.
    with db.tenant_transaction(conn, tenant_a):
        a_connected = voice.request_transfer(
            conn, tenant_id=tenant_a, session_id=a_connected_session, destination_ref="desk",
        )
        voice.apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=a_connected, status="RINGING",
            provider_result_ref="ring-a",
        )
        assert voice.apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=a_connected, status="CONNECTED",
            provider_result_ref="trusted-a",
        )["status"] == "CONNECTED"
        # Replayed terminal result remains one persisted transfer and one denominator.
        assert voice.apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=a_connected, status="CONNECTED",
            provider_result_ref="trusted-a",
        )["status"] == "CONNECTED"

    a_requested_session = _active_session(voice, conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        voice.request_transfer(conn, tenant_id=tenant_a, session_id=a_requested_session, destination_ref="desk")
    a_ringing_session = _active_session(voice, conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        ringing = voice.request_transfer(conn, tenant_id=tenant_a, session_id=a_ringing_session, destination_ref="desk")
        voice.apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=ringing, status="RINGING", provider_result_ref="ring-pending")

    b_session = _active_session(voice, conn, tenant_b, case_factory)
    with db.tenant_transaction(conn, tenant_b):
        failed = voice.request_transfer(conn, tenant_id=tenant_b, session_id=b_session, destination_ref="desk")
        voice.apply_transfer_result(conn, tenant_id=tenant_b, transfer_id=failed, status="FAILED", provider_result_ref="failed-b")

    before_a, before_b = _transfer_count(conn, tenant_a), _transfer_count(conn, tenant_b)
    # Query tenant B first: tenant A's RLS-scoped result remains unchanged and contains no IDs.
    report_b = _metrics(conn, tenant_b)
    report_a = _metrics(conn, tenant_a)
    report_a_again = _metrics(conn, tenant_a)
    assert report_a == report_a_again
    assert report_a.transfers_considered == 3
    assert report_a.connected_transfers == report_a.requested_transfers == report_a.ringing_transfers == 1
    assert report_a.pending_transfers == 2
    assert report_a.failed_transfers == report_a.insufficient_evidence_transfers == 0
    assert report_b.transfers_considered == report_b.failed_transfers == 1
    assert report_b.pending_transfers == report_b.connected_transfers == 0
    assert a_connected not in repr(report_a) and ringing not in repr(report_a)
    assert _transfer_count(conn, tenant_a) == before_a
    assert _transfer_count(conn, tenant_b) == before_b

    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(ValueError, match="tenant mismatch"):
            measure_transfer_metrics(conn, tenant_id=tenant_b)
    with pytest.raises(ValueError, match="caller tenant transaction required"):
        measure_transfer_metrics(conn, tenant_id=tenant_a)
