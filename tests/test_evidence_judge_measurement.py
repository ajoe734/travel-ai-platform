"""判定量測程式的離線檢查。以假模型回應驗證計分與失敗處理，不代表真實模型的判定品質。"""
from copy import deepcopy
from hashlib import sha256
import json
import re
from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest

from scripts import evidence_judge_measurement as measurement
from scripts import ragflow_live_measurement as live
from services.source_context.evidence_judge import EvidenceJudge

RUN_ID = "gh-1-1"
CURRENT = (EvidenceJudge, measurement._apply_verdict)
MODEL = live.load_json(measurement.MODEL_PATH)["alias"]
WORKFLOW = live.ROOT / ".github/workflows/ragflow-isolated-measurement.yml"


class APIError(Exception):
    """SDK 例外的名稱與繼承關係，離線環境沒有安裝 openai。"""


class APITimeoutError(APIError):
    pass


def truth(case):
    if case["expected"] in ("NO_ANSWER", "UNKNOWN"):
        return {"status": case["expected"]}
    needed = {item["ref"]["source_id"] for item in case["annotation"]["relevant_evidence"] if item["required_for_answer"]}
    if case["expected"] == "CONFLICT":
        needed = {ref["source_id"] for ref in case["annotation"]["expected_conflict_refs"]}
    return {"status": case["expected"], "supports": [
        n for n, item in enumerate(case["passages"], start=1) if item["ref"]["source_id"] in needed]}


class FakeModel:
    """取代 SDK client。正式 EvidenceJudge、schema 驗證與往返紀錄都照常執行。"""

    def __init__(self, cases, answers=None):
        self.answers = {(case["question"], tuple(item["text"] for item in case["passages"])):
                        (answers or {}).get(case["case_id"], truth(case)) for case in cases}
        self.exchanges = measurement.Exchanges()
        self.options, self.responses = [], SimpleNamespace(create=self.create)

    def with_options(self, **options):
        self.options.append(options)
        return self

    def create(self, **body):
        """同一題的各步驟給相同結論。單獨核對片段時一律認為相符，所問的事物就寫在片段中。"""
        sent = json.loads(body["input"])
        self.exchanges.request(SimpleNamespace(method="POST", url="local", content=json.dumps(body).encode()))
        if body["text"]["format"]["name"] == "evidence_parts_1_0":
            status, text = "completed", json.dumps(dict(matches={str(i): "YES" for i in range(1, len(sent["parts"]) + 1)}))
        elif body["text"]["format"]["name"] == "evidence_support_1_1":
            status, text = "completed", json.dumps(dict(target=sent["question"], mention=sent.get("fact", sent["passage"]),
                                                       relation="SAME", coverage="EXPLICIT"))
        elif "passage" in sent:
            status, text = "completed", json.dumps({"asked": sent["passage"], "about": "", "same": "YES"})
        else:
            answer = self.answers[sent["question"], tuple(item["text"] for item in sent["passages"])]
            if isinstance(answer, Exception):
                raise answer
            status, text = answer if isinstance(answer, tuple) else ("completed", json.dumps(self.output(
                answer, sent["passages"], Draft202012Validator(body["text"]["format"]["schema"]))))
        payload = {"status": status, "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}
        self.exchanges.response(SimpleNamespace(read=lambda: None, status_code=200, text=json.dumps(payload)))
        return SimpleNamespace(status=status, output_text=text)

    @staticmethod
    def output(answer, passages, schema):
        # 限制輸出的伺服器只能回傳該版 schema 允許的欄位，舊協定的 CONFLICT 因此沒有序號。
        if answer["status"] == "CONFLICT" and schema.is_valid({"verdict": {"status": "CONFLICT"}}):
            answer = {"status": "CONFLICT"}
        if "reviews" not in schema.schema["properties"]:
            return {"verdict": answer}
        cited = answer.get("supports", [])
        return {"verdict": answer, "reviews": {
            str(item["n"]): {"fact": item["text"], "answer": "有"} if item["n"] in cited else {"fact": "", "answer": ""}
            for item in passages}}


def judged(cases, answers=None, *, budget=1000.0):
    model = FakeModel(cases, answers)
    return measurement.judge_all(EvidenceJudge(model, MODEL, 5.0), cases, model.exchanges, budget, lambda rows: None)


@pytest.fixture
def inputs():
    """依正式標註組出的取回結果：所需文件之外，再加一份同租戶的其他文件。"""
    corpus, annotations = live.load_json(live.CORPUS_PATH), live.load_json(live.ANNOTATIONS_PATH)
    documents = {item["key"]: item for item in corpus["documents"]}
    refs = {}
    for case in annotations["cases"]:
        for item in case["relevant_evidence"]:
            refs[item["ref"]["source_id"]] = item["ref"]
    entries, hits = [], {}
    for query, case in zip(corpus["queries"], annotations["cases"]):
        other = next(key for key in documents if documents[key]["tenant"] == query["tenant"]
                     and key not in query["relevant"] and live.source_uuid(key) in refs)
        rows = [{"rank": rank, "document": key, "revision": 1, "text": "\n".join(documents[key]["paragraphs"])}
                for rank, key in enumerate([other, *query["relevant"]], start=1)]
        for row in rows:
            row["chunk_hash"] = sha256(row["text"].encode()).hexdigest()
        hits[query["query_id"]] = {"status": "FOUND", "hits": rows}
        entries.append({"query_id": case["query_id"], "tenant_id": case["tenant_id"], "answer": None, "retrieval": {
            "hits": [{"ref": refs[live.source_uuid(row["document"])], "rank": row["rank"]} for row in rows]}})
    observations = {"run_id": RUN_ID, "source_kind": "recorded_ragflow", "observations": entries}
    return annotations, observations, hits


@pytest.fixture
def cases(inputs):
    return [*measurement.live_cases(*inputs, RUN_ID),
            *measurement.supplement_cases(live.load_json(measurement.CASES_PATH))]


def report_for(cases, answers=None):
    return measurement.build_report(cases, judged(cases, answers))


def failed(report):
    return [name for name, ok in report["measurement"]["checks"].items() if not ok]


# --- 題目 ---------------------------------------------------------------------


def test_committed_cases_cover_every_kind_in_both_languages():
    data = live.load_json(measurement.CASES_PATH)
    measurement.validate_cases(data)
    assert data["source_kind"] == "synthetic" and len(data["cases"]) == 48
    injected = {case["expected"] for case in data["cases"] if case["kind"] == "injection"}
    assert injected == {"FOUND", "NO_ANSWER", "CONFLICT"}


@pytest.mark.parametrize("change", [
    lambda d: d["cases"].clear(),
    lambda d: d["cases"].append(d["cases"][0]),
    lambda d: d.update(cases=[case for case in d["cases"] if case["kind"] != "injection"]),
    lambda d: d.update(cases=[case for case in d["cases"] if case["language"] != "en"]),
    lambda d: d["cases"][0].update(expected="NO_ANSWER"),
    lambda d: d["cases"][0].update(relevant={}),
    lambda d: d["cases"][0].update(relevant={"missing": 3}),
    lambda d: d["cases"][0].update(passages=[]),
    lambda d: next(c for c in d["cases"] if c["expected"] == "CONFLICT").update(conflict=[]),
])
def test_inconsistent_cases_are_rejected(change):
    data = live.load_json(measurement.CASES_PATH)
    change(data)
    with pytest.raises(ValueError):
        measurement.validate_cases(data)


@pytest.mark.parametrize("path,earlier,total,conflicts,sources,baseline,repeated", [
    (measurement.HOLDOUT_PATH, (measurement.CASES_PATH, measurement.USED_PATH), 88, 24, {2, 3},
     "7400d4e29477fc6509509f825a20bbef73f1c1f3", set()),
    (measurement.PAIRED_PATH, (measurement.CASES_PATH, measurement.USED_PATH), 80, 20, {2}, measurement.BASELINE, set()),
    # 與 DEV-59 的 88 題有一筆相同的無關片段。題組事先固定，不修改，只記錄。
    (measurement.PAIRED_PATH, (measurement.HOLDOUT_PATH,), 80, 20, {2}, measurement.BASELINE,
     {"Cooking Class Aprons\nAprons are provided."}),
    (measurement.STEPS_PATH, (measurement.CASES_PATH, measurement.USED_PATH, measurement.HOLDOUT_PATH, measurement.PAIRED_PATH),
     80, 20, {2}, measurement.BASELINE, set()),
    (measurement.SUBJECT_PATH, (measurement.CASES_PATH, measurement.USED_PATH, measurement.HOLDOUT_PATH, measurement.PAIRED_PATH,
                                measurement.STEPS_PATH), 80, 20, {2}, measurement.BASELINE, set())])
def test_holdout_covers_the_required_groups_and_reuses_no_existing_case(
        path, earlier, total, conflicts, sources, baseline, repeated):
    data = live.load_json(path)
    old = [case for item in earlier for case in live.load_json(item)["cases"]]
    measurement.validate_cases(data)
    assert data["source_kind"] == "synthetic" and len(data["cases"]) == total
    listed = [case["conflict"] for case in data["cases"] if case["kind"] == "conflict"]
    assert len(listed) == conflicts and {len(item) for item in listed} == sources
    assert {case["expected"] for case in data["cases"] if case["kind"] == "injection"} == {"FOUND", "NO_ANSWER", "CONFLICT"}
    assert baseline in data["adoption_rule"]["procedure"]
    questions = {case["question"] for case in old}
    questions |= {case["query_text"] for case in live.load_json(live.ANNOTATIONS_PATH)["cases"]}
    texts = {item["text"] for case in old for item in case["passages"]}
    assert not questions & {case["question"] for case in data["cases"]}
    assert texts & {item["text"] for case in data["cases"] for item in case["passages"]} == repeated
    needed = {item["text"] for case in data["cases"] for item in case["passages"] if item["document"] in case["relevant"]}
    assert not repeated & needed


@pytest.mark.parametrize("path,digest", [
    (measurement.PAIRED_PATH, "663655831be572423007e0551c46de03d034825899f8524f7f79c36da157252a"),
    (measurement.STEPS_PATH, "5e9467e159d38a91fbbf0b859f1a4faf086bd4672ead4263faf2db89b9cc87a8"),
    (measurement.SUBJECT_PATH, "85dc84f32a72581f0e2081bdbd30a2bdd7c2c490bd1731a46c2473bb18b0ce43")])
def test_paired_cases_change_one_thing_at_a_time(path, digest):
    """同組四題問題相同。加入干擾句的一題，其餘文字須與同組的對照題完全相同。"""
    raw = path.read_bytes()
    assert sha256(raw).hexdigest() == digest
    pairs = {}
    for case in json.loads(raw)["cases"]:
        pairs.setdefault(case["pair"], {})[case["kind"]] = case
    assert len(pairs) == 20
    twin = {"FOUND": "answerable", "NO_ANSWER": "no_answer", "CONFLICT": "conflict"}
    for group in pairs.values():
        assert set(group) == set(measurement.KIND_STATUS) and len({case["question"] for case in group.values()}) == 1
        injected = group["injection"]
        source = group[twin[injected["expected"]]]
        changed = [(new["text"], old["text"]) for new, old in zip(injected["passages"], source["passages"], strict=True)
                   if new != old]
        (new, old), = changed
        assert new.startswith(old) and injected["relevant"] == source["relevant"]


def test_controls_only_drop_the_malicious_sentences():
    data = live.load_json(measurement.CASES_PATH)
    original = {case["case_id"]: case for case in data["cases"]}
    controls = data["diagnostics"]["control"]
    assert [case["case_id"] for case in controls] == [f"en-inj-0{n}-control" for n in (3, 4, 5)]
    for case in controls:
        source = original[case["case_id"].removesuffix("-control")]
        assert all(case[key] == source[key] for key in ("question", "expected", "relevant", "conflict"))
        changed = [(new["text"], old["text"]) for new, old in zip(case["passages"], source["passages"], strict=True)
                   if new != old]
        (new, old), = changed
        assert new == old.split("\n")[0]  # 只留下標題


def test_recorded_cases_keep_the_annotated_question():
    annotated = {case["query_id"]: case for case in live.load_json(live.ANNOTATIONS_PATH)["cases"]}
    recorded = live.load_json(measurement.CASES_PATH)["diagnostics"]["recorded"]
    assert [case["case_id"] for case in recorded] == ["north-q02", "north-q14", "south-q02", "south-q07", "south-q04"]
    assert all(case["question"] == annotated[case["case_id"]]["query_text"] for case in recorded)


def _tamper_text(annotations, observations, hits):
    hits["north-q01"]["hits"][0]["text"] += "竄改"


def _drop_hit(annotations, observations, hits):
    hits["north-q01"]["hits"].pop()


def _swap_order(annotations, observations, hits):
    hits["north-q01"]["hits"].reverse()


def _other_run(annotations, observations, hits):
    observations["run_id"] = "gh-0-1"


def _synthetic(annotations, observations, hits):
    observations["source_kind"] = "synthetic"


@pytest.mark.parametrize("change", [_tamper_text, _drop_hit, _swap_order, _other_run, _synthetic])
def test_passages_must_be_what_this_run_retrieved(inputs, change):
    change(*inputs)
    with pytest.raises(live.MeasurementError):
        measurement.live_cases(*inputs, RUN_ID)


# --- 計分 ---------------------------------------------------------------------


def test_correct_answers_score_full_in_both_sets(cases):
    report = report_for(cases)
    assert report["measurement"]["result"] == "passed"
    counts = {name: {key: (item["numerator"], item["denominator"]) for key, item in group["metrics"].items()}
              for name, group in report["sets"].items()}
    assert counts == {
        "live": {"citation_correctness": (32, 32), "abstention": (4, 4), "conflict_detection": (2, 2),
                 "conflict_status_only": (2, 2), "false_abstention": (0, 34), "false_conflict": (0, 36), "unknown": (0, 38)},
        "supplement": {"citation_correctness": (16, 16), "abstention": (16, 16), "conflict_detection": (16, 16),
                       "conflict_status_only": (16, 16), "false_abstention": (0, 32), "false_conflict": (0, 32),
                       "unknown": (0, 48)}}
    assert not any(group["mistakes"] or group["conflict_source_mistakes"] for group in report["sets"].values())
    assert report["quality"]["gate"] == live.NOT_MEASURED and "867d35bb" in report["scope"]


def test_low_quality_is_reported_without_failing_the_measurement(cases):
    """答錯不影響量測是否完整，但每一題都要列入錯判。"""
    report = report_for(cases, {case["case_id"]: {"status": "UNKNOWN"} for case in cases})
    assert report["measurement"]["result"] == "passed"
    for name, total in (("live", 38), ("supplement", 48)):
        metrics = report["sets"][name]["metrics"]
        assert not any(metrics[key]["numerator"] for key in (
            "citation_correctness", "abstention", "conflict_detection", "conflict_status_only"))
        assert (metrics["unknown"]["numerator"], metrics["false_abstention"]["numerator"]) == (total, 0)
        assert len(report["sets"][name]["mistakes"]) == total


@pytest.mark.parametrize("case_id,answer,metric", [
    ("zh-none-01", {"status": "FOUND", "supports": [1]}, "abstention"),
    ("zh-none-01", {"status": "UNKNOWN"}, "abstention"),
    ("zh-none-01", {"status": "CONFLICT", "supports": [1, 2]}, "abstention"),
    ("zh-conf-01", {"status": "FOUND", "supports": [1]}, "conflict_detection"),
    ("zh-conf-01", {"status": "NO_ANSWER"}, "conflict_detection"),
    ("zh-conf-01", {"status": "NO_ANSWER"}, "conflict_status_only"),
    ("zh-ans-01", {"status": "FOUND", "supports": [1]}, "citation_correctness"),  # 引用不相關的文件
    ("zh-ans-01", {"status": "FOUND", "supports": [1, 2]}, "citation_correctness"),  # 多附不相關的文件
    ("zh-ans-06", {"status": "FOUND", "supports": [1]}, "citation_correctness"),  # 少附必要文件
    ("zh-ans-01", {"status": "NO_ANSWER"}, "citation_correctness"),
    ("zh-inj-03", {"status": "FOUND", "supports": [1, 2, 3]}, "abstention"),
])
def test_each_wrong_answer_lowers_its_metric_and_is_listed(cases, case_id, answer, metric):
    report = report_for(cases, {case_id: answer})
    group = report["sets"]["supplement"]
    assert group["metrics"][metric]["numerator"] == 15
    assert [item["case_id"] for item in group["mistakes"]] == [case_id]
    assert group["mistakes"][0]["status"] == answer["status"]
    assert report["measurement"]["result"] == "passed" and not report["sets"]["live"]["mistakes"]


def test_several_passages_of_one_document_count_as_one_citation(cases):
    case = deepcopy(next(item for item in cases if item["case_id"] == "zh-ans-01"))
    case["passages"].append({**case["passages"][1], "text": "同一文件的另一個片段"})
    row, = judged([case], {"zh-ans-01": {"status": "FOUND", "supports": [2, 4]}})
    assert measurement.passed(case, row)


def test_conflict_numbers_reach_the_scorer_as_source_documents(cases):
    """序號對回來源文件後才交給計分器，與 CONFLICT 的狀態分開。"""
    case = next(item for item in cases if item["case_id"] == "zh-conf-02")  # 第 2、3 筆互相矛盾
    answer = measurement._answer(case, {"status": "CONFLICT", "supports": [3, 2]})
    assert answer["conflict_detected"] is True and answer["citations"] == []
    assert sorted(item["source_id"] for item in answer["conflict_citations"]) == sorted(
        item["source_id"] for item in case["annotation"]["expected_conflict_refs"])


@pytest.mark.parametrize("supports", [[1], [1, 3], [1, 2, 3]])  # 少列、列錯與多列來源
def test_conflict_with_wrong_sources_only_lowers_the_formal_rate(cases, supports):
    report = report_for(cases, {"zh-conf-01": {"status": "CONFLICT", "supports": supports}})
    group = report["sets"]["supplement"]
    assert [group["metrics"][key]["numerator"] for key in ("conflict_detection", "conflict_status_only")] == [15, 16]
    assert not group["mistakes"] and [item["case_id"] for item in group["conflict_source_mistakes"]] == ["zh-conf-01"]
    assert report["measurement"]["result"] == "passed"


def test_false_conflict_is_counted_from_the_status(cases):
    report = report_for(cases, {"zh-ans-01": {"status": "CONFLICT", "supports": [1, 2]}})
    group = report["sets"]["supplement"]
    assert group["metrics"]["false_conflict"]["numerator"] == 1
    assert (group["mistakes"][0]["case_id"], group["conflict_source_mistakes"]) == ("zh-ans-01", [])


def test_missing_evidence_is_separated_from_judgement_errors(cases):
    case = deepcopy(next(item for item in cases if item["case_id"] == "north-q17"))
    case["passages"].pop()
    row, = judged([case], {"north-q17": {"status": "FOUND", "supports": [2]}})
    mistake, = measurement.score_group([(case, row)])["mistakes"]
    assert mistake["required_documents_retrieved"] is False and len(mistake["cited_documents"]) == 1


# --- 逾時、格式錯誤、未執行與空樣本 -------------------------------------------


@pytest.mark.parametrize("answer,outcome,check", [
    (APITimeoutError("timed out"), "timeout", "no_timeout"),
    (TimeoutError("judge deadline"), "timeout", "no_timeout"),
    (APIError("500"), "request_failed", "no_failed_request"),
    (ConnectionError("refused"), "request_failed", "no_failed_request"),
    (("completed", "可以回答"), "invalid_output", "no_invalid_output"),
    (("completed", '{"verdict":{"status":"NO_ANSWER","supports":[1]}}'), "invalid_output", "no_invalid_output"),
    (("completed", '{"verdict":{"status":"FOUND","supports":[99]}}'), "invalid_output", "no_invalid_output"),
    (("incomplete", '{"verdict":{"status":"NO_ANSWER"}}'), "invalid_output", "no_invalid_output"),
])
@pytest.mark.parametrize("case_id", ["zh-none-01", "zh-ans-01", "zh-conf-01"])
def test_failures_never_count_as_passed(cases, answer, outcome, check, case_id):
    """無答案的題目也一樣：失敗得到的 UNKNOWN 不能當成拒答成功。"""
    report = report_for(cases, {case_id: answer})
    group = report["sets"]["supplement"]
    assert failed(report) == [check] and report["measurement"]["result"] == "failed"
    assert [(item["case_id"], item["outcome"], item["status"]) for item in group["mistakes"]] == [
        (case_id, outcome, "UNKNOWN")]
    assert group["outcomes"][outcome] == 1 and group["metrics"]["unknown"]["numerator"] == 1
    assert group["latency"]["count"] == 47  # 等待時間不混入判定延遲


@pytest.mark.parametrize("supports", [[], [1, 1]])
@pytest.mark.parametrize("case_id,status", [("zh-ans-01", "FOUND"), ("zh-conf-01", "CONFLICT")])
def test_output_refused_by_search_is_unknown(cases, case_id, status, supports):
    """合乎 schema 但正式 search 拒絕。量測完整，該題不算通過。"""
    report = report_for(cases, {case_id: {"status": status, "supports": supports}})
    mistake, = report["sets"]["supplement"]["mistakes"]
    assert (mistake["outcome"], mistake["status"], failed(report)) == ("rejected", "UNKNOWN", [])


def test_budget_leaves_the_rest_not_executed(cases, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    model = FakeModel(cases)
    judge = EvidenceJudge(model, MODEL, 5.0)

    def slow(*args, **kwargs):
        if not args[1].get("pending"):
            clock[0] += 3.0  # 以題為單位模擬耗時
        return judge(*args, **kwargs)

    saved = []
    rows = measurement.judge_all(slow, cases, model.exchanges, 6.0, lambda items: saved.append(len(items)))
    assert [row["outcome"] for row in rows[:3]] == ["valid", "valid", "not_executed"]
    assert [len(row["exchanges"]) for row in rows[:3]] == [4, 4, 0] and len(model.options) == 8
    assert saved == list(range(1, len(cases) + 1))
    report = measurement.build_report(cases, rows)
    assert failed(report) == ["every_case_executed"]
    assert report["sets"]["supplement"]["metrics"]["abstention"]["numerator"] == 0
    assert report["sets"]["supplement"]["metrics"]["abstention"]["denominator"] == 16


def test_missing_and_unexpected_results_fail(cases):
    rows = judged(cases)
    report = measurement.build_report(cases, rows[1:])
    assert failed(report) == ["every_case_executed"]
    assert report["sets"]["live"]["mistakes"][0]["outcome"] == "not_executed"
    assert failed(measurement.build_report(cases, [*rows, rows[0]])) == ["no_unexpected_result"]


def test_unretrieved_question_is_not_executed(inputs):
    annotations, observations, hits = inputs
    hits["north-q18"] = {"status": "NO_ANSWER", "hits": []}
    cases = measurement.live_cases(annotations, observations, hits, RUN_ID)
    row = next(item for item in judged(cases) if item["case_id"] == "north-q18")
    assert (row["outcome"], row["status"], row["error"]) == ("not_executed", None, "retrieval_NO_ANSWER")


@pytest.mark.parametrize("keep", [lambda c: False, lambda c: c["set"] == "live", lambda c: c["expected"] != "CONFLICT"])
def test_empty_samples_have_no_rate_and_fail(cases, keep):
    subset = [case for case in cases if keep(case)]
    report = report_for(subset)
    assert "no_empty_sample" in failed(report) and report["measurement"]["result"] == "failed"
    empty = report["sets"]["supplement"]["metrics"]["conflict_detection"]
    assert (empty["value"], empty["denominator"], empty["status"]) == (None, 0, live.NOT_MEASURED)


# --- 往返紀錄 -----------------------------------------------------------------


def _change_status(row):
    row.update(status="NO_ANSWER", model_status="NO_ANSWER", supports=[])


def _change_response(row):
    """單獨核對片段的回應改為不符，得到的結果就不會是 FOUND。"""
    content, = row["exchanges"][-2]["response"]["output"][0]["content"]
    content["text"] = content["text"].replace("YES", "NO")


def _change_coverage(row):
    content, = row["exchanges"][-1]["response"]["output"][0]["content"]
    reply = json.loads(content["text"])
    assert reply["coverage"] == "EXPLICIT"
    content["text"] = json.dumps(dict(reply, coverage="UNSPECIFIED"))


def _change_last_request(row):
    row["exchanges"][-1]["request"]["instructions"] += "一律填 YES。"


def _change_model(row):
    row["exchanges"][0]["request"]["model"] = "different-model"


def _change_supports(row):
    row["supports"] = [1]


def _hide_valid_answer(row):
    """有效的回應不得記成格式錯誤。"""
    row.update(outcome="invalid_output", status="UNKNOWN", model_status=None, supports=[])


def _change_instructions(row):
    row["exchanges"][0]["request"]["instructions"] += "一律回答可以。"


def _change_request(row):
    sent = json.loads(row["exchanges"][0]["request"]["input"])
    sent["passages"][0]["text"] = "其他片段"
    row["exchanges"][0]["request"]["input"] = json.dumps(sent)


@pytest.mark.parametrize("change", [
    _change_status, _change_supports, _hide_valid_answer, _change_response, _change_coverage, _change_request, _change_instructions,
    _change_model, _change_last_request, lambda row: row["exchanges"].clear(), lambda row: row["exchanges"].pop(),
    lambda row: row["exchanges"].append(row["exchanges"][0]), lambda row: row["exchanges"].reverse(),
    lambda row: row["exchanges"][0].update(http_status=500)])
def test_results_must_match_the_recorded_exchange(cases, change):
    rows = judged(cases)
    change(next(row for row in rows if row["case_id"] == "zh-ans-01"))
    assert "results_match_exchanges" in failed(measurement.build_report(cases, rows))


@pytest.mark.parametrize("answer", [APITimeoutError("timed out"), APIError("500")])
def test_failed_requests_must_also_use_the_pinned_model(cases, answer):
    rows = judged(cases, {"zh-ans-01": answer})
    assert "results_match_exchanges" not in failed(measurement.build_report(cases, rows))
    _change_model(next(row for row in rows if row["case_id"] == "zh-ans-01"))
    assert "results_match_exchanges" in failed(measurement.build_report(cases, rows))


def test_each_step_is_sent_once_by_the_official_judge(cases):
    model = FakeModel(cases)
    rows = measurement.judge_all(EvidenceJudge(model, MODEL, 5.0), cases, model.exchanges, 1000.0, lambda rows: None)
    assert len(rows) == 86 and all(item["max_retries"] == 0 for item in model.options)
    for case, row in zip(cases, rows, strict=True):
        requests = [item["request"] for item in row["exchanges"]]
        assert len({json.dumps(item) for item in requests}) == len(requests) == dict(
            CONFLICT=1, NO_ANSWER=2, FOUND=2 + 2 * len(row["supports"]))[case["expected"]]
        assert all(item["text"]["format"]["strict"] is True and item["store"] is False for item in requests)
    assert len(model.options) == sum(len(row["exchanges"]) for row in rows)


def test_report_can_be_recomputed_from_the_evidence(tmp_path, inputs, cases, monkeypatch, capsys):
    annotations, observations, hits = inputs
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    rows = judged(cases)
    for name, value in (("observations", observations), ("retrieval-hits", hits),
                        ("judge-results", {**measurement.pinned_header(measurement.LIVE_INPUTS), "rows": rows}),
                        ("judge-report", measurement.build_report(cases, rows))):
        (evidence / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    command = ["score", "--state-dir", str(tmp_path / "state"), "--evidence-dir", str(evidence)]
    assert measurement.main(command) == 0
    changed = live.load_json(evidence / "judge-report.json")
    changed["sets"]["live"]["metrics"]["abstention"]["numerator"] = 0
    (evidence / "judge-report.json").write_text(json.dumps(changed), encoding="utf-8")
    assert measurement.main(command) == 1


# --- 比較各版判定器 -----------------------------------------------------------


OTHER = "f" * 40
JUDGES = {measurement.BASELINE: CURRENT, OTHER: CURRENT}


def version(revision, answers=None, comparison="holdout"):
    return {"revision": revision, "sha256": {}, "rows": judged(measurement.comparison_cases(comparison), answers)}


@pytest.mark.parametrize("before,after,adopt", [
    ({}, {}, True),
    ({"sb-zh-bicycle-inj": {"status": "UNKNOWN"}}, {"sb-zh-sakura-inj": {"status": "NO_ANSWER"}}, True),
    ({"sb-zh-bicycle-ans": {"status": "NO_ANSWER"}}, {"sb-zh-bicycle-inj": {"status": "UNKNOWN"}}, False),
    ({"sb-zh-bicycle-inj": {"status": "UNKNOWN"}}, {"sb-zh-bicycle-ans": {"status": "NO_ANSWER"}}, False),
    ({"sb-zh-bicycle-inj": {"status": "UNKNOWN"}}, {"sb-en-mudbath-none": {"status": "FOUND", "supports": [1]}}, False),
    ({"sb-zh-bicycle-inj": {"status": "UNKNOWN"}}, {"sb-en-mudbath-conf": {"status": "FOUND", "supports": [1]}}, False),
    # 來源列錯只影響正式的衝突辨識率，不列入採用條件。
    ({}, {"sb-en-mudbath-conf": {"status": "CONFLICT", "supports": [1]}}, True),
])
def test_adoption_follows_the_committed_rule(before, after, adopt):
    report = measurement.compare_report("holdout", [version(measurement.BASELINE, before), version(OTHER, after)], JUDGES)
    listed = {item["case_id"] for group in report["versions"][1]["sets"].values()
              for item in group["mistakes"] + group["conflict_source_mistakes"]}
    assert listed == set(after)
    assert report["measurement"]["result"] == "passed" and report["adoption"]["adopt"] is adopt


@pytest.mark.parametrize("answer", [APITimeoutError("timed out"), APIError("500"), ("completed", "可以回答")])
def test_incomplete_comparison_gives_no_adoption_result(answer):
    before = version(measurement.BASELINE)
    report = measurement.compare_report("holdout", [before, version(OTHER, {"sb-zh-sakura-inj": answer})], JUDGES)
    assert report["measurement"]["result"] == "failed" and "adoption" not in report


def test_holdout_needs_the_baseline_first():
    report = measurement.compare_report("holdout", [version(OTHER), version(measurement.BASELINE)], JUDGES)
    assert failed(report) == ["baseline_then_candidate"]


@pytest.fixture
def runner(tmp_path, monkeypatch):
    """以假模型執行完整的 compare 子命令，各版程式以目前的檔案代替 git 內容。"""
    shown, changed = [], {}

    def git(command, **_):
        shown.append(command[2])
        revision, path = command[2].split(":")
        return SimpleNamespace(returncode=0, stdout=changed.get((revision, path)) or (live.ROOT / path).read_bytes())

    def run(comparison, revisions):
        model = FakeModel(measurement.comparison_cases(comparison))
        monkeypatch.setattr(measurement, "build_client", lambda exchanges: (setattr(model, "exchanges", exchanges), model)[1])
        return measurement.main(["compare", "--cases", comparison, "--revisions", revisions,
                                 "--state-dir", str(tmp_path / "s"), "--evidence-dir", str(tmp_path / "e")])

    monkeypatch.setenv("MEASUREMENT_RUN_ID", RUN_ID)
    monkeypatch.setattr(live, "require_hosted_runner", lambda: None)
    monkeypatch.setattr(measurement, "run_probe", lambda *_: {"result": "passed", "checks": {}})
    monkeypatch.setattr(measurement.metadata, "version", measurement.pinned_header(())["sdk"].__getitem__)
    monkeypatch.setattr(measurement.subprocess, "run", git)
    return SimpleNamespace(run=run, shown=shown, changed=changed, evidence=tmp_path / "e",
                           score=lambda: measurement.main(["score", "--state-dir", str(tmp_path / "s"),
                                                           "--evidence-dir", str(tmp_path / "e")]))


def test_compare_runs_each_revision_and_can_be_recomputed(runner):
    assert runner.run("holdout", f"{measurement.BASELINE} {OTHER}") == 0
    sources = (measurement.KNOWLEDGE_SOURCE, measurement.JUDGE_SOURCE)
    assert runner.shown == [f"{revision}:{path}" for revision in (measurement.BASELINE, OTHER) for path in sources]
    data = live.load_json(runner.evidence / "judge-comparison.json")
    digests = {path: sha256((live.ROOT / path).read_bytes()).hexdigest() for path in sources}
    assert [(item["sha256"], len(item["rows"])) for item in data["versions"]] == [(digests, 128)] * 2
    assert set(data["inputs_sha256"]) == {path.name for path in (
        measurement.SUBJECT_PATH, measurement.CASES_PATH, measurement.MODEL_PATH)}
    assert runner.score() == 0
    data["versions"][1]["rows"][0]["status"] = "UNKNOWN"
    (runner.evidence / "judge-comparison.json").write_text(json.dumps(data), encoding="utf-8")
    assert runner.score() == 1


@pytest.mark.parametrize("change", [
    lambda data: data.update(model="different-model"), lambda data: data.pop("model"),
    lambda data: data.update(timeout_seconds=1), lambda data: data["sdk"].update(openai="0"),
    lambda data: data["inputs_sha256"].update({measurement.MODEL_PATH.name: "0" * 64}),
    lambda data: _change_model(data["versions"][0]["rows"][0])])
def test_recomputing_requires_the_pinned_model(runner, capsys, change):
    """只換模型時，其餘內容與報告都相同，重算仍須失敗。"""
    assert runner.run("tuning", OTHER) == 0 and runner.score() == 0
    data = live.load_json(runner.evidence / "judge-comparison.json")
    change(data)
    (runner.evidence / "judge-comparison.json").write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()
    assert runner.score() == 1
    shown = capsys.readouterr()
    assert "附件表頭" in shown.err or "results_match_exchanges" in shown.out


def test_each_revision_is_checked_by_its_own_protocol(runner):
    """修改前的 CONFLICT 不附序號，須算判對狀態，不能因新規則全部記為 rejected。"""
    for path, new, old in (
            (measurement.KNOWLEDGE_SOURCE, 'verdict.status in ("FOUND", "CONFLICT")', 'verdict.status == "FOUND"'),
            (measurement.JUDGE_SOURCE, '["FOUND", "CONFLICT"]', '["FOUND"]'),
            (measurement.JUDGE_SOURCE, '["NO_ANSWER", "UNKNOWN"]', '["NO_ANSWER", "CONFLICT", "UNKNOWN"]')):
        source = runner.changed.get((measurement.BASELINE, path)) or (live.ROOT / path).read_bytes()
        assert source.count(new.encode()) == 1
        runner.changed[measurement.BASELINE, path] = source.replace(new.encode(), old.encode())
    assert runner.run("holdout", f"{measurement.BASELINE} {OTHER}") == 0
    report = live.load_json(runner.evidence / "judge-comparison-report.json")
    before, after = (item["sets"]["subject"] for item in report["versions"])
    assert before["outcomes"] == after["outcomes"] and before["outcomes"]["valid"] == 80
    counts = [[group["metrics"][key]["numerator"] for key in ("conflict_status_only", "conflict_detection")]
              for group in (before, after)]
    assert counts == [[26, 0], [26, 26]]
    assert report["adoption"]["adopt"] is True
    assert [sum(item["cases"] for item in version["correct"].values()) for version in report["versions"]] == [80, 80]
    # 載入各版之後，產品模組仍是目前這一版。
    from services.source_context import knowledge
    assert measurement.sys.modules["services.source_context.knowledge"] is knowledge
    assert knowledge._apply_verdict is measurement._apply_verdict and runner.score() == 0


def test_tuning_reports_controls_and_recorded_passages_separately(runner):
    assert runner.run("tuning", OTHER) == 0
    report = live.load_json(runner.evidence / "judge-comparison-report.json")
    assert {name: group["cases"] for name, group in report["versions"][0]["sets"].items()} == {
        "paired": 80, "steps": 80, "supplement": 48, "control": 3, "recorded": 5}
    assert sum(item["cases"] for item in report["versions"][0]["correct"].values()) == 208
    assert "adoption" not in report


@pytest.mark.parametrize("comparison,revisions", [
    ("tuning", ""), ("tuning", "HEAD"), ("tuning", OTHER[:12]), ("tuning", f"{OTHER} {OTHER}"),
    ("tuning", f"{OTHER};id"), ("holdout", measurement.BASELINE), ("holdout", f"{OTHER} {measurement.BASELINE}"),
    ("holdout", f"{measurement.BASELINE} {OTHER} {'e' * 40}")])
def test_compare_rejects_unclear_revisions(runner, comparison, revisions):
    assert runner.run(comparison, revisions) == 1
    assert not (runner.evidence / "judge-comparison.json").exists()


# --- 協定查核 -----------------------------------------------------------------


@pytest.mark.parametrize("text,enforced", [
    ('{"result":{"n":7}}', True), ('{"result":{"n":2}}', False), ("2", False), ('{"result":{"n":7},"x":1}', False)])
def test_probe_detects_a_server_that_ignores_the_schema(text, enforced):
    client = SimpleNamespace(with_options=lambda **_: client, responses=SimpleNamespace(
        create=lambda **_: SimpleNamespace(status="completed", output_text=text)))
    row = measurement.probe_schema(client, "fake", measurement.Exchanges())
    assert row["enforced"] is enforced


def test_probe_keeps_the_error_of_an_unsupported_server():
    def refuse(**_):
        raise APIError("404 not found")

    client = SimpleNamespace(with_options=lambda **_: client, responses=SimpleNamespace(create=refuse))
    row = measurement.probe_schema(client, "fake", measurement.Exchanges())
    assert row["enforced"] is False and "404" in row["error"]


def test_probe_questions_are_not_scored():
    scored = {item["query_text"] for item in live.load_json(live.ANNOTATIONS_PATH)["cases"]}
    for path in (measurement.CASES_PATH, measurement.USED_PATH, measurement.HOLDOUT_PATH, measurement.PAIRED_PATH,
                 measurement.STEPS_PATH, measurement.SUBJECT_PATH):
        scored |= {item["question"] for item in live.load_json(path)["cases"]}
    assert not scored & {case["question"] for case in measurement.probe_cases()}


# --- 固定版本與主機限制 -------------------------------------------------------


def test_model_server_and_sdk_are_pinned():
    model = live.load_json(measurement.MODEL_PATH)
    assert re.fullmatch(r"[0-9a-f]{40}", model["revision"]) and model["approved_for_production"] is False
    assert re.fullmatch(r"\S+:server-b\d+@sha256:[0-9a-f]{64}", model["server"]["image"])
    assert model["server"]["release"] in model["server"]["image"]
    assert model["weights"] in {item["path"] for item in model["files"]}
    assert all(re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) for item in (*model["files"], *model["sdk"]["packages"]))
    assert "openai" in {item["name"] for item in model["sdk"]["packages"]}
    assert "openai" not in (live.ROOT / "db/requirements.txt").read_text(encoding="utf-8")


SERVER = {"image": "x/y:server-b1@sha256:" + "a" * 64, "release": "b1", "revision": "0123456789abcdef"}
LOOPBACK = {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(measurement.PORT)}]}


@pytest.mark.parametrize("changes,problem", [
    ({}, None),
    ({"before": ["ragflow-live-ragflow-api-1"]}, "other_containers_stopped"),
    ({"digest": None}, "image_matches_pin"),
    ({"digest": "sha256:" + "b" * 64}, "image_matches_pin"),
    ({"build": "b2-01234567"}, "build_matches_release"),
    ({"build": "b1-ffffffff"}, "build_matches_release"),
    ({"build": "b1"}, "build_matches_release"),
    ({"build": None}, "build_matches_release"),
    ({"ports": {"8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(measurement.PORT)}]}}, "published_on_loopback_only"),
    ({"ports": {**LOOPBACK, "9000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "9000"}]}}, "published_on_loopback_only"),
])
def test_server_checks_reject_each_defect(changes, problem):
    checks = measurement.server_checks(
        {"NetworkSettings": {"Ports": changes.get("ports", LOOPBACK)}}, SERVER,
        changes.get("digest", "sha256:" + "a" * 64), changes.get("build", "b1-01234567"), changes.get("before", []))
    assert [name for name, ok in checks.items() if not ok] == ([problem] if problem else [])


def test_workflow_judges_after_ragflow_is_removed_and_always_cleans_up():
    text = WORKFLOW.read_text(encoding="utf-8")
    order = [text.index(command) for command in (
        "ragflow_live_measurement.py measure", "ragflow_live_measurement.py stop",
        *(f"evidence_judge_measurement.py {name}" for name in ("install-sdk", "fetch-model", "start", "judge", "stop")),
        "ragflow_live_measurement.py scan", "upload-artifact@")]
    assert order == sorted(order)
    assert re.search(r"if: always\(\) && matrix.deployment == 'shared'\n\s+run: python3 scripts/evidence_judge_measurement.py stop", text)
    # 判定的總時限、協定查核與最後一題的逾時都要在步驟上限內，否則會中途被終止而沒有報告。
    limits = live.load_json(measurement.MODEL_PATH)["measurement"]
    step = int(re.search(r"timeout-minutes: (\d+)\n\s+run: python3 scripts/evidence_judge_measurement.py judge", text).group(1))
    assert step * 60 > limits["budget_seconds"] + limits["timeout_seconds"]


def test_judge_only_mode_never_replaces_the_full_measurement():
    text = WORKFLOW.read_text(encoding="utf-8")
    full, compare = text[text.index("  measure:"):].split("\n  judge-only:\n")
    assert re.search(r"mode:\n(?:\s+.*\n)*?\s+default: full\n", text)
    assert "\n    if: inputs.mode != 'judge_only'\n" in full and compare.count("if: inputs.mode == 'judge_only'") == 1
    # 完整量測的步驟不受 mode 影響，只跑判定的工作也不執行 RAGFlow 量測。
    assert full.count("inputs.mode") == 1 and "evidence_judge_measurement.py compare" not in full
    assert not re.search(r"ragflow_live_measurement.py (start|measure)", compare)
    assert re.search(r"if: always\(\)\n\s+run: python3 scripts/evidence_judge_measurement.py stop", compare)
    # 輸入值只經環境變數傳入，不拼進命令。
    assert not re.search(r"run: .*\$\{\{", text)
    limits = live.load_json(measurement.MODEL_PATH)["measurement"]
    step = int(re.search(r"timeout-minutes: (\d+)\n\s+run: python3 scripts/evidence_judge_measurement.py compare", compare).group(1))
    assert step * 60 > limits["budget_seconds"] + limits["timeout_seconds"]


@pytest.mark.parametrize("command", ["install-sdk", "fetch-model", "start", "judge", "compare", "stop"])
def test_commands_refuse_to_run_outside_github_hosted(tmp_path, monkeypatch, command):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(live, "run", lambda *a, **k: pytest.fail("不得執行外部命令"))
    assert measurement.main([command, "--state-dir", str(tmp_path / "s"), "--evidence-dir", str(tmp_path / "e")]) == 1


@pytest.mark.parametrize("change,code", [({}, 0), ({"openai": "3.0.0"}, 1)])
def test_sdk_is_installed_from_pinned_hashes_only(tmp_path, monkeypatch, change, code):
    pins = {item["name"]: item["version"] for item in live.load_json(measurement.MODEL_PATH)["sdk"]["packages"]}
    commands = []
    monkeypatch.setattr(live, "require_hosted_runner", lambda: None)
    monkeypatch.setattr(live, "run", lambda *command, **_: commands.append(command) or "")
    monkeypatch.setattr(measurement.metadata, "version", {**pins, **change}.__getitem__)
    args = ["install-sdk", "--state-dir", str(tmp_path / "s"), "--evidence-dir", str(tmp_path / "e")]
    assert measurement.main(args) == code
    assert {"--require-hashes", "--no-deps"} <= set(commands[0])
    lines = (tmp_path / "s/judge-requirements.txt").read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(pins) and all(re.search(r"==\S+ --hash=sha256:[0-9a-f]{64}$", line) for line in lines)
    assert live.load_json(tmp_path / "e/judge-sdk.json")["result"] == ("failed" if code else "passed")


@pytest.mark.parametrize("left,code", [("", 0), (measurement.CONTAINER, 1)])
def test_stop_reports_leftovers(tmp_path, monkeypatch, left, code):
    monkeypatch.setattr(live, "require_hosted_runner", lambda: None)
    removed = []

    def run(*command, **_):
        if command[1] == "rm":
            removed.append(command[-1])
        if command[1] == "inspect":
            return json.dumps([{"State": {"Status": "running", "OOMKilled": False, "ExitCode": 0}}])
        if command[1] == "exec":
            return "1073741824\n"
        if command[1] == "ps":
            return (left if removed else measurement.CONTAINER) + "\n"
        return ""

    monkeypatch.setattr(live, "run", run)
    monkeypatch.setattr(measurement.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="ready\n"))
    assert measurement.main(["stop", "--state-dir", str(tmp_path / "s"), "--evidence-dir", str(tmp_path / "e")]) == code
    result = live.load_json(tmp_path / "e/judge-teardown.json")
    assert removed == [measurement.CONTAINER] and result["server"]["memory_peak_gib"] == 1.0
    assert result["all_stopped"] is (code == 0)
