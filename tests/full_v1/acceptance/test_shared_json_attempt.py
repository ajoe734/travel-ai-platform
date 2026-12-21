"""FV1-ACCEPT-DEV-9 離線合成收據，僅驗證執行輪次判讀。"""
import json

import pytest

from test_full_v1_evidence import audit, evidence, run, sample, write  # noqa: F401


def test_conflicting_attempts(tmp_path, sample):
    rows, receipt = sample
    assert receipt["run_id"] == "synthetic-1" and "run_attempt" not in receipt
    rows[0]["run_attempt"], rows[1]["run_attempt"] = 1, 2
    report = audit(tmp_path, rows)
    for order in (rows, rows[::-1]):
        assert audit(tmp_path, order) == report
        cli = run(tmp_path, order)
        assert json.loads(cli.stdout) == report
        assert cli.returncode == 1, cli.stderr
    assert report["counts"]["passed"] == len(evidence.read_matrix()) - 2 and not report["raw_receipts"]
    assert [(g["id"], g["status"], g["issues"]) for g in report["gaps"]] == [
        ("V1-AT-001", "not_run", ["conflicting_run_attempt"]),
        ("V1-AT-002", "not_run", ["conflicting_run_attempt"])]


@pytest.mark.parametrize("attempt", [1, "1", " 1 "])
def test_equivalent_and_omitted_attempts(tmp_path, sample, attempt):
    rows, _ = sample
    rows[0]["run_attempt"], rows[1]["run_attempt"] = 1, attempt
    assert audit(tmp_path, rows)["complete"]


@pytest.mark.parametrize("invalid", [True, "01", 0, None])
def test_invalid_attempt_is_local(tmp_path, sample, invalid):
    rows, _ = sample
    rows[0]["run_attempt"], rows[1]["run_attempt"] = invalid, 2
    report = audit(tmp_path, rows)
    assert audit(tmp_path, rows[::-1]) == report
    assert report["counts"]["passed"] == len(evidence.read_matrix()) - 1
    assert [(g["id"], g["issues"]) for g in report["gaps"]] == [
        ("V1-AT-001", ["run_attempt_mismatch"])]


def test_resolved_path_and_independent_receipts(tmp_path, sample):
    rows, receipt = sample
    (tmp_path / "alias.json").symlink_to("run.json")
    # A separate receipt needs a distinct execution identity; copying the same
    # bytes would be a second claim about the original run, not independence.
    write(tmp_path / "other.json", dict(receipt, run_id="synthetic-3"))
    rows[0]["run_attempt"] = 1
    rows[1].update(receipt="alias.json", run_attempt="2")
    rows[2].update(receipt="other.json", run_attempt=3)
    rows[3]["run_attempt"] = "1"
    rows[4]["run_attempt"] = False
    next(row for row in rows if row["id"] == "V1-AT-059")["run_attempt"] = 4
    report = audit(tmp_path, rows)
    assert audit(tmp_path, rows[::-1]) == report
    assert report["counts"]["passed"] == len(evidence.read_matrix()) - 4
    assert {g["id"]: g["issues"] for g in report["gaps"]} == {
        "V1-AT-001": ["conflicting_run_attempt"],
        "V1-AT-002": ["conflicting_run_attempt"],
        "V1-AT-004": ["conflicting_run_attempt"],
        "V1-AT-005": ["run_attempt_mismatch"],
    }
