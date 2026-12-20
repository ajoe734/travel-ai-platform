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
LOG = "\n".join((
    f"{CASE} SKIPPED (reason FAILED (nested PASSED)) [ 50%]",
    f"{PREFIX_CASE} PASSED [100%]",
))


def raw_log():
    return "\n".join((
        "##[group]Run actions/checkout@v4",
        "[command]/usr/bin/git log -1 --format='%H'",
        f"'{SHA}'",
        "##[endgroup]",
        LOG,
    ))


@pytest.mark.parametrize("name,is_raw", (("receipt.json", False), ("receipt.log", True)))
def test_read_receipt_preserves_parameterized_case_and_actual_outcome(tmp_path, name, is_raw):
    """JSON 與 CI 原始日誌都必須走 read_receipt 的同一條判讀路徑。"""
    path = tmp_path / name
    if is_raw:
        path.write_text(raw_log(), encoding="utf-8")
        _, results, read_as_raw = evidence.read_receipt(
            path, SHA, {"run_id": "run-17", "run_attempt": 1, "job": "pytest"})
    else:
        path.write_text(json.dumps({"candidate_sha": SHA, "run_id": "run-17", "log": LOG}),
                        encoding="utf-8")
        _, results, read_as_raw = evidence.read_receipt(path, SHA)

    assert read_as_raw is is_raw
    assert dict(results) == {CASE: ["SKIPPED"], PREFIX_CASE: ["PASSED"]}
    assert CASE in results and results[CASE] != ["PASSED"]


def test_read_receipt_does_not_recover_a_result_from_an_unbalanced_reason(tmp_path):
    """不能唯一判讀時，內層結果詞不能變成另一個截短案例的通過。"""
    path = tmp_path / "ambiguous.json"
    path.write_text(json.dumps({
        "candidate_sha": SHA,
        "run_id": "run-17",
        "log": f"{CASE} SKIPPED (reason PASSED (unfinished) [ 50%]",
    }), encoding="utf-8")

    _, results, _ = evidence.read_receipt(path, SHA)

    assert dict(results) == {}
