"""FV1-ACCEPT-DEV-8 的合成清單、JSON 收據及原始日誌。"""
import json

import pytest

from test_ci_receipt_import import CANDIDATE, log_text, rows_for, write_log
from test_full_v1_evidence import audit, evidence, run, sample, write  # noqa: F401


@pytest.mark.parametrize("side", ["row", "receipt"])
@pytest.mark.parametrize("field,value", [
    ("run_attempt", True), ("run_attempt", False), ("run_attempt", 0),
    ("run_attempt", -1), ("run_attempt", "01"), ("run_attempt", 1.5),
    ("run_attempt", None), ("job", " \t"), ("job", 7), ("job", None),
])
def test_invalid_binding_only_affects_references(tmp_path, sample, side, field, value):
    rows, receipt = sample
    if side == "row":
        rows[0][field] = value
        affected = {"V1-AT-001"}
    else:
        receipt[field] = value
        write(tmp_path / "run.json", receipt)
        affected = {row["id"] for row in rows if row["receipt"] == "run.json"}
        assert len(affected) == len(evidence.read_matrix()) - 3

    report = audit(tmp_path, rows)
    assert audit(tmp_path, rows[::-1]) == report
    assert not report["complete"] and not report["errors"]
    assert report["counts"]["passed"] == len(evidence.read_matrix()) - len(affected)
    assert report["counts"]["not_run"] == len(affected)
    assert {g["id"]: (g["status"], g["issues"]) for g in report["gaps"]} == {
        key: ("not_run", [f"{field}_mismatch"]) for key in affected}
    if value is True:
        cli = run(tmp_path, rows)
        assert cli.returncode == 1, cli.stderr
        assert json.loads(cli.stdout) == report


@pytest.mark.parametrize("side", ["row", "receipt", "neither"])
@pytest.mark.parametrize("attempt", [2, " 12 "])
def test_valid_optional_binding(tmp_path, sample, side, attempt):
    rows, receipt = sample
    if side != "neither":
        target = rows[0] if side == "row" else receipt
        target.update(run_attempt=attempt, job=" build ")
    write(tmp_path / "run.json", receipt)
    assert audit(tmp_path, rows)["complete"]


def test_raw_log_still_requires_job(tmp_path):
    write_log(tmp_path, log_text(CANDIDATE))
    rows = rows_for(CANDIDATE)
    del rows[0]["job"]
    cli = run(tmp_path, rows, CANDIDATE)
    assert cli.returncode == 1, cli.stderr
    report = json.loads(cli.stdout)
    assert report["counts"]["passed"] == 1
    assert report["gaps"][0]["id"] == "V1-AT-001"
    assert report["gaps"][0]["issues"] == ["missing_job"]
    assert report["raw_receipts"][0]["cases"] == [
        {"id": rows[1]["id"], "case": rows[1]["case"]}]
