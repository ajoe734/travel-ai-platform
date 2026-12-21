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
