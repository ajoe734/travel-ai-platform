"""VOICE-E2E-TRAVEL-01 接回 UCV-AT-011。僅檢查去識別收據，未連接渠道。"""
import json

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import SHA, bundle, run, write

KEY = "UCV-AT-011"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def test_ordinary_channels_are_not_replay(tmp_path, receipt):
    links = {key: receipt[key] for key in voice.LINKS}
    receipt["events"] = [
        dict(links, channel=channel, channel_session_id=channel, event_id=str(index), owner_epoch=1)
        for index, channel in enumerate(("line", "web"))
    ]
    write(tmp_path / f"{KEY}.json", receipt)
    issues = voice.check_events(KEY, receipt, False)
    report = voice.verify(SHA, tmp_path / "rows.json")
    cli = run(tmp_path / "rows.json", 1)
    assert report == cli
    assert not report["structure_complete"] and report["gaps"] == {KEY: issues}
    assert {"missing_CREATED", "missing_DUPLICATE", "missing_INBOUND_MESSAGE",
            "missing_cross_channel_replay", "missing_TOOL_RECEIPT",
            "missing_AI_RESPONSE", "missing_Conversation.DeliveryAttemptStarted",
            "missing_Conversation.DeliveryAttemptRecorded"} <= set(issues)


@pytest.mark.parametrize("simulated", [True, False])
def test_repeated_delivery_and_reordered_projection(tmp_path, simulated):
    path = bundle(tmp_path, simulated)
    target = tmp_path / f"{KEY}.json"
    data = json.loads(target.read_text())
    events = data["events"]
    events.append(dict(events[1], event_id="delivery-c"))
    # 正式 ingress 可預設用 inbox ID 作為 canonical ID。
    for event in events:
        if "inbox_event_id" in event:
            event["inbox_event_id"] = "canonical"
    write(target, data)
    original = voice.verify(SHA, path)
    events.reverse()
    write(target, data)
    assert original == run(path, int(simulated))
    assert original["structure_complete"] and original["external_acceptance"] == "external_pending"


@pytest.mark.parametrize("index", range(8))
def test_each_stage_required_exactly_once_except_redelivery(receipt, index):
    events = receipt["events"]
    stage = events.pop(index)
    role = stage.get("outcome", stage["event_type"])
    assert "missing_" + role in voice.check_events(KEY, receipt, False)
    events.extend([stage, dict(stage, event_id="another")])
    issues = voice.check_events(KEY, receipt, False)
    if role == "DUPLICATE":
        assert not issues
    else:
        assert "duplicate_" + role in issues


def test_required_fields_and_whitelist(receipt):
    for event in receipt["events"]:
        for name in list(event):
            value = event.pop(name)
            assert voice.check_events(KEY, receipt, False), (event, name)
            event[name] = value
        event["unverified_claim"] = True
        assert any(i.endswith("unexpected_field") for i in voice.check_events(KEY, receipt, False))
        del event["unverified_claim"]


@pytest.mark.parametrize("field", ["connector_account_id", "producer", "source_event_id",
                                   "raw_hash", "inbox_event_id", "canonical_event_id",
                                   "channel_session_id"])
def test_distinct_capture_cannot_be_folded_into_replay(receipt, field):
    events = receipt["events"]
    events[1][field] = "d" * 64
    for _ in range(2):
        assert "invalid_ingress_binding" in voice.check_events(KEY, receipt, False)
        events.reverse()


@pytest.mark.parametrize(("index", "changes", "issue"), [
    (0, {"outcome": "CONFLICT"}, "invalid_ingress_outcome"),
    (1, {"acknowledged": 1}, "verified_ingress.invalid_acknowledged"),
    (1, {"event_id": "delivery-a"}, "invalid_event_id"),
    (2, {"aggregate_version": 5}, "invalid_projection_version"),
    (2, {"channel_sequence": True}, "invalid_channel_sequence"),
    (2, {"raw_hash": []}, "invalid_raw_hash"),
    (3, {"tenant_id": "other"}, "tenant_id_mismatch"),
    (3, {"channel": "line", "channel_session_id": "other"}, "invalid_cross_channel_replay"),
    (3, {"sequence": 3}, "invalid_cross_channel_replay"),
    (3, {"canonical_event_id": "delivery-a"}, "invalid_cross_channel_replay"),
    (3, {"original_receipt_ref": "other"}, "invalid_original_receipt"),
    (3, {"operation": "aftercare.refund"}, "invalid_original_receipt"),
    (4, {"business_key": "booking:other"}, "invalid_original_receipt"),
    (4, {"request_hash": "e" * 64}, "invalid_original_receipt"),
    (4, {"causation_id": "delivery-b"}, "invalid_original_receipt"),
    (4, {"task_id": "other"}, "invalid_original_receipt"),
    (4, {"operation_calls": 2}, "invalid_dispatch_counts"),
    (4, {"reply_calls": 2}, "invalid_dispatch_counts"),
    (4, {"reply_calls": True}, "invalid_reply_calls"),
    (4, {"worker_log_ref": "other"}, "invalid_dispatch_counts"),
    (5, {"operation_ref": "other"}, "operation_ref_mismatch"),
    (5, {"causation_id": "other"}, "invalid_replay_reply"),
    (5, {"visibility": "internal"}, "invalid_replay_reply"),
    (6, {"thread_id": "other"}, "thread_id_mismatch"),
    (6, {"attempt_id": "another"}, "invalid_reply_receipt"),
    (6, {"retry_key": "another"}, "invalid_reply_receipt"),
    (6, {"payload_hash": "f" * 64}, "invalid_reply_receipt"),
    (6, {"owner_epoch": 3}, "invalid_reply_binding"),
    (7, {"case_id": "other"}, "case_id_mismatch"),
    (7, {"channel_session_id": "other"}, "invalid_reply_binding"),
    (7, {"correlation_id": "other"}, "invalid_reply_binding"),
    (7, {"reply_event_id": "other"}, "invalid_reply_binding"),
    (7, {"causation_id": "other"}, "invalid_reply_binding"),
    (7, {"provider_message_id": "other"}, "invalid_reply_receipt"),
    (7, {"status": "UNKNOWN"}, "invalid_reply_receipt"),
    (7, {"status": "ACCEPTED"}, "invalid_reply_receipt"),
])
def test_reject_unrelated_or_duplicate_effects(tmp_path, receipt, index, changes, issue):
    receipt["events"][index].update(changes)
    receipt["events"].reverse()
    write(tmp_path / f"{KEY}.json", receipt)
    report = voice.verify(SHA, tmp_path / "rows.json")
    assert not report["structure_complete"] and set(report["gaps"]) == {KEY}
    assert any(item.endswith(issue) for item in report["gaps"][KEY])


def test_same_provider_id_in_independent_accounts(receipt):
    # 來源 ID 可在另一帳號重用，但兩組各自的 inbox 與投影不可互換。
    assert voice.check_events(KEY, receipt, False) == []
    for event in receipt["events"]:
        if "connector_account_id" in event:
            event.update(connector_account_id="account-b", inbox_event_id="inbox-b", raw_hash="d" * 64)
        if "canonical_event_id" in event:
            event["canonical_event_id"] = "canonical-b"
        if event["event_type"] == "INBOUND_MESSAGE":
            event["event_id"] = "canonical-b"
        if event["event_type"] == "TOOL_RECEIPT":
            event["causation_id"] = "canonical-b"
    assert voice.check_events(KEY, receipt, False) == []
    receipt["events"][1]["connector_account_id"] = "account-a"
    assert "invalid_ingress_binding" in voice.check_events(KEY, receipt, False)
