"""VOICE-E2E-TRAVEL-01-DEV-69：指定完整 SHA 的 72 列收證 collect 流程回歸測試。

全為離線合成日誌與既有預演收據驗證，不使用網路、資料庫或真實外部供應商。
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
try:
    from scripts import full_v1_evidence as evidence
    from scripts import verify_travel_voice as voice_verifier
finally:
    sys.path.pop(0)

SYNTHETIC_SHA = "c" * 40
OTHER_SHA = "d" * 40
FIXED_SHA = "867d35bb051211f51088048266e9557c6a30ea83"
DEV_BASELINE_SHA = "a4ef2b2bacd9196437f546ce1ab361eee94d44e3"
REHEARSAL_DIR = ROOT / "docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b"


def _make_raw_ci_log(sha, lines, *, include_checkout=True):
    header = []
    if include_checkout:
        header = [
            "2026-12-26T14:00:00.0000000Z ##[group]Run actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
            "2026-12-26T14:00:01.0000000Z [command]/usr/bin/git log -1 --format=%H",
            f"2026-12-26T14:00:01.0000000Z {sha}",
            "2026-12-26T14:00:02.0000000Z ##[endgroup]",
        ]
    body = [f"2026-12-26T14:01:{i % 60:02d}.0000000Z {line}" for i, line in enumerate(lines)]
    return ("\n".join(header + body) + "\n").encode("utf-8")


def _template_and_scenarios():
    template_rows = json.loads(evidence.DEFAULT_TEMPLATE.read_text(encoding="utf-8"))
    scenarios = json.loads(evidence.DEFAULT_SCENARIOS.read_text(encoding="utf-8"))
    unit_cases = [r["case"] for r in template_rows if r["receipt"] == "unit.json"]
    db_cases = [r["case"] for r in template_rows if r["receipt"] == "db.json"]
    scenario_cases = list(dict.fromkeys(c for entry in scenarios for c in entry["cases"]))
    for case in scenario_cases:
        if case not in unit_cases and case not in db_cases:
            db_cases.append(case)
    return template_rows, unit_cases, db_cases, scenario_cases


def _run_collect(args):
    return subprocess.run(
        [sys.executable, str(evidence.__file__), "collect", *args],
        capture_output=True,
        text=True,
    )


def _run_audit(sha, manifest_path):
    return subprocess.run(
        [sys.executable, str(evidence.__file__), sha, str(manifest_path)],
        capture_output=True,
        text=True,
    )


def test_collect_builds_72_row_receipts_and_keeps_external_pending_strict(tmp_path):
    _, unit_cases, db_cases, scenario_cases = _template_and_scenarios()
    unit_raw = _make_raw_ci_log(SYNTHETIC_SHA, [f"{c} PASSED [ 50%]" for c in unit_cases])
    db_raw = _make_raw_ci_log(SYNTHETIC_SHA, [f"{c} PASSED [ 50%]" for c in db_cases])
    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(unit_raw)
    db_log.write_bytes(db_raw)
    out_dir = tmp_path / "out"

    proc = _run_collect([
        "--sha", SYNTHETIC_SHA,
        "--unit-log", str(unit_log),
        "--db-log", str(db_log),
        "--run-id", "9001",
        "--run-attempt", "1",
        "--unit-job", "101",
        "--db-job", "102",
        "--rehearsal",
        "--output-dir", str(out_dir),
    ])
    assert proc.returncode == 1, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["mode"] == "rehearsal"
    assert summary["not_formal_acceptance"] is True
    assert summary["audit_complete"] is False
    assert summary["audit_counts"] == {
        "passed": 69, "failed": 0, "skipped": 0, "not_run": 0, "external_pending": 3,
    }
    assert summary["audit_gap_ids"] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]
    assert summary["audit_error_count"] == 0
    assert summary["scenario_cases_checked"] == len(scenario_cases)
    assert summary["scenario_failures"] == []

    unit_receipt = json.loads((out_dir / "unit.json").read_text(encoding="utf-8"))
    db_receipt = json.loads((out_dir / "db.json").read_text(encoding="utf-8"))
    assert unit_receipt["original_log_sha256"] == hashlib.sha256(unit_raw).hexdigest()
    assert db_receipt["original_log_sha256"] == hashlib.sha256(db_raw).hexdigest()

    audit_proc = _run_audit(SYNTHETIC_SHA, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["complete"] is False
    assert report["counts"] == summary["audit_counts"]
    assert report["errors"] == []
    assert [gap["id"] for gap in report["gaps"]] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]


@pytest.mark.parametrize("log_sha,include_checkout", [
    (OTHER_SHA, True),
    (SYNTHETIC_SHA, False),
])
def test_collect_rejects_wrong_or_missing_checkout_sha(tmp_path, log_sha, include_checkout):
    _, unit_cases, db_cases, _ = _template_and_scenarios()
    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(_make_raw_ci_log(log_sha, [f"{c} PASSED" for c in unit_cases],
                                          include_checkout=include_checkout))
    db_log.write_bytes(_make_raw_ci_log(SYNTHETIC_SHA, [f"{c} PASSED" for c in db_cases]))
    out_dir = tmp_path / "out"

    proc = _run_collect([
        "--sha", SYNTHETIC_SHA,
        "--unit-log", str(unit_log),
        "--db-log", str(db_log),
        "--run-id", "9002",
        "--run-attempt", "1",
        "--unit-job", "201",
        "--db-job", "202",
        "--no-scenarios",
        "--output-dir", str(out_dir),
    ])
    assert proc.returncode == 2
    assert not (out_dir / "rows.json").exists()


def test_collect_preserves_failures_skips_missing_and_ambiguous_results(tmp_path):
    template_rows, unit_cases, db_cases, _ = _template_and_scenarios()
    normal_unit = [
        r for r in template_rows
        if r["receipt"] == "unit.json" and r["id"] not in evidence.EXTERNAL_ONLY_IDS
    ]
    failed_case = normal_unit[0]["case"]
    skipped_case = normal_unit[1]["case"]
    missing_case = normal_unit[2]["case"]
    ambiguous_case = normal_unit[3]["case"]

    unit_lines = []
    for case in unit_cases:
        if case == failed_case:
            unit_lines.append(f"{case} FAILED [ 10%]")
        elif case == skipped_case:
            unit_lines.append(f"{case} SKIPPED (synthetic reason) [ 20%]")
        elif case == missing_case:
            continue
        elif case == ambiguous_case:
            unit_lines.append(f"{case} FAILED [ 30%]")
            unit_lines.append(f"{case} PASSED [ 31%]")
        else:
            unit_lines.append(f"{case} PASSED [ 40%]")

    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(_make_raw_ci_log(SYNTHETIC_SHA, unit_lines))
    db_log.write_bytes(_make_raw_ci_log(SYNTHETIC_SHA, [f"{c} PASSED" for c in db_cases]))
    out_dir = tmp_path / "out"

    proc = _run_collect([
        "--sha", SYNTHETIC_SHA,
        "--unit-log", str(unit_log),
        "--db-log", str(db_log),
        "--run-id", "9003",
        "--run-attempt", "1",
        "--unit-job", "301",
        "--db-job", "302",
        "--no-scenarios",
        "--output-dir", str(out_dir),
    ])
    assert proc.returncode == 1, proc.stderr

    audit_proc = _run_audit(SYNTHETIC_SHA, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["counts"] == {
        "passed": 65, "failed": 1, "skipped": 1, "not_run": 2, "external_pending": 3,
    }
    by_id = {row["id"]: row for row in report["rows"]}
    assert by_id[normal_unit[0]["id"]]["status"] == "failed"
    assert by_id[normal_unit[1]["id"]]["status"] == "skipped"
    assert by_id[normal_unit[2]["id"]]["status"] == "not_run"
    assert by_id[normal_unit[3]["id"]]["status"] == "not_run"

    # Both duplicate lines must remain verbatim in unit.json so audit() rejects any passed claim.
    unit_receipt = json.loads((out_dir / "unit.json").read_text(encoding="utf-8"))
    ambiguous_lines = [line for line in unit_receipt["log"].splitlines() if line.startswith(ambiguous_case + " ")]
    assert len(ambiguous_lines) == 2

    tampered = json.loads((out_dir / "rows.json").read_text(encoding="utf-8"))
    for row in tampered:
        if row["id"] in (normal_unit[2]["id"], normal_unit[3]["id"]):
            row["status"] = "passed"
    tampered_path = out_dir / "tampered.json"
    tampered_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    tampered_proc = _run_audit(SYNTHETIC_SHA, tampered_path)
    assert tampered_proc.returncode == 1
    tampered_by_id = {row["id"]: row for row in json.loads(tampered_proc.stdout)["rows"]}
    assert "missing_result" in tampered_by_id[normal_unit[2]["id"]]["issues"]
    assert "ambiguous_result" in tampered_by_id[normal_unit[3]["id"]]["issues"]


def test_collect_rejects_invalid_sha_and_duplicate_job_ids(tmp_path):
    _, unit_cases, db_cases, _ = _template_and_scenarios()
    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(_make_raw_ci_log(SYNTHETIC_SHA, [f"{c} PASSED" for c in unit_cases]))
    db_log.write_bytes(_make_raw_ci_log(SYNTHETIC_SHA, [f"{c} PASSED" for c in db_cases]))

    short_sha = _run_collect([
        "--sha", "deadbeef",
        "--unit-log", str(unit_log), "--db-log", str(db_log),
        "--run-id", "9004", "--run-attempt", "1",
        "--unit-job", "401", "--db-job", "402",
        "--no-scenarios", "--output-dir", str(tmp_path / "short"),
    ])
    assert short_sha.returncode == 2

    dup_job = _run_collect([
        "--sha", SYNTHETIC_SHA,
        "--unit-log", str(unit_log), "--db-log", str(db_log),
        "--run-id", "9004", "--run-attempt", "1",
        "--unit-job", "401", "--db-job", "401",
        "--no-scenarios", "--output-dir", str(tmp_path / "dup"),
    ])
    assert dup_job.returncode == 2


def test_rehearsal_a4ef2b2b_receipt_validates_strictly():
    summary = json.loads((REHEARSAL_DIR / "collection-summary.json").read_text(encoding="utf-8"))
    assert summary["mode"] == "rehearsal"
    assert summary["not_formal_acceptance"] is True
    assert summary["candidate_sha"] == DEV_BASELINE_SHA

    audit_proc = _run_audit(DEV_BASELINE_SHA, REHEARSAL_DIR / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["complete"] is False
    assert report["counts"] == {
        "passed": 69, "failed": 0, "skipped": 0, "not_run": 0, "external_pending": 3,
    }
    assert report["errors"] == []
    assert [gap["id"] for gap in report["gaps"]] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]


def test_voice_gate_fixed_vs_dev_baseline():
    assert voice_verifier.voice_gate_in(FIXED_SHA) is False
    assert voice_verifier.voice_gate_in(DEV_BASELINE_SHA) is True
