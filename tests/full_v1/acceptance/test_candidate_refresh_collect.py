"""VOICE-E2E-TRAVEL-01-DEV-69：指定完整 SHA 的 72 列收證 collect 流程回歸測試。

全為離線合成日誌、暫存 Git repository（實跑 git show + AST 比對）與既有預演收據驗證，
不使用網路、資料庫或真實外部供應商。情境清單另以 pytest --collect-only 核對，
只收集不執行，須先安裝 db/requirements.txt，收集不到即失敗，不略過。
"""
import hashlib
import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, unquote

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

# 十二組情境的預期完整 nodeid。這份不由 scenarios.json 產生，清單或測試改名、改參數時須人工核對後同步。
HUMAN_CLAIM_CASE = (
    "tests/db/full_v1_conversations/test_text_channels_pg.py::"
    "test_text_human_claim_blocks_late_ai_and_return_rereads_case_and_retry_only_delivers_pg"
)
HUMAN_CLAIM_DELIVERED = f"{HUMAN_CLAIM_CASE}[DELIVERED]"
HUMAN_CLAIM_FAILED = f"{HUMAN_CLAIM_CASE}[FAILED]"
EXPECTED_SCENARIOS = {
    1: [
        "tests/db/full_v1_acceptance/test_cross_channel_identity_continuation.py::test_line_then_verified_phone_continues_same_case_without_reask",
        "tests/db/full_v1_acceptance/test_cross_channel_quote_consistency.py::test_phone_quote_reads_back_on_line_with_same_version_amount_expiry_and_citation",
        "tests/db/full_v1_application/test_thread_http.py::test_signed_line_voice_line_quote_and_delivery",
    ],
    2: [
        "tests/db/full_v1_acceptance/test_cross_channel_quote_consistency.py::test_line_date_change_invalidates_phone_proposal_and_requotes_without_second_order",
        "tests/db/full_v1_voice/test_booking_confirmation.py::test_phone_to_customer_consent[True]",
    ],
    3: [
        "tests/db/full_v1_acceptance/test_cross_channel_owner_fencing.py::test_voice_ai_reply_and_mutation_fenced_after_text_human_claim",
        HUMAN_CLAIM_DELIVERED,
        HUMAN_CLAIM_FAILED,
    ],
    4: [
        "tests/db/full_v1_application/test_thread_http.py::test_voice_reschedule_timeout_then_line_worker[disconnect]",
        "tests/db/full_v1_acceptance/test_cross_channel_owner_fencing.py::test_voice_accepted_booking_rereads_via_text_without_duplicate_booking",
        "tests/db/full_v1_aftercare/test_thread_tools_pg.py::test_agent_aftercare_restart[CRASH-REFUND]",
        "tests/db/full_v1_voice/test_travel_gateway_pg.py::test_voice_submission_then_line_lookup_reads_same_receipt",
    ],
    5: [
        "tests/db/full_v1_application/test_thread_http.py::test_line_voice_http_replay_takeover",
        "tests/db/full_v1_conversations/test_inbound_receipt.py::test_shared_projection_orders_late_voice_and_quarantines_changed_capture",
        "tests/db/full_v1_conversations/test_text_channels_pg.py::test_signed_text_webhook_ingress_replay_conflict_wrong_account_and_attachment_pg",
    ],
    6: [
        "tests/db/full_v1_acceptance/test_cross_channel_owner_fencing.py::test_concurrent_line_and_voice_changes_commit_once_and_reject_old_revision",
        "tests/db/full_v1_voice/test_booking_confirmation.py::test_correction_first",
    ],
    7: [
        "tests/db/full_v1_acceptance/test_cross_channel_identity_continuation.py::test_matching_contact_without_verification_blocks_merge_and_order_disclosure",
    ],
    8: [
        "tests/db/full_v1_acceptance/test_cross_channel_human_takeover.py::test_connected_human_replies_on_same_thread_while_ai_stays_silent",
        "tests/db/full_v1_acceptance/test_cross_channel_human_takeover.py::test_ai_resumes_only_after_rereading_human_messages_sources_and_open_work",
        "tests/db/full_v1_acceptance/test_transfer_attempt_http.py::test_transfer_after_handback[CONNECTED]",
        "tests/db/full_v1_acceptance/test_gateway_handback_atomicity.py::test_repaired_reads_single_resume_and_repeated_handback_no_effect",
    ],
    9: [
        "tests/db/full_v1_acceptance/test_transcript_audio_access.py::test_workbench_audio_access_matrix",
        "tests/db/full_v1_acceptance/test_transcript_audio_access.py::test_workbench_audio_access_cross_tenant_and_denied_permission_leak_nothing",
        "tests/db/full_v1_acceptance/test_transcript_audio_access.py::test_shared_audio_revocation_blocks_both_transcripts_and_distinct_audio_remains_independent",
    ],
    10: [
        "tests/full_v1/acceptance/test_cross_channel_knowledge.py::test_line_and_voice_keep_channel_scope_and_share_verified_source_version_and_citation",
        "tests/db/full_v1_acceptance/test_cross_channel_tenant_isolation.py::test_expired_and_withdrawn_documents_are_absent_from_both_channels",
        "tests/full_v1/acceptance/test_cross_channel_knowledge.py::test_revocation_during_query_removes_citations_without_a_second_retrieval",
    ],
    11: [
        "tests/db/full_v1_acceptance/test_cross_channel_knowledge_outage.py::test_ragflow_timeout_keeps_price_and_booking_available",
        "tests/full_v1/acceptance/test_cross_channel_knowledge.py::test_live_transaction_question_skips_retrieval_and_keeps_designated_source_route",
    ],
    12: [
        "tests/db/full_v1_acceptance/test_cross_channel_tenant_isolation.py::test_cross_tenant_actor_reads_zero_identity_thread_and_dataset",
        "tests/full_v1/acceptance/test_cross_channel_knowledge.py::test_cross_tenant_chunk_is_not_projected_as_a_citation",
    ],
}
SCENARIO_CASES = [case for cases in EXPECTED_SCENARIOS.values() for case in cases]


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
    unit_cases = [r["case"] for r in template_rows if r["receipt"] == "unit.json"]
    db_cases = [r["case"] for r in template_rows if r["receipt"] == "db.json"]
    # 日誌只取固定預期，不從受測清單反造，否則清單列了不存在的案例也會通過。
    for case in SCENARIO_CASES:
        if case not in unit_cases and case not in db_cases:
            db_cases.append(case)
    return template_rows, unit_cases, db_cases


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
    template_rows, unit_cases, db_cases = _template_and_scenarios()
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
    assert summary["scenario_cases_checked"] == 32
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


def test_scenario_manifest_matches_fixed_and_actually_collected_nodeids():
    """清單須逐案等於固定預期，且每案都是 pytest 現在實際收集到的完整 nodeid。"""
    scenarios = json.loads(evidence.DEFAULT_SCENARIOS.read_text(encoding="utf-8"))
    assert [entry["scenario"] for entry in scenarios] == list(range(1, 13))
    assert {entry["scenario"]: entry["cases"] for entry in scenarios} == EXPECTED_SCENARIOS
    assert len(SCENARIO_CASES) == len(set(SCENARIO_CASES)) == 32

    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    files = sorted({case.split("::", 1)[0] for case in SCENARIO_CASES})
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *files],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    collected = [line for line in proc.stdout.splitlines() if "::" in line]
    assert {case: collected.count(case) for case in SCENARIO_CASES} == dict.fromkeys(SCENARIO_CASES, 1)
    # 這個函式只有兩種渠道結果，兩種都要列入。未帶參數的舊名稱收集不到。
    assert sorted(case for case in collected if case.split("[", 1)[0] == HUMAN_CLAIM_CASE) == [
        HUMAN_CLAIM_DELIVERED, HUMAN_CLAIM_FAILED,
    ]


def _collect_scenarios(tmp_path, *, replaced=None, extra_unit=(), scenarios=None):
    """其餘案例都通過，只把 replaced 內的案例換成指定結果行，回傳正式入口的 summary。"""
    _, unit_cases, db_cases = _template_and_scenarios()
    replaced = replaced or {}
    logs = []
    for name, cases, extra in (("validate", unit_cases, extra_unit), ("db", db_cases, ())):
        lines = [line for case in cases for line in replaced.get(case, [f"{case} PASSED [ 50%]"])]
        logs.append(tmp_path / f"{name}.log")
        logs[-1].write_bytes(_make_raw_ci_log(SYNTHETIC_SHA, [*lines, *extra]))
    args = [
        "--sha", SYNTHETIC_SHA,
        "--unit-log", str(logs[0]), "--db-log", str(logs[1]),
        "--run-id", "9008", "--run-attempt", "1",
        "--unit-job", "801", "--db-job", "802",
        "--output-dir", str(tmp_path / "out"),
    ]
    if scenarios is not None:
        path = tmp_path / "scenarios.json"
        path.write_text(json.dumps(scenarios), encoding="utf-8")
        args += ["--scenarios", str(path)]
    proc = _run_collect(args)
    assert proc.returncode == 1, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("tails", [
    [],
    ["FAILED [ 50%]"],
    ["ERROR [ 50%]"],
    ["SKIPPED (synthetic reason) [ 50%]"],
    ["PASSED [ 50%]", "PASSED [ 51%]"],
    ["PASSED [ 50%]", "FAILED [ 51%]"],
], ids=["missing", "failed", "error", "skipped", "duplicate", "conflict"])
@pytest.mark.parametrize("targets", [
    [HUMAN_CLAIM_DELIVERED], [HUMAN_CLAIM_FAILED], SCENARIO_CASES,
], ids=["delivered", "failed_channel", "every_case"])
def test_scenario_failures_locate_each_abnormal_case(tmp_path, targets, tails):
    """只改一個參數案例時，另一個通過也不能抵銷。三十二案同時異常時逐案列出。"""
    summary = _collect_scenarios(
        tmp_path, replaced={case: [f"{case} {tail}" for tail in tails] for case in targets})
    assert summary["scenario_cases_checked"] == 32
    assert summary["scenario_failures"] == [
        {"case": case, "outcomes": [tail.split()[0] for tail in tails]} for case in targets
    ]


@pytest.mark.parametrize("case", [HUMAN_CLAIM_DELIVERED, HUMAN_CLAIM_FAILED], ids=["delivered", "failed_channel"])
def test_scenario_failures_report_duplicate_across_jobs(tmp_path, case):
    summary = _collect_scenarios(tmp_path, extra_unit=[f"{case} PASSED [ 99%]"])
    assert summary["scenario_failures"] == [{"case": case, "outcomes": ["PASSED", "PASSED"]}]


def test_unparameterized_result_never_stands_in_for_either_variant(tmp_path):
    summary = _collect_scenarios(tmp_path, replaced={
        HUMAN_CLAIM_DELIVERED: [f"{HUMAN_CLAIM_CASE} PASSED [ 50%]"], HUMAN_CLAIM_FAILED: [],
    })
    assert summary["scenario_failures"] == [
        {"case": HUMAN_CLAIM_DELIVERED, "outcomes": []}, {"case": HUMAN_CLAIM_FAILED, "outcomes": []},
    ]


def test_unparameterized_manifest_entry_is_reported_even_when_both_variants_pass(tmp_path):
    """重現 DEV-72 記錄的現況：清單仍列舊名稱，日誌只有兩個參數案例的通過結果。"""
    current = [case for case in SCENARIO_CASES if case not in (HUMAN_CLAIM_DELIVERED, HUMAN_CLAIM_FAILED)]
    summary = _collect_scenarios(tmp_path, scenarios=[{"cases": [HUMAN_CLAIM_CASE, *current]}])
    assert summary["scenario_cases_checked"] == 31
    assert summary["scenario_failures"] == [{"case": HUMAN_CLAIM_CASE, "outcomes": []}]


@pytest.mark.parametrize("log_sha,include_checkout", [
    (OTHER_SHA, True),
    (SYNTHETIC_SHA, False),
])
def test_collect_rejects_wrong_or_missing_checkout_sha(tmp_path, log_sha, include_checkout):
    _, unit_cases, db_cases = _template_and_scenarios()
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
    template_rows, unit_cases, db_cases = _template_and_scenarios()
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
    template_rows, unit_cases, db_cases = _template_and_scenarios()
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
    template_rows, unit_cases, db_cases = _template_and_scenarios()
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
    template_rows, unit_cases, db_cases = _template_and_scenarios()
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
    _, unit_cases, db_cases = _template_and_scenarios()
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


VALIDATION_WORKFLOW_ID = 1001
VALIDATION_WORKFLOW_PATH = ".github/workflows/repository-validation.yml"
OTHER_WORKFLOW_ID = 2002
OTHER_WORKFLOW_PATH = ".github/workflows/other.yml"
DEFAULT_WORKFLOWS = (
    {"id": VALIDATION_WORKFLOW_ID, "path": VALIDATION_WORKFLOW_PATH},
    {"id": OTHER_WORKFLOW_ID, "path": OTHER_WORKFLOW_PATH},
)


def _job(
    job_id,
    name,
    *,
    run_id,
    run_attempt=1,
    head_sha=SYNTHETIC_SHA,
    status="completed",
    conclusion="success",
    **changes,
):
    job = {
        "id": job_id,
        "name": name,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
    }
    job.update(changes)
    return job


def _github(
    monkeypatch,
    runs,
    checked_out,
    *,
    workflows=DEFAULT_WORKFLOWS,
    attempts=None,
    jobs_by_attempt=None,
    logs_by_job=None,
    workflow_runs=None,
):
    """只替換 gh 的回應，分開提供 workflow、run、attempt、jobs 與 log 下載。"""
    calls = {"endpoints": [], "log_downloads": []}
    attempts = attempts or {}
    jobs_by_attempt = jobs_by_attempt or {}
    logs_by_job = logs_by_job or {}

    def resolve_workflow(ref):
        if any(ch.isspace() for ch in ref):
            raise ValueError(f"400 unencoded whitespace in workflow ref: {ref!r}")
        decoded_ref = unquote(ref)
        if "/" in decoded_ref or "\\" in decoded_ref:
            raise ValueError(f"400 invalid path separator in workflow ref: {ref!r}")
        for wf in workflows:
            filename = wf["path"].rsplit("/", 1)[-1]
            if decoded_ref in (str(wf["id"]), filename):
                return wf
        raise ValueError(f"404 workflow not found: {ref}")

    def _paginate(items, qs):
        per_page = int(qs.get("per_page", ["100"])[0])
        page = int(qs.get("page", ["1"])[0])
        start = (page - 1) * per_page
        end = start + per_page
        return {"total_count": len(items), "items": items[start:end]}

    def api(endpoint, *, raw=False):
        calls["endpoints"].append(endpoint)
        path = endpoint.split("/actions/", 1)[1]
        if "?" in path:
            clean_path, query = path.split("?", 1)
            qs = parse_qs(query)
        else:
            clean_path, qs = path, {}
        parts = clean_path.split("/")
        if parts[0] == "workflows":
            wf = resolve_workflow(parts[1])
            if len(parts) == 2:
                return dict(wf)
            if len(parts) == 3 and parts[2] == "runs":
                if callable(workflow_runs):
                    return workflow_runs(wf, qs)
                if isinstance(workflow_runs, dict):
                    return workflow_runs
                if workflow_runs is not None:
                    paged = _paginate(list(workflow_runs), qs)
                    return {"total_count": paged["total_count"], "workflow_runs": paged["items"]}
                matched = [
                    r for r in runs
                    if r.get("workflow_id") == wf["id"]
                    and isinstance(r.get("path"), str)
                    and (r["path"] == wf["path"] or r["path"].startswith(f"{wf['path']}@"))
                ]
                paged = _paginate(matched, qs)
                return {"total_count": paged["total_count"], "workflow_runs": paged["items"]}
        if parts[0] == "jobs" and len(parts) == 3 and parts[2] == "logs":
            job_id = int(parts[1])
            calls["log_downloads"].append(job_id)
            if job_id in logs_by_job:
                return logs_by_job[job_id]
            return _make_raw_ci_log(checked_out[job_id // 10], ["tests/x.py::t PASSED"])
        if parts[0] == "runs":
            run_id = int(parts[1])
            if len(parts) == 2:
                matches = [r for r in runs if r["id"] == run_id]
                if not matches:
                    raise ValueError(f"404 run not found: {run_id}")
                return matches[0]
            if len(parts) >= 4 and parts[2] == "attempts":
                attempt_num = int(parts[3])
                key = (run_id, attempt_num)
                if len(parts) == 4:
                    if key in attempts:
                        record = attempts[key]
                        if record is None:
                            raise ValueError(f"404 attempt not found: {run_id}/{attempt_num}")
                        return record
                    matches = [r for r in runs if r["id"] == run_id and r.get("run_attempt") == attempt_num]
                    if not matches:
                        raise ValueError(f"404 attempt not found: {run_id}/{attempt_num}")
                    return matches[0]
                if len(parts) == 5 and parts[4] == "jobs":
                    if key in jobs_by_attempt:
                        spec = jobs_by_attempt[key]
                        if callable(spec):
                            return spec(qs)
                        if isinstance(spec, dict):
                            return spec
                        paged = _paginate(list(spec), qs)
                        return {"total_count": paged["total_count"], "jobs": paged["items"]}
                    run_record = attempts.get(key) or next((r for r in runs if r["id"] == run_id), {})
                    job_sha = run_record.get("head_sha", SYNTHETIC_SHA)
                    default_jobs = [
                        _job(run_id * 10 + n, name, run_id=run_id, run_attempt=attempt_num, head_sha=job_sha)
                        for n, name in enumerate(("validate", "db-repository-tests"))
                    ]
                    paged = _paginate(default_jobs, qs)
                    return {"total_count": paged["total_count"], "jobs": paged["items"]}
        raise AssertionError(f"unexpected gh endpoint: {endpoint}")

    monkeypatch.setattr(evidence, "_gh_api", api)
    return calls


def _run(number, event, branch, **changes):
    return {
        "id": number,
        "workflow_id": VALIDATION_WORKFLOW_ID,
        "path": VALIDATION_WORKFLOW_PATH,
        "repository": {"full_name": evidence.DEFAULT_REPO},
        "event": event,
        "head_branch": branch,
        "head_sha": SYNTHETIC_SHA,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "created_at": f"2026-12-27T00:0{number}:00Z",
        **changes,
    }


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


@pytest.mark.parametrize("target", ["run_and_attempt", "attempt_only"], ids=["both", "attempt_only"])
@pytest.mark.parametrize(
    "event",
    ["pull_request", "pull_request_target", "pull_request_review", "pull_request_review_comment"],
)
@pytest.mark.parametrize(
    "options",
    [{}, {"run_attempt": "1"}, {"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
    ids=["auto", "auto_run_attempt", "explicit_run", "explicit_run_attempt"],
)
def test_fetch_never_uses_pr_run_as_head_result(monkeypatch, target, event, options):
    # 即使 checkout SHA 看起來與候選相同或僅 attempt 為 PR 事件，仍不得採用。
    base_run = _run(5, "push", "dev")
    pr_run = dict(base_run, event=event)
    runs = [base_run] if target == "attempt_only" else [pr_run]
    calls = _github(
        monkeypatch,
        runs,
        {5: SYNTHETIC_SHA},
        attempts={(5, 1): pr_run},
    )
    with pytest.raises(ValueError, match="PR 執行"):
        _fetch(**options)
    assert calls["log_downloads"] == []


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "schedule"])
@pytest.mark.parametrize(
    "options",
    [{}, {"run_attempt": "1"}, {"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
    ids=["auto", "auto_run_attempt", "explicit_run", "explicit_run_attempt"],
)
def test_fetch_accepts_legal_non_pr_events(monkeypatch, event, options):
    run = _run(5, event, "dev")
    calls = _github(monkeypatch, [run], {5: SYNTHETIC_SHA})
    fetched = _fetch(**options)
    assert fetched["run_id"] == "5"
    assert fetched["run_attempt"] == 1
    assert calls["log_downloads"] == [50, 51]


def test_fetch_reports_missing_success_before_pr_runs(monkeypatch):
    calls = _github(monkeypatch, [_run(1, "push", "dev", conclusion="cancelled")], {1: SYNTHETIC_SHA})
    with pytest.raises(ValueError, match="找不到"):
        _fetch()
    assert calls["log_downloads"] == []


@pytest.mark.parametrize(
    "override",
    [
        {"workflow_id": OTHER_WORKFLOW_ID, "path": OTHER_WORKFLOW_PATH},
        {"workflow_id": OTHER_WORKFLOW_ID},
        {"path": OTHER_WORKFLOW_PATH},
        {"workflow_id": None},
        {"path": None},
        {"repository": {"full_name": "other-org/travel-ai-platform"}},
        {"repository": None},
        {"repository": {}},
        {"repository": {"full_name": f" {evidence.DEFAULT_REPO} "}},
        "delete_repository",
    ],
    ids=[
        "other_yml",
        "wrong_wf_id",
        "wrong_wf_path",
        "missing_wf_id",
        "missing_wf_path",
        "wrong_repo",
        "null_repo",
        "empty_repo_obj",
        "padded_repo",
        "deleted_repo_key",
    ],
)
@pytest.mark.parametrize(
    "options",
    [{}, {"run_attempt": "1"}, {"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
    ids=["auto", "auto_run_attempt", "explicit_run", "explicit_run_attempt"],
)
def test_fetch_rejects_workflow_and_source_mismatch(monkeypatch, override, options):
    if override == "delete_repository":
        bad_run = _run(5, "push", "dev")
        del bad_run["repository"]
    else:
        bad_run = _run(5, "push", "dev", **override)
    calls = _github(
        monkeypatch,
        [bad_run],
        {5: SYNTHETIC_SHA},
        workflow_runs=[bad_run] if "run_id" not in options else None,
    )
    with pytest.raises(ValueError):
        _fetch(**options)
    assert calls["log_downloads"] == []


@pytest.mark.parametrize("target", ["run_and_attempt", "attempt_only"], ids=["both", "attempt_only"])
@pytest.mark.parametrize(
    "event",
    [
        "pull_request_target ",
        " pull_request",
        "PULL_REQUEST",
        "Pull_Request_Target ",
        "pull_request_review ",
        "PULL_REQUEST_REVIEW_COMMENT",
    ],
    ids=[
        "pr_target_trailing_space",
        "pr_leading_space",
        "pr_upper",
        "pr_target_mixed_padded",
        "pr_review_trailing_space",
        "pr_review_comment_upper",
    ],
)
@pytest.mark.parametrize(
    "options",
    [{}, {"run_attempt": "1"}, {"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
    ids=["auto", "auto_run_attempt", "explicit_run", "explicit_run_attempt"],
)
def test_fetch_rejects_malformed_pr_events(monkeypatch, target, event, options):
    good_run = _run(5, "push", "dev")
    bad_run = _run(5, event, "claude/task")
    runs_list = [good_run] if target == "attempt_only" else [bad_run]
    calls = _github(
        monkeypatch,
        runs_list,
        {5: OTHER_SHA},
        attempts={(5, 1): bad_run},
    )
    with pytest.raises(ValueError, match="PR 執行"):
        _fetch(**options)
    assert calls["log_downloads"] == []


@pytest.mark.parametrize("target", ["run_and_attempt", "attempt_only"], ids=["both", "attempt_only"])
@pytest.mark.parametrize(
    "event",
    ["push ", " push", "PUSH", "", "   ", None],
    ids=["push_trailing_space", "push_leading_space", "push_upper", "empty", "whitespace", "null"],
)
@pytest.mark.parametrize(
    "options",
    [{}, {"run_attempt": "1"}, {"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
    ids=["auto", "auto_run_attempt", "explicit_run", "explicit_run_attempt"],
)
def test_fetch_rejects_malformed_non_pr_events(monkeypatch, target, event, options):
    good_run = _run(5, "push", "dev")
    bad_run = _run(5, event, "dev")
    runs_list = [good_run] if target == "attempt_only" else [bad_run]
    calls = _github(
        monkeypatch,
        runs_list,
        {5: SYNTHETIC_SHA},
        attempts={(5, 1): bad_run},
    )
    with pytest.raises(ValueError):
        _fetch(**options)
    assert calls["log_downloads"] == []


def test_fetch_rejects_repository_key_deleted_on_attempt_only(monkeypatch):
    good_run = _run(5, "push", "dev")
    bad_attempt = _run(5, "push", "dev")
    del bad_attempt["repository"]
    calls = _github(
        monkeypatch,
        [good_run],
        {5: SYNTHETIC_SHA},
        attempts={(5, 1): bad_attempt},
    )
    with pytest.raises(ValueError, match="repository"):
        _fetch(run_attempt="1")
    assert calls["log_downloads"] == []
    with pytest.raises(ValueError, match="repository"):
        _fetch(run_id="5", run_attempt="1")
    assert calls["log_downloads"] == []


@pytest.mark.parametrize("bad_sha", [OTHER_SHA, None], ids=["other_sha", "missing_sha"])
@pytest.mark.parametrize("options", [{"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
                         ids=["explicit_run", "explicit_run_attempt"])
def test_fetch_rejects_sha_mismatch_on_explicit_run(monkeypatch, bad_sha, options):
    calls = _github(monkeypatch, [_run(5, "push", "dev", head_sha=bad_sha)], {5: SYNTHETIC_SHA})
    with pytest.raises(ValueError, match="head_sha"):
        _fetch(**options)
    assert calls["log_downloads"] == []


@pytest.mark.parametrize(
    "wf_ref",
    [
        "repository-validation.yml",
        ".github/workflows/repository-validation.yml",
        str(VALIDATION_WORKFLOW_ID),
        VALIDATION_WORKFLOW_ID,
    ],
    ids=["filename", "full_path", "id_str", "id_int"],
)
@pytest.mark.parametrize("options", [{}, {"run_id": "5", "run_attempt": "1"}], ids=["auto", "explicit"])
def test_fetch_accepts_legal_workflow_identifiers(monkeypatch, wf_ref, options):
    unit_raw = _make_raw_ci_log(SYNTHETIC_SHA, ["tests/u.py::test_ok PASSED"])
    db_raw = _make_raw_ci_log(SYNTHETIC_SHA, ["tests/d.py::test_ok PASSED"])
    jobs = [
        _job(501, "validate", run_id=5, run_attempt=1),
        _job(502, "db-repository-tests", run_id=5, run_attempt=1),
    ]
    calls = _github(
        monkeypatch,
        [_run(5, "push", "dev")],
        {5: SYNTHETIC_SHA},
        jobs_by_attempt={(5, 1): jobs},
        logs_by_job={501: unit_raw, 502: db_raw},
    )
    fetched = evidence.fetch_github_ci_logs(
        sha=SYNTHETIC_SHA, repo=evidence.DEFAULT_REPO, workflow=wf_ref, **options
    )
    assert fetched["run_id"] == "5"
    assert fetched["run_attempt"] == 1
    assert fetched["unit_job"] == "501"
    assert fetched["db_job"] == "502"
    assert fetched["migration_job"] is None
    assert fetched["migration_raw"] is None
    assert hashlib.sha256(fetched["unit_raw"]).hexdigest() == hashlib.sha256(unit_raw).hexdigest()
    assert hashlib.sha256(fetched["db_raw"]).hexdigest() == hashlib.sha256(db_raw).hexdigest()
    assert calls["log_downloads"] == [501, 502]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sha": "deadbeef", "repo": evidence.DEFAULT_REPO, "workflow": "repository-validation.yml"},
        {"sha": SYNTHETIC_SHA, "repo": "../bad", "workflow": "repository-validation.yml"},
        {"sha": SYNTHETIC_SHA, "repo": "owner/.", "workflow": "repository-validation.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": ""},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "sub/dir/workflow.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "workflow.txt"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "../other.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": True},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": 0},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "repository-validation.yml", "run_id": "0"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "repository-validation.yml", "run_id": "01"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "repository-validation.yml", "run_id": True},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "repository-validation.yml", "run_id": "5", "run_attempt": "0"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "repository-validation.yml", "run_id": "5", "run_attempt": "01"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "repository-validation.yml", "run_id": "5", "run_attempt": False},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": " Release CI.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "Release CI.yml "},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": ".github/workflows/ Release CI.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "Release\tCI.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "Release\nCI.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": ".yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": ".github/workflows/../Release CI.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": ".github/workflows/sub/Release CI.yml"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "Release CI.yml?x=1"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "Release CI.yml#frag"},
        {"sha": SYNTHETIC_SHA, "repo": evidence.DEFAULT_REPO, "workflow": "..%2fRelease CI.yml"},
    ],
)
def test_fetch_rejects_invalid_identifiers_without_api_calls(monkeypatch, kwargs):
    calls = _github(monkeypatch, [_run(5, "push", "dev")], {5: SYNTHETIC_SHA})
    with pytest.raises(ValueError):
        evidence.fetch_github_ci_logs(**kwargs)
    assert calls["endpoints"] == []
    assert calls["log_downloads"] == []


@pytest.mark.parametrize(
    "attempt_override",
    [
        {"conclusion": "failure"},
        {"conclusion": "cancelled"},
        {"conclusion": "timed_out"},
        {"conclusion": "skipped"},
        {"status": "in_progress", "conclusion": None},
        {"status": "in_progress", "conclusion": "success"},
        {"status": "queued", "conclusion": None},
        {"status": None},
        {"conclusion": None},
        None,
        {"run_attempt": 2},
    ],
    ids=[
        "failure",
        "cancelled",
        "timed_out",
        "skipped",
        "in_progress_none",
        "in_progress_success",
        "queued",
        "missing_status",
        "missing_conclusion",
        "missing_attempt_404",
        "mismatched_attempt_num",
    ],
)
@pytest.mark.parametrize("options", [{"run_id": "5", "run_attempt": "1"}, {"run_attempt": "1"}],
                         ids=["explicit_run_attempt", "auto_run_attempt"])
def test_fetch_rejects_non_passing_attempt_even_when_latest_succeeded(monkeypatch, attempt_override, options):
    latest = _run(5, "push", "dev", run_attempt=2, status="completed", conclusion="success")
    attempt_1 = None if attempt_override is None else _run(5, "push", "dev", **{"run_attempt": 1, **attempt_override})
    jobs_1 = [
        _job(510, "validate", run_id=5, run_attempt=1),
        _job(511, "db-repository-tests", run_id=5, run_attempt=1),
    ]
    calls = _github(
        monkeypatch,
        [latest],
        {5: SYNTHETIC_SHA},
        attempts={(5, 1): attempt_1, (5, 2): latest},
        jobs_by_attempt={(5, 1): jobs_1},
    )
    with pytest.raises(ValueError):
        _fetch(**options)
    assert calls["log_downloads"] == []


@pytest.mark.parametrize(
    "latest_override",
    [
        {"status": "completed", "conclusion": "failure"},
        {"status": "in_progress", "conclusion": None},
    ],
    ids=["latest_failed", "latest_in_progress"],
)
@pytest.mark.parametrize(
    "options",
    [{"run_id": "5", "run_attempt": "1"}, {"run_attempt": "1"}],
    ids=["explicit_run_attempt", "auto_run_attempt"],
)
def test_fetch_reverse_attempt_uses_specified_passing_attempt(monkeypatch, latest_override, options):
    latest = _run(5, "push", "dev", run_attempt=2, **latest_override)
    attempt_1 = _run(5, "push", "dev", run_attempt=1, status="completed", conclusion="success")
    unit_raw = _make_raw_ci_log(SYNTHETIC_SHA, ["tests/u.py::test_a1 PASSED"])
    db_raw = _make_raw_ci_log(SYNTHETIC_SHA, ["tests/d.py::test_a1 PASSED"])
    jobs_1 = [
        _job(510, "validate", run_id=5, run_attempt=1),
        _job(511, "db-repository-tests", run_id=5, run_attempt=1),
    ]
    jobs_2 = [
        _job(520, "validate", run_id=5, run_attempt=2),
        _job(521, "db-repository-tests", run_id=5, run_attempt=2),
    ]
    calls = _github(
        monkeypatch,
        [latest],
        {5: SYNTHETIC_SHA},
        attempts={(5, 1): attempt_1, (5, 2): latest},
        jobs_by_attempt={(5, 1): jobs_1, (5, 2): jobs_2},
        logs_by_job={510: unit_raw, 511: db_raw},
    )
    fetched = _fetch(**options)
    assert any(ep.endswith("/runs/5/attempts/1") for ep in calls["endpoints"])
    assert fetched["run_id"] == "5"
    assert fetched["run_attempt"] == 1
    assert fetched["unit_job"] == "510"
    assert fetched["db_job"] == "511"
    assert fetched["unit_raw"] == unit_raw
    assert fetched["db_raw"] == db_raw
    assert calls["log_downloads"] == [510, 511]

    # 未指定 run_attempt 時沿用最新輪次（第 2 輪），必須拒絕且不得下載任何日誌。
    calls["log_downloads"].clear()
    with pytest.raises(ValueError):
        _fetch(run_id="5")
    assert calls["log_downloads"] == []
    with pytest.raises(ValueError):
        _fetch()
    assert calls["log_downloads"] == []


def test_fetch_auto_run_attempt_preserves_pr_exclusion_priority_and_fallback(monkeypatch):
    pr_run = _run(9, "pull_request", "dev", run_attempt=2, status="completed", conclusion="failure")
    main_run = _run(8, "push", "main", run_attempt=2, status="completed", conclusion="failure")
    newer_dev = _run(7, "push", "dev", run_attempt=2, status="completed", conclusion="failure")
    older_dev = _run(6, "push", "dev", run_attempt=2, status="in_progress", conclusion=None)
    newer_dev_att1 = _run(7, "push", "dev", run_attempt=1, status="completed", conclusion="failure")
    older_dev_att1 = _run(6, "push", "dev", run_attempt=1, status="completed", conclusion="success")
    main_att1 = _run(8, "push", "main", run_attempt=1, status="completed", conclusion="success")
    unit_raw = _make_raw_ci_log(SYNTHETIC_SHA, ["tests/u.py::test_ok PASSED"])
    db_raw = _make_raw_ci_log(SYNTHETIC_SHA, ["tests/d.py::test_ok PASSED"])
    calls = _github(
        monkeypatch,
        [pr_run, main_run, newer_dev, older_dev],
        {6: SYNTHETIC_SHA, 7: SYNTHETIC_SHA, 8: SYNTHETIC_SHA, 9: OTHER_SHA},
        attempts={(7, 1): newer_dev_att1, (6, 1): older_dev_att1, (8, 1): main_att1},
        jobs_by_attempt={
            (6, 1): [
                _job(610, "validate", run_id=6, run_attempt=1),
                _job(611, "db-repository-tests", run_id=6, run_attempt=1),
            ],
        },
        logs_by_job={610: unit_raw, 611: db_raw},
    )
    fetched = _fetch(run_attempt="1")
    assert fetched["run_id"] == "6"
    assert fetched["run_attempt"] == 1
    assert fetched["unit_job"] == "610"
    assert fetched["db_job"] == "611"
    assert calls["log_downloads"] == [610, 611]
    assert not any("/runs/9/" in ep for ep in calls["endpoints"])
    assert sum(1 for ep in calls["endpoints"] if ep.endswith("/runs/6/attempts/1")) == 1
    attempt_eps = [ep for ep in calls["endpoints"] if "/attempts/1" in ep and "/jobs" not in ep]
    assert attempt_eps[0].endswith("/runs/7/attempts/1")
    assert attempt_eps[1].endswith("/runs/6/attempts/1")


@pytest.mark.parametrize(
    "jobs_builder",
    [
        lambda: [_job(501, "validate", run_id=9, run_attempt=1), _job(502, "db-repository-tests", run_id=5, run_attempt=1)],
        lambda: [_job(501, "validate", run_id=5, run_attempt=2), _job(502, "db-repository-tests", run_id=5, run_attempt=1)],
        lambda: [_job(501, "validate", run_id=5, run_attempt=1, head_sha=OTHER_SHA), _job(502, "db-repository-tests", run_id=5, run_attempt=1)],
        lambda: [_job(501, "validate", run_id=None, run_attempt=1), _job(502, "db-repository-tests", run_id=5, run_attempt=1)],
        lambda: [_job(501, "validate", run_id=5, run_attempt=None), _job(502, "db-repository-tests", run_id=5, run_attempt=1)],
        lambda: [_job(501, "validate", run_id=5, run_attempt=1, head_sha=None), _job(502, "db-repository-tests", run_id=5, run_attempt=1)],
        lambda: [_job(501, "validate", run_id=5, run_attempt=1, status="in_progress"), _job(502, "db-repository-tests", run_id=5, run_attempt=1)],
        lambda: [_job(501, "validate", run_id=5, run_attempt=1, conclusion="failure"), _job(502, "db-repository-tests", run_id=5, run_attempt=1)],
        lambda: [
            _job(501, "validate", run_id=5, run_attempt=1),
            _job(503, "validate", run_id=5, run_attempt=1),
            _job(502, "db-repository-tests", run_id=5, run_attempt=1),
        ],
        lambda: [
            _job(501, "validate", run_id=5, run_attempt=1),
            _job(502, "db-repository-tests", run_id=5, run_attempt=1),
            _job(503, "db-migration-lifecycle", run_id=5, run_attempt=2),
        ],
        lambda: [
            _job(501, "validate", run_id=5, run_attempt=1),
            _job(502, "db-repository-tests", run_id=5, run_attempt=1),
            _job(503, "db-migration-lifecycle", run_id=5, run_attempt=1, conclusion="failure"),
        ],
    ],
    ids=[
        "wrong_run_id",
        "wrong_run_attempt",
        "wrong_head_sha",
        "missing_run_id",
        "missing_run_attempt",
        "missing_head_sha",
        "required_in_progress",
        "required_failure",
        "duplicate_validate",
        "optional_wrong_attempt",
        "optional_failure",
    ],
)
def test_fetch_rejects_job_ownership_and_status_mismatch(monkeypatch, jobs_builder):
    calls = _github(
        monkeypatch,
        [_run(5, "push", "dev")],
        {5: SYNTHETIC_SHA},
        jobs_by_attempt={(5, 1): jobs_builder()},
    )
    with pytest.raises(ValueError):
        _fetch(run_id="5", run_attempt="1")
    assert calls["log_downloads"] == []


def test_fetch_paginates_jobs_across_pages(monkeypatch):
    unit_raw = _make_raw_ci_log(SYNTHETIC_SHA, ["tests/u.py::test_ok PASSED"])
    db_raw = _make_raw_ci_log(SYNTHETIC_SHA, ["tests/d.py::test_ok PASSED"])
    jobs = [
        _job(501, "validate", run_id=5, run_attempt=1),
        _job(502, "db-repository-tests", run_id=5, run_attempt=1),
    ] + [_job(2000 + i, f"extra-{i}", run_id=5, run_attempt=1) for i in range(99)]
    assert len(jobs) == 101
    calls = _github(
        monkeypatch,
        [_run(5, "push", "dev")],
        {5: SYNTHETIC_SHA},
        jobs_by_attempt={(5, 1): jobs},
        logs_by_job={501: unit_raw, 502: db_raw},
    )
    fetched = _fetch(run_id="5", run_attempt="1")
    assert fetched["unit_job"] == "501"
    assert fetched["db_job"] == "502"
    assert calls["log_downloads"] == [501, 502]
    assert any("page=2" in ep for ep in calls["endpoints"])


@pytest.mark.parametrize(
    "page2_job",
    [
        _job(9999, "validate", run_id=5, run_attempt=1),
        _job(9999, "extra-98", run_id=5, run_attempt=2),
        _job(9999, "extra-98", run_id=9, run_attempt=1),
        _job(9999, "extra-98", run_id=5, run_attempt=1, head_sha=OTHER_SHA),
    ],
    ids=["dup_validate_on_page2", "wrong_attempt_on_page2", "wrong_run_id_on_page2", "wrong_sha_on_page2"],
)
def test_fetch_rejects_bad_job_on_later_page(monkeypatch, page2_job):
    jobs = [
        _job(501, "validate", run_id=5, run_attempt=1),
        _job(502, "db-repository-tests", run_id=5, run_attempt=1),
    ] + [_job(2000 + i, f"extra-{i}", run_id=5, run_attempt=1) for i in range(98)] + [page2_job]
    assert len(jobs) == 101
    calls = _github(
        monkeypatch,
        [_run(5, "push", "dev")],
        {5: SYNTHETIC_SHA},
        jobs_by_attempt={(5, 1): jobs},
    )
    with pytest.raises(ValueError):
        _fetch(run_id="5", run_attempt="1")
    assert calls["log_downloads"] == []


@pytest.mark.parametrize(
    "jobs_spec",
    [
        lambda qs: {
            "total_count": 101,
            "jobs": (
                [
                    _job(501, "validate", run_id=5, run_attempt=1),
                    _job(502, "db-repository-tests", run_id=5, run_attempt=1),
                ] + [_job(2000 + i, f"extra-{i}", run_id=5, run_attempt=1) for i in range(98)]
            ) if qs.get("page", ["1"])[0] == "1" else [],
        },
        lambda qs: {
            "jobs": [
                _job(501, "validate", run_id=5, run_attempt=1),
                _job(502, "db-repository-tests", run_id=5, run_attempt=1),
            ] + [_job(2000 + i, f"extra-{i}", run_id=5, run_attempt=1) for i in range(98)],
        },
    ],
    ids=["truncated_total_count_101", "missing_total_count_full_page"],
)
def test_fetch_rejects_incomplete_jobs_pagination(monkeypatch, jobs_spec):
    calls = _github(
        monkeypatch,
        [_run(5, "push", "dev")],
        {5: SYNTHETIC_SHA},
        jobs_by_attempt={(5, 1): jobs_spec},
    )
    with pytest.raises(ValueError, match="不完整|total_count"):
        _fetch(run_id="5", run_attempt="1")
    assert calls["log_downloads"] == []


def test_select_attempt_jobs_rejects_incomplete_total_count():
    jobs_100 = [
        _job(501, "validate", run_id=5, run_attempt=1),
        _job(502, "db-repository-tests", run_id=5, run_attempt=1),
    ] + [_job(2000 + i, f"extra-{i}", run_id=5, run_attempt=1) for i in range(98)]
    with pytest.raises(ValueError, match="不完整"):
        evidence._select_attempt_jobs(
            {"total_count": 101, "jobs": jobs_100},
            run_id=5,
            run_attempt=1,
            sha=SYNTHETIC_SHA,
        )


def test_fetch_paginates_workflow_runs_and_rejects_truncated(monkeypatch):
    pr_runs = [_run(1000 + i, "pull_request", "dev") for i in range(100)]
    target_run = _run(5, "push", "dev")
    calls = _github(
        monkeypatch,
        pr_runs + [target_run],
        {5: SYNTHETIC_SHA},
    )
    fetched = _fetch()
    assert fetched["run_id"] == "5"
    assert any("page=2" in ep for ep in calls["endpoints"])

    calls_trunc = _github(
        monkeypatch,
        [target_run],
        {5: SYNTHETIC_SHA},
        workflow_runs=lambda wf, qs: (
            {"total_count": 101, "workflow_runs": pr_runs}
            if qs.get("page", ["1"])[0] == "1"
            else {"total_count": 101, "workflow_runs": []}
        ),
    )
    with pytest.raises(ValueError, match="不完整"):
        _fetch()
    assert calls_trunc["log_downloads"] == []


@pytest.mark.parametrize(
    "scenario",
    [
        "other_yml",
        "failed_attempt",
        "failed_attempt_auto",
        "job_ownership",
        "missing_repo_auto",
        "missing_repo_explicit",
        "padded_pr_auto",
        "padded_pr_explicit",
        "incomplete_jobs_pagination",
        "wrong_workflow_ref",
        "loose_workflow_prefix_ref",
    ],
)
def test_collect_cli_from_github_rejects_without_writing_receipts(monkeypatch, tmp_path, capsys, scenario):
    out_dir = tmp_path / "out"
    if scenario == "other_yml":
        run = _run(5, "push", "dev", workflow_id=OTHER_WORKFLOW_ID, path=OTHER_WORKFLOW_PATH)
        calls = _github(monkeypatch, [run], {5: SYNTHETIC_SHA})
        extra = ["--run-id", "5"]
        expected_text = "工作流"
    elif scenario == "wrong_workflow_ref":
        run = _run(5, "push", "main", path=f"{VALIDATION_WORKFLOW_PATH}@dev")
        calls = _github(monkeypatch, [run], {5: SYNTHETIC_SHA}, workflow_runs=[run])
        extra = ["--run-id", "5", "--run-attempt", "1"]
        expected_text = "不屬於指定工作流"
    elif scenario == "loose_workflow_prefix_ref":
        run = _run(5, "push", "main", path=f"{VALIDATION_WORKFLOW_PATH}.bak@main")
        calls = _github(monkeypatch, [run], {5: SYNTHETIC_SHA}, workflow_runs=[run])
        extra = ["--run-id", "5", "--run-attempt", "1"]
        expected_text = "不屬於指定工作流"
    elif scenario == "failed_attempt":
        latest = _run(5, "push", "dev", run_attempt=2, status="completed", conclusion="success")
        attempt_1 = _run(5, "push", "dev", run_attempt=1, status="completed", conclusion="failure")
        calls = _github(
            monkeypatch,
            [latest],
            {5: SYNTHETIC_SHA},
            attempts={(5, 1): attempt_1, (5, 2): latest},
        )
        extra = ["--run-id", "5", "--run-attempt", "1"]
        expected_text = "未成功完成"
    elif scenario == "failed_attempt_auto":
        latest = _run(5, "push", "dev", run_attempt=2, status="completed", conclusion="success")
        attempt_1 = _run(5, "push", "dev", run_attempt=1, status="completed", conclusion="failure")
        calls = _github(
            monkeypatch,
            [latest],
            {5: SYNTHETIC_SHA},
            attempts={(5, 1): attempt_1, (5, 2): latest},
        )
        extra = ["--run-attempt", "1"]
        expected_text = "未成功完成"
    elif scenario in ("missing_repo_auto", "missing_repo_explicit"):
        run = _run(5, "push", "dev")
        del run["repository"]
        calls = _github(monkeypatch, [run], {5: SYNTHETIC_SHA})
        extra = [] if scenario == "missing_repo_auto" else ["--run-id", "5"]
        expected_text = "找不到" if scenario == "missing_repo_auto" else "repository"
    elif scenario in ("padded_pr_auto", "padded_pr_explicit"):
        run = _run(5, "pull_request_target ", "claude/task")
        calls = _github(monkeypatch, [run], {5: OTHER_SHA})
        extra = [] if scenario == "padded_pr_auto" else ["--run-id", "5"]
        expected_text = "PR 執行"
    elif scenario == "incomplete_jobs_pagination":
        run = _run(5, "push", "dev")
        jobs_100 = [
            _job(501, "validate", run_id=5, run_attempt=1),
            _job(502, "db-repository-tests", run_id=5, run_attempt=1),
        ] + [_job(2000 + i, f"extra-{i}", run_id=5, run_attempt=1) for i in range(98)]
        calls = _github(
            monkeypatch,
            [run],
            {5: SYNTHETIC_SHA},
            jobs_by_attempt={
                (5, 1): lambda qs: {
                    "total_count": 101,
                    "jobs": jobs_100 if qs.get("page", ["1"])[0] == "1" else [],
                }
            },
        )
        extra = ["--run-id", "5", "--run-attempt", "1"]
        expected_text = "不完整"
    else:
        run = _run(5, "push", "dev")
        jobs = [
            _job(501, "validate", run_id=5, run_attempt=2),
            _job(502, "db-repository-tests", run_id=5, run_attempt=1),
        ]
        calls = _github(monkeypatch, [run], {5: SYNTHETIC_SHA}, jobs_by_attempt={(5, 1): jobs})
        extra = ["--run-id", "5", "--run-attempt", "1"]
        expected_text = "工作歸屬不符"

    with pytest.raises(SystemExit) as excinfo:
        evidence.collect_main([
            "--sha", SYNTHETIC_SHA,
            "--from-github",
            "--workflow", "repository-validation.yml",
            *extra,
            "--no-scenarios",
            "--output-dir", str(out_dir),
        ])
    assert excinfo.value.code == 2
    stderr = capsys.readouterr().err
    assert expected_text in stderr
    assert calls["log_downloads"] == []
    assert not out_dir.exists()


@pytest.mark.parametrize(
    "selector_args",
    [["--run-id", "7", "--run-attempt", "1"], ["--run-attempt", "1"]],
    ids=["explicit_run_attempt", "auto_run_attempt"],
)
def test_collect_cli_from_github_reverse_attempt_builds_72_row_receipts(monkeypatch, tmp_path, capsys, selector_args):
    template_rows, unit_cases, db_cases = _template_and_scenarios()
    repo, template_path, _, target_sha = _make_template_git_repo(tmp_path, template_rows)
    unit_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases])
    db_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases])
    migration_raw = _make_raw_ci_log(target_sha, ["migration ok"])

    latest = _run(7, "push", "dev", head_sha=target_sha, run_attempt=2, status="completed", conclusion="failure")
    attempt_1 = _run(7, "push", "dev", head_sha=target_sha, run_attempt=1, status="completed", conclusion="success")
    jobs_1 = [
        _job(710, "validate", run_id=7, run_attempt=1, head_sha=target_sha),
        _job(711, "db-repository-tests", run_id=7, run_attempt=1, head_sha=target_sha),
        _job(712, "db-migration-lifecycle", run_id=7, run_attempt=1, head_sha=target_sha),
    ]
    calls = _github(
        monkeypatch,
        [latest],
        {7: target_sha},
        attempts={(7, 1): attempt_1, (7, 2): latest},
        jobs_by_attempt={(7, 1): jobs_1},
        logs_by_job={710: unit_raw, 711: db_raw, 712: migration_raw},
    )

    out_dir = tmp_path / "out"
    code = evidence.collect_main([
        "--sha", target_sha,
        "--template", str(template_path),
        "--repo-root", str(repo),
        "--from-github",
        "--workflow", ".github/workflows/repository-validation.yml",
        *selector_args,
        "--output-dir", str(out_dir),
    ])
    assert code == 1
    assert calls["log_downloads"] == [710, 711, 712]
    summary = json.loads(capsys.readouterr().out)
    assert summary["run_id"] == "7"
    assert summary["run_attempt"] == 1
    assert summary["audit_counts"] == {
        "passed": 69, "failed": 0, "skipped": 0, "not_run": 0, "external_pending": 3,
    }
    assert summary["audit_gap_ids"] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]
    assert summary["audit_error_count"] == 0
    assert summary["scenario_cases_checked"] == 32
    assert summary["scenario_failures"] == []
    assert summary["jobs"]["validate"]["job"] == "710"
    assert summary["jobs"]["validate"]["original_log_sha256"] == hashlib.sha256(unit_raw).hexdigest()
    assert summary["jobs"]["db-repository-tests"]["job"] == "711"
    assert summary["jobs"]["db-repository-tests"]["original_log_sha256"] == hashlib.sha256(db_raw).hexdigest()
    assert summary["jobs"]["db-migration-lifecycle"]["job"] == "712"
    assert summary["jobs"]["db-migration-lifecycle"]["original_log_sha256"] == hashlib.sha256(migration_raw).hexdigest()

    unit_receipt = json.loads((out_dir / "unit.json").read_text(encoding="utf-8"))
    db_receipt = json.loads((out_dir / "db.json").read_text(encoding="utf-8"))
    assert unit_receipt["run_id"] == "7"
    assert unit_receipt["run_attempt"] == 1
    assert unit_receipt["job"] == "710"
    assert unit_receipt["original_log_sha256"] == hashlib.sha256(unit_raw).hexdigest()
    assert db_receipt["run_id"] == "7"
    assert db_receipt["run_attempt"] == 1
    assert db_receipt["job"] == "711"
    assert db_receipt["original_log_sha256"] == hashlib.sha256(db_raw).hexdigest()

    audit_proc = _run_audit(target_sha, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["complete"] is False
    assert report["counts"] == summary["audit_counts"]
    assert report["errors"] == []
    assert [gap["id"] for gap in report["gaps"]] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]


@pytest.mark.parametrize("target", ["both", "attempt_only"], ids=["both", "attempt_only"])
@pytest.mark.parametrize(
    "event,extra",
    [
        ("pull_request_review", []),
        ("pull_request_review_comment", ["--run-id", "5", "--run-attempt", "1"]),
    ],
    ids=["review_auto", "review_comment_explicit_5_1"],
)
def test_collect_cli_from_github_other_workflow_rejects_pr_review_events(
    monkeypatch, tmp_path, capsys, target, event, extra
):
    template_rows, unit_cases, db_cases = _template_and_scenarios()
    repo, template_path, _, target_sha = _make_template_git_repo(tmp_path, template_rows)
    unit_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases])
    db_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases])
    base_run = _run(
        5, "push", "dev",
        workflow_id=OTHER_WORKFLOW_ID,
        path=OTHER_WORKFLOW_PATH,
        head_sha=target_sha,
    )
    ev_run = dict(base_run, event=event)
    runs = [base_run] if target == "attempt_only" else [ev_run]
    jobs = [
        _job(50, "validate", run_id=5, run_attempt=1, head_sha=target_sha),
        _job(51, "db-repository-tests", run_id=5, run_attempt=1, head_sha=target_sha),
    ]
    calls = _github(
        monkeypatch,
        runs,
        {5: target_sha},
        attempts={(5, 1): ev_run},
        jobs_by_attempt={(5, 1): jobs},
        logs_by_job={50: unit_raw, 51: db_raw},
    )
    out_dir = tmp_path / "out"
    with pytest.raises(SystemExit) as excinfo:
        evidence.collect_main([
            "--sha", target_sha,
            "--template", str(template_path),
            "--repo-root", str(repo),
            "--from-github",
            "--workflow", "other.yml",
            *extra,
            "--output-dir", str(out_dir),
        ])
    assert excinfo.value.code == 2
    assert "PR 執行" in capsys.readouterr().err
    assert calls["log_downloads"] == []
    assert not out_dir.exists()


@pytest.mark.parametrize("target", ["both", "attempt_only"], ids=["both", "attempt_only"])
@pytest.mark.parametrize(
    "head_branch,path_value",
    [
        ("main", VALIDATION_WORKFLOW_PATH),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@main"),
        ("dev", f"{VALIDATION_WORKFLOW_PATH}@dev"),
        ("release/v1.0", f"{VALIDATION_WORKFLOW_PATH}@release/v1.0"),
        ("release/pkg@1.2.3", f"{VALIDATION_WORKFLOW_PATH}@release/pkg@1.2.3"),
        ("release/pkg@1.2.3", f"{VALIDATION_WORKFLOW_PATH}@refs/heads/release/pkg@1.2.3"),
        ("fix/#674", f"{VALIDATION_WORKFLOW_PATH}@fix/#674"),
        ("fix/#674", f"{VALIDATION_WORKFLOW_PATH}@refs/heads/fix/#674"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@refs/heads/main"),
        ("v1.0.0", f"{VALIDATION_WORKFLOW_PATH}@refs/tags/v1.0.0"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@{SYNTHETIC_SHA}"),
        (None, f"{VALIDATION_WORKFLOW_PATH}@{SYNTHETIC_SHA}"),
    ],
    ids=[
        "bare_path",
        "at_main",
        "at_dev",
        "at_release_branch",
        "at_release_pkg_at_ver",
        "at_refs_heads_release_pkg_at_ver",
        "at_fix_hash_674",
        "at_refs_heads_fix_hash_674",
        "at_refs_heads_main",
        "at_refs_tags_v1_0_0",
        "at_full_sha_with_branch",
        "at_full_sha_without_branch",
    ],
)
@pytest.mark.parametrize(
    "options",
    [{}, {"run_attempt": "1"}, {"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
    ids=["auto", "auto_run_attempt", "explicit_run", "explicit_run_attempt"],
)
def test_fetch_accepts_verifiable_workflow_path_refs(monkeypatch, target, head_branch, path_value, options):
    bare_run = _run(5, "push", head_branch, path=VALIDATION_WORKFLOW_PATH)
    ref_run = _run(5, "push", head_branch, path=path_value)
    runs = [ref_run] if target == "both" else [bare_run]
    calls = _github(
        monkeypatch,
        runs,
        {5: SYNTHETIC_SHA},
        attempts={(5, 1): ref_run},
        workflow_runs=runs,
    )
    fetched = _fetch(**options)
    assert fetched["run_id"] == "5"
    assert fetched["run_attempt"] == 1
    assert calls["log_downloads"] == [50, 51]


@pytest.mark.parametrize("target", ["both", "attempt_only"], ids=["both", "attempt_only"])
@pytest.mark.parametrize(
    "head_branch,bad_path",
    [
        ("main", f"{OTHER_WORKFLOW_PATH}@main"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}.bak@main"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}/extra@main"),
        ("main", f"./{VALIDATION_WORKFLOW_PATH}@main"),
        ("main", f"{evidence.DEFAULT_REPO}/{VALIDATION_WORKFLOW_PATH}@main"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@dev"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@refs/heads/dev"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@MAIN"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@{OTHER_SHA}"),
        (OTHER_SHA, f"{VALIDATION_WORKFLOW_PATH}@{OTHER_SHA}"),
        (OTHER_SHA.upper(), f"{VALIDATION_WORKFLOW_PATH}@{OTHER_SHA.upper()}"),
        (OTHER_SHA, f"{VALIDATION_WORKFLOW_PATH}@refs/heads/{OTHER_SHA}"),
        (f"refs/heads/{OTHER_SHA}", f"{VALIDATION_WORKFLOW_PATH}@refs/heads/{OTHER_SHA}"),
        (f"refs/tags/{OTHER_SHA}", f"{VALIDATION_WORKFLOW_PATH}@refs/tags/{OTHER_SHA}"),
        ("release/v1.lock", f"{VALIDATION_WORKFLOW_PATH}@release/v1.lock"),
        ("release/.hidden", f"{VALIDATION_WORKFLOW_PATH}@release/.hidden"),
        ("branch.", f"{VALIDATION_WORKFLOW_PATH}@branch."),
        ("a@{1}", f"{VALIDATION_WORKFLOW_PATH}@a@{1}"),
        ("@", f"{VALIDATION_WORKFLOW_PATH}@@"),
        ("refs/pull/1/merge", f"{VALIDATION_WORKFLOW_PATH}@refs/pull/1/merge"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@main "),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@ main"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@main@extra"),
        ("main", f"{VALIDATION_WORKFLOW_PATH}@a..b"),
        (None, f"{VALIDATION_WORKFLOW_PATH}@main"),
    ],
    ids=[
        "other_file_valid_ref",
        "loose_suffix_bak",
        "loose_suffix_subpath",
        "dot_slash_prefix",
        "repo_prefix",
        "empty_ref",
        "wrong_branch_ref",
        "wrong_refs_heads_ref",
        "case_mismatch_ref",
        "wrong_sha_ref",
        "other_sha_as_branch",
        "other_sha_upper_as_branch",
        "other_sha_as_refs_heads_from_short",
        "other_sha_refs_heads_both",
        "other_sha_refs_tags_both",
        "lock_suffix_ref",
        "hidden_segment_ref",
        "trailing_dot_ref",
        "reflog_at_brace_ref",
        "single_at_ref",
        "pr_merge_ref",
        "trailing_space_ref",
        "leading_space_ref",
        "double_at_ref",
        "dot_dot_ref",
        "branch_ref_without_head_branch",
    ],
)
@pytest.mark.parametrize(
    "options",
    [{}, {"run_attempt": "1"}, {"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
    ids=["auto", "auto_run_attempt", "explicit_run", "explicit_run_attempt"],
)
def test_fetch_rejects_invalid_or_unverifiable_workflow_path_refs(
    monkeypatch, target, head_branch, bad_path, options
):
    bare_run = _run(5, "push", head_branch, path=VALIDATION_WORKFLOW_PATH)
    bad_run = _run(5, "push", head_branch, path=bad_path)
    runs = [bad_run] if target == "both" else [bare_run]
    calls = _github(
        monkeypatch,
        runs,
        {5: SYNTHETIC_SHA},
        attempts={(5, 1): bad_run},
        workflow_runs=runs,
    )
    if "run_id" in options or target == "attempt_only":
        with pytest.raises(ValueError, match="不屬於指定工作流"):
            _fetch(**options)
    else:
        with pytest.raises(ValueError):
            _fetch(**options)
    assert calls["log_downloads"] == []


@pytest.mark.parametrize(
    "branch_name,ref_suffix",
    [
        ("main", "@main"),
        ("release/pkg@1.2.3", "@release/pkg@1.2.3"),
        ("fix/#674", "@fix/#674"),
        ("main", "TARGET_SHA"),
    ],
    ids=["main", "release_pkg_at_ver", "fix_hash_674", "candidate_sha"],
)
@pytest.mark.parametrize(
    "selector_args",
    [["--run-id", "5", "--run-attempt", "1"], []],
    ids=["explicit_5_1", "auto"],
)
def test_collect_cli_from_github_with_workflow_path_ref_builds_72_row_receipts(
    monkeypatch, tmp_path, capsys, branch_name, ref_suffix, selector_args
):
    template_rows, unit_cases, db_cases = _template_and_scenarios()
    repo, template_path, _, target_sha = _make_template_git_repo(tmp_path, template_rows)
    unit_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases])
    db_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases])
    actual_suffix = f"@{target_sha}" if ref_suffix == "TARGET_SHA" else ref_suffix
    run = _run(5, "push", branch_name, head_sha=target_sha, path=f"{VALIDATION_WORKFLOW_PATH}{actual_suffix}")
    jobs = [
        _job(50, "validate", run_id=5, run_attempt=1, head_sha=target_sha),
        _job(51, "db-repository-tests", run_id=5, run_attempt=1, head_sha=target_sha),
    ]
    calls = _github(
        monkeypatch,
        [run],
        {5: target_sha},
        workflow_runs=[run],
        jobs_by_attempt={(5, 1): jobs},
        logs_by_job={50: unit_raw, 51: db_raw},
    )
    out_dir = tmp_path / "out"
    code = evidence.collect_main([
        "--sha", target_sha,
        "--template", str(template_path),
        "--repo-root", str(repo),
        "--from-github",
        "--workflow", "repository-validation.yml",
        *selector_args,
        "--output-dir", str(out_dir),
    ])
    assert code == 1
    assert calls["log_downloads"] == [50, 51]
    summary = json.loads(capsys.readouterr().out)
    assert summary["run_id"] == "5"
    assert summary["run_attempt"] == 1
    assert summary["audit_counts"] == {
        "passed": 69, "failed": 0, "skipped": 0, "not_run": 0, "external_pending": 3,
    }
    assert summary["audit_gap_ids"] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]
    assert summary["audit_error_count"] == 0
    assert summary["scenario_cases_checked"] == 32
    assert summary["scenario_failures"] == []
    assert summary["jobs"]["validate"]["original_log_sha256"] == hashlib.sha256(unit_raw).hexdigest()
    assert summary["jobs"]["db-repository-tests"]["original_log_sha256"] == hashlib.sha256(db_raw).hexdigest()

    audit_proc = _run_audit(target_sha, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["complete"] is False
    assert report["counts"] == summary["audit_counts"]
    assert report["errors"] == []
    assert [gap["id"] for gap in report["gaps"]] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]


@pytest.mark.parametrize("target", ["both", "attempt_only"], ids=["both", "attempt_only"])
@pytest.mark.parametrize(
    "bad_ref",
    [OTHER_SHA, "release/v1.lock", "release/.hidden", "branch."],
    ids=["other_sha_both", "lock_suffix", "hidden_segment", "trailing_dot"],
)
@pytest.mark.parametrize(
    "selector_args",
    [[], ["--run-id", "5", "--run-attempt", "1"]],
    ids=["auto", "explicit_5_1"],
)
def test_collect_cli_from_github_rejects_invalid_workflow_path_refs(
    monkeypatch, tmp_path, capsys, target, bad_ref, selector_args
):
    template_rows, unit_cases, db_cases = _template_and_scenarios()
    repo, template_path, _, target_sha = _make_template_git_repo(tmp_path, template_rows)
    unit_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases])
    db_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases])
    bare_run = _run(5, "push", bad_ref, head_sha=target_sha, path=VALIDATION_WORKFLOW_PATH)
    bad_run = _run(5, "push", bad_ref, head_sha=target_sha, path=f"{VALIDATION_WORKFLOW_PATH}@{bad_ref}")
    runs = [bad_run] if target == "both" else [bare_run]
    jobs = [
        _job(50, "validate", run_id=5, run_attempt=1, head_sha=target_sha),
        _job(51, "db-repository-tests", run_id=5, run_attempt=1, head_sha=target_sha),
    ]
    calls = _github(
        monkeypatch,
        runs,
        {5: target_sha},
        attempts={(5, 1): bad_run},
        workflow_runs=runs,
        jobs_by_attempt={(5, 1): jobs},
        logs_by_job={50: unit_raw, 51: db_raw},
    )
    out_dir = tmp_path / "out"
    with pytest.raises(SystemExit) as excinfo:
        evidence.collect_main([
            "--sha", target_sha,
            "--template", str(template_path),
            "--repo-root", str(repo),
            "--from-github",
            "--workflow", str(VALIDATION_WORKFLOW_ID),
            *selector_args,
            "--output-dir", str(out_dir),
        ])
    assert excinfo.value.code == 2
    stderr = capsys.readouterr().err
    assert ("不屬於指定工作流" in stderr) or ("找不到" in stderr)
    assert calls["log_downloads"] == []
    assert not out_dir.exists()


@pytest.mark.parametrize(
    "wf_ref",
    ["1001", 1001, "Release CI.yml", ".github/workflows/Release CI.yml"],
    ids=["id_str", "id_int", "filename", "full_path"],
)
@pytest.mark.parametrize(
    "path_kind",
    ["bare", "at_dev", "at_sha"],
)
@pytest.mark.parametrize(
    "options",
    [{}, {"run_attempt": "1"}, {"run_id": "5"}, {"run_id": "5", "run_attempt": "1"}],
    ids=["auto", "auto_run_attempt", "explicit_run", "explicit_run_attempt"],
)
def test_fetch_accepts_workflow_filename_with_internal_spaces(monkeypatch, wf_ref, path_kind, options):
    wf = {"id": VALIDATION_WORKFLOW_ID, "path": ".github/workflows/Release CI.yml"}
    if path_kind == "bare":
        run_path = wf["path"]
    elif path_kind == "at_dev":
        run_path = f"{wf['path']}@dev"
    else:
        run_path = f"{wf['path']}@{SYNTHETIC_SHA}"
    run = _run(5, "push", "dev", path=run_path)
    calls = _github(monkeypatch, [run], {5: SYNTHETIC_SHA}, workflows=[wf], workflow_runs=[run])
    fetched = evidence.fetch_github_ci_logs(
        sha=SYNTHETIC_SHA, repo=evidence.DEFAULT_REPO, workflow=wf_ref, **options
    )
    assert fetched["run_id"] == "5"
    assert fetched["run_attempt"] == 1
    assert calls["log_downloads"] == [50, 51]
    assert not any(" " in ep for ep in calls["endpoints"])
    if isinstance(wf_ref, str) and not wf_ref.isdigit():
        assert any(ep.endswith("/actions/workflows/Release%20CI.yml") for ep in calls["endpoints"])


@pytest.mark.parametrize(
    "wf_ref,api_path,run_path",
    [
        ("1001", ".github/workflows/Release-CI.yml", ".github/workflows/Release CI.yml"),
        ("Release CI.yml", ".github/workflows/Release-CI.yml", ".github/workflows/Release-CI.yml"),
        ("1001", ".github/workflows/../Release CI.yml", ".github/workflows/../Release CI.yml"),
        ("1001", ".github/workflows/sub/Release CI.yml", ".github/workflows/sub/Release CI.yml"),
        ("1001", ".github/workflows/ Release CI.yml", ".github/workflows/ Release CI.yml"),
        ("1001", ".github/workflows/Release CI.yml", ".github/workflows/Release-CI.yml"),
        ("Release%20CI.yml", ".github/workflows/Release CI.yml", ".github/workflows/Release CI.yml"),
    ],
    ids=[
        "id_run_path_mismatch",
        "filename_api_returns_other_file",
        "api_returns_parent_traversal",
        "api_returns_subdir_path",
        "api_returns_leading_space",
        "run_path_other_file",
        "pre_encoded_filename_double_encoded",
    ],
)
def test_fetch_rejects_spaced_workflow_mismatches_and_traversal_responses(
    monkeypatch, wf_ref, api_path, run_path
):
    wf = {"id": VALIDATION_WORKFLOW_ID, "path": api_path}
    run = _run(5, "push", "dev", path=run_path)
    calls = _github(monkeypatch, [run], {5: SYNTHETIC_SHA}, workflows=[wf], workflow_runs=[run])
    with pytest.raises(ValueError):
        evidence.fetch_github_ci_logs(
            sha=SYNTHETIC_SHA,
            repo=evidence.DEFAULT_REPO,
            workflow=wf_ref,
            run_id="5",
            run_attempt="1",
        )
    assert calls["log_downloads"] == []


@pytest.mark.parametrize(
    "wf_arg",
    ["1001", "Release CI.yml", ".github/workflows/Release CI.yml"],
    ids=["id_str", "filename", "full_path"],
)
@pytest.mark.parametrize(
    "selector_args",
    [[], ["--run-id", "5", "--run-attempt", "1"]],
    ids=["auto", "explicit_5_1"],
)
def test_collect_cli_from_github_workflow_with_internal_space_builds_72_row_receipts(
    monkeypatch, tmp_path, capsys, wf_arg, selector_args
):
    template_rows, unit_cases, db_cases = _template_and_scenarios()
    repo, template_path, _, target_sha = _make_template_git_repo(tmp_path, template_rows)
    unit_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases])
    db_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases])
    wf = {"id": VALIDATION_WORKFLOW_ID, "path": ".github/workflows/Release CI.yml"}
    run = _run(5, "push", "dev", head_sha=target_sha, path=wf["path"])
    jobs = [
        _job(50, "validate", run_id=5, run_attempt=1, head_sha=target_sha),
        _job(51, "db-repository-tests", run_id=5, run_attempt=1, head_sha=target_sha),
    ]
    calls = _github(
        monkeypatch,
        [run],
        {5: target_sha},
        workflows=[wf],
        workflow_runs=[run],
        jobs_by_attempt={(5, 1): jobs},
        logs_by_job={50: unit_raw, 51: db_raw},
    )
    out_dir = tmp_path / "out"
    code = evidence.collect_main([
        "--sha", target_sha,
        "--template", str(template_path),
        "--repo-root", str(repo),
        "--from-github",
        "--workflow", wf_arg,
        *selector_args,
        "--output-dir", str(out_dir),
    ])
    assert code == 1
    assert calls["log_downloads"] == [50, 51]
    assert not any(" " in ep for ep in calls["endpoints"])
    summary = json.loads(capsys.readouterr().out)
    assert summary["run_id"] == "5"
    assert summary["run_attempt"] == 1
    assert summary["audit_counts"] == {
        "passed": 69, "failed": 0, "skipped": 0, "not_run": 0, "external_pending": 3,
    }
    assert summary["audit_gap_ids"] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]
    assert summary["audit_error_count"] == 0
    assert summary["scenario_cases_checked"] == 32
    assert summary["scenario_failures"] == []

    audit_proc = _run_audit(target_sha, out_dir / "rows.json")
    assert audit_proc.returncode == 1, audit_proc.stderr
    report = json.loads(audit_proc.stdout)
    assert report["complete"] is False
    assert report["counts"] == summary["audit_counts"]
    assert report["errors"] == []


@pytest.mark.parametrize(
    "api_path,run_path",
    [
        (".github/workflows/Release CI.yml", ".github/workflows/Release-CI.yml"),
        (".github/workflows/../Release CI.yml", ".github/workflows/../Release CI.yml"),
    ],
    ids=["wrong_run_file", "traversal_api_path"],
)
def test_collect_cli_from_github_rejects_spaced_workflow_mismatch_and_traversal(
    monkeypatch, tmp_path, capsys, api_path, run_path
):
    template_rows, unit_cases, db_cases = _template_and_scenarios()
    repo, template_path, _, target_sha = _make_template_git_repo(tmp_path, template_rows)
    unit_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in unit_cases])
    db_raw = _make_raw_ci_log(target_sha, [f"{c} PASSED [ 50%]" for c in db_cases])
    wf = {"id": VALIDATION_WORKFLOW_ID, "path": api_path}
    run = _run(5, "push", "dev", head_sha=target_sha, path=run_path)
    jobs = [
        _job(50, "validate", run_id=5, run_attempt=1, head_sha=target_sha),
        _job(51, "db-repository-tests", run_id=5, run_attempt=1, head_sha=target_sha),
    ]
    calls = _github(
        monkeypatch,
        [run],
        {5: target_sha},
        workflows=[wf],
        workflow_runs=[run],
        jobs_by_attempt={(5, 1): jobs},
        logs_by_job={50: unit_raw, 51: db_raw},
    )
    out_dir = tmp_path / "out"
    with pytest.raises(SystemExit) as excinfo:
        evidence.collect_main([
            "--sha", target_sha,
            "--template", str(template_path),
            "--repo-root", str(repo),
            "--from-github",
            "--workflow", "1001",
            "--run-id", "5",
            "--run-attempt", "1",
            "--output-dir", str(out_dir),
        ])
    assert excinfo.value.code == 2
    assert calls["log_downloads"] == []
    assert not out_dir.exists()
