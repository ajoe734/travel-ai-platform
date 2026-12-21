"""VOICE-E2E-TRAVEL-01 以正式離線 CLI 接回 UCV-AT-006，僅使用合成資料。"""
import json

import pytest

from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-006"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def check(tmp_path, receipt, code=1):
    write(tmp_path / f"{KEY}.json", receipt)
    report = run(tmp_path / "rows.json", code)
    assert report["structure_complete"] == (code == 0)
    assert set(report["gaps"]) == ({KEY} if code else set())
    return report["gaps"].get(KEY, [])


def test_original_line_phone_only(tmp_path, receipt):
    fields = ("tenant_id", "thread_id", "case_id", "operation_ref", "channel",
              "channel_session_id", "event_id", "owner_epoch", "media_source")
    receipt["events"] = [{k: e[k] for k in fields if k in e} for e in receipt["events"][:2]]
    assert "missing_TOOL_RECEIPT" in check(tmp_path, receipt)
