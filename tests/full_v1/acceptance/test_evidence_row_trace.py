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
