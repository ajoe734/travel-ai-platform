"""合成收據只測離線 CLI 的追溯能力。"""
import hashlib
import json
from collections import Counter

from test_full_v1_evidence import OTHER, SHA, audit, evidence, run, sample, write  # noqa: F401


def mixed(tmp_path, sample):
    rows, receipt = sample
    receipt.update(raw_sha256="untrusted", log="private-marker\n" + receipt["log"])
    payload = (json.dumps(receipt, indent=2) + "\n").replace("\n", "\r\n").encode()
    (tmp_path / "run.json").write_bytes(payload)
    rows[1].update(receipt="./job.log", run_id="raw", job="suite", run_attempt=2)
    raw = ("##[group]Run actions/checkout@v4\r\n[command]git log -1 --format=%H\r\n"
           f"{SHA}\r\nprivate-marker\r\n{rows[1]['case']} PASSED\r\n").encode()
    (tmp_path / "job.log").write_bytes(raw)
    return rows, payload, raw


def test_two_sources(tmp_path, sample):
    rows, payload, raw = mixed(tmp_path, sample)
    process = run(tmp_path, rows[:2])
    assert process.returncode == 1 and "private-marker" not in process.stdout
    report = json.loads(process.stdout)
    assert report["counts"]["passed"] == 2
    first, second = report["rows"][:2]
    assert first["evidence"] == dict(case=rows[0]["case"], candidate_sha=SHA,
                                     receipt="run.json", run_id="synthetic-1",
                                     raw_sha256=hashlib.sha256(payload).hexdigest())
    assert second["evidence"] == dict(case=rows[1]["case"], candidate_sha=SHA,
                                      receipt="job.log", run_id="raw", run_attempt="2",
                                      job="suite", raw_sha256=hashlib.sha256(raw).hexdigest(),
                                      checkout_count=1)
    assert all(r["issues"] == ["missing_id"] and "evidence" not in r
               for r in report["rows"][2:])


def test_mixed_matrix(tmp_path, sample):
    rows, _, _ = mixed(tmp_path, sample)
    receipt = sample[1]
    rows[0].update(job=" build ", run_attempt=3)
    for row, status in zip(rows[2:4], ("failed", "skipped")):
        row["status"] = status
        receipt["log"] = receipt["log"].replace(row["case"] + " PASSED",
                                                  row["case"] + " " + status.upper())
    rows[4]["id"] = rows[5]["id"]
    rows[6]["case"] = rows[7]["case"]
    rows[8]["candidate_sha"] = OTHER
    rows[9]["run_id"] = "wrong"
    receipt["log"] += "\n" + rows[10]["case"] + " PASSED"
    write(tmp_path / "run.json", receipt)
    next(row for row in rows if row["id"] == "V1-AT-059").update(environment="mock", receipt="run.json")
    process = run(tmp_path, rows[::-1])
    assert process.returncode == 1
    report = json.loads(process.stdout)
    assert report == audit(tmp_path, rows)
    results = report["rows"]
    assert [r["id"] for r in results] == list(evidence.read_matrix())
    assert len(results) == len(evidence.read_matrix())
    assert report["counts"] == Counter(r["status"] for r in results) == dict(
        passed=len(evidence.read_matrix()) - 10, failed=1, skipped=1, not_run=7,
        external_pending=1)
    assert report["gaps"] == [{k: v for k, v in r.items() if k != "evidence"}
                              for r in results if r["status"] != "passed"]
    assert [r["issues"] for r in results[2:11]] == [
        ["failed"], ["skipped"], ["missing_id"], ["duplicate_id"], ["duplicate_case"],
        ["duplicate_case"], ["candidate_sha_mismatch"], ["run_id_mismatch"], ["ambiguous_result"]]
    assert "missing_external_scope" in next(row for row in results if row["id"] == "V1-AT-059")["issues"]
    assert results[0]["evidence"]["job"] == "build"
    assert results[0]["evidence"]["run_attempt"] == "3"
    assert "run_attempt" not in results[2]["evidence"]
    for result in results:
        assert ("evidence" in result) == (result["status"] in ("passed", "failed", "skipped"))


def test_raw_ambiguous_and_json_receipt_binding(tmp_path, sample):
    rows, _, raw = mixed(tmp_path, sample)
    receipt = sample[1]
    receipt.update(job=" suite ", run_attempt=4)
    write(tmp_path / "run.json", receipt)
    process = run(tmp_path, rows)
    assert process.returncode == 0
    report = json.loads(process.stdout)
    assert len(report["rows"]) == report["counts"]["passed"] == len(evidence.read_matrix())
    assert all(r["status"] == "passed" and not r["issues"] for r in report["rows"])
    assert report["rows"][0]["evidence"]["run_attempt"] == "4"
    assert report["rows"][0]["evidence"]["job"] == "suite"
    (tmp_path / "job.log").write_bytes(raw + (rows[1]["case"] + " FAILED\n").encode())
    report = audit(tmp_path, rows)
    assert not report["raw_receipts"] and "evidence" not in report["rows"][1]
    assert report["rows"][1]["issues"] == ["ambiguous_result"]
    rows[0]["receipt"] = "other.json"
    write(tmp_path / "other.json", dict(receipt, candidate_sha=OTHER))
    assert "evidence" not in audit(tmp_path, rows)["rows"][0]
    assert run(tmp_path, rows, sha="short").returncode == 2


def test_shared_receipt_snapshot(tmp_path, sample, monkeypatch):
    rows, payload, _ = mixed(tmp_path, sample)
    path = tmp_path / "run.json"
    original = type(path).read_bytes
    reads = []

    def replace_after_read(self):
        data = original(self)
        if self == path:
            reads.append(self)
            self.write_bytes(b"{}")
        return data

    monkeypatch.setattr(type(path), "read_bytes", replace_after_read)
    report = audit(tmp_path, rows)
    assert report["complete"] and reads == [path]
    assert {r["evidence"]["raw_sha256"] for r in report["rows"]
            if r["evidence"]["receipt"] == "run.json"} == {hashlib.sha256(payload).hexdigest()}
