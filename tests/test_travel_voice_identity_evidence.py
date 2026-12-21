"""VOICE-E2E-TRAVEL-01 接回 UCV-AT-004，僅使用去識別合成收據。"""
import json

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-004"


def test_generic_line_event_is_not_identity_evidence(tmp_path):
    path = bundle(tmp_path)
    target = tmp_path / f"{KEY}.json"
    data = json.loads(target.read_text())
    links = {name: data[name] for name in voice.LINKS}
    data["events"] = [dict(links, channel="line", channel_session_id="text", event_id="e1", owner_epoch=1)]
    data["refs"] = {name: "ref-" + name for name in voice.UCV_REFS}
    write(target, data)
    report = run(path, 1)
    assert KEY not in report["structurally_valid"]
    assert {"missing_PHONE", "missing_EMAIL"} <= set(report["gaps"][KEY])


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path, simulated=True)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def check_cli(tmp_path, receipt):
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", 1)
    assert report["mode"] == "simulation"
    return report


def test_independent_pairs_in_any_order_remain_simulation(tmp_path, receipt):
    receipt["events"].reverse()
    report = check_cli(tmp_path, receipt)
    assert report["structure_complete"] and KEY in report["structurally_valid"]


@pytest.mark.parametrize("index", range(4))
def test_every_event_and_field_is_required(receipt, index):
    events = receipt["events"]
    event = events.pop(index)
    assert voice.check_events(KEY, receipt, True)
    events.extend([event, event])
    assert voice.check_events(KEY, receipt, True)
    events.pop()
    for field in list(event):
        value = event.pop(field)
        assert voice.check_events(KEY, receipt, True), field
        event[field] = value
    assert voice.check_events(KEY, receipt, True) == []


@pytest.mark.parametrize("index", [1, 3])
@pytest.mark.parametrize("field,value", [
    ("identity_merged", True), ("identity_merged", 0), ("continuation", {}),
    ("private_order_disclosed", True), ("internal_data_disclosed", True),
    ("verified_at", "2026-12-21T12:00:00Z"), ("evidence_ref", "proof"),
    ("outcome", "DUPLICATE"), ("challenge_state", "VERIFIED"),
    ("tenant_id", "other"), ("negative_result_ref", "unrelated"),
    ("denials", {}), ("order_ids", []), ("internal_note", "synthetic"),
])
def test_cli_rejects_conflicting_or_missing_denials(tmp_path, receipt, index, field, value):
    receipt["events"][index][field] = value
    report = check_cli(tmp_path, receipt)
    assert KEY in report["gaps"] and KEY not in report["structurally_valid"]


@pytest.mark.parametrize("index", [1, 3])
def test_each_private_access_and_binding(receipt, index):
    events = receipt["events"]
    decision, other = events[index], events[4 - index]
    denials = decision["denials"]
    for access in ("ORDER", "PAYMENT", "ADDRESS", "RECORDING", "INTERNAL_NOTE"):
        result = denials.pop(access)
        assert voice.check_events(KEY, receipt, True), access
        denials[access] = "ALLOWED"
        assert voice.check_events(KEY, receipt, True), access
        denials[access] = result
    for field in ("source_event_id", "subject_id", "conversation_id", "channel_identity_id",
                  "challenge_id", "channel_session_id", "contact_kind"):
        original = decision[field]
        decision[field] = other[field]
        assert voice.check_events(KEY, receipt, True), field
        decision[field] = original
    for field, value in (("channel", "web"), ("owner_epoch", 2), ("case_id", "foreign"),
                         ("thread_id", "foreign"), ("operation_ref", "foreign")):
        original = decision[field]
        decision[field] = value
        assert voice.check_events(KEY, receipt, True), field
        decision[field] = original
    assert voice.check_events(KEY, receipt, True) == []


@pytest.mark.parametrize("value", ["0000000000", "synthetic@example.invalid", None, [], {}])
def test_matching_raw_or_malformed_values_are_not_tokens(tmp_path, receipt, value):
    receipt["events"][0].update(contact_ref=value, matched_contact_ref=value)
    receipt["events"][2].update(contact_ref=value, matched_contact_ref=value)
    report = check_cli(tmp_path, receipt)
    assert {"invalid_identity_token_PHONE", "invalid_identity_token_EMAIL"} <= set(report["gaps"][KEY])


def test_contact_mismatch_and_reused_session(tmp_path, receipt):
    phone, _, email, decision = receipt["events"]
    phone["matched_contact_ref"] = email["contact_ref"]
    email["channel_session_id"] = decision["channel_session_id"] = phone["channel_session_id"]
    report = check_cli(tmp_path, receipt)
    assert {"invalid_identity_binding_PHONE", "reused_identity_token_EMAIL"} <= set(report["gaps"][KEY])


def test_decisions_must_match_receipt_refs(tmp_path, receipt):
    refs = receipt["refs"]
    refs["phone_decision"], refs["email_decision"] = refs["email_decision"], refs["phone_decision"]
    report = check_cli(tmp_path, receipt)
    assert {"invalid_identity_binding_PHONE", "invalid_identity_binding_EMAIL"} <= set(report["gaps"][KEY])


def test_generic_event_cannot_supplement_valid_pairs(tmp_path, receipt):
    links = {name: receipt[name] for name in voice.LINKS}
    receipt["events"].append(dict(links, channel="line", channel_session_id="text", event_id="e1", owner_epoch=1))
    assert "events[4].invalid_identity_event" in check_cli(tmp_path, receipt)["gaps"][KEY]


def test_relabelled_api_log_is_not_negative_evidence(tmp_path, receipt):
    refs = receipt["refs"]
    refs["negative_result"] = refs["api_log"]
    for event in receipt["events"][1::2]:
        event["negative_result_ref"] = refs["api_log"]
    assert "invalid_identity_ref_negative_result" in check_cli(tmp_path, receipt)["gaps"][KEY]
