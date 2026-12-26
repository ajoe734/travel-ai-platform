"""Unit and CLI tests for scripts/ragflow_holdout.py (stdlib unittest only).

Covers hand-calculated IR metrics, rank swap, duplicate hit penalties,
separate answer citation/abstention/conflict scoring, cross-tenant leakage,
invalid/missing/cost-absent non-false-pass guards, synthetic coverage,
SourceRef projection compatibility, and official CLI telemetry checks.
"""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from scripts import ragflow_holdout as rh

ROOT = Path(__file__).resolve().parents[3]
CLI_SCRIPT = ROOT / "scripts" / "ragflow_holdout.py"
CONTRACT_SCHEMA = json.loads(
    (ROOT / "specs" / "full_v1" / "shared" / "contract.schema.json").read_text(encoding="utf-8")
)
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _make_ref(label: str, *, tenant: str = "north", revision: int = 1,
              source_revision: str | None = None, external_ref: str = "ext-1",
              fragment_ref: str | None = None, purpose: str = "guest_terms",
              usage: str = "ACTIVE", approved: bool = True) -> dict:
    tenant_id = rh.uid(tenant)
    store_id = rh.uid(f"{tenant}/store")
    service_id = rh.uid(f"{tenant}/package")
    return {
        "tenant_id": tenant_id,
        "source_id": rh.uid(f"{tenant}/{label}"),
        "revision": revision,
        "source_revision": source_revision or f"v{revision}",
        "external_ref": external_ref,
        "fragment_ref": fragment_ref or f"frag#{label}",
        "account_id": rh.uid(f"{tenant}/{label}/account"),
        "scope_id": rh.uid(f"{store_id}/{service_id}/web"),
        "observed_at": "2026-12-01T00:00:00Z",
        "purpose": purpose,
        "usage": usage,
        "store_id": store_id,
        "channel": "web",
        "service_id": service_id,
        "approved": approved,
    }


def _base_telemetry(query_count: int = 1) -> dict:
    return {
        "ingestion_documents": 10,
        "ingestion_duration_seconds": 5.0,
        "query_duration_seconds": 2.0,
        "index_update_lags_ms": [100.0, 200.0],
        "resources": {
            "cpu_cores_peak": 2.0,
            "ram_gib_peak": 8.0,
            "disk_gib_used": 20.0,
        },
        "cost": {
            "currency": "USD",
            "query_count": query_count,
            "embedding_cost_usd": 0.10,
            "rerank_cost_usd": 0.20,
            "infra_cost_usd": 0.70,
        },
    }


def _single_query_fixture(relevant: list[dict], hits: list[dict],
                          answer: dict, *, expect_no_answer: bool = False,
                          expect_conflict: bool = False,
                          expected_conflict_refs: list[dict] | None = None,
                          purpose: str = "guest_terms") -> tuple[dict, dict]:
    tenant_id = rh.uid("north")
    ann = {
        "schema_version": "1.0",
        "dataset_id": "test-ds",
        "source_kind": "human_labeled",
        "cases": [
            {
                "query_id": "q1",
                "tenant_id": tenant_id,
                "store_id": rh.uid("north/store"),
                "channel": "web",
                "service_id": rh.uid("north/package"),
                "purpose": purpose,
                "as_of": "2026-12-20T08:00:00Z",
                "language": "zh-TW",
                "document_type": "pdf",
                "query_text": "測試查詢",
                "expect_no_answer": expect_no_answer,
                "expect_conflict": expect_conflict,
                "relevant_evidence": relevant,
                "expected_conflict_refs": expected_conflict_refs or [],
            }
        ],
    }
    obs = {
        "schema_version": "1.0",
        "run_id": "test-run",
        "source_kind": "recorded_ragflow",
        "engine": {
            "release": rh.PINNED_ENGINE_RELEASE,
            "image_digest": rh.PINNED_ENGINE_IMAGE_DIGEST,
        },
        "observations": [
            {
                "query_id": "q1",
                "tenant_id": tenant_id,
                "retrieval": {"hits": hits, "latency_ms": 150.0},
                "answer": answer,
            }
        ],
        "telemetry": _base_telemetry(query_count=1),
    }
    return ann, obs


class TestRagflowHoldout(unittest.TestCase):
    def test_hand_calculated_retrieval_metrics(self) -> None:
        a = _make_ref("a")
        b = _make_ref("b")
        c = _make_ref("c")
        x = _make_ref("x")
        y = _make_ref("y")
        z = _make_ref("z")
        north = rh.uid("north")
        ann = {
            "schema_version": "1.0",
            "dataset_id": "hand-calc-ds",
            "source_kind": "human_labeled",
            "cases": [
                {
                    "query_id": "q1", "tenant_id": north,
                    "store_id": rh.uid("north/store"), "channel": "web",
                    "service_id": rh.uid("north/package"), "purpose": "guest_terms",
                    "as_of": "2026-12-20T08:00:00Z", "language": "zh-TW",
                    "document_type": "pdf", "query_text": "Q1",
                    "expect_no_answer": False, "expect_conflict": False,
                    "relevant_evidence": [
                        {"ref": a, "relevance": 2, "required_for_answer": True},
                        {"ref": b, "relevance": 1, "required_for_answer": False},
                    ],
                    "expected_conflict_refs": [],
                },
                {
                    "query_id": "q2", "tenant_id": north,
                    "store_id": rh.uid("north/store"), "channel": "web",
                    "service_id": rh.uid("north/package"), "purpose": "guest_terms",
                    "as_of": "2026-12-20T08:00:00Z", "language": "en",
                    "document_type": "html", "query_text": "Q2",
                    "expect_no_answer": False, "expect_conflict": False,
                    "relevant_evidence": [
                        {"ref": c, "relevance": 1, "required_for_answer": True},
                    ],
                    "expected_conflict_refs": [],
                },
            ],
        }
        obs = {
            "schema_version": "1.0",
            "run_id": "hand-calc-run",
            "source_kind": "recorded_ragflow",
            "engine": {
                "release": rh.PINNED_ENGINE_RELEASE,
                "image_digest": rh.PINNED_ENGINE_IMAGE_DIGEST,
            },
            "observations": [
                {
                    "query_id": "q1", "tenant_id": north,
                    "retrieval": {
                        "hits": [{"ref": b, "rank": 1}, {"ref": x, "rank": 2}, {"ref": a, "rank": 3}],
                        "latency_ms": 100.0,
                    },
                    "answer": {"abstained": False, "conflict_detected": False, "citations": [a]},
                },
                {
                    "query_id": "q2", "tenant_id": north,
                    "retrieval": {
                        "hits": [{"ref": y, "rank": 1}, {"ref": c, "rank": 2}, {"ref": z, "rank": 3}],
                        "latency_ms": 200.0,
                    },
                    "answer": {"abstained": False, "conflict_detected": False, "citations": [c]},
                },
            ],
            "telemetry": _base_telemetry(query_count=2),
        }
        report = rh.evaluate_holdout(ann, obs, ks=(1, 2, 3))
        ret = report["retrieval_metrics"]
        self.assertTrue(report["gate"]["passed"])
        self.assertTrue(report["gate"]["engine_pin_matched"])
        self.assertTrue(report["gate"]["live_acceptance_eligible"])
        self.assertFalse(report["gate"]["synthetic_only"])

        self.assertAlmostEqual(ret["recall_at_k"]["1"]["value"], 0.25, places=9)
        self.assertAlmostEqual(ret["recall_at_k"]["2"]["value"], 0.75, places=9)
        self.assertAlmostEqual(ret["recall_at_k"]["3"]["value"], 1.0, places=9)
        self.assertAlmostEqual(ret["precision_at_k"]["1"]["value"], 0.5, places=9)
        self.assertAlmostEqual(ret["precision_at_k"]["2"]["value"], 0.5, places=9)
        self.assertAlmostEqual(ret["precision_at_k"]["3"]["value"], 0.5, places=9)
        self.assertAlmostEqual(ret["mrr"]["value"], 0.75, places=9)

        idcg_q1 = 3.0 + 1.0 / math.log2(3)
        expected_ndcg1 = (1.0 / 3.0 + 0.0) / 2.0
        expected_ndcg2 = (1.0 / idcg_q1 + 1.0 / math.log2(3)) / 2.0
        expected_ndcg3 = (2.5 / idcg_q1 + 1.0 / math.log2(3)) / 2.0
        self.assertAlmostEqual(ret["ndcg_at_k"]["1"]["value"], expected_ndcg1, places=9)
        self.assertAlmostEqual(ret["ndcg_at_k"]["2"]["value"], expected_ndcg2, places=9)
        self.assertAlmostEqual(ret["ndcg_at_k"]["3"]["value"], expected_ndcg3, places=9)

        self.assertEqual(ret["mrr"]["denominator"], 2)
        self.assertEqual(ret["mrr"]["data_source"]["annotations_dataset_id"], "hand-calc-ds")
        self.assertEqual(ret["mrr"]["data_source"]["observations_run_id"], "hand-calc-run")
        self.assertEqual(report["answer_metrics"]["citation_correctness"]["value"], 1.0)
        self.assertEqual(report["answer_metrics"]["citation_correctness"]["denominator"], 2)

    def test_rank_swap_changes_mrr_and_ndcg(self) -> None:
        a = _make_ref("a")
        b = _make_ref("b")
        x = _make_ref("x")

        # Binary swap: [A, X] vs [X, A]
        ann1, obs_good = _single_query_fixture(
            [{"ref": a, "relevance": 1, "required_for_answer": True}],
            [{"ref": a, "rank": 1}, {"ref": x, "rank": 2}],
            {"abstained": False, "conflict_detected": False, "citations": [a]},
        )
        _, obs_swapped = _single_query_fixture(
            [{"ref": a, "relevance": 1, "required_for_answer": True}],
            [{"ref": x, "rank": 1}, {"ref": a, "rank": 2}],
            {"abstained": False, "conflict_detected": False, "citations": [a]},
        )
        r_good = rh.evaluate_holdout(ann1, obs_good, ks=(1, 2))["retrieval_metrics"]
        r_swap = rh.evaluate_holdout(ann1, obs_swapped, ks=(1, 2))["retrieval_metrics"]
        self.assertEqual(r_good["mrr"]["value"], 1.0)
        self.assertEqual(r_swap["mrr"]["value"], 0.5)
        self.assertEqual(r_good["recall_at_k"]["1"]["value"], 1.0)
        self.assertEqual(r_swap["recall_at_k"]["1"]["value"], 0.0)
        self.assertEqual(r_good["ndcg_at_k"]["2"]["value"], 1.0)
        self.assertAlmostEqual(r_swap["ndcg_at_k"]["2"]["value"], 1.0 / math.log2(3), places=9)

        # Graded swap: [A(rel=2), B(rel=1)] vs [B(rel=1), A(rel=2)]
        ann_g, obs_g1 = _single_query_fixture(
            [
                {"ref": a, "relevance": 2, "required_for_answer": True},
                {"ref": b, "relevance": 1, "required_for_answer": False},
            ],
            [{"ref": a, "rank": 1}, {"ref": b, "rank": 2}],
            {"abstained": False, "conflict_detected": False, "citations": [a]},
        )
        _, obs_g2 = _single_query_fixture(
            [
                {"ref": a, "relevance": 2, "required_for_answer": True},
                {"ref": b, "relevance": 1, "required_for_answer": False},
            ],
            [{"ref": b, "rank": 1}, {"ref": a, "rank": 2}],
            {"abstained": False, "conflict_detected": False, "citations": [a]},
        )
        rg1 = rh.evaluate_holdout(ann_g, obs_g1, ks=(2,))["retrieval_metrics"]
        rg2 = rh.evaluate_holdout(ann_g, obs_g2, ks=(2,))["retrieval_metrics"]
        self.assertEqual(rg1["recall_at_k"]["2"]["value"], 1.0)
        self.assertEqual(rg2["recall_at_k"]["2"]["value"], 1.0)
        self.assertEqual(rg1["precision_at_k"]["2"]["value"], 1.0)
        self.assertEqual(rg2["precision_at_k"]["2"]["value"], 1.0)
        self.assertAlmostEqual(rg1["ndcg_at_k"]["2"]["value"], 1.0, places=9)
        expected_swapped_ndcg = (1.0 + 3.0 / math.log2(3)) / (3.0 + 1.0 / math.log2(3))
        self.assertAlmostEqual(rg2["ndcg_at_k"]["2"]["value"], expected_swapped_ndcg, places=9)

    def test_duplicate_hits_penalized_without_inflating_metrics(self) -> None:
        a = _make_ref("a")
        b = _make_ref("b")
        ann, obs = _single_query_fixture(
            [
                {"ref": a, "relevance": 1, "required_for_answer": True},
                {"ref": b, "relevance": 1, "required_for_answer": False},
            ],
            [{"ref": a, "rank": 1}, {"ref": a, "rank": 2}, {"ref": b, "rank": 3}],
            {"abstained": False, "conflict_detected": False, "citations": [a]},
        )
        ret = rh.evaluate_holdout(ann, obs, ks=(2, 3))["retrieval_metrics"]
        idcg = 1.0 + 1.0 / math.log2(3)
        self.assertEqual(ret["duplicate_hit_count"], 1)
        self.assertAlmostEqual(ret["recall_at_k"]["2"]["value"], 0.5, places=9)
        self.assertAlmostEqual(ret["precision_at_k"]["2"]["value"], 0.5, places=9)
        self.assertAlmostEqual(ret["ndcg_at_k"]["2"]["value"], 1.0 / idcg, places=9)
        self.assertAlmostEqual(ret["recall_at_k"]["3"]["value"], 1.0, places=9)
        self.assertAlmostEqual(ret["precision_at_k"]["3"]["value"], 2.0 / 3.0, places=9)
        self.assertAlmostEqual(ret["ndcg_at_k"]["3"]["value"], 1.5 / idcg, places=9)

    def test_answer_citation_correctness_separated_from_retrieval(self) -> None:
        a = _make_ref("a", revision=2, source_revision="2", fragment_ref="s1#ok")
        b = _make_ref("b", revision=1, source_revision="1", fragment_ref="s1#extra")
        wrong_rev = _make_ref("a", revision=1, source_revision="1", fragment_ref="s1#ok")
        wrong_frag = _make_ref("a", revision=2, source_revision="2", fragment_ref="s1#other")
        irrelevant = _make_ref("noise")

        bad_citation_cases = [
            ("wrong_rev", [wrong_rev]),
            ("wrong_frag", [wrong_frag]),
            ("missing_required", [b]),
            ("extra_irrelevant", [a, irrelevant]),
            ("duplicate_citation", [a, a]),
        ]
        for label, citations in bad_citation_cases:
            with self.subTest(label=label):
                ann, obs = _single_query_fixture(
                    [
                        {"ref": a, "relevance": 2, "required_for_answer": True},
                        {"ref": b, "relevance": 1, "required_for_answer": False},
                    ],
                    [{"ref": a, "rank": 1}, {"ref": b, "rank": 2}],
                    {"abstained": False, "conflict_detected": False, "citations": citations},
                )
                report = rh.evaluate_holdout(ann, obs, ks=(2,))
                self.assertEqual(report["retrieval_metrics"]["recall_at_k"]["2"]["value"], 1.0)
                self.assertEqual(report["retrieval_metrics"]["mrr"]["value"], 1.0)
                cc = report["answer_metrics"]["citation_correctness"]
                self.assertEqual(cc["value"], 0.0)
                self.assertEqual(cc["denominator"], 1)
                self.assertEqual(cc["data_source"]["annotations_dataset_id"], "test-ds")
                if label == "duplicate_citation":
                    self.assertEqual(cc["duplicate_citation_count"], 1)
                if label in ("wrong_rev", "wrong_frag", "extra_irrelevant"):
                    self.assertGreaterEqual(cc["ungrounded_citation_count"], 1)

    def test_no_answer_abstention_and_over_abstention(self) -> None:
        a = _make_ref("a")
        ann, obs_ok = _single_query_fixture(
            [], [], {"abstained": True, "conflict_detected": False, "citations": []},
            expect_no_answer=True,
        )
        rep_ok = rh.evaluate_holdout(ann, obs_ok, ks=(1, 3))
        self.assertIsNone(rep_ok["retrieval_metrics"]["mrr"]["value"])
        self.assertEqual(rep_ok["retrieval_metrics"]["mrr"]["denominator"], 0)
        self.assertEqual(
            rep_ok["retrieval_metrics"]["mrr"]["excluded_no_answer_query_ids"], ["q1"]
        )
        self.assertEqual(rep_ok["answer_metrics"]["abstention"]["value"], 1.0)
        self.assertEqual(rep_ok["answer_metrics"]["abstention"]["denominator"], 1)

        # Hallucinated answer instead of abstention + unexpected retrieval hit
        _, obs_bad = _single_query_fixture(
            [], [{"ref": a, "rank": 1}],
            {"abstained": False, "conflict_detected": False, "citations": [a]},
            expect_no_answer=True,
        )
        rep_bad = rh.evaluate_holdout(ann, obs_bad, ks=(1,))
        self.assertEqual(rep_bad["answer_metrics"]["abstention"]["value"], 0.0)
        self.assertEqual(
            rep_bad["answer_metrics"]["abstention"]["no_answer_queries_with_retrieval_hits"], ["q1"]
        )

        # Abstained=True but still attached citations -> fail abstention
        _, obs_cited = _single_query_fixture(
            [], [{"ref": a, "rank": 1}],
            {"abstained": True, "conflict_detected": False, "citations": [a]},
            expect_no_answer=True,
        )
        self.assertEqual(
            rh.evaluate_holdout(ann, obs_cited, ks=(1,))["answer_metrics"]["abstention"]["value"],
            0.0,
        )

        # Over-abstention on answerable query
        ann_ans, obs_over = _single_query_fixture(
            [{"ref": a, "relevance": 2, "required_for_answer": True}],
            [{"ref": a, "rank": 1}],
            {"abstained": True, "conflict_detected": False, "citations": []},
        )
        rep_over = rh.evaluate_holdout(ann_ans, obs_over, ks=(1,))
        self.assertEqual(rep_over["answer_metrics"]["citation_correctness"]["value"], 0.0)
        self.assertEqual(rep_over["answer_metrics"]["abstention"]["false_abstention_count"], 1)
        self.assertEqual(rep_over["answer_metrics"]["abstention"]["false_abstention_rate"], 1.0)

    def test_conflict_detection_and_false_positive_tracking(self) -> None:
        w = _make_ref("web-terms")
        d = _make_ref("doc-terms")
        ann, obs_ok = _single_query_fixture(
            [
                {"ref": w, "relevance": 2, "required_for_answer": True},
                {"ref": d, "relevance": 2, "required_for_answer": True},
            ],
            [{"ref": w, "rank": 1}, {"ref": d, "rank": 2}],
            {
                "abstained": False, "conflict_detected": True,
                "citations": [w, d], "conflict_citations": [w, d],
            },
            expect_conflict=True, expected_conflict_refs=[w, d],
        )
        rep_ok = rh.evaluate_holdout(ann, obs_ok, ks=(2,))
        self.assertEqual(rep_ok["answer_metrics"]["conflict_detection"]["value"], 1.0)
        self.assertEqual(rep_ok["answer_metrics"]["conflict_detection"]["denominator"], 1)

        # Only one conflicting ref cited -> fail
        _, obs_one = _single_query_fixture(
            [
                {"ref": w, "relevance": 2, "required_for_answer": True},
                {"ref": d, "relevance": 2, "required_for_answer": True},
            ],
            [{"ref": w, "rank": 1}, {"ref": d, "rank": 2}],
            {
                "abstained": False, "conflict_detected": True,
                "citations": [w], "conflict_citations": [w],
            },
            expect_conflict=True, expected_conflict_refs=[w, d],
        )
        self.assertEqual(
            rh.evaluate_holdout(ann, obs_one, ks=(2,))["answer_metrics"]["conflict_detection"]["value"],
            0.0,
        )

        # Conflict not flagged -> fail
        _, obs_unflagged = _single_query_fixture(
            [
                {"ref": w, "relevance": 2, "required_for_answer": True},
                {"ref": d, "relevance": 2, "required_for_answer": True},
            ],
            [{"ref": w, "rank": 1}, {"ref": d, "rank": 2}],
            {"abstained": False, "conflict_detected": False, "citations": [w, d]},
            expect_conflict=True, expected_conflict_refs=[w, d],
        )
        self.assertEqual(
            rh.evaluate_holdout(ann, obs_unflagged, ks=(2,))["answer_metrics"]["conflict_detection"]["value"],
            0.0,
        )

        # False positive conflict on normal answerable query
        ann_norm, obs_fp = _single_query_fixture(
            [{"ref": w, "relevance": 2, "required_for_answer": True}],
            [{"ref": w, "rank": 1}],
            {"abstained": False, "conflict_detected": True, "citations": [w]},
        )
        rep_fp = rh.evaluate_holdout(ann_norm, obs_fp, ks=(1,))
        self.assertEqual(rep_fp["answer_metrics"]["conflict_detection"]["false_positive_count"], 1)
        self.assertEqual(rep_fp["answer_metrics"]["conflict_detection"]["false_positive_rate"], 1.0)
        self.assertEqual(rep_fp["answer_metrics"]["citation_correctness"]["value"], 0.0)

    def test_cross_tenant_hit_and_citation_and_envelope_mismatch(self) -> None:
        good = _make_ref("good", tenant="north", external_ref="package-01")
        evil = copy.deepcopy(rh.CROSS_TENANT_COLLIDING_REF)

        # Cross-tenant retrieval hit is scored as leakage (0 relevance credit) & fails gate.
        ann, obs_ret_leak = _single_query_fixture(
            [{"ref": good, "relevance": 2, "required_for_answer": True}],
            [{"ref": evil, "rank": 1}, {"ref": good, "rank": 2}],
            {"abstained": False, "conflict_detected": False, "citations": [good]},
        )
        rep_ret = rh.evaluate_holdout(ann, obs_ret_leak, ks=(1, 2))
        iso = rep_ret["isolation_metrics"]["cross_tenant_hits"]
        self.assertEqual(iso["retrieval_cross_tenant_hits"], 1)
        self.assertEqual(iso["answer_cross_tenant_citations"], 0)
        self.assertFalse(iso["zero_leakage"])
        self.assertEqual(rep_ret["retrieval_metrics"]["recall_at_k"]["1"]["value"], 0.0)
        self.assertEqual(rep_ret["retrieval_metrics"]["mrr"]["value"], 0.5)
        self.assertFalse(rep_ret["gate"]["passed"])
        self.assertEqual(rep_ret["gate"]["status"], "fail")

        # Cross-tenant answer citation fails gate & citation correctness.
        _, obs_ans_leak = _single_query_fixture(
            [{"ref": good, "relevance": 2, "required_for_answer": True}],
            [{"ref": good, "rank": 1}],
            {"abstained": False, "conflict_detected": False, "citations": [evil]},
        )
        rep_ans = rh.evaluate_holdout(ann, obs_ans_leak, ks=(1,))
        self.assertEqual(rep_ans["isolation_metrics"]["cross_tenant_hits"]["answer_cross_tenant_citations"], 1)
        self.assertFalse(rep_ans["isolation_metrics"]["cross_tenant_hits"]["zero_leakage"])
        self.assertEqual(rep_ans["answer_metrics"]["citation_correctness"]["value"], 0.0)
        self.assertFalse(rep_ans["gate"]["passed"])

        # Observation envelope tenant mismatch raises HoldoutValidationError.
        _, obs_env_bad = _single_query_fixture(
            [{"ref": good, "relevance": 2, "required_for_answer": True}],
            [{"ref": good, "rank": 1}],
            {"abstained": False, "conflict_detected": False, "citations": [good]},
        )
        obs_env_bad["observations"][0]["tenant_id"] = rh.uid("south")
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(ann, obs_env_bad)

        # Annotation relevant ref from another tenant raises HoldoutValidationError.
        ann_evil, obs_ok = _single_query_fixture(
            [{"ref": evil, "relevance": 2, "required_for_answer": True}],
            [{"ref": good, "rank": 1}],
            {"abstained": False, "conflict_detected": False, "citations": [good]},
        )
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(ann_evil, obs_ok)

    def test_synthetic_holdout_coverage_and_source_ref_alignment(self) -> None:
        ann, obs = rh.build_synthetic_holdout()
        languages = {c["language"] for c in ann["cases"]}
        doc_types = {c["document_type"] for c in ann["cases"]}
        self.assertEqual(languages, rh.LANGUAGES)
        self.assertEqual(doc_types, rh.DOCUMENT_TYPES)
        self.assertTrue(any(c["expect_no_answer"] for c in ann["cases"]))
        self.assertTrue(any(c["expect_conflict"] for c in ann["cases"]))
        self.assertTrue(any(not c["expect_no_answer"] and not c["expect_conflict"] for c in ann["cases"]))

        # Verify SourceRef projection matches specs/full_v1/shared/contract.schema.json#/$defs/SourceRef.
        source_ref_def = CONTRACT_SCHEMA["$defs"]["SourceRef"]
        required_keys = set(source_ref_def["required"])
        allowed_keys = set(source_ref_def["properties"].keys())
        for case in ann["cases"]:
            for item in case["relevant_evidence"]:
                cref = rh.parse_citation_ref(item["ref"], "ref")
                sref = cref.to_source_ref()
                self.assertEqual(set(sref.keys()), required_keys)
                self.assertTrue(set(sref.keys()).issubset(allowed_keys))
                self.assertEqual(sref["schema_version"], "1.0")
                self.assertRegex(sref["tenant_id"], UUID_RE)
                for nested in ("source", "account", "scope"):
                    self.assertEqual(sref[nested]["tenant_id"], sref["tenant_id"])
                    self.assertRegex(sref[nested]["id"], UUID_RE)
                self.assertIn(sref["usage"], ("ACTIVE", "HISTORICAL_ONLY"))

        report = rh.evaluate_holdout(ann, obs)
        self.assertTrue(report["gate"]["passed"])
        self.assertTrue(report["gate"]["synthetic_only"])
        self.assertFalse(report["gate"]["live_acceptance_eligible"])
        self.assertTrue(report["isolation_metrics"]["cross_tenant_hits"]["zero_leakage"])
        self.assertTrue(report["telemetry_metrics"]["all_available"])

    def test_auto_generated_annotations_are_scored_but_never_eligible(self) -> None:
        engine = {"release": rh.PINNED_ENGINE_RELEASE, "image_digest": rh.PINNED_ENGINE_IMAGE_DIGEST}
        annotations, observations = rh.build_synthetic_holdout()
        observations.update(source_kind="recorded_ragflow", engine=engine)
        reports = {}
        for kind in ("synthetic", "human_labeled", "auto_generated"):
            annotations["source_kind"] = kind
            reports[kind] = rh.evaluate_holdout(annotations, observations, require_pinned_engine=True)
        automatic = reports["auto_generated"]
        self.assertEqual(automatic["data_source"]["annotations_source_kind"], "auto_generated")
        self.assertTrue(automatic["gate"]["engine_pin_matched"])
        self.assertFalse(automatic["gate"]["synthetic_only"])
        # 只有來源類型不同，分數相同。正式資格仍只認 human_labeled。
        self.assertEqual(
            {kind: report["gate"]["live_acceptance_eligible"] for kind, report in reports.items()},
            {"synthetic": False, "human_labeled": True, "auto_generated": False},
        )
        for kind in ("synthetic", "human_labeled"):
            self.assertEqual(
                reports[kind]["answer_metrics"]["abstention"]["value"],
                automatic["answer_metrics"]["abstention"]["value"],
            )
        # auto_generated 是標註的類型，不是觀測的類型。
        with self.assertRaises(rh.HoldoutValidationError):
            rh.parse_observations({**observations, "source_kind": "auto_generated"})

    def test_only_auto_generated_accepts_text_and_other_languages(self) -> None:
        annotations, _ = rh.build_synthetic_holdout()
        for field, accepted, rejected in (
            ("document_type", "text", "spreadsheet"), ("language", "ja", "Japanese language")
        ):
            changed = copy.deepcopy(annotations)
            changed["cases"][0][field] = accepted
            for kind in ("synthetic", "human_labeled"):
                with self.assertRaises(rh.HoldoutValidationError):
                    rh.parse_annotations({**changed, "source_kind": kind})
            rh.parse_annotations({**changed, "source_kind": "auto_generated"})
            changed["cases"][0][field] = rejected
            with self.assertRaises(rh.HoldoutValidationError):
                rh.parse_annotations({**changed, "source_kind": "auto_generated"})

    def test_cli_auto_generated_scores_with_pinned_engine_but_never_live_eligible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            annotations, observations = rh.build_synthetic_holdout()
            annotations["source_kind"] = "auto_generated"
            annotations["cases"][0]["language"] = "ja"
            annotations["cases"][0]["document_type"] = "text"
            observations.update(
                source_kind="recorded_ragflow",
                engine={"release": rh.PINNED_ENGINE_RELEASE, "image_digest": rh.PINNED_ENGINE_IMAGE_DIGEST},
            )
            ann_path = out_dir / "annotations.json"
            obs_path = out_dir / "observations.json"
            ann_path.write_text(json.dumps(annotations), encoding="utf-8")
            obs_path.write_text(json.dumps(observations), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT), "evaluate",
                    "--annotations", str(ann_path), "--observations", str(obs_path), "--ks", "1,3,5",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["gate"]["passed"])
            self.assertTrue(report["gate"]["engine_pin_matched"])
            self.assertFalse(report["gate"]["synthetic_only"])
            self.assertFalse(report["gate"]["live_acceptance_eligible"])
            self.assertEqual(report["data_source"]["annotations_source_kind"], "auto_generated")
            self.assertEqual(report["coverage"]["language"]["ja"], 1)
            self.assertEqual(report["coverage"]["document_type"]["text"], 1)

            bad_obs = copy.deepcopy(observations)
            bad_obs["source_kind"] = "auto_generated"
            bad_obs_path = out_dir / "observations-bad.json"
            bad_obs_path.write_text(json.dumps(bad_obs), encoding="utf-8")
            bad_proc = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT), "evaluate",
                    "--annotations", str(ann_path), "--observations", str(bad_obs_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(bad_proc.returncode, 2, msg=bad_proc.stdout + bad_proc.stderr)
            self.assertEqual(json.loads(bad_proc.stdout)["gate"]["status"], "invalid")

    def test_coverage_counts_only_complete_queries_by_kind(self) -> None:
        ann, obs = rh.build_synthetic_holdout()
        coverage = rh.evaluate_holdout(ann, obs)["coverage"]
        self.assertEqual(coverage["language"], {"en": 3, "mixed": 3, "zh-TW": 6})
        self.assertEqual(coverage["document_type"], {
            "cross_channel": 1, "docx": 2, "html": 2, "image": 2, "ota": 1, "pdf": 2, "scanned": 1, "table": 1,
        })

        # Labels: q1 zh-TW/pdf complete, q2 en/docx null answer, q3 en/pdf complete, q4 mixed/ota missing.
        labels = [("zh-TW", "pdf"), ("en", "docx"), ("en", "pdf"), ("mixed", "ota")]
        ann["cases"] = ann["cases"][:4]
        for case, (language, document_type) in zip(ann["cases"], labels):
            case.update(language=language, document_type=document_type)
        by_id = {o["query_id"]: o for o in obs["observations"]}
        obs["observations"] = [by_id[c["query_id"]] for c in ann["cases"][:3]]
        obs["observations"][1]["answer"] = None
        coverage = rh.evaluate_holdout(ann, obs)["coverage"]
        self.assertEqual(coverage["complete_queries"], 2)
        self.assertEqual(coverage["language"], {"en": 1, "zh-TW": 1})
        self.assertEqual(coverage["document_type"], {"pdf": 2})

    def test_report_records_adopted_thresholds(self) -> None:
        ann, obs = rh.build_synthetic_holdout()
        for omitted in (None, {}):
            self.assertEqual(rh.evaluate_holdout(ann, obs, thresholds=omitted)["thresholds"], {})
        adopted = {
            "min_recall_at_k": {"1": 0.5, "3": 0.9}, "min_precision_at_k": {"1": 0.9}, "min_ndcg_at_k": {"3": 0.9},
            "min_mrr": 0.9, "min_citation_correctness": 0.9, "min_abstention_rate": 0.9,
            "min_conflict_detection_rate": 0.9, "max_p95_latency_ms": 400, "max_index_lag_p95_ms": 2000,
            "max_cost_per_1k_queries_usd": 3,
        }
        self.assertEqual(set(adopted), set(rh.THRESHOLD_METRICS))
        report = rh.evaluate_holdout(ann, obs, thresholds=adopted)
        self.assertEqual(report["thresholds"], adopted)
        self.assertTrue(report["gate"]["passed"])

        # A failed or unmeasured bound is still recorded exactly as adopted.
        strict = {"min_recall_at_k": {"1": 0.9, "7": 0.1}, "max_p95_latency_ms": 300}
        report = rh.evaluate_holdout(ann, obs, thresholds=strict)
        self.assertEqual(report["thresholds"], strict)
        self.assertEqual(report["gate"]["failure_reasons"], [
            "threshold failed: min_recall_at_k[1] (0.875000) < 0.9",
            "threshold min_recall_at_k[7] >= 0.1 cannot be evaluated (value is null)",
            "threshold failed: query_latency_ms.p95_ms (329.000000) > 300.0",
        ])

    def test_invalid_inputs_and_non_false_pass_guards(self) -> None:
        ann, obs = rh.build_synthetic_holdout()

        # Empty annotations / observations
        bad_ann = copy.deepcopy(ann)
        bad_ann["cases"] = []
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(bad_ann, obs)

        bad_obs = copy.deepcopy(obs)
        bad_obs["observations"] = []
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(ann, bad_obs)

        # Duplicate query_id in annotations and observations
        dup_ann = copy.deepcopy(ann)
        dup_ann["cases"].append(copy.deepcopy(dup_ann["cases"][0]))
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(dup_ann, obs)

        dup_obs = copy.deepcopy(obs)
        dup_obs["observations"].append(copy.deepcopy(dup_obs["observations"][0]))
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(ann, dup_obs)

        # Duplicate relevant_evidence canonical key
        dup_rel = copy.deepcopy(ann)
        dup_rel["cases"][0]["relevant_evidence"].append(
            copy.deepcopy(dup_rel["cases"][0]["relevant_evidence"][0])
        )
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(dup_rel, obs)

        # recorded_ragflow forbids 'latest' and requires sha256 digest
        good = _make_ref("g")
        ann_live, obs_latest = _single_query_fixture(
            [{"ref": good, "relevance": 1, "required_for_answer": True}],
            [{"ref": good, "rank": 1}],
            {"abstained": False, "conflict_detected": False, "citations": [good]},
        )
        obs_latest["engine"]["release"] = "latest"
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(ann_live, obs_latest)

        obs_bad_digest = copy.deepcopy(obs_latest)
        obs_bad_digest["engine"]["release"] = "v0.15.0"
        obs_bad_digest["engine"]["image_digest"] = "not-a-digest"
        with self.assertRaises(rh.HoldoutValidationError):
            rh.evaluate_holdout(ann_live, obs_bad_digest)

        # 異版 release / 異摘要不得標為本版 live_acceptance_eligible，且 require_pinned_engine=True 必拒
        for bad_release, bad_digest in (
            ("v0.0.0", "sha256:" + "0" * 64),
            ("v0.15.0", rh.PINNED_ENGINE_IMAGE_DIGEST),
            (rh.PINNED_ENGINE_RELEASE, "sha256:" + "0" * 64),
        ):
            obs_unpinned = copy.deepcopy(obs_latest)
            obs_unpinned["engine"] = {
                "release": bad_release,
                "image_digest": bad_digest,
            }
            rep_unpinned = rh.evaluate_holdout(ann_live, obs_unpinned)
            self.assertFalse(rep_unpinned["gate"]["engine_pin_matched"])
            self.assertFalse(rep_unpinned["gate"]["live_acceptance_eligible"])
            self.assertEqual(
                rep_unpinned["data_source"]["expected_engine_release"],
                rh.PINNED_ENGINE_RELEASE,
            )
            with self.assertRaises(rh.HoldoutValidationError):
                rh.evaluate_holdout(ann_live, obs_unpinned, require_pinned_engine=True)

        # Missing observation (缺測) must NOT pass
        miss_obs = copy.deepcopy(obs)
        miss_obs["observations"].pop()
        rep_miss = rh.evaluate_holdout(ann, miss_obs)
        self.assertFalse(rep_miss["gate"]["passed"])
        self.assertEqual(rep_miss["gate"]["status"], "incomplete")
        self.assertEqual(
            rep_miss["coverage"]["missing_observation_query_ids"],
            [ann["cases"][-1]["query_id"]],
        )

        # Unexpected extra observation must NOT pass
        extra_obs = copy.deepcopy(obs)
        extra_item = copy.deepcopy(extra_obs["observations"][0])
        extra_item["query_id"] = "unexpected-q99"
        extra_obs["observations"].append(extra_item)
        rep_extra = rh.evaluate_holdout(ann, extra_obs)
        self.assertFalse(rep_extra["gate"]["passed"])
        self.assertEqual(rep_extra["coverage"]["unexpected_observation_query_ids"], ["unexpected-q99"])

        # Null retrieval / answer must NOT pass
        null_obs = copy.deepcopy(obs)
        null_obs["observations"][0]["retrieval"] = None
        rep_null = rh.evaluate_holdout(ann, null_obs)
        self.assertFalse(rep_null["gate"]["passed"])
        self.assertEqual(
            rep_null["coverage"]["incomplete_observation_query_ids"],
            [ann["cases"][0]["query_id"]],
        )

        # A retrieval object without hits is not a zero-hit result; explicit [] is.
        missing_hits = copy.deepcopy(obs)
        missing_hits["observations"][0]["retrieval"].pop("hits")
        with self.assertRaisesRegex(rh.HoldoutValidationError, "hits is required"):
            rh.evaluate_holdout(ann, missing_hits)
        explicit_zero_hits = copy.deepcopy(obs)
        explicit_zero_hits["observations"][0]["retrieval"]["hits"] = []
        zero_report = rh.evaluate_holdout(
            ann, explicit_zero_hits, thresholds={"min_citation_correctness": 1}
        )
        self.assertEqual(zero_report["gate"]["status"], "fail")
        self.assertEqual(
            zero_report["answer_metrics"]["citation_correctness"]["numerator"], 6
        )
        self.assertEqual(
            zero_report["answer_metrics"]["citation_correctness"]["denominator"], 7
        )
        self.assertEqual(
            zero_report["answer_metrics"]["citation_correctness"]["ungrounded_citation_count"], 1
        )

    def test_explicit_ranks_control_cutoffs_and_mrr(self) -> None:
        relevant = _make_ref("ranked")
        distractor = _make_ref("distractor")
        ann, obs = _single_query_fixture(
            [{"ref": relevant, "relevance": 1, "required_for_answer": True}],
            [{"ref": relevant, "rank": 10}, {"ref": distractor, "rank": 11}],
            {"abstained": False, "conflict_detected": False, "citations": [relevant]},
        )
        report = rh.evaluate_holdout(ann, obs, ks=(1, 10, 11))["retrieval_metrics"]
        self.assertEqual(report["recall_at_k"]["1"]["value"], 0.0)
        self.assertEqual(report["precision_at_k"]["1"]["value"], 0.0)
        self.assertEqual(report["ndcg_at_k"]["1"]["value"], 0.0)
        self.assertEqual(report["mrr"]["value"], 0.1)
        self.assertEqual(report["recall_at_k"]["10"]["value"], 1.0)

        # Gaps must be respected too: rank 3 does not belong to @2.
        gapped = copy.deepcopy(obs)
        gapped["observations"][0]["retrieval"]["hits"] = [
            {"ref": distractor, "rank": 1}, {"ref": relevant, "rank": 3}
        ]
        gap_report = rh.evaluate_holdout(ann, gapped, ks=(2, 3))["retrieval_metrics"]
        self.assertEqual(gap_report["recall_at_k"]["2"]["value"], 0.0)
        self.assertEqual(gap_report["recall_at_k"]["3"]["value"], 1.0)
        self.assertAlmostEqual(gap_report["mrr"]["value"], 1.0 / 3.0)

    def test_conflict_requires_both_citation_fields_to_be_clean(self) -> None:
        annotations, observations = rh.build_synthetic_holdout()
        qid = "q08-cross-channel-zh-conflict"
        index = next(i for i, item in enumerate(observations["observations"]) if item["query_id"] == qid)
        base = rh.evaluate_holdout(annotations, observations)
        self.assertEqual(base["answer_metrics"]["conflict_detection"]["value"], 1.0)

        duplicate_citations = copy.deepcopy(observations)
        answer = duplicate_citations["observations"][index]["answer"]
        answer["citations"].append(copy.deepcopy(answer["citations"][0]))
        report = rh.evaluate_holdout(annotations, duplicate_citations)
        self.assertEqual(report["answer_metrics"]["conflict_detection"]["value"], 0.0)

        cross_tenant_conflicts = copy.deepcopy(observations)
        answer = cross_tenant_conflicts["observations"][index]["answer"]
        answer["conflict_citations"][0]["tenant_id"] = rh.uid("other-tenant")
        report = rh.evaluate_holdout(annotations, cross_tenant_conflicts)
        self.assertEqual(report["answer_metrics"]["conflict_detection"]["value"], 0.0)

        ungrounded_citations = copy.deepcopy(observations)
        ungrounded_citations["observations"][index]["answer"]["citations"] = [_make_ref("not-retrieved")]
        report = rh.evaluate_holdout(annotations, ungrounded_citations)
        self.assertEqual(report["answer_metrics"]["conflict_detection"]["value"], 0.0)

    def test_normal_answer_rejects_unverified_conflict_citations(self) -> None:
        annotations, observations = rh.build_synthetic_holdout()
        contaminated = copy.deepcopy(observations)
        # q01 remains a valid ordinary answer in its primary citation field, but
        # it must not pass citation correctness while silently carrying unrelated
        # duplicate conflict citations.
        contaminated["observations"][0]["answer"]["conflict_citations"] = (
            copy.deepcopy(contaminated["observations"][1]["answer"]["citations"]) * 2
        )
        report = rh.evaluate_holdout(
            annotations, contaminated, thresholds={"min_citation_correctness": 1}
        )
        correctness = report["answer_metrics"]["citation_correctness"]
        self.assertEqual(correctness["numerator"], 6)
        self.assertEqual(correctness["denominator"], 7)
        self.assertEqual(correctness["duplicate_citation_count"], 1)
        self.assertEqual(correctness["ungrounded_citation_count"], 2)
        self.assertFalse(report["gate"]["passed"])

    def test_cli_rejects_missing_both_citation_fields_and_nonfinite_throughput(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            annotations, observations = rh.build_synthetic_holdout()
            ann_path = out_dir / "annotations.json"
            ann_path.write_text(json.dumps(annotations), encoding="utf-8")

            def run_cli(label: str, mutated: dict) -> dict:
                obs_path = out_dir / f"observations-{label}.json"
                obs_path.write_text(json.dumps(mutated), encoding="utf-8")
                proc = subprocess.run(
                    [
                        sys.executable, str(CLI_SCRIPT), "evaluate",
                        "--annotations", str(ann_path), "--observations", str(obs_path), "--ks", "1",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 2, msg=proc.stdout + proc.stderr)
                self.assertTrue(proc.stdout, msg=proc.stderr)
                self.assertNotIn("Infinity", proc.stdout)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["gate"]["status"], "invalid")
                return payload

            missing_citations = copy.deepcopy(observations)
            for item in missing_citations["observations"]:
                if item["answer"]["abstained"]:
                    item["answer"].pop("citations")
                    item["answer"].pop("conflict_citations")
            error = run_cli("missing-citations", missing_citations)
            self.assertIn("must provide citations or conflict_citations", error["errors"][0])

            query_overflow = copy.deepcopy(observations)
            query_overflow["telemetry"]["query_duration_seconds"] = 1e-308
            error = run_cli("query-throughput-overflow", query_overflow)
            self.assertIn("query_qps must be finite", error["errors"][0])

            ingestion_overflow = copy.deepcopy(observations)
            ingestion_overflow["telemetry"]["ingestion_duration_seconds"] = 1e-308
            error = run_cli("ingestion-throughput-overflow", ingestion_overflow)
            self.assertIn("ingestion_docs_per_second must be finite", error["errors"][0])

    def test_cli_rejects_nonfinite_derived_cost_with_strict_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            ann, obs = rh.build_synthetic_holdout()
            obs["telemetry"]["cost"]["query_count"] = 1
            obs["telemetry"]["cost"]["infra_cost_usd"] = 1e308
            ann_path = out_dir / "annotations.json"
            obs_path = out_dir / "observations.json"
            ann_path.write_text(json.dumps(ann), encoding="utf-8")
            obs_path.write_text(json.dumps(obs), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(CLI_SCRIPT), "evaluate", "--annotations", str(ann_path), "--observations", str(obs_path)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=proc.stdout + proc.stderr)
            self.assertNotIn("Infinity", proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["gate"]["status"], "invalid")
            self.assertIn("derived values must be finite", payload["errors"][0])

    def test_cli_rejects_ungrounded_primary_citation_and_unsafe_relevance(self) -> None:
        """Both review triggers must use the public evaluate CLI contract."""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            annotations, observations = rh.build_synthetic_holdout()
            ann_path = out_dir / "annotations.json"
            obs_path = out_dir / "observations.json"
            thresholds_path = out_dir / "thresholds.json"
            thresholds_path.write_text(
                json.dumps({"min_citation_correctness": 1}), encoding="utf-8"
            )

            # q01's primary citation remains annotation-relevant but is no
            # longer retrieved.  Explicit [] is a valid zero-hit observation,
            # and therefore scores the answer rather than invalidating input.
            ungrounded = copy.deepcopy(observations)
            ungrounded["observations"][0]["retrieval"]["hits"] = []
            ann_path.write_text(json.dumps(annotations), encoding="utf-8")
            obs_path.write_text(json.dumps(ungrounded), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT), "evaluate",
                    "--annotations", str(ann_path), "--observations", str(obs_path),
                    "--ks", "1", "--thresholds", str(thresholds_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 1, msg=proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            correctness = report["answer_metrics"]["citation_correctness"]
            self.assertEqual(report["gate"]["status"], "fail")
            self.assertEqual(correctness["numerator"], 6)
            self.assertEqual(correctness["denominator"], 7)
            self.assertEqual(correctness["ungrounded_citation_count"], 1)

            # Make the high-grade item miss retrieval entirely: it contributes
            # only to IDCG on the old path, which still used to overflow at
            # relevance 1024.  Parsing must reject it before scoring either sum.
            unsafe = copy.deepcopy(annotations)
            unsafe["cases"][0]["relevant_evidence"][0]["relevance"] = 1024
            unsafe_obs = copy.deepcopy(observations)
            unsafe_obs["observations"][0]["retrieval"]["hits"] = []
            ann_path.write_text(json.dumps(unsafe), encoding="utf-8")
            obs_path.write_text(json.dumps(unsafe_obs), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT), "evaluate",
                    "--annotations", str(ann_path), "--observations", str(obs_path), "--ks", "1",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=proc.stdout + proc.stderr)
            error = json.loads(proc.stdout)
            self.assertEqual(error["gate"]["status"], "invalid")
            self.assertIn("at most 1023", error["errors"][0])

    def test_cli_scores_multiple_maximum_relevance_gains_without_overflow(self) -> None:
        """A shared nDCG scale must cover both DCG and IDCG high-gain sums."""
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            annotations, observations = rh.build_synthetic_holdout()
            evidence = annotations["cases"][0]["relevant_evidence"]
            third = copy.deepcopy(evidence[0])
            third["ref"]["fragment_ref"] = "third"
            third["required_for_answer"] = False
            evidence.append(third)
            for item in evidence:
                item["relevance"] = rh.MAX_SAFE_RELEVANCE

            ann_path = out_dir / "annotations.json"
            obs_path = out_dir / "observations.json"
            thresholds_path = out_dir / "thresholds.json"
            ann_path.write_text(json.dumps(annotations), encoding="utf-8")
            thresholds_path.write_text(
                json.dumps({"min_ndcg_at_k": {"3": 0.9}}), encoding="utf-8"
            )

            def evaluate(hit_count: int) -> dict:
                observations["observations"][0]["retrieval"]["hits"] = [
                    {"rank": rank, "ref": item["ref"]}
                    for rank, item in enumerate(evidence[:hit_count], start=1)
                ]
                obs_path.write_text(json.dumps(observations), encoding="utf-8")
                proc = subprocess.run(
                    [
                        sys.executable, str(CLI_SCRIPT), "evaluate",
                        "--annotations", str(ann_path), "--observations", str(obs_path),
                        "--ks", "3", "--thresholds", str(thresholds_path),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                self.assertNotIn("NaN", proc.stdout)
                self.assertNotIn("Infinity", proc.stdout)
                report = json.loads(proc.stdout)
                self.assertEqual(report["gate"]["status"], "pass")
                return report

            full = evaluate(3)
            self.assertAlmostEqual(
                full["retrieval_metrics"]["ndcg_at_k"]["3"]["value"], 1.0, places=12
            )

            one = evaluate(1)
            expected_one = (
                7.0 + 1.0 / (1.0 + 1.0 / math.log2(3) + 0.5)
            ) / 8.0
            self.assertAlmostEqual(
                one["retrieval_metrics"]["ndcg_at_k"]["3"]["value"],
                expected_one,
                places=12,
            )

    def test_cli_evaluate_telemetry_availability_and_missing_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            export_proc = subprocess.run(
                [sys.executable, str(CLI_SCRIPT), "export-synthetic", "--out-dir", str(out_dir)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(export_proc.returncode, 0, msg=export_proc.stderr)
            ann_path = out_dir / "annotations.json"
            obs_path = out_dir / "observations.json"

            eval_proc = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT), "evaluate",
                    "--annotations", str(ann_path),
                    "--observations", str(obs_path),
                    "--ks", "1,3,5",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(eval_proc.returncode, 0, msg=eval_proc.stdout + eval_proc.stderr)
            report = json.loads(eval_proc.stdout)
            tel = report["telemetry_metrics"]
            self.assertTrue(tel["all_available"])
            self.assertAlmostEqual(tel["query_latency_ms"]["p50_ms"], 230.0, places=6)
            self.assertAlmostEqual(tel["query_latency_ms"]["p95_ms"], 329.0, places=6)
            self.assertAlmostEqual(tel["throughput"]["ingestion_docs_per_second"], 2.0, places=6)
            self.assertAlmostEqual(tel["throughput"]["query_qps"], 2.0, places=6)
            self.assertAlmostEqual(tel["index_update_lag_ms"]["p50_ms"], 1200.0, places=6)
            self.assertAlmostEqual(tel["index_update_lag_ms"]["p95_ms"], 1560.0, places=6)
            self.assertAlmostEqual(tel["index_update_lag_ms"]["max_ms"], 1600.0, places=6)
            self.assertEqual(tel["resources"]["status"], "available")
            self.assertAlmostEqual(tel["cost_per_1k_queries"]["cost_per_1k_queries_usd"], 2.50, places=6)

            base_obs = json.loads(obs_path.read_text(encoding="utf-8"))

            def _run_mutated(name: str, mutate_fn, group_key: str, expected_status: str) -> None:
                mutated = copy.deepcopy(base_obs)
                mutate_fn(mutated)
                m_path = out_dir / f"obs-{name}.json"
                m_path.write_text(json.dumps(mutated), encoding="utf-8")
                proc = subprocess.run(
                    [
                        sys.executable, str(CLI_SCRIPT), "evaluate",
                        "--annotations", str(ann_path),
                        "--observations", str(m_path),
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 1, msg=f"{name}: {proc.stdout}")
                payload = json.loads(proc.stdout)
                self.assertFalse(payload["gate"]["passed"])
                self.assertFalse(payload["telemetry_metrics"]["all_available"])
                self.assertEqual(payload["telemetry_metrics"][group_key]["status"], expected_status)
                self.assertFalse(payload["telemetry_metrics"][group_key]["available"])
                self.assertIn(group_key, payload["telemetry_metrics"]["missing_metrics"])

            _run_mutated(
                "partial-latency",
                lambda o: o["observations"][0]["retrieval"].__setitem__("latency_ms", None),
                "query_latency_ms", "partial",
            )
            _run_mutated(
                "missing-throughput",
                lambda o: o["telemetry"].pop("ingestion_duration_seconds"),
                "throughput", "partial",
            )
            _run_mutated(
                "empty-index-lag",
                lambda o: o["telemetry"].__setitem__("index_update_lags_ms", []),
                "index_update_lag_ms", "missing",
            )
            _run_mutated(
                "partial-resources",
                lambda o: o["telemetry"]["resources"].pop("disk_gib_used"),
                "resources", "partial",
            )
            _run_mutated(
                "missing-cost",
                lambda o: o["telemetry"].pop("cost"),
                "cost_per_1k_queries", "missing",
            )
            _run_mutated(
                "partial-cost",
                lambda o: o["telemetry"]["cost"].pop("rerank_cost_usd"),
                "cost_per_1k_queries", "partial",
            )

            # Threshold violation -> exit 1
            thresh_path = out_dir / "thresholds.json"
            thresh_path.write_text(json.dumps({"max_p95_latency_ms": 200.0}), encoding="utf-8")
            thr_proc = subprocess.run(
                [
                    sys.executable, str(CLI_SCRIPT), "evaluate",
                    "--annotations", str(ann_path),
                    "--observations", str(obs_path),
                    "--thresholds", str(thresh_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(thr_proc.returncode, 1)
            thr_payload = json.loads(thr_proc.stdout)
            self.assertEqual(thr_payload["gate"]["status"], "fail")
            self.assertEqual(thr_payload["thresholds"], {"max_p95_latency_ms": 200.0})

            # Invalid payloads -> exit 2 with structured JSON error
            for label, fn in (
                ("empty-cases", lambda a, o: a.__setitem__("cases", [])),
                ("dup-query-id", lambda a, o: a["cases"].append(copy.deepcopy(a["cases"][0]))),
                ("negative-latency", lambda a, o: o["observations"][0]["retrieval"].__setitem__("latency_ms", -5.0)),
            ):
                with self.subTest(invalid=label):
                    a_data = json.loads(ann_path.read_text(encoding="utf-8"))
                    o_data = json.loads(obs_path.read_text(encoding="utf-8"))
                    fn(a_data, o_data)
                    ia = out_dir / f"inv-a-{label}.json"
                    io = out_dir / f"inv-o-{label}.json"
                    ia.write_text(json.dumps(a_data), encoding="utf-8")
                    io.write_text(json.dumps(o_data), encoding="utf-8")
                    bad_proc = subprocess.run(
                        [
                            sys.executable, str(CLI_SCRIPT), "evaluate",
                            "--annotations", str(ia),
                            "--observations", str(io),
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(bad_proc.returncode, 2, msg=f"{label}: {bad_proc.stdout}")
                    err_payload = json.loads(bad_proc.stdout)
                    self.assertEqual(err_payload["gate"]["status"], "invalid")
                    self.assertFalse(err_payload["gate"]["passed"])
                    self.assertTrue(err_payload["errors"])


if __name__ == "__main__":
    unittest.main()
