"""UCV-AT-003 以完整十九列合成收據執行正式 CLI，不連線到供應商。"""
import json

import pytest

from voice_evidence_test import bundle, run, write

KEY = "UCV-AT-003"


@pytest.fixture
def events(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())["events"]


def check(tmp_path, events, code=1):
    path = tmp_path / f"{KEY}.json"
    write(path, dict(json.loads(path.read_text()), events=events))
    report = run(tmp_path / "rows.json", code)
    assert report["structure_complete"] is (code == 0)
    assert len(report["structurally_valid"]) == 19 - code
    assert set(report["gaps"]) == ({KEY} if code else set())
    return report["gaps"].get(KEY, [])


def test_generic_channels_only(tmp_path, events):
    generic = json.loads((tmp_path / "UCV-AT-001.json").read_text())["events"]
    for event in generic:
        for field in ("tenant_id", "thread_id", "case_id", "operation_ref"):
            event[field] = events[0][field]
    assert "missing_phone_quote" in check(tmp_path, generic)
