"""只驗證 FV1-ACCEPT 的離線判讀。所有收據與外部範圍均為合成資料。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
try:
    from scripts import full_v1_evidence as evidence
finally:
    sys.path.pop(0)

SHA = "a" * 40
OTHER = "b" * 40
TOTAL = 72


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def sample(tmp_path):
    matrix = evidence.read_matrix()
    rows = []
    for key, spec in matrix.items():
        rows.append(dict(id=key, candidate_sha=SHA, case=f"tests/test_flow.py::test_flow[{key}]",
                         entry="POST /example", environment="mock", data_source="fixture",
                         expected=spec["expected"], observed=f"assertion {key} matched",
                         status="passed", receipt="run.json"))
    receipt = dict(candidate_sha=SHA, run_id="synthetic-1",
                   log="\n".join(f"{r['case']} PASSED    [  1%]" for r in rows))
    write(tmp_path / "run.json", receipt)
    device_rows = [row for row in rows if row["id"] in ("V1-AT-047", "V1-AT-060")]
    for row in device_rows:
        row.update(environment="device_test", data_source="physical device interaction",
                   receipt="device.json")
    write(tmp_path / "device.json",
          dict(receipt, run_id="synthetic-device", environment="device_test",
               data_source="physical device interaction",
               external_evidence=["mobile_device", "physical_keyboard", "zoom", "no_audio"],
               log="\n".join(row["case"] + " PASSED [100%]" for row in device_rows)))
    external = next(row for row in rows if row["id"] == "V1-AT-059")
    external.update(environment="supplier_test", receipt="supplier.json")
    write(tmp_path / "supplier.json",
          dict(receipt, run_id="synthetic-2", environment="supplier_test",
               account_scope="fixture-only", operations=["read", "write", "verify", "transfer"],
               log=external["case"] + " PASSED [100%]"))
    return rows, receipt


def run(tmp_path, rows, sha=SHA):
    manifest = tmp_path / "rows.json"
    write(manifest, rows)
    return subprocess.run([sys.executable, evidence.__file__, sha, str(manifest)],
                          cwd=tmp_path, capture_output=True, text=True)


def audit(tmp_path, rows):
    return evidence.audit(rows, SHA, tmp_path, evidence.read_matrix())


def test_same_version_reuse_without_modification(tmp_path, sample):
    rows, _ = sample
    before = (tmp_path / "run.json").read_bytes()
    process = run(tmp_path, rows)
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert result["complete"] and result["counts"]["passed"] == TOTAL
    assert not result["gaps"] and not result["errors"]
    assert (tmp_path / "run.json").read_bytes() == before


def test_complete_claim_count_does_not_prove_coverage(tmp_path, sample):
    rows, _ = sample
    rows[-1] = rows[0].copy()
    assert len(rows) == TOTAL
    process = run(tmp_path, rows)
    assert process.returncode == 1
    result = json.loads(process.stdout)
    assert [(gap["id"], gap["issues"]) for gap in result["gaps"]] == [
        ("V1-AT-001", ["duplicate_id"]), ("UCV-AT-012", ["missing_id"])]
    assert result["counts"]["passed"] == TOTAL - 2


def test_unknown_and_duplicate_case(tmp_path, sample):
    rows, _ = sample
    rows.append({"id": "V1-AT-061"})
    result = audit(tmp_path, rows)
    assert not result["complete"] and result["errors"] == [{"row": TOTAL + 1, "unknown_id": "V1-AT-061"}]
    rows[1]["case"] = rows[0]["case"]
    assert [g["issues"] for g in audit(tmp_path, rows)["gaps"]] == [["duplicate_case"]] * 2


def test_same_name_wrong_version(tmp_path, sample):
    rows, receipt = sample
    write(tmp_path / "old.json", dict(receipt, candidate_sha=OTHER))
    rows[0]["receipt"] = "old.json"
    rows[1]["candidate_sha"] = OTHER
    rows[2]["case"] = rows[2]["case"].replace("test_flow.py", "test_other.py")
    assert [g["issues"] for g in audit(tmp_path, rows)["gaps"]] == [
        ["receipt_sha_mismatch"], ["candidate_sha_mismatch"], ["missing_result"]]


def test_zero_exit_all_skipped(tmp_path, sample):
    rows, receipt = sample
    for row in rows:
        row["receipt"] = "run.json"
    receipt.update(exit_code=0, log=receipt["log"].replace("PASSED", "SKIPPED (no database)"))
    write(tmp_path / "run.json", receipt)
    result = audit(tmp_path, rows)
    assert not result["complete"] and result["counts"]["skipped"] == TOTAL
    assert result["counts"]["passed"] == 0


def test_distinct_gaps(tmp_path, sample):
    rows, receipt = sample
    receipt["log"] = receipt["log"].replace("PASSED", "FAILED", 1).replace("PASSED", "SKIPPED", 1)
    write(tmp_path / "run.json", receipt)
    rows[0]["status"] = "failed"
    rows[1]["status"] = "skipped"
    rows[2] = dict(id=rows[2]["id"], status="not_run")
    rows[3] = dict(id=rows[3]["id"], status="external_pending")
    assert audit(tmp_path, rows)["counts"] == dict(
        passed=TOTAL - 4, failed=1, skipped=1, not_run=1, external_pending=1)


@pytest.mark.parametrize("field", ["case", "entry", "environment", "data_source", "expected",
                                   "observed", "status", "receipt", "candidate_sha"])
def test_missing_row_field(tmp_path, sample, field):
    rows, _ = sample
    rows[0][field] = " "
    result = audit(tmp_path, rows)
    assert not result["complete"] and field in result["gaps"][0]["issues"][0]


@pytest.mark.parametrize("log", ["", "60 passed", "tests/test_flow.py::test_flow PASSED",
                                 "tests/test_flow.py::test_flow[V1-AT-001] XPASS"])
def test_file_or_summary_is_insufficient(tmp_path, sample, log):
    rows, receipt = sample
    write(tmp_path / "run.json", dict(receipt, log=log))
    # 047／060 和 059 各有獨立、完整的外部收據；主共用收據不足時只剩這三列。
    assert audit(tmp_path, rows)["counts"]["passed"] == 3


def test_conflicting_results_and_wrong_expectation(tmp_path, sample):
    rows, receipt = sample
    receipt["log"] += "\n" + rows[0]["case"] + " ERROR"
    write(tmp_path / "run.json", receipt)
    rows[1]["expected"] = rows[2]["expected"]
    assert [gap["issues"] for gap in audit(tmp_path, rows)["gaps"]] == [
        ["ambiguous_result"], ["expected_mismatch"]]


def test_mock_cannot_prove_real_channel(tmp_path, sample):
    rows, _ = sample
    row = next(r for r in rows if r["id"] == "V1-AT-059")
    row.update(environment="mock", receipt="run.json")
    assert audit(tmp_path, rows)["counts"]["external_pending"] == 1


@pytest.mark.parametrize("key, required", [
    ("V1-AT-047", ["mobile_device"]),
    ("V1-AT-060", ["physical_keyboard", "zoom", "no_audio"]),
])
def test_mock_cannot_prove_physical_device_interaction(tmp_path, sample, key, required):
    rows, _ = sample
    row = next(row for row in rows if row["id"] == key)
    row.update(environment="mock", data_source="fixture", receipt="run.json")
    report = audit(tmp_path, rows)
    result = next(item for item in report["rows"] if item["id"] == key)
    assert result["status"] == "external_pending"
    assert "missing_external_device_environment" in result["issues"]
    assert "missing_external_device_source" in result["issues"]
    for item in required:
        assert f"missing_external_evidence_{item}" in result["issues"]


@pytest.mark.parametrize("source", ["mobile simulator", "Android emulator", "手機模擬器"])
def test_simulator_cannot_prove_physical_device_interaction(tmp_path, sample, source):
    """正式 CLI 不得將一致宣稱的模擬器收據誤認為實機證據。"""
    rows, _ = sample
    for row in rows:
        if row["id"] in ("V1-AT-047", "V1-AT-060"):
            row["data_source"] = source
    receipt = json.loads((tmp_path / "device.json").read_text(encoding="utf-8"))
    write(tmp_path / "device.json", {**receipt, "data_source": source})
    process = run(tmp_path, rows)
    assert process.returncode == 1, process.stderr
    report = json.loads(process.stdout)
    assert report["counts"]["passed"] == TOTAL - 2
    for key in ("V1-AT-047", "V1-AT-060"):
        result = next(item for item in report["rows"] if item["id"] == key)
        assert result["status"] == "external_pending"
        assert "missing_external_device_source" in result["issues"]


@pytest.mark.parametrize("source", [
    "非實機",
    "no physical device",
    "mock physical device",
    "synthetic physical device",
])
def test_only_exact_positive_device_source_can_prove_physical_interaction(tmp_path, sample, source):
    """正式 CLI 不得因來源文字含實機關鍵字就放行 047／060。"""
    rows, _ = sample
    for row in rows:
        if row["id"] in ("V1-AT-047", "V1-AT-060"):
            row["data_source"] = source
    receipt = json.loads((tmp_path / "device.json").read_text(encoding="utf-8"))
    write(tmp_path / "device.json", {**receipt, "data_source": source})
    process = run(tmp_path, rows)
    assert process.returncode == 1, process.stderr
    report = json.loads(process.stdout)
    assert report["counts"]["passed"] == TOTAL - 2
    for key in ("V1-AT-047", "V1-AT-060"):
        result = next(item for item in report["rows"] if item["id"] == key)
        assert result["status"] == "external_pending"
        assert "missing_external_device_source" in result["issues"]


def test_device_receipt_must_positively_identify_physical_source(tmp_path, sample):
    rows, _ = sample
    receipt = json.loads((tmp_path / "device.json").read_text(encoding="utf-8"))
    receipt.pop("data_source")
    write(tmp_path / "device.json", receipt)
    report = audit(tmp_path, rows)
    for key in ("V1-AT-047", "V1-AT-060"):
        result = next(item for item in report["rows"] if item["id"] == key)
        assert result["status"] == "external_pending"
        assert "missing_external_device_source" in result["issues"]


@pytest.mark.parametrize("key, evidence, expected", [
    ("V1-AT-047", [], ["missing_external_evidence_mobile_device"]),
    ("V1-AT-060", ["physical_keyboard"],
     ["missing_external_evidence_zoom", "missing_external_evidence_no_audio"]),
])
def test_missing_physical_device_evidence_stays_external_pending(tmp_path, sample, key, evidence, expected):
    rows, _ = sample
    payload = json.loads((tmp_path / "device.json").read_text(encoding="utf-8"))
    write(tmp_path / "device.json", {**payload, "external_evidence": evidence})
    report = audit(tmp_path, rows)
    result = next(item for item in report["rows"] if item["id"] == key)
    assert result["status"] == "external_pending"
    assert set(result["issues"]) >= set(expected)


def test_empty_and_invalid_input(tmp_path):
    assert audit(tmp_path, [])["counts"]["not_run"] == TOTAL
    assert run(tmp_path, [], "short").returncode == 2
    assert run(tmp_path, {}).returncode == 2


def test_read_actual_matrix_and_optional_ownership(tmp_path):
    path = tmp_path / "matrix.md"
    index = tmp_path / "index.json"
    text = evidence.MATRIX.read_text(encoding="utf-8")
    path.write_text(text.replace("V1-AT-060", "V1-AT-001"), encoding="utf-8")
    with pytest.raises(ValueError):
        evidence.read_matrix(path, index)
    path.write_text(text, encoding="utf-8")
    matrix = evidence.read_matrix(path, index)
    owners = {k: dict(features=v["features"], tasks=["fixture"]) for k, v in matrix.items()}
    document = json.loads(evidence.INDEX.read_text(encoding="utf-8"))
    write(index, {"acceptance": owners, "unified_conversation": document["unified_conversation"]})
    assert evidence.read_matrix(path, index)["V1-AT-020"]["tasks"] == ["fixture"]
    owners["V1-AT-020"]["features"] = ["F01"]
    write(index, {"acceptance": owners, "unified_conversation": document["unified_conversation"]})
    with pytest.raises(ValueError):
        evidence.read_matrix(path, index)


def test_pytest_verbose_receipt(tmp_path, sample):
    rows, receipt = sample
    (tmp_path / "test_probe.py").write_text(
        "import pytest\ndef test_ok(): pass\n"
        "@pytest.mark.skip(reason='no database')\ndef test_skip(): pass\n",
        encoding="utf-8")
    probe = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "--color=no", "test_probe.py"],
        cwd=tmp_path, text=True, capture_output=True, check=True)
    write(tmp_path / "probe.json", dict(receipt, log=probe.stdout))
    rows[0].update(case="test_probe.py::test_ok", receipt="probe.json")
    rows[1].update(case="test_probe.py::test_skip", receipt="probe.json", observed="")
    report = audit(tmp_path, rows)
    assert report["counts"]["passed"] == TOTAL - 1
    assert report["gaps"][0]["status"] == "skipped"


@pytest.mark.parametrize("field", ["environment", "data_source", "entry"])
def test_conflicting_receipt_context(tmp_path, sample, field):
    rows, receipt = sample
    write(tmp_path / "other.json", {**receipt, field: "different"})
    rows[0]["receipt"] = "other.json"
    assert audit(tmp_path, rows)["gaps"][0]["issues"] == [f"{field}_mismatch"]


def test_invalid_files_do_not_hide_other_gaps(tmp_path, sample):
    rows, _ = sample
    (tmp_path / "empty").touch()
    for row, path in zip(rows, ["missing", "empty", "../run.json"]):
        row.update(receipt=path)
    assert [g["issues"] for g in audit(tmp_path, rows)["gaps"]] == [
        ["receipt_missing"], ["unreadable_receipt"], ["invalid_receipt_path"]]
