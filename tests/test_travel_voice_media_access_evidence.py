"""VOICE-E2E-TRAVEL-01 接回 UCV-AT-009，僅驗證合成收據結構。"""
import json

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-009"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def rejected(tmp_path, receipt):
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", 1)
    assert not report["structure_complete"]
    assert KEY not in report["structurally_valid"]
    assert set(report["gaps"]) == {KEY}
    assert len(report["structurally_valid"]) == 18
    assert "sensitive-sample" not in json.dumps(report)
    return report["gaps"][KEY]


def test_generic_channels_do_not_prove_media_access(tmp_path, receipt):
    links = {key: receipt[key] for key in voice.LINKS}
    receipt["events"] = [
        dict(links, channel="line", channel_session_id="text", event_id="e1", owner_epoch=1),
        dict(links, channel="phone", channel_session_id="voice", event_id="e2",
             owner_epoch=2, media_source="pstn"),
    ]
    gaps = rejected(tmp_path, receipt)
    assert {"missing_transcript", "missing_audio_denial"} <= set(gaps)


@pytest.mark.parametrize("simulated", [True, False])
def test_projection_can_precede_source_in_file(tmp_path, simulated):
    path = bundle(tmp_path, simulated)
    target = tmp_path / f"{KEY}.json"
    data = json.loads(target.read_text())
    data["events"].reverse()
    for event in data["events"]:
        event.update(channel="webrtc", media_source="fixture" if simulated else "webrtc")
    write(target, data)
    report = run(path, int(simulated))
    assert report["structure_complete"] and KEY in report["structurally_valid"]
    assert report["external_acceptance"] == "external_pending"


@pytest.mark.parametrize("index", [0, 1])
def test_each_role_required_once(tmp_path, receipt, index):
    event = receipt["events"].pop(index)
    assert ("missing_transcript", "missing_audio_denial")[index] in rejected(tmp_path, receipt)
    receipt["events"].extend([event, dict(event, event_id="another")])
    assert "duplicate_" + event["event_type"] in rejected(tmp_path, receipt)


def test_no_optional_fields_even_when_null(receipt):
    source, projection = receipt["events"]
    for record in (source, projection, projection["viewer"], projection["recording_access"],
                   projection["audio"]):
        for field in list(record):
            value = record.pop(field)
            assert voice.check_events(KEY, receipt, False), field
            record[field] = value


@pytest.mark.parametrize("field,value", [
    ("tenant_id", "tenant-b"), ("thread_id", "other"), ("case_id", "other"),
    ("operation_ref", "other"), ("channel_session_id", "other"), ("channel", []),
    ("media_source", "sip_pbx"), ("owner_epoch", 3), ("event_type", {}),
    ("event_id", "unbound"), ("event_id", []), ("transcript_event_id", "other"),
    ("schema_version", "1.0"), ("aggregate_version", 2), ("aggregate_version", True),
    ("visibility", "internal"), ("retention", "METADATA_ONLY"),
    ("content_available", False), ("content_available", 1), ("content_ref", None),
    ("sequence", True), ("viewer.revoked", True), ("viewer.expired", True),
    ("viewer.viewer_kind", "CUSTOMER"), ("viewer", []), ("viewer.tenant_id", "tenant-b"), ("viewer.can_read", False),
    ("viewer.can_view_transcript", False), ("viewer.restricted", False),
    ("viewer.can_play_audio", True), ("viewer.audio_access_purpose", "CASE_REVIEW"),
    ("recording_access", None), ("recording_access.tenant_id", "tenant-b"),
    ("recording_access.session_id", "other"), ("recording_access.event_id", "other"),
    ("recording_access.recording_status", "DECLINED"), ("recording_access.retention", "EXPIRED"),
    ("recording_access.policy_permitted", False), ("recording_access.consent_valid", False),
    ("audio", "sensitive-sample"), ("audio.access_status", "PLAYABLE"),
    ("audio.access_status", "UNKNOWN"), ("audio.access_status", "CONSENT_REQUIRED"),
    ("audio.playable", True), ("audio.playable", 0), ("audio.audio_ref", "sensitive-sample"),
    ("audio.bytes", "sensitive-sample"), ("transcript", "sensitive-sample"),
    ("recording_access.audio_ref", "sensitive-sample"), ("viewer.raw", "sensitive-sample"),
])
def test_invalid_projection_still_reports_all_rows(tmp_path, receipt, field, value):
    target = receipt["events"][1]
    if "." in field:
        group, field = field.split(".")
        target = target[group]
    target[field] = value
    rejected(tmp_path, receipt)


@pytest.mark.parametrize("field,value", [
    ("sequence", 2), ("schema_version", "1.0"), ("aggregate_version", 0), ("aggregate_version", True),
    ("content_ref", "sensitive-sample"), ("visibility", "traveler_visible"),
    ("retention", "EXPIRED"), ("raw_audio", "sensitive-sample"),
])
def test_matching_invalid_source_is_insufficient(tmp_path, receipt, field, value):
    for event in receipt["events"]:
        event[field] = value
    rejected(tmp_path, receipt)


def test_wrong_candidate(tmp_path, receipt):
    receipt["candidate_sha"] = "b" * 40
    rejected(tmp_path, receipt)
