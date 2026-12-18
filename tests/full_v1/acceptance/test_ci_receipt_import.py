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
JOBS = {CANDIDATE: "154315247571", MERGE: "154315282301"}  # #50 job ID（去識別化）
RUNS = {CANDIDATE: "900000000001", MERGE: "900000000002"}  # 獨立去識別化 run_id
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
            row.update(run_id=RUNS.get(sha, RUNS[CANDIDATE]), run_attempt=1,
                       job=JOBS.get(sha, JOBS[CANDIDATE]))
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
        sha, RUNS[sha], "1", JOBS[sha])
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
    write_log(tmp_path, log_text(CANDIDATE), "a1.log")
    write_log(tmp_path, log_text(CANDIDATE).replace("T10:00:", "T10:01:"), "a2.log")
    rows = rows_for(CANDIDATE, "a1.log")
    rows[1].update(receipt="a2.log", run_attempt=2)
    report = audit(tmp_path, rows)
    assert report["counts"]["passed"] == 2
    got = sorted((r["receipt"], r["run_attempt"], [c["id"] for c in r["cases"]])
                 for r in report["raw_receipts"])
    assert got == [("a1.log", "1", ["V1-AT-001"]), ("a2.log", "2", ["V1-AT-002"])]
    assert report["raw_receipts"][0]["cases"][0]["case"] == CASES[0]


def test_same_log_with_contradicting_binding_rejected(tmp_path):
    write_log(tmp_path, log_text(CANDIDATE))
    old = audit(tmp_path, rows_for(CANDIDATE))
    assert old["counts"]["passed"] == 2  # 一致綁定仍認列
    rows = rows_for(CANDIDATE)
    rows[1].update(run_id="other", run_attempt=2, job="other")
    report = audit(tmp_path, rows)
    assert report["counts"]["passed"] == 0 and report["raw_receipts"] == []
    got = issues(report)
    assert got["V1-AT-001"] == got["V1-AT-002"] == ["conflicting_receipt_binding"]


def test_checkout_must_be_group_and_precede_results(tmp_path):
    base = log_text(CANDIDATE).splitlines()
    # 去掉 checkout 群組，只剩一般 git log
    plain = base[:1] + base[2:4] + base[5:]
    write_log(tmp_path, "\n".join(plain) + "\n")
    report = audit(tmp_path, rows_for(CANDIDATE))
    assert report["counts"]["passed"] == 0
    assert issues(report)["V1-AT-001"] == ["missing_checkout_sha"]
    # 測完才 checkout
    late = base[:1] + base[5:] + base[1:5]
    write_log(tmp_path, "\n".join(late) + "\n")
    report = audit(tmp_path, rows_for(CANDIDATE))
    assert report["counts"]["passed"] == 0
    assert issues(report)["V1-AT-001"] == ["missing_result"]
    # 合法格式回歸
    write_log(tmp_path, "\n".join(base) + "\n")
    assert audit(tmp_path, rows_for(CANDIDATE))["counts"]["passed"] == 2


def test_every_checkout_step_must_be_verified(tmp_path):
    L = log_text(CANDIDATE).splitlines()
    for extra in ([L[1], "HEAD is now at fd0450e Merge", L[4]], [L[1]]):
        write_log(tmp_path, "\n".join(L[:5] + extra + L[5:]) + "\n")
        report = audit(tmp_path, rows_for(CANDIDATE))
        assert report["counts"]["passed"] == 0 and report["raw_receipts"] == []
        assert issues(report)["V1-AT-001"] == ["ambiguous_checkout_sha"]
    # 第二次 checkout 有命令但輸出不完整
    broken = L[:5] + [L[1], L[2], "'abc123'", L[4]] + L[5:]
    write_log(tmp_path, "\n".join(broken) + "\n")
    assert issues(audit(tmp_path, rows_for(CANDIDATE)))["V1-AT-001"] == ["ambiguous_checkout_sha"]
    # 同版多次檢出仍認列
    ok = L[:5] + L[1:5] + L[5:]
    write_log(tmp_path, "\n".join(ok) + "\n")
    report = audit(tmp_path, rows_for(CANDIDATE))
    assert report["counts"]["passed"] == 2 and report["raw_receipts"][0]["checkout_count"] == 2


def test_deidentified_50_step_boundary(tmp_path):
    """輸入群組先結束，Checking out the ref 群組結束後才輸出 git log %H。"""
    head = ["Current runner version: '2.0'",
            "##[group]Run actions/checkout@v4", "with:", "  repository: x/y", "##[endgroup]",
            "Syncing repository: x/y",
            "##[group]Checking out the ref",
            "[command]/usr/bin/git checkout --progress --force refs/remotes/pull/1/merge",
            f"HEAD is now at {MERGE[:7]} Merge", "##[endgroup]",
            "[command]/usr/bin/git log -1 --format='%H'", f"'{MERGE}'",
            "##[group]Run python -m pytest -v"]
    tail = ["============ test session starts ============"] + [
        f"{c} PASSED [ 50%]" for c in CASES]
    text = "\n".join(T.format(i % 60) + x for i, x in enumerate(head + tail)) + "\n"
    write_log(tmp_path, text)
    report = audit(tmp_path, rows_for(MERGE), MERGE)
    assert report["counts"]["passed"] == 2
    assert report["raw_receipts"][0]["candidate_sha"] == MERGE
    # 沒有 checkout 步驟的一般 git log 仍拒絕
    plain = [x for x in head if x not in head[1:5]]
    write_log(tmp_path, "\n".join(plain + tail) + "\n")
    assert issues(audit(tmp_path, rows_for(MERGE), MERGE))["V1-AT-001"] == ["missing_checkout_sha"]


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


def test_same_version_results_between_checkouts_kept(tmp_path):
    s = CANDIDATE
    lines = log_text(s, ("FAILED", "SKIPPED")).splitlines()
    first = log_text(s).splitlines()
    write_log(tmp_path, "\n".join(lines + first[1:]) + "\n")
    report = audit(tmp_path, rows_for(s))
    assert report["counts"]["passed"] == 0
    assert set(issues(report)["V1-AT-001"]) == {"ambiguous_result"}
    # 檢出前結果仍排除、異版仍拒絕
    write_log(tmp_path, log_text(s, checkouts=[s, MERGE]))
    assert issues(audit(tmp_path, rows_for(s)))["V1-AT-001"] == ["ambiguous_checkout_sha"]


def test_checkout_action_name_exact(tmp_path):
    text = log_text(CANDIDATE).replace("actions/checkout@", "actions/checkout-helper@")
    write_log(tmp_path, text)
    report = audit(tmp_path, rows_for(CANDIDATE))
    assert report["counts"]["passed"] == 0
    assert issues(report)["V1-AT-001"] == ["missing_checkout_sha"]


@pytest.mark.parametrize("attempt", [0, "0", "00", True, -1, 1.0])
def test_invalid_attempt_rejected(tmp_path, attempt):
    write_log(tmp_path, log_text(CANDIDATE))
    rows = rows_for(CANDIDATE)
    rows[1].update(run_attempt=attempt, job="different")
    report = audit(tmp_path, rows)
    assert issues(report)["V1-AT-002"] == ["missing_run_attempt"]
    assert report["counts"]["passed"] == 1
    assert [r["job"] for r in report["raw_receipts"]] == [JOBS[CANDIDATE]]


def test_valid_contradiction_and_order_swap(tmp_path):
    write_log(tmp_path, log_text(CANDIDATE))
    for order in (False, True):
        rows = rows_for(CANDIDATE)
        rows[1].update(run_attempt=2, job="different")
        if order:
            rows[0], rows[1] = rows[1], rows[0]
        report = audit(tmp_path, rows)
        assert report["counts"]["passed"] == 0 and report["raw_receipts"] == []
        got = issues(report)
        assert got["V1-AT-001"] == got["V1-AT-002"] == ["conflicting_receipt_binding"]


def test_json_receipt_with_raw_sha256_field_is_not_raw(tmp_path):
    s = CANDIDATE
    log = "\n".join(f"{c} PASSED" for c in CASES)
    (tmp_path / "run.json").write_text(json.dumps(
        dict(candidate_sha=s, run_id="r", raw_sha256="x", log=log)), encoding="utf-8")
    report = audit(tmp_path, rows_for(s, "run.json", False))
    assert report["counts"]["passed"] == 2
    assert report["raw_receipts"] == []


@pytest.mark.parametrize("old,new", [
    ("/usr/bin/git log", "/usr/bin/echo git log"),
    ("/usr/bin/git log", "echo git log"),
    ("actions/checkout@v4", "actions/checkout@"),
])
def test_checkout_command_and_ref_strict(tmp_path, old, new):
    s = CANDIDATE
    write_log(tmp_path, log_text(s))
    assert audit(tmp_path, rows_for(s))["counts"]["passed"] == 2
    write_log(tmp_path, log_text(s).replace(old, new))
    report = audit(tmp_path, rows_for(s))
    assert report["counts"]["passed"] == 0
    assert report["raw_receipts"] == []


@pytest.mark.parametrize("new", ["actions/checkout@", "actions/checkout", "Actions/Checkout@v4",
                                 "ACTIONS/CHECKOUT", "actions/checkout@ "])
def test_second_checkout_missing_ref_not_inherit_first(tmp_path, new):
    s = CANDIDATE
    lines = log_text(s, checkouts=[s, MERGE]).splitlines()
    lines[5] = lines[5].replace("actions/checkout@v4", new)
    write_log(tmp_path, "\n".join(lines) + "\n")
    report = audit(tmp_path, rows_for(s))
    assert report["counts"]["passed"] == 0
    assert report["raw_receipts"] == []
    assert issues(report)["V1-AT-001"] == ["ambiguous_checkout_sha"]


def test_second_same_version_checkout_with_ref_still_ok(tmp_path):
    s = CANDIDATE
    write_log(tmp_path, log_text(s, checkouts=[s, s]))
    report = audit(tmp_path, rows_for(s))
    assert report["counts"]["passed"] == 2
