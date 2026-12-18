"""FV1-ACCEPT-DEV-3：僅用暫存合成日誌測試 FV1-ACCEPT 離線稽核。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
try:
    from scripts import full_v1_evidence as evidence
finally:
    sys.path.pop(0)

SHA = "a" * 40


@pytest.fixture
def copies(tmp_path):
    cases = ["tests/probe.py::test_first", "tests/probe.py::test_second"]
    raw = ("##[group]Run actions/checkout@v4\n"
           "[command]/usr/bin/git log -1 --format='%H'\n"
           f"'{SHA}'\n##[endgroup]\n"
           f"{cases[0]} PASSED\n{cases[1]} PASSED\n").encode()
    rows = []
    for case, name, (key, spec) in zip(cases, ("one.log", "two.txt"), evidence.read_matrix().items()):
        (tmp_path / name).write_bytes(raw)
        rows.append(dict(id=key, case=case, candidate_sha=SHA, expected=spec["expected"],
                         observed="ok", entry="probe", environment="mock", data_source="fixture",
                         status="passed", receipt=name, run_id="100", run_attempt=1, job="offline"))
    return rows


@pytest.mark.parametrize("entry", ["audit", "cli"])
@pytest.mark.parametrize("field,value", [("run_id", "101"), ("run_attempt", 2), ("job", "other")])
def test_conflicting_copies(tmp_path, copies, field, value, entry):
    copies[1][field] = value
    if entry == "audit":
        report = evidence.audit(copies, SHA, tmp_path, evidence.read_matrix())
    else:
        manifest = tmp_path / "rows.json"
        manifest.write_text(json.dumps(copies), encoding="utf-8")
        result = subprocess.run([sys.executable, evidence.__file__, SHA, manifest],
                                capture_output=True, text=True)
        assert result.returncode == 1, result.stderr
        report = json.loads(result.stdout)
    assert report["counts"]["passed"] == 0
    assert report["raw_receipts"] == []
    gaps = {gap["id"]: gap for gap in report["gaps"]}
    for row in copies:
        assert gaps[row["id"]]["status"] == "not_run"
        assert gaps[row["id"]]["issues"] == ["conflicting_receipt_binding"]


def test_consistent_copies_require_distinct_cases(tmp_path, copies):
    copies[1].update(run_attempt="1", job=" offline ")
    matrix = evidence.read_matrix()
    assert evidence.audit(copies, SHA, tmp_path, matrix)["counts"]["passed"] == 2
    copies[1]["case"] = copies[0]["case"]
    report = evidence.audit(copies, SHA, tmp_path, matrix)
    assert report["counts"]["passed"] == 0
    assert [g["issues"] for g in report["gaps"][:2]] == [["duplicate_case"]] * 2


def test_distinct_bytes_with_same_parsed_results(tmp_path, copies):
    second = tmp_path / copies[1]["receipt"]
    second.write_bytes(second.read_bytes().replace(b"\n", b"\r\n"))
    copies[1]["run_attempt"] = 2
    report = evidence.audit(copies, SHA, tmp_path, evidence.read_matrix())
    assert report["counts"]["passed"] == 2
    assert len({r["raw_sha256"] for r in report["raw_receipts"]}) == 2


def test_outside_copy_cannot_conflict(tmp_path, copies):
    directory = tmp_path / "manifest"
    directory.mkdir()
    (tmp_path / "one.log").rename(directory / "one.log")
    copies[1].update(receipt="../two.txt", job="other")
    report = evidence.audit(copies, SHA, directory, evidence.read_matrix())
    assert report["counts"]["passed"] == 1
    assert report["gaps"][0]["issues"] == ["invalid_receipt_path"]
