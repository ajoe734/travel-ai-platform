"""從受管 HTTP 導入與正式來源流程，驗證提交後的題庫事件。只替換資料庫與外部 I/O。"""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from services.application.__main__ import create_dev_application
from services.application.threads import create_application
from services.onboarding.question_bank import QuestionBankProviders, managed_onboarding
from services.onboarding.service import Onboarding
from services.source_context import question_bank as qb
from services.source_context.evidence_judge import EvidenceJudge
from services.workbench.repository import PostgresWorkbenchRepository
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.application.test_merchant_knowledge import document_query
from tests.full_v1.application.test_single_entry_assembly import ORG, _merchant, _prod_config
from tests.full_v1.onboarding.question_bank_fixture import ManagedMerchant, Merchant
from tests.full_v1.source_context import test_ragflow_sync_unit as unit
from tests.full_v1.source_context.test_question_bank import (
    BREAKFAST, BREAKFAST_FACT, OTHER_BREAKFAST, OTHER_BREAKFAST_FACT, TRANSFER, TRANSFER_FACT,
)


def application(monkeypatch, store, onboarding):
    # 登入與 SQL 連線為合成資料。仍經 Application、StoreServices 和每次交易的據點檢查。
    actor = store.session.actor
    user = replace(_merchant(), tenant_id=store.tenant, actor={"actor_kind": "EMPLOYEE", "actor_id": actor})
    repository = PostgresWorkbenchRepository(lambda: nullcontext(store.db), actor_id=actor)

    orig_command = store.session.command

    class _Scope(tuple):
        principal = SimpleNamespace(org_id=ORG)

    @contextmanager
    def command(scope):
        with orig_command(scope) as ctx:
            ctx.scope = _Scope(ctx.scope)
            yield ctx

    monkeypatch.setattr(store.session, "command", command)

    def session(conn, *, organization_id, actor_id):
        assert conn is store.db and organization_id == ORG and actor_id == actor
        return store.session

    execute = store.db.execute

    def query(sql, params=()):
        if "FROM tenant WHERE organization_id" in sql:
            return SimpleNamespace(fetchone=lambda: (store.tenant, "PRODUCTION"))
        if "FROM store_membership m" in sql:
            assert params[:2] == (store.tenant, actor) and params[2] == ["MANAGER"]
            return SimpleNamespace(fetchone=lambda: (1,) if store.db.roles[store.scope] == "MANAGER" else None)
        statement = " ".join(sql.split())
        projection = document_query(store.db, store.tenant, None, statement, params)
        if projection is not None:
            return projection
        if statement.startswith(("SELECT revision,recorded_at,detail", "SELECT DISTINCT f.service,f.predicate")):
            return []
        if "FROM context_dependency d" in statement:
            return SimpleNamespace(fetchall=lambda: [])
        return execute(sql, params)

    selected = SimpleNamespace(principal=SimpleNamespace(org_id=ORG))
    monkeypatch.setattr(unit._FakeCtx, "scope", selected, raising=False)
    monkeypatch.setattr(store.db, "execute", query)
    monkeypatch.setattr(store.db, "cursor", lambda **_: nullcontext(store.db), raising=False)
    monkeypatch.setattr("services.application.store.StoreSession", session)
    return create_application(**_prod_config(
        repository=repository, sessions=SimpleNamespace(resolve=lambda _: user),
        organization_id=ORG, onboarding=onboarding,
    ))


def post(app, action, expected_revision=1, channel="LINE", **args):
    return call(app, "POST", "/v1/onboarding/commands", token="m", body={
        "action": action, "channel": channel, "expected_revision": expected_revision, "args": args,
    })[:2]


def current_document(app, action, **args):
    status, projection, _ = call(app, "GET", "/v1/onboarding?channel=LINE", token="m")
    assert status == 200, projection
    document = next(
        d for d in projection["documents"]
        if d["source_id"] == args["source_id"] and d["revision"] == args["revision"]
    )
    return post(app, action, expected_version=document["version"], **args)


def events(store):
    return [a for a, _, _ in store.db.audits if a.startswith("QUESTION_BANK_")]


@pytest.mark.parametrize("trigger", ["START", "INDEXED", "WITHDRAW", "REDELIVERY"])
def test_managed_source_notification(monkeypatch, trigger):
    store = Merchant()
    app = application(monkeypatch, store, store.api)
    assert app._store.dispatcher.index_change_coordinator is store.coordinator
    if trigger == "START":
        early = app._store.dispatcher.reconcile_document_index(
            store.session, store.scope, **store.target, ingestion_connector=store.connector)
        assert early["index_state"] == "INDEXED"
        assert early["index_change"]["status"] == "ONBOARDING_NOT_STARTED"
        assert early["index_change"]["retryable"] and not store.asked

    status, result = post(app, "START", 0, services=["lodging"], work=["faq"])
    assert status == 200 and result["revision"] == 1
    if trigger == "START":
        indexed, = result["question_bank_refresh"]
    else:
        assert not events(store)
        status, result = current_document(app, "RECONCILE_SOURCE", **store.target)
        assert status == 200, result
        indexed = result["source"]
    assert indexed["index_state"] == "INDEXED"
    assert indexed["index_change"]["status"] == "MEASURED", indexed
    assert store.bank().business["key"] == "lodging"
    assert store.items("ANSWERABLE")[0]["basis"][0]["source_id"] == store.source

    if trigger == "WITHDRAW":
        status, result = current_document(app, "WITHDRAW_SOURCE", **store.target, reason="舊公告下架")
        assert status == 200 and result["source"]["index_state"] == "DELETED", result
        assert result["source"]["index_change"]["status"] == "MEASURED"
        assert store.items("WITHDRAWN") and not store.items("ANSWERABLE")
        assert store.engine.calls.count("DELETE") == 1
    if trigger == "REDELIVERY":
        assert current_document(app, "RECONCILE_SOURCE", **store.target)[1]["source"]["index_change"]["status"] == "UNCHANGED"

    before = [list(group) for group in (store.asked, store.labelled, store.observed, store.engine.calls)]
    for action in ("SOURCE_REPLAY", "REPLAY_SOURCE"):
        status, result = current_document(app, action, **store.target)
        assert status == 200 and result["source"]["index_change"]["status"] == "UNCHANGED"
    if trigger == "WITHDRAW":
        status, result = current_document(app, "SOURCE_WITHDRAW", **store.target, reason="舊公告下架")
        assert status == 200 and result["source"]["index_change"]["status"] == "UNCHANGED"
    assert before == [store.asked, store.labelled, store.observed, store.engine.calls]
    assert events(store) == [qb.FREEZE, qb.MEASURE_START, qb.MEASURE_RESULT] * (2 if trigger == "WITHDRAW" else 1)
    assert len(store.db.revisions) == 1


def test_five_kinds_follow_revision_and_withdrawal_through_managed_commands(monkeypatch):
    store = Merchant()
    store.questions["CONFLICT", "breakfast"] = "早餐是什麼時段？"
    store.questions["ANSWERABLE", "接駁"] = "接駁要多早預約？"
    app = application(monkeypatch, store, store.api)
    assert post(app, "START", 0, services=["lodging"], work=["faq"])[0] == 200

    def send(action, target, **args):
        status, result = current_document(app, action, **target, **args)
        assert status == 200, result
        return result["source"]["index_change"]

    assert send("RECONCILE_SOURCE", store.target)["status"] == "MEASURED"
    other, transfer = store.stage(OTHER_BREAKFAST, OTHER_BREAKFAST_FACT), store.stage(TRANSFER, TRANSFER_FACT)
    for target in (other, transfer):
        assert send("RECONCILE_SOURCE", target)["status"] == "MEASURED"
    assert {i["kind"] for i in store.items()} == {"ANSWERABLE", "CONFLICT", "NO_ANSWER", "MALICIOUS"}
    breakfast = {i["item_id"] for i in store.items() if i["topic"] == "breakfast"}
    assert {b["source_id"] for b in store.items("CONFLICT")[0]["basis"]} == {store.source, other["source_id"]}

    # 換版只重測接駁題，早餐題保留識別與結果。
    revised = store.stage(("機場接駁須於搭乘的三天前預約。",), ("transfer", "三天前", "接駁須於搭乘的三天前預約"),
                          source=transfer["source_id"], revision=2)
    change = send("RECONCILE_SOURCE", revised)
    item, = [i for i in store.items("ANSWERABLE") if i["topic"] == "transfer"]
    assert item["item_id"] in change["measurement"]["measured"] and item["basis"][0]["revision"] == 2
    assert breakfast.isdisjoint(change["measurement"]["measured"])

    change = send("WITHDRAW_SOURCE", revised, reason="停駛")
    withdrawn, = store.items("WITHDRAWN")
    assert withdrawn["item_id"] in change["measurement"]["measured"] and withdrawn["basis"][0]["revision"] == 2
    assert breakfast.isdisjoint(change["measurement"]["measured"])
    assert breakfast == {i["item_id"] for i in store.items() if i["topic"] == "breakfast"}
    for item in store.items():
        for basis in item["basis"]:
            row = store.db.doc_syncs[store.tenant, basis["source_id"], basis["revision"]]
            assert basis["source_hash"] == row["source_hash"] and basis["external_ref"] == row["source_uri"]

    before = [len(calls) for calls in (store.asked, store.labelled, store.observed)]
    assert send("REPLAY_SOURCE", revised)["status"] == "UNCHANGED"
    assert before == [len(calls) for calls in (store.asked, store.labelled, store.observed)]
    report = qb.score_bank(store.bank())
    assert report["gate"]["live_acceptance_eligible"] is False
    assert qb.build_annotations(store.bank())["source_kind"] == "auto_generated"


def test_managed_assembly_runs_index_revision_withdrawal_and_replay_with_formal_components(monkeypatch):
    """協作器由 managed_onboarding 建立，出題、盲標與檢索都走正式元件，測試沒有注入協作器。"""
    store = ManagedMerchant()
    # 合成來源的有效期固定，檢索連接器改讀同一時刻。
    monkeypatch.setattr("connectors.ragflow.retrieval._now_utc", lambda _: unit.BASE_TIME)
    bank = store.api.question_bank
    assert isinstance(bank.author, qb.QuestionAuthor) and isinstance(bank.label, EvidenceJudge)
    app = application(monkeypatch, store, store.api)
    assert app._store.dispatcher.index_change_coordinator is bank
    assert post(app, "START", 0, services=["lodging"], work=["faq"])[0] == 200

    def send(action, target, **args):
        before = len(events(store)), len(store.sent), len(store.author_sent)
        status, result = current_document(app, action, **target, **args)
        assert status == 200, result
        change = result["source"]["index_change"]
        return change, events(store)[before[0]:], len(store.sent) - before[1], len(store.author_sent) - before[2]

    round_trip = [qb.FREEZE, qb.MEASURE_START, qb.MEASURE_RESULT]
    change, seen, searched, _ = send("RECONCILE_SOURCE", store.target)
    assert change["status"] == "MEASURED" and seen == round_trip
    assert searched == len(change["measurement"]["measured"]) == len(store.bank().scorable())
    breakfast, = store.items("ANSWERABLE")
    kept = store.bank().results[breakfast["item_id"]]
    assert (breakfast["author"], breakfast["labeler"]) == ("synthetic-author", "synthetic-label")
    assert [r["question"] for r in change["merchant"]["can_answer"]] == ["早餐幾點開始？"]

    # 新增、換版與撤回接駁文件，每次只標註與檢索受影響的題目。
    judged = len(store.label_sent)
    transfer = store.stage(TRANSFER, TRANSFER_FACT)
    store.questions["ANSWERABLE", "接駁"] = "接駁要多早預約？"
    change, seen, searched, _ = send("RECONCILE_SOURCE", transfer)
    assert change["status"] == "MEASURED" and seen == round_trip
    revised = store.stage(("機場接駁須於搭乘的三天前預約。",), ("transfer", "三天前", "接駁須於搭乘的三天前預約"),
                          source=transfer["source_id"], revision=2)
    for action, args in (("RECONCILE_SOURCE", {}), ("WITHDRAW_SOURCE", dict(reason="停駛"))):
        change, seen, searched, _ = send(action, revised, **args)
        assert change["status"] == "MEASURED" and seen == round_trip, change
        assert 0 < searched == len(change["measurement"]["measured"]) < len(store.bank().scorable())
        assert breakfast["item_id"] not in change["measurement"]["measured"]
        assert store.bank().results[breakfast["item_id"]] == kept
        # 重播同一事件不再出題、標註、檢索或寫入。
        labelled = len(store.label_sent)
        assert send("REPLAY_SOURCE", revised)[1:] == ([], 0, 0) and len(store.label_sent) == labelled
    assert store.items("WITHDRAWN")[0]["basis"][0]["revision"] == 2
    assert breakfast in store.items("ANSWERABLE")
    assert breakfast["question"] not in {json.loads(body["input"])["question"] for body in store.label_sent[judged:]}

    # 憑證參照來自據點登記，模型請求不帶租戶、來源識別或檔案位置。
    assert set(store.credentials) == {store.case.cred_ref}
    outgoing = str([body["input"] for body in store.author_sent + store.label_sent])
    assert not any(text in outgoing for text in (store.tenant, store.source, transfer["source_id"], "gs://"))


def test_managed_assembly_rejects_missing_or_shared_providers():
    store = ManagedMerchant()
    for change in (
        dict(label_model="synthetic-author"), dict(label_model=" synthetic-author "), dict(author_model=""),
        dict(label_client=None), dict(read_text=None), dict(credential_resolver=None), dict(retrieval_transport=None),
        dict(retrieval_capability=None), dict(ingestion_connector_for=None),
    ):
        with pytest.raises(ValueError):
            managed_onboarding({}, QuestionBankProviders(**dict(store.providers, **change)))
    with pytest.raises(ValueError):
        managed_onboarding({}, None)
    with pytest.raises(ValueError):
        managed_onboarding({}, QuestionBankProviders(**dict(store.providers, model_timeout_seconds=0)))


def test_disagreement_returns_a_merchant_question_without_scoring_or_source_text(monkeypatch):
    store = Merchant()
    # 文件只說明供應時間。出題者以為有菜單，盲標者依原文判定沒有答案。
    question = store.questions["ANSWERABLE", "breakfast"] = "早餐有哪些餐點？"
    app = application(monkeypatch, store, store.api)
    assert post(app, "START", 0, services=["lodging"], work=["faq"])[0] == 200
    status, result = current_document(app, "RECONCILE_SOURCE", **store.target)
    assert status == 200
    evidence, = [payload for text, payload in store.labelled if text == question]
    assert set(evidence) == {"citations"} and all(set(c) == {"chunk"} for c in evidence["citations"])
    item, = store.items("ANSWERABLE")
    assert (item["status"], item["reason"]) == ("EXCLUDED", "LABELED_NO_ANSWER")
    assert item["item_id"] not in store.observed

    view = result["source"]["index_change"]["merchant"]
    prompt, = [q for q in view["questions"] if q["question_id"] == item["item_id"]]
    assert prompt["code"] == "CONFIRM_CONTENT" and question in prompt["text"]
    assert prompt["source_ids"] == [store.source] and not view["can_answer"]
    assert view["status"] == "CURRENT" and view["quality"]["formal_acceptance"] is False
    assert store.payloads[store.source].source_uri not in str(result)
    assert all(passage not in str(result) for passage in store.texts[store.source].passages)


def test_replay_after_retrieval_failure_only_retries_missing_observation(monkeypatch):
    store = Merchant()
    app = application(monkeypatch, store, store.api)
    assert post(app, "START", 0, services=["lodging"], work=["faq"])[0] == 200
    store.fail_next = True
    status, result = current_document(app, "RECONCILE_SOURCE", **store.target)
    assert status == 200
    change = result["source"]["index_change"]
    assert change["status"] == "INCOMPLETE" and change["retryable"]
    missing, = change["measurement"]["incomplete"]
    before = list(store.asked), list(store.labelled), list(store.observed)
    status, result = current_document(app, "REPLAY_SOURCE", **store.target)
    assert status == 200 and result["source"]["index_change"]["measurement"]["measured"] == [missing]
    assert (store.asked, store.labelled, store.observed[:-1]) == before
    assert store.observed[-1] == missing and store.engine.calls == ["GET"]
    assert events(store) == [qb.FREEZE, qb.MEASURE_START, qb.MEASURE_RESULT, qb.MEASURE_START, qb.MEASURE_RESULT]


def test_unconfigured_or_replaced_dependencies_cannot_start_source_work(monkeypatch):
    store = Merchant()
    app = application(monkeypatch, store, Onboarding({}))
    for action in ("SOURCE", "REPLAY_SOURCE", "WITHDRAW_SOURCE"):
        status, error = post(app, action, **store.target)
        assert (status, error["code"]) == (422, "CAPABILITY_UNAVAILABLE")
    status, error = post(app, "START", 0, services=["lodging"], sources=[store.source])
    assert (status, error["code"]) == (422, "CAPABILITY_UNAVAILABLE")
    status, error = post(app, "RECONCILE_SOURCE", **store.target)
    assert (status, error["code"]) == (422, "CAPABILITY_UNAVAILABLE")
    assert not store.db.revisions

    service = Onboarding({}, question_bank=store.coordinator)
    app = application(monkeypatch, store, service)
    assert post(app, "START", 0, services=["lodging"], work=["faq"])[0] == 200
    for action, args in (("RECONCILE_SOURCE", {}), ("WITHDRAW_SOURCE", {"reason": "停用"})):
        status, error = post(app, action, **store.target, **args)
        assert (status, error["code"]) == (422, "CAPABILITY_UNAVAILABLE")
    service.source_dispatcher = None
    status, error = post(app, "SOURCE_REPLAY", **store.target)
    assert (status, error["code"]) == (422, "CAPABILITY_UNAVAILABLE")
    assert not store.engine.calls and not store.asked and not events(store)


@pytest.mark.parametrize(("action", "args"), [
    ("START", dict(services=["lodging"], work=["faq"])), ("SOURCE", {}), ("RECONCILE_SOURCE", {}),
    ("WITHDRAW_SOURCE", dict(reason="停用")), ("SOURCE_WITHDRAW", dict(reason="停用")),
    ("REPLAY_SOURCE", {}), ("SOURCE_REPLAY", {}),
])
def test_default_dev_entry_refuses_every_source_operation(monkeypatch, action, args):
    """``__main__`` 預設沒有題庫協作器。渠道已有索引時，導入、索引、撤回與重播都須拒絕且不留紀錄。"""
    store = Merchant()
    assert store.index(store.source)["index_state"] == "INDEXED"
    monkeypatch.setattr("services.application.__main__.db.connect", lambda _: nullcontext(store.db))
    monkeypatch.setattr("services.application.store.StoreSession", lambda conn, **_: store.session)
    app = create_dev_application("unused")
    tenant = app._sessions.resolve("Bearer dev-merchant").tenant_id
    monkeypatch.setattr(store.session, "switch", lambda selected: store.scope if selected == tenant else None)
    before = list(store.db.audits)
    if action != "START":
        args = dict(args, **store.target)
    status, error, _ = call(app, "POST", "/v1/onboarding/commands", token="dev-merchant", body={
        "action": action, "channel": "LINE", "expected_revision": 0, "args": args})
    assert (status, error["code"]) == (422, "CAPABILITY_UNAVAILABLE")
    assert not store.db.revisions and store.db.audits == before and not store.engine.calls


def test_dev_application_attaches_same_dispatcher_without_authorizing_synthetic_login():
    store = Merchant()
    app = create_dev_application("unused", onboarding=store.api)
    assert app._store.dispatcher is store.api.source_dispatcher
    for action in ("START", "RECONCILE_SOURCE", "REPLAY_SOURCE", "WITHDRAW_SOURCE"):
        status, error, _ = call(app, "POST", "/v1/onboarding/commands", token="dev-merchant",
                                body=dict(action=action, channel="LINE", expected_revision=0))
        assert (status, error["code"]) == (403, "SCOPE_DENIED")
    assert not store.db.revisions and not store.engine.calls


def test_wrong_channel_stale_revision_and_request_overrides_never_resolve_connector(monkeypatch):
    store = Merchant()
    app = application(monkeypatch, store, store.api)
    for channel in ("LINE", "DIRECT"):
        assert post(app, "START", 0, channel, services=["lodging"], work=["faq"])[0] == 200
    for action, args in (("RECONCILE_SOURCE", {}), ("WITHDRAW_SOURCE", {"reason": "停用"}), ("SOURCE_REPLAY", {})):
        assert post(app, action, channel="DIRECT", **store.target, expected_version="v", **args)[0] == 403
        assert post(app, action, **store.target, **args)[0] == 400
        assert post(app, action, 0, **store.target, expected_version="v", **args)[0] == 400
        for option in ("vertical_key", "run_id", "ingestion_connector", "withdraw_governance", "on_index_change"):
            assert post(app, action, **store.target, **args, **{option: False})[0] == 400
    assert not store.resolved and not store.reads and not store.engine.calls and not events(store)


def test_start_without_supplied_sources_cannot_skip_existing_index(monkeypatch):
    store = Merchant()
    app = application(monkeypatch, store, Onboarding({}))
    # 模擬配置前已完成的索引，START 的 args 沒帶 sources。
    assert store.index(store.source)["index_state"] == "INDEXED"
    status, error = post(app, "START", 0, services=["lodging"], work=["faq"])
    assert (status, error.get("code")) == (422, "CAPABILITY_UNAVAILABLE")
    assert not store.db.revisions and not events(store)
    # 另一個沒有索引的渠道仍可執行普通導入。
    assert post(app, "START", 0, "WEB", services=["lodging"], work=["faq"])[0] == 200
