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
