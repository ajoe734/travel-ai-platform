"""VOICE-E2E-TRAVEL-01 的 RAGFlow 收據。所有申報均為本機合成。"""
import json

import pytest

from voice_evidence_test import bundle, holdout_report, run, write

KEY = "ragflow_measurements"


@pytest.fixture
def receipt(tmp_path):
    bundle(tmp_path)
    return json.loads((tmp_path / f"{KEY}.json").read_text())


def reject(tmp_path, receipt, issue):
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(tmp_path / "rows.json", 1)
    assert not result["structure_complete"]
    assert KEY not in result["structurally_valid"]
    assert set(result["gaps"]) == {KEY}
    assert issue in result["gaps"][KEY]


def test_refs_alone_are_insufficient(tmp_path, receipt):
    receipt.pop("holdout_report", None)
    receipt["refs"]["image_digest"] = "arbitrary"
    reject(tmp_path, receipt, "invalid_holdout_report")


@pytest.mark.parametrize("key", ["image_digest", "holdout"])
def test_detached_reference(tmp_path, receipt, key):
    receipt["refs"][key] = "another-evidence-id"
    reject(tmp_path, receipt, "holdout_ref_mismatch")


@pytest.mark.parametrize("field,value", [
    ("annotations_dataset_id", " "), ("observations_run_id", "another-run"),
    ("observations_source_kind", "synthetic"), ("annotations_source_kind", "synthetic"),
    ("expected_engine_release", "v1.0.0"), ("observed_engine_release", "latest"),
    ("expected_engine_image_digest", "sha256:" + "a" * 64),
    ("observed_engine_image_digest", "sha256:" + "b" * 64),
    ("observed_engine_image_digest", "ref-ragflow_measurements-image_digest"),
    ("observed_engine_release", None), ("extra", "unverified"),
])
def test_source(tmp_path, receipt, field, value):
    receipt["holdout_report"]["data_source"][field] = value
    reject(tmp_path, receipt, "invalid_holdout_source")


def test_matching_wrong_pin(tmp_path, receipt):
    source = receipt["holdout_report"]["data_source"]
    source["expected_engine_image_digest"] = source["observed_engine_image_digest"] = "sha256:" + "0" * 64
    reject(tmp_path, receipt, "invalid_holdout_source")


@pytest.mark.parametrize("field", ["schema_version", "data_source", "coverage", "gate",
                                   "holdout_ref", "image_digest_ref"])
def test_missing_report_field(tmp_path, receipt, field):
    del receipt["holdout_report"][field]
    reject(tmp_path, receipt, "invalid_holdout_report")


@pytest.mark.parametrize("count", [0, -1, True, 1.0, "1", None])
def test_invalid_sample_count(tmp_path, receipt, count):
    coverage = receipt["holdout_report"]["coverage"]
    for field in ("total_annotations", "total_observations", "matched_queries", "complete_queries"):
        coverage[field] = count
    reject(tmp_path, receipt, "invalid_holdout_coverage")


def test_incomplete_sample(tmp_path, receipt):
    receipt["holdout_report"]["coverage"]["complete_queries"] -= 1
    reject(tmp_path, receipt, "invalid_holdout_coverage")


@pytest.mark.parametrize("field,value", [
    ("passed", 1), ("status", "incomplete"), ("failure_reasons", ["missing"]),
    ("synthetic_only", True), ("engine_pin_matched", False), ("live_acceptance_eligible", False),
])
def test_gate(tmp_path, receipt, field, value):
    receipt["holdout_report"]["gate"][field] = value
    reject(tmp_path, receipt, "invalid_holdout_gate")


def test_synthetic_report_in_provider_claim(tmp_path, receipt):
    receipt["holdout_report"] = holdout_report(receipt["refs"], receipt["run_id"], True)
    reject(tmp_path, receipt, "invalid_holdout_source")


@pytest.mark.parametrize("simulated", [True, False])
def test_bound_report_keeps_external_pending(tmp_path, simulated):
    result = run(bundle(tmp_path, simulated), int(simulated))
    assert result["structure_complete"]
    assert {KEY, "UCV-AT-012"} <= set(result["structurally_valid"])
    assert result["external_acceptance"] == "external_pending"


MEASUREMENTS = ("quality", "latency", "cost", "isolation")


@pytest.mark.parametrize("key", MEASUREMENTS)
def test_unrelated_measurement(tmp_path, receipt, key):
    receipt["refs"][key] = "another-evidence-id"
    reject(tmp_path, receipt, f"invalid_holdout_{key}_ref")


@pytest.mark.parametrize("left,right", [
    (left, right) for i, left in enumerate(MEASUREMENTS) for right in MEASUREMENTS[i + 1:]
])
def test_swapped_measurements(tmp_path, receipt, left, right):
    refs = receipt["refs"]
    refs[left], refs[right] = refs[right], refs[left]
    reject(tmp_path, receipt, f"invalid_holdout_{left}_ref")
