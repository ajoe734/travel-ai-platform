"""FV1-ACCEPT-DEV-5 僅驗證合成 JSON 收據與清單的逐列綁定。"""
import json

import pytest

from test_full_v1_evidence import audit, evidence, run, sample, write  # noqa: F401


def test_run_id_conflict(tmp_path, sample):
    rows, receipt = sample
    assert receipt["run_id"] == "synthetic-1"
    rows[0]["run_id"] = "synthetic-2"
    report = audit(tmp_path, rows)
    cli = run(tmp_path, rows)
    assert json.loads(cli.stdout) == report
    assert cli.returncode == 1, cli.stderr
    assert not report["complete"] and report["counts"]["passed"] == len(evidence.read_matrix()) - 1
    assert [(g["id"], g["status"], g["issues"]) for g in report["gaps"]] == [
        ("V1-AT-001", "not_run", ["run_id_mismatch"])]


def test_optional_fields_and_normalization(tmp_path, sample):
    rows, receipt = sample
    rows[0].update(run_id=" synthetic-1 ", run_attempt=1, job="build")
    assert audit(tmp_path, rows)["complete"]  # 收據未指定 attempt、job
    receipt.update(run_attempt="1", job=" build ")
    write(tmp_path / "run.json", receipt)
    report = audit(tmp_path, rows)  # 其餘列未指定任何識別
    assert report["complete"] and not report["raw_receipts"]


@pytest.mark.parametrize("reverse", [False, True])
def test_shared_receipt_checks_each_row(tmp_path, sample, reverse):
    rows, receipt = sample
    receipt.update(run_attempt=1, job="build")
    write(tmp_path / "run.json", receipt)
    rows[0].update(run_attempt=2, job="test")
    rows[1].update(run_attempt="1", job="build")
    rows[2].update(run_attempt=True)
    rows[3].update(job="test")
    if reverse:
        rows.reverse()
    report = audit(tmp_path, rows)
    assert report["counts"]["passed"] == len(evidence.read_matrix()) - 3 and not report["raw_receipts"]
    assert {g["id"]: g["issues"] for g in report["gaps"]} == {
        "V1-AT-001": ["run_attempt_mismatch", "job_mismatch"],
        "V1-AT-003": ["run_attempt_mismatch"],
        "V1-AT-004": ["job_mismatch"],
    }
