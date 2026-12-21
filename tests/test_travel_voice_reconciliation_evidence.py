"""VOICE-E2E-TRAVEL-01 以正式離線 CLI 接回 UCV-AT-006，僅使用合成資料。"""
import json

import pytest

from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-006"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def check(tmp_path, receipt, code=1):
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", code)
    assert report["structure_complete"] == (code == 0)
    assert set(report["gaps"]) == ({KEY} if code else set())
    return report["gaps"].get(KEY, [])


def test_original_line_phone_only(tmp_path, receipt):
    fields = ("tenant_id", "thread_id", "case_id", "operation_ref", "channel",
              "channel_session_id", "event_id", "owner_epoch", "media_source")
    receipt["events"] = [{k: e[k] for k in fields if k in e} for e in receipt["events"][:2]]
    receipt["events"][0].update(owner_epoch=1)
    receipt["events"][1].update(event_id="e2", owner_epoch=2)
    assert "missing_TOOL_RECEIPT" in check(tmp_path, receipt)


def refund(receipt):
    lookup, accepted, _ = receipt["events"]
    for event in (accepted, lookup):
        event.update(operation="aftercare.refund", business_key="aftercare:" + "b" * 64)
    lookup.update(booking_calls=0, refund_calls=1)


@pytest.mark.parametrize("is_refund", [False, True])
def test_one_dispatch_then_read_only_lookup(tmp_path, receipt, is_refund):
    if is_refund:
        refund(receipt)
    lookup, accepted, disconnected = receipt["events"]
    receipt["events"] = [accepted, disconnected, lookup]
    assert check(tmp_path, receipt, 0) == []


@pytest.mark.parametrize("index", range(3))
def test_missing_or_duplicate_stage(tmp_path, receipt, index):
    events = receipt["events"]
    stage = events.pop(index)
    assert "missing_" + stage["event_type"] in check(tmp_path, receipt)
    events.extend([stage, dict(stage, event_id="another")])
    assert "duplicate_" + stage["event_type"] in check(tmp_path, receipt)


@pytest.mark.parametrize(("index", "field", "value", "issue"), [
    (0, "schema_version", "1.0", "invalid_schema_version"),
    (1, "schema_version", 1.1, "invalid_schema_version"),
    (2, "schema_version", None, "invalid_schema_version"),
    (0, "tenant_id", "other", "tenant_id_mismatch"),
    (0, "operation_ref", "replacement", "operation_ref_mismatch"),
    (2, "case_id", "other", "case_id_mismatch"),
    (2, "channel_session_id", "other", "channel_session_id_mismatch"),
    (2, "accepted_event_id", "other", "invalid_reconciliation_chain"),
    (0, "disconnected_event_id", "other", "invalid_reconciliation_chain"),
    (0, "sequence", 4, "invalid_reconciliation_chain"),
    (2, "sequence", 2, "invalid_reconciliation_chain"),
    (1, "sequence", True, "invalid_reconciliation_chain"),
    (0, "channel", "webrtc", "invalid_reconciliation_channel"),
    (1, "status", "UNKNOWN", "invalid_original_receipt"),
    (1, "status", "SUCCEEDED", "invalid_original_receipt"),
    (0, "status", "UNKNOWN", "invalid_reconciliation_result"),
    (0, "status", "PENDING", "invalid_reconciliation_result"),
    (0, "status", "ACCEPTED", "invalid_reconciliation_result"),
    (0, "attempt_kind", "DISPATCH", "invalid_reconciliation_result"),
    (0, "original_receipt_ref", "another", "invalid_original_receipt"),
    (0, "worker_log_ref", "other", "invalid_dispatch_counts"),
    (0, "owner_epoch", 0, "invalid_owner_epoch"),
    (0, "evidence_ref", "other", "invalid_reconciliation_result"),
    (0, "business_key", "booking:create:other", "invalid_business_key"),
    (0, "operation", "aftercare.refund", "invalid_operation"),
    (0, "task_id", "other", "invalid_task_id"),
    (0, "work_id", "other", "invalid_work_id"),
    (0, "request_hash", "d" * 64, "invalid_request_hash"),
    (0, "proposal_id", "other", "invalid_proposal_id"),
    (0, "proposal_revision", 3, "invalid_proposal_revision"),
    (0, "proposal_revision", 2.0, "invalid_proposal_revision"),
    (0, "booking_calls", True, "invalid_dispatch_counts"),
    (0, "booking_calls", 2, "invalid_dispatch_counts"),
    (0, "refund_calls", 1, "invalid_dispatch_counts"),
    (0, "refund_calls", 0.0, "invalid_dispatch_counts"),
    (0, "redispatched", True, "unexpected_field"),
])
def test_invalid_evidence(tmp_path, receipt, index, field, value, issue):
    receipt["events"][index][field] = value
    assert any(gap.endswith(issue) for gap in check(tmp_path, receipt))


@pytest.mark.parametrize("field", ["original_receipt_ref", "result_receipt_ref", "attempt_kind",
                                   "booking_calls", "refund_calls", "business_key", "request_hash"])
def test_missing_lookup_field(tmp_path, receipt, field):
    del receipt["events"][0][field]
    assert check(tmp_path, receipt)


@pytest.mark.parametrize(("field", "value"), [
    ("business_key", "no-key"), ("business_key", "a:" + "a" * 199),
    ("request_hash", "bad"), ("operation", "receipt.lookup"), ("task_id", "other"),
])
def test_matching_invalid_snapshots(tmp_path, receipt, field, value):
    for event in receipt["events"][:2]:
        event[field] = value
    assert check(tmp_path, receipt)


def test_wrong_manifest_reference(tmp_path, receipt):
    receipt["refs"]["operation_receipt"] = "other"
    assert "invalid_original_receipt" in check(tmp_path, receipt)


def test_refund_redispatch(tmp_path, receipt):
    refund(receipt)
    receipt["events"][0]["refund_calls"] = 2
    assert "invalid_dispatch_counts" in check(tmp_path, receipt)


def test_accepted_receipt_is_not_a_result(tmp_path, receipt):
    receipt["events"][0]["result_receipt_ref"] = receipt["refs"]["operation_receipt"]
    assert "invalid_reconciliation_result" in check(tmp_path, receipt)
