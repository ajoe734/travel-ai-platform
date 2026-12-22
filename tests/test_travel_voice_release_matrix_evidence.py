"""VOICE-E2E-TRAVEL-01 接回 release_matrix。合成資料只驗證離線結構。"""
import json

import pytest

from voice_evidence_test import bundle, run, write


@pytest.mark.parametrize("ref", ["v1", "ucv"])
def test_unresolved_matrix_reference(tmp_path, ref):
    path = bundle(tmp_path)
    receipt = tmp_path / "release_matrix.json"
    data = json.loads(receipt.read_text())
    data["refs"][ref] = f"missing-{ref}-matrix"
    write(receipt, data)
    assert f"missing_{ref}_matrix" in run(path, 1)["gaps"]["release_matrix"]
