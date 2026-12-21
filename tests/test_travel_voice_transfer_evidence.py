"""VOICE-E2E-TRAVEL-01 從正式離線 CLI 接回 UCV-AT-007，僅用暫存合成資料。"""
import json

import pytest

from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-007"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def check(tmp_path, receipt, code=1):
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", code)
    assert report["structure_complete"] == (code == 0)
    assert report["structurally_valid"].count(KEY) == 1 - code
    assert set(report["gaps"]) == ({KEY} if code else set())
    return report["gaps"].get(KEY, [])


def test_original_phone_alone(tmp_path, receipt):
    phone = receipt["events"][0]
    receipt["events"] = [{key: phone[key] for key in (
        "tenant_id", "thread_id", "case_id", "operation_ref", "channel", "channel_session_id",
        "event_id", "owner_epoch", "media_source",
    )}]
    assert set(check(tmp_path, receipt)) >= {
        "missing_transfer_result", "missing_VoiceTransferConnected",
        "missing_HUMAN_RESPONSE", "missing_ai_suppression",
    }


@pytest.mark.parametrize("index", range(4))
def test_missing_source(tmp_path, receipt, index):
    removed = receipt["events"].pop(index)
    assert "missing_" + removed["event_type"] in check(tmp_path, receipt)


@pytest.mark.parametrize("index", range(4))
@pytest.mark.parametrize("field", [
    "tenant_id", "thread_id", "case_id", "operation_ref", "channel_session_id", "transfer_id", "owner_epoch",
])
def test_foreign_binding(tmp_path, receipt, index, field):
    receipt["events"][index][field] = 7 if field == "owner_epoch" else "other"
    check(tmp_path, receipt)


@pytest.mark.parametrize("index,field,value", [
    (0, "status", "RINGING"), (0, "status", "FAILED"), (0, "status", "CLOSED"),
    (0, "status", "NO_ON_DUTY"), (0, "provider_result_ref", "  "), (0, "provider_result_ref", "foreign"),
    (0, "owner_epoch_before", True), (0, "owner_epoch_before", 2), (0, "owner_before_ref", ""),
    (0, "owner_after_ref", "desk-a"), (0, "case_owner_revision", 2),
    (1, "sequence", True), (1, "sequence", 2), (1, "aggregate_type", "Case"),
    (1, "schema_version", 1), (1, "aggregate_id", "other"), (1, "correlation_id", "other"),
    (1, "session_id", "other"), (1, "owner_revision", 4), (1, "owner_revision", 2),
    (1, "case_owner_revision", False), (1, "ownership", "SKIPPED_OWNER_CHANGED"),
    (2, "actor_kind", "AI"), (2, "actor_id", " "), (2, "actor_id", "transfer:handoff-a"),
    (2, "visibility", "internal"), (2, "owner_revision", 3), (2, "connected_event_id", "other"),
    (3, "connected_event_id", "reply"), (3, "ai_reply_blocked", False), (3, "ai_reply_blocked", 1),
    (3, "owner_revision", 5), (3, "event_id", "connected"), (3, "channel", "line"),
    (3, "event_type", []), (3, "transcript", "unexpected"),
])
def test_invalid_evidence(tmp_path, receipt, index, field, value):
    receipt["events"][index][field] = value
    check(tmp_path, receipt)


@pytest.mark.parametrize("index,field", [(0, "provider_result_ref"), (2, "actor_id"), (3, "ai_reply_blocked")])
def test_missing_proof(tmp_path, receipt, index, field):
    del receipt["events"][index][field]
    check(tmp_path, receipt)


@pytest.mark.parametrize("new_id", [False, True])
def test_replay_cannot_count_twice(tmp_path, receipt, new_id):
    replay = receipt["events"][1].copy()
    if new_id:
        replay["event_id"] = "replayed"
    receipt["events"].append(replay)
    assert "duplicate_VoiceTransferConnected" in check(tmp_path, receipt)


def test_changed_owner_is_preserved(tmp_path, receipt):
    result, connected, human, muted = receipt["events"]
    connected.update(owner_revision=5, ownership="SKIPPED_OWNER_CHANGED")
    result["owner_after_ref"] = result["owner_before_ref"]
    human["owner_revision"] = muted["owner_revision"] = 5
    receipt["events"].reverse()
    check(tmp_path, receipt, 0)
    result["owner_after_ref"] = "transfer:handoff-a"
    assert "invalid_transfer_ownership" in check(tmp_path, receipt)
    result["owner_after_ref"] = result["owner_before_ref"]
    human["owner_revision"] = muted["owner_revision"] = 6
    assert "HUMAN_RESPONSE.invalid_owner_revision" in check(tmp_path, receipt)


@pytest.mark.parametrize("simulated", [True, False])
def test_complete_is_only_structural(tmp_path, simulated):
    report = run(bundle(tmp_path, simulated), int(simulated))
    assert report["structure_complete"] and report["structurally_valid"].count(KEY) == 1
    assert report["mode"] == ("simulation" if simulated else "supplier_test_claim")
    assert report["external_acceptance"] == "external_pending"
