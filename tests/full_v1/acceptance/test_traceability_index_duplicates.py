"""在隔離副本驗證歸屬索引，清單與收據均為合成資料。"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from test_duplicate_json_fields import duplicate
from test_full_v1_evidence import SHA, evidence, sample, write  # noqa: F401


@pytest.fixture
def isolated(tmp_path):
    def copy(source):
        target = tmp_path / source.relative_to(evidence.ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        return shutil.copyfile(source, target)

    return copy(evidence.MATRIX), copy(evidence.INDEX), copy(Path(evidence.__file__))


def test_optional_ownership(isolated):
    matrix, index, _ = isolated
    owners = json.loads(index.read_text(encoding="utf-8"))["acceptance"]
    mapped = evidence.read_matrix(matrix, index)
    assert len(mapped) == 72
    assert set(mapped) == set(owners) | {f"UCV-AT-{number:03}" for number in range(1, 13)}
    index.unlink()
    bare = evidence.read_matrix(matrix, index)
    for key, owner in owners.items():
        assert "tasks" not in bare[key]
        assert bare[key]["features"] == owner["features"]
        assert mapped[key] == {**bare[key], "tasks": owner["tasks"]}


@pytest.fixture(params=[True, False])
def other_first(request):
    return request.param


@pytest.fixture(params=["acceptance", "V1-AT-001", "features", "tasks"])
def ambiguous_index(isolated, request, other_first):
    _, index, _ = isolated
    document = json.loads(index.read_text(encoding="utf-8"))
    owners = document["acceptance"]
    key = "V1-AT-001"
    owner = owners[key]
    other = {**owner, "tasks": ["fixture-other"]}
    field = request.param
    if field == "acceptance":
        raw = duplicate(document, field, {**owners, key: other}, other_first)
    else:
        if field == key:
            body = duplicate(owners, key, other, other_first)
        else:
            value = ["F99"] if field == "features" else other["tasks"]
            repeated = duplicate(owner, field, value, other_first)
            body = json.dumps(owners).replace(json.dumps(owner), repeated, 1)
        raw = '{"acceptance": ' + body + '}'
    index.write_text(raw, encoding="utf-8")


def test_duplicate_ownership(isolated, ambiguous_index):
    matrix, index, _ = isolated
    with pytest.raises(ValueError, match="^duplicate_json_field$"):
        evidence.read_matrix(matrix, index)


def test_cli_rejects_duplicate_ownership(tmp_path, isolated, ambiguous_index, sample):
    _, _, script = isolated
    manifest = tmp_path / "rows.json"
    write(manifest, sample[0])
    result = subprocess.run([sys.executable, script, SHA, manifest], cwd=tmp_path,
                            capture_output=True, text=True)
    assert result.returncode == 2
    assert "duplicate_json_field" in result.stderr
    assert not result.stdout


def test_cli_rejects_missing_cross_channel_index(tmp_path, isolated, sample):
    _, index, script = isolated
    index.unlink()
    manifest = tmp_path / "rows.json"
    write(manifest, sample[0])
    result = subprocess.run([sys.executable, script, SHA, manifest], cwd=tmp_path,
                            capture_output=True, text=True)
    assert result.returncode == 2
    assert "正式驗收缺少跨渠道驗收索引" in result.stderr
    assert not result.stdout
