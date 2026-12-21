"""FV1-ACCEPT-DEV-4 只測離線工具，沿用 FV1-ACCEPT 的合成 60 項清單。"""
import json
import subprocess
import sys

import pytest

from test_full_v1_evidence import OTHER, SHA, evidence, sample  # noqa: F401


def duplicate(obj, field, invalid, invalid_first):
    # 直接組合 JSON 成員，保留兩個同名欄位直到正式解析入口。
    rest = {k: v for k, v in obj.items() if k != field}
    values = [invalid, obj[field]] if invalid_first else [obj[field], invalid]
    members = [f'{json.dumps(field)}: {json.dumps(value)}' for value in values]
    return json.dumps(rest)[:-1] + ", " + ", ".join(members) + "}"


def cli(tmp_path, text):
    manifest = tmp_path / "rows.json"
    manifest.write_text(text, encoding="utf-8")
    return subprocess.run([sys.executable, evidence.__file__, SHA, str(manifest)],
                          cwd=tmp_path, capture_output=True, text=True)


@pytest.mark.parametrize("invalid_first", [True, False])
@pytest.mark.parametrize("field,invalid", [
    ("id", "V1-AT-061"), ("status", "failed"), ("candidate_sha", OTHER),
])
def test_duplicate_manifest(tmp_path, sample, field, invalid, invalid_first):
    rows, _ = sample
    first = duplicate(rows[0], field, invalid, invalid_first)
    process = cli(tmp_path, "[" + first + ", " + json.dumps(rows[1:])[1:])
    assert process.returncode == 2
    assert not process.stdout
    assert "duplicate_json_field" in process.stderr


@pytest.mark.parametrize("invalid_first", [True, False])
@pytest.mark.parametrize("field", ["candidate_sha", "log"])
def test_duplicate_receipt(tmp_path, sample, field, invalid_first):
    rows, receipt = sample
    receipt["run_id"] = "private-marker"
    invalid = OTHER if field == "candidate_sha" else receipt["log"].replace("PASSED", "FAILED")
    path = tmp_path / "run.json"
    path.write_text(duplicate(receipt, field, invalid, invalid_first), encoding="utf-8")
    with pytest.raises(ValueError, match="^duplicate_json_field$"):
        evidence.read_receipt(path, SHA)

    process = cli(tmp_path, json.dumps(rows))
    assert process.returncode == 1
    assert "private-marker" not in process.stdout + process.stderr
    report = json.loads(process.stdout)
    # 047／060 與 059 使用獨立外部收據，破損的共用收據不得影響它們。
    assert not report["complete"] and report["counts"]["passed"] == 3
    assert [gap["issues"] for gap in report["gaps"]] == [["duplicate_json_field"]] * (len(evidence.read_matrix()) - 3)


def test_nested_identical_escaped_keys(tmp_path, sample):
    _, receipt = sample
    text = json.dumps(receipt)[:-1] + r', "meta": {"private": 1, "priv\u0061te": 1}}'
    path = tmp_path / "run.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="^duplicate_json_field$"):
        evidence.read_receipt(path, SHA)
