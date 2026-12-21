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
