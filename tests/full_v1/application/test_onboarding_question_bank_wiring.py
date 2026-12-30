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
