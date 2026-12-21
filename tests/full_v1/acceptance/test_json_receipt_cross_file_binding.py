"""FV1-ACCEPT-DEV-18：JSON 同位元組跨檔仍代表同一份執行收據。"""
import json

import pytest

from test_full_v1_evidence import audit, evidence, run, sample, write  # noqa: F401


def copy_receipt(tmp_path, receipt, name):
    write(tmp_path / name, receipt)


@pytest.mark.parametrize("field,first,second,issue", [
    ("job", "unit", "integration", "conflicting_job"),
    ("run_attempt", 1, 2, "conflicting_run_attempt"),
])
def test_identical_cross_file_omitted_binding_rejected_by_cli(
        tmp_path, sample, field, first, second, issue):
    rows, receipt = sample
    copy_receipt(tmp_path, receipt, "copy.json")
    rows[0].update(receipt="run.json", **{field: first})
    rows[1].update(receipt="copy.json", **{field: second})

    report = audit(tmp_path, rows)
    cli = run(tmp_path, rows)

    assert cli.returncode == 1, cli.stderr
    assert json.loads(cli.stdout) == report
    assert report["counts"]["passed"] == len(evidence.read_matrix()) - 2
    assert [(gap["id"], gap["issues"]) for gap in report["gaps"]] == [
        ("V1-AT-001", [issue]), ("V1-AT-002", [issue])]


def test_identical_cross_file_attempt_conflict_is_order_independent(tmp_path, sample):
    rows, receipt = sample
    copy_receipt(tmp_path, receipt, "copy.json")
    rows[0].update(receipt="run.json", run_attempt=1)
    rows[1].update(receipt="copy.json", run_attempt=2)

    reports = []
    for ordered in (rows, rows[::-1]):
        report = audit(tmp_path, ordered)
        cli = run(tmp_path, ordered)
        assert cli.returncode == 1, cli.stderr
        assert json.loads(cli.stdout) == report
        reports.append(report)
    assert reports[0] == reports[1]


def test_identical_cross_file_consistent_binding_keeps_each_source(tmp_path, sample):
    rows, receipt = sample
    copy_receipt(tmp_path, receipt, "copy.json")
    rows[0].update(receipt="run.json", run_attempt=1, job="unit")
    rows[1].update(receipt="copy.json", run_attempt="1", job=" unit ")

    report = audit(tmp_path, rows)

    assert report["complete"]
    evidence = [report["rows"][index]["evidence"] for index in (0, 1)]
    assert [item["receipt"] for item in evidence] == ["run.json", "copy.json"]
    assert evidence[0]["raw_sha256"] == evidence[1]["raw_sha256"]
    assert [item["run_attempt"] for item in evidence] == ["1", "1"]
    assert [item["job"] for item in evidence] == ["unit", "unit"]


def test_different_json_bytes_do_not_share_omitted_binding_claims(tmp_path, sample):
    rows, receipt = sample
    (tmp_path / "other.json").write_bytes(
        json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8"))
    rows[0].update(receipt="run.json", job="unit")
    rows[1].update(receipt="other.json", job="integration")

    report = audit(tmp_path, rows)

    assert report["complete"]
    first, second = (report["rows"][index]["evidence"] for index in (0, 1))
    assert first["raw_sha256"] != second["raw_sha256"]
    assert [first["job"], second["job"]] == ["unit", "integration"]
