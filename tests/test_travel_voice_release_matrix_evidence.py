"""VOICE-E2E-TRAVEL-01 接回 release_matrix。合成資料只驗證離線結構。"""
import json

import pytest

from voice_evidence_test import KEYS, bundle, run, write


@pytest.mark.parametrize("ref", ["v1", "ucv"])
def test_unresolved_matrix_reference(tmp_path, ref):
    path = bundle(tmp_path)
    receipt = tmp_path / "release_matrix.json"
    data = json.loads(receipt.read_text())
    data["refs"][ref] = f"missing-{ref}-matrix"
    write(receipt, data)
    assert f"missing_{ref}_matrix" in run(path, 1)["gaps"]["release_matrix"]


def matrix_gaps(path):
    report = run(path, 1)
    assert not report["structure_complete"]
    assert set(report["gaps"]) == {"release_matrix"}
    return report["gaps"]["release_matrix"]


@pytest.mark.parametrize("name", ["v1", "ucv"])
@pytest.mark.parametrize("mutation,issue", [
    ("missing", "missing_id"), ("duplicate", "duplicate_id"),
    ("candidate_sha", "candidate_sha_mismatch"), ("expected", "expected_mismatch"),
    ("run_id", "run_id_mismatch"), ("receipt", "receipt_missing"),
    ("status", "external_pending"),
])
def test_required_claims(tmp_path, name, mutation, issue):
    path = bundle(tmp_path)
    manifest = tmp_path / f"{name}.json"
    rows = json.loads(manifest.read_text())
    row = rows[-1]
    if mutation == "missing":
        rows.pop()
    elif mutation == "duplicate":
        rows.append(row)
    else:
        row[mutation] = {"candidate_sha": "b" * 40, "status": "external_pending"}.get(mutation, "other")
    write(manifest, rows)
    assert f"{row['id']}.{issue}" in matrix_gaps(path)


@pytest.mark.parametrize("field,value,issue", [
    ("candidate_sha", "b" * 40, "receipt_sha_mismatch"),
    ("log", "tests/test_release.py::test_result[V1-AT-001] FAILED", "failed"),
    ("tenant_id", "other", "tenant_id_mismatch"),
    ("project", "foreign", "project_mismatch"),
    ("id", "V1-AT-002", "id_mismatch"),
    ("simulated", True, "unexpected_field"),
    ("data_source", "fixture", "data_source_mismatch"),
])
def test_v1_receipt(tmp_path, field, value, issue):
    path = bundle(tmp_path)
    receipt = tmp_path / "V1-AT-001.json"
    write(receipt, {**json.loads(receipt.read_text()), field: value})
    assert f"V1-AT-001.{issue}" in matrix_gaps(path)


@pytest.mark.parametrize("key,field,issue", [
    ("V1-AT-047", "external_evidence", "missing_external_evidence_mobile_device"),
    ("V1-AT-059", "operations", "missing_operation_transfer"),
    ("V1-AT-060", "external_evidence", "missing_external_evidence_no_audio"),
])
def test_external_requirements(tmp_path, key, field, issue):
    path = bundle(tmp_path)
    receipt = tmp_path / f"{key}.json"
    data = json.loads(receipt.read_text())
    data[field].pop()
    write(receipt, data)
    assert f"{key}.{issue}" in matrix_gaps(path)


@pytest.mark.parametrize("environment,source,issue", [
    ("simulation", "fixture", "environment_mismatch"),
    ("supplier_test", "fixture", "invalid_data_source"),
    ("supplier_test", "mock", "invalid_data_source"),
])
def test_consistent_fake_source_cannot_prove_real_run(tmp_path, environment, source, issue):
    path = bundle(tmp_path)
    manifest = tmp_path / "v1.json"
    rows = json.loads(manifest.read_text())
    receipt = tmp_path / rows[0]["receipt"]
    data = json.loads(receipt.read_text())
    for record in (rows[0], data):
        record.update(environment=environment, data_source=source)
    write(receipt, data)
    write(manifest, rows)
    assert f"V1-AT-001.{issue}" in matrix_gaps(path)


@pytest.mark.parametrize("field", ["observed", "tenant_id", "project", "receipt"])
def test_independently_passing_ucv_must_match_journey(tmp_path, field):
    path = bundle(tmp_path)
    manifest = tmp_path / "ucv.json"
    rows = json.loads(manifest.read_text())
    if field == "receipt":
        data = json.loads((tmp_path / rows[0]["receipt"]).read_text())
        write(tmp_path / "alternate.json", {**data, "thread_id": "foreign"})
        rows[0][field] = "alternate.json"
    else:
        rows[0][field] = "other"
    write(manifest, rows)
    assert "UCV-AT-001.journey_mismatch" in matrix_gaps(path)


def share_travel_run(path, key, v1_id, *, reuse_case, reverse=False):
    main = json.loads(path.read_text())
    original = next(row for row in main if row["id"] == key)
    source = json.loads((path.parent / original["receipt"]).read_text())
    manifest = path.parent / "v1.json"
    rows = json.loads(manifest.read_text())
    claim = next(row for row in rows if row["id"] == v1_id)
    receipt = path.parent / claim["receipt"]
    data = json.loads(receipt.read_text())
    for record in (claim, data):
        record.update(run_id=original["run_id"], entry=original["entry"])
        if reuse_case:
            record["case"] = original["case"]
    if reuse_case:
        data["log"] = source["log"]
    if reverse:
        write(path, main[::-1])
        rows.reverse()
    write(manifest, rows)
    write(receipt, data)


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("v1_id,reverse", [("V1-AT-001", False), ("V1-AT-059", True)])
def test_release_rejects_reused_travel_case(tmp_path, key, v1_id, reverse):
    path = bundle(tmp_path)
    share_travel_run(path, key, v1_id, reuse_case=True, reverse=reverse)
    assert f"{v1_id}.duplicate_case" in matrix_gaps(path)


def test_different_run_does_not_make_a_reused_case_unique(tmp_path):
    path = bundle(tmp_path)
    share_travel_run(path, "real_channels", "V1-AT-001", reuse_case=True)
    manifest = tmp_path / "v1.json"
    rows = json.loads(manifest.read_text())
    receipt = tmp_path / rows[0]["receipt"]
    rows[0]["run_id"] = "another-run"
    write(manifest, rows)
    write(receipt, {**json.loads(receipt.read_text()), "run_id": "another-run"})
    assert "V1-AT-001.duplicate_case" in matrix_gaps(path)


def test_distinct_cases_in_one_run_with_shared_ucv_rows(tmp_path):
    path = bundle(tmp_path)
    share_travel_run(path, "real_channels", "V1-AT-001", reuse_case=False, reverse=True)
    report = run(path, 0)
    assert report["structure_complete"]
    assert report["structurally_valid"].count("UCV-AT-001") == 1


def test_joint_audit_rejects_cross_matrix_case_reuse(tmp_path):
    path = bundle(tmp_path)
    manifest = tmp_path / "v1.json"
    rows = json.loads(manifest.read_text())
    rows[0]["case"] = json.loads((tmp_path / "ucv.json").read_text())[0]["case"]
    write(manifest, rows)
    assert "UCV-AT-001.duplicate_case" in matrix_gaps(path)


def test_matrix_symlink_outside_bundle(tmp_path):
    folder = tmp_path / "bundle"
    folder.mkdir()
    path = bundle(folder)
    manifest = folder / "v1.json"
    manifest.symlink_to(manifest.rename(tmp_path / "outside.json"))
    assert "invalid_v1_matrix_path" in matrix_gaps(path)


def test_duplicate_json_field(tmp_path):
    path = bundle(tmp_path)
    (tmp_path / "ucv.json").write_text('[{"id":"x","id":"y"}]')
    assert "unreadable_ucv_matrix" in matrix_gaps(path)


def test_full_release_stays_pending(tmp_path):
    path = bundle(tmp_path)
    report = run(path, 0)
    assert report["structure_complete"] and report["external_acceptance"] == "external_pending"
    assert "release_matrix" in report["structurally_valid"]


def test_matrix_gap_survives_separate_journey_failure(tmp_path):
    path = bundle(tmp_path)
    manifest = tmp_path / "ucv.json"
    rows = json.loads(manifest.read_text())
    write(manifest, rows + [rows[0]])
    (tmp_path / rows[0]["receipt"]).unlink()
    gaps = run(path, 1)["gaps"]
    assert "receipt_missing" in gaps["UCV-AT-001"]
    assert "UCV-AT-001.duplicate_id" in gaps["release_matrix"]


def test_unknown_id_does_not_count_as_complete(tmp_path):
    path = bundle(tmp_path)
    manifest = tmp_path / "v1.json"
    rows = json.loads(manifest.read_text())
    write(manifest, rows + [{"id": "V1-AT-061"}])
    assert "unknown_matrix_row_61" in matrix_gaps(path)
