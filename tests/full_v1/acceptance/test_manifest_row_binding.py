"""使用合成清單與收據核對正式報告的逐列摘要。"""
import hashlib
import json

from test_evidence_row_trace import mixed
from test_full_v1_evidence import SHA, audit, evidence, run, sample, write  # noqa: F401


def test_observed_only(tmp_path, sample):
    rows, _, _ = mixed(tmp_path, sample)
    before = run(tmp_path, rows)
    rows[0]["observed"] = "敏感觀察-marker"
    after = run(tmp_path, rows)
    assert before.returncode == after.returncode == 0
    first, second = (json.loads(p.stdout) for p in (before, after))
    assert first["rows"][0]["evidence"] == second["rows"][0]["evidence"]
    assert before.stdout != after.stdout
    assert first["rows"][0].pop("manifest_row_sha256") != second["rows"][0].pop("manifest_row_sha256")
    assert first == second
