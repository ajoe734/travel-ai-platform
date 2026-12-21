"""VOICE-E2E-TRAVEL-01 的 canary_recovery 離線驗收，僅用合成收據。"""
import json

import pytest

from voice_evidence_test import bundle, run, write


KEY = "canary_recovery"


def test_reference_alone_is_incomplete(tmp_path):
    path = bundle(tmp_path)
    rows = json.loads(path.read_text())
    row = next(item for item in rows if item["id"] == KEY)
    row.pop("deployment_inventory", None)
    write(path, rows)
    receipt = tmp_path / row["receipt"]
    data = json.loads(receipt.read_text())
    assert data["refs"]["retirement_decision"]
    for field in ("retirement_decision", "assessment_id", "snapshots"):
        data.pop(field, None)
    write(receipt, data)
    assert "missing_retirement_decision" in run(path, 1)["gaps"][KEY]
