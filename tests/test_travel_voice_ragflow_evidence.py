"""VOICE-E2E-TRAVEL-01 的 RAGFlow 收據。所有申報均為本機合成。"""
import json

import pytest

from scripts.ragflow_holdout import build_synthetic_holdout, evaluate_holdout
from scripts.verify_travel_voice import holdout_measurement_ref, valid_latency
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
                                   "holdout_ref", "image_digest_ref", "retrieval_metrics",
                                   "answer_metrics", "telemetry_metrics", "isolation_metrics"])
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


@pytest.mark.parametrize("key", MEASUREMENTS)
def test_missing_measurement_ref(tmp_path, receipt, key):
    del receipt["refs"][key]
    reject(tmp_path, receipt, f"missing_ref_{key}")


@pytest.mark.parametrize("key", MEASUREMENTS)
def test_other_run_ref(tmp_path, receipt, key):
    other = receipt["refs"].copy()
    holdout_report(other, "run-2", False)
    receipt["refs"][key] = other[key]
    reject(tmp_path, receipt, f"invalid_holdout_{key}_ref")


def rebind(receipt):
    report = receipt["holdout_report"]
    receipt["refs"].update({k: holdout_measurement_ref(k, report) for k in MEASUREMENTS})


MRR = "retrieval_metrics.mrr"
CITATION = "answer_metrics.citation_correctness"
LATENCY = "telemetry_metrics.query_latency_ms"
COST = "telemetry_metrics.cost_per_1k_queries"
HITS = "isolation_metrics.cross_tenant_hits"


def section(receipt, path):
    group, key = path.split(".")
    return receipt["holdout_report"][group][key]


@pytest.mark.parametrize("path", [MRR, CITATION, LATENCY, COST, HITS])
def test_detached_metric_source(tmp_path, receipt, path):
    section(receipt, path)["data_source"]["observations_run_id"] = "other-run"
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("path,field,value", [
    (MRR, "denominator", 0), (MRR, "evaluated_query_ids", []),
    (MRR, "numerator_sum", -1), (MRR, "value", 0.25),
    (CITATION, "denominator", 0), (CITATION, "numerator", True),
    (CITATION, "value", 1.1), (CITATION, "value", None),
    (LATENCY, "sample_count", 0), (LATENCY, "expected_count", 11),
    (LATENCY, "available", False), (LATENCY, "min_ms", -1),
    (LATENCY, "p95_ms", 10), (LATENCY, "p50_ms", True),
    (LATENCY, "p95_ms", 230),
    (COST, "query_count", 0), (COST, "status", "partial"),
    (COST, "currency", "TWD"), (COST, "embedding_cost_usd", -1),
    (COST, "total_cost_usd", 0.0), (COST, "cost_per_1k_queries_usd", 1.0),
    (HITS, "total_queries", 0), (HITS, "retrieval_total_hits", 0),
    (HITS, "answer_total_citations", 0), (HITS, "zero_leakage", 1),
    (HITS, "retrieval_cross_tenant_hits", 1), (HITS, "answer_cross_tenant_citations", 1),
    (HITS, "total_cross_tenant_hits", 1), (HITS, "answer_cross_tenant_query_ids", ["q1"]),
    ("isolation_metrics.scope_violations", "internal_leak_hits", 1),
])
def test_contradiction_even_with_recomputed_refs(tmp_path, receipt, path, field, value):
    section(receipt, path)[field] = value
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("path,field", [
    (MRR, "value"), (CITATION, "value"), (LATENCY, "p95_ms"),
    (COST, "total_cost_usd"), (HITS, "total_cross_tenant_hits"),
])
def test_nonfinite_metric(tmp_path, receipt, path, field):
    section(receipt, path)[field] = float("inf")
    reject(tmp_path, receipt, "invalid_json_constant")


def test_changed_valid_measurement_needs_new_refs(tmp_path, receipt):
    cost = section(receipt, COST)
    cost.update(query_count=500, cost_per_1k_queries_usd=5.0)
    reject(tmp_path, receipt, "invalid_holdout_cost_ref")
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    assert run(tmp_path / "rows.json", 0)["structure_complete"]


def test_synthetic_cannot_claim_live_eligibility(tmp_path):
    bundle(tmp_path, True)
    receipt = json.loads((tmp_path / f"{KEY}.json").read_text())
    receipt["holdout_report"]["gate"].update(synthetic_only=False, live_acceptance_eligible=True)
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_gate")


def test_fractional_cost_matches_holdout_arithmetic(tmp_path):
    bundle(tmp_path, True)
    receipt = json.loads((tmp_path / f"{KEY}.json").read_text())
    annotations, observations = build_synthetic_holdout()
    observations["run_id"] = receipt["run_id"]
    observations["telemetry"]["cost"].update(
        embedding_cost_usd=0.1, rerank_cost_usd=0.2, infra_cost_usd=0.3)
    report = evaluate_holdout(annotations, observations, require_pinned_engine=True)
    section(receipt, COST).update(report["telemetry_metrics"]["cost_per_1k_queries"])
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(tmp_path / "rows.json", 1)
    assert result["structure_complete"] and result["mode"] == "simulation"


@pytest.mark.parametrize("field", ["duplicate_citation_count", "ungrounded_citation_count"])
@pytest.mark.parametrize("value", [12, -1, True, 1.0, "1", None])
def test_invalid_citation_count_after_rebinding(tmp_path, receipt, field, value):
    assert section(receipt, HITS)["answer_total_citations"] == 11
    section(receipt, CITATION)[field] = value
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("total,duplicates,ungrounded", [
    (1, 0, 0), (6, 0, 0), (11, 0, 5), (11, 4, 0), (11, 4, 4),
    # 1<=ungrounded<=duplicates 時，重複的首筆至多與一筆無依據引用疊為同一筆，
    # 其餘無依據引用仍須各自佔用額度；total=correct+duplicates+1 不足以容納。
    (9, 1, 1), (12, 4, 2),
])
def test_insufficient_citations_after_rebinding(tmp_path, receipt, total, duplicates, ungrounded):
    hits = section(receipt, HITS)
    quality = section(receipt, CITATION)
    assert hits["answer_total_citations"] == 11 and quality["numerator"] == 7
    hits["answer_total_citations"] = total
    quality.update(duplicate_citation_count=duplicates, ungrounded_citation_count=ungrounded)
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("total,duplicates,ungrounded", [
    (7, 0, 0), (11, 3, 0), (11, 0, 4), (11, 3, 4),
    # 同一組 duplicates/ungrounded，total 剛好等於 correct+duplicates+2 的最小可行邊界。
    (10, 1, 1), (13, 4, 2),
])
def test_minimum_citations_after_rebinding(tmp_path, receipt, total, duplicates, ungrounded):
    section(receipt, HITS)["answer_total_citations"] = total
    quality = section(receipt, CITATION)
    assert quality["numerator"] == 7
    quality.update(duplicate_citation_count=duplicates, ungrounded_citation_count=ungrounded)
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    assert run(tmp_path / "rows.json", 0)["structure_complete"]


@pytest.mark.parametrize("total", [1, 11])
def test_citation_count_bounds_allow_overlap(tmp_path, receipt, total):
    section(receipt, HITS)["answer_total_citations"] = total
    quality = section(receipt, CITATION)
    quality.update(numerator=0, value=0.0, duplicate_citation_count=total - 1,
                   ungrounded_citation_count=total)
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    assert run(tmp_path / "rows.json", 0)["structure_complete"]

    quality["duplicate_citation_count"] = total
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


def test_shared_conflict_citations_are_counted_in_both_fields(tmp_path):
    _, observations = build_synthetic_holdout()
    answers = [row["answer"] for row in observations["observations"]]
    assert any(a["citations"] and a["citations"] == a["conflict_citations"] for a in answers)
    rows = bundle(tmp_path, True)
    receipt = json.loads((tmp_path / f"{KEY}.json").read_text())
    assert section(receipt, HITS)["answer_total_citations"] == sum(
        len(a["citations"]) + len(a["conflict_citations"]) for a in answers
    )
    assert section(receipt, CITATION)["duplicate_citation_count"] == 0
    result = run(rows, 1)
    assert result["structure_complete"] and result["external_acceptance"] == "external_pending"


def test_mrr_exceeds_retrieval_hits_after_rebinding(tmp_path, receipt):
    assert section(receipt, MRR)["numerator_sum"] == 8.0
    section(receipt, HITS)["retrieval_total_hits"] = 1
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("total", [0.0, 0.5, 1.0])
def test_mrr_within_one_hit_after_rebinding(tmp_path, receipt, total):
    section(receipt, HITS)["retrieval_total_hits"] = 1
    mrr = section(receipt, MRR)
    mrr.update(numerator_sum=total, value=total / mrr["denominator"])
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(tmp_path / "rows.json", 0)
    assert result["structure_complete"] and result["external_acceptance"] == "external_pending"


def test_mrr_exceeds_evaluated_queries_after_rebinding(tmp_path, receipt):
    mrr = section(receipt, MRR)
    total = mrr["denominator"] + 1.0
    section(receipt, HITS)["retrieval_total_hits"] = int(total)
    mrr.update(numerator_sum=total, value=total / mrr["denominator"])
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


def generated_latency(samples):
    annotations, observations = build_synthetic_holdout()
    case, observation = annotations["cases"][0], observations["observations"][0]
    annotations["cases"] = [dict(case, query_id=f"q{i}") for i in range(len(samples))]
    observations["observations"] = [
        dict(observation, query_id=f"q{i}", retrieval=dict(observation["retrieval"], latency_ms=ms))
        for i, ms in enumerate(samples)
    ]
    report = evaluate_holdout(annotations, observations, require_pinned_engine=True)
    return report["telemetry_metrics"]["query_latency_ms"]


@pytest.mark.parametrize("samples", [
    [0], [0.3, 0.1], [0.1, 0.2, 0.7], [0.1, 0.1, 0.3, 0.9],
    [1, 4, 4, 9], [2] * 5, [120] + [230] * 10 + [340],
    [0.1] * 19 + [0.7], [0.1] * 20 + [0.7], list(range(50)),
])
def test_generated_latency_bounds(samples):
    metric = generated_latency(samples)
    assert valid_latency(metric, len(samples), metric["data_source"])


@pytest.mark.parametrize("samples,field,value", [
    ([1], "max_ms", 2),
    ([0, 100], "p50_ms", 49), ([0, 100], "p95_ms", 96),
    ([0, 20, 100], "p95_ms", 93),
    # 兩個中間值的平均為 20，倒數第二筆至多 40，故 p95 至多 91。
    ([0, 0, 40, 100], "p95_ms", 92),
    ([0, 20, 20, 100], "p95_ms", 87),
    ([120] + [230] * 10 + [340], "p95_ms", 279.49),
    ([0] * 19 + [100], "p95_ms", 0),
])
def test_impossible_latency_bounds(samples, field, value):
    metric = generated_latency(samples)
    metric[field] = value
    assert not valid_latency(metric, len(samples), metric["data_source"])
