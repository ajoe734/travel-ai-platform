"""FV1-ACCEPT-DEV-17：參數案例結果只可由收據的正式解析路徑認列。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
try:
    from scripts import full_v1_evidence as evidence
finally:
    sys.path.pop(0)


SHA = "a" * 40
CASE = "tests/a.py::test_x[id PASSED (abc)]"
PREFIX_CASE = "tests/a.py::test_x[id PASSED (abc)-same]"
AMBIGUOUS_CASE = "tests/a.py::test_skip[a] PASSED (abc)]"
LOG = "\n".join((
    f"{CASE} SKIPPED (reason FAILED (nested PASSED)) [ 50%]",
    f"{PREFIX_CASE} PASSED [100%]",
))


def raw_log(log=LOG):
    return "\n".join((
        "##[group]Run actions/checkout@v4",
        "[command]/usr/bin/git log -1 --format='%H'",
        f"'{SHA}'",
        "##[endgroup]",
        log,
    ))


def write_receipt(path, is_raw, log):
    if is_raw:
        path.write_text(raw_log(log), encoding="utf-8")
        return evidence.read_receipt(
            path, SHA, {"run_id": "run-17", "run_attempt": 1, "job": "pytest"})
    path.write_text(json.dumps({"candidate_sha": SHA, "run_id": "run-17", "log": log}),
                    encoding="utf-8")
    return evidence.read_receipt(path, SHA)


@pytest.mark.parametrize("name,is_raw", (("receipt.json", False), ("receipt.log", True)))
def test_read_receipt_preserves_parameterized_case_and_actual_outcome(tmp_path, name, is_raw):
    """JSON 與 CI 原始日誌都必須走 read_receipt 的同一條判讀路徑。"""
    path = tmp_path / name
    _, results, read_as_raw = write_receipt(path, is_raw, LOG)

    assert read_as_raw is is_raw
    assert dict(results) == {CASE: ["SKIPPED"], PREFIX_CASE: ["PASSED"]}
    assert CASE in results and results[CASE] != ["PASSED"]


@pytest.mark.parametrize("name,is_raw", (("edge.json", False), ("edge.log", True)))
def test_read_receipt_uses_a_unique_structured_nodeid_cut(tmp_path, name, is_raw):
    """結果詞、括號與百分比只能由完整 nodeid 後的唯一結果切分認列。"""
    plain_case = "tests/a.py::test_x[id]"
    unbalanced_cases = (
        "tests/a.py::test_pass[unbalanced (paren]",
        "tests/a.py::test_pass[close ) paren]",
        "tests/a.py::test_pass[a) (b]",
    )
    log = "\n".join((
        "tests/a.py::test_pass[a[0]] PASSED [ 50%]",
        "tests/a.py::test_pass[a]b] PASSED [ 50%]",
        "tests/a.py::test_普通[tests/test_flow.py::test_flow[V1-AT-001] XPASS] PASSED [ 50%]",
        f"{CASE} SKIPPED (reason) [ 50%]",
        f"{AMBIGUOUS_CASE} SKIPPED (reason) [ 50%]",
        f"{plain_case} SKIPPED (a) PASSED (b) [ 50%]",
        f"{plain_case}  PASSED [ 50%]",
        *(f"{case} PASSED [ 50%]" for case in unbalanced_cases),
        f"{PREFIX_CASE} SKIPPED (reason [ 50%]) [100%]",
        f"{plain_case} PASSED FAILED",
        "tests/a.py::test_a PASSED tests/a.py::test_b FAILED [100%]",
        f"{plain_case} PASSED (note) FAILED",
        f"{plain_case} PASSED unexpected trailing text",
        f"{plain_case} PASSED [not a percent]",
        f"{plain_case} PASSED (unclosed",
        f"{plain_case} SKIPPED (reason) [ 50%] extra",
        "E       AssertionError: tests/a.py::test_x[id] PASSED",
    ))

    _, results, read_as_raw = write_receipt(tmp_path / name, is_raw, log)

    assert read_as_raw is is_raw
    assert dict(results) == {
        "tests/a.py::test_pass[a[0]]": ["PASSED"],
        "tests/a.py::test_pass[a]b]": ["PASSED"],
        "tests/a.py::test_普通[tests/test_flow.py::test_flow[V1-AT-001] XPASS]": ["PASSED"],
        CASE: ["SKIPPED"],
        plain_case: ["SKIPPED", "PASSED"],
        **{case: ["PASSED"] for case in unbalanced_cases},
        PREFIX_CASE: ["SKIPPED"],
    }
    assert AMBIGUOUS_CASE not in results
    assert "tests/a.py::test_skip[a]" not in results
    assert "E       AssertionError: tests/a.py::test_x[id]" not in results
