"""VOICE-E2E-TRAVEL-01 接回 UCV-AT-001。十九列皆為去識別合成收據。"""
import json
from uuid import uuid4

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import SHA, bundle, run, write

KEY = "UCV-AT-001"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def check(tmp_path, receipt, *, valid=False, cli=False):
    write(tmp_path / f"{KEY}.json", receipt)
    manifest = tmp_path / "rows.json"
    report = voice.verify(SHA, manifest)
    if cli:
        assert run(manifest, int(not valid)) == report
    assert report["external_acceptance"] == "external_pending"
    assert report["structure_complete"] is valid
    assert len(report["structurally_valid"]) == (19 if valid else 18)
    assert set(report["gaps"]) == (set() if valid else {KEY})
    return report["gaps"].get(KEY, [])


def test_generic_channels_only(tmp_path, receipt):
    links = {k: receipt[k] for k in voice.LINKS}
    receipt["events"] = [
        dict(links, channel="line", channel_session_id="text", event_id="e1", owner_epoch=1),
        dict(links, channel="phone", channel_session_id="voice", event_id="e2",
             owner_epoch=2, media_source="pstn"),
    ]
    gaps = check(tmp_path, receipt, cli=True)
    assert {"missing_INBOUND_MESSAGE", "missing_TRANSCRIPT", "missing_AI_RESPONSE"} <= set(gaps)


def test_thread_order_and_live_grant_after_challenge_window(tmp_path, receipt):
    line, call, reply = receipt["events"]
    reply["read_at"] = "2026-12-20T16:59:59.9999999+08:00"
    receipt["events"] = [reply, line, call]
    check(tmp_path, receipt, valid=True, cli=True)


@pytest.mark.parametrize("index", range(3))
def test_exactly_one_complete_event(tmp_path, receipt, index):
    events = receipt["events"]
    event = events.pop(index)
    assert "missing_" + event["event_type"] in check(tmp_path, receipt)
    events.extend([event, event])
    assert "duplicate_" + event["event_type"] in check(tmp_path, receipt)
    events.pop()
    for key in list(event):
        value = event.pop(key)
        check(tmp_path, receipt)
        event[key] = value


@pytest.mark.parametrize("index", [0, 1])
def test_both_current_grants_required(tmp_path, receipt, index):
    link = receipt["events"][index]["identity_link"]
    for key in list(link):
        value = link.pop(key)
        check(tmp_path, receipt)
        link[key] = value
    for key in (*voice.LINK_BINDING, "evidence_ref", "proof_id"):
        original = link[key]
        link[key] = str(uuid4())
        assert "invalid_continuation_identity" in check(tmp_path, receipt)
        link[key] = original


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(("field", "value"), [
    ("status", "UNVERIFIED"), ("status", "REVOKED"), ("revoked_at", "2026-12-20T08:02:00Z"),
    ("revision", 3), ("method", "CALLER_ID"), ("proof_id", "private text"),
    ("verified_at", None), ("issued_at", "2026-12-20T08:01:01Z"),
    ("verified_at", "2026-12-20T08:05:00Z"), ("expires_at", "2026-12-20T16:15:00+08:00"),
    ("challenge_expiry", "2026-12-20T08:05:00"), ("otp", "redacted"),
])
def test_invalid_identity(tmp_path, receipt, index, field, value):
    receipt["events"][index]["identity_link"][field] = value
    assert "invalid_continuation_identity" in check(tmp_path, receipt)


@pytest.mark.parametrize(("index", "field", "value"), [
    (0, "channel", "web"), (0, "confirmed", 1), (0, "confirmed", False),
    (0, "retention", "DELETED"), (0, "visibility", "internal"), (0, "demand_revision", 4),
    (0, "sequence", 5), (0, "sequence", True), (0, "owner_epoch", 2),
    (1, "sequence", 1), (1, "sequence", 6), (1, "demand_revision", 2),
    (1, "session_status", "CLOSED"), (1, "voice_status", "DISCONNECTED"),
    (1, "provider_receipt_ref", "foreign"), (1, "identity_link", []),
    (2, "thread_revision", 4), (2, "thread_revision", 6), (2, "sequence", 5),
    (2, "lease_expires_at", "2026-12-20T08:15:00Z"), (2, "owner_id", str(uuid4())),
    (2, "owner_state", "HUMAN_ACTIVE"), (2, "demand_revision", True), (2, "demand_revision", 4),
    (2, "asked_again", True), (2, "asked_again", 0), (2, "latest_events", []),
    (2, "read_at", "2026-12-20T08:00:00Z"), (2, "read_at", []),
    (2, "read_at", "2026-12-20T09:00:00Z"), (2, "negative_result_ref", "foreign"),
    (2, "api_log_ref", "foreign"), (2, "transcript", "redacted"),
])
def test_wrong_result(tmp_path, receipt, index, field, value):
    receipt["events"][index][field] = value
    check(tmp_path, receipt)


@pytest.mark.parametrize("field", [
    *voice.LINK_BINDING, "operation_ref", "causation_id", "used_demand_ref",
])
def test_foreign_reply(tmp_path, receipt, field):
    receipt["events"][2][field] = str(uuid4())
    check(tmp_path, receipt)


@pytest.mark.parametrize("field", ["subject_id", "resource_id", "tenant_id", "thread_id", "case_id"])
def test_consistently_rebound_line_source(tmp_path, receipt, field):
    line = receipt["events"][0]
    line[field] = line["identity_link"][field] = str(uuid4())
    check(tmp_path, receipt)


def test_reused_proof_and_wrong_context_order(tmp_path, receipt):
    line, call, reply = receipt["events"]
    reply["latest_events"].reverse()
    assert "invalid_continuation_chain" in check(tmp_path, receipt)
    reply["latest_events"].reverse()
    proof = line["identity_link"]["proof_id"]
    call["identity_link"].update(proof_id=proof, evidence_ref=proof)
    assert "reused_continuation_ref" in check(tmp_path, receipt)
