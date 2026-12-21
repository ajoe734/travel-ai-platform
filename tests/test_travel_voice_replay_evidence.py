"""VOICE-E2E-TRAVEL-01 接回 UCV-AT-011。僅檢查去識別收據，未連接渠道。"""
import json

import pytest

from scripts import verify_travel_voice as voice
from voice_evidence_test import SHA, bundle, run, write

KEY = "UCV-AT-011"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def test_ordinary_channels_are_not_replay(tmp_path, receipt):
    links = {key: receipt[key] for key in voice.LINKS}
    receipt["events"] = [
        dict(links, channel=channel, channel_session_id=channel, event_id=str(index), owner_epoch=1)
        for index, channel in enumerate(("line", "web"))
    ]
    write(tmp_path / f"{KEY}.json", receipt)
    issues = voice.check_events(KEY, receipt, False)
    report = voice.verify(SHA, tmp_path / "rows.json")
    cli = run(tmp_path / "rows.json", 1)
    assert report == cli
    assert not report["structure_complete"] and report["gaps"] == {KEY: issues}
    assert {"missing_CREATED", "missing_DUPLICATE", "missing_INBOUND_MESSAGE",
            "missing_cross_channel_replay", "missing_TOOL_RECEIPT",
            "missing_AI_RESPONSE", "missing_Conversation.DeliveryAttemptStarted",
            "missing_Conversation.DeliveryAttemptRecorded"} <= set(issues)
