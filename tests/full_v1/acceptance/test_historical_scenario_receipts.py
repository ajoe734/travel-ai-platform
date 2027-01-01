"""VOICE-E2E-TRAVEL-01-DEV-74：兩份歷史覆核文件的命令、固定情境清單與已存收據。

命令直接取自 README，不另寫一份判讀。負例只改暫存副本，不動原始收據。
全為離線檢查。原始日誌的遠端下載以合成日誌代替，不代表已重新核對 GitHub。
"""
import hashlib
import json
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
try:
    from scripts import full_v1_evidence as evidence
finally:
    sys.path.pop(0)

EVIDENCE = Path("docs/verification/full-v1-evidence")
FIXED = EVIDENCE / "cross-channel/scenarios-decfd85a.json"
CURRENT = EVIDENCE / "cross-channel/scenarios.json"
OWN_541 = EVIDENCE / "release-541bb21/scenarios.json"
FIXED_BLOB = "b335e35123ab8b90b9377f3de0e7cb7c8fa96d57"
SHAS = {
    "cross-channel": "decfd85ac6f7eab7dda65fff8ff85c9ee9f3f367",
    "release-867d35bb": "867d35bb051211f51088048266e9557c6a30ea83",
    "release-541bb21": "541bb21d7ce5d81001b1071ba74e2a5a0144d1ca",
}
RUNS = {"cross-channel": "51102676845", "release-867d35bb": "51232252442", "release-541bb21": "51698093722"}
REPLAYED = ["cross-channel", "release-867d35bb"]
HUMAN_CLAIM = (
    "tests/db/full_v1_conversations/test_text_channels_pg.py::"
    "test_text_human_claim_blocks_late_ai_and_return_rereads_case_and_retry_only_delivers_pg"
)
VARIANTS = [f"{HUMAN_CLAIM}[DELIVERED]", f"{HUMAN_CLAIM}[FAILED]"]
CONSENT = "tests/db/full_v1_voice/test_booking_confirmation.py::test_phone_to_customer_consent"
UNIT_CASE = (
    "tests/full_v1/acceptance/test_cross_channel_knowledge.py::"
    "test_cross_tenant_chunk_is_not_projected_as_a_citation"
)


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _cases(path):
    return [case for entry in _load(path) for case in entry["cases"]]


def _readme(folder):
    return (ROOT / EVIDENCE / folder / "README.md").read_text(encoding="utf-8")


def _command(folder):
    """README 覆核段中以清單稽核開頭的整段命令。"""
    block, = [b for b in re.findall(r"```bash\n(.*?)```", _readme(folder), re.S)
              if b.startswith(f"D={EVIDENCE}/{folder}\n")]
    return block


def _program(text, marker):
    program, = [p for p in re.findall(r"python3 - <<'PY'\n(.*?)\nPY\n", text, re.S) if marker in p]
    return compile(program, "README.md", "exec")


@pytest.fixture
def copy(tmp_path, monkeypatch):
    """把歷史證據複製到暫存目錄，README 的相對路徑改指向副本。"""
    for folder in REPLAYED:
        shutil.copytree(ROOT / EVIDENCE / folder, tmp_path / EVIDENCE / folder)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(ROOT))
    return tmp_path / EVIDENCE


def _replay(folder):
    exec(_program(_command(folder), "read_receipt"), {"__name__": "readme"})


def _edit_log(path, change):
    receipt = _load(path)
    receipt["log"] = "\n".join(change(receipt["log"].splitlines()))
    _save(path, receipt)


def _replace_result(path, case, *lines):
    """以指定的結果行取代唯一的 PASSED。"""
    def change(log):
        kept = [line for line in log if not line.startswith(f"{case} PASSED")]
        assert len(kept) == len(log) - 1
        return [*kept, *lines]
    _edit_log(path, change)


def _merged(folder):
    found = defaultdict(list)
    for name in ("unit.json", "db.json"):
        data, results, _ = evidence.read_receipt(ROOT / EVIDENCE / folder / name, SHAS[folder])
        assert data["run_id"] == RUNS[folder]
        for case, outcomes in results.items():
            found[case] += outcomes
    return found


def test_fixed_manifest_is_the_verified_historical_blob():
    fixed = (ROOT / FIXED).read_bytes()
    assert hashlib.sha1(b"blob %d\0" % len(fixed) + fixed).hexdigest() == FIXED_BLOB
    assert (ROOT / OWN_541).read_bytes() == fixed


@pytest.mark.parametrize("folder,manifest", [
    ("cross-channel", FIXED), ("release-867d35bb", FIXED), ("release-541bb21", OWN_541),
])
def test_historical_readme_links_only_to_its_fixed_manifest(folder, manifest):
    base = ROOT / EVIDENCE / folder
    links = [link.split("#")[0] for link in re.findall(r"\]\(([^)]+)\)", _readme(folder))
             if not link.startswith(("https://", "#"))]
    targets = {(base / link).resolve() for link in links}
    assert all(target.exists() for target in targets)
    assert {t for t in targets if t.name.startswith("scenarios")} == {ROOT / manifest}


@pytest.mark.parametrize("folder", REPLAYED)
def test_readme_commands_replay_verbatim(folder):
    proc = subprocess.run(["bash", "-c", _command(folder)], cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    report, end = json.JSONDecoder().raw_decode(proc.stdout)
    assert proc.stdout[end:].strip() == "72 rows, 12 scenarios, 31 cases, one SHA"
    assert report["candidate_sha"] == SHAS[folder]
    assert (report["complete"], report["errors"], len(report["rows"])) == (False, [], 72)
    assert report["counts"] == {
        "passed": 69, "failed": 0, "skipped": 0, "not_run": 0, "external_pending": 3,
    }
    assert [gap["id"] for gap in report["gaps"]] == ["V1-AT-047", "V1-AT-059", "V1-AT-060"]


@pytest.mark.parametrize("folder", REPLAYED)
@pytest.mark.parametrize("content", [None, "[]"], ids=["removed", "emptied"])
def test_replay_ignores_later_changes_to_current_manifest(copy, folder, content):
    current = copy / "cross-channel/scenarios.json"
    current.unlink()
    if content is not None:
        current.write_text(content, encoding="utf-8")
    _replay(folder)


@pytest.mark.parametrize("folder", SHAS)
def test_each_receipt_matches_31_historical_cases_but_only_30_after_parameterization(folder):
    """重現修正前的 30／32：把舊案例換成兩個參數案例後，兩案在歷史收據都沒有結果。"""
    found = _merged(folder)
    historical = _cases(ROOT / FIXED)
    assert len(historical) == len(set(historical)) == 31
    assert {case: found[case] for case in historical} == dict.fromkeys(historical, ["PASSED"])

    parameterized = [case for case in historical if case != HUMAN_CLAIM] + VARIANTS
    assert len(parameterized) == 32
    assert sum(found[case] == ["PASSED"] for case in parameterized) == 30
    assert [found[case] for case in VARIANTS] == [[], []]


@pytest.mark.parametrize("folder", REPLAYED)
@pytest.mark.parametrize("receipt,case,lines", [
    ("db.json", HUMAN_CLAIM, []),
    ("db.json", HUMAN_CLAIM, [f"{HUMAN_CLAIM} PASSED", f"{HUMAN_CLAIM} PASSED"]),
    ("db.json", HUMAN_CLAIM, [f"{HUMAN_CLAIM} FAILED", f"{HUMAN_CLAIM} PASSED"]),
    ("db.json", HUMAN_CLAIM, [f"{HUMAN_CLAIM} FAILED"]),
    ("db.json", HUMAN_CLAIM, [f"{HUMAN_CLAIM} ERROR"]),
    ("db.json", HUMAN_CLAIM, [f"{HUMAN_CLAIM} SKIPPED (synthetic reason)"]),
    ("db.json", HUMAN_CLAIM, [f"{HUMAN_CLAIM} XFAIL (synthetic reason)"]),
    ("db.json", HUMAN_CLAIM, [f"{case} PASSED" for case in VARIANTS]),
    ("db.json", f"{CONSENT}[True]", [f"{CONSENT}[False] PASSED"]),
    ("db.json", f"{CONSENT}[True]", [f"{CONSENT} PASSED"]),
    ("unit.json", UNIT_CASE, []),
    ("unit.json", UNIT_CASE, [f"{UNIT_CASE} SKIPPED (synthetic reason)"]),
], ids=["missing", "duplicate", "conflict", "failed", "error", "skipped", "xfail",
        "later_variants", "other_parameter", "no_parameter", "unit_missing", "unit_skipped"])
def test_replay_rejects_abnormal_results(copy, folder, receipt, case, lines):
    _replace_result(copy / folder / receipt, case, *lines)
    with pytest.raises(AssertionError, match=re.escape(repr(case))):
        _replay(folder)


@pytest.mark.parametrize("folder", REPLAYED)
@pytest.mark.parametrize("case", _cases(ROOT / FIXED))
def test_replay_rejects_any_missing_case(copy, folder, case):
    receipt = "db.json" if case.startswith("tests/db/") else "unit.json"
    _replace_result(copy / folder / receipt, case)
    with pytest.raises(AssertionError, match=re.escape(f"{case!r}: []")):
        _replay(folder)


@pytest.mark.parametrize("folder", REPLAYED)
@pytest.mark.parametrize("outcome", ["PASSED", "FAILED"])
def test_replay_keeps_both_results_when_two_jobs_report_one_case(copy, folder, outcome):
    """離線工作的結果先讀入，不能被資料庫工作的 PASSED 蓋掉。"""
    _edit_log(copy / folder / "unit.json", lambda log: [*log, f"{HUMAN_CLAIM} {outcome}"])
    with pytest.raises(AssertionError, match=re.escape(f"['{outcome}', 'PASSED']")):
        _replay(folder)


@pytest.mark.parametrize("folder", REPLAYED)
@pytest.mark.parametrize("receipt", ["unit.json", "db.json"])
def test_replay_rejects_receipt_from_another_version(copy, folder, receipt):
    other, = [name for name in REPLAYED if name != folder]
    shutil.copy(copy / other / receipt, copy / folder / receipt)
    with pytest.raises(ValueError, match="receipt_sha_mismatch"):
        _replay(folder)


@pytest.mark.parametrize("folder", REPLAYED)
@pytest.mark.parametrize("change", [
    lambda rows: rows[:-1],
    lambda rows: [*rows[:-1], rows[0]],
    lambda rows: [*rows[:-1], {**rows[-1], "case": rows[0]["case"]}],
    lambda rows: [*rows[:-1], {**rows[-1], "candidate_sha": "0" * 40}],
    lambda rows: [*rows[:-1], {**rows[-1], "candidate_sha": rows[-1]["candidate_sha"][:8]}],
], ids=["missing_row", "duplicate_row", "duplicate_case", "wrong_sha", "short_sha"])
def test_replay_rejects_incomplete_or_mixed_rows(copy, folder, change):
    path = copy / folder / "rows.json"
    _save(path, change(_load(path)))
    with pytest.raises(AssertionError):
        _replay(folder)


@pytest.mark.parametrize("folder", REPLAYED)
def test_replay_rejects_a_changed_fixed_manifest(copy, folder):
    shutil.copy(ROOT / CURRENT, copy / "cross-channel/scenarios-decfd85a.json")
    with pytest.raises(AssertionError):
        _replay(folder)


def _raw_log(sha, log):
    lines = ["##[group]Run actions/checkout@v4", "[command]/usr/bin/git log -1 --format=%H", sha,
             "##[endgroup]", *log.splitlines()]
    return "".join(f"2026-12-20T00:00:00.0000000Z {line}\n" for line in lines).encode()


@pytest.fixture
def raw_logs(copy, monkeypatch):
    """以收據內容合成原始日誌，只換掉 gh 下載這一步。"""
    folder = "release-867d35bb"
    raws = {}

    def put(name, *extra, sha=SHAS[folder], record_hash=True):
        path = copy / folder / name
        saved = _load(path)
        raws[saved["job"]] = raw = _raw_log(sha, "\n".join([saved["log"], *extra]))
        if record_hash:
            _save(path, {**saved, "original_log_sha256": hashlib.sha256(raw).hexdigest()})

    def download(command):
        assert command[:2] == ["gh", "api"]
        return raws[re.search(r"/jobs/(\d+)/logs$", command[-1])[1]]

    put("unit.json")
    put("db.json")
    monkeypatch.setattr(subprocess, "check_output", download)
    return put


def _replay_raw():
    exec(_program(_readme("release-867d35bb"), "parse_ci_log"), {"__name__": "readme"})


def test_raw_log_command_accepts_matching_logs_without_current_manifest(copy, raw_logs, capsys):
    (copy / "cross-channel/scenarios.json").unlink()
    _replay_raw()
    assert capsys.readouterr().out.strip() == "72 rows, 12 scenarios, 31 cases, raw hashes match"


@pytest.mark.parametrize("extra,options", [
    ([], {"sha": SHAS["cross-channel"]}),
    (["one more line"], {"record_hash": False}),
    ([f"{HUMAN_CLAIM} FAILED"], {}),
    ([f"{HUMAN_CLAIM} PASSED"], {}),
], ids=["wrong_sha", "hash_mismatch", "cross_job_conflict", "cross_job_duplicate"])
def test_raw_log_command_rejects_mismatch(raw_logs, extra, options):
    raw_logs("unit.json", *extra, **options)
    with pytest.raises(AssertionError):
        _replay_raw()


@pytest.mark.parametrize("folder", REPLAYED)
def test_historical_results_do_not_satisfy_current_manifest(tmp_path, folder):
    """把歷史結果送入正式 collect 與現行清單，兩個參數案例都須列為缺案。"""
    args = ["--sha", SHAS[folder], "--run-id", RUNS[folder], "--run-attempt", "1", "--rehearsal",
            "--output-dir", str(tmp_path / "out")]
    for kind in ("unit", "db"):
        saved = _load(ROOT / EVIDENCE / folder / f"{kind}.json")
        log = tmp_path / f"{kind}.log"
        log.write_bytes(_raw_log(SHAS[folder], saved["log"]))
        args += [f"--{kind}-log", str(log), f"--{kind}-job", saved["job"]]
    proc = subprocess.run([sys.executable, str(evidence.__file__), "collect", *args],
                          capture_output=True, text=True)
    assert proc.returncode == 1, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["scenario_cases_checked"] == 32
    assert summary["scenario_failures"] == [{"case": case, "outcomes": []} for case in VARIANTS]
