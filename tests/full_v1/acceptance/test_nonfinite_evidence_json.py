"""FV1-ACCEPT-DEV-15 使用隔離的正式 CLI 與六十列合成證據。"""
import json
import subprocess
import sys

import pytest

from test_full_v1_evidence import SHA, evidence, sample, write  # noqa: F401
from test_traceability_index_duplicates import isolated  # noqa: F401


def run_with_extra(tmp_path, isolated, sample, target, value):
    _, index, script = isolated
    rows, receipt = sample
    owners = json.loads(index.read_bytes())
    document = {"manifest": rows[0], "index": owners, "receipt": receipt}[target]
    document["extra"] = value
    manifest = tmp_path / "rows.json"
    write(manifest, rows)
    write(index, owners)
    write(tmp_path / "run.json", receipt)
    return subprocess.run([sys.executable, script, SHA, manifest], cwd=tmp_path,
                          capture_output=True, text=True)


@pytest.mark.parametrize("target", ["manifest", "index", "receipt"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_invalid_constant(tmp_path, isolated, sample, target, nested, token):
    # sample 的 write 使用 json.dumps，會把這三個浮點值寫成未加引號的常數。
    value = float(token)
    if nested:
        value = [{"metric": value}]
    result = run_with_extra(tmp_path, isolated, sample, target, value)
    if target != "receipt":
        assert result.returncode == 2
        assert not result.stdout
        assert "invalid_json_constant" in result.stderr
        return

    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert not report["complete"] and report["counts"]["passed"] == 3
    assert len(report["gaps"]) == len(evidence.read_matrix()) - 3
    assert [row["id"] for row in report["rows"]] == [row["id"] for row in sample[0]]
    for row in report["rows"]:
        if row["id"] in {"V1-AT-047", "V1-AT-059", "V1-AT-060"}:
            assert row["status"] == "passed" and not row["issues"]
            if row["id"] == "V1-AT-059":
                assert row["evidence"]["run_id"] == "synthetic-2"
        else:
            assert row["status"] == "not_run"
            assert row["issues"] == ["invalid_json_constant"]
            assert "evidence" not in row and "manifest_row_sha256" not in row


@pytest.mark.parametrize("target", ["manifest", "index", "receipt"])
def test_valid_values(tmp_path, isolated, sample, target):
    values = ["NaN", "Infinity", "-Infinity", 0, -7, 1.25, 2e100]
    result = run_with_extra(tmp_path, isolated, sample, target, values)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["complete"] and report["counts"]["passed"] == len(evidence.read_matrix())


PLACEHOLDER = "__raw_number_placeholder__"


def inject_raw_number(tmp_path, isolated, sample, target, token, nested):
    """寫入原始 JSON 數字字面量（如 1e999），不經 json.dump 先轉成 Infinity 常數。"""
    _, index, script = isolated
    rows, receipt = sample
    owners = json.loads(index.read_bytes())
    document = {"manifest": rows[0], "index": owners, "receipt": receipt}[target]
    document["extra"] = [{"metric": PLACEHOLDER}] if nested else PLACEHOLDER
    manifest = tmp_path / "rows.json"
    write(manifest, rows)
    write(index, owners)
    write(tmp_path / "run.json", receipt)
    path = {"manifest": manifest, "index": index, "receipt": tmp_path / "run.json"}[target]
    text = path.read_text(encoding="utf-8")
    quoted = json.dumps(PLACEHOLDER)
    assert text.count(quoted) == 1
    path.write_text(text.replace(quoted, token), encoding="utf-8")
    return subprocess.run([sys.executable, script, SHA, manifest], cwd=tmp_path,
                          capture_output=True, text=True)


@pytest.mark.parametrize("target", ["manifest", "index", "receipt"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("token", ["1e999", "-1e999"])
def test_invalid_exponent_overflow(tmp_path, isolated, sample, target, nested, token):
    # 1e999／-1e999 是合法的 JSON 數字字面量語法，解析後才溢位成 inf／-inf，
    # 不會經過 parse_constant，需在 parse_evidence_json 另行統一檢查。
    result = inject_raw_number(tmp_path, isolated, sample, target, token, nested)
    if target != "receipt":
        assert result.returncode == 2
        assert not result.stdout
        assert "invalid_json_constant" in result.stderr
        return

    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert not report["complete"] and report["counts"]["passed"] == 3
    assert len(report["gaps"]) == len(evidence.read_matrix()) - 3
    assert [row["id"] for row in report["rows"]] == [row["id"] for row in sample[0]]
    for row in report["rows"]:
        if row["id"] in {"V1-AT-047", "V1-AT-059", "V1-AT-060"}:
            assert row["status"] == "passed" and not row["issues"]
            if row["id"] == "V1-AT-059":
                assert row["evidence"]["run_id"] == "synthetic-2"
        else:
            assert row["status"] == "not_run"
            assert row["issues"] == ["invalid_json_constant"]
            assert "evidence" not in row and "manifest_row_sha256" not in row
