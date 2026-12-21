"""FV1-ACCEPT-DEV-13 僅測試合成 JSON 收據的工作歸屬。"""
import json

import pytest

from test_full_v1_evidence import audit, evidence, run, sample, write  # noqa: F401


def test_conflicting_jobs(tmp_path, sample):
    rows, receipt = sample
    assert "job" not in receipt
    rows[0]["job"], rows[1]["job"] = "unit", "integration"
    report = audit(tmp_path, rows)
    for order in (rows, rows[::-1]):
        assert audit(tmp_path, order) == report
        cli = run(tmp_path, order)
        assert cli.returncode == 1, cli.stderr
        assert json.loads(cli.stdout) == report
    assert not report["complete"] and report["counts"]["passed"] == len(evidence.read_matrix()) - 2
    assert [(g["id"], g["status"], g["issues"]) for g in report["gaps"]] == [
        ("V1-AT-001", "not_run", ["conflicting_job"]),
        ("V1-AT-002", "not_run", ["conflicting_job"])]
    for result in report["rows"][:2]:
        assert "evidence" not in result and "manifest_row_sha256" not in result
    assert "job" not in report["rows"][2]["evidence"]


def test_equivalent_jobs_and_independent_files(tmp_path, sample):
    rows, receipt = sample
    # This is an independent receipt, rather than a byte-identical duplicate
    # claiming a conflicting job for the same execution.
    write(tmp_path / "other.json", dict(receipt, run_id="synthetic-3"))
    rows[0]["job"], rows[1]["job"] = " unit ", "unit"
    rows[2].update(receipt="other.json", job="integration")
    report = audit(tmp_path, rows)
    assert report["complete"]
    assert [r["evidence"].get("job") for r in report["rows"][:4]] == [
        "unit", "unit", "integration", None]


@pytest.mark.parametrize("invalid", [None, "  ", True, 12, []])
def test_invalid_job_is_local(tmp_path, sample, invalid):
    rows, _ = sample
    rows[0]["job"], rows[1]["job"] = invalid, "unit"
    report = audit(tmp_path, rows)
    assert report["counts"]["passed"] == len(evidence.read_matrix()) - 1
    assert report["rows"][0]["issues"] == ["job_mismatch"]
    assert report["rows"][1]["evidence"]["job"] == "unit"


def test_explicit_receipt_job(tmp_path, sample):
    rows, receipt = sample
    write(tmp_path / "run.json", dict(receipt, job=" unit "))
    rows[0]["job"], rows[1]["job"] = "integration", "unit"
    report = audit(tmp_path, rows)
    assert report["counts"]["passed"] == len(evidence.read_matrix()) - 1
    assert report["rows"][0]["issues"] == ["job_mismatch"]
    assert all(r["evidence"]["job"] == "unit" for r in report["rows"][1:3])


def test_alias_and_attempt_conflicts_are_independent(tmp_path, sample):
    rows, _ = sample
    (tmp_path / "alias.json").symlink_to("run.json")
    rows[0].update(job="unit", run_attempt=1)
    rows[1].update(receipt="alias.json", job="integration")
    rows[2]["run_attempt"] = 2
    report = audit(tmp_path, rows)
    assert audit(tmp_path, rows[::-1]) == report
    assert [g["issues"] for g in report["gaps"]] == [
        ["conflicting_run_attempt", "conflicting_job"],
        ["conflicting_job"], ["conflicting_run_attempt"]]
