"""正式 migration 下僅新增事件與結果，不停用不可變觸發器。"""
from datetime import date
from uuid import uuid4

import pytest

from db.repository import insight_repository as repo
from db.repository.db import connect, tenant_transaction
from services.authorization.canonical_json import payload_hash
from services.insights import InsightService, observation_window as ow
from services.insights.improvement_metrics import Case, Source

NOW = "2026-01-02T16:00:00Z"


@pytest.fixture
def scheduled(conn, tenant_a, case_factory, work_factory):
    case = case_factory(tenant_a)
    work = work_factory(tenant_a, case)
    source = Source(tenant_a, tenant_a, "crm", "1", NOW, "Asia/Taipei", "case",
                    (Case("a", "2026-01-02T00:00:00Z", True),))
    svc = InsightService()
    with tenant_transaction(conn, tenant_a):
        proposal = svc.propose_change(
            conn, tenant_id=tenant_a, case_id=case, work_id=work, insight_id=None,
            evidence_refs=[{"ref": "brief"}], hypothesis_refs=[], content_diff={"title": "新版"},
            cost_impact={"labor": "1"}, shared_resource_impact={"guide": "shared"}, required_material=[])
        key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
        plan = svc.set_observation_window(
            conn, **key, expected_revision=1, start=date(2026, 1, 2), end=date(2026, 1, 3),
            timezone="Asia/Taipei", source_keys=[("case", "crm")])
    return plan, dict(key, revision=1, now=NOW), dict(key, expected_revision=1, now=NOW, sources=[source])


def counts(conn):
    return conn.execute("""SELECT (SELECT count(*) FROM operating_insight),
                                  (SELECT count(*) FROM merchant_discussion_message)""").fetchone()


def test_reconnect_and_replay(conn, app_database_url, tenant_a, scheduled):
    plan, read, evaluate = scheduled
    with tenant_transaction(conn, tenant_a):
        conn.execute("SET LOCAL TIME ZONE 'UTC'")
        first = InsightService().evaluate_observation_window(conn, **evaluate)
        assert first["state"] == "RECORDED" and first["plan"] == plan
        assert [r["coverage"]["period"] for r in first["results"]] == ["baseline", "observation"]
        assert [r["numerator"]["value"] for r in first["results"]] == [None, 1]
        assert counts(conn) == (2, 2)
    with connect(app_database_url) as fresh, tenant_transaction(fresh, tenant_a):
        fresh.execute("SET LOCAL TIME ZONE 'America/New_York'")
        svc = InsightService()
        assert svc.get_observation_window(fresh, **read) == first
        assert svc.evaluate_observation_window(fresh, **evaluate) == first
        assert counts(fresh) == (2, 2)


@pytest.mark.parametrize("damage", ["duplicate", "missing", "work", "content", "hash", "order", "digest"])
def test_invalid_immutable_event(conn, app_database_url, tenant_a, scheduled, damage):
    plan, read, evaluate = scheduled
    svc = InsightService()
    with tenant_transaction(conn, tenant_a):
        items = ow.observations(plan, evaluate["sources"], NOW)
        digest = payload_hash(items)
        if damage == "work":
            items[0]["coverage"]["work_id"] = str(uuid4())
        if damage == "content":
            items[0]["numerator"]["value"] = 42
        if damage == "hash":
            first = repo.create_insight(conn, **items[0], insight_id=str(uuid4()), result_hash="0" * 64)
        else:
            first = svc.record_observation(conn, **items[0])
        second = svc.record_observation(conn, **items[1])
        ids = [first["id"], second["id"]]
        if damage == "duplicate":
            ids.append(ids[0])
        if damage == "missing":
            ids[0] = str(uuid4())
        if damage == "order":
            ids.reverse()
        if damage == "digest":
            digest = "0" * 64
        binding = repo.lock_observation_binding(conn, tenant_id=tenant_a, proposal_id=plan["proposal_id"])
        repo.append_discussion(
            conn, tenant_id=tenant_a, proposal_id=plan["proposal_id"], message_id=ow.event_id(plan, "result"),
            speaker="ASSISTANT", message_kind="FACT",
            body=dict(binding, schema=plan["schema"], evaluated_at=NOW, ids=ids, digest=digest),
            source_refs=[{"insight_id": r["id"], "result_hash": r["result_hash"]} for r in (first, second)])
    with connect(app_database_url) as fresh, tenant_transaction(fresh, tenant_a):
        with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
            svc.get_observation_window(fresh, **read)
        with pytest.raises(ValueError, match="OBSERVATION_(LINEAGE_INVALID|RESULT_CONFLICT)"):
            svc.evaluate_observation_window(fresh, **evaluate)
        assert counts(fresh) == (2, 2)
