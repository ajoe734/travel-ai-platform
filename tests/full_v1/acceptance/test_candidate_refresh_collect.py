"""VOICE-E2E-TRAVEL-01-DEV-69：指定完整 SHA 的 72 列收證 collect 流程回歸測試。

全為離線合成日誌、暫存 Git repository（實跑 git show + AST 比對）與既有預演收據驗證，
不使用網路、資料庫或真實外部供應商。
"""
import hashlib
import json
import subprocess
import sys
from collections import defaultdict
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
TEMPLATE_541_SHA = "541bb21d7ce5d81001b1071ba74e2a5a0144d1ca"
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


def _git_in(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _render_module_source(top_funcs, classes, *, mutate_key=None, delete_key=None, path="", trailing_comment=None):
    lines = []
    for func_name in sorted(top_funcs):
        key = f"{path}::{func_name}"
        if key == delete_key:
            lines.append(f"def {func_name}_renamed():")
            lines.append("    assert True")
        elif key == mutate_key:
            lines.append(f"def {func_name}():")
            lines.append("    assert 2 == 2")
        else:
            lines.append(f"def {func_name}():")
            lines.append("    assert True")
        lines.append("")
    for class_name in sorted(classes):
        lines.append(f"class {class_name}:")
        for method_name in sorted(classes[class_name]):
            key = f"{path}::{class_name}::{method_name}"
            if key == delete_key:
                lines.append(f"    def {method_name}_renamed(self):")
                lines.append("        assert True")
            elif key == mutate_key:
                lines.append(f"    def {method_name}(self):")
                lines.append("        assert 2 == 2")
            else:
                lines.append(f"    def {method_name}(self):")
                lines.append("        assert True")
        lines.append("")
    if trailing_comment:
        lines.append(f"# {trailing_comment}")
    return "\n".join(lines).rstrip() + "\n"


def _make_template_git_repo(tmp_path, template_rows, *, mutate_case=None, delete_case=None):
    """建置含 72 列主案例函式的暫存 Git repo，回傳 (repo, template_path, source_sha, target_sha)。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_in(repo, "init")
    _git_in(repo, "config", "user.email", "test@example.invalid")
    _git_in(repo, "config", "user.name", "Test")

    by_file = defaultdict(lambda: (set(), defaultdict(set)))
    for row in template_rows:
        base = row["case"].split("[", 1)[0]
        parts = base.split("::")
        path, names = parts[0], parts[1:]
        top_funcs, classes = by_file[path]
        if len(names) == 1:
            top_funcs.add(names[0])
        elif len(names) == 2:
            classes[names[0]].add(names[1])
        else:
            raise AssertionError(f"不支援的測試 nodeid 層級: {row['case']}")

    for rel_path, (top_funcs, classes) in sorted(by_file.items()):
        file_path = repo / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(_render_module_source(top_funcs, classes, path=rel_path), encoding="utf-8")

    _git_in(repo, "add", ".")
    _git_in(repo, "commit", "-m", "source template commit")
    source_sha = _git_in(repo, "rev-parse", "HEAD")

    template_copy = [dict(row, candidate_sha=source_sha) for row in template_rows]
    template_path = tmp_path / "template_rows.json"
    template_path.write_text(json.dumps(template_copy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    mutate_key = mutate_case.split("[", 1)[0] if mutate_case else None
    delete_key = delete_case.split("[", 1)[0] if delete_case else None
    first_path = sorted(by_file)[0]
    for rel_path, (top_funcs, classes) in sorted(by_file.items()):
        comment = "comment-only change" if rel_path == first_path else None
        content = _render_module_source(
            top_funcs,
            classes,
            mutate_key=mutate_key,
            delete_key=delete_key,
            path=rel_path,
            trailing_comment=comment,
        )
        (repo / rel_path).write_text(content, encoding="utf-8")

    _git_in(repo, "add", ".")
    _git_in(repo, "commit", "-m", "target commit")
    target_sha = _git_in(repo, "rev-parse", "HEAD")
    return repo, template_path, source_sha, target_sha


def _ensure_commit_present(sha):
    check = subprocess.run(
        ["git", "-C", str(ROOT), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
    )
    if check.returncode != 0:
        subprocess.run(
            ["git", "-C", str(ROOT), "fetch", "--no-tags", "--depth=1", "origin", sha],
            check=True,
            capture_output=True,
        )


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
    template_rows, unit_cases, db_cases, scenario_cases = _template_and_scenarios()
    repo, template_path, source_sha, target_sha = _make_template_git_repo(tmp_path, template_rows)

    unit_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases])
    db_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases])
    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(unit_raw)
    db_log.write_bytes(db_raw)
    out_dir = tmp_path / "out"

    proc = _run_collect([
        "--sha", target_sha,
        "--template", str(template_path),
        "--repo-root", str(repo),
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
    assert summary["template_source_sha"] == source_sha
    assert summary["case_ast_comparison"] == {
        "unchanged_count": 72,
        "changed": [],
        "uncomparable": [],
    }
    assert [entry["id"] for entry in summary["observed_not_reused"]] == [
        "V1-AT-047", "V1-AT-059", "V1-AT-060",
    ]
    assert summary["scenario_cases_checked"] == len(scenario_cases)
    assert summary["scenario_failures"] == []

    rows_by_id = {r["id"]: r for r in json.loads((out_dir / "rows.json").read_text(encoding="utf-8"))}
    for ext_id in ("V1-AT-047", "V1-AT-059", "V1-AT-060"):
        assert rows_by_id[ext_id]["status"] == "external_pending"
        assert rows_by_id[ext_id]["observed"] == ""

    unit_receipt = json.loads((out_dir / "unit.json").read_text(encoding="utf-8"))
    db_receipt = json.loads((out_dir / "db.json").read_text(encoding="utf-8"))
    assert unit_receipt["original_log_sha256"] == hashlib.sha256(unit_raw).hexdigest()
    assert db_receipt["original_log_sha256"] == hashlib.sha256(db_raw).hexdigest()

    audit_proc = _run_audit(target_sha, out_dir / "rows.json")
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


def test_collect_preserves_failures_and_never_reuses_observed_for_non_passed(tmp_path):
    """直接重現退修案例：V1-AT-004 改為 FAILED 時不得沿用模板成功觀察。"""
    template_rows, unit_cases, db_cases, _ = _template_and_scenarios()
    repo, template_path, _, target_sha = _make_template_git_repo(tmp_path, template_rows)
    template_by_id = {r["id"]: r for r in template_rows}
    failed_case = template_by_id["V1-AT-004"]["case"]

    normal_unit = [
        r for r in template_rows
        if r["receipt"] == "unit.json" and r["id"] not in evidence.EXTERNAL_ONLY_IDS
    ]
    skipped_row, missing_row, ambiguous_row = normal_unit[0], normal_unit[1], normal_unit[2]

    unit_lines = []
    for case in unit_cases:
        if case == skipped_row["case"]:
            unit_lines.append(f"{case} SKIPPED (synthetic reason) [ 20%]")
        elif case == missing_row["case"]:
            continue
        elif case == ambiguous_row["case"]:
            unit_lines.append(f"{case} FAILED [ 30%]")
            unit_lines.append(f"{case} PASSED [ 31%]")
        else:
            unit_lines.append(f"{case} PASSED [ 40%]")

    db_lines = [
        f"{case} FAILED [ 10%]" if case == failed_case else f"{case} PASSED [ 50%]"
        for case in db_cases
    ]

    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(_make_raw_ci_log(target_sha, unit_lines))
    db_log.write_bytes(_make_raw_ci_log(target_sha, db_lines))
    out_dir = tmp_path / "out"

    proc = _run_collect([
        "--sha", target_sha,
        "--template", str(template_path),
        "--repo-root", str(repo),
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
    summary = json.loads(proc.stdout)
    not_reused_by_id = {entry["id"]: entry for entry in summary["observed_not_reused"]}

    rows_by_id = {r["id"]: r for r in json.loads((out_dir / "rows.json").read_text(encoding="utf-8"))}
    assert rows_by_id["V1-AT-004"]["status"] == "failed"
    assert rows_by_id["V1-AT-004"]["observed"] == ""
    assert rows_by_id["V1-AT-004"]["observed"] != template_by_id["V1-AT-004"]["observed"]
    assert not_reused_by_id["V1-AT-004"]["reason"] == "non_passed_status:failed"

    for row_id in (skipped_row["id"], missing_row["id"], ambiguous_row["id"], "V1-AT-047", "V1-AT-059", "V1-AT-060"):
        assert rows_by_id[row_id]["observed"] == ""
        assert row_id in not_reused_by_id

    audit_proc = _run_audit(target_sha, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["counts"] == {
        "passed": 65, "failed": 1, "skipped": 1, "not_run": 2, "external_pending": 3,
    }
    by_id = {row["id"]: row for row in report["rows"]}
    assert by_id["V1-AT-004"]["status"] == "failed"
    assert "missing_observed" in by_id["V1-AT-004"]["issues"]
    assert "failed" in by_id["V1-AT-004"]["issues"]
    assert by_id[skipped_row["id"]]["status"] == "skipped"
    assert by_id[missing_row["id"]]["status"] == "not_run"
    assert by_id[ambiguous_row["id"]]["status"] == "not_run"

    # Both duplicate lines must remain verbatim in unit.json so audit() rejects any passed claim.
    unit_receipt = json.loads((out_dir / "unit.json").read_text(encoding="utf-8"))
    ambiguous_lines = [line for line in unit_receipt["log"].splitlines() if line.startswith(ambiguous_row["case"] + " ")]
    assert len(ambiguous_lines) == 2

    tampered = json.loads((out_dir / "rows.json").read_text(encoding="utf-8"))
    for row in tampered:
        if row["id"] in (missing_row["id"], ambiguous_row["id"]):
            row["status"] = "passed"
    tampered_path = out_dir / "tampered.json"
    tampered_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    tampered_proc = _run_audit(target_sha, tampered_path)
    assert tampered_proc.returncode == 1
    tampered_by_id = {row["id"]: row for row in json.loads(tampered_proc.stdout)["rows"]}
    assert "missing_result" in tampered_by_id[missing_row["id"]]["issues"]
    assert "ambiguous_result" in tampered_by_id[ambiguous_row["id"]]["issues"]


def test_collect_clears_observed_when_case_ast_changes(tmp_path):
    """主案例函式 AST 變更時，即使執行 PASSED 也不得沿用模板 observed。"""
    template_rows, unit_cases, db_cases, _ = _template_and_scenarios()
    changed_row = next(r for r in template_rows if r["id"] == "V1-AT-058")
    repo, template_path, _, target_sha = _make_template_git_repo(
        tmp_path, template_rows, mutate_case=changed_row["case"]
    )

    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(_make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases]))
    db_log.write_bytes(_make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases]))
    out_dir = tmp_path / "out"

    proc = _run_collect([
        "--sha", target_sha,
        "--template", str(template_path),
        "--repo-root", str(repo),
        "--unit-log", str(unit_log),
        "--db-log", str(db_log),
        "--run-id", "9005",
        "--run-attempt", "1",
        "--unit-job", "501",
        "--db-job", "502",
        "--no-scenarios",
        "--output-dir", str(out_dir),
    ])
    assert proc.returncode == 1, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["case_ast_comparison"]["unchanged_count"] == 71
    assert [entry["id"] for entry in summary["case_ast_comparison"]["changed"]] == ["V1-AT-058"]
    assert summary["case_ast_comparison"]["uncomparable"] == []
    not_reused_by_id = {entry["id"]: entry for entry in summary["observed_not_reused"]}
    assert not_reused_by_id["V1-AT-058"]["reason"].startswith("case_ast_changed:")

    rows_by_id = {r["id"]: r for r in json.loads((out_dir / "rows.json").read_text(encoding="utf-8"))}
    assert rows_by_id["V1-AT-058"]["status"] == "passed"
    assert rows_by_id["V1-AT-058"]["observed"] == ""

    audit_proc = _run_audit(target_sha, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["counts"] == {
        "passed": 68, "failed": 0, "skipped": 0, "not_run": 1, "external_pending": 3,
    }
    by_id = {row["id"]: row for row in report["rows"]}
    assert by_id["V1-AT-058"]["status"] == "not_run"
    assert "missing_observed" in by_id["V1-AT-058"]["issues"]


def test_collect_clears_observed_when_target_sha_is_uncomparable(tmp_path):
    """目標 SHA 不在 git 歷史中時，所有列列為 uncomparable 且不得沿用 observed。"""
    template_rows, unit_cases, db_cases, _ = _template_and_scenarios()
    repo, template_path, _, _ = _make_template_git_repo(tmp_path, template_rows)

    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(_make_raw_ci_log(SYNTHETIC_SHA, [f"{c} PASSED [ 50%]" for c in unit_cases]))
    db_log.write_bytes(_make_raw_ci_log(SYNTHETIC_SHA, [f"{c} PASSED [ 50%]" for c in db_cases]))
    out_dir = tmp_path / "out"

    proc = _run_collect([
        "--sha", SYNTHETIC_SHA,
        "--template", str(template_path),
        "--repo-root", str(repo),
        "--unit-log", str(unit_log),
        "--db-log", str(db_log),
        "--run-id", "9006",
        "--run-attempt", "1",
        "--unit-job", "601",
        "--db-job", "602",
        "--no-scenarios",
        "--output-dir", str(out_dir),
    ])
    assert proc.returncode == 1, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["case_ast_comparison"]["unchanged_count"] == 0
    assert summary["case_ast_comparison"]["changed"] == []
    assert len(summary["case_ast_comparison"]["uncomparable"]) == 72

    rows = json.loads((out_dir / "rows.json").read_text(encoding="utf-8"))
    assert all(row["observed"] == "" for row in rows)

    audit_proc = _run_audit(SYNTHETIC_SHA, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["counts"] == {
        "passed": 0, "failed": 0, "skipped": 0, "not_run": 69, "external_pending": 3,
    }
    for row in report["rows"]:
        if row["id"] not in evidence.EXTERNAL_ONLY_IDS:
            assert "missing_observed" in row["issues"]


def test_collect_clears_observed_when_single_case_function_is_missing(tmp_path):
    """目標提交刪除／更名單一函式時，該列進入 uncomparable 並清空 observed，其餘正常通過。"""
    template_rows, unit_cases, db_cases, _ = _template_and_scenarios()
    missing_row = next(r for r in template_rows if r["id"] == "V1-AT-002")
    repo, template_path, _, target_sha = _make_template_git_repo(
        tmp_path, template_rows, delete_case=missing_row["case"]
    )

    unit_log = tmp_path / "validate.log"
    db_log = tmp_path / "db.log"
    unit_log.write_bytes(_make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases]))
    db_log.write_bytes(_make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases]))
    out_dir = tmp_path / "out"

    proc = _run_collect([
        "--sha", target_sha,
        "--template", str(template_path),
        "--repo-root", str(repo),
        "--unit-log", str(unit_log),
        "--db-log", str(db_log),
        "--run-id", "9007",
        "--run-attempt", "1",
        "--unit-job", "701",
        "--db-job", "702",
        "--no-scenarios",
        "--output-dir", str(out_dir),
    ])
    assert proc.returncode == 1, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["case_ast_comparison"]["unchanged_count"] == 71
    assert summary["case_ast_comparison"]["changed"] == []
    assert [entry["id"] for entry in summary["case_ast_comparison"]["uncomparable"]] == ["V1-AT-002"]

    rows_by_id = {r["id"]: r for r in json.loads((out_dir / "rows.json").read_text(encoding="utf-8"))}
    assert rows_by_id["V1-AT-002"]["observed"] == ""
    audit_proc = _run_audit(target_sha, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["counts"] == {
        "passed": 68, "failed": 0, "skipped": 0, "not_run": 1, "external_pending": 3,
    }
    by_id = {row["id"]: row for row in report["rows"]}
    assert "missing_observed" in by_id["V1-AT-002"]["issues"]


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
    assert summary["template_source_sha"] == TEMPLATE_541_SHA
    assert summary["case_ast_comparison"] == {
        "unchanged_count": 72,
        "changed": [],
        "uncomparable": [],
    }
    assert [entry["id"] for entry in summary["observed_not_reused"]] == [
        "V1-AT-047", "V1-AT-059", "V1-AT-060",
    ]

    rows_by_id = {r["id"]: r for r in json.loads((REHEARSAL_DIR / "rows.json").read_text(encoding="utf-8"))}
    for ext_id in ("V1-AT-047", "V1-AT-059", "V1-AT-060"):
        assert rows_by_id[ext_id]["observed"] == ""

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
    _ensure_commit_present(FIXED_SHA)
    _ensure_commit_present(DEV_BASELINE_SHA)
    assert voice_verifier.voice_gate_in(FIXED_SHA) is False
    assert voice_verifier.voice_gate_in(DEV_BASELINE_SHA) is True


def _github(monkeypatch, runs, checked_out):
    """只替換 gh 的回應。檢出 SHA 由 checked_out 依 run id 決定，與 head_sha 分開。"""
    def api(endpoint, *, raw=False):
        path = endpoint.split("/actions/", 1)[1]
        if path.startswith("workflows/"):
            return {"workflow_runs": runs}
        parts = path.split("/")
        if parts[0] == "jobs":
            return _make_raw_ci_log(checked_out[int(parts[1]) // 10], ["tests/x.py::t PASSED"])
        run, = [r for r in runs if str(r["id"]) == parts[1]]
        if len(parts) == 2:
            return run
        return {"jobs": [{"id": run["id"] * 10 + n, "name": name, "conclusion": "success"}
                         for n, name in enumerate(("validate", "db-repository-tests"))]}

    monkeypatch.setattr(evidence, "_gh_api", api)


def _run(number, event, branch, **changes):
    return {"id": number, "event": event, "head_branch": branch, "head_sha": SYNTHETIC_SHA, "run_attempt": 1,
            "status": "completed", "conclusion": "success", "created_at": f"2026-12-27T00:0{number}:00Z", **changes}


def _fetch(**options):
    return evidence.fetch_github_ci_logs(
        sha=SYNTHETIC_SHA, repo=evidence.DEFAULT_REPO, workflow=evidence.DEFAULT_WORKFLOW, **options)


def test_fetch_picks_dev_push_over_newer_pr_run(monkeypatch):
    runs = [_run(3, "pull_request", "dev"), _run(2, "push", "main"), _run(1, "push", "dev")]
    _github(monkeypatch, runs, {1: SYNTHETIC_SHA, 2: SYNTHETIC_SHA, 3: OTHER_SHA})
    fetched = _fetch()
    assert fetched["run_id"] == "1"
    data = evidence.read_raw_receipt(
        fetched["unit_raw"], {"run_id": "1", "run_attempt": 1, "job": fetched["unit_job"]})
    assert data["candidate_sha"] == SYNTHETIC_SHA


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
@pytest.mark.parametrize("options", [{}, {"run_id": "1"}])
def test_fetch_never_uses_pr_run_as_head_result(monkeypatch, event, options):
    # head_sha 與候選相同，實際檢出的卻是合併提交。
    _github(monkeypatch, [_run(1, event, "claude/task")], {1: OTHER_SHA})
    with pytest.raises(ValueError, match="PR 執行"):
        _fetch(**options)


def test_fetch_reports_missing_success_before_pr_runs(monkeypatch):
    _github(monkeypatch, [_run(1, "push", "dev", conclusion="cancelled")], {1: SYNTHETIC_SHA})
    with pytest.raises(ValueError, match="找不到"):
        _fetch()
