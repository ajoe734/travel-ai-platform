"""VOICE-E2E-TRAVEL-01 的 RAGFlow 收據。所有申報均為本機合成。"""
from copy import deepcopy
from dataclasses import fields
import json
import random
from uuid import uuid4

import pytest

from connectors.ragflow.retrieval import RetrievalOutcome
from scripts import verify_travel_voice as voice
from scripts.ragflow_holdout import THRESHOLD_METRICS, build_synthetic_holdout, evaluate_holdout
from scripts.verify_travel_voice import holdout_measurement_ref, valid_latency
import voice_evidence_test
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
ABSTENTION = "answer_metrics.abstention"
CONFLICT = "answer_metrics.conflict_detection"
LAG = "telemetry_metrics.index_update_lag_ms"
RESOURCES = "telemetry_metrics.resources"


def section(receipt, path):
    group, key = path.split(".")
    return receipt["holdout_report"][group][key]


def adopt(receipt, **bounds):
    """改寫合成門檻，讓案例只剩待測的規則。"""
    receipt["holdout_report"]["thresholds"].update(bounds)


RANKED = ("recall_at_k", "precision_at_k", "ndcg_at_k")


def set_rank_metric(receipt, name, k, total):
    metric = receipt["holdout_report"]["retrieval_metrics"][name][k]
    metric.update(numerator_sum=total, value=total / metric["denominator"])


@pytest.mark.parametrize("path", [MRR, CITATION, LATENCY, COST, HITS,
                                  ABSTENTION, CONFLICT, LAG, RESOURCES])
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
    (ABSTENTION, "false_abstention_rate"), (CONFLICT, "value"),
    (LAG, "max_ms"), (RESOURCES, "cpu_cores_peak"),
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
    adopt(receipt, min_citation_correctness=0)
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
    # 唯一命中落在第 1/total 名，截點指標須對應同一筆命中。
    for k in ("1", "3", "5"):
        found = float(total > 0 and 1 / total <= int(k))
        for name, value in zip(RANKED, (found, found / int(k), found)):
            set_rank_metric(receipt, name, k, value)
    adopt(receipt, min_mrr=0, min_recall_at_k={"3": 0}, min_precision_at_k={"1": 0}, min_ndcg_at_k={"3": 0})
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


NEW_METRICS = (ABSTENTION, CONFLICT, LAG, RESOURCES)


@pytest.mark.parametrize("paths", [*((path,) for path in NEW_METRICS), NEW_METRICS])
def test_missing_new_metric_after_rebinding(tmp_path, receipt, paths):
    for path in paths:
        group, key = path.split(".")
        del receipt["holdout_report"][group][key]
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("group,key", [("answer_metrics", "faithfulness"),
                                       ("telemetry_metrics", "throughput")])
def test_extra_metric_after_rebinding(tmp_path, receipt, group, key):
    receipt["holdout_report"][group][key] = {}
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


# 共用測資為 12 筆查詢：引用 7、拒答 4、衝突 1。
def test_shared_answer_denominators(receipt):
    assert [section(receipt, p)["denominator"] for p in (CITATION, ABSTENTION, CONFLICT)] == [7, 4, 1]
    assert section(receipt, ABSTENTION)["false_abstention_denominator"] == 8
    assert section(receipt, CONFLICT)["false_positive_denominator"] == 11


@pytest.mark.parametrize("path,field,value", [
    (path, field, value)
    for path, fields in (
        (ABSTENTION, ("numerator", "denominator", "false_abstention_count",
                      "false_abstention_denominator")),
        (CONFLICT, ("numerator", "denominator", "false_positive_count",
                    "false_positive_denominator")),
        (LAG, ("sample_count",)),
    )
    for field in fields for value in (99, -1, True, 1.0, "1", None)
    if (path, value) != (LAG, 99)
] + [
    (path, field, value)
    for path, fields in ((LAG, ("p50_ms", "p95_ms", "max_ms")),
                         (RESOURCES, ("cpu_cores_peak", "ram_gib_peak", "disk_gib_used")))
    for field in fields for value in (-1, True, "1", None)
] + [
    (ABSTENTION, "value", 0.5), (ABSTENTION, "value", 1), (ABSTENTION, "value", None),
    (ABSTENTION, "false_abstention_rate", 0.1), (ABSTENTION, "false_abstention_rate", None),
    (CONFLICT, "value", 0.5), (CONFLICT, "value", None),
    (CONFLICT, "false_positive_rate", 0.1), (CONFLICT, "false_positive_rate", None),
    (LAG, "sample_count", 0), (LAG, "available", 1), (LAG, "status", "missing"),
    (RESOURCES, "available", False), (RESOURCES, "status", "partial"),
    (RESOURCES, "missing_fields", ["cpu_cores_peak"]),
])
def test_new_metric_contradiction_after_rebinding(tmp_path, receipt, path, field, value):
    section(receipt, path)[field] = value
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("path,count,total,rate", [
    (ABSTENTION, "numerator", "denominator", "value"),
    (ABSTENTION, "false_abstention_count", "false_abstention_denominator", "false_abstention_rate"),
    (CONFLICT, "numerator", "denominator", "value"),
    (CONFLICT, "false_positive_count", "false_positive_denominator", "false_positive_rate"),
])
@pytest.mark.parametrize("offset", [-1, 1])
def test_count_out_of_range_with_matching_rate(tmp_path, receipt, path, count, total, rate, offset):
    metric = section(receipt, path)
    value = -1 if offset < 0 else metric[total] + 1
    metric.update({count: value, rate: value / metric[total]})
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("path", NEW_METRICS)
def test_new_metric_fields_are_exact(tmp_path, receipt, path):
    metric = section(receipt, path)
    for field in list(metric):
        value = metric.pop(field)
        rebind(receipt)
        reject(tmp_path, receipt, "invalid_holdout_metrics")
        metric[field] = value
    metric["extra"] = "unverified"
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


def set_answer_counts(receipt, cited, no_answer, conflict):
    """一致改寫三類分母與比率，使案例只剩分類合計或樣本數的矛盾。"""
    section(receipt, CITATION).update(numerator=cited, denominator=cited, value=1.0)
    section(receipt, ABSTENTION).update(
        numerator=no_answer, denominator=no_answer, value=1.0 if no_answer else None,
        false_abstention_denominator=cited + conflict)
    section(receipt, CONFLICT).update(
        numerator=conflict, denominator=conflict, value=1.0 if conflict else None,
        false_positive_denominator=cited + no_answer)


def exclude_queries(receipt, excluded_count):
    mrr = section(receipt, MRR)
    ids = mrr["evaluated_query_ids"] + mrr["excluded_no_answer_query_ids"]
    split = len(ids) - excluded_count
    mrr.update(evaluated_query_ids=ids[:split], excluded_no_answer_query_ids=ids[split:],
               denominator=split, value=mrr["numerator_sum"] / split)


def test_zero_abstention_sample_after_rebinding(tmp_path, receipt):
    exclude_queries(receipt, 0)
    set_answer_counts(receipt, 11, 0, 1)
    section(receipt, ABSTENTION)["no_answer_queries_with_retrieval_hits"] = []
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


def test_zero_conflict_sample_after_rebinding(tmp_path, receipt):
    set_answer_counts(receipt, 8, 4, 0)
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("counts", [
    (6, 4, 1), (7, 4, 2),  # 合計少於或多於 12 筆完整查詢。
    (6, 5, 1), (8, 3, 1),  # 合計相符，但拒答分母不等於 4 筆 MRR 排除查詢。
])
def test_answer_denominators_disagree_with_queries(tmp_path, receipt, counts):
    set_answer_counts(receipt, *counts)
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


def test_excluded_queries_disagree_with_abstention(tmp_path, receipt):
    exclude_queries(receipt, 3)
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("path,field,value", [
    (ABSTENTION, "false_abstention_denominator", 7),
    (CONFLICT, "false_positive_denominator", 7),
])
def test_wrong_error_denominator_with_zero_rate(tmp_path, receipt, path, field, value):
    metric = section(receipt, path)
    assert metric[field] != value
    metric[field] = value
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


def test_no_answer_retrieval_hits_stay_within_excluded(tmp_path, receipt):
    mrr = section(receipt, MRR)
    excluded, evaluated = mrr["excluded_no_answer_query_ids"], mrr["evaluated_query_ids"]
    abstention = section(receipt, ABSTENTION)
    for leaked in (excluded * 2, evaluated[:1], ["unknown"], [1], [[]], None, "", {},
                   {excluded[0]: 1}):
        abstention["no_answer_queries_with_retrieval_hits"] = leaked
        rebind(receipt)
        reject(tmp_path, receipt, "invalid_holdout_metrics")
    for leaked in ([], list(excluded)):
        abstention["no_answer_queries_with_retrieval_hits"] = leaked
        rebind(receipt)
        write(tmp_path / f"{KEY}.json", receipt)
        assert run(tmp_path / "rows.json", 0)["structure_complete"]


@pytest.mark.parametrize("p50,p95,high", [(300, 200, 400), (100, 500, 400), (500, 450, 400)])
def test_index_lag_quantile_order(tmp_path, receipt, p50, p95, high):
    section(receipt, LAG).update(p50_ms=p50, p95_ms=p95, max_ms=high)
    rebind(receipt)
    reject(tmp_path, receipt, "invalid_holdout_metrics")


@pytest.mark.parametrize("path,update", [
    # 低比率、零用量與極端用量仍合乎契約，是否合格只看收據記錄的門檻。
    (ABSTENTION, dict(numerator=0, value=0.0)),
    (CONFLICT, dict(numerator=0, value=0.0)),
    (LAG, dict(sample_count=1, p50_ms=0, p95_ms=0, max_ms=0)),
    (RESOURCES, dict(cpu_cores_peak=0, ram_gib_peak=0.0, disk_gib_used=1e9)),
])
def test_consistent_values_do_not_imply_threshold(tmp_path, receipt, path, update):
    section(receipt, path).update(update)
    adopt(receipt, min_abstention_rate=0, min_conflict_detection_rate=0)
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(tmp_path / "rows.json", 0)
    assert result["structure_complete"] and result["external_acceptance"] == "external_pending"


def test_scored_failures_keep_consistent_counts(tmp_path):
    """由正式計分器產生誤拒答、漏拒答與衝突誤報，摘錄仍須前後一致。"""
    rows = bundle(tmp_path, True)
    receipt = json.loads((tmp_path / f"{KEY}.json").read_text())
    annotations, observations = build_synthetic_holdout()
    observations["run_id"] = receipt["run_id"]
    rows_by_id = {o["query_id"]: o for o in observations["observations"]}
    answers = {k: o["answer"] for k, o in rows_by_id.items()}
    kinds = {kind: [c["query_id"] for c in annotations["cases"]
                    if (c["expect_no_answer"], c["expect_conflict"]) == flags]
             for kind, flags in (("cited", (False, False)), ("none", (True, False)),
                                 ("conflict", (False, True)))}
    answers[kinds["none"][0]].update(abstained=False, conflict_detected=True)
    rows_by_id[kinds["none"][1]]["retrieval"]["hits"] = rows_by_id[kinds["cited"][0]]["retrieval"]["hits"]
    answers[kinds["cited"][0]].update(abstained=True, citations=[])
    answers[kinds["conflict"][0]].update(conflict_detected=False)
    report = evaluate_holdout(annotations, observations, require_pinned_engine=True)
    excerpt = receipt["holdout_report"]
    excerpt["answer_metrics"] = report["answer_metrics"]
    excerpt["isolation_metrics"] = report["isolation_metrics"]
    assert section(receipt, ABSTENTION)["numerator"] == 3
    assert section(receipt, ABSTENTION)["no_answer_queries_with_retrieval_hits"] == [kinds["none"][1]]
    assert section(receipt, ABSTENTION)["false_abstention_count"] == 1
    assert section(receipt, CONFLICT)["numerator"] == 0
    assert section(receipt, CONFLICT)["false_positive_count"] == 1
    adopt(receipt, min_abstention_rate=0, min_conflict_detection_rate=0)
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(rows, 1)
    assert result["structure_complete"] and result["external_acceptance"] == "external_pending"


# 以下為多語多格式、門檻、四項演練與採用審查。修正前的工具不讀取這些內容，缺少時仍會通過。
DRILLS = ("update", "withdrawal", "outage", "restore")
PENDING_THRESHOLDS = ["pending_threshold_" + key for key in THRESHOLD_METRICS]


def reject_only(tmp_path, receipt, *issues):
    """重新綁定摘錄後，確認缺件只來自指定原因。"""
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(tmp_path / "rows.json", 1)
    assert set(result["gaps"]) == {KEY} and KEY not in result["structurally_valid"]
    assert sorted(result["gaps"][KEY]) == sorted(issues)


def test_receipt_without_new_evidence_lists_every_gap(tmp_path, receipt):
    """這是修正前可通過的收據內容。"""
    report = receipt["holdout_report"]
    del report["thresholds"], report["coverage"]["language"], report["coverage"]["document_type"]
    for name in (*DRILLS, "adoption_review"):
        del receipt["refs"][name]
    del receipt["ragflow_drills"], receipt["adoption_review"]
    reject_only(tmp_path, receipt, "missing_holdout_language", "missing_holdout_document_type",
                "missing_holdout_thresholds", *PENDING_THRESHOLDS, "pending_adoption_review",
                *("missing_drill_" + name for name in DRILLS),
                *("missing_ref_" + name for name in (*DRILLS, "adoption_review")))


@pytest.mark.parametrize("field,value", [("language", "en"), ("document_type", "pdf")])
def test_single_kind_scored_by_holdout(tmp_path, monkeypatch, field, value):
    """由正式計分器對單一語言或單一格式的標註集計分，其他內容均有效。"""
    def uniform():
        annotations, observations = build_synthetic_holdout()
        for case in annotations["cases"]:
            case[field] = value
        return annotations, observations

    monkeypatch.setattr(voice_evidence_test, "build_synthetic_holdout", uniform)
    result = run(bundle(tmp_path), 1)
    assert result["gaps"] == {KEY: ["insufficient_holdout_" + field]}


@pytest.mark.parametrize("field", ["language", "document_type"])
def test_distribution_counts(tmp_path, receipt, field):
    coverage = receipt["holdout_report"]["coverage"]
    original = coverage[field]
    assert sum(original.values()) == coverage["complete_queries"] == 12
    first = next(iter(original))
    for counts, issues in (
        (dict(original, **{first: original[first] + 1}), [f"holdout_{field}_count_mismatch"]),
        ({}, ["insufficient_holdout_" + field, f"holdout_{field}_count_mismatch"]),
        *((value, ["invalid_holdout_" + field]) for value in (
            None, [], "zh-TW", dict(original, other=1), *(dict(original, **{first: count})
                                                         for count in (0, -1, True, 1.0, "1", None)))),
    ):
        coverage[field] = counts
        reject_only(tmp_path, receipt, *issues)
    del coverage[field]
    reject_only(tmp_path, receipt, "missing_holdout_" + field)


@pytest.mark.parametrize("key", THRESHOLD_METRICS)
def test_missing_threshold_is_pending(tmp_path, receipt, key):
    del receipt["holdout_report"]["thresholds"][key]
    reject_only(tmp_path, receipt, "pending_threshold_" + key)


def test_empty_thresholds_are_pending(tmp_path, receipt):
    receipt["holdout_report"]["thresholds"] = {}
    reject_only(tmp_path, receipt, *PENDING_THRESHOLDS)


def test_threshold_without_cutoff_is_pending(tmp_path, receipt):
    adopt(receipt, min_recall_at_k={})
    reject_only(tmp_path, receipt, "pending_threshold_min_recall_at_k")


def assert_complete(tmp_path, receipt):
    rebind(receipt)
    write(tmp_path / f"{KEY}.json", receipt)
    result = run(tmp_path / "rows.json", 0)
    assert result["structure_complete"] and result["external_acceptance"] == "external_pending"


# 合成摘錄的實際值。門檻等於實際值時達標，再嚴一點就未達，gate 申報通過也不採信。
@pytest.mark.parametrize("key,name,met,failed", [
    ("min_recall_at_k", "min_recall_at_k[1]", {"1": 0.875}, {"1": 0.876}),
    ("min_precision_at_k", "min_precision_at_k[1]", {"1": 1}, None),
    ("max_p95_latency_ms", "max_p95_latency_ms", 329, 328.9),
    ("max_index_lag_p95_ms", "max_index_lag_p95_ms", 1560, 1559.9),
    ("max_cost_per_1k_queries_usd", "max_cost_per_1k_queries_usd", 2.5, 2.4),
])
def test_threshold_boundary(tmp_path, receipt, key, name, met, failed):
    adopt(receipt, **{key: met})
    assert_complete(tmp_path, receipt)
    if failed is not None:
        adopt(receipt, **{key: failed})
        reject_only(tmp_path, receipt, "threshold_failed_" + name)


@pytest.mark.parametrize("path,key", [(CITATION, "min_citation_correctness"), (ABSTENTION, "min_abstention_rate"),
                                      (CONFLICT, "min_conflict_detection_rate")])
def test_failed_answer_threshold(tmp_path, receipt, path, key):
    section(receipt, path).update(numerator=0, value=0.0)
    reject_only(tmp_path, receipt, "threshold_failed_" + key)


def test_failed_rank_thresholds(tmp_path, receipt):
    # 半數查詢的第一筆相關命中移到第 2 名以後，其餘不變。
    for name in RANKED:
        set_rank_metric(receipt, name, "1", 4.0)
    set_rank_metric(receipt, "ndcg_at_k", "3", 6.0)
    mrr = section(receipt, MRR)
    mrr.update(numerator_sum=6.0, value=0.75)
    reject_only(tmp_path, receipt, "threshold_failed_min_mrr", "threshold_failed_min_precision_at_k[1]",
                "threshold_failed_min_ndcg_at_k[3]")


def test_threshold_cutoff_outside_excerpt(tmp_path, receipt):
    adopt(receipt, min_recall_at_k={"3": 0.8, "10": 0})
    reject_only(tmp_path, receipt, "unverified_threshold_min_recall_at_k[10]")


@pytest.mark.parametrize("thresholds", [
    None, [], "none", {"min_f1": 0.5}, {"min_mrr": True}, {"min_mrr": 1.1}, {"min_mrr": -0.1}, {"min_mrr": "0.8"},
    {"min_mrr": None}, {"max_p95_latency_ms": 10 ** 400}, {"min_recall_at_k": 0.8}, {"min_recall_at_k": {"0": 0.8}},
    {"min_recall_at_k": {"²": 0.8}},
])
def test_invalid_thresholds(tmp_path, receipt, thresholds):
    receipt["holdout_report"]["thresholds"] = thresholds
    reject_only(tmp_path, receipt, "invalid_holdout_thresholds")


def check(receipt):
    """直接呼叫收證規則，供大量反例使用，正式命令列另由其他案例執行。"""
    rebind(receipt)
    return voice.check_ragflow(receipt, receipt["refs"], receipt["environment"] == "simulation")


@pytest.mark.parametrize("name", RANKED)
def test_rank_metric_contradiction(receipt, name):
    assert check(receipt) == []
    metrics = receipt["holdout_report"]["retrieval_metrics"]
    changes = [{field: value} for field, value in (
        ("denominator", 7), ("value", 0.123), ("numerator_sum", True), ("numerator_sum", None),
        ("evaluated_query_ids", []), ("excluded_no_answer_query_ids", []), ("data_source", {}), ("extra", 1))]
    # 比率與加總一致，但超過樣本數、為負，或與其他兩項不能同時成立。
    changes += [dict(numerator_sum=total, value=total / 8) for total in (8.1, -1.0, 0.0)]
    for change in changes:
        original = deepcopy(metrics[name]["3"])
        metrics[name]["3"].update(change)
        assert "invalid_holdout_metrics" in check(receipt), change
        metrics[name]["3"] = original
    for cutoffs in ({}, None, [], {"3": metrics[name]["3"]}, {"0": metrics[name]["3"]}):
        original, metrics[name] = metrics[name], cutoffs
        assert "invalid_holdout_metrics" in check(receipt), cutoffs
        metrics[name] = original
    del metrics[name]
    assert "invalid_holdout_metrics" in check(receipt)


def test_rank_metrics_are_jointly_possible(receipt):
    metrics = receipt["holdout_report"]["retrieval_metrics"]
    original = deepcopy(metrics)
    set_rank_metric(receipt, "recall_at_k", "5", 7.5)  # 截點變大，召回率不會下降。
    assert "invalid_holdout_metrics" in check(receipt)
    metrics.update(deepcopy(original))
    metrics["mrr"].update(numerator_sum=4.0, value=0.5)  # precision@1 為 1 時，mrr 必為 1。
    assert "invalid_holdout_metrics" in check(receipt)
    metrics.update(deepcopy(original))
    hits = section(receipt, HITS)
    hits["retrieval_total_hits"] = 9  # precision@3、@5 合計 10 筆相關命中。
    assert "invalid_holdout_metrics" in check(receipt)
    hits["retrieval_total_hits"] = 10
    assert check(receipt) == []


def test_scored_reports_are_always_consistent():
    """正式計分器產生的摘錄不得被一致性規則誤拒，涵蓋漏命中、錯序、重複與跳號。"""
    choose = random.Random(27)
    for _ in range(300):
        annotations, observations = build_synthetic_holdout()
        for row in observations["observations"]:
            hits = row["retrieval"]["hits"]
            choose.shuffle(hits)
            hits = hits[choose.randrange(2):] + choose.sample(hits, choose.randrange(len(hits) + 1))
            rank = 0
            for index, hit in enumerate(hits):
                rank += choose.randint(1, 3)
                hits[index] = dict(hit, rank=rank)
            row["retrieval"]["hits"] = hits
        report = evaluate_holdout(annotations, observations, ks=choose.sample(range(1, 12), 3))
        excerpt = dict(report, retrieval_metrics={k: report["retrieval_metrics"][k] for k in ("mrr", *RANKED)},
                       telemetry_metrics={k: report["telemetry_metrics"][k] for k in (
                           "query_latency_ms", "cost_per_1k_queries", "index_update_lag_ms", "resources")})
        assert voice.valid_holdout_metrics(excerpt, 12, report["data_source"])


def drill(receipt, name):
    index = DRILLS.index(name)
    assert receipt["ragflow_drills"][index]["drill"] == name
    return receipt["ragflow_drills"][index], f"ragflow_drills[{index}]."


@pytest.mark.parametrize("name", DRILLS)
def test_missing_or_duplicate_drill(tmp_path, receipt, name):
    row, _ = drill(receipt, name)
    receipt["ragflow_drills"].append(deepcopy(row))
    reject_only(tmp_path, receipt, "duplicate_drill_" + name)
    receipt["ragflow_drills"] = [r for r in receipt["ragflow_drills"] if r["drill"] != name]
    reject_only(tmp_path, receipt, "missing_drill_" + name)


@pytest.mark.parametrize("name", DRILLS)
def test_drill_claim(receipt, name):
    row, prefix = drill(receipt, name)
    for field, value, issue in (
        ("tenant_id", "tenant-b", "tenant_id_mismatch"), ("environment", "production", "environment_mismatch"),
        ("run_id", "run-2", "run_id_mismatch"), ("candidate_sha", "c" * 40, "candidate_sha_mismatch"),
        ("data_source", "fixture", "data_source_mismatch"), ("evidence_ref", str(uuid4()), "evidence_ref_mismatch"),
        ("evidence_ref", receipt["refs"]["adoption_review"], "evidence_ref_mismatch"),
        *(("result", result, "result_" + result) for result in ("failed", "skipped", "not_run", "external_pending")),
        ("result", "ok", "invalid_result"), ("waived", True, "unexpected_field"),
        *(("checked_count", count, "invalid_checked_count") for count in (0, -1, True, 1.0, "1", None)),
        *(("observed", value, "invalid_observed") for value in (None, {}, [], dict(row["observed"], extra=1))),
    ):
        original = dict(row)
        row[field] = value
        assert check(receipt) == [prefix + issue], (field, value)
        row.clear()
        row.update(original)
    for field in sorted(voice.DRILL_FIELDS - {"drill"}):
        value = row.pop(field)
        assert check(receipt) == [prefix + "missing_" + field]
        row[field] = value


@pytest.mark.parametrize("name,field,value,issue", [
    ("update", "cited_revision", 1, "cited_revision_mismatch"),
    ("update", "previous_revision", 2, "revision_not_advanced"),
    ("update", "superseded_hits", 1, "invalid_observed"), ("update", "superseded_hits", False, "invalid_observed"),
    ("update", "current_revision", "2", "invalid_observed"), ("update", "previous_revision", 0, "invalid_observed"),
    ("withdrawal", "withdrawn_hits", 1, "invalid_observed"), ("withdrawal", "withdrawn_hits", None, "invalid_observed"),
    ("outage", "status", "SUCCEEDED", "invalid_observed"), ("outage", "fallback_used", True, "invalid_observed"),
    ("outage", "fallback_used", 0, "invalid_observed"),
    ("restore", "restored_documents", 11, "document_count_mismatch"),
    ("restore", "expected_documents", 0, "invalid_observed"), ("restore", "cross_tenant_hits", 1, "invalid_observed"),
])
def test_drill_observation(tmp_path, receipt, name, field, value, issue):
    row, prefix = drill(receipt, name)
    row["observed"][field] = value
    reject_only(tmp_path, receipt, prefix + issue)


@pytest.mark.parametrize("name", (*DRILLS, "adoption_review"))
def test_drill_and_review_refs_are_independent(receipt, name):
    row = receipt["adoption_review"] if name == "adoption_review" else drill(receipt, name)[0]
    other = "withdrawal" if name == "update" else "update"
    shared_ref = str(uuid4())
    receipt["refs"]["holdout"] = receipt["holdout_report"]["holdout_ref"] = shared_ref
    assert check(receipt) == []  # 評測引用本身可用 UUIDv4，但不得兼作演練證據。
    for value in ("arbitrary", receipt["refs"][other], shared_ref):
        receipt["refs"][name] = row["evidence_ref"] = value
        assert check(receipt) == ["invalid_drill_ref"]


def test_adoption_review_is_pending(tmp_path, receipt):
    review = receipt["adoption_review"]
    for conclusion in ("rejected", "pending", "accepted with conditions", "Accepted", " accepted", "", None, True):
        review["conclusion"] = conclusion
        assert check(receipt) == ["pending_adoption_review.unaccepted_conclusion"]
    reject_only(tmp_path, receipt, "pending_adoption_review.unaccepted_conclusion")
    for value in (None, [], "accepted"):
        receipt["adoption_review"] = value
        assert check(receipt) == ["pending_adoption_review"]
    del receipt["adoption_review"]
    reject_only(tmp_path, receipt, "pending_adoption_review")


def test_adoption_review_fields(receipt):
    review = receipt["adoption_review"]
    for field in sorted(voice.ADOPTION_REVIEW_FIELDS):
        value = review.pop(field)
        assert check(receipt) == ["pending_adoption_review.missing_" + field]
        review[field] = value
    for field, value, issue in (
        ("reviewer", "王小明", "invalid_reviewer"), ("reviewer", None, "invalid_reviewer"),
        ("evidence_ref", str(uuid4()), "evidence_ref_mismatch"), ("run_id", "run-2", "run_id_mismatch"),
        ("candidate_sha", "c" * 40, "candidate_sha_mismatch"), ("tenant_id", "tenant-b", "tenant_id_mismatch"),
        ("waived", True, "unexpected_field"),
    ):
        original = dict(review)
        review[field] = value
        assert check(receipt) == ["pending_adoption_review." + issue]
        review.clear()
        review.update(original)


def test_malformed_values_are_rejected_without_crashing(receipt):
    assert check(receipt) == []
    report = receipt["holdout_report"]
    targets = [(receipt, "ragflow_drills"), *((receipt["ragflow_drills"], index) for index in range(4)),
               *((row, name) for row in receipt["ragflow_drills"] for name in row),
               (receipt, "adoption_review"), *((receipt["adoption_review"], name) for name in receipt["adoption_review"]),
               (report, "coverage"), (report, "thresholds"),
               *((group, name) for group in (report["coverage"], report["thresholds"], report["retrieval_metrics"])
                 for name in group),
               *((receipt["refs"], name) for name in receipt["refs"] if name not in MEASUREMENTS)]
    for target, name in targets:
        original = target[name]
        for value in (None, True, 1.5, "", [], {}, ["x"], {"a": 1}, [[]]):
            if value == original:
                continue  # 完整樣本的缺測清單原本就是空陣列。
            target[name] = value
            assert check(receipt), (name, value)
        target[name] = original


def test_outage_fields_follow_retrieval_outcome():
    assert set(voice.RAGFLOW_DRILLS["outage"][1]) <= {field.name for field in fields(RetrievalOutcome)}
