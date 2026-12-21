"""FV1-ACCEPT-CROSS / UCV-AT-007：同租戶交錯接通，逐案對帳工作台歷史與租戶統計。"""

import pytest

from services.ops.transfer_metrics import TransferMetrics
from services.voice.service import VoiceStateConflict
from tests.db.full_v1_acceptance.test_transfer_timeline_evidence import (
    _apply,
    _project,
    _snapshot,
    _start_ringing_transfer,
)


def test_interleaved_case_receipts_and_replays(conn, tenant_a, case_factory):
    first = _start_ringing_transfer(conn, tenant_a, case_factory)
    second = _start_ringing_transfer(conn, tenant_a, case_factory)
    assert first["case_id"] != second["case_id"]
    receipts = {}
    history = {}

    def reconcile():
        expected = TransferMetrics(
            transfers_considered=2, ringing_transfers=2 - len(receipts),
            connected_transfers=len(receipts),
        )
        for ctx, other in ((first, second), (second, first)):
            case_id = ctx["case_id"]
            ref = receipts.get(case_id)
            session, case, events, metrics, evidence = _snapshot(
                conn, tenant_a, ctx, "CONNECTED" if ref else "RINGING", ref or "ring",
            )
            assert metrics == expected
            item = _project(conn, session, evidence)
            assert item["connected_confirmed"] is False
            if ref is None:
                assert not events and not evidence.verified
                assert item["connection_status"] == "TRANSFERRING"
                assert item["connected_evidence_ref"] is item["provider_result_ref"] is item["connected_at"] is None
                continue

            (event_id, correlation, payload, occurred), = events
            assert correlation == payload["session_id"] == evidence.session_id == ctx["session_id"]
            assert payload["case_id"] == item["case"]["id"] == case_id
            assert evidence.verified and item["raw_status"] == item["connection_status"] == "CLOSED"
            assert item["connected_evidence_ref"] == evidence.evidence_ref == {
                "tenant_id": tenant_a, "id": ctx["transfer_id"],
            }
            assert item["provider_result_ref"] == evidence.provider_result_ref == ref
            assert item["connected_at"] == evidence.connected_at == occurred.isoformat()
            snapshot = (event_id, payload, case["owner_revision"], evidence, item)
            assert history.setdefault(case_id, snapshot) == snapshot

            # 即使 session 相同，把 Thread 的案件換成另一案也不能顯示原收據。
            mismatched = _project(conn, dict(session, case_id=other["case_id"]), evidence)
            assert mismatched["connected_confirmed"] is False
            assert mismatched["connected_evidence_ref"] is mismatched["provider_result_ref"] is None
            assert mismatched["connected_at"] is None

    reconcile()
    # 後建案先接通，再穿插兩案重播。每一步都重讀兩案，避免末態掩蓋中途串案。
    for ctx, ref in ((second, "bridge-B"), (first, "bridge-A"), (second, "bridge-B"), (first, "bridge-A")):
        _apply(conn, tenant_a, ctx, "CONNECTED", ref)
        receipts.setdefault(ctx["case_id"], ref)
        reconcile()

    with pytest.raises(VoiceStateConflict, match="conflicting transfer connection receipt"):
        _apply(conn, tenant_a, first, "CONNECTED", receipts[second["case_id"]])
    reconcile()
