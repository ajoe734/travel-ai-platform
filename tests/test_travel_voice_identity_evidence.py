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
