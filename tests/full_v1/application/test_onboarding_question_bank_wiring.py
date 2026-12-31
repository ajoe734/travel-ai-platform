"""從受管 HTTP 導入與正式來源流程，驗證提交後的題庫事件。只替換資料庫與外部 I/O。"""
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from services.application.__main__ import create_dev_application
from services.application.threads import create_application
from services.onboarding.service import Onboarding
from services.source_context import question_bank as qb
from services.workbench.repository import PostgresWorkbenchRepository
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.application.test_single_entry_assembly import ORG, _merchant, _prod_config
from tests.full_v1.onboarding.question_bank_fixture import Merchant
from tests.full_v1.source_context.test_question_bank import (
    BREAKFAST, BREAKFAST_FACT, OTHER_BREAKFAST, OTHER_BREAKFAST_FACT, TRANSFER, TRANSFER_FACT,
)


def application(monkeypatch, store, onboarding):
    # 登入與 SQL 連線為合成資料。仍經 Application、StoreServices 和每次交易的據點檢查。
    actor = store.session.actor
    user = replace(_merchant(), tenant_id=store.tenant, actor={"actor_kind": "EMPLOYEE", "actor_id": actor})
    repository = PostgresWorkbenchRepository(lambda: nullcontext(store.db), actor_id=actor)

    def session(conn, *, organization_id, actor_id):
        assert conn is store.db and organization_id == ORG and actor_id == actor
        return store.session

    monkeypatch.setattr("services.application.store.StoreSession", session)
    return create_application(**_prod_config(
        repository=repository, sessions=SimpleNamespace(resolve=lambda _: user),
        organization_id=ORG, onboarding=onboarding,
    ))


def post(app, action, expected_revision=1, channel="LINE", **args):
    return call(app, "POST", "/v1/onboarding/commands", token="m", body={
        "action": action, "channel": channel, "expected_revision": expected_revision, "args": args,
    })[:2]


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
        status, result = post(app, "RECONCILE_SOURCE", **store.target)
        assert status == 200, result
        indexed = result["source"]
    assert indexed["index_state"] == "INDEXED"
    assert indexed["index_change"]["status"] == "MEASURED", indexed
    assert store.bank().business["key"] == "lodging"
    assert store.items("ANSWERABLE")[0]["basis"][0]["source_id"] == store.source

    if trigger == "WITHDRAW":
        status, result = post(app, "WITHDRAW_SOURCE", **store.target, reason="舊公告下架")
        assert status == 200 and result["source"]["index_state"] == "DELETED", result
        assert result["source"]["index_change"]["status"] == "MEASURED"
        assert store.items("WITHDRAWN") and not store.items("ANSWERABLE")
        assert store.engine.calls.count("DELETE") == 1
    if trigger == "REDELIVERY":
        assert post(app, "RECONCILE_SOURCE", **store.target)[1]["source"]["index_change"]["status"] == "UNCHANGED"

    before = [list(group) for group in (store.asked, store.labelled, store.observed, store.engine.calls)]
    for action in ("SOURCE_REPLAY", "REPLAY_SOURCE"):
        status, result = post(app, action, **store.target)
        assert status == 200 and result["source"]["index_change"]["status"] == "UNCHANGED"
    if trigger == "WITHDRAW":
        status, result = post(app, "SOURCE_WITHDRAW", **store.target, reason="舊公告下架")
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
        status, result = post(app, action, **target, **args)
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


def test_disagreement_returns_a_merchant_question_without_scoring_or_source_text(monkeypatch):
    store = Merchant()
    # 文件只說明供應時間。出題者以為有菜單，盲標者依原文判定沒有答案。
    question = store.questions["ANSWERABLE", "breakfast"] = "早餐有哪些餐點？"
    app = application(monkeypatch, store, store.api)
    assert post(app, "START", 0, services=["lodging"], work=["faq"])[0] == 200
    status, result = post(app, "RECONCILE_SOURCE", **store.target)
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
    status, result = post(app, "RECONCILE_SOURCE", **store.target)
    assert status == 200
    change = result["source"]["index_change"]
    assert change["status"] == "INCOMPLETE" and change["retryable"]
    missing, = change["measurement"]["incomplete"]
    before = list(store.asked), list(store.labelled), list(store.observed)
    status, result = post(app, "REPLAY_SOURCE", **store.target)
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
        assert post(app, action, channel="DIRECT", **store.target, **args)[0] == 403
        assert post(app, action, 0, **store.target, **args)[0] == 400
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
