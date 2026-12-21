"""VOICE-E2E-TRAVEL-01 接回 UCV-AT-008 的合成收據。"""
import json

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-008"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def test_generic_channels_do_not_prove_handback(tmp_path, receipt):
    links = {key: receipt[key] for key in voice.LINKS}
    receipt["events"] = [
        dict(links, channel="line", channel_session_id="text", event_id="e1", owner_epoch=1),
        dict(links, channel="phone", channel_session_id="voice", event_id="e2",
             owner_epoch=2, media_source="pstn"),
    ]
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", 1)
    assert KEY not in report["structurally_valid"]
    assert {"missing_RETURN", "missing_RESUME", "missing_updates", "missing_sources",
            "missing_work", "missing_authorization", "missing_receipts"} <= set(report["gaps"][KEY])


def by_role(receipt):
    return {event["event_type"]: event for event in receipt["events"]}


@pytest.mark.parametrize("simulated", [True, False])
def test_cli_uses_sequence_and_keeps_external_pending(tmp_path, simulated):
    path = bundle(tmp_path, simulated)
    target = tmp_path / f"{KEY}.json"
    data = json.loads(target.read_text())
    data["events"].reverse()
    write(target, data)
    report = run(path, int(simulated))
    assert report["structure_complete"] and KEY in report["structurally_valid"]
    assert report["external_acceptance"] == "external_pending"


@pytest.mark.parametrize("role", voice.HANDBACK_FIELDS)
def test_every_stage_required_even_with_completion_flag(receipt, role):
    receipt["events"].remove(by_role(receipt)[role])
    receipt["events"][0]["resume_complete"] = True
    issues = voice.check_events(KEY, receipt, False)
    assert "missing_" + role in issues
    assert "events[0].unexpected_field" in issues


def test_only_pending_is_not_resumed(tmp_path, receipt):
    receipt["events"] = receipt["events"][:5]
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", 1)
    assert "missing_RESUME" in report["gaps"][KEY]
    assert KEY not in report["structurally_valid"]


@pytest.mark.parametrize(("first", "second"), [
    ("CLAIM", "HUMAN_RESPONSE"), ("HUMAN_RESPONSE", "RETURN"), ("RETURN", "updates"),
    ("sources", "authorization"), ("work", "RESUME"), ("receipts", "RESUME"),
    ("RESUME", "human_owner_released"),
])
def test_wrong_causal_order_even_with_ordered_array(receipt, first, second):
    events = by_role(receipt)
    a, b = events[first], events[second]
    a["sequence"], b["sequence"] = b["sequence"], a["sequence"]
    assert "invalid_handback_order" in voice.check_events(KEY, receipt, False)


@pytest.mark.parametrize(("role", "field", "value"), [
    ("updates", "tenant_id", "other"), ("sources", "thread_id", "other"),
    ("authorization", "case_id", "other"), ("work", "operation_ref", "other"),
    ("RETURN", "transfer_id", "other"), ("RESUME", "channel_session_id", "other"),
    ("CLAIM", "expires_at", "2026-12-21T12:00:01Z"), ("RETURN", "checked_at", "bad"),
    ("CLAIM", "outcome", "BUSY"), ("HUMAN_RESPONSE", "visibility", "internal"),
    ("authorization", "identity_grant_ref", "another-grant"),
    ("CLAIM", "connected_evidence_ref", "unrelated"), ("CLAIM", "source", "INBOX"),
    ("HUMAN_RESPONSE", "actor_id", "other"), ("HUMAN_RESPONSE", "actor_kind", "AI_AGENT"),
    ("RETURN", "actor_id", "other"), ("RETURN", "claim_event_id", "other"),
    ("RETURN", "state", "AI_ACTIVE"), ("RETURN", "reply_owner_epoch", 7),
    ("updates", "latest_event_id", "id-CLAIM"), ("updates", "reply_owner_epoch", 7),
    ("source_change", "previous_revision", "rev-2"), ("sources", "source_revision", "rev-1"),
    ("sources", "change_event_id", "other"), ("sources", "source_id", "other"),
    ("authorization", "identity_grant_ref", " "), ("receipts", "receipt_ref", "other"),
    ("work", "work_id", "other"), ("work", "work_revision", 2), ("work", "work_event_id", "other"),
    ("RESUME", "actor_id", "other"), ("RESUME", "state", "AI_RESUME_PENDING"),
    ("RESUME", "reply_owner_epoch", 8), ("RESUME", "reply_owner_epoch", 10),
    ("RESUME", "owner_epoch", 3), ("RESUME", "return_event_id", "other"),
    ("human_owner_released", "refreshed_state_ref", "id-RETURN"),
    ("human_owner_released", "owner_epoch", 2), ("human_owner_released", "human_actor_ref", "other"),
    ("CLAIM", "sequence", True), ("sources", "sequence", 6), ("RETURN", "event_type", []),
])
def test_reject_unrelated_or_stale_evidence(receipt, role, field, value):
    by_role(receipt)[role][field] = value
    assert voice.check_events(KEY, receipt, False)


@pytest.mark.parametrize("name", ["updates", "sources", "authorization", "work", "receipts"])
def test_resume_must_reference_each_actual_read(receipt, name):
    by_role(receipt)["RESUME"][name + "_read"] = "id-RETURN"
    assert "invalid_ai_resume" in voice.check_events(KEY, receipt, False)


def test_completed_work_even_when_read_matches(receipt):
    for role in ("open_work", "work"):
        by_role(receipt)[role]["status"] = "COMPLETED"
    assert "invalid_handback_context" in voice.check_events(KEY, receipt, False)


def test_duplicate_stage_with_different_id(receipt):
    receipt["events"].append(dict(by_role(receipt)["work"], event_id="other", sequence=19))
    assert "duplicate_work" in voice.check_events(KEY, receipt, False)


def test_009_still_requires_media(tmp_path):
    bundle(tmp_path)
    key = "UCV-AT-009"
    data = json.loads((tmp_path / f"{key}.json").read_text())
    assert voice.check_events(key, data, False) == []
    for event in data["events"]:
        event["channel"] = "line"
        del event["media_source"]
    assert "missing_voice" in voice.check_events(key, data, False)
