"""FV1-ACCEPT-CROSS-DEV-10 用隔離的正式 CLI 驗證解析深度與合成收據計分。"""
import json
import subprocess
import sys

import pytest

from test_full_v1_evidence import SHA, TOTAL, sample, write  # noqa: F401
from test_traceability_index_duplicates import isolated  # noqa: F401


def run_cli(script, manifest):
    return subprocess.run([sys.executable, script, SHA, manifest], cwd=manifest.parent,
                          capture_output=True, text=True)


@pytest.mark.parametrize("target", ["manifest", "index", "run.json", "device.json", "supplier.json"])
def test_json_depth(tmp_path, isolated, sample, target):
    _, index, script = isolated
    rows, _ = sample
    manifest = tmp_path / "rows.json"
    write(manifest, rows)
    path = {"manifest": manifest, "index": index}.get(target, tmp_path / target)
    document = json.loads(path.read_bytes())
    owner = document[0] if target == "manifest" else document
    owner["extra"] = "depth-marker"
    template = json.dumps(document).encode("ascii")

    # 直接組合 JSON，避免由測試端的序列化器先觸發遞迴限制。
    def set_depth(depth):
        path.write_bytes(template.replace(b'"depth-marker"', b"[" * depth + b"0" + b"]" * depth))

    set_depth(8)
    control = run_cli(script, manifest)
    assert control.returncode == 0 and not control.stderr
    baseline = json.loads(control.stdout)
    assert baseline["complete"] and baseline["counts"]["passed"] == len(baseline["rows"]) == TOTAL

    set_depth(10_000)
    result = run_cli(script, manifest)
    assert "Traceback" not in result.stderr
    if target in ("manifest", "index"):
        assert result.returncode == 2 and not result.stdout
        assert result.stderr.endswith("error: invalid_json_depth\n")
        return

    assert result.returncode == 1 and not result.stderr
    report = json.loads(result.stdout)
    assert not report["complete"] and not report["errors"]
    affected = [row["id"] for row in rows if row["receipt"] == target]
    assert [gap["id"] for gap in report["gaps"]] == affected
    assert report["counts"] == {**baseline["counts"], "not_run": len(affected),
                                "passed": TOTAL - len(affected)}
    for before, after in zip(baseline["rows"], report["rows"], strict=True):
        if before["id"] in affected:
            assert after["id"] == before["id"] and after["status"] == "not_run"
            assert after["issues"] == ["invalid_json_depth"]
            assert "evidence" not in after and "manifest_row_sha256" not in after
        else:
            assert after == before
