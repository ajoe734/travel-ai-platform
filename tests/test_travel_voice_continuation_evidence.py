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
