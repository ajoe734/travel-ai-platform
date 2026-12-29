"""從受管 HTTP 導入與正式來源流程，驗證提交後的題庫事件。只替換資料庫與外部 I/O。"""
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from services.application.threads import create_application
from services.onboarding.service import Onboarding
from services.source_context import question_bank as qb
from services.workbench.repository import PostgresWorkbenchRepository
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.application.test_single_entry_assembly import ORG, _merchant, _prod_config
from tests.full_v1.source_context import test_ragflow_sync_unit as unit
from tests.full_v1.source_context.test_question_bank import BREAKFAST, BREAKFAST_FACT, Database, Store


class OnboardingDatabase(Database):
    def __init__(self):
        super().__init__()
        self.revisions = []
        self.verticals = []

    def execute(self, sql, params=()):
        query = " ".join(sql.split()).upper()
        if query.startswith("SELECT CLOCK_TIMESTAMP()"):
            return unit._FakeCursor([(unit.BASE_TIME,)])
        if "FROM CONTEXT_FACT F JOIN SOURCE_VERSION V" in query and "JOIN SOURCE_ACCOUNT A" in query:
            return unit._FakeCursor([])
        if query.startswith("SELECT REVISION,SNAPSHOT FROM ONBOARDING_REVISION"):
            rows = [(r[2], r[6].obj) for r in self.revisions if r[:2] == params]
            return unit._FakeCursor(rows[-1:])
        if query.startswith("INSERT INTO ONBOARDING_REVISION"):
            self.revisions.append(params)
            return unit._FakeCursor([])
        if query.startswith("SELECT VERSION,CONFIG FROM ONBOARDING_VERTICAL_CONFIG"):
            rows = [(r[2], r[5].obj) for r in self.verticals if r[:2] == params]
            return unit._FakeCursor(rows[-1:])
        if query.startswith("INSERT INTO ONBOARDING_VERTICAL_CONFIG"):
            self.verticals.append(params)
            return unit._FakeCursor([])
        return super().execute(sql, params)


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
    store = Store(OnboardingDatabase())
    app = application(monkeypatch, store, Onboarding({}))
    source = store.record(BREAKFAST, BREAKFAST_FACT)
    store.upload(source)
    if trigger == "START":
        assert store.index(source)["index_state"] == "INDEXED"
    status, result = post(app, "START", 0, services=["lodging"], work=["faq"])
    assert status == 200 and result["revision"] == 1
    if trigger == "INDEXED":
        assert store.index(source)["index_state"] == "INDEXED"
    if trigger == "WITHDRAW":
        assert store.index(source, on_index_change=store.hook())["index_change"]["status"] == "MEASURED"
        assert store.withdraw(source)["revoked"]
    if trigger == "REDELIVERY":
        assert store.index(source)["index_state"] == "INDEXED"
        assert store.index(source)["index_state"] == "INDEXED"
    assert events(store) == [qb.FREEZE, qb.MEASURE_START, qb.MEASURE_RESULT] * (2 if trigger == "WITHDRAW" else 1)
