"""合成收據只驗證第 059 項離線判讀。"""
import json

import pytest

from test_full_v1_evidence import audit, evidence, run, sample, write  # noqa: F401

REQUIRED = ["read", "write", "verify", "transfer"]


def check_report(tmp_path, rows, issues):
    report = audit(tmp_path, rows)
    cli = run(tmp_path, rows)
    assert cli.returncode == (1 if issues else 0), cli.stderr
    assert json.loads(cli.stdout) == report
    assert report["complete"] == (not issues)
    assert not report["errors"]
    assert report["counts"]["passed"] == (len(evidence.read_matrix()) - 1 if issues else len(evidence.read_matrix()))
    assert report["counts"]["external_pending"] == (1 if issues else 0)
    assert [(g["id"], g["status"], g["issues"]) for g in report["gaps"]] == (
        [("V1-AT-059", "external_pending", issues)] if issues else [])


@pytest.mark.parametrize("operations, missing, extra", [
    (["read"], REQUIRED[1:], []),
    (["read"] * 4, REQUIRED[1:], ["duplicate_operation_read"]),
    (["unknown"], REQUIRED, ["invalid_operation"]),
    (["read", "write", "verify", "other"], ["transfer"], ["invalid_operation"]),
    (REQUIRED + ["other"], [], ["invalid_operation"]),
    (REQUIRED + [{}], [], ["invalid_operation"]),
    ([], REQUIRED, []),
    (None, REQUIRED, ["invalid_operations"]),
    ("read", REQUIRED, ["invalid_operations"]),
    *[([op for op in REQUIRED if op != name], [name], []) for name in REQUIRED],
    *[(REQUIRED + [name], [], [f"duplicate_operation_{name}"]) for name in REQUIRED],
])
def test_invalid_operations(tmp_path, sample, operations, missing, extra):
    rows, _ = sample
    path = tmp_path / "supplier.json"
    write(path, dict(json.loads(path.read_text()), operations=operations))
    check_report(tmp_path, rows, [f"missing_operation_{op}" for op in missing] + extra)


@pytest.mark.parametrize("environment", ["supplier_test", "production", "mock"])
def test_complete_operations(tmp_path, sample, environment):
    rows, _ = sample
    row = next(r for r in rows if r["id"] == "V1-AT-059")
    row["environment"] = environment
    path = tmp_path / row["receipt"]
    write(path, dict(json.loads(path.read_text()), environment=environment,
                     operations=REQUIRED[::-1]))
    check_report(tmp_path, rows, ["missing_external_scope"] if environment == "mock" else [])
