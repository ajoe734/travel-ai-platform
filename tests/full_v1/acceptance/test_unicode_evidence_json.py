"""FV1-ACCEPT-CROSS-DEV-8 以合成收據驗證正式 CLI 的 UTF-8 報告。"""
import hashlib
import json
import subprocess
import sys

import pytest

from test_full_v1_evidence import SHA, TOTAL, evidence, sample, write  # noqa: F401
from test_traceability_index_duplicates import isolated  # noqa: F401


def cli(tmp_path, rows, script=evidence.__file__):
    manifest = tmp_path / "rows.json"
    manifest.write_bytes(json.dumps(rows, ensure_ascii=True).encode("ascii"))
    return subprocess.run([sys.executable, script, SHA, manifest], cwd=tmp_path,
                          capture_output=True)


@pytest.mark.parametrize("char", ["\ud800", "\udcff"])
@pytest.mark.parametrize("filename", ["run.json", "supplier.json"])
@pytest.mark.parametrize("field", ["job", "nested_key", "nested_value"])
def test_invalid_receipt(tmp_path, sample, char, filename, field):
    rows, _ = sample
    baseline = cli(tmp_path, rows)
    assert baseline.returncode == 0
    original = json.loads(baseline.stdout.decode("utf-8"))
    path = tmp_path / filename
    receipt = json.loads(path.read_bytes())
    if field == "job":
        receipt["job"] = char
    elif field == "nested_key":
        receipt["extra"] = [{char: "private-marker"}]
    else:
        receipt["extra"] = [{"private-marker": [char]}]
    raw = json.dumps(receipt, ensure_ascii=True).encode("ascii")
    path.write_bytes(raw)

    result = cli(tmp_path, rows)
    report = json.loads(result.stdout.decode("utf-8"))
    assert result.returncode == 1 and not result.stderr
    assert not report["complete"] and not report["errors"]
    assert len(report["rows"]) == TOTAL == 72
    affected = [row["id"] for row in rows if row["receipt"] == filename]
    assert [gap["id"] for gap in report["gaps"]] == affected
    assert report["counts"] == {**original["counts"], "not_run": len(affected),
                                "passed": TOTAL - len(affected)}
    for before, after in zip(original["rows"], report["rows"], strict=True):
        assert after["id"] == before["id"]
        if after["id"] in affected:
            assert after["status"] == "not_run"
            assert after["issues"] == ["invalid_json_unicode"]
            assert "evidence" not in after and "manifest_row_sha256" not in after
        else:
            assert after == before
    assert path.read_bytes() == raw


@pytest.mark.parametrize("char", ["\ud800", "\udcff"])
@pytest.mark.parametrize("target", ["manifest", "index"])
def test_invalid_input(tmp_path, sample, isolated, char, target):
    rows, _ = sample
    _, index, script = isolated
    marker = "private-marker" + char
    if target == "manifest":
        rows[0]["id"] = marker
    else:
        document = json.loads(index.read_bytes())
        document["acceptance"]["V1-AT-001"]["tasks"].append(marker)
        index.write_bytes(json.dumps(document, ensure_ascii=True).encode("ascii"))
    result = cli(tmp_path, rows, script)
    assert result.returncode == 2 and not result.stdout
    error = result.stderr.decode("utf-8")
    assert error.endswith("error: invalid_json_unicode\n")
    assert "private-marker" not in error and "Traceback" not in error


@pytest.mark.parametrize("escaped", [True, False])
def test_valid_unicode(tmp_path, sample, isolated, escaped):
    rows, receipt = sample
    _, index, script = isolated
    job = "臺灣旅程🚆"
    document = json.loads(index.read_bytes())
    document["acceptance"]["V1-AT-001"]["tasks"].append(job)
    write(index, document)
    rows[0]["job"] = receipt["job"] = job
    raw = json.dumps(receipt, ensure_ascii=escaped).encode("utf-8")
    path = tmp_path / "run.json"
    path.write_bytes(raw)
    result = cli(tmp_path, rows, script)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.decode("utf-8"))
    assert report["complete"] and report["counts"]["passed"] == TOTAL
    first = report["rows"][0]
    assert first["tasks"][-1] == first["evidence"]["job"] == job
    assert path.read_bytes() == raw
    assert first["evidence"]["raw_sha256"] == hashlib.sha256(raw).hexdigest()
    claim = json.dumps(rows[0], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    assert first["manifest_row_sha256"] == hashlib.sha256(claim.encode("utf-8")).hexdigest()
