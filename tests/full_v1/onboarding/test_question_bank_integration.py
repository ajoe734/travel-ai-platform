"""受管導入命令的寫入前檢查、授權與提交後重播。"""
from dataclasses import replace
from uuid import uuid4

import pytest

from services.onboarding.progress import ReadState, Scope, Source
from services.onboarding.question_bank import OnboardingQuestionBank
from services.onboarding.service import Onboarding
from services.source_context import question_bank as qb
from tests.full_v1.onboarding.question_bank_fixture import Merchant, unit
from tests.full_v1.source_context.test_question_bank import (
    OTHER_BREAKFAST, OTHER_BREAKFAST_FACT, TRANSFER, TRANSFER_FACT,
)

DIVE = qb.BankScope("LINE", "dive-course", "zh-TW")


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(("options", "error"), [
    ({"run_id": "  "}, "run_id"), ({"run_id": False}, "run_id"),
    ({"vertical_key": "agency"}, "指定業態"), ({"vertical_key": 1}, "指定業態"),
])
def test_invalid_question_bank_options_do_not_commit_a_revision(indexed, existing, options, error):
    store = Merchant()
    api, session, scope = store.api, store.session, store.scope
    if indexed:
        early = api.source_dispatcher.reconcile_document_index(
            session, scope, **store.target, ingestion_connector=store.connector)
        assert early["index_change"]["status"] == "ONBOARDING_NOT_STARTED"
    start = dict(services=["diving_school"], description="潛水裝備")
    if existing:
        api.change_with_question_bank(session, scope, "LINE", 0, "START", **start)
    counts = len(store.db.revisions), len(store.db.verticals), len(store.db.audits), len(store.asked)
    with pytest.raises(ValueError, match=error):
        api.change_with_question_bank(
            session, scope, "LINE", int(existing), "CONFIRM_VERTICAL" if existing else "START",
            **(dict(vertical="diving_school", capacity_model="TIMESLOT") if existing else start), **options,
        )
    assert (len(store.db.revisions), len(store.db.verticals), len(store.db.audits), len(store.asked)) == counts


def test_custom_vertical_and_explicit_run_are_resolved_after_commit():
    store = Merchant()
    service, session, scope = store.api, store.session, store.scope
    service.source_dispatcher.reconcile_document_index(
        session, scope, **store.target, ingestion_connector=store.connector)

    def run_id(result, bank_scope):
        assert store.db.info.transaction_status.name == "IDLE" and len(store.db.revisions) == 1
        assert result["index_state"] == "INDEXED" and bank_scope.channel == "LINE"
        return "first-measurement"

    result = service.change_with_question_bank(
        session, scope, "LINE", 0, "START", services=["lodging", "diving_school"], description="潛水裝備",
        vertical_key="diving_school", run_id=run_id,
    )
    refresh, = result["question_bank_refresh"]
    assert refresh["index_change"]["measurement"]["run_id"] == "first-measurement"
    assert store.bank().business["key"] == "diving_school"
    assert store.bank().business["revision"] == 1
    source = Source(Scope(store.tenant, store.tenant), "safety-doc", "v1", unit.BASE_TIME.isoformat(),
                    "LINE", ReadState.READ, fields=("safety_briefing",), vertical="diving_school")
    service.source_resolver = lambda *_: (source,)
    updated = service.change_with_question_bank(
        session, scope, "LINE", 1, "SOURCE", source={"ref": source.ref}, vertical_key="diving_school",
    )
    assert updated["question_bank_refresh"][0]["index_change"]["refresh_status"] == "FROZEN"
    assert store.bank().business["revision"] == 2
    assert "safety_briefing" in {t["key"] for t in store.bank().business["topics"]}
    assert not {"payment", "availability", "refund"} & {t["key"] for t in store.bank().business["topics"]}
    confirmed = service.change_with_question_bank(
        session, scope, "LINE", 2, "CONFIRM_VERTICAL", vertical="diving_school",
        capacity_model="TIMESLOT", vertical_key="diving_school",
    )
    assert confirmed["question_bank_refresh"][0]["index_change"]["refresh_status"] == "FROZEN"
    assert store.bank().business["revision"] == 3
    synced = service.change_with_question_bank(
        session, scope, "LINE", 3, "SYNC_VERTICAL", vertical_key="diving_school", run_id="sync",
    )
    assert synced["question_bank_refresh"][0]["index_change"]["status"] == "UNCHANGED"
    assert len(store.db.revisions) == 4


def test_missing_binding_and_active_transaction_do_not_write_or_notify():
    store = Merchant()
    session, scope = store.session, store.scope
    with pytest.raises(ValueError, match="受管"):
        Onboarding({}).change_with_question_bank(session, scope, "LINE", 0, "START", services=["lodging"])
    with pytest.raises(ValueError, match="受管"):
        Onboarding({}, ingestion_connector_for=store.resolve)
    with pytest.raises(ValueError, match="獨立"):
        replace(store.coordinator, label=store.coordinator.author)
    with pytest.raises(ValueError, match="工廠"):
        OnboardingQuestionBank(store.read_text, store.author, store.label)
    with session.command(scope) as ctx:
        with pytest.raises(ValueError, match="受管"):
            store.api.change(ctx, "LINE", 0, "START", services=["lodging"], work=["faq"])
        with pytest.raises(RuntimeError, match="交易"):
            store.api.change_with_question_bank(session, scope, "LINE", 0, "START", services=["lodging"], work=["faq"])
        with pytest.raises(RuntimeError, match="交易"):
            store.api.source_dispatcher.replay_document_index_change(session, scope, **store.target)
    assert not store.db.revisions and not store.asked and not store.engine.calls


def test_pending_missing_and_revoked_membership_never_notify():
    store = Merchant()
    dispatch = store.api.source_dispatcher
    result = dispatch.replay_document_index_change(store.session, store.scope, **store.target)
    assert result["status"] == "NOT_ELIGIBLE" and result["index_change"] is None
    with pytest.raises(PermissionError):
        dispatch.replay_document_index_change(store.session, store.scope, source_id=str(uuid4()), revision=1)
    store.db.roles[store.scope] = "VIEWER"
    with pytest.raises(PermissionError):
        dispatch.reconcile_document_index(store.session, store.scope, **store.target, ingestion_connector=store.connector)
    assert not store.asked and not store.engine.calls
    assert all(action != qb.FREEZE for action, *_ in store.db.audits)


@pytest.mark.parametrize("options", [{"run_id": "  "}, {"vertical_key": "agency"}])
def test_low_level_change_never_silently_ignores_bank_options(options):
    store = Merchant()
    with store.session.command(store.scope) as ctx:
        with pytest.raises(ValueError, match="受管"):
            Onboarding({}).change(ctx, "LINE", 0, "START", services=["diving_school"], description="裝備", **options)
    assert not store.db.revisions and not store.db.verticals


def start(store, bindings, **options):
    """以受管解析器登記各文件的業態後開始導入。"""
    store.api.source_resolver = lambda *_: tuple(
        Source(Scope(store.tenant, store.tenant), ref, "etag-v1", unit.BASE_TIME.isoformat(), "LINE",
               ReadState.READ, fields=("faq",), vertical=vertical) for ref, vertical in bindings.items())
    return store.api.change_with_question_bank(
        store.session, store.scope, "LINE", 0, "START", services=["lodging", "diving_school"],
        description="潛水裝備", **options)


def send(store, action, target, **args):
    return store.api.change_with_question_bank(
        store.session, store.scope, "LINE", 1, action, **target, **args)["source"]["index_change"]


def test_withdrawing_an_unbound_document_retests_the_bank_it_started():
    store = Merchant()
    store.index(store.source)
    refresh, = start(store, {}, vertical_key="diving_school")["question_bank_refresh"]
    assert refresh["index_change"]["status"] == "MEASURED"
    change = send(store, "WITHDRAW_SOURCE", store.target, reason="下架")
    assert change and change["status"] == "MEASURED"
    assert store.bank().business["key"] == "diving_school"
    assert store.items("WITHDRAWN") and not store.items("ANSWERABLE")


def test_requested_vertical_never_rebinds_a_bank_registered_to_another():
    store = Merchant()
    dive = store.stage(TRANSFER, TRANSFER_FACT, service=DIVE.service_id)
    start(store, {store.source: "lodging", dive["source_id"]: "diving_school"})
    for target in (store.target, dive):
        assert send(store, "RECONCILE_SOURCE", target)["status"] == "MEASURED"
    lodging = store.bank()
    result = store.api.change_with_question_bank(
        store.session, store.scope, "LINE", 1, "CONFIRM_VERTICAL", vertical="diving_school",
        capacity_model="TIMESLOT", vertical_key="diving_school")
    assert len(result["question_bank_refresh"]) == 2
    assert store.bank().business == lodging.business and store.bank().items == lodging.items
    assert (store.bank(DIVE).business["key"], store.bank(DIVE).business["revision"]) == ("diving_school", 2)


def test_every_document_in_a_bank_uses_the_registered_vertical():
    store = Merchant()
    shared = store.stage(TRANSFER, TRANSFER_FACT)
    start(store, {store.source: "lodging", shared["source_id"]: None})
    for target in (store.target, shared):
        change = send(store, "RECONCILE_SOURCE", target)
        assert change and change["status"] == "MEASURED"
        assert store.bank().business["key"] == "lodging"


def test_documents_registered_to_different_verticals_never_share_a_bank():
    store = Merchant()
    other = store.stage(OTHER_BREAKFAST, OTHER_BREAKFAST_FACT)
    start(store, {store.source: "lodging", other["source_id"]: "diving_school"})
    assert send(store, "RECONCILE_SOURCE", store.target)["status"] == "MEASURED"
    before, asked = store.bank(), len(store.asked)
    change = send(store, "RECONCILE_SOURCE", other)
    assert change == dict(status="VERTICAL_CONFLICT", retryable=False, bank_id=before.bank_id,
                          refresh_status=None, measurement=None)
    assert store.bank() == before and len(store.asked) == asked
    # 撤回其中一份後，剩餘文件的業態明確，題庫恢復更新。
    assert send(store, "WITHDRAW_SOURCE", other, reason="歸屬錯誤")["status"] == "UNCHANGED"
    assert store.bank().business["key"] == "lodging"


def test_binding_an_unregistered_document_builds_the_missing_bank():
    store = Merchant()
    start(store, {store.source: None})
    result = store.api.change_with_question_bank(
        store.session, store.scope, "LINE", 1, "RECONCILE_SOURCE", **store.target)["source"]
    assert result["index_state"] == "INDEXED" and result["index_change_error"] == "ValueError"
    assert not store.bank().frozen_seq and not store.asked
    refresh, = store.api.change_with_question_bank(
        store.session, store.scope, "LINE", 1, "SOURCE",
        source={"ref": store.source, "vertical": "lodging"})["question_bank_refresh"]
    assert refresh["index_change"]["status"] == "MEASURED"
    assert store.bank().business["key"] == "lodging"
