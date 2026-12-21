"""FV1-ACCEPT-DEV-15 使用隔離的正式 CLI 與六十列合成證據。"""
import json
import subprocess
import sys

import pytest

from test_full_v1_evidence import SHA, evidence, sample, write  # noqa: F401
from test_traceability_index_duplicates import isolated  # noqa: F401


def run_with_extra(tmp_path, isolated, sample, target, value):
    _, index, script = isolated
    rows, receipt = sample
    owners = json.loads(index.read_bytes())
    document = {"manifest": rows[0], "index": owners, "receipt": receipt}[target]
    document["extra"] = value
    manifest = tmp_path / "rows.json"
    write(manifest, rows)
    write(index, owners)
    write(tmp_path / "run.json", receipt)
    return subprocess.run([sys.executable, script, SHA, manifest], cwd=tmp_path,
                          capture_output=True, text=True)


@pytest.mark.parametrize("target", ["manifest", "index", "receipt"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_invalid_constant(tmp_path, isolated, sample, target, nested, token):
    # sample 的 write 使用 json.dumps，會把這三個浮點值寫成未加引號的常數。
    value = float(token)
    if nested:
        value = [{"metric": value}]
    result = run_with_extra(tmp_path, isolated, sample, target, value)
    if target != "receipt":
        assert result.returncode == 2
        assert not result.stdout
        assert "invalid_json_constant" in result.stderr
        return

    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert not report["complete"] and report["counts"]["passed"] == 3
    assert len(report["gaps"]) == len(evidence.read_matrix()) - 3
    assert [row["id"] for row in report["rows"]] == [row["id"] for row in sample[0]]
    for row in report["rows"]:
        if row["id"] in {"V1-AT-047", "V1-AT-059", "V1-AT-060"}:
            assert row["status"] == "passed" and not row["issues"]
            if row["id"] == "V1-AT-059":
                assert row["evidence"]["run_id"] == "synthetic-2"
        else:
            assert row["status"] == "not_run"
            assert row["issues"] == ["invalid_json_constant"]
            assert "evidence" not in row and "manifest_row_sha256" not in row


@pytest.mark.parametrize("target", ["manifest", "index", "receipt"])
def test_valid_values(tmp_path, isolated, sample, target):
    values = ["NaN", "Infinity", "-Infinity", 0, -7, 1.25, 2e100]
    result = run_with_extra(tmp_path, isolated, sample, target, values)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["complete"] and report["counts"]["passed"] == len(evidence.read_matrix())
