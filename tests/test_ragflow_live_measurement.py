"""RAGFlow 實機量測工具的離線檢查。不啟動容器，也不代表實測結果。"""
from base64 import b64decode, b64encode
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import zipfile
from io import BytesIO

import pytest

from connectors.ragflow import RagflowHttpRequest, SyncHttpRequest, SyncHttpResponse, validate_compose_file_pins
from connectors.ragflow.ingestion import SyncOperationResult
from db.seeds import full_v1 as seed
from scripts import ragflow_holdout as holdout
from scripts import ragflow_live_measurement as live
from services.authorization import canonical_json
from services.source_context import ragflow_sync
from tests.full_v1.source_context.test_ragflow_retrieval import SlowRagflow
from tests.full_v1.source_context.test_ragflow_sync_unit import _FakeDb, _FakeStoreSession, _FakeUniqueViolation

EVIDENCE = live.ROOT / "docs/verification/ragflow-live/run-51428143936"
WORKFLOW = live.ROOT / ".github/workflows/ragflow-isolated-measurement.yml"


@pytest.fixture
def corpus():
    return live.load_json(live.CORPUS_PATH)


@pytest.fixture
def annotations():
    return live.load_json(live.ANNOTATIONS_PATH)


def state(tmp_path):
    result = live.State(tmp_path / "state", tmp_path / "evidence")
    result.create({"RAGFLOW_MEM_LIMIT": "5g"})
    return result


def hit(case, key, rank, revision=1):
    ref = next(item["ref"] for item in case["relevant_evidence"]) if key is None else key
    return {"ref": {**ref, "revision": revision}, "rank": rank}


def observations(annotations, *, retrieval):
    return holdout.build_observations_from_retrieval_outcomes(
        "offline-test", [holdout.build_observation_entry_from_retrieval(
            case["query_id"], case["tenant_id"], retrieval(case)) for case in annotations["cases"]],
        source_kind="recorded_ragflow",
        engine={"release": holdout.PINNED_ENGINE_RELEASE, "image_digest": holdout.PINNED_ENGINE_IMAGE_DIGEST},
    )


def perfect(case):
    return {"hits": [hit(case, item["ref"], rank) for rank, item in enumerate(
        sorted(case["relevant_evidence"], key=lambda item: -item["relevance"]), start=1)], "latency_ms": 10.0}


# --- 語料與標註 ---


def test_committed_annotations_match_corpus_and_scorer_contract(corpus, annotations):
    live.validate_corpus(corpus)
    assert annotations == live.build_annotations(corpus)
    parsed = holdout.parse_annotations(annotations)
    assert parsed.source_kind == "synthetic"
    assert {case.language for case in parsed.cases} >= {"zh-TW", "en"}
    assert len({case.document_type for case in parsed.cases}) >= 2
    assert len({case.tenant_id for case in parsed.cases}) == 2


@pytest.mark.parametrize("tenant", ["north", "south"])
def test_store_ids_match_seed(tenant):
    assert live.store_uuid(tenant) == seed.ids(live.ORGANIZATION, tenant)["store"]


def test_documents_are_deterministic_and_match_declared_format(corpus):
    magic = {"html": b"<!DOCTYPE html>", "docx": b"PK\x03\x04", "pdf": b"%PDF-1.4"}
    assert {item["format"] for item in corpus["documents"]} == set(magic)
    for document in corpus["documents"]:
        content = live.build_document(document)
        assert content == live.build_document(deepcopy(document))
        assert content.startswith(magic[document["format"]])


def test_pdf_cross_reference_offsets(corpus):
    document = next(item for item in corpus["documents"] if item["format"] == "pdf")
    content = live.build_document(document)
    start = int(re.search(rb"startxref\n(\d+)", content).group(1))
    offsets = [int(row[:10]) for row in content[start:].splitlines()[3:8]]
    assert [content[offset:offset + 7] for offset in offsets] == [b"%d 0 obj" % n for n in range(1, 6)]


def test_docx_text_is_escaped():
    content = live._docx("A & B", ["<tag>"])
    with zipfile.ZipFile(BytesIO(content)) as archive:
        text = archive.read("word/document.xml").decode()
    assert "A &amp; B" in text and "&lt;tag&gt;" in text


@pytest.mark.parametrize("change", ["cross_tenant", "stale_marker", "duplicate"])
def test_invalid_corpus_is_rejected(corpus, change):
    if change == "cross_tenant":
        corpus["queries"][0]["relevant"] = {"south/checkin": 3}
    elif change == "stale_marker":
        corpus["drills"]["update"][0]["old_marker"] = "不存在的文字"
    else:
        corpus["documents"].append(corpus["documents"][0])
    with pytest.raises(ValueError):
        live.validate_corpus(corpus)


# --- 計分 ---


def test_retrieval_only_scores_without_reporting_answer_quality(annotations):
    data = observations(annotations, retrieval=perfect)
    official = holdout.evaluate_holdout(annotations, data, ks=live.KS)
    assert official["retrieval_metrics"]["mrr"]["value"] is None
    assert official["gate"]["status"] == "incomplete"

    report = live.score_retrieval_only(annotations, data)
    assert report["retrieval_metrics"]["mrr"]["value"] == 1.0
    assert {item["status"] for item in report["answer_metrics"].values()} == {live.NOT_MEASURED}
    assert all(item["value"] is None for item in report["answer_metrics"].values())
    assert "passed" not in report["gate"]


def test_placeholder_answer_does_not_change_retrieval_metrics(annotations, monkeypatch):
    data = observations(annotations, retrieval=perfect)
    first = live.score_retrieval_only(annotations, data)["retrieval_metrics"]
    monkeypatch.setattr(live, "PLACEHOLDER_ANSWER", {**live.PLACEHOLDER_ANSWER, "abstained": True})
    assert live.score_retrieval_only(annotations, data)["retrieval_metrics"] == first


def test_unknown_search_is_missing_not_zero_hits(annotations):
    query = {"query_id": "north-q01", "tenant": "north"}
    unknown = SimpleNamespace(status="UNKNOWN")
    assert live.observation_entry(query, unknown)["retrieval"] is None

    payload = {"hits": [{"ref": {"fragment_ref": "engine-chunk-id"}, "rank": 1}], "latency_ms": 1.0}
    found = SimpleNamespace(status="FOUND", to_holdout_retrieval_payload=lambda: payload)
    assert live.observation_entry(query, found)["retrieval"]["hits"][0]["ref"]["fragment_ref"] == "document"

    def failed_first(case):
        return None if case["query_id"] == "north-q01" else perfect(case)

    report = live.score_retrieval_only(annotations, observations(annotations, retrieval=failed_first))
    assert report["coverage"]["incomplete_observation_query_ids"] == ["north-q01"]


def test_threshold_rows_keep_unmeasured_metrics_unmeasured(annotations):
    data = observations(annotations, retrieval=perfect)
    official = holdout.evaluate_holdout(annotations, data, ks=live.KS)
    rows = live.threshold_measurements(live.score_retrieval_only(annotations, data), official)
    assert set(rows) == set(holdout.THRESHOLD_METRICS) and len(rows) == 10
    unmeasured = {key for key, row in rows.items() if row["status"] == live.NOT_MEASURED}
    assert unmeasured == {"min_citation_correctness", "min_abstention_rate", "min_conflict_detection_rate",
                          "max_index_lag_p95_ms", "max_cost_per_1k_queries_usd"}
    assert all(rows[key]["measured"] is None for key in unmeasured)


def test_ceiling_is_the_best_possible_score(annotations):
    engine = {"release": holdout.PINNED_ENGINE_RELEASE, "image_digest": holdout.PINNED_ENGINE_IMAGE_DIGEST}
    ceiling = live.retrieval_ceiling(annotations, engine)
    assert ceiling["mrr"] == ceiling["ndcg_at_k"]["5"] == ceiling["recall_at_k"]["5"] == 1.0
    # 部分問句有兩份相關文件，k=1 不可能全數召回；多數問句只有一份，precision@5 也不可能接近 1。
    assert ceiling["recall_at_k"]["1"] < 1.0 and ceiling["precision_at_k"]["5"] < 0.3


def test_answerability_signal_reports_overlap():
    queries = {"a": {"expect_no_answer": False}, "n": {"expect_no_answer": True}}

    def results(answerable, unanswerable):
        return {"a": {"hits": [{"similarity": answerable}]}, "n": {"hits": [{"similarity": unanswerable}]}}

    overlap = live.answerability_signal(queries, results(0.24, 0.32))
    assert overlap["no_answer_queries_with_hits"] == 1 and overlap["separable_by_similarity"] is False
    assert live.answerability_signal(queries, results(0.5, 0.3))["separable_by_similarity"] is True


# --- 隔離與演練判定 ---


def test_foreign_results_are_counted_from_hits_and_wire():
    result = {"hits": [{"document": "north/a", "revision": 1}, {"document": "south/b", "revision": 1}],
              "outbound": [{"queried_tenants": ["south"], "raw_chunk_tenants": ["north", "south"]}]}
    assert live.foreign_hits(result, "south") == 1
    assert live.foreign_wire_chunks(result, "south") == 1
    assert live.hits_for(result, "north/a") == 1
    assert live.hits_for(result, "north/a", 2) == 0


def test_wire_facts_handles_error_bodies():
    body = json.dumps({"code": 0, "data": {"chunks": [{"dataset_id": "d", "document_id": "x"}]}}).encode()
    assert live.wire_facts(body)["raw_dataset_ids"] == ["d"] and "message" not in live.wire_facts(body)
    assert live.wire_facts(b"<html>") == {"code": None, "raw_chunk_count": None}
    empty = {"code": 102, "raw_chunk_count": 0, "raw_dataset_ids": [], "raw_document_ids": []}
    assert live.wire_facts(b'{"code": 102, "data": null}') == {**empty, "message": None}
    assert live.wire_facts(b'{"code": 102, "message": {"a": 1}}') == {**empty, "message": None}
    error = json.dumps({"code": 102, "message": "denied top-secret"}).encode()
    assert live.wire_facts(error, ["top-secret"]) == {**empty, "message": "denied [REDACTED]"}


@pytest.mark.parametrize("raw,kept", [
    ("dial tcp 172.30.93.2:9201: connect: connection refused", "dial tcp [ADDRESS]: connect: connection refused"),
    ("dial tcp [fd00::2]:9201: i/o timeout", "dial tcp [ADDRESS]: i/o timeout"),
    ("dial tcp: lookup opensearch on 127.0.0.11:53: no such host",
     "dial tcp: lookup [ADDRESS] on [ADDRESS]: no such host"),
    ('Post "https://opensearch:9201/x/_search": EOF', 'Post "https://[ADDRESS]/x/_search": EOF'),
    ("connect opensearch:9201 failed", "connect [ADDRESS] failed"),
    (f'search index "ragflow_{"0a" * 16}": search failed', 'search index "ragflow_[ID]": search failed'),
    ("dataset 6ba7b810-9dad-11d1-80b4-00c04fd430c8 not found", "dataset [ID] not found"),
])
def test_engine_message_hides_addresses_and_ids(raw, kept):
    assert live.engine_message(raw, []) == kept


def test_engine_message_redacts_before_truncating():
    secret = "top-secret-value"
    kept = live.engine_message("x" * (live.MAX_ENGINE_MESSAGE - 5) + secret, [secret])
    assert len(kept) == live.MAX_ENGINE_MESSAGE and "top-" not in kept


def test_verdict_fails_closed():
    assert live.verdict({"a": True})["result"] == "passed"
    assert live.verdict({"a": True, "b": False})["result"] == "failed"
    assert live.verdict({})["result"] == "failed"


def test_only_explicit_not_found_counts_as_absent():
    assert live.confirmed_absent({"status": "FAILED", "reason": "you don't own the document [REDACTED]"})
    for status, reason in (("SUCCEEDED", "OK"), ("UNKNOWN", "TIMEOUT"), ("FAILED", "HTTP_401"),
                           ("FAILED", "you don't own the dataset x")):
        assert not live.confirmed_absent({"status": status, "reason": reason})


def test_missing_dataset_probe_changes_only_the_dataset():
    sent = []
    transport = live.MissingDatasetTransport(["top-secret"])
    transport._inner = SimpleNamespace(send=lambda request: sent.append(request) or SimpleNamespace(
        status_code=200, body=b'{"code": 102, "message": "no top-secret"}'))
    original = RagflowHttpRequest(method="POST", url="http://127.0.0.1:9380/api/v1/retrieval", headers={},
                                  body={"question": "q", "dataset_ids": ["real"], "document_ids": ["d"]},
                                  timeout_seconds=1.0)
    transport.send(original)
    assert re.fullmatch(r"[0-9a-f]{32}", sent[0].body["dataset_ids"][0])
    assert {**sent[0].body, "dataset_ids": ["real"]} == original.body and sent[0].url == original.url
    assert transport.calls[0]["message"] == "no [REDACTED]"


def outage_result(**changes):
    return {"status": "UNKNOWN", "reason_code": "RAGFLOW_API_ERROR", "fallback_used": False, "retryable": False,
            "hits": [], "latency_ms": 1.0, "outbound": [{"path": "/api/v1/retrieval", "code": 102}], **changes}


def run_outage_drill(tmp_path, *, control=None, doc_engine=None):
    """只模擬容器與查詢結果；判定邏輯仍由正式的 drill_outage 執行。"""
    measurement = live.Measurement(state(tmp_path))
    down = []

    def engine(action, service):
        down[:] = [service] if action in ("stop", "pause") else []

    def query(query_id):
        if not down:
            key = measurement.travel.queries[query_id]["relevant"]
            return outage_result(status="FOUND", hits=[{"document": name, "revision": 1} for name in key])
        return doc_engine if down == ["opensearch"] and doc_engine else outage_result(retryable=True)

    measurement.stack = SimpleNamespace(engine=engine, wait_engine=lambda: 0.0)
    measurement.query = query
    measurement.missing_dataset = lambda _query_id: control or outage_result()
    return measurement.drill_outage()


def test_outage_drill_keeps_control_apart_from_outage_rows(tmp_path):
    control = outage_result(outbound=[{"path": "/control", "code": 102, "message": "dataset [ID] not found"}])
    result = run_outage_drill(tmp_path, control=control)
    assert result["result"] == "passed" and result["checked_count"] == 6
    assert result["missing_dataset_control"] == control
    assert result["checks"]["only_official_retrieval_attempted"] is True


def test_outage_drill_requires_doc_engine_outage_to_be_retryable(tmp_path):
    checks = run_outage_drill(tmp_path, doc_engine=outage_result())["checks"]
    assert [name for name, passed in checks.items() if not passed] == ["doc_engine_outage_retryable"]


@pytest.mark.parametrize("changes", [
    {"retryable": True}, {"status": "NO_ANSWER", "reason_code": "NO_MATCHES"}, {"fallback_used": True},
    {"reason_code": "RAGFLOW_TIMEOUT"}, {"hits": [{"document": "x", "revision": 1}]}])
def test_outage_drill_rejects_unexpected_control(tmp_path, changes):
    checks = run_outage_drill(tmp_path, control=outage_result(**changes))["checks"]
    assert [name for name, passed in checks.items() if not passed] == ["missing_dataset_not_retryable"]


class RestoreTravel:
    """只模擬還原演練讀取的外部狀態；判定邏輯仍由正式的 drill_restore 執行。"""

    def __init__(self, travel, ghost, *, clears=True, gone=True):
        self.documents, self.queries, self.ghost = travel.documents, travel.queries, ghost
        self.clears, self.gone = clears, gone
        self.reconciles = 0
        self.in_engine = self.up = True

    def remote_status(self, key, revision=1):
        if key == self.ghost and not self.in_engine:
            return {"status": "FAILED", "reason": "you don't own the document [REDACTED]", "ingestion_status": None}
        return {"status": "SUCCEEDED", "reason": "OK", "ingestion_status": "COMPLETED"}

    def withdraw(self, key):
        self.in_engine = False
        return {"index_state": "DELETED"}

    def reconcile_deleted(self, key, revision=1):
        self.reconciles += 1
        resurfaced = self.in_engine
        self.in_engine = resurfaced and not self.gone
        return {"index_state": "DELETED" if self.clears else "WITHDRAW_PENDING", "resurfaced": resurfaced,
                "engine_cleared": self.clears, "retryable": not self.clears, "reason": "OK"}


@pytest.mark.parametrize("options,restart_count,failed", [
    ({}, 0, set()),
    ({}, 9, {"api_started_without_restart"}),
    ({"gone": False}, 0, {"engine_document_gone", "repeated_reconcile_confirms_absent"}),
    ({"clears": False}, 0, {"reconcile_cleared_engine", "repeated_reconcile_confirms_absent"}),
])
def test_restore_drill_checks_restarts_and_official_reconcile(tmp_path, monkeypatch, corpus, options, restart_count, failed):
    restarts = {"restart_count": restart_count, "observed_exits": restart_count}
    measurement = live.Measurement(state(tmp_path))
    ghost = corpus["drills"]["restore_withdrawn_after_backup"]
    travel = measurement.travel = RestoreTravel(measurement.travel, ghost["document"], **options)

    def run(*command, **_kwargs):
        if "-cpf" in command:
            live.Path(command[command.index("-cpf") + 1]).write_bytes(b"archive")
        return "digest archive"

    def engine(*command):
        if command[0] == "down":
            travel.up = False
        elif command[0] == "up" and not travel.up:
            travel.up = travel.in_engine = True

    def query(query_id):
        hits = [{"document": ghost["document"], "revision": 1}]
        cited = query_id == ghost["query_id"] and ghost["document"] in measurement.revisions
        return {"status": "FOUND" if travel.up else "UNKNOWN", "fallback_used": False, "hits": hits if cited else []}

    monkeypatch.setattr(live, "run", run)
    measurement.stack = SimpleNamespace(engine=engine, wait_engine=lambda: 0.0,
                                        restart_evidence=lambda label: nullcontext(restarts))
    measurement.query = query
    measurement._volume_path = lambda volume: str(tmp_path / volume)
    measurement._volumes = lambda: []
    measurement.isolation_after_restore = lambda: {"checked_queries": 1, "cross_tenant_hits": 0}

    result = measurement.drill_restore()
    assert {name for name, passed in result["checks"].items() if not passed} == failed
    assert result["result"] == ("failed" if failed else "passed")
    assert travel.reconciles == 2


class DrillTravel:
    """只模擬引擎、平台紀錄與查詢；判定邏輯仍由正式的演練執行。``faults`` 指定要製造的異常。"""

    def __init__(self, measurement, **faults):
        travel = measurement.travel
        self.documents, self.queries, self.faults = travel.documents, travel.queries, faults
        self.remote = {(item["key"], 1): self.text(item) for item in measurement.corpus["documents"]}
        self.records = {key: {"upload_state": "UPLOADED", "index_state": "INDEXED"} for key in self.remote}
        self.paused = False
        self.log = []
        measurement.travel = self
        measurement.search = self.search
        measurement.stack = SimpleNamespace(engine=self.engine, wait_engine=lambda: self.log.append("ready") or 0.0)

    @staticmethod
    def text(document):
        return "\n".join((document["title"], *document["paragraphs"]))

    def engine(self, action, service):
        assert service == "ragflow-api"
        self.log.append(action)
        self.paused = action == "pause"

    def search(self, tenant, text):
        self.log.append("search")
        retried = "retry" in self.log
        status = self.faults.get("status_after_retry" if retried else "status_before_retry", "FOUND")
        if self.paused or ("ready" in self.log and status == "UNKNOWN"):
            return {"status": "UNKNOWN", "reason_code": "RAGFLOW_TIMEOUT", "hits": []}
        forced = self.faults.get("cited_after_retry" if retried else "cited_after_withdrawal", ())
        latest = {key: revision for key, revision in sorted(self.records) if self.documents[key]["tenant"] == tenant}
        current = {key: revision for key, revision in latest.items()
                   if self.records[key, revision]["index_state"] == "INDEXED" or key in forced}
        for key in self.faults.get("old_version_after_cleanup", ()):
            if self.records[key, 1]["index_state"] == "DELETED":
                current[key] = 1
        return {"status": "FOUND", "reason_code": None, "hits": [
            {"document": key, "revision": revision, "text": self.remote.get((key, revision), "")}
            for key, revision in current.items() if key not in self.faults.get("never_found", ())]}

    def ingest(self, document, *, revision=1, before_sync=None):
        key = document["key"], revision
        self.records[key] = {"upload_state": "DISPATCHING", "index_state": "LAGGING"}
        if before_sync:
            before_sync()
        row = {"index_lag_ms": 1.0, "index_state": "INDEXED", "sync_status": "SUCCEEDED", "sync_reason": "OK",
               "upload_state": "UPLOADED"}
        if document["format"] == "bin":
            row.update(sync_status="FAILED", index_state="FAILED", upload_state="FAILED",
                       sync_reason=f"x.bin: {live.UNSUPPORTED_FILE_MESSAGE}")
        row.update(self.faults.get("ingest", {}))
        self.records[key] = {name: row[name] for name in ("upload_state", "index_state")}
        if row["upload_state"] == "UPLOADED":
            self.remote[key] = self.text(document)
        return row

    def withdraw(self, key, revision=1, *, withdraw_governance=True):
        self.log.append("withdraw")
        # 正式入口以預設值撤回舊版次時會被拒絕。
        if withdraw_governance and (key, revision + 1) in self.records:
            raise PermissionError("僅能撤回最新版次")
        row = self.records[key, revision]
        receipt = {"index_state": "DELETED", "deleted": True, "retryable": False, "reason": "OK"}
        if self.paused:
            receipt = {"index_state": "WITHDRAW_PENDING", "deleted": False, "retryable": True,
                       "reason": "DISABLE_FAILED:TIMEOUT"}
        elif row["upload_state"] == "FAILED":
            receipt["reason"] = "UPLOAD_NEVER_ACCEPTED_CONFIRMED"
        receipt.update(self.faults.get("withdraw", {}))
        return self.settle(key, revision, receipt, "keep_after_withdraw")

    def retry_delete(self, key, revision=1):
        self.log.append("retry")
        receipt = {"index_state": "DELETED", "deleted": True, "retryable": False, "reason": "OK",
                   **self.faults.get("retry", {})}
        return self.settle(key, revision, receipt, "keep_after_retry")

    def settle(self, key, revision, receipt, keep):
        self.records[key, revision]["index_state"] = receipt["index_state"]
        if receipt["deleted"] and not self.faults.get(keep):
            self.remote.pop((key, revision), None)
        for lost in self.faults.get("also_lost", ()):
            self.remote.pop(lost, None)
        return receipt

    def sync_record(self, key, revision=1):
        return {**self.records[key, revision], **self.faults.get("record", {})}

    def remote_status(self, key, revision=1):
        if (key, revision) in self.remote:
            return {"status": "SUCCEEDED", "reason": "OK", "ingestion_status": "COMPLETED"}
        return {"status": "FAILED", "reason": self.faults.get("absent_reason", "you don't own the document [REDACTED]"),
                "ingestion_status": None}


def run_drill(tmp_path, name, **faults):
    measurement = live.Measurement(state(tmp_path))
    travel = DrillTravel(measurement, **faults)
    result = getattr(measurement, name)()
    return result, {check for check, ok in result["checks"].items() if not ok}, travel, measurement


def test_update_drill_clears_every_superseded_version(tmp_path, corpus):
    result, failed, travel, measurement = run_drill(tmp_path, "drill_update")
    updated = {drill["document"] for drill in corpus["drills"]["update"]}
    assert result["result"] == "passed" and not failed
    assert {key for key, revision in travel.remote if revision == 2} == updated
    assert not any((key, 1) in travel.remote for key in updated)
    assert travel.log.count("withdraw") == len(updated) == result["checked_count"]
    assert {key for key, revision in measurement.revisions.items() if revision == 2} == updated


@pytest.mark.parametrize("faults,failed", [
    ({"keep_after_withdraw": True}, {"superseded_versions_removed"}),
    ({"absent_reason": "TIMEOUT"}, {"superseded_versions_removed"}),
    ({"withdraw": {"index_state": "WITHDRAW_PENDING", "deleted": False, "retryable": True}}, {"superseded_versions_removed"}),
    ({"also_lost": [("north/parking", 2)]}, {"current_versions_kept", "current_revision_cited_after_cleanup"}),
    ({"old_version_after_cleanup": ["north/parking"]}, {
        "current_revision_cited_after_cleanup", "zero_superseded_hits_after_cleanup"}),
])
def test_update_drill_rejects_incomplete_cleanup(tmp_path, faults, failed):
    result, actual, _, _ = run_drill(tmp_path, "drill_update", **faults)
    assert actual == failed and result["result"] == "failed"


def test_update_drill_keeps_old_version_until_new_one_is_indexed(tmp_path):
    _, failed, travel, _ = run_drill(tmp_path, "drill_update", ingest={"index_state": "FAILED"})
    assert "withdraw" not in travel.log
    assert {"superseded_versions_removed", "current_versions_kept"} <= failed


def test_update_drill_without_samples_fails(tmp_path):
    measurement = live.Measurement(state(tmp_path))
    DrillTravel(measurement)
    measurement.corpus = {**measurement.corpus, "drills": {**measurement.corpus["drills"], "update": []}}
    assert measurement.drill_update()["result"] == "failed"


def test_withdrawal_timeout_drill_converges_after_recovery(tmp_path):
    result, failed, travel, _ = run_drill(tmp_path, "drill_withdrawal_timeout")
    assert result["result"] == "passed" and not failed
    # 暫停期間才撤回；恢復就緒後先查詢，再重試。
    assert travel.log == ["search", "pause", "withdraw", "unpause", "ready", "search", "retry", "search"]
    assert result["withdrawal"]["reason"] == "DISABLE_FAILED:TIMEOUT" and result["retry"]["reason"] == "OK"
    assert (live.WITHDRAWAL_TIMEOUT_DRILL["document"]["key"], 1) not in travel.remote


def test_withdrawal_timeout_drill_accepts_delete_that_already_took_effect(tmp_path):
    result, _, _, _ = run_drill(tmp_path, "drill_withdrawal_timeout", retry={"reason": "REMOTE_DOCUMENT_ALREADY_ABSENT"})
    assert result["result"] == "passed" and result["retry"]["reason"] == "REMOTE_DOCUMENT_ALREADY_ABSENT"


TIMEOUT_DOCUMENT = "north/drill-observatory"


@pytest.mark.parametrize("faults,failed", [
    ({"never_found": [TIMEOUT_DOCUMENT]}, {"was_retrievable"}),
    ({"withdraw": {"reason": "DISABLE_FAILED:TRANSPORT_ERROR"}}, {"withdrawal_timed_out"}),
    ({"withdraw": {"retryable": False}}, {"stayed_pending_and_retryable"}),
    ({"withdraw": {"index_state": "DELETED", "deleted": True}}, {"stayed_pending_and_retryable"}),
    ({"record": {"index_state": "INDEXED"}}, {"stayed_pending_and_retryable", "retry_converged"}),
    ({"cited_after_withdrawal": [TIMEOUT_DOCUMENT]}, {"zero_hits_before_retry"}),
    ({"status_before_retry": "UNKNOWN"}, {"zero_hits_before_retry"}),
    ({"retry": {"index_state": "WITHDRAW_PENDING", "deleted": False, "retryable": True, "reason": "DISABLE_FAILED:TIMEOUT"}},
     {"retry_converged", "engine_document_gone"}),
    ({"retry": {"reason": "REMOTE_DOCUMENT_NOT_CONFIRMED"}}, {"retry_converged"}),
    ({"keep_after_retry": True}, {"engine_document_gone"}),
    ({"absent_reason": "TIMEOUT"}, {"engine_document_gone"}),
    ({"cited_after_retry": [TIMEOUT_DOCUMENT]}, {"zero_hits_after_retry"}),
    ({"status_after_retry": "UNKNOWN"}, {"zero_hits_after_retry"}),
])
def test_withdrawal_timeout_drill_rejects_each_defect(tmp_path, faults, failed):
    result, actual, _, _ = run_drill(tmp_path, "drill_withdrawal_timeout", **faults)
    assert actual == failed and result["result"] == "failed"


def test_withdrawal_timeout_drill_always_resumes_the_engine(tmp_path):
    measurement = live.Measurement(state(tmp_path))
    travel = DrillTravel(measurement)

    def broken(*_args, **_kwargs):
        raise RuntimeError("撤回中斷")

    travel.withdraw = broken
    with pytest.raises(RuntimeError):
        measurement.drill_withdrawal_timeout()
    assert travel.log[-1] == "unpause" and not travel.paused


def test_rejected_upload_drill_closes_the_record(tmp_path):
    result, failed, travel, _ = run_drill(tmp_path, "drill_rejected_upload")
    assert result["result"] == "passed" and not failed
    assert result["upload"]["sync_reason"].endswith(live.UNSUPPORTED_FILE_MESSAGE)
    assert travel.records[live.REJECTED_UPLOAD_DOCUMENT["key"], 1] == {"upload_state": "FAILED", "index_state": "DELETED"}


@pytest.mark.parametrize("faults,failed", [
    ({"ingest": {"sync_reason": "HTTP_401"}}, {"engine_rejected_file"}),
    ({"ingest": {"sync_status": "UNKNOWN", "sync_reason": "TIMEOUT", "upload_state": "UNKNOWN"}},
     {"engine_rejected_file", "upload_state_failed", "closed_as_never_accepted"}),
    ({"record": {"upload_state": "UNKNOWN"}}, {"upload_state_failed"}),
    ({"withdraw": {"index_state": "WITHDRAW_PENDING", "deleted": False, "retryable": True,
                   "reason": "RECONCILE_LIST_TIMEOUT"}}, {"closed_as_never_accepted"}),
    ({"withdraw": {"reason": "OK"}}, {"closed_as_never_accepted"}),
])
def test_rejected_upload_drill_rejects_each_defect(tmp_path, faults, failed):
    result, actual, _, _ = run_drill(tmp_path, "drill_rejected_upload", **faults)
    assert actual == failed and result["result"] == "failed"


def test_accepted_upload_is_reported_as_not_measured_and_removed(tmp_path):
    result, failed, travel, _ = run_drill(tmp_path, "drill_rejected_upload", ingest={
        "sync_status": "SUCCEEDED", "sync_reason": "OK", "upload_state": "UPLOADED", "index_state": "FAILED"})
    assert result["result"] == live.NOT_MEASURED and "engine_rejected_file" in failed
    assert result["upload"]["sync_reason"] == "OK"
    assert (live.REJECTED_UPLOAD_DOCUMENT["key"], 1) not in travel.remote


# --- 刪除逾時、上傳逾時與上傳結果不明 ---


DELETE_KEY = live.DELETE_TIMEOUT_DRILL["document"]["key"]
UPLOAD_KEY = live.UPLOAD_TIMEOUT_DRILL["document"]["key"]
LOST_KEY, DIRECT_KEY, INTERRUPTED_KEY, WITHHELD_KEY = (
    item["document"]["key"] for item in live.UPLOAD_OUTCOME_DRILLS.values())


class V110Engine:
    """保存文件狀態的假引擎，取代真實連線。連接器與 ``ragflow_sync`` 都是正式程式。

    回應格式與錯誤訊息比照 ``v1.1.0``：查無檔名回 ``code`` 102，重複上傳改名為 ``檔名(1)``。
    dataset 依名稱查詢不分大小寫，查無時回空清單，同名重複建立也會改名。
    非內建模型須先登記供應商與實例，省略實例時改用 ``default``，清單一律顯示實例。
    """

    def __init__(self, clock, **faults):
        self.clock, self.faults = clock, faults
        self.docs, self.queued, self.log, self.progress = {}, [], [], {}
        self.datasets = {"ds-north": self.dataset("ragflow-live-north"), "ds-south": self.dataset("ragflow-live-south")}
        self.providers = {}
        self.paused = False

    def control(self, action, service):
        assert service == "ragflow-api"
        self.log.append(action)
        self.paused = action == "pause"
        if not self.paused:
            for request in self.queued if self.faults.get("runs_late") else ():
                self.handle(request)
            self.queued.clear()

    def send(self, request):
        self.log.append(request.method)
        if self.paused and not self.faults.get("pause_ignored"):
            self.queued.append(request)
            self.clock.now += self.faults.get("waits", request.timeout_seconds)
            raise TimeoutError("timed out")
        return self.handle(request)

    @staticmethod
    def reply(data=None, *, message=None):
        return SyncHttpResponse(200, json.dumps(
            {"code": 0, "data": data} if message is None else {"code": 102, "message": message}).encode())

    def dataset(self, name, model=None):
        return {"name": name, "embedding_model": self.faults.get("listed_model", model or live.embedding_model())}

    def documents_in(self, dataset_id):
        return 0 if self.faults.get("counts_no_documents") else sum(
            doc["dataset_id"] == dataset_id for doc in self.docs.values())

    def handle_providers(self, request):
        name, _, tail = urlsplit(request.url).path.removeprefix(live.PROVIDERS_PATH).strip("/").partition("/")
        body = json.loads(request.body) if request.body else {}
        if request.method == "GET":
            return self.reply([{"name": item} for item in self.providers])
        if request.method == "PUT":
            self.providers.setdefault(body["provider_name"], {})
        elif request.method == "POST":
            assert tail == "instances" and body["base_url"] and "api_key" not in body
            if self.faults.get("instance_rejected") == body["instance_name"]:
                return self.reply(message="denied")
            self.providers[name][body["instance_name"]] = {item["model_name"] for item in body["model_info"]}
        else:
            assert request.method == "DELETE" and not tail
            if not self.faults.get("keeps_provider"):
                # 供應商須在使用它的 dataset 之後才移除。
                assert set(self.datasets) == {"ds-north", "ds-south"}
                del self.providers[name]
        return self.reply()

    def resolve_model(self, requested):
        """清單顯示的名稱。查無模型、實例或供應商時為 ``None``。"""
        model, *middle, provider = requested.split("@")
        if provider == "Builtin":
            return requested
        [instance] = middle or ["default"]
        known = model in self.providers.get(provider, {}).get(instance, ())
        return f"{model}@{instance}@{provider}" if known else None

    def handle_datasets(self, request):
        if request.method == "GET":
            [name] = parse_qs(urlsplit(request.url).query)["name"]
            if self.faults.get("lookup_fails") and "unpause" in self.log:
                return SyncHttpResponse(502, b"<html>")
            return self.reply([
                {"id": key, "document_count": self.documents_in(key), **row} for key, row in self.datasets.items()
                if (row["name"].lower() == name.lower() or (self.faults.get("matches_partial_name")
                                                           and row["name"].startswith(name)))
                and not self.faults.get("lookup_misses")])
        body = json.loads(request.body)
        if request.method == "DELETE":
            for key in () if self.faults.get("keeps_datasets") else body["ids"]:
                del self.datasets[key]
                self.docs = {doc_id: doc for doc_id, doc in self.docs.items() if doc["dataset_id"] != key}
            return self.reply({"success_count": len(body["ids"])})
        assert request.method == "POST"
        if self.faults.get("create_rejected"):
            return self.reply(message="denied")
        model = self.resolve_model(body["embedding_model"])
        if model is None:
            return self.reply(message="model configuration unavailable")
        if self.faults.get("lists_requested_name"):
            model = body["embedding_model"]
        name, taken = body["name"], {row["name"].lower() for row in self.datasets.values()}
        if name.lower() in taken and self.faults.get("duplicate") == "rejected":
            return self.reply(message=f"dataset name '{name}' already exists")
        if name.lower() in taken and self.faults.get("duplicate") != "same_name":
            name += "(1)"
        key = "ds-" + uuid4().hex
        self.datasets[key] = self.dataset(name, model)
        return self.reply({"id": key, **self.datasets[key], "embedding_model": body["embedding_model"]})

    def handle(self, request):
        url = urlsplit(request.url)
        if url.path == live.DATASETS_PATH:
            return self.handle_datasets(request)
        if url.path.startswith(live.PROVIDERS_PATH):
            return self.handle_providers(request)
        tail = url.path.split("/documents")[-1].strip("/")
        if request.method == "POST" and url.path.endswith("/chunks"):
            if self.faults.get("parse_rejected"):
                return self.reply(message="parse rejected")
            for doc_id in json.loads(request.body)["document_ids"]:
                # 觸發後每次查詢依序前進一個狀態，停在最後一個。
                self.progress[doc_id] = list(self.faults.get("after_parse", ["COMPLETED"]))
            return self.reply({})
        if request.method == "POST":
            if self.faults.get("upload_rejected"):
                return self.reply(message=live.UNSUPPORTED_FILE_MESSAGE)
            head, _, rest = request.body.partition(b"\r\n\r\n")
            name = re.search(r'filename="([^"]+)"', head.decode()).group(1)
            size = len(rest[:rest.rindex(b"\r\n--")])
            if name in {doc["name"] for doc in self.docs.values()}:
                name = "(1).".join(name.rsplit(".", 1))
            doc_id = uuid4().hex
            self.docs[doc_id] = {
                "id": doc_id, "dataset_id": url.path.split("/")[4], "name": name, "size": size, "chunk_count": 1, "status": "1",
                "ingestion_status": self.faults.get("unparsed_status", "UNSTART"), "meta_fields": {}}
            return self.reply([self.docs[doc_id]])
        if request.method == "GET":
            query = {key: value[0] for key, value in parse_qs(url.query).items()}
            for doc_id, steps in self.progress.items():
                if steps and doc_id in self.docs:
                    self.docs[doc_id]["ingestion_status"] = steps.pop(0)
            if "keywords" in query:
                return self.reply({"docs": [doc for doc in self.docs.values() if query["keywords"] in doc["name"]]})
            [(field, value)] = query.items()
            docs = [doc for doc in self.docs.values() if doc[field] == value]
            return self.reply({"docs": docs}) if docs else self.reply(message=f"you don't own the document {value}")
        if request.method == "PATCH":
            if tail not in self.docs:
                return self.reply(message="can't find this document")
            body = json.loads(request.body)
            if body.get("enabled") == 0 and self.faults.get("disable_rejected"):
                return self.reply(message="denied")
            self.docs[tail].update({key: value for key, value in body.items() if key == "meta_fields"},
                                   status=str(body["enabled"]))
            return self.reply({"id": tail})
        assert request.method == "DELETE" and not tail
        for doc_id in () if self.faults.get("keeps_deleted") else json.loads(request.body)["ids"]:
            self.docs.pop(doc_id, None)
        return self.reply({"deleted": 1})


class Clock:
    now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class OfflineTravel(live.Travel):
    """以記憶體資料庫執行正式的同步、撤回與重試。只取代 PostgreSQL、批准登記與檢索。"""

    def __init__(self, state, corpus, faults):
        super().__init__(state, corpus)
        self.faults, self.db = faults, _FakeDb()
        self.state.add_secret("RAGFLOW_API_KEY", "offline-key")
        self.datasets = {"north": "ds-north"}
        self.stores = {tenant: {"store": live.store_uuid(tenant)} for tenant in ("north", "south")}
        for store in self.stores.values():
            self.db.roles[store["store"], "actor"] = "MANAGER"
        self.session = _FakeStoreSession(self.db, "actor")
        with self.command("north") as (ctx, _):
            ragflow_sync.register_tenant_dataset(
                ctx, instance_id=live.SHARED_INSTANCE.instance_id, dataset_id="ds-north", isolation_mode="DEDICATED_DATASET",
                credential_ref=live.SHARED_INSTANCE.credential_ref, base_url=live.SHARED_INSTANCE.base_url, embedding_model="bge-m3@offline")

    def _record_and_approve(self, document, payload, revision):
        scope, tenant = self._sync_scope(document, revision), live.store_uuid("north")
        key = tenant, scope["source_id"], revision
        # 與正式的 service.record 相同：新版次必須緊接在最新版次之後，撤回來源也會佔用一個版次。
        assert revision == 1 + max((item[2] for item in self.db.source_versions if item[:2] == key[:2]), default=0)
        self.db.source_versions[key] = {
            "account_id": tenant, "source_revision": "v1", "observed_at": self.effective_from, "valid_until": None,
            "purpose": "guest_terms", "usage": "ACTIVE", "confirmed": True}
        self.db.consents[key] = {"granted": True, "allow_derivation": True, "allowed_until": self.effective_until}
        self.db.context_facts.append({
            "tenant_id": tenant, "source_id": scope["source_id"], "revision": revision, "case_id": None,
            "service": scope["service_id"], "channel": scope["channel"], "predicate": "description",
            "valid_from": self.effective_from, "valid_to": self.effective_until})
        body = ragflow_sync.build_sync_approval_payload(
            tenant_id=tenant, store_id=tenant, source_mode=payload.mode, source_uri=payload.source_uri,
            actual_source_uri=payload.effective_source_uri, source_hash=payload.source_hash,
            document_name=payload.document_name, **scope)
        digest, approval_id = canonical_json.payload_hash(body), str(uuid4())
        self.db.decision_requests[tenant, approval_id, 1] = {
            "status": "APPROVED", "decision_type": ragflow_sync.RAGFLOW_SYNC_DECISION_TYPE, "display_payload": body,
            "payload_hash": digest, "target_revision": revision, "expires_at": self.effective_until}
        self.db.approval_records[tenant, approval_id] = {
            "decision_id": approval_id, "reviewed_revision": 1, "approved_payload": body, "payload_hash": digest,
            "policy_version": ragflow_sync.RAGFLOW_SYNC_POLICY_VERSION, "approved_at": self.approved_at,
            "expires_at": self.effective_until}
        return approval_id

    def row(self, key, revision=1):
        return self.db.committed_doc_syncs[live.store_uuid("north"), live.source_uuid(key), revision]

    def sync_record(self, key, revision=1, fields=("upload_state", "index_state")):
        found = {name: self.row(key, revision)[name] for name in fields}
        return found | {name: value for name, value in self.faults.get("record", {}).items() if name in fields}


def run_timeout_drill(tmp_path, monkeypatch, name, **faults):
    from services.data_governance import access

    measurement = live.Measurement(state(tmp_path))
    clock = Clock()
    engine = V110Engine(clock, **faults)
    travel = measurement.travel = OfflineTravel(measurement.state, measurement.corpus, faults)
    monkeypatch.setattr(access, "withdraw", lambda ctx, source_id, _purpose, *, revision, reason: (
        travel.db.source_versions.__setitem__((ctx.tenant, source_id, revision + 1), {"usage": "HISTORICAL_ONLY"})))
    monkeypatch.setattr(live, "time", clock)
    monkeypatch.setattr(live, "UrllibSyncTransport", lambda: engine)
    measurement.stack = SimpleNamespace(engine=engine.control, wait_engine=lambda: engine.log.append("ready") or 0.0)

    def search(tenant, text):
        engine.log.append("search")
        [key] = [item["document"]["key"] for item in
                 (live.DELETE_TIMEOUT_DRILL, live.UPLOAD_TIMEOUT_DRILL, *live.UPLOAD_OUTCOME_DRILLS.values(),
                  live.METADATA_TIMEOUT_DRILL, live.PARSE_TIMEOUT_DRILL, live.PARSE_STATUS_DRILL,
                  *live.PARSE_OUTCOME_DRILLS.values(), *live.PARSE_INTERRUPTED_DRILLS.values(),
                  live.DATASET_LOST_DRILL, live.DATASET_PROVIDER_DRILL)
                 if item["query"] == text]
        states = {revision: row["index_state"] for (_, source_id, revision), row
                  in travel.db.committed_doc_syncs.items() if source_id == live.source_uuid(key)}
        gone = {revision for revision, value in states.items() if value in ("WITHDRAW_PENDING", "DELETED")}
        cited = {revision for revision, value in states.items() if value == "INDEXED" and not faults.get("never_found")}
        status = faults.get("status_after_withdrawal", "FOUND") if max(states) in gone else "FOUND"
        return {"status": status, "hits": [{"document": key, "revision": revision} for revision in sorted(
            cited | (gone if faults.get("cited_after_withdrawal") else set()))]}

    measurement.search = search
    if faults.get("resync_uploads_again"):
        official = ragflow_sync.sync_source_document

        def upload_again(session, scope, **kwargs):
            if (live.store_uuid("north"), kwargs["source_id"], 1) in travel.db.committed_doc_syncs:
                kwargs["ingestion_connector"].upload_document(
                    "ds-north", kwargs["document_payload"], operation_key=ragflow_sync.build_sync_operation_key(
                        tenant_id=live.store_uuid("north"), source_id=kwargs["source_id"], revision=1,
                        instance_id=live.SHARED_INSTANCE.instance_id, dataset_id="ds-north"))
            return official(session, scope, **kwargs)

        monkeypatch.setattr(ragflow_sync, "sync_source_document", upload_again)
    if faults.get("resync_parses_again"):
        resend = ragflow_sync.sync_source_document

        def parse_again(session, scope, **kwargs):
            row = travel.db.committed_doc_syncs.get((live.store_uuid("north"), kwargs["source_id"], 1))
            if row and row["index_state"] not in ("WITHDRAW_PENDING", "DELETED"):
                kwargs["ingestion_connector"].trigger_parse("ds-north", [row["ragflow_document_id"]])
            return resend(session, scope, **kwargs)

        monkeypatch.setattr(ragflow_sync, "sync_source_document", parse_again)
    for entry in ("withdraw", "retry_delete", "reconcile_index"):
        if entry in faults:
            monkeypatch.setattr(travel, entry, lambda *args, _call=getattr(travel, entry), _entry=entry, **kwargs: {
                **_call(*args, **kwargs), **faults[_entry]})
    result = getattr(measurement, name)()
    json.dumps(result)  # 必須能寫入證據檔
    return result, {check for check, ok in result["checks"].items() if not ok}, engine, travel


def sent(result):
    return {kind: row["sent"] for kind, row in result["request_counts"].items()}


DOCUMENTS = live.DOCUMENTS_PATH


def test_delete_timeout_drill_pauses_only_the_delete_request(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(tmp_path, monkeypatch, "drill_delete_timeout")
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.REAL_TIMEOUT
    # 停用在暫停前完成，刪除在暫停後送出；恢復後先查詢再重試。
    start = engine.log.index("pause")
    assert engine.log[start - 1:start + 6] == ["PATCH", "pause", "DELETE", "unpause", "ready", "search", "GET"]
    assert result["withdrawal"]["reason"] == "DELETE_UNKNOWN:TIMEOUT" and result["retry"]["reason"] == "OK"
    assert result["before_retry"]["remote"]["status"] == "SUCCEEDED" and not engine.docs
    assert result["unmeasured_branches"] == ["retry:REMOTE_DOCUMENT_ALREADY_ABSENT"]
    assert sent(result) == {f"PATCH {DOCUMENTS}/{{document}}": 2, f"DELETE {DOCUMENTS}": 2, f"GET {DOCUMENTS}?id": 1}
    assert travel.sync_record(DELETE_KEY)["index_state"] == "DELETED"


def test_delete_timeout_drill_accepts_delete_that_runs_after_recovery(tmp_path, monkeypatch):
    result, failed, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_delete_timeout", runs_late=True)
    assert not failed and result["retry"]["reason"] == "REMOTE_DOCUMENT_ALREADY_ABSENT"
    assert live.confirmed_absent(result["before_retry"]["remote"])
    assert result["unmeasured_branches"] == ["retry:OK"]


@pytest.mark.parametrize("faults,failed", [
    ({"never_found": True}, {"was_retrievable"}),
    ({"waits": 0.0}, {"delete_really_timed_out"}),
    ({"disable_rejected": True}, {"disabled_before_delete", "delete_really_timed_out", "retry_converged",
                                  "engine_document_gone"}),
    ({"withdraw": {"reason": "DISABLE_FAILED:TIMEOUT"}}, {"delete_really_timed_out"}),
    ({"withdraw": {"retryable": False}}, {"stayed_pending_and_retryable"}),
    ({"withdraw": {"index_state": "DELETED", "deleted": True}}, {"stayed_pending_and_retryable"}),
    ({"record": {"index_state": "INDEXED"}}, {"stayed_pending_and_retryable", "retry_converged"}),
    ({"cited_after_withdrawal": True}, {"zero_hits_before_retry", "zero_hits_after_retry"}),
    ({"status_after_withdrawal": "UNKNOWN"}, {"zero_hits_before_retry", "zero_hits_after_retry"}),
    ({"keeps_deleted": True}, {"retry_converged", "engine_document_gone"}),
    ({"keeps_deleted": True, "retry_delete": {"index_state": "DELETED", "deleted": True, "reason": "OK"}},
     {"retry_converged", "engine_document_gone"}),
    ({"retry_delete": {"reason": "REMOTE_DOCUMENT_NOT_CONFIRMED"}}, {"retry_converged"}),
])
def test_delete_timeout_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, engine, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_delete_timeout", **faults)
    assert actual == failed and result["result"] == "failed" and not engine.paused


def test_upload_timeout_drill_attaches_when_engine_received_the_file(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(tmp_path, monkeypatch, "drill_upload_timeout", runs_late=True)
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.REAL_TIMEOUT
    assert result["engine_received"] and result["unmeasured_branches"] == ["engine_did_not_receive"]
    assert result["uploaded_record"] == {"upload_state": "UNKNOWN", "index_state": "LAGGING"}
    assert result["requests"][0]["seconds"] == live.MEASURED_UPLOAD_TIMEOUT_SECONDS
    assert result["engine_documents_before"] == [{"ingestion_status": "UNSTART", "status_source": "ingestion_status"}]
    assert sent(result)[f"POST {DOCUMENTS}"] == 1 and result["engine_document_counts"] == [1, 1, 0]
    assert not engine.docs and travel.sync_record(UPLOAD_KEY)["index_state"] == "DELETED"


def test_upload_timeout_drill_stays_unknown_when_engine_never_received_it(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(tmp_path, monkeypatch, "drill_upload_timeout")
    assert result["result"] == "passed" and not failed
    assert not result["engine_received"] and result["unmeasured_branches"] == ["engine_received"]
    assert result["resync"]["sync_status"] == "UNKNOWN" and result["withdrawal"]["index_state"] == "WITHDRAW_PENDING"
    assert sent(result) == {f"POST {DOCUMENTS}": 1, f"GET {DOCUMENTS}?name": 2} and not engine.docs
    assert travel.sync_record(UPLOAD_KEY) == {"upload_state": "UNKNOWN", "index_state": "WITHDRAW_PENDING"}


@pytest.mark.parametrize("faults,failed", [
    ({"waits": 0.0}, {"upload_really_timed_out"}),
    ({"pause_ignored": True}, {"upload_really_timed_out", "committed_as_unknown"}),
    ({"record": {"upload_state": "UPLOADED"}}, {"committed_as_unknown", "resync_stayed_unknown"}),
    ({"resync_uploads_again": True}, {"upload_requested_once", "resync_stayed_unknown", "withdrawal_stayed_pending"}),
    ({"resync_uploads_again": True, "runs_late": True},
     {"engine_document_gone", "upload_requested_once", "at_most_one_engine_document"}),
    ({"withdraw": {"index_state": "DELETED", "deleted": True}}, {"withdrawal_stayed_pending"}),
    ({"cited_after_withdrawal": True}, {"zero_hits_after_withdrawal"}),
])
def test_upload_timeout_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, engine, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_upload_timeout", **faults)
    assert actual == failed and result["result"] == "failed" and not engine.paused


@pytest.mark.parametrize("name,entry", [
    ("drill_delete_timeout", "withdraw"), ("drill_upload_timeout", "sync"), ("drill_metadata_timeout", "sync"),
    ("drill_parse_timeout", "sync")])
def test_timeout_drills_always_resume_the_engine(tmp_path, monkeypatch, name, entry):
    official = getattr(OfflineTravel, entry)

    def broken(self, *args, **kwargs):
        official(self, *args, **kwargs)
        raise RuntimeError("量測中斷")

    engines = []
    monkeypatch.setattr(V110Engine, "control", lambda self, action, _service, _call=V110Engine.control: (
        engines.append(self), _call(self, action, _service)))
    monkeypatch.setattr(OfflineTravel, entry, broken)
    with pytest.raises(RuntimeError):
        run_timeout_drill(tmp_path, monkeypatch, name)
    assert engines and [item for item in engines[-1].log if item in ("pause", "unpause")] == ["pause", "unpause"]
    assert not engines[-1].paused


def test_upload_unknown_drill_covers_each_injected_outcome(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(tmp_path, monkeypatch, "drill_upload_unknown")
    assert result["result"] == "passed" and not failed
    assert result["evidence_kind"] == live.INJECTED and result["checked_count"] == 4
    rows = {row["document"]: row for row in result["rows"]}
    assert {key: (row["fault"], row["uploaded_record"]["upload_state"]) for key, row in rows.items()} == {
        LOST_KEY: ("response_discarded", "UNKNOWN"), DIRECT_KEY: ("response_discarded", "UNKNOWN"),
        INTERRUPTED_KEY: ("caller_interrupted", "DISPATCHING"), WITHHELD_KEY: ("request_withheld", "UNKNOWN")}
    assert {key: row["request_counts"][f"POST {DOCUMENTS}"] for key, row in rows.items()} == {
        LOST_KEY: {"attempted": 1, "sent": 1}, DIRECT_KEY: {"attempted": 1, "sent": 1},
        INTERRUPTED_KEY: {"attempted": 1, "sent": 1}, WITHHELD_KEY: {"attempted": 1, "sent": 0}}
    assert rows[LOST_KEY]["resync"]["hits"] == 1 and rows[INTERRUPTED_KEY]["resync"]["hits"] == 1
    assert "resync" not in rows[DIRECT_KEY] and rows[DIRECT_KEY]["withdrawal"]["index_state"] == "DELETED"
    assert travel.sync_record(WITHHELD_KEY) == {"upload_state": "UNKNOWN", "index_state": "WITHDRAW_PENDING"}
    assert "pause" not in engine.log and not engine.docs


LOST, DIRECT, INTERRUPTED, WITHHELD = live.UPLOAD_OUTCOME_DRILLS


@pytest.mark.parametrize("faults,failed", [
    # 引擎若對尚未解析的文件回報 CREATED，現行程式視為已排程而不觸發解析，文件會停住。
    ({"unparsed_status": "CREATED"}, {f"{name}.{check}" for name in (LOST, INTERRUPTED)
                                      for check in ("resync_triggered_parse", "resynced_document_cited")}),
    ({"parse_rejected": True}, {f"{name}.{check}" for name in (LOST, INTERRUPTED) for check in (
        "resync_attached_same_document", "resync_triggered_parse", "resynced_document_cited")}),
    ({"never_found": True}, {f"{name}.resynced_document_cited" for name in (LOST, INTERRUPTED)}),
    ({"record": {"upload_state": "UNKNOWN"}}, {f"{INTERRUPTED}.committed_state_as_expected", *(
        f"{name}.resync_attached_same_document" for name in (LOST, INTERRUPTED))}),
    ({"keeps_deleted": True}, {f"{name}.{check}" for name in (LOST, DIRECT, INTERRUPTED)
                               for check in ("withdrawal_deleted", "engine_document_gone")}),
    ({"withdraw": {"index_state": "DELETED", "deleted": True, "reason": "OK"}}, {f"{WITHHELD}.withdrawal_stayed_pending"}),
    ({"cited_after_withdrawal": True}, {f"{name}.zero_hits_after_withdrawal" for name in live.UPLOAD_OUTCOME_DRILLS}),
    ({"status_after_withdrawal": "UNKNOWN"},
     {f"{name}.zero_hits_after_withdrawal" for name in live.UPLOAD_OUTCOME_DRILLS}),
    ({"resync_uploads_again": True},
     {f"{name}.{check}" for name in (LOST, INTERRUPTED)
      for check in ("upload_requested_once", "at_most_one_engine_document", "engine_document_gone")}
     | {f"{WITHHELD}.{check}" for check in (
         "upload_requested_once", "resync_stayed_unknown", "withdrawal_stayed_pending")}),
])
def test_upload_unknown_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_upload_unknown", **faults)
    assert actual == failed and result["result"] == "failed"


def test_upload_unknown_drill_requires_the_engine_to_accept_the_file(tmp_path, monkeypatch):
    result, failed, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_upload_unknown", upload_rejected=True)
    assert result["result"] == "failed"
    for name in (LOST, DIRECT, INTERRUPTED):
        assert {f"{name}.fault_injected_as_declared", f"{name}.engine_receipt_as_expected"} <= failed


def test_upload_unknown_drill_requires_direct_withdrawal_to_look_up_the_name(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "NAME_QUERY_REQUEST", live.PARSE_REQUEST)
    _, failed, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_upload_unknown")
    assert failed == {f"{DIRECT}.withdrawal_found_document_by_name"}


@pytest.mark.parametrize("missing", live.UPLOAD_OUTCOME_DRILLS)
def test_upload_unknown_drill_requires_every_scenario(tmp_path, monkeypatch, missing):
    drills = {name: item for name, item in live.UPLOAD_OUTCOME_DRILLS.items() if name != missing}
    monkeypatch.setattr(live, "UPLOAD_OUTCOME_DRILLS", drills)
    result, failed, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_upload_unknown")
    assert failed == {"all_scenarios_checked"} and result["result"] == "failed"


# --- 更新中繼資料逾時與觸發解析結果不明 ---


METADATA_KEY = live.METADATA_TIMEOUT_DRILL["document"]["key"]
PARSE_KEY = live.PARSE_TIMEOUT_DRILL["document"]["key"]
PARSE = "POST /api/v1/datasets/{dataset}/chunks"
PATCH = f"PATCH {DOCUMENTS}/{{document}}"
PARSE_LOST, NOT_RECEIVED, SOURCE_WITHDRAWN = live.PARSE_OUTCOME_DRILLS
STUCK_RECORD = {"upload_state": "UPLOADED", "index_state": "LAGGING", "metadata_synced": True,
                "parse_state": "UNKNOWN", "parse_attempt": 1}


@pytest.mark.parametrize("applied", [False, True])
def test_metadata_timeout_drill_reuses_the_same_document(tmp_path, monkeypatch, applied):
    result, failed, engine, travel = run_timeout_drill(
        tmp_path, monkeypatch, "drill_metadata_timeout", runs_late=applied)
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.REAL_TIMEOUT
    start = engine.log.index("pause")
    assert engine.log[start - 1:start + 4] == ["POST", "pause", "PATCH", "unpause", "ready"]
    assert result["committed_record"] == {
        "upload_state": "UPLOADED", "index_state": "LAGGING", "metadata_synced": False,
        "parse_state": "NOT_REQUESTED", "parse_attempt": 0}
    assert result["engine_applied_timed_out_request"] is applied
    assert result["unmeasured_branches"] == [
        "engine_did_not_apply_metadata" if applied else "engine_applied_metadata"]
    assert sent(result) == {f"POST {DOCUMENTS}": 1, PATCH: 2, PARSE: 1, f"GET {DOCUMENTS}?id": 1}
    assert result["requests"][1]["seconds"] == live.SYNC_TIMEOUT_SECONDS
    assert not engine.docs and travel.sync_record(METADATA_KEY)["index_state"] == "DELETED"


@pytest.mark.parametrize("faults,failed", [
    ({"waits": 0.0}, {"metadata_really_timed_out"}),
    ({"pause_ignored": True}, {"metadata_really_timed_out", "committed_document_without_metadata"}),
    ({"record": {"metadata_synced": True}}, {"committed_document_without_metadata"}),
    ({"record": {"ragflow_document_id": "another"}},
     {"committed_document_without_metadata", "resync_kept_same_document"}),
    ({"resync_uploads_again": True}, {"upload_requested_once", "resync_kept_same_document", "document_removed"}),
    ({"resync_parses_again": True}, {"parse_requested_once"}),
    ({"parse_rejected": True}, {"resync_indexed_and_cited"}),
    ({"never_found": True}, {"resync_indexed_and_cited"}),
    ({"keeps_deleted": True}, {"document_removed"}),
    ({"cited_after_withdrawal": True}, {"document_removed"}),
    ({"status_after_withdrawal": "UNKNOWN"}, {"document_removed"}),
])
def test_metadata_timeout_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, engine, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_metadata_timeout", **faults)
    assert actual == failed and result["result"] == "failed" and not engine.paused


def test_parse_timeout_drill_converges_when_engine_received_the_request(tmp_path, monkeypatch):
    result, failed, engine, _ = run_timeout_drill(
        tmp_path, monkeypatch, "drill_parse_timeout", runs_late=True, after_parse=["RUNNING", "RUNNING", "COMPLETED"])
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.REAL_TIMEOUT
    assert result["committed_record"] == STUCK_RECORD
    assert result["engine_received"] and result["unmeasured_branches"] == ["engine_did_not_receive"]
    assert result["outcome"] == "converged" and "recovery" not in result and result["reconcile"] is None
    assert result["resyncs"][0]["sync_reason"] == "PARSE_ALREADY_DONE"
    assert sent(result)[PARSE] == 1 and not engine.docs


def test_parse_timeout_drill_reports_the_stuck_record_and_recovers_with_a_new_version(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(tmp_path, monkeypatch, "drill_parse_timeout")
    assert result["result"] == "passed" and not failed
    assert not result["engine_received"] and result["unmeasured_branches"] == ["engine_received"]
    # 通過只表示如實記錄停住，不表示已收斂。
    assert result["outcome"] == "stuck_unknown" and result["hits_after_resync"] == 0
    assert {row["sync_reason"] for row in result["resyncs"]} == {"PARSE_STATUS_UNCONFIRMED"}
    assert result["reconcile"]["parse_state"] == result["record_after_resync"]["parse_state"] == "UNKNOWN"
    assert [row["ingestion_status"] for row in result["ingestion_status_samples"]] == ["UNSTART"]
    assert result["ingestion_status_samples"][0]["last_seconds"] >= live.REQUEST_SETTLE_SECONDS
    assert sent(result) == {f"POST {DOCUMENTS}": 1, PATCH: 1, PARSE: 1, f"GET {DOCUMENTS}?id": 3}
    recovery = result["recovery"]
    assert recovery["removed_version"]["withdrawal"]["index_state"] == "DELETED"
    assert recovery["new_revision"] == 2 and recovery["record"]["index_state"] == "INDEXED"
    assert recovery["hits"] == 1 and recovery["superseded_hits"] == 0
    assert sent(recovery)[PARSE] == 1 and not engine.docs
    assert travel.sync_record(PARSE_KEY, 2)["index_state"] == "DELETED"


@pytest.mark.parametrize("faults,failed", [
    ({"waits": 0.0}, {"parse_really_timed_out"}),
    ({"pause_ignored": True}, {"parse_really_timed_out", "committed_as_unknown"}),
    ({"resync_parses_again": True}, {"resync_queried_engine_first", "parse_requested_once", "reported_as_stuck"}),
    ({"resync_uploads_again": True, "runs_late": True}, {
        "resync_queried_engine_first", "record_kept_same_document", "upload_requested_once", "document_removed"}),
    # 紀錄或對帳把停住寫成已收斂。
    ({"record": {"parse_state": "SCHEDULED"}}, {"committed_as_unknown", "reported_as_stuck"}),
    ({"reconcile_index": {"parse_state": "SCHEDULED"}}, {"reported_as_stuck"}),
    ({"record": {"parse_attempt": 2}}, {"committed_as_unknown", "parse_requested_once"}),
    ({"record": {"ragflow_document_id": "another"}}, {"record_kept_same_document"}),
    # 收件後沒有完成或不能引用。
    ({"runs_late": True, "after_parse": ["FAILED"]}, {"resync_converged_and_cited"}),
    ({"runs_late": True, "never_found": True}, {"resync_converged_and_cited"}),
    ({"runs_late": True, "keeps_deleted": True}, {"document_removed"}),
    # 恢復步驟無效。
    ({"never_found": True}, {"recovery_new_version_cited"}),
    ({"parse_rejected": True}, {"recovery_new_version_cited"}),
    ({"keeps_deleted": True}, {"recovery_removed_stuck_version", "recovery_document_removed"}),
    ({"cited_after_withdrawal": True}, {
        "recovery_removed_stuck_version", "recovery_new_version_cited", "recovery_document_removed"}),
])
def test_parse_timeout_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, engine, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_parse_timeout", **faults)
    assert actual == failed and result["result"] == "failed" and not engine.paused


def test_parse_unknown_drill_covers_each_injected_outcome(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(
        tmp_path, monkeypatch, "drill_parse_unknown", after_parse=["UNSTART", "CREATED", "RUNNING", "COMPLETED"])
    assert result["result"] == "passed" and not failed
    assert result["evidence_kind"] == live.INJECTED and result["checked_count"] == 3
    rows = {row["scenario"]: row for row in result["rows"]}
    assert {name: (row["fault"], row["outcome"], row["request_counts"][PARSE]) for name, row in rows.items()} == {
        PARSE_LOST: ("response_discarded", "converged", {"attempted": 1, "sent": 1}),
        NOT_RECEIVED: ("request_withheld", "stuck_unknown", {"attempted": 1, "sent": 0}),
        SOURCE_WITHDRAWN: ("request_withheld", "stuck_unknown", {"attempted": 1, "sent": 0})}
    assert all(row["committed_record"] == STUCK_RECORD for row in rows.values())
    assert rows[PARSE_LOST]["resyncs"][0]["sync_reason"] == "PARSE_ALREADY_RUNNING"
    assert result["unmeasured_branches"] == ["resync:PARSE_ALREADY_DONE"]
    assert {name: rows[name]["recovery"]["new_revision"] for name in (NOT_RECEIVED, SOURCE_WITHDRAWN)} == {
        NOT_RECEIVED: 2, SOURCE_WITHDRAWN: 3}
    assert "pause" not in engine.log and not engine.docs


@pytest.mark.parametrize("faults,failed", [
    ({"parse_rejected": True}, {f"{PARSE_LOST}.{check}" for check in (
        "fault_injected_as_declared", "engine_receipt_as_expected")}
     | {f"{name}.recovery_new_version_cited" for name in live.PARSE_OUTCOME_DRILLS}),
    # 引擎回報成功卻沒有開始解析，等同沒有收件。
    ({"after_parse": ["UNSTART"]}, {f"{PARSE_LOST}.engine_receipt_as_expected"}
     | {f"{name}.recovery_new_version_cited" for name in live.PARSE_OUTCOME_DRILLS}),
    ({"after_parse": ["FAILED"]}, {f"{PARSE_LOST}.resync_converged_and_cited"}
     | {f"{name}.recovery_new_version_cited" for name in (NOT_RECEIVED, SOURCE_WITHDRAWN)}),
    ({"resync_parses_again": True}, {f"{name}.{check}" for name in live.PARSE_OUTCOME_DRILLS
                                     for check in ("resync_queried_engine_first", "parse_requested_once")}
     | {f"{name}.reported_as_stuck" for name in (NOT_RECEIVED, SOURCE_WITHDRAWN)}),
    ({"withdraw": {"index_state": "WITHDRAW_PENDING", "deleted": False}}, {f"{PARSE_LOST}.document_removed"}
     | {f"{name}.{check}" for name in (NOT_RECEIVED, SOURCE_WITHDRAWN)
        for check in ("recovery_removed_stuck_version", "recovery_document_removed")}),
])
def test_parse_unknown_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_parse_unknown", **faults)
    assert actual == failed and result["result"] == "failed"


@pytest.mark.parametrize("missing", live.PARSE_OUTCOME_DRILLS)
def test_parse_unknown_drill_requires_every_scenario(tmp_path, monkeypatch, missing):
    monkeypatch.setattr(live, "PARSE_OUTCOME_DRILLS", {
        name: item for name, item in live.PARSE_OUTCOME_DRILLS.items() if name != missing})
    result, failed, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_parse_unknown")
    assert failed == {"all_scenarios_checked"} and result["result"] == "failed"


@pytest.mark.parametrize("faults,created,unmeasured", [
    ({"after_parse": ["CREATED", "CREATED", "SCHEDULED", "RUNNING", "COMPLETED"]},
     {"before_trigger": live.NOT_MEASURED, "after_trigger": "SAMPLED"}, ["before_trigger:CREATED"]),
    ({}, {"before_trigger": live.NOT_MEASURED, "after_trigger": live.NOT_MEASURED},
     ["before_trigger:CREATED", *(f"after_trigger:{name}" for name in live.PARSE_IN_PROGRESS)]),
    ({"unparsed_status": "CREATED", "after_parse": ["RUNNING", "COMPLETED"]},
     {"before_trigger": "SAMPLED", "after_trigger": live.NOT_MEASURED},
     ["after_trigger:CREATED", "after_trigger:SCHEDULED"]),
])
def test_parse_status_drill_reports_only_sampled_statuses(tmp_path, monkeypatch, faults, created, unmeasured):
    result, failed, engine, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_parse_status", **faults)
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.NO_FAULT
    assert result["created_status"] == created and result["unmeasured_branches"] == unmeasured
    assert [row["ingestion_status"] for row in result["samples"]["before_trigger"]] == [
        faults.get("unparsed_status", "UNSTART")]
    assert [row["ingestion_status"] for row in result["samples"]["after_trigger"]] == list(
        dict.fromkeys(faults.get("after_parse", ["COMPLETED"])))
    assert sent(result)[PARSE] == 1 and not engine.docs


@pytest.mark.parametrize("faults,failed", [
    ({"parse_rejected": True}, {"sampled_until_completed", "indexed_and_cited"}),
    ({"after_parse": ["RUNNING", "FAILED"]}, {"sampled_until_completed", "indexed_and_cited"}),
    ({"never_found": True}, {"indexed_and_cited"}),
    ({"keeps_deleted": True}, {"document_removed"}),
])
def test_parse_status_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_parse_status", **faults)
    assert actual == failed and result["result"] == "failed"


# --- 解析送出前後中斷 ---


AFTER_SEND, BEFORE_SEND = live.PARSE_INTERRUPTED_DRILLS


def test_parse_interrupted_drill_never_resends_the_parse(tmp_path, monkeypatch):
    result, failed, engine, _ = run_timeout_drill(
        tmp_path, monkeypatch, "drill_parse_interrupted", after_parse=["RUNNING", "RUNNING", "COMPLETED"])
    assert result["result"] == "passed" and not failed
    assert result["evidence_kind"] == live.INJECTED and result["checked_count"] == 2
    rows = {row["scenario"]: row for row in result["rows"]}
    assert {name: (row["fault"], row["outcome"], row["request_counts"][PARSE]) for name, row in rows.items()} == {
        AFTER_SEND: ("caller_interrupted", "converged", {"attempted": 1, "sent": 1}),
        BEFORE_SEND: ("caller_interrupted_before_send", "stuck_unknown", {"attempted": 1, "sent": 0})}
    for row in rows.values():
        assert row["first_sync"] is None and row["committed_record"] == {**STUCK_RECORD, "parse_state": "DISPATCHING"}
    recovery = rows[BEFORE_SEND]["recovery"]
    assert recovery["new_revision"] == 2 and recovery["hits"] == 1 and sent(recovery)[PARSE] == 1
    assert "pause" not in engine.log and not engine.docs


@pytest.mark.parametrize("faults,failed", [
    ({"record": {"parse_state": "UNKNOWN"}},
     {f"{name}.committed_as_dispatching" for name in live.PARSE_INTERRUPTED_DRILLS}
     | {f"{name}.recovery_new_version_cited" for name in live.PARSE_INTERRUPTED_DRILLS}
     | {f"{AFTER_SEND}.resync_converged_and_cited"}),
    ({"resync_parses_again": True}, {f"{name}.{check}" for name in live.PARSE_INTERRUPTED_DRILLS
                                     for check in ("resync_queried_engine_first", "parse_requested_once")}
     | {f"{BEFORE_SEND}.reported_as_stuck"}),
    ({"after_parse": ["FAILED"]},
     {f"{AFTER_SEND}.resync_converged_and_cited", f"{BEFORE_SEND}.recovery_new_version_cited"}),
])
def test_parse_interrupted_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_parse_interrupted", **faults)
    assert actual == failed and result["result"] == "failed"


@pytest.mark.parametrize("missing", live.PARSE_INTERRUPTED_DRILLS)
def test_parse_interrupted_drill_requires_every_scenario(tmp_path, monkeypatch, missing):
    monkeypatch.setattr(live, "PARSE_INTERRUPTED_DRILLS", {
        name: item for name, item in live.PARSE_INTERRUPTED_DRILLS.items() if name != missing})
    _, failed, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_parse_interrupted")
    assert failed == {"all_scenarios_checked"}


# --- 建立 dataset ---


CREATE = f"POST {live.DATASETS_PATH}"
LOST_DATASET_KEY = live.DATASET_LOST_DRILL["document"]["key"]


def assert_scored_datasets_untouched(result, engine, travel):
    """計分用的 dataset 還在，演練用的 dataset 與供應商已從引擎刪除、登記已停用，證據不含識別。"""
    assert engine.providers == {}
    assert set(engine.datasets) == {"ds-north", "ds-south"} and travel.datasets == {"north": "ds-north"}
    active = [key[2] for key, row in travel.db.datasets.items() if row["active"]]
    assert active == ["ds-north"] and not engine.paused
    assert not re.search(r"ds-(north|south|[0-9a-f]{32})", json.dumps(result))


def test_dataset_lookup_drill_records_the_renamed_duplicate(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_lookup")
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.NO_FAULT
    assert result["duplicate_outcome"] == "renamed"
    assert result["duplicate_create"]["returned_name"] == f"{live.DATASET_LOOKUP_NAME}(1)"
    assert result["unmeasured_branches"] == ["duplicate:rejected", "duplicate:same_name_created"]
    assert result["lookups"]["absent"]["reason"] == result["lookups"]["other_case"]["reason"] == "DATASET_NOT_FOUND"
    # 引擎不分大小寫而回傳一筆，連接器捨棄。
    assert [call.get("returned_rows") for call in result["requests"] if call["method"] == "GET"] == [
        0, 1, 1, 1, 1, 0, 1, 1, 1]
    assert result["cleanup"]["deleted_datasets"] == 2 and result["cleanup"]["deactivated_registrations"] == 0
    assert_scored_datasets_untouched(result, engine, travel)


@pytest.mark.parametrize("duplicate,outcome", [("rejected", "rejected"), ("same_name", "same_name_created")])
def test_dataset_lookup_drill_reports_other_duplicate_outcomes(tmp_path, monkeypatch, duplicate, outcome):
    result, failed, engine, travel = run_timeout_drill(
        tmp_path, monkeypatch, "drill_dataset_lookup", duplicate=duplicate)
    assert not failed and result["duplicate_outcome"] == outcome
    assert f"duplicate:{outcome}" not in result["unmeasured_branches"]
    ambiguous = outcome == "same_name_created"
    assert result["lookups"]["resolved_after_duplicate"]["reason"] == ("DATASET_NAME_AMBIGUOUS" if ambiguous else "OK")
    assert_scored_datasets_untouched(result, engine, travel)


@pytest.mark.parametrize("faults,failed", [
    ({"listed_model": "BAAI/bge-m3@default@Builtin"}, {"unique_match_resolved", "duplicate_never_resolved"}),
    ({"lookup_misses": True}, {"existing_name_found_once", "unique_match_resolved", "other_model_refused",
                               "duplicate_never_resolved", "renamed_duplicate_found_by_returned_name"}),
    ({"keeps_datasets": True}, {"datasets_removed"}),
])
def test_dataset_lookup_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_lookup", **faults)
    assert actual == failed and result["result"] == "failed"


def test_dataset_lookup_drill_never_returns_partial_matches(tmp_path, monkeypatch):
    result, failed, _, _ = run_timeout_drill(
        tmp_path, monkeypatch, "drill_dataset_lookup", matches_partial_name=True)
    assert not failed and "ragflow-live-south" not in json.dumps(result)


@pytest.mark.parametrize("created", [False, True])
def test_dataset_create_timeout_drill_follows_the_operating_steps(tmp_path, monkeypatch, created):
    result, failed, engine, travel = run_timeout_drill(
        tmp_path, monkeypatch, "drill_dataset_create_timeout", runs_late=created)
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.REAL_TIMEOUT
    assert engine.log[:5] == ["GET", "pause", "POST", "GET", "unpause"]
    assert result["create"]["reason"] == result["lookups"]["during_outage"]["reason"] == "TIMEOUT"
    assert result["engine_created"] is created
    assert result["unmeasured_branches"] == ["engine_did_not_create" if created else "engine_created"]
    if created:
        assert sent(result)[CREATE] == 1 and result["operator_create"] is None
    else:
        assert result["lookup_samples"][0]["last_seconds"] >= live.REQUEST_SETTLE_SECONDS
        assert sent(result)[CREATE] == 2 and result["operator_create"]["returned_name"] == live.DATASET_TIMEOUT_NAME
    assert_scored_datasets_untouched(result, engine, travel)


@pytest.mark.parametrize("faults,failed", [
    ({"waits": 0.0}, {"create_really_timed_out"}),
    ({"pause_ignored": True}, {"create_really_timed_out", "lookup_during_outage_unconfirmed"}),
    # 恢復後仍無法確認時，不得當成查無而再次建立。
    ({"lookup_fails": True}, {"lookup_confirmed_after_recovery", "resolved_after_recovery",
                              "create_requests_as_expected", "datasets_removed"}),
    ({"listed_model": "other@Builtin"}, {"resolved_after_recovery"}),
    ({"runs_late": True, "keeps_datasets": True}, {"datasets_removed"}),
])
def test_dataset_create_timeout_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, engine, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_create_timeout", **faults)
    assert actual == failed and result["result"] == "failed" and not engine.paused
    if "lookup_fails" in faults:
        assert sent(result)[CREATE] == 1 and result["operator_create"] is None


def test_dataset_create_lost_drill_registers_the_same_dataset_once(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_create_lost")
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.INJECTED
    assert result["create"] == {"status": "UNKNOWN", "reason": "TIMEOUT", "retryable": True, "http_status": None,
                                "returned_name": None, "returned_embedding_model": None}
    assert result["request_counts"][CREATE] == {"attempted": 1, "sent": 1} and result["hits"] == 1
    assert result["other_tenant_registration"] == {"error": "_FakeUniqueViolation", "registered": False}
    assert result["cleanup"]["deactivated_registrations"] == 1 and "pause" not in engine.log
    assert travel.row(LOST_DATASET_KEY)["dataset_id"] not in ("ds-north", "ds-south")
    assert_scored_datasets_untouched(result, engine, travel)


@pytest.mark.parametrize("faults,failed", [
    ({"never_found": True}, {"document_indexed_and_cited"}),
    ({"after_parse": ["FAILED"]}, {"document_indexed_and_cited"}),
    ({"keeps_deleted": True}, {"document_removed"}),
    ({"keeps_datasets": True}, {"datasets_removed"}),
])
def test_dataset_create_lost_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_create_lost", **faults)
    assert actual == failed and result["result"] == "failed"


def test_dataset_create_lost_drill_requires_the_database_to_refuse_other_tenants(tmp_path, monkeypatch):
    monkeypatch.setattr(OfflineTravel, "register", lambda self, tenant, dataset_id, _call=live.Travel.register: (
        _call(self, tenant, dataset_id) if tenant == "north" else None))
    result, failed, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_create_lost")
    assert failed == {"other_tenant_refused"} and result["result"] == "failed"


@pytest.mark.parametrize("faults", [
    {"listed_model": "other@Builtin"}, {"lookup_misses": True}, {"create_rejected": True}])
def test_dataset_create_lost_drill_never_registers_an_unresolved_dataset(tmp_path, monkeypatch, faults):
    registered = []
    monkeypatch.setattr(OfflineTravel, "register", lambda self, *args: registered.append(args))
    with pytest.raises(live.MeasurementError, match="無法接回 dataset"):
        run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_create_lost", **faults)
    assert not registered


@pytest.mark.parametrize("name,broken", [
    ("drill_dataset_lookup", "_answers"), ("drill_dataset_create_timeout", "_sample"),
    ("drill_dataset_create_lost", "_clear_version"), ("drill_dataset_provider_model", "_answers"),
    ("drill_dataset_provider_model", "_clear_version"), ("drill_dataset_provider_model", "_refused_before_sending")])
def test_dataset_drills_always_resume_the_engine_and_remove_their_datasets(tmp_path, monkeypatch, name, broken):
    def interrupted(*_args, **_kwargs):
        raise RuntimeError("量測中斷")

    engines, travels = [], []
    monkeypatch.setattr(V110Engine, "__init__", lambda self, *args, _call=V110Engine.__init__, **kwargs: (
        engines.append(self), _call(self, *args, **kwargs))[1])
    monkeypatch.setattr(OfflineTravel, "__init__", lambda self, *args, _call=OfflineTravel.__init__: (
        travels.append(self), _call(self, *args))[1])
    monkeypatch.setattr(live.Measurement, broken, interrupted)
    with pytest.raises(RuntimeError, match="量測中斷"):
        run_timeout_drill(tmp_path, monkeypatch, name, runs_late=True)
    assert_scored_datasets_untouched({}, engines[0], travels[0])
    assert not engines[0].docs


PROVIDER_MODEL = "BAAI/bge-m3@travel-drill@OpenAI-API-Compatible"
PROVIDER_DEFAULT_MODEL = "BAAI/bge-m3@default@OpenAI-API-Compatible"
PROVIDER_SHORT_MODEL = "BAAI/bge-m3@OpenAI-API-Compatible"


def test_dataset_provider_drill_resolves_only_the_full_model_name(tmp_path, monkeypatch):
    result, failed, engine, travel = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_provider_model")
    assert result["result"] == "passed" and not failed and result["evidence_kind"] == live.INJECTED
    assert result["model_names"] == {
        "full": {"requested": PROVIDER_MODEL, "create_response": [PROVIDER_MODEL], "listed": [PROVIDER_MODEL]},
        "without_instance": {"requested": PROVIDER_SHORT_MODEL, "create_response": PROVIDER_SHORT_MODEL,
                             "listed": [PROVIDER_DEFAULT_MODEL]}}
    assert {label: item["reason"] for label, item in result["refused"].items()} == {
        **dict.fromkeys(("other_instance", "other_provider", "builtin_provider", "other_model",
                         "without_instance_other_instance"), "EMBEDDING_MODEL_MISMATCH"),
        "not_empty": "DATASET_NOT_EMPTY"}
    assert result["request_counts"][CREATE] == {"attempted": 1, "sent": 1} and result["hits"] == 1
    assert result["cleanup"]["deleted_datasets"] == 2 and result["cleanup"]["provider_removed"]
    [registered] = [row for key, row in travel.db.datasets.items() if key[2] != "ds-north"]
    assert registered["embedding_model"] == PROVIDER_MODEL and not registered["active"]
    assert_scored_datasets_untouched(result, engine, travel)


@pytest.mark.parametrize("faults,failed", [
    ({"never_found": True}, {"document_indexed_and_cited"}),
    ({"after_parse": ["FAILED"]}, {"document_indexed_and_cited"}),
    ({"counts_no_documents": True}, {"nonempty_dataset_refused"}),
    ({"lists_requested_name": True}, {"short_name_listed_with_default_instance",
                                      "short_name_dataset_resolved_only_by_full_name"}),
    ({"keeps_deleted": True}, {"document_removed"}),
    ({"keeps_provider": True}, {"provider_removed"}),
])
def test_dataset_provider_drill_rejects_each_defect(tmp_path, monkeypatch, faults, failed):
    result, actual, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_provider_model", **faults)
    assert actual == failed and result["result"] == "failed"


def test_dataset_provider_drill_detects_a_connector_that_ignores_the_instance(tmp_path, monkeypatch):
    def ignores_instance(self, name, *, embedding_model):
        model, *_, provider = embedding_model.split("@")
        [row] = self.find_datasets_by_name(name).data["datasets"]
        listed, *_, listed_provider = row["embedding_model"].split("@")
        same = (model, provider) == (listed, listed_provider) and not row["document_count"]
        return SyncOperationResult("SUCCEEDED", "OK", False, data={"dataset_id": row["dataset_id"]}) if same \
            else SyncOperationResult("FAILED", "DATASET_NOT_EMPTY" if row["document_count"]
                                          else "EMBEDDING_MODEL_MISMATCH", False)

    monkeypatch.setattr(live.RagflowIngestionConnector, "resolve_created_dataset", ignores_instance)
    _, failed, _, _ = run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_provider_model")
    assert failed == {"other_instance_refused", "short_name_refused_before_sending",
                      "short_name_dataset_resolved_only_by_full_name"}


@pytest.mark.parametrize("faults,message", [
    ({"listed_model": PROVIDER_DEFAULT_MODEL}, "無法接回 dataset"), ({"create_rejected": True}, "無法接回 dataset"),
    ({"instance_rejected": "default"}, "引擎管理操作失敗")])
def test_dataset_provider_drill_failure_registers_nothing_and_cleans_up(tmp_path, monkeypatch, faults, message):
    registered, engines = [], []
    monkeypatch.setattr(OfflineTravel, "register", lambda self, *args: registered.append(args))
    monkeypatch.setattr(V110Engine, "__init__", lambda self, *args, _call=V110Engine.__init__, **kwargs: (
        engines.append(self), _call(self, *args, **kwargs))[1])
    with pytest.raises(live.MeasurementError, match=message):
        run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_provider_model", **faults)
    assert not registered and engines[0].providers == {} and set(engines[0].datasets) == {"ds-north", "ds-south"}


def test_dataset_provider_drill_never_touches_an_existing_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(live.Travel, "provider_registered", lambda self: True)
    monkeypatch.setattr(live.Travel, "remove_provider", lambda self: pytest.fail("不得移除"))
    with pytest.raises(live.MeasurementError, match="供應商已存在"):
        run_timeout_drill(tmp_path, monkeypatch, "drill_dataset_provider_model")


def test_sync_record_and_index_reconcile_read_committed_state(tmp_path, corpus, monkeypatch):
    travel = offline_travel(tmp_path, corpus)
    queries = []
    conn = SimpleNamespace(execute=lambda sql, params: queries.append((sql, params)) or SimpleNamespace(
        fetchone=lambda: ("UNKNOWN", 1)))
    travel.command = lambda tenant: nullcontext((SimpleNamespace(conn=conn, tenant=tenant), None))
    assert travel.sync_record(PARSE_KEY, 2, ("parse_state", "parse_attempt")) == {
        "parse_state": "UNKNOWN", "parse_attempt": 1}
    assert queries[0][0].startswith("SELECT parse_state, parse_attempt FROM ragflow_document_sync")
    assert queries[0][1] == ("north", live.source_uuid(PARSE_KEY), 2)

    secret = travel.state.secrets()["MYSQL_PASSWORD"]
    reconciled = []

    def pending(_session, scope, **kwargs):
        reconciled.append(kwargs)
        return {"status": "SUCCEEDED", "reason": f"{secret} {kwargs['revision']} {kwargs['ingestion_connector']}",
                "retryable": True, "index_state": "PENDING", "parse_state": "UNKNOWN", "parse_attempt": 1,
                "ragflow_document_id": "hidden"}

    monkeypatch.setattr(ragflow_sync, "reconcile_document_index", pending)
    assert travel.reconcile_index(PARSE_KEY) == {
        "status": "SUCCEEDED", "index_state": "PENDING", "parse_state": "UNKNOWN", "parse_attempt": 1,
        "retryable": True, "reason": "[REDACTED] 1 connector:north"}
    assert len(reconciled) == 1 and reconciled[0]["require_index_change"] is False
    assert reconciled[0].get("on_index_change") is None


def test_ingest_polling_explicitly_excludes_automatic_question_bank(tmp_path, corpus, monkeypatch):
    travel = offline_travel(tmp_path, corpus)
    travel.datasets = {"north": "ds"}
    travel._record_and_approve = lambda *_args: "approval"
    monkeypatch.setattr(ragflow_sync, "sync_source_document", lambda *_args, **kwargs: {
        "status": "SUCCEEDED", "upload_state": "UPLOADED", "reason": "OK", "ragflow_document_id": "doc"})
    reconciled = []

    def indexed(_session, scope, **kwargs):
        reconciled.append(kwargs)
        return {"index_state": "INDEXED"}

    monkeypatch.setattr(ragflow_sync, "reconcile_document_index", indexed)
    assert travel.ingest(travel.documents["north/parking"])["index_state"] == "INDEXED"
    assert len(reconciled) == 1 and reconciled[0]["require_index_change"] is False
    assert reconciled[0].get("on_index_change") is None


def test_fault_transport_acts_once_and_records_no_sensitive_values(monkeypatch):
    answers = iter([SyncHttpResponse(200, b'{"code": 0, "data": [{"id": "secret-doc"}]}'),
                    SyncHttpResponse(200, b'{"code": 102, "message": "secret-message"}'), SyncHttpResponse(502, b"<html>")])
    inner = SimpleNamespace(send=lambda _request: next(answers))
    monkeypatch.setattr(live, "UrllibSyncTransport", lambda: inner)
    transport = live.SyncFaultTransport(live.UPLOAD_REQUEST, "response_discarded",
                                        live.INJECTED_FAULTS["response_discarded"])

    def request(method, path):
        return SyncHttpRequest(method, f"{live.SHARED_INSTANCE.base_url}/api/v1/datasets/secret-ds{path}",
                               {"Authorization": "Bearer secret-key"}, b"secret-body", 1.0)

    with pytest.raises(TimeoutError):
        transport.send(request("POST", "/documents"))
    assert transport.send(request("POST", "/documents")).status_code == 200
    assert transport.send(request("PATCH", "/documents/secret-doc")).status_code == 502
    evidence = transport.evidence()
    assert "secret" not in json.dumps(evidence) and transport.faults() == ["response_discarded"]
    assert [(call["method"], call["path"], call["sent"], call.get("code"), call.get("error"))
            for call in evidence["requests"]] == [
        ("POST", DOCUMENTS, True, 0, "TimeoutError"), ("POST", DOCUMENTS, True, 102, None),
        ("PATCH", f"{DOCUMENTS}/{{document}}", True, None, None)]
    assert evidence["request_counts"][f"POST {DOCUMENTS}"] == {"attempted": 2, "sent": 2}
    assert live.request_kind(request("GET", "/documents?name=secret&page_size=1"))[1] == f"{DOCUMENTS}?name&page_size"
    assert live.request_kind(request("POST", "/chunks")) == live.PARSE_REQUEST


def test_travel_builds_drill_connectors_with_the_official_factory(tmp_path, corpus, monkeypatch):
    travel = OfflineTravel(state(tmp_path), corpus, {})
    calls = []
    monkeypatch.setattr(ragflow_sync, "create_ingestion_connector", lambda _ctx, **kwargs: calls.append(kwargs))
    marker = object()
    travel.connector("north")
    travel.connector("north", transport=marker, upload_timeout_seconds=live.MEASURED_UPLOAD_TIMEOUT_SECONDS)
    assert [call["timeout_seconds"] for call in calls] == [30.0, 30.0]
    assert "upload_timeout_seconds" not in calls[0] and calls[1]["upload_timeout_seconds"] == 10.0
    assert isinstance(calls[0]["transport"], live.UrllibSyncTransport) and calls[1]["transport"] is marker


def test_overall_result_requires_every_drill():
    passed = {name: {"result": "passed"} for name in live.REQUIRED_RESULTS}
    assert {"drill-update", "drill-withdrawal-timeout", "drill-rejected-upload", "drill-delete-timeout",
            "drill-upload-timeout", "drill-upload-unknown", "drill-metadata-timeout", "drill-parse-timeout",
            "drill-parse-unknown", "drill-parse-status", "drill-parse-interrupted", "drill-dataset-lookup",
            "drill-dataset-create-timeout", "drill-dataset-create-lost",
            "drill-dataset-provider-model"} <= set(live.REQUIRED_RESULTS)
    assert len(live.REQUIRED_RESULTS) == len(set(live.REQUIRED_RESULTS)) == 21
    assert live.overall_result(passed) == {
        "result": "passed", "outcome": {name: "passed" for name in live.REQUIRED_RESULTS}, "not_measured": []}
    for name in live.REQUIRED_RESULTS:
        assert live.overall_result({**passed, name: {"result": "failed"}})["result"] == "failed"
        missing = live.overall_result({key: value for key, value in passed.items() if key != name})
        assert missing["result"] == "failed" and missing["outcome"][name] == "not_executed"
    skipped = live.overall_result({**passed, "drill-rejected-upload": {"result": live.NOT_MEASURED}})
    assert skipped["result"] == "failed" and skipped["not_measured"] == ["drill-rejected-upload"]


def test_new_drills_run_after_scored_phases_and_before_restore(tmp_path):
    measurement = live.Measurement(state(tmp_path))
    order = []
    for name in ("score", "repeat_latency", "isolation", "drill_update", "drill_withdrawal", "drill_outage",
                 "drill_withdrawal_timeout", "drill_rejected_upload", "drill_delete_timeout",
                 "drill_upload_timeout", "drill_upload_unknown", "drill_metadata_timeout", "drill_parse_timeout",
                 "drill_parse_unknown", "drill_parse_status", "drill_parse_interrupted", "drill_dataset_lookup",
                 "drill_dataset_create_timeout", "drill_dataset_create_lost", "drill_dataset_provider_model",
                 "drill_restore"):
        setattr(measurement, name, lambda *_args, _name=name: order.append(_name) or live.verdict({"ok": True}))
    measurement.drill_upload_timeout = lambda: order.append("drill_upload_timeout") or live.verdict(
        {"ok": True}, unmeasured_branches=["engine_received"])
    measurement.ingest_all = lambda: {**live.verdict({"ok": True}), "indexed": 1}
    measurement._container_states = dict
    measurement._disk_used = lambda _started: 0.0
    results = {}
    measurement._run_phases(results, {}, None, 0.0)
    assert order[:3] == ["score", "repeat_latency", "isolation"] and order[-1] == "drill_restore"
    assert order[-15:-1] == ["drill_withdrawal_timeout", "drill_rejected_upload", "drill_delete_timeout",
                             "drill_upload_timeout", "drill_upload_unknown", "drill_metadata_timeout",
                             "drill_parse_timeout", "drill_parse_unknown", "drill_parse_status",
                             "drill_parse_interrupted", "drill_dataset_lookup", "drill_dataset_create_timeout",
                             "drill_dataset_create_lost", "drill_dataset_provider_model"]
    assert live.overall_result(results)["result"] == "passed"
    # 沒有出現的分支要能在 measurement.json 的步驟紀錄直接看到。
    assert {row["step"]: row["unmeasured_branches"] for row in measurement.steps if "unmeasured_branches" in row} == {
        "drill-upload-timeout": ["engine_received"]}


def test_supplementary_documents_stay_out_of_the_corpus(tmp_path, corpus):
    measurement = live.Measurement(state(tmp_path))
    known = {item["key"] for item in corpus["documents"]}
    extra = {item["key"]: item for item in live.SUPPLEMENTARY_DOCUMENTS}
    assert TIMEOUT_DOCUMENT in extra and live.REJECTED_UPLOAD_DOCUMENT["key"] in extra and not known & set(extra)
    assert set(measurement.revisions) == known
    assert set(measurement.travel.documents) == known | set(extra)
    for key, document in extra.items():
        assert measurement.travel.key_by_source[live.source_uuid(key)] == key
        assert live.build_document(document) == live.build_document(deepcopy(document))
        assert document["format"] in live.CONTENT_TYPES

    source = SimpleNamespace(mapping=SimpleNamespace(source={"id": live.source_uuid(TIMEOUT_DOCUMENT)}), revision=1,
                             similarity=0.5, term_similarity=0.5, vector_similarity=0.5, chunk_text="x",
                             chunk_hash="h")
    outcome = SimpleNamespace(status="FOUND", reason_code=None, retryable=False, fallback_used=False,
                              isolation_breach=False, latency_ms=1.0, http_status=200, verified_citations=[source],
                              rejected_chunks=[])
    described = measurement.travel.describe(outcome, SimpleNamespace(calls=[]))
    assert live.hits_for(described, TIMEOUT_DOCUMENT) == 1 and live.foreign_hits(described, "north") == 0


def offline_travel(tmp_path, corpus):
    travel = live.Travel(state(tmp_path), corpus)
    travel.stores = {tenant: {"store": live.store_uuid(tenant)} for tenant in ("north", "south")}
    travel.session = SimpleNamespace(switch=lambda store: store)
    travel.connector = lambda tenant: f"connector:{tenant}"
    return travel


def test_withdraw_and_retry_use_the_official_entry_points(tmp_path, corpus, monkeypatch):
    from services.source_context import ragflow_sync

    travel = offline_travel(tmp_path, corpus)
    secret = travel.state.secrets()["MYSQL_PASSWORD"]
    calls = []

    def official(name, **extra):
        def call(session, scope, **kwargs):
            calls.append((name, scope, kwargs))
            return {"index_state": "WITHDRAW_PENDING", "deleted": False, "retryable": True, **extra,
                    "reason": f"DISABLE_FAILED:{secret} at 172.30.93.2:9380 for {'0a' * 16}"}
        return call

    monkeypatch.setattr(ragflow_sync, "withdraw_source_document", official("withdraw", revoked=True))
    monkeypatch.setattr(ragflow_sync, "retry_pending_delete", official("retry"))
    receipts = [travel.withdraw("north/parking"),
                travel.withdraw("north/parking", 1, withdraw_governance=False), travel.retry_delete("north/parking")]
    assert {item["reason"] for item in receipts} == {"DISABLE_FAILED:[REDACTED] at [ADDRESS] for [ID]"}
    assert [(name, kwargs.get("withdraw_governance")) for name, _, kwargs in calls] == [
        ("withdraw", True), ("withdraw", False), ("retry", None)]
    assert all(kwargs["require_index_change"] is False and kwargs.get("on_index_change") is None
               for name, _, kwargs in calls if name == "withdraw")
    assert all(scope == live.store_uuid("north") and kwargs["revision"] == 1
               and kwargs["source_id"] == live.source_uuid("north/parking")
               and kwargs["ingestion_connector"] == "connector:north" for _, scope, kwargs in calls)


def test_ingest_records_the_engine_rejection_without_secrets(tmp_path, corpus, monkeypatch):
    from services.source_context import ragflow_sync

    travel = offline_travel(tmp_path, corpus)
    secret = travel.state.secrets()["MYSQL_PASSWORD"]
    sent = []
    travel.datasets = {"north": "ds"}
    travel._record_and_approve = lambda *_args: "approval"
    monkeypatch.setattr(ragflow_sync, "sync_source_document", lambda *_args, **kwargs: sent.append(kwargs) or {
        "status": "FAILED", "reason": f"{secret}: {live.UNSUPPORTED_FILE_MESSAGE}", "upload_state": "FAILED",
        "index_state": "FAILED"})
    row = travel.ingest(live.REJECTED_UPLOAD_DOCUMENT)
    assert row["upload_state"] == "FAILED" and row["sync_reason"] == f"[REDACTED]: {live.UNSUPPORTED_FILE_MESSAGE}"
    assert sent[0]["document_payload"].document_name.endswith(".bin")


def container_event(at, service, action, **attributes):
    return {"timeNano": int(datetime.fromisoformat(at).timestamp() * 1e9), "Action": action, "Actor": {"Attributes": {
        "com.docker.compose.project": live.SHARED_INSTANCE.project, "com.docker.compose.service": service, **attributes}}}


def test_restart_report_keeps_log_lines_of_each_exit():
    events = [
        container_event("2026-12-24T00:00:09+00:00", "opensearch", "health_status: healthy"),
        container_event("2026-12-24T00:00:02+00:00", "ragflow-api", "die", exitCode="1"),
        container_event("2026-12-24T00:00:05+00:00", "ragflow-api", "die", exitCode="1"),
        container_event("2026-12-24T00:00:20+00:00", "ragflow-api", "die", exitCode="137"),
        container_event("2026-12-24T00:00:03+00:00", "ragflow-api", "die", exitCode="9",
                        **{"com.docker.compose.project": "other"}),
    ]
    log = "\n".join((
        "2026-12-24T00:00:01.000000001Z first start",
        "2026-12-24T00:00:02.010000000Z refused top-secret",
        "goroutine 1",
        "2026-12-24T00:00:04.900000000Z second start",
        "2026-12-24T00:00:30.000000000Z running",
    ))
    report = live.restart_report(events, log, 3, ["top-secret"], project=live.SHARED_INSTANCE.project)
    assert report["restart_count"] == report["observed_exits"] == 3
    assert report["exits_before_opensearch_healthy"] == 2
    texts = [[line.split(" ", 1)[1] for line in row["last_lines"]] for row in report["exits"]]
    assert texts == [["first start", "refused [REDACTED]", "goroutine 1"], ["second start"], []]
    assert [row.get("exit_code") for row in report["timeline"]] == ["1", "1", None, "137"]


def test_restart_report_without_healthy_document_engine_counts_every_exit():
    events = [container_event("2026-12-24T00:00:02+00:00", "ragflow-api", "die", exitCode="1")]
    report = live.restart_report(events, "", 1, [], project=live.SHARED_INSTANCE.project)
    assert report["opensearch_healthy_at"] is None and report["exits_before_opensearch_healthy"] == 1


@pytest.mark.parametrize("stdout,code,resolved,connected", [
    ("0.000000 0.000000", 6, False, False), ("0.004 0.000000", 28, True, False), ("0.004 0.012", 0, True, True),
    ("0.004 0.012", 35, True, True), ("", 126, False, False)])
def test_connect_probe_separates_name_lookup_from_connection(monkeypatch, stdout, code, resolved, connected):
    monkeypatch.setattr(live.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=stdout, returncode=code))
    assert live.connect_probe("https://example.invalid/") == {
        "name_resolved": resolved, "connected": connected, "curl_exit_code": code}


def test_failed_step_is_recorded_without_secret(tmp_path):
    measurement = live.Measurement(state(tmp_path))
    secret = measurement.state.secrets()["MYSQL_PASSWORD"]
    with measurement.step("sample"):
        raise RuntimeError(f"denied {secret}")
    row = measurement.steps[0]
    assert row["status"] == "failed" and secret not in row["error"] and "[REDACTED]" in row["error"]


# --- 秘密 ---


def test_secrets_are_fresh_private_and_never_written_as_evidence(tmp_path):
    first = state(tmp_path)
    assert first.secrets() != live.generate_secrets()
    assert first.secrets_path.stat().st_mode & 0o077 == 0
    assert first.env_path.stat().st_mode & 0o077 == 0
    first.add_secret("RAGFLOW_API_KEY", "ragflow-" + "k" * 30)
    for value in first.secret_values():
        with pytest.raises(live.MeasurementError):
            first.write("leak.json", {"nested": [value]})
    assert not (first.evidence / "leak.json").exists()


def test_engine_keys_decode_to_32_bytes():
    values = live.generate_secrets()
    assert len(b64decode(values["RAGFLOW_CONNECTOR_KEY"], validate=True)) == 32
    assert not any(name.startswith("RAGFLOW_CRYPTO") for name in values)


def test_scan_removes_leaked_file_and_fails(tmp_path):
    current = state(tmp_path)
    current.write("clean.json", {"ok": True})
    (current.evidence / "dirty.json").write_text(current.secrets()["KVROCKS_PASSWORD"], encoding="utf-8")
    assert live.command_scan(current, None) == 1
    assert not (current.evidence / "dirty.json").exists()
    assert json.loads((current.evidence / "secret-scan.json").read_text())["leaked_files"] == ["dirty.json"]


def test_redact_covers_unknown_engine_keys():
    assert live.redact("key ragflow-" + "a" * 40, []) == "key [REDACTED]"


# --- 部署設定與 workflow ---


def test_images_are_pinned_and_overlay_does_not_replace_engine_images():
    overlay = live.OVERLAY_COMPOSE.read_text(encoding="utf-8")
    model = live.load_json(live.MODEL_PATH)
    assert validate_compose_file_pins(overlay) == [model["server_image"]]
    validate_compose_file_pins(live.SUPPORT_COMPOSE.read_text(encoding="utf-8"))
    base = validate_compose_file_pins(live.BASE_COMPOSE.read_text(encoding="utf-8"))
    assert set(live.expected_images().values()) < set(base)
    assert live.expected_images()["ragflow-server"].endswith(holdout.PINNED_ENGINE_IMAGE_DIGEST)
    assert all(re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) for item in model["files"])


def test_measurement_uses_only_the_published_port():
    base = live.BASE_COMPOSE.read_text(encoding="utf-8")
    assert '"127.0.0.1:${RAGFLOW_HTTP_PORT:-9380}:9380"' in base 
    assert live.SHARED_INSTANCE.base_url == "http://127.0.0.1:9380"
    overlay = live.OVERLAY_COMPOSE.read_text(encoding="utf-8")
    assert "ipv4_address" not in overlay and "ports:" not in overlay and "ragflow-host" not in overlay


NO_MASQUERADE = {"com.docker.network.bridge.enable_ip_masquerade": "false"}


def network_facts():
    internal = {"internal": True, "options": {}}
    services = {name: {"networks": {"ragflow-internal": internal}, "published": []} for name in ("mysql", "tei")}
    services["ragflow-api"] = {
        "networks": {"ragflow-internal": internal, "ragflow-host": {"internal": False, "options": NO_MASQUERADE}},
        "published": ["127.0.0.1:9380->9380/tcp"]}
    egress = {"targets": {name: {"host": {"connected": True, "name_resolved": True},
                                 "container": {"connected": False, "name_resolved": False}}
                          for name in live.EGRESS_TARGETS}, "container_to_internal_service": {"connected": True}}
    return True, services, egress


@pytest.mark.parametrize("change,failed", [
    (lambda r, s, e: None, set()),
    (lambda r, s, e: s["mysql"]["networks"].update(s["ragflow-api"]["networks"]), {"only_api_joins_host_network"}),
    (lambda r, s, e: s["ragflow-api"]["networks"]["ragflow-host"].update(options={}), {"host_network_has_no_masquerade"}),
    (lambda r, s, e: s["mysql"].update(published=["127.0.0.1:3306->3306/tcp"]), {"only_api_publishes_loopback_port"}),
    (lambda r, s, e: s["ragflow-api"].update(published=["0.0.0.0:9380->9380/tcp"]), {"only_api_publishes_loopback_port"}),
    (lambda r, s, e: e["targets"]["cloud_metadata"]["container"].update(connected=True), {"container_cannot_connect_out"}),
    (lambda r, s, e: e["targets"]["public_name"]["container"].update(name_resolved=True),
     {"container_cannot_resolve_public_name"}),
    (lambda r, s, e: e["targets"]["public_address"]["host"].update(connected=False), {"egress_probe_is_valid"}),
    (lambda r, s, e: e["container_to_internal_service"].update(connected=False), {"egress_probe_is_valid"}),
])
def test_network_checks_reject_each_exposure(change, failed):
    reachable, services, egress = network_facts()
    change(reachable, services, egress)
    checks = live.network_checks(reachable, services, egress, live.SHARED_INSTANCE)
    assert {name for name, ok in checks.items() if not ok} == failed
    assert not live.network_checks(False, services, egress, live.SHARED_INSTANCE)["published_port_reachable"]


def api_container(*extra):
    """docker inspect 的 ragflow-api 與另一個服務。值都是合成秘密，不得出現在證據。"""
    values = {"RAGFLOW_CONNECTOR_KEY": "synthetic-key==", "MYSQL_PASSWORD": "synthetic-password"}
    env = [*(f"{name}={value}" for name, value in values.items()), *extra]
    return [{"Config": {"Labels": {"com.docker.compose.service": name}, "Env": items}}
            for name, items in (("mysql", ["RAGFLOW_CRYPTO_OF_ANOTHER_SERVICE=synthetic"]), ("ragflow-api", env))]


@pytest.mark.parametrize("extra", [
    (), ("RAGFLOW_CRYPTO_ENABLED=synthetic",), ("RAGFLOW_CRYPTO_ALGORITHM=synthetic",),
    ("RAGFLOW_CRYPTO_KEY=synthetic=",), ("RAGFLOW_CRYPTO_KEY=",)])
def test_environment_report_names_unread_settings_without_values(monkeypatch, extra):
    monkeypatch.setattr(live, "project_containers", lambda _project: api_container(*extra))
    report = live.environment_report("ragflow-live")
    assert report["checks"] == {"api_has_no_ragflow_crypto_setting": not extra, "api_has_the_effective_key_setting": True}
    assert report["result"] == ("failed" if extra else "passed")
    assert report["variable_names"] == sorted(
        ["MYSQL_PASSWORD", "RAGFLOW_CONNECTOR_KEY", *(item.split("=")[0] for item in extra)])
    assert "synthetic" not in json.dumps(report)


def test_environment_report_fails_when_the_environment_was_not_read(monkeypatch):
    rows = api_container()
    rows[1]["Config"]["Env"] = ["PATH=/usr/bin"]
    monkeypatch.setattr(live, "project_containers", lambda _project: rows)
    report = live.environment_report("ragflow-live")
    assert report["result"] == "failed" and not report["checks"]["api_has_the_effective_key_setting"]


DEDICATED_PORTS = {instance.slug: instance.port for instance in live.DEPLOYMENTS["dedicated"].values()}


def resolved_config(engine, *, tenant=None, port="9380"):
    service = live.DOC_ENGINE_SERVICES[engine]
    suffix = tenant or engine
    return {
        "services": ["mysql", "ragflow-api", service],
        "api_depends_on": {"opensearch": {"condition": "service_healthy", "required": False}} if engine == "opensearch" else {},
        "service_networks": {"mysql": ["ragflow-internal"], service: ["ragflow-internal"],
                             "ragflow-api": ["ragflow-host", "ragflow-internal"]},
        "published": {"ragflow-api": [f"127.0.0.1:{port}->9380"]},
        "networks": {"ragflow-internal": {"name": f"ragflow-net-{suffix}"}, "ragflow-host": {"name": f"ragflow-host-{suffix}"}},
    }


@pytest.mark.parametrize("change,failed", [
    (lambda p, t: None, set()),
    (lambda p, t: p["infinity"]["services"].append("opensearch"), {"each_profile_resolves_only_its_engine"}),
    (lambda p, t: p["opensearch"]["api_depends_on"].clear(), {"opensearch_dependency_is_healthy_and_optional"}),
    (lambda p, t: p["elasticsearch"]["api_depends_on"].update(opensearch={"condition": "service_healthy", "required": True}),
     {"opensearch_dependency_is_healthy_and_optional"}),
    (lambda p, t: p["opensearch"]["service_networks"].update(mysql=["ragflow-host", "ragflow-internal"]),
     {"only_api_joins_host_network"}),
    (lambda p, t: t["tenant-beta"]["networks"]["ragflow-host"].update(name="ragflow-host-tenant-alpha"),
     {"tenants_share_no_network"}),
    (lambda p, t: t["tenant-beta"].update(published=t["tenant-alpha"]["published"]), {"tenants_publish_own_loopback_port"}),
])
def test_deployment_config_checks_reject_each_defect(change, failed):
    profiles = {name: resolved_config(name) for name in live.DOC_ENGINE_SERVICES}
    tenants = {name: resolved_config("opensearch", tenant=name, port=port) for name, port in DEDICATED_PORTS.items()}
    change(profiles, tenants)
    checks = live.deployment_config_checks(profiles, tenants)
    assert {name for name, ok in checks.items() if not ok} == failed


@pytest.mark.parametrize("reachable,ready,restart_count,config_ok,extra", [
    (True, True, 0, True, ()), (False, True, 0, True, ()), (False, False, 0, True, ()), (True, True, 8, True, ()),
    (True, True, 0, False, ()), (True, True, 0, True, ("RAGFLOW_CRYPTO_KEY=synthetic",))])
def test_start_requires_published_port_and_no_restart(
        tmp_path, monkeypatch, reachable, ready, restart_count, config_ok, extra):
    monkeypatch.setattr(live, "require_hosted_runner", lambda: None)
    monkeypatch.setattr(live, "run", lambda *a, **k: "28.0.4")
    monkeypatch.setattr(live, "http_ok", lambda url: reachable)
    monkeypatch.setattr(live, "deployment_config", lambda state: live.verdict({"only_api_joins_host_network": config_ok}))
    _, services, egress = network_facts()
    monkeypatch.setattr(live, "container_facts", lambda _project: services)
    monkeypatch.setattr(live, "project_containers", lambda _project: api_container(*extra))
    monkeypatch.setattr(live, "container_states", dict)
    monkeypatch.setattr(live, "egress_report", lambda _container: egress)

    def wait_engine(self):
        if not ready:
            raise live.MeasurementError("未就緒")

    monkeypatch.setattr(live.Stack, "engine", lambda self, *a, **k: "")
    monkeypatch.setattr(live.Stack, "support", lambda self, *a: "")
    monkeypatch.setattr(live.Stack, "wait_engine", wait_engine)
    monkeypatch.setattr(live.Stack, "restart_evidence", lambda self, label: nullcontext(
        {"restart_count": restart_count, "observed_exits": restart_count}))
    code = live.main(["start", "--state-dir", str(tmp_path / "s"), "--evidence-dir", str(tmp_path / "e")])
    assert code == (0 if reachable and ready and not restart_count and config_ok and not extra else 1)
    if ready:
        assert live.load_json(tmp_path / "e/environment.json")["result"] == ("failed" if extra else "passed")
    assert live.load_json(tmp_path / "e/startup.json")["published_port_reachable"] is reachable


# --- 專屬租戶實例 ---


DEDICATED = live.DEPLOYMENTS["dedicated"]
STARTED = "2026-12-24T00:00:00Z"


def dedicated_facts(tenant, instance):
    """正式專屬部署在該租戶應有的容器。"""
    images = live.expected_images()
    roles = {"ragflow-api": "ragflow-server", "opensearch": "doc-engine-default", "mysql": "metadata-db"}
    rest = [ref for role, ref in images.items() if role not in roles.values()]
    members = sorted([live.EMBEDDING_CONTAINER, *(instance.container(name) for name in live.DEDICATED_SERVICES)])
    volumes = {"ragflow-api": "logs", "object-store": "object"}
    facts = {}
    for name in live.DEDICATED_SERVICES:
        networks = {f"ragflow-net-{instance.slug}": {"internal": True, "options": {}, "members": members}}
        if name == "ragflow-api":
            networks[f"ragflow-host-{instance.slug}"] = {
                "internal": False, "options": NO_MASQUERADE, "members": [instance.container(name)]}
        facts[name] = {"networks": networks, "health": "healthy",
                       "published": instance.published.get(name, []),
                       "volumes": [f"ragflow-{volumes.get(name, name)}-{instance.slug}"],
                       "image": images[roles[name]] if name in roles else rest.pop()}
    return facts


def separation_inputs():
    facts = {tenant: dedicated_facts(tenant, instance) for tenant, instance in DEDICATED.items()}
    databases = {tenant: {f"rag_flow_{instance.slug}": 40} for tenant, instance in DEDICATED.items()}
    probes = [{"source": source, "target": target, "service": service, "connected": source == target}
              for target in DEDICATED for service in ("opensearch", "ragflow-api") for source in DEDICATED]
    return facts, databases, dict.fromkeys(DEDICATED, True), probes


@pytest.mark.parametrize("change,failed", [
    (lambda f, d, h, p: None, set()),
    (lambda f, d, h, p: h.update(south=False), {"both_instances_healthy_together"}),
    (lambda f, d, h, p: f["south"]["mysql"].update(health="starting"), {"both_instances_healthy_together"}),
    (lambda f, d, h, p: f["south"].clear(), {
        "both_instances_healthy_together", "images_match_pin", "each_tenant_has_its_own_networks",
        "only_measurement_embedding_spans_tenants", "each_tenant_has_its_own_volumes",
        "only_api_publishes_own_loopback_port"}),
    (lambda f, d, h, p: f["south"]["mysql"].update(image="mysql:8.0.40"), {"images_match_pin"}),
    (lambda f, d, h, p: f["south"]["mysql"].update(networks=f["north"]["mysql"]["networks"]),
     {"each_tenant_has_its_own_networks", "only_measurement_embedding_spans_tenants"}),
    # 多一個跨租戶的容器，即使設定檔沒有寫明也要抓到。
    (lambda f, d, h, p: [row["networks"]["ragflow-net-tenant-beta"]["members"].append("ragflow-tenant-alpha-mysql-1")
                         for row in f["south"].values()], {"only_measurement_embedding_spans_tenants"}),
    (lambda f, d, h, p: f["south"]["mysql"].update(volumes=["ragflow-mysql-tenant-alpha"]),
     {"each_tenant_has_its_own_volumes"}),
    (lambda f, d, h, p: f["south"]["mysql"].update(volumes=[]), {"each_tenant_has_its_own_volumes"}),
    (lambda f, d, h, p: f["south"]["ragflow-api"].update(published=["127.0.0.1:19381->9380/tcp"]),
     {"only_api_publishes_own_loopback_port"}),
    (lambda f, d, h, p: f["south"]["mysql"].update(published=["127.0.0.1:3306->3306/tcp"]),
     {"only_api_publishes_own_loopback_port"}),
    (lambda f, d, h, p: d.update(south={"rag_flow": 40}), {"each_tenant_has_its_own_database"}),
    (lambda f, d, h, p: d["south"].update({"rag_flow_tenant-alpha": 40}), {"each_tenant_has_its_own_database"}),
    (lambda f, d, h, p: d.update(south={"rag_flow_tenant-beta": 0}), {"each_tenant_has_its_own_database"}),
    (lambda f, d, h, p: p[1].update(connected=True), {"other_instance_unreachable_by_address"}),
    (lambda f, d, h, p: p[0].update(connected=False), {"other_instance_unreachable_by_address"}),
    (lambda f, d, h, p: p.clear(), {"other_instance_unreachable_by_address"}),
])
def test_separation_checks_reject_each_defect(change, failed):
    facts, databases, healthz, probes = separation_inputs()
    facts, databases = deepcopy(facts), deepcopy(databases)
    change(facts, databases, healthz, probes)
    checks = live.separation_checks(DEDICATED, facts, databases, healthz, probes)
    assert {name for name, ok in checks.items() if not ok} == failed


class DedicatedWorld:
    """兩套互不相通的假引擎。據點登記使用正式入口與記憶體資料庫，其餘只模擬容器與引擎的回應。"""

    def __init__(self, tmp_path, monkeypatch, **faults):
        self.faults = faults
        measurement = self.measurement = live.DedicatedMeasurement(state(tmp_path))
        self.travel = measurement.travel
        self.stopped, self.connectors, self.log, self.api_down = set(), {}, [], set()
        self.keys = {tenant: {f"key-{tenant}"} for tenant in DEDICATED}
        for tenant, instance in DEDICATED.items():
            own = measurement.state.of(instance)
            own.create(instance.compose_env)
            own.add_secret("RAGFLOW_API_KEY", f"key-{tenant}")
            own.add_secret("RAGFLOW_LOGIN_TOKEN", f"login-{tenant}")
        self.api = {tenant: self.new_container(tenant, restarts=faults.get("restarts_before", 0)) for tenant in DEDICATED}
        self.generation = dict.fromkeys(DEDICATED, 0)  # 其餘服務被重建時增加
        db = _FakeDb()
        self.travel.stores = {name: {"store": live.store_uuid(name)} for name in (*DEDICATED, live.THIRD_STORE)}
        for store in self.travel.stores.values():
            db.roles[store["store"], "actor"] = "MANAGER"
        self.travel.session = _FakeStoreSession(db, "actor")
        self._install_registry(monkeypatch)
        for tenant in DEDICATED:
            self.travel.datasets[tenant] = f"ds-{tenant}"
            self.travel.register(tenant, f"ds-{tenant}")
        self.travel.search = lambda tenant, text, *_args, credential_resolver=None: (
            tenant, text, credential_resolver("ref") if credential_resolver else self.travel.api_key(tenant))
        self.travel.describe = self.answer
        self.travel.engine_response = self.engine_response
        measurement._override_probe = lambda: (True, 0)
        measurement._container_states = lambda: faults.get("states", self.states())
        self._install_documents(monkeypatch, db)
        for tenant, stack in measurement.stacks.items():
            stack.engine = lambda *args, _tenant=tenant: self.control(_tenant, *args)
            stack.wait_engine = lambda: self.wait_engine()
            stack.log_mentions = lambda needles: self.log_mentions(needles)
            stack.mysql = lambda sql, _tenant=tenant: self.mysql(_tenant, sql)
        monkeypatch.setattr(live, "_bootstrap_call", self.account_call)
        monkeypatch.setattr(live, "provisioning_connector", self.connector)
        monkeypatch.setattr(live, "project_containers", self.containers)
        monkeypatch.setattr(live, "run", self.run)

    def _install_registry(self, monkeypatch):
        import psycopg

        official = ragflow_sync.register_tenant_dataset

        def register(ctx, **values):
            if "database_accepts" in self.faults and ctx.tenant == live.store_uuid(live.THIRD_STORE):
                values["credential_ref"] = values["instance_id"] = uuid4().hex
                values["base_url"] = f"http://127.0.0.1:{20000 + len(self.log)}"
                self.log.append("registered")
            if "third_never_allowed" in self.faults and ctx.tenant == live.store_uuid(live.THIRD_STORE):
                raise psycopg.errors.InsufficientPrivilege("permission denied")
            try:
                return official(ctx, **values)
            except _FakeUniqueViolation as exc:
                raise psycopg.errors.UniqueViolation(str(exc)) from None

        monkeypatch.setattr(ragflow_sync, "register_tenant_dataset", register)

        rotate = ragflow_sync.rotate_tenant_credential_ref

        def rotate_with_fault(ctx, **values):
            result = rotate(ctx, **values)
            if "rotation_changes_model" in self.faults:
                next(row for row in ctx.conn.datasets.values() if row["tenant_id"] == ctx.tenant)["embedding_model"] = "x@y"
            return result

        if "rotation_changes_model" in self.faults:
            monkeypatch.setattr(ragflow_sync, "rotate_tenant_credential_ref", rotate_with_fault)

    def _install_documents(self, monkeypatch, db):
        """補充文件的同步與撤回使用正式程式，只取代引擎連線、批准登記與來源治理。"""
        from services.data_governance import access

        travel, faults = self.travel, self.faults
        self.documents = V110Engine(Clock(), **faults)
        travel.db, travel.faults = db, {}
        for name in ("_record_and_approve", "row", "sync_record"):
            setattr(travel, name, getattr(OfflineTravel, name).__get__(travel))
        send = self.documents.send

        def authorized(request):
            key = request.headers["Authorization"].removeprefix("Bearer ")
            return send(request) if key in self.keys["north"] else SyncHttpResponse(401, b'{"code": 401}')

        self.documents.send = authorized
        monkeypatch.setattr(live, "UrllibSyncTransport", lambda: self.documents)
        monkeypatch.setattr(live, "time", Clock())
        monkeypatch.setattr(access, "withdraw", lambda ctx, source_id, _purpose, *, revision, reason: (
            db.source_versions.__setitem__((ctx.tenant, source_id, revision + 1), {"usage": "HISTORICAL_ONLY"})))
        if "resolves_old_key" in faults:
            travel._resolver = lambda _reference: "key-north"

    def account_call(self, base_url, method, path, *, body=None, token=None):
        """以帳號權杖新增與刪除 API key。刪除不存在的 key 同樣回報成功。"""
        [tenant] = [name for name, item in DEDICATED.items() if item.base_url == base_url]
        self.log.append((tenant, method, path.split("/ragflow-")[0]))
        if token != f"login-{tenant}":
            if "accepts_any_token" in self.faults:
                return None, {}
            raise live.MeasurementError(f"引擎開通 {path} 回應 HTTP {self.faults.get('refusal', 401)}")
        if method == "POST":
            token = "key-north" if "reissues_same_key" in self.faults else "ragflow-" + uuid4().hex
            key = {"token": token, "beta": uuid4().hex}
            if "replaces_key" in self.faults:
                self.keys[tenant].clear()
            self.keys[tenant].add(key["token"])
            return key, {}
        assert method == "DELETE"
        if "keeps_old_key" not in self.faults:
            self.keys[tenant].discard(path.rsplit("/", 1)[1])
        return None, {}

    def log_mentions(self, needles):
        values = self.measurement.state.of(DEDICATED["north"]).secrets()
        assert needles == {"deleted_key": values["RAGFLOW_API_KEY"], "key_in_use": values["RAGFLOW_API_KEY_ROTATED"],
                           "key_of_refused_deletion": values["REFUSED_DELETION_PROBE"]}
        hidden = {"deleted_key", "key_in_use", *self.faults.get("not_logged", ())} - set(self.faults.get("logged", ()))
        return {name: {"container_output_lines": int(name not in hidden),
                       "log_file_lines": {} if name in hidden else {"/ragflow/logs/server_main.log": 1}}
                for name in needles}

    def env_key(self, tenant):
        text = self.measurement.state.of(DEDICATED[tenant]).env_path.read_text(encoding="utf-8")
        [key] = re.findall(r"^RAGFLOW_CONNECTOR_KEY=(.+)$", text, re.MULTILINE)
        return key

    def new_container(self, tenant, *, restarts=0):
        return {"id": uuid4().hex, "key": self.env_key(tenant), "restarts": restarts, "started": uuid4().hex}

    def wait_engine(self):
        self.log.append("wait")
        if self.faults.get("never_ready") and self.log.count("wait") <= self.faults["never_ready"]:
            raise live.MeasurementError("未就緒")
        return 1.0

    def names(self, instance):
        return [instance.container(name) for name in live.DEDICATED_SERVICES]

    def states(self):
        return {name: {"status": "running", "oom_killed": False, "restarts": 0} for name in (
            live.EMBEDDING_CONTAINER, *(name for item in DEDICATED.values() for name in self.names(item)))}

    def control(self, tenant, *args):
        self.log.append((tenant, *args))
        if args == ("stop", "ragflow-api"):
            if "stop_ignored" not in self.faults:
                self.api_down.add(tenant)
        elif args[0] == "stop" and "stop_ignored" not in self.faults:
            self.stopped.add(tenant)
            if "stop_takes_both_down" in self.faults:
                self.stopped |= set(DEDICATED)
        if args[0] == "up":
            self.stopped.clear()
            if tenant in self.api_down:
                self.api[tenant]["started"] = uuid4().hex
                self.api_down.discard(tenant)
            # compose 只在設定改變時重新建立容器。
            if self.env_key(tenant) != self.api[tenant]["key"] and "never_recreated" not in self.faults:
                self.api[tenant] = self.new_container(tenant, restarts=self.faults.get("restarts_after", 0))
                self.generation[tenant] += "recreates_everything" in self.faults

    def containers(self, project):
        [(tenant, instance)] = [(name, item) for name, item in DEDICATED.items() if item.project == project]
        if tenant in self.stopped:
            return []
        values = self.measurement.state.of(instance).secrets()
        env = {"MYSQL_PASSWORD": values["MYSQL_PASSWORD"], "OPENSEARCH_PASSWORD": values["OPENSEARCH_PASSWORD"],
               "MINIO_PASSWORD": values["OBJECT_STORE_PASSWORD"], "REDIS_PASSWORD": values["KVROCKS_PASSWORD"],
               "RAGFLOW_CONNECTOR_KEY": self.api[tenant]["key"], **self.faults.get("env", {})}
        started = f"{STARTED}{self.generation[tenant]}"
        if "restarts_other" in self.faults or self.faults.get("restarts_tenant") == tenant:
            started += f"-{len(self.log)}"
        api = self.api[tenant]
        return [{"Name": "/" + instance.container(name), "Id": api["id"] if name == "ragflow-api" else name,
                 "RestartCount": api["restarts"] if name == "ragflow-api" else 0,
                 "State": {"StartedAt": started + (api["started"] if name == "ragflow-api" else ""),
                           "OOMKilled": "out_of_memory" in self.faults},
                 "Config": {"Labels": {"com.docker.compose.service": name},
                            "Env": [f"{key}={value}" for key, value in env.items()]}}
                for name in live.DEDICATED_SERVICES if name != "ragflow-api" or tenant not in self.api_down]

    def refuses(self, tenant, key):
        return key not in self.keys[tenant] and "accepts_any_key" not in self.faults

    def answer(self, tenant, text, key):
        result = {"status": "UNKNOWN", "reason_code": "RAGFLOW_TRANSPORT_ERROR", "http_status": None, "hits": [],
                  "fallback_used": "fallback" in self.faults, "isolation_breach": False, "latency_ms": 1.0,
                  "outbound": []}
        if text == live.KEY_ROTATION_DRILL["query"]:
            document = live.KEY_ROTATION_DRILL["document"]["key"]
            cited = self.travel.sync_record(document)["index_state"] == "INDEXED" and "never_found" not in self.faults
            return {**result, "status": "FOUND", "hits": [{"document": document, "revision": 1}] if cited else []}
        query = next(item for item in self.measurement.corpus["queries"] if item["text"] == text)
        if tenant in self.stopped | self.api_down:
            return result
        if self.refuses(tenant, key):
            return {**result, "reason_code": "RAGFLOW_HTTP_ERROR", "http_status": 401}
        own = [item["key"] for item in self.measurement.corpus["documents"] if item["tenant"] == tenant]
        keys = list(query["relevant"]) if query["tenant"] == tenant else own[:1]
        if query["tenant"] != tenant and "leaks" in self.faults:
            keys += list(query["relevant"])
        if self.faults.get("uncited") == tenant:
            keys = []
        port = int(DEDICATED["north" if "one_endpoint" in self.faults else tenant].port)
        raw = [tenant, *(["south", "north"] if "leaks_on_wire" in self.faults else [])]
        return {**result, "status": "FOUND", "reason_code": None, "http_status": 200, "fallback_used": False,
                "hits": [{"document": key, "revision": 1} for key in keys],
                "outbound": [{"queried_tenants": [tenant], "raw_chunk_tenants": raw, "published_port": port}]}

    def connector(self, key, instance, *, tenant="north", **_kwargs):
        def find(name):
            if self.refuses(tenant, key):
                return SyncOperationResult("FAILED", "HTTP_401", False, http_status=401)
            found = name == live.dataset_name(tenant) or "shared_engine" in self.faults
            return SyncOperationResult("SUCCEEDED", "DATASET_FOUND" if found else "DATASET_NOT_FOUND", False,
                                       http_status=200)

        return SimpleNamespace(find_datasets_by_name=find)

    def run(self, *command, **_kwargs):
        name = command[-1]
        counts = {live.EFFECTIVE_KEY_SETTING: 1, **self.faults.get("mentions", {})}
        return f"{counts.get(name, 0)}\n"

    def _seal(self, tenant, credential):
        """每次加密的密文都不同，並綁定目前容器所用的金鑰。"""
        key = "shared" if "same_key" in self.faults else self.api[tenant]["key"]
        return "enc:v1:" + b64encode(json.dumps([key, credential, uuid4().hex]).encode()).decode()

    def _store(self, tenant, body, identity, kept=None):
        config = dict(body["config"])
        credential = config.pop("credentials")["probe"]
        self.connectors[identity] = {
            **(kept or {"input_type": "poll", "status": "unstarted", **{
                name: body.get(name) for name in ("name", "source", "refresh_freq", "prune_freq", "timeout_secs")}}),
            "config": config, "sealed": credential if "plaintext" in self.faults else self._seal(tenant, credential)}

    def engine_response(self, method, path, body=None, *, tenant):
        def reply(data=None, code=0, message="success", status=200):
            return SyncHttpResponse(status, json.dumps({"code": code, "data": data, "message": message}).encode(), {})

        assert tenant not in self.api_down | self.stopped and self.travel.api_key(tenant) in self.keys[tenant]
        if path == live.CONNECTORS_PATH and method == "GET":
            return reply([] if "never_listed" in self.faults else [{"id": key} for key in self.connectors])
        if method == "POST":
            if "connector_fails" in self.faults and tenant == "south":
                return reply(code=500, message="failed", status=500)
            identity = uuid4().hex
            self._store(tenant, body, identity)
            if "create_drops_settings" in self.faults:
                del self.connectors[identity]["config"]["prefix"]
            return reply({"id": identity})
        identity = path.rsplit("/", 1)[1]
        if method == "DELETE":
            if "keeps_connector" not in self.faults:
                del self.connectors[identity]
            return reply()
        if method == "PATCH":
            if "patch_rejected" in self.faults:
                return reply(code=102, message="denied")
            self._store(tenant, body, identity, self.connectors[identity])
            if "patch_drops_settings" in self.faults:
                del self.connectors[identity]["config"]["prefix"]
            return reply({})
        row = self.connectors[identity]
        key, credential, _ = json.loads(b64decode(row["sealed"].removeprefix("enc:v1:")))
        if key not in (self.api[tenant]["key"], "shared"):
            message = self.faults.get("wrong_key_message", "cannot decrypt connector credentials: wrong key")
            return reply(code=500, message=message, status=500)
        return reply({**{name: value for name, value in row.items() if name != "sealed"},
                      "config": {**row["config"], "credentials": {"probe": credential}}})

    def mysql(self, _tenant, sql):
        identity = re.search(r"id = '([0-9a-f]{32})'", sql).group(1)
        if sql.startswith("UPDATE"):
            self.connectors[identity]["sealed"] = re.search(r"'(enc:v1:[^']+)'", sql).group(1)
            return []
        return [[self.connectors[identity]["sealed"]]]


def run_dedicated(tmp_path, monkeypatch, name, **faults):
    world = DedicatedWorld(tmp_path, monkeypatch, **faults)
    if name == "isolation":
        world.measurement.retrieval()
    result = getattr(world.measurement, name)()
    text = json.dumps(result, ensure_ascii=False)
    assert not any(value in text for value in world.measurement.state.secret_values())
    return result, {check for check, ok in result["checks"].items() if not ok}, world


@pytest.mark.parametrize("name", ["retrieval", "isolation", "credentials", "encryption_key", "registry", "outage",
                                  "api_key_rotation", "connector_key_rotation"])
def test_dedicated_phases_pass_when_the_instances_are_separate(tmp_path, monkeypatch, name):
    result, failed, world = run_dedicated(tmp_path, monkeypatch, name)
    assert not failed and result["result"] == "passed"
    assert not world.connectors and not world.stopped


@pytest.mark.parametrize("name,faults,failed", [
    ("retrieval", {"uncited": "south"}, {"own_documents_cited"}),
    ("isolation", {"leaks": True}, {"zero_cross_tenant_hits"}),
    ("isolation", {"leaks_on_wire": True}, {"zero_foreign_wire_chunks"}),
    ("isolation", {"uncited": "south"}, {"every_control_found"}),
    ("isolation", {"one_endpoint": True}, {"queries_reached_only_own_instance"}),
    ("isolation", {"shared_engine": True}, {"engine_holds_only_its_own_dataset"}),
    ("credentials", {"accepts_any_key": True}, {"other_tenants_key_refused"}),
    ("credentials", {"uncited": "south"}, {"own_key_accepted"}),
    ("credentials", {"env": {"RAGFLOW_CONNECTOR_KEY": "same"}}, {"every_secret_differs"}),
    ("credentials", {"env": {"MYSQL_PASSWORD": ""}}, {"every_secret_differs"}),
    ("encryption_key", {"same_key": True}, {"other_tenants_value_unreadable"}),
    ("encryption_key", {"mentions": {"RAGFLOW_CRYPTO_KEY": 1}}, {"engine_knows_only_the_effective_setting"}),
    ("encryption_key", {"mentions": {"RAGFLOW_CONNECTOR_KEY": 0}}, {"engine_knows_only_the_effective_setting"}),
    ("registry", {"database_accepts": True}, {"every_shared_value_refused", "refusal_left_no_registration",
                                              "unshared_registration_accepted"}),
    # 權限不足也會拒絕，但不能當成共用被擋下。
    ("registry", {"third_never_allowed": True}, {"every_shared_value_refused", "unshared_registration_accepted"}),
    ("outage", {"stop_ignored": True}, {"instance_was_fully_stopped", "stopped_tenant_is_unknown_without_fallback"}),
    ("outage", {"stop_takes_both_down": True}, {"other_tenant_still_cited"}),
    ("outage", {"fallback": True}, {"stopped_tenant_is_unknown_without_fallback"}),
    ("outage", {"restarts_other": True}, {"other_tenant_containers_untouched"}),
    ("outage", {"uncited": "south"}, {"other_tenant_still_cited", "both_recovered"}),
])
def test_dedicated_phases_reject_each_defect(tmp_path, monkeypatch, name, faults, failed):
    result, actual, _ = run_dedicated(tmp_path, monkeypatch, name, **faults)
    assert result["result"] == "failed" and actual == failed


# --- 金鑰輪替演練 ---


OTHER_NOT_CITED = {"other_tenant_cited_at_every_step"}


@pytest.mark.parametrize("name,faults,failed", [
    ("api_key_rotation", {"replaces_key": True}, {"both_keys_accepted_together"}),
    ("api_key_rotation", {"reissues_same_key": True}, {"new_key_still_accepted", "both_keys_kept_for_scan"}),
    ("api_key_rotation", {"rotation_changes_model": True}, {"official_entry_changed_only_the_reference"}),
    ("api_key_rotation", {"never_found": True}, {"new_reference_served_query_and_sync"}),
    ("api_key_rotation", {"keeps_deleted": True}, {"supplementary_document_withdrawn"}),
    ("api_key_rotation", {"keeps_old_key": True}, {"old_key_refused_after_deletion"}),
    ("api_key_rotation", {"restarts_tenant": "north"}, {"own_containers_untouched"}),
    ("api_key_rotation", {"restarts_tenant": "south"}, {"other_tenant_containers_untouched"}),
    ("api_key_rotation", {"uncited": "south"}, OTHER_NOT_CITED),
    ("api_key_rotation", {"uncited": "north"}, {
        "both_keys_accepted_together", "new_reference_served_query_and_sync", "new_key_still_accepted"}),
    ("api_key_rotation", {"not_logged": ["key_of_refused_deletion"]}, {"log_search_is_valid"}),
    ("api_key_rotation", {"accepts_any_token": True}, {"log_search_is_valid"}),
    ("api_key_rotation", {"refusal": 503}, {"log_search_is_valid"}),
    ("api_key_rotation", {"logged": ["key_in_use"]}, {"key_in_use_absent_from_engine_log"}),
    ("connector_key_rotation", {"create_drops_settings": True}, {
        "connector_readable_before_rotation", "other_settings_unchanged"}),
    ("connector_key_rotation", {"stop_ignored": True}, {"only_the_api_was_stopped"}),
    ("connector_key_rotation", {"restarts_before": 1}, {"no_restart_before_recreation"}),
    ("connector_key_rotation", {"restarts_after": 1}, {"engine_started_without_restart"}),
    ("connector_key_rotation", {"out_of_memory": True}, {
        "no_restart_before_recreation", "engine_started_without_restart"}),
    ("connector_key_rotation", {"never_recreated": True}, {
        "container_recreated_with_the_new_key", "old_credential_undecryptable"}),
    ("connector_key_rotation", {"env": {"RAGFLOW_CONNECTOR_KEY": "ignored"}}, {"container_recreated_with_the_new_key"}),
    ("connector_key_rotation", {"recreates_everything": True}, {"other_services_not_recreated"}),
    ("connector_key_rotation", {"same_key": True}, {"old_credential_undecryptable"}),
    # 其他原因的失敗不能當成金鑰不符。
    ("connector_key_rotation", {"wrong_key_message": "record not found"}, {"old_credential_undecryptable"}),
    ("connector_key_rotation", {"patch_rejected": True}, {"reentered_credential_readable", "other_settings_unchanged"}),
    ("connector_key_rotation", {"patch_drops_settings": True}, {"other_settings_unchanged"}),
    ("connector_key_rotation", {"uncited": "north"}, {"existing_documents_cited"}),
    ("connector_key_rotation", {"uncited": "south"}, OTHER_NOT_CITED),
    ("connector_key_rotation", {"restarts_tenant": "south"}, {"other_tenant_containers_untouched"}),
    ("connector_key_rotation", {"keeps_connector": True}, {"connector_removed"}),
    ("connector_key_rotation", {"never_listed": True}, {"connector_removed"}),
])
def test_rotation_drills_reject_each_defect(tmp_path, monkeypatch, name, faults, failed):
    result, actual, _ = run_dedicated(tmp_path, monkeypatch, name, **faults)
    assert result["result"] == "failed" and actual == failed


def test_api_key_rotation_order_and_final_state(tmp_path, monkeypatch):
    result, _, world = run_dedicated(tmp_path, monkeypatch, "api_key_rotation")
    # 只新增一把、只刪除舊的一把，另有一次以無效權杖送出的對照。過程沒有操作容器。
    assert world.log == [("north", "POST", live.TOKENS_PATH), ("north", "DELETE", f"{live.TOKENS_PATH}/key-north"),
                         ("north", "DELETE", live.TOKENS_PATH)]
    assert world.keys["north"] == {world.travel.api_key("north")} and world.keys["south"] == {"key-south"}
    assert not world.documents.docs and result["cleanup"]["settled_record"]["index_state"] == "DELETED"
    assert result["rotation"]["previous_credential_ref"] == DEDICATED["north"].credential_ref
    assert result["deleted_key_written_to_engine_log"] is False
    with pytest.raises(live.MeasurementError):
        world.travel._resolver(DEDICATED["north"].credential_ref)
    # 部署定義不變，既有的登記檢查仍以它比對。
    assert world.measurement.instances == DEDICATED
    # 引擎把已刪除的 key 寫入日誌時照實記錄，不影響判定。
    other, failed, _ = run_dedicated(tmp_path / "logged", monkeypatch, "api_key_rotation", logged=["deleted_key"])
    assert not failed and other["deleted_key_written_to_engine_log"] is True


def test_api_key_rotation_requires_the_new_key_behind_the_new_reference(tmp_path, monkeypatch):
    """切換後若仍解析出舊 key，舊 key 刪除前的查詢與同步都會成功，必須另外比對。"""
    world = DedicatedWorld(tmp_path, monkeypatch, resolves_old_key=True)
    checks = world.measurement.api_key_rotation()["checks"]
    assert not checks["new_reference_served_query_and_sync"] and not checks["new_key_still_accepted"]


@pytest.mark.parametrize("target,entry,in_use", [
    ("travel", "rotate_credential", "old"), ("measurement", "_clear_version", "new"), ("travel", "remote_copies", "new")])
def test_interrupted_api_key_rotation_keeps_only_the_registered_key(tmp_path, monkeypatch, target, entry, in_use):
    """切換前中斷須移除新 key；切換後中斷須移除舊 key 與補充文件。清除文件失敗時仍須處理 key。"""
    world = DedicatedWorld(tmp_path, monkeypatch)
    monkeypatch.setattr(getattr(world, target), entry, lambda *_a, **_k: pytest.fail("中斷"))
    with pytest.raises(pytest.fail.Exception):
        world.measurement.api_key_rotation()
    assert len([item for item in world.log if item[1] == "POST"]) == 1
    assert world.keys["north"] == {world.travel.api_key("north")}
    assert (world.travel.api_key("north") == "key-north") == (in_use == "old")
    assert entry == "remote_copies" or not world.documents.docs


def test_connector_key_rotation_stops_the_api_before_changing_the_key(tmp_path, monkeypatch):
    world = DedicatedWorld(tmp_path, monkeypatch)
    old, keys = world.env_key("north"), []
    control = world.control
    monkeypatch.setattr(world, "control", lambda tenant, *args: keys.append(
        (tenant, args, world.env_key("north") == old)) or control(tenant, *args))
    result = world.measurement.connector_key_rotation()
    assert result["result"] == "passed" and not world.connectors
    assert keys == [("north", ("stop", "ragflow-api"), True), ("north", ("up", "-d"), False)]
    own = world.measurement.state.of(DEDICATED["north"])
    assert own.env_path.stat().st_mode & 0o077 == 0
    assert own.secrets()["RAGFLOW_CONNECTOR_KEY"] == old != own.secrets()["RAGFLOW_CONNECTOR_KEY_ROTATED"]
    assert result["before"]["settings"]["config"] == live.ROTATION_CONNECTOR["config"]
    assert len(result["answers"]) == len(world.measurement._answerable("north")) > 2


@pytest.mark.parametrize("failures", [1, 2])
def test_interrupted_connector_key_rotation_restores_service(tmp_path, monkeypatch, failures):
    world = DedicatedWorld(tmp_path, monkeypatch, never_ready=failures)
    with pytest.raises(live.MeasurementError, match="未就緒"):
        world.measurement.connector_key_rotation()
    assert [item for item in world.log if item != "wait"][-1] == ("north", "up", "-d") and not world.api_down
    assert not world.connectors if failures == 1 else world.connectors


@pytest.mark.parametrize("name", ["api_key_rotation", "connector_key_rotation"])
def test_rotation_drills_need_answers_from_both_tenants(tmp_path, monkeypatch, name):
    for tenant in DEDICATED:
        world = DedicatedWorld(tmp_path / tenant, monkeypatch)
        world.measurement.corpus = {**world.measurement.corpus, "queries": [
            query for query in world.measurement.corpus["queries"] if query["tenant"] != tenant]}
        with world.measurement.step(name) as row:
            row["result"] = getattr(world.measurement, name)()["result"]
        assert world.measurement.steps[-1].get("result") != "passed"


def test_rotated_secrets_keep_both_values_for_masking_and_scanning(tmp_path, monkeypatch):
    world = DedicatedWorld(tmp_path, monkeypatch)
    current = world.measurement.state
    before = set(current.secret_values())
    for name in ("api_key_rotation", "connector_key_rotation"):
        assert getattr(world.measurement, name)()["result"] == "passed"
    own = current.of(DEDICATED["north"]).secrets()
    added = {own[name] for name in ("RAGFLOW_API_KEY_ROTATED", "RAGFLOW_BETA_KEY_ROTATED",
                                    "REFUSED_DELETION_PROBE", "RAGFLOW_CONNECTOR_KEY_ROTATED",
                                    "CONNECTOR_ROTATION_CREDENTIAL")}
    assert len(added) == 5 and set(current.secret_values()) == before | added
    current.evidence.mkdir(parents=True, exist_ok=True)
    for index, name in enumerate(("RAGFLOW_API_KEY", "RAGFLOW_API_KEY_ROTATED", "RAGFLOW_CONNECTOR_KEY",
                                  "RAGFLOW_CONNECTOR_KEY_ROTATED")):
        (current.evidence / f"dirty-{index}.json").write_text(own[name], encoding="utf-8")
    assert live.command_scan(current, None) == 1
    assert live.load_json(current.evidence / "secret-scan.json")["leaked_files"] == [
        f"dirty-{index}.json" for index in range(4)]


def test_secret_names_cannot_be_reused_for_a_new_value(tmp_path):
    current = state(tmp_path)
    old = current.secrets()["RAGFLOW_CONNECTOR_KEY"]
    with pytest.raises(live.MeasurementError) as caught:
        current.add_secret("RAGFLOW_CONNECTOR_KEY", "replacement-value")
    assert "replacement-value" not in str(caught.value) and old in current.secret_values()
    current.add_secret("RAGFLOW_CONNECTOR_KEY", old)


def test_replace_env_changes_one_line_and_keeps_the_file_private(tmp_path):
    current = state(tmp_path)
    before = current.env_path.read_text(encoding="utf-8").splitlines()
    current.replace_env("RAGFLOW_CONNECTOR_KEY", "bmV3+/=")
    after = current.env_path.read_text(encoding="utf-8").splitlines()
    assert [line for line in after if line not in before] == ["RAGFLOW_CONNECTOR_KEY=bmV3+/="]
    assert len(after) == len(before) and current.env_path.stat().st_mode & 0o077 == 0
    with pytest.raises(live.MeasurementError):
        current.replace_env("RAGFLOW_CONNECTOR", "value")


def test_log_mentions_counts_lines_without_putting_the_key_on_the_command_line(tmp_path, monkeypatch):
    commands = []

    def run(*command, stdin=None, **_kwargs):
        commands.append((command, stdin))
        return "/ragflow/logs/server_main.log:2\n/ragflow/logs/other.log:0\n" if stdin == "secret-key\n" else ""

    monkeypatch.setattr(live, "run", run)
    monkeypatch.setattr(live.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        stdout="DELETE /tokens/secret-key\nGET /healthz\n"))
    stack = live.Stack(state(tmp_path), DEDICATED["north"])
    assert stack.log_mentions({"key": "secret-key", "absent": "missing"}) == {
        "key": {"container_output_lines": 1, "log_file_lines": {"/ragflow/logs/server_main.log": 2}},
        "absent": {"container_output_lines": 0, "log_file_lines": {}}}
    assert not any("secret-key" in part for command, _ in commands for part in command)
    assert "ragflow_logs:/ragflow/logs" in live.BASE_COMPOSE.read_text(encoding="utf-8")


def test_api_key_deletion_error_hides_the_key(tmp_path, monkeypatch):
    current = state(tmp_path)
    current.add_secret("RAGFLOW_LOGIN_TOKEN", "login")
    with redirecting("cross_port", 302, b"{}") as origin:
        with pytest.raises(live.MeasurementError) as caught:
            live.delete_api_key(current, SimpleNamespace(base_url=origin.url), "short-key")
    assert "short-key" not in str(caught.value) and "HTTP 302" in str(caught.value)


def test_dedicated_phases_without_samples_fail(tmp_path, monkeypatch):
    world = DedicatedWorld(tmp_path, monkeypatch)
    world.measurement.corpus = {**world.measurement.corpus, "queries": []}
    for name in ("retrieval", "isolation", "outage"):
        assert getattr(world.measurement, name)()["result"] == "failed", name


@pytest.mark.parametrize("fault", ["plaintext", "connector_fails"])
def test_encryption_key_phase_removes_its_connectors_after_a_failure(tmp_path, monkeypatch, fault):
    world = DedicatedWorld(tmp_path, monkeypatch, **{fault: True})
    with pytest.raises(live.MeasurementError) as caught:
        world.measurement.encryption_key()
    assert "synthetic-" not in str(caught.value) and not world.connectors


def test_outage_phase_always_restarts_the_stopped_tenant(tmp_path, monkeypatch):
    world = DedicatedWorld(tmp_path, monkeypatch)
    monkeypatch.setattr(world.measurement, "query", lambda _query_id: pytest.fail("查詢中斷"))
    with pytest.raises(pytest.fail.Exception):
        world.measurement.outage()
    assert world.log[-2:] == [("north", "stop"), ("north", "up", "-d")] and not world.stopped


@pytest.mark.parametrize("change,failed", [
    (lambda s, u: None, set()),
    (lambda s, u: u.update(samples=0), {"every_container_sampled"}),
    (lambda s, u: u["containers"].pop("ragflow-tenant-beta-mysql-1"), {"every_container_sampled"}),
    (lambda s, u: s.pop(live.EMBEDDING_CONTAINER), {"every_container_running"}),
    (lambda s, u: s["ragflow-tenant-beta-mysql-1"].update(restarts=1), {"no_container_restarted"}),
    (lambda s, u: s["ragflow-tenant-beta-opensearch-1"].update(oom_killed=True), {"no_container_out_of_memory"}),
])
def test_dedicated_runtime_requires_samples_and_no_restart(tmp_path, monkeypatch, change, failed):
    world = DedicatedWorld(tmp_path, monkeypatch)
    states = world.states()
    usage = {"samples": 3, "containers": {name: {"ram_gib_peak": 1.0} for name in states}}
    change(states, usage)
    world.faults["states"] = states
    checks = world.measurement.runtime(SimpleNamespace(summary=lambda: usage))["checks"]
    assert {name for name, ok in checks.items() if not ok} == failed


def test_dedicated_results_are_required_and_shared_ones_unchanged(tmp_path):
    required = live.DEDICATED_REQUIRED_RESULTS
    measurement = live.DedicatedMeasurement(state(tmp_path))
    assert required == ("ingestion", *(name for name, _ in measurement.phases({}, {}, None, 0.0)))
    assert live.Measurement.required is live.REQUIRED_RESULTS and measurement.required is required
    passed = {name: {"result": "passed"} for name in required}
    assert live.overall_result(passed, required)["result"] == "passed"
    for name in required:
        assert live.overall_result({**passed, name: {"result": "failed"}}, required)["result"] == "failed"
        missing = live.overall_result({key: value for key, value in passed.items() if key != name}, required)
        assert missing["result"] == "failed" and missing["outcome"][name] == "not_executed"


def test_dedicated_instances_share_no_setting_and_match_the_deployment_files():
    north, south = DEDICATED.values()
    for field in ("project", "port", "instance_id", "credential_ref", "base_url", "slug"):
        assert getattr(north, field) != getattr(south, field)
    text = live.DEDICATED_COMPOSE.read_text(encoding="utf-8")
    assert 'RAGFLOW_INSTANCE_ID: "ragflow-dedicated-${TENANT_ISOLATION_ID' in text
    for instance in DEDICATED.values():
        assert instance.compose_files == (live.BASE_COMPOSE, live.DEDICATED_COMPOSE)
        assert instance.instance_id == f"ragflow-dedicated-{instance.slug}"
        assert instance.isolation_mode == "DEDICATED_INSTANCE" and instance.project.startswith(live.RESOURCE_PREFIX)


def test_shared_embedding_exists_only_in_the_measurement_file():
    shared, overlay = (path.read_text(encoding="utf-8") for path in (live.SHARED_EMBEDDING_COMPOSE, live.OVERLAY_COMPOSE))
    assert validate_compose_file_pins(shared) == validate_compose_file_pins(overlay)
    [command] = re.findall(r"^    command: .*$", overlay, re.MULTILINE)
    assert command in shared and "ports:" not in shared
    assert re.findall(r"^    name: (\S+)\n    external: true$", shared, re.MULTILINE) == [
        f"ragflow-net-{instance.slug}" for instance in DEDICATED.values()]
    for path in (live.BASE_COMPOSE, live.DEDICATED_COMPOSE):
        text = path.read_text(encoding="utf-8")
        assert "tei" not in text and "text-embeddings" not in text and "external:" not in text


def recorded_commands(monkeypatch, answer=lambda command: ""):
    commands = []
    monkeypatch.setattr(live, "require_hosted_runner", lambda: None)
    monkeypatch.setattr(live, "run", lambda *command, **_kwargs: commands.append(command) or answer(command))
    monkeypatch.setattr(live.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout=""))
    return commands


def test_both_deployments_start_through_the_same_stack(tmp_path, monkeypatch):
    commands = recorded_commands(monkeypatch)
    current = state(tmp_path)
    live.Stack(current).engine("up", "-d")
    live.Stack(current, DEDICATED["south"]).engine("up", "-d")
    live.Stack(current, DEDICATED["south"]).engine("stop")
    shared, dedicated, stop = commands
    assert shared[:5] == ("docker", "compose", "-p", "ragflow-live", "--env-file") and shared[-2:] == ("up", "-d")
    assert str(live.DEDICATED_COMPOSE) not in shared and shared[5] == str(current.env_path)
    assert dedicated[3] == "ragflow-tenant-beta" and dedicated[-4:] == ("up", "-d", "--scale", "tei=0")
    assert dedicated.index(str(live.BASE_COMPOSE)) < dedicated.index(str(live.DEDICATED_COMPOSE))
    assert dedicated[5] == str(current.root / "tenant-beta/compose.env") and stop[-1] == "stop"


@pytest.mark.parametrize("defect,tenant", [
    (None, None), *((defect, tenant) for defect in ("unreachable", "restarted", "exposed", "crypto_setting", "not_ready")
                    for tenant in DEDICATED)])
def test_dedicated_start_requires_both_tenants_online_together(tmp_path, monkeypatch, defect, tenant):
    broken = DEDICATED.get(tenant)
    log = []
    monkeypatch.setattr(live, "require_hosted_runner", lambda: None)
    monkeypatch.setattr(live, "run", lambda *a, **k: "28.0.4")
    monkeypatch.setattr(live, "deployment_config", lambda state: live.verdict({"ok": True}))
    monkeypatch.setattr(live, "http_ok", lambda url: defect != "unreachable" or not url.startswith(broken.base_url))
    monkeypatch.setattr(live, "container_states", dict)
    _, _, egress = network_facts()
    monkeypatch.setattr(live, "egress_report", lambda _container: egress)

    def container_facts(project):
        [instance] = [item for item in DEDICATED.values() if item.project == project]
        facts = dedicated_facts(None, instance)
        if defect == "exposed" and instance == broken:
            facts["mysql"]["published"] = ["127.0.0.1:3306->3306/tcp"]
        return facts

    def wait_engine(self):
        log.append(("ready", self.instance.slug))
        if defect == "not_ready" and self.instance == broken:
            raise live.MeasurementError("未就緒")

    monkeypatch.setattr(live, "container_facts", container_facts)
    monkeypatch.setattr(live, "project_containers", lambda project: api_container(
        *(["RAGFLOW_CRYPTO_KEY=synthetic"] if defect == "crypto_setting" and project == broken.project else [])))
    monkeypatch.setattr(live.Stack, "engine", lambda self, *args, **k: log.append((args[0], self.instance.slug)) or "")
    monkeypatch.setattr(live.Stack, "support", lambda self, *args: "")
    monkeypatch.setattr(live.Stack, "embedding", lambda self, *args: log.append((args[0], "embedding")))
    monkeypatch.setattr(live.Stack, "wait_engine", wait_engine)
    monkeypatch.setattr(live.Stack, "restart_evidence", lambda self, label: nullcontext(
        dict.fromkeys(("restart_count", "observed_exits"), int(defect == "restarted" and self.instance == broken))))
    code = live.main(["start", "--deployment", "dedicated", "--state-dir", str(tmp_path / "s"),
                      "--evidence-dir", str(tmp_path / "e")])
    assert code == (1 if defect else 0)
    # 共用的 embedding 要等兩個租戶的網路都建立，就緒檢查則在兩套都啟動之後。
    assert log[2:6] == [("up", "tenant-alpha"), ("up", "tenant-beta"), ("up", "embedding"), ("ready", "tenant-alpha")]
    for instance in DEDICATED.values():
        assert "published_port_reachable" in live.load_json(tmp_path / "e" / instance.evidence("startup"))


@pytest.mark.parametrize("kind,name", [
    ("volume", "ragflow-mysql-tenant-alpha"), ("network", "ragflow-net-tenant-beta"),
    ("ps", "ragflow-tenant-beta-mysql-1"), ("volume", "ragflow-live_mysql_data"), (None, "")])
def test_stop_reports_every_leftover_of_both_tenants(tmp_path, monkeypatch, kind, name):
    """專屬磁碟區與網路不以 ragflow-live 開頭，仍須視為殘留。"""
    def answer(command):
        if command[:2] == ("docker", "ps") and "-a" not in command:
            return ""
        return f"bridge\n{name}\n" if command[1] == kind else "bridge\n"

    commands = recorded_commands(monkeypatch, answer)
    current = state(tmp_path)
    for instance in DEDICATED.values():
        live.State(current.dir, current.evidence, instance.slug).create(instance.compose_env)
    code = live.main(["stop", "--deployment", "dedicated", "--state-dir", str(tmp_path / "state"),
                      "--evidence-dir", str(tmp_path / "evidence")])
    report = live.load_json(tmp_path / "evidence/teardown.json")
    assert (code, report["all_stopped"]) == ((1, False) if kind else (0, True))
    downs = [command[3] for command in commands if "down" in command]
    assert downs == [live.EMBEDDING_PROJECT, "ragflow-tenant-alpha", "ragflow-tenant-beta", live.SUPPORT_PROJECT]
    assert all("-v" in command for command in commands if "down" in command)


def test_secrets_of_every_tenant_are_independent_and_scanned(tmp_path):
    current = state(tmp_path)
    scopes = [current.of(instance) for instance in DEDICATED.values()]
    for scope, instance in zip(scopes, DEDICATED.values(), strict=True):
        scope.create(instance.compose_env)
        scope.add_secret("RAGFLOW_API_KEY", f"key-of-{instance.slug}")
        assert scope.env_path.stat().st_mode & 0o077 == 0
        assert f"TENANT_ISOLATION_ID={instance.slug}\n" in scope.env_path.read_text(encoding="utf-8")
    values = [set(item.secrets().values()) for item in (current, *scopes)]
    assert not values[0] & values[1] and not values[1] & values[2]
    assert set(current.secret_values()) == set.union(*values) == set(scopes[0].secret_values())
    for index, scope in enumerate(scopes):
        with pytest.raises(live.MeasurementError):
            current.write("leak.json", {"value": scope.secrets()["MYSQL_PASSWORD"]})
        current.evidence.mkdir(parents=True, exist_ok=True)
        (current.evidence / f"dirty-{index}.json").write_text(scope.secrets()["RAGFLOW_API_KEY"], encoding="utf-8")
    assert live.command_scan(current, None) == 1
    report = live.load_json(current.evidence / "secret-scan.json")
    assert report["leaked_files"] == ["dirty-0.json", "dirty-1.json"]
    assert report["compared_by_source"] == {
        "secrets.json": 10, "tenant-alpha/secrets.json": 11, "tenant-beta/secrets.json": 11}


def test_travel_uses_the_endpoint_and_key_of_each_tenant(tmp_path, corpus):
    current = state(tmp_path)
    for tenant, instance in DEDICATED.items():
        current.of(instance).create({})
        current.of(instance).add_secret("RAGFLOW_API_KEY", f"key-{tenant}")
    travel = live.Travel(current, corpus, DEDICATED)
    assert [travel.api_key(tenant) for tenant in DEDICATED] == ["key-north", "key-south"]
    with pytest.raises(live.MeasurementError):
        travel._resolver(live.SHARED_INSTANCE.credential_ref)
    for tenant, instance in DEDICATED.items():
        boundary = travel.provisioner(tenant)._boundary
        assert (boundary.base_url, boundary.instance_id, boundary.isolation_mode, boundary.api_key) == (
            instance.base_url, instance.instance_id, "DEDICATED_INSTANCE", f"key-{tenant}")


# --- 引擎呼叫不跟隨轉址（本機合成伺服器與合成權杖） ---


@contextmanager
def redirecting(kind, code, body):
    """若跟隨轉址，目標或原主機的第二個連線會得到完整回應，因此必定改變結果與請求數。"""
    with SlowRagflow("ok", body=body) as target:
        location = {"cross_port": f"{target.url}/leaked", "same_host": "/leaked", "unparsable": "http://[bad"}[kind]
        with SlowRagflow("redirect", "ok", body=body, redirect_status=code, redirect_location=location) as origin:
            yield origin
        assert len(origin.requests) == 1
        assert target.requests == []


every_redirect = pytest.mark.parametrize(
    ("kind", "code"),
    [(kind, code) for kind in ("cross_port", "same_host", "unparsable") for code in (301, 302, 303, 307, 308)])


@every_redirect
@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/api/v1/users", {"password": "synthetic-password"}),
    ("GET", "/api/v1/system/version", None),
])
def test_bootstrap_call_rejects_redirects_without_leaking(kind, code, method, path, body):
    with redirecting(kind, code, b'{"code": 0, "data": {}}') as origin:
        with pytest.raises(live.MeasurementError) as caught:
            live._bootstrap_call(origin.url, method, path, body=body, token="synthetic-token")
    assert str(caught.value) == f"引擎開通 {path} 回應 HTTP {code}"
    assert "synthetic" not in str(caught.value)
    assert origin.request_lines == [f"{method} {path} HTTP/1.1"]
    assert origin.request_headers[0]["authorization"] == "synthetic-token"


@every_redirect
def test_published_port_probe_rejects_redirects(kind, code):
    with redirecting(kind, code, b"ok") as origin:
        assert live.http_ok(origin.url + "/api/v1/system/healthz") is False


def test_direct_engine_responses_still_succeed():
    with SlowRagflow("ok", "ok", body=b'{"code": 0, "data": {"version": "v1.1.0"}}') as server:
        assert live.http_ok(server.url + "/api/v1/system/healthz") is True
        assert live._bootstrap_call(server.url, "GET", "/api/v1/system/version")[0] == {"version": "v1.1.0"}


def test_workflow_is_manual_only_and_always_stops_containers():
    text = WORKFLOW.read_text(encoding="utf-8")
    triggers = re.search(r"^on:\n((?:[ ]+.*\n)+)", text, re.MULTILINE).group(1)
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["workflow_dispatch"]
    assert "secrets." not in text
    assert re.search(r"if: always\(\)\n\s+run: python3 scripts/ragflow_live_measurement.py stop", text)
    assert "steps.scan.outcome == 'success'" in text
    assert re.findall(r"^          - deployment: (\w+)$", text, re.MULTILINE) == ["shared", "dedicated"]
    assert set(live.DEPLOYMENTS) == set(live.MEASUREMENTS) == {"shared", "dedicated"}
    assert "fail-fast: false" in text and "MEASUREMENT_DEPLOYMENT: ${{ matrix.deployment }}" in text
    assert "continue-on-error" not in text
    assert text.index("measurement.py stop") < text.index("measurement.py scan") < text.index("upload-artifact@")
    assert all(re.search(r"@[0-9a-f]{40}\b", line) for line in text.splitlines() if "uses:" in line)


@pytest.mark.parametrize("command", ["preflight", "fetch-model", "start", "measure", "stop"])
def test_container_commands_refuse_to_run_outside_github_hosted(tmp_path, monkeypatch, command):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(live, "run", lambda *a, **k: pytest.fail("不得執行外部命令"))
    assert live.main([command, "--state-dir", str(tmp_path / "s"), "--evidence-dir", str(tmp_path / "e")]) == 1


def test_resource_sampler_keeps_peaks():
    sampler = live.ResourceSampler()
    sampler.record('{"Name":"a","CPUPerc":"150.00%","MemUsage":"1GiB / 5GiB"}\n'
                   '{"Name":"b","CPUPerc":"50.00%","MemUsage":"512MiB / 4GiB"}')
    sampler.record('{"Name":"a","CPUPerc":"10.00%","MemUsage":"2GiB / 5GiB"}\n'
                   '{"Name":"--","CPUPerc":"0.00%","MemUsage":"0B / 0B"}')
    assert "--" not in sampler.summary()["containers"]
    assert sampler.summary()["cpu_cores_peak"] == 2.0
    assert sampler.summary()["ram_gib_peak"] == 2.0
    assert sampler.summary()["containers"]["b"]["ram_gib_peak"] == 0.5


# --- 已提交的實測證據 ---


def evidence(name):
    return live.load_json(EVIDENCE / name)


def test_committed_reports_recompute_from_observations(annotations):
    observed = evidence("observations.json")
    report = holdout.evaluate_holdout(annotations, observed, ks=live.KS, require_pinned_engine=True)
    assert report == evidence("holdout-report.json")
    assert report["gate"]["live_acceptance_eligible"] is False

    retrieval = live.score_retrieval_only(annotations, observed)
    retrieval["ceiling"] = live.retrieval_ceiling(annotations, observed["engine"])
    assert retrieval == evidence("retrieval-metrics.json")
    assert live.threshold_measurements(retrieval, report) == evidence("threshold-measurements.json")["thresholds"]


def test_committed_evidence_used_current_corpus_and_pinned_images():
    summary = evidence("measurement.json")
    assert summary["corpus_sha256"] == sha256(live.CORPUS_PATH.read_bytes()).hexdigest()
    assert summary["annotations_sha256"] == sha256(live.ANNOTATIONS_PATH.read_bytes()).hexdigest()
    images = evidence("images.json")
    assert {role: row["pinned_ref"] for role, row in images.items() if role != "embedding-server"} == live.expected_images()
    assert all(row["pinned_ref"].endswith(row["pulled_digest"]) for row in images.values())
    assert evidence("teardown.json")["all_stopped"] is True
