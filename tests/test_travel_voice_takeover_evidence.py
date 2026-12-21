"""VOICE-E2E-TRAVEL-01 由 verify_travel_voice CLI 接回 005，僅驗合成收據。"""
import json

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-005"


@pytest.mark.parametrize("simulated", [True, False])
def test_channels_alone(tmp_path, simulated):
    manifest = bundle(tmp_path, simulated)
    path = tmp_path / f"{KEY}.json"
    data = json.loads(path.read_text())
    links = {field: data[field] for field in voice.LINKS}
    data["events"] = [
        dict(links, channel="line", channel_session_id="text", event_id="e1", owner_epoch=1),
        dict(links, channel="phone", channel_session_id="voice", event_id="e2",
             owner_epoch=2, media_source="fixture" if simulated else "pstn"),
    ]
    write(path, data)
    issues = voice.check_events(KEY, data, simulated)
    report = run(manifest, 1)
    assert not report["structure_complete"]
    assert set(report["gaps"]) == {KEY}
    assert {"missing_CLAIM", "missing_TAKEOVER", "missing_audio_output",
            "missing_tool_proposal"} <= set(issues) <= set(report["gaps"][KEY])


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def reject(tmp_path, receipt, issue):
    assert issue in voice.check_events(KEY, receipt, False)
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", 1)
    assert not report["structure_complete"] and set(report["gaps"]) == {KEY}
    assert issue in report["gaps"][KEY]


@pytest.mark.parametrize("simulated", [True, False])
def test_complete_takeover(tmp_path, simulated):
    manifest = bundle(tmp_path, simulated)
    data = json.loads((tmp_path / f"{KEY}.json").read_text())
    assert voice.check_events(KEY, data, simulated) == []
    report = run(manifest, int(simulated))
    assert report["structure_complete"] and report["gaps"] == {}
    assert KEY in report["structurally_valid"]


@pytest.mark.parametrize("index", range(6))
def test_missing_or_repeated_role(tmp_path, receipt, index):
    events = receipt["events"]
    row = events.pop(index)
    reject(tmp_path, receipt, "missing_" + row["event_type"])
    events.insert(index, row)
    events.append(dict(row, event_id="another"))
    reject(tmp_path, receipt, "duplicate_" + row["event_type"])


@pytest.mark.parametrize("field", voice.LINKS)
def test_spliced_evidence(tmp_path, receipt, field):
    receipt["events"][5][field] = "foreign"
    reject(tmp_path, receipt, f"events[5].{field}_mismatch")


def test_late_before_takeover(tmp_path, receipt):
    events = receipt["events"]
    events[3], events[4] = events[4], events[3]
    reject(tmp_path, receipt, "invalid_takeover_order")


@pytest.mark.parametrize("index,field,value,issue", [
    (0, "state", "HUMAN_ACTIVE", "invalid_response_started"),
    (1, "owner_epoch_before", False, "transfer_result.invalid_owner_epoch_before"),
    (1, "owner_epoch", 2, "invalid_takeover_bridge"),
    (1, "connected_evidence_ref", "other", "invalid_takeover_bridge"),
    (1, "state", "FAILED_NO_AGENT", "invalid_takeover_bridge"),
    (2, "reply_owner_epoch", 1, "invalid_takeover_claim"),
    (2, "expected_epoch", 2, "invalid_takeover_claim"),
    (2, "source", "PBX", "invalid_takeover_claim"),
    (2, "state", "AI_ACTIVE", "invalid_takeover_claim"),
    (2, "actor_id", "assistant-a", "invalid_takeover_claim"),
    (2, "transfer_id", "other", "transfer_id_mismatch"),
    (3, "channel_session_id", "other", "invalid_takeover_text_session"),
    (3, "actor_id", "other", "invalid_case_takeover"),
    (3, "claim_event_id", "other", "invalid_case_takeover"),
    (3, "owner_revision", 0, "invalid_case_takeover"),
    (3, "owner_revision", True, "TAKEOVER.invalid_owner_revision"),
    (4, "sequence", 4, "invalid_takeover_order"),
    (4, "event_id", "taken", "events[4].invalid_event_id"),
    (4, "channel_session_id", "other", "invalid_takeover_voice_session"),
    (4, "playback_allowed", True, "audio_output.invalid_playback_allowed"),
    (5, "side_effect", "READ", "invalid_takeover_mutation"),
    (5, "business_operation_key", "", "tool_proposal.invalid_business_operation_key"),
    (5, "operation_receipt_ref", "other", "invalid_takeover_mutation"),
    (5, "extra_dispatch", 1, "events[5].unexpected_field"),
])
def test_takeover_integrity(tmp_path, receipt, index, field, value, issue):
    receipt["events"][index][field] = value
    reject(tmp_path, receipt, issue)


@pytest.mark.parametrize("index", [4, 5])
@pytest.mark.parametrize("field,value", [
    ("actor_id", "staff-a"), ("response_id", "other"), ("owner_epoch", 1),
    ("owner_revision", 1), ("reply_owner_epoch", 4), ("current_owner_epoch", 4),
    ("takeover_event_id", "other"), ("code", "OWNER_CHANGED"), ("status", "ok"),
    ("worker_log_ref", "other"), ("negative_result_ref", "other"),
    ("dispatched", True), ("dispatched", 0),
])
def test_late_fence(tmp_path, receipt, index, field, value):
    row = receipt["events"][index]
    row[field] = value
    invalid = field if field == "dispatched" else "owner_fence"
    reject(tmp_path, receipt, f"{row['event_type']}.invalid_{invalid}")


@pytest.mark.parametrize("index", [4, 5])
@pytest.mark.parametrize("field,value", [
    ("event_id", "other"), ("response_id", "other"), ("operation_ref", "other"),
    ("reply_calls", 1), ("operation_calls", 1), ("operation_calls", False), ("reply_calls", -1),
])
def test_worker_snapshot(tmp_path, receipt, index, field, value):
    row = receipt["events"][index]
    row["worker_snapshot"][field] = value
    reject(tmp_path, receipt, row["event_type"] + ".invalid_worker_snapshot")


@pytest.mark.parametrize("field", ["call_id", "business_operation_key"])
def test_unrelated_zero_count(tmp_path, receipt, field):
    receipt["events"][5][field] = "unrelated"
    reject(tmp_path, receipt, "tool_proposal.invalid_worker_snapshot")
