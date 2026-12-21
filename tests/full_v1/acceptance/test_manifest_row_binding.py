"""使用合成清單與收據核對正式報告的逐列摘要。"""
import hashlib
import json

from test_evidence_row_trace import mixed
from test_full_v1_evidence import SHA, audit, evidence, run, sample, write  # noqa: F401


def test_observed_only(tmp_path, sample):
    rows, _, _ = mixed(tmp_path, sample)
    before = run(tmp_path, rows)
    rows[0]["observed"] = "敏感觀察-marker"
    after = run(tmp_path, rows)
    assert before.returncode == after.returncode == 0
    first, second = (json.loads(p.stdout) for p in (before, after))
    assert first["rows"][0]["evidence"] == second["rows"][0]["evidence"]
    assert before.stdout != after.stdout
    assert first["rows"][0].pop("manifest_row_sha256") != second["rows"][0].pop("manifest_row_sha256")
    assert first == second


def test_recompute_from_manifest(tmp_path, sample):
    rows, _, _ = mixed(tmp_path, sample)
    rows[0].update(entry="入口-marker", environment="env-marker", data_source="data-marker",
                   observed="觀察-marker\n第二行", job=" build ", run_attempt=3,
                   manifest_row_sha256="untrusted", note="note-marker")
    reordered = [dict(reversed(row.items())) for row in reversed(rows)]
    process = run(tmp_path, reordered)
    assert process.returncode == 0
    report = json.loads(process.stdout)
    assert report == audit(tmp_path, rows)
    assert "marker" not in json.dumps(report, ensure_ascii=False) + process.stderr
    assert len(report["rows"]) == len(evidence.read_matrix())
    for row, result in zip(rows, report["rows"], strict=True):
        claim = {k: v for k, v in row.items() if k not in ("manifest_row_sha256", "note")}
        payload = json.dumps(claim, sort_keys=True, separators=(",", ":")).encode()
        assert result["manifest_row_sha256"] == hashlib.sha256(payload).hexdigest()


def test_each_field(tmp_path, sample):
    rows, _, _ = mixed(tmp_path, sample)
    row = rows[1]
    digest = audit(tmp_path, rows)["rows"][1]["manifest_row_sha256"]
    for field in ("id", "candidate_sha", "case", "entry", "environment", "data_source",
                  "expected", "observed", "status", "receipt", "run_id", "run_attempt", "job"):
        changed = dict(row)
        changed[field] = "2" if field == "run_attempt" else row[field] + "!"
        assert evidence.manifest_row_sha256(changed) != digest, field

    # 對可單獨修改的申報欄位也走正式核對路徑，預期結果須同步符合矩陣。
    for field in ("entry", "environment", "data_source", "expected"):
        matrix = evidence.read_matrix()
        changed = dict(row)
        changed[field] += "!"
        if field == "expected":
            matrix[row["id"]]["expected"] = changed[field]
        result = evidence.audit([changed], SHA, tmp_path, matrix)["rows"][1]
        assert result["manifest_row_sha256"] != digest, field


def test_only_verified_rows(tmp_path, sample):
    rows, _, raw = mixed(tmp_path, sample)
    (tmp_path / "job.log").write_bytes(raw + (rows[1]["case"] + " FAILED\n").encode())
    rows[0]["observed"] = ""
    rows[2]["case"] = rows[3]["case"]
    rows[4]["id"] = rows[5]["id"]
    rows[6]["status"] = "not_run"
    rows[7]["status"] = "failed"  # 日誌仍為 PASSED
    next(row for row in rows if row["id"] == "V1-AT-059").update(environment="mock", receipt="run.json")
    receipt = sample[1]
    for row, status in zip(rows[8:10], ("failed", "skipped")):
        row["status"] = status
        receipt["log"] = receipt["log"].replace(row["case"] + " PASSED",
                                                  row["case"] + " " + status.upper())
    del rows[9]["observed"]
    write(tmp_path / "run.json", receipt)
    process = run(tmp_path, rows)
    assert process.returncode == 1
    report = json.loads(process.stdout)
    assert report == audit(tmp_path, rows)
    assert not report["raw_receipts"] and "private-marker" not in process.stdout
    assert next(row for row in report["rows"] if row["id"] == "V1-AT-059")["status"] == "external_pending"
    for index, result in enumerate(report["rows"]):
        verified = index >= 8 and result["id"] != "V1-AT-059"
        assert ("manifest_row_sha256" in result) == ("evidence" in result) == verified
