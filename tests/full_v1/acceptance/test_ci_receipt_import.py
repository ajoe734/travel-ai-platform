"""FV1-ACCEPT-DEV-2：CI 原始紀錄匯入的離線測試。紀錄為去識別化合成樣本，不代表業務實測。"""
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
try:
    from scripts import full_v1_evidence as evidence
finally:
    sys.path.pop(0)

CANDIDATE = "757d54da36fa25764064f15d7c8de757fdc9f731"
MERGE = "fd0450e26e71e9b98255d8b5cdd875ca092bcf66"
CASES = ["tests/test_flow.py::test_a", "tests/test_flow.py::test_b[x]"]
T = "2026-12-17T10:00:{:02}.1234567Z "


def checkout(sha, quoted=True):
    return ["##[group]Run actions/checkout@v4",
            "[command]/usr/bin/git log -1 --format='%H'",
            f"'{sha}'" if quoted else sha, "##[endgroup]"]


def log_text(sha, results=("PASSED", "PASSED"), extra=(), checkouts=None):
    lines = ["Current runner version: '2.0'"]
    for item in (checkouts if checkouts is not None else [sha]):
        lines += checkout(item) if item else ["no checkout here"]
    lines += ["============ test session starts ============"]
    lines += [f"{c} {r} [ 50%]" for c, r in zip(CASES, results)]
    lines += list(extra) + ["============ 2 passed in 0.1s ============"]
    return "\n".join(T.format(i % 60) + line for i, line in enumerate(lines)) + "\n"


def rows_for(sha, receipt="job.log", binding=True):
    matrix = evidence.read_matrix()
    rows = []
    for key, spec in matrix.items():
        rows.append(dict(id=key, candidate_sha=sha, case=f"tests/other.py::t[{key}]",
                         entry="e", environment="mock", data_source="fixture",
                         expected=spec["expected"], observed="ok", status="passed",
                         receipt=receipt))
    for row, case in zip(rows, CASES):
        row["case"] = case
    if binding:
        for row in rows[:2]:
            row.update(run_id="154315247571", run_attempt=1, job="acceptance")
    return rows


def audit(tmp_path, rows, sha=CANDIDATE):
    return evidence.audit(rows, sha, tmp_path, evidence.read_matrix())


def issues(report):
    return {g["id"]: g["issues"] for g in report["gaps"]}


def write_log(tmp_path, text, name="job.log"):
    (tmp_path / name).write_text(text, encoding="utf-8")


@pytest.mark.parametrize("sha", [CANDIDATE, MERGE])
def test_both_checkouts_bind_and_preserve_raw(tmp_path, sha):
    write_log(tmp_path, log_text(sha))
    before = (tmp_path / "job.log").read_bytes()
    report = audit(tmp_path, rows_for(sha), sha)
    assert report["counts"]["passed"] == 2
    got = issues(report)
    assert "V1-AT-001" not in got and "V1-AT-002" not in got
    raw = report["raw_receipts"][0]
    assert (raw["candidate_sha"], raw["run_id"], raw["run_attempt"], raw["job"]) == (
        sha, "154315247571", "1", "acceptance")
    assert raw["raw_sha256"] == hashlib.sha256(before).hexdigest()
    assert (tmp_path / "job.log").read_bytes() == before


def test_candidate_and_merge_logs_are_separate(tmp_path):
    write_log(tmp_path, log_text(MERGE))
    report = audit(tmp_path, rows_for(CANDIDATE))
    assert issues(report)["V1-AT-001"] == ["receipt_sha_mismatch"]
    assert report["counts"]["passed"] == 0


def test_missing_or_unverifiable_checkout(tmp_path):
    write_log(tmp_path, log_text(CANDIDATE, checkouts=[None]))
    assert issues(audit(tmp_path, rows_for(CANDIDATE)))["V1-AT-001"] == ["missing_checkout_sha"]
    # 只有短版或無完整 %H 輸出不可推定
    text = log_text(CANDIDATE, checkouts=[None]).replace(
        "no checkout here", "HEAD is now at 757d54d Merge")
    write_log(tmp_path, text)
    assert issues(audit(tmp_path, rows_for(CANDIDATE)))["V1-AT-001"] == ["missing_checkout_sha"]
    bad = log_text(CANDIDATE, checkouts=[CANDIDATE]).replace(f"'{CANDIDATE}'", "'abc123'")
    write_log(tmp_path, bad)
    assert issues(audit(tmp_path, rows_for(CANDIDATE)))["V1-AT-001"] == ["ambiguous_checkout_sha"]


def test_multiple_checkouts_ambiguous_unless_identical(tmp_path):
    write_log(tmp_path, log_text(CANDIDATE, checkouts=[CANDIDATE, MERGE]))
    assert issues(audit(tmp_path, rows_for(CANDIDATE)))["V1-AT-001"] == ["ambiguous_checkout_sha"]
    write_log(tmp_path, log_text(CANDIDATE, checkouts=[CANDIDATE, CANDIDATE]))
    report = audit(tmp_path, rows_for(CANDIDATE))
    assert report["counts"]["passed"] == 2 and report["raw_receipts"][0]["checkout_count"] == 2


@pytest.mark.parametrize("field,value,issue", [
    ("run_id", None, "missing_run_id"), ("job", " ", "missing_job"),
    ("run_attempt", None, "missing_run_attempt"), ("run_attempt", "x", "missing_run_attempt")])
def test_binding_required(tmp_path, field, value, issue):
    write_log(tmp_path, log_text(CANDIDATE))
    rows = rows_for(CANDIDATE)
    rows[0][field] = value
    assert issues(audit(tmp_path, rows))["V1-AT-001"] == [issue]


def test_attempts_are_distinct_receipts(tmp_path):
    write_log(tmp_path, log_text(CANDIDATE))
    rows = rows_for(CANDIDATE)
    rows[1]["run_attempt"] = 2
    report = audit(tmp_path, rows)
    assert report["counts"]["passed"] == 2
    assert sorted(r["run_attempt"] for r in report["raw_receipts"]) == ["1", "2"]


def test_failed_skipped_and_duplicate_results_kept(tmp_path):
    rows = rows_for(CANDIDATE)
    write_log(tmp_path, log_text(CANDIDATE, ("FAILED", "SKIPPED")))
    rows[0]["status"] = "failed"
    rows[1]["status"] = "skipped"
    report = audit(tmp_path, rows)
    assert (report["counts"]["failed"], report["counts"]["skipped"]) == (1, 1)
    write_log(tmp_path, log_text(CANDIDATE, extra=[f"{CASES[0]} PASSED [100%]"]))
    rows[0]["status"] = rows[1]["status"] = "passed"
    got = issues(audit(tmp_path, rows))
    assert got["V1-AT-001"] == ["ambiguous_result"] and "V1-AT-002" not in got


def test_prefix_and_ansi_parse_reproducible():
    text = "\ufeff" + T.format(1) + "\x1b[32mtests/a.py::t PASSED\x1b[0m [100%]\r\n"
    log, shas = evidence.parse_ci_log(text)
    assert log == "tests/a.py::t PASSED [100%]" and shas == []
    assert evidence.parse_ci_log(text) == (log, shas)


def test_json_receipts_still_work_and_no_secret_or_network(tmp_path):
    receipt = dict(candidate_sha=CANDIDATE, run_id="r", log=f"{CASES[0]} PASSED [ 1%]")
    (tmp_path / "run.json").write_text(json.dumps(receipt), encoding="utf-8")
    rows = rows_for(CANDIDATE, "run.json", binding=False)
    report = audit(tmp_path, rows)
    assert report["counts"]["passed"] == 1 and report["raw_receipts"] == []
    assert len(report["gaps"]) == 59 and len(evidence.read_matrix()) == 60
