"""使用正式 migration、app_role 與獨立租戶交易。"""
from dataclasses import replace
from datetime import date

import pytest

from db.repository.db import tenant_transaction
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import Case, Order, Source

NOW = "2026-01-03T00:00:00Z"
WINDOW = dict(start=date(2026, 1, 2), end=date(2026, 1, 3), timezone="UTC",
              source_keys=[("case", "crm")])
CHANGE = dict(content_diff={"title": "新版"}, cost_impact={"labor": "1"},
              shared_resource_impact={"guide": "shared"}, required_material=[])


@pytest.fixture
def proposal(conn, tenant_a, case_factory, work_factory):
    case = case_factory(tenant_a)
    work = work_factory(tenant_a, case)
    with tenant_transaction(conn, tenant_a):
        return InsightService().propose_change(
            conn, tenant_id=tenant_a, case_id=case, work_id=work, insight_id=None,
            evidence_refs=[{"ref": "brief"}], hypothesis_refs=[], **CHANGE)


def test_control_events_keep_original_decision_and_reject_stale_cross_tenant_requests(
        conn, tenant_a, tenant_b, proposal):
    service = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    control = dict(**key, expected_revision=1, case_id=proposal["case_id"], work_id=proposal["work_id"],
                   actor_id="manager", now=NOW)
    with tenant_transaction(conn, tenant_a):
        decision = service.set_observation_window(conn, **key, expected_revision=1, **WINDOW)
        service.control_observation(conn, **control, control="EXTEND", sequence=0, end="2026-01-04")
        current = service.get_observation_window(conn, **key, revision=1, now=NOW)
        assert current["plan"]["original_end"] == decision["end"]
        with pytest.raises(InsightError, match="VERSION_CONFLICT"):
            service.control_observation(conn, **control, control="STOP", sequence=0)
    with tenant_transaction(conn, tenant_b):
        with pytest.raises(InsightError, match="NOT_FOUND"):
            service.control_observation(conn, **dict(control, tenant_id=tenant_b), control="STOP", sequence=1)
    with tenant_transaction(conn, tenant_a):
        service.control_observation(conn, **control, control="STOP", sequence=1)
        assert service.get_observation_window(conn, **key, revision=1, now=NOW)["state"] == "STOPPED"


def test_replay_reread_and_revision(conn, tenant_a, tenant_b, proposal):
    svc = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    v1 = dict(key, expected_revision=1)
    source = Source(tenant_a, tenant_a, "crm", "1", NOW, "UTC", "case",
                    (Case("a", "2026-01-02T00:00:00Z", True),))
    with tenant_transaction(conn, tenant_a):
        plan = svc.set_observation_window(conn, **v1, **WINDOW)
        assert plan["case_id"] == proposal["case_id"] and plan["work_id"] == proposal["work_id"]
        assert svc.set_observation_window(conn, **v1, **WINDOW) == plan
        with pytest.raises(InsightError, match="DECISION_CONFLICT"):
            svc.set_observation_window(conn, **v1, **WINDOW, minimum_sample=9)
        early = svc.evaluate_observation_window(conn, **v1, now="2026-01-02T23:59:59Z", sources=[])
        assert early["state"] == "OBSERVING" and early["results"] == []
        with pytest.raises(ValueError, match="SCOPE_MISMATCH"):
            svc.evaluate_observation_window(conn, **v1, now=NOW, sources=[replace(source, tenant_id=tenant_b)])
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (0,)
        first = svc.evaluate_observation_window(conn, **v1, now=NOW, sources=[source])
    with tenant_transaction(conn, tenant_b):
        with pytest.raises(InsightError, match="NOT_FOUND"):
            svc.get_observation_window(conn, tenant_id=tenant_b, proposal_id=proposal["id"], revision=1, now=NOW)
        with pytest.raises(InsightError, match="NOT_FOUND"):
            svc.set_observation_window(conn, **v1, **WINDOW)
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (0,)
    with tenant_transaction(conn, tenant_a):
        assert InsightService().get_observation_window(conn, **key, revision=1, now=NOW) == first
        assert svc.evaluate_observation_window(conn, **v1, now=NOW, sources=[source]) == first
        failed = replace(source, version="2", status="failed")
        with pytest.raises(InsightError, match="RESULT_CONFLICT"):
            svc.evaluate_observation_window(conn, **v1, now=NOW, sources=[failed])
        assert conn.execute("SELECT count(*) FROM merchant_discussion_message").fetchone() == (2,)
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (2,)
        svc.revise_proposal(conn, **v1, **dict(CHANGE, content_diff={"title": "修訂"}))
        v2 = dict(key, expected_revision=2)
        svc.set_observation_window(conn, **v2, **WINDOW)
        second = svc.evaluate_observation_window(conn, **v2, now=NOW, sources=[failed])
        with pytest.raises(InsightError, match="VERSION_CONFLICT"):
            svc.evaluate_observation_window(conn, **v1, now=NOW, sources=[source])
    with tenant_transaction(conn, tenant_a):
        assert svc.get_observation_window(conn, **key, revision=1, now=NOW) == first
        assert svc.get_observation_window(conn, **key, revision=2, now=NOW) == second
        old, new = first["results"][-1], second["results"][-1]
        assert old["numerator"]["value"] == 1 and new["numerator"]["value"] is None
        assert new["coverage"]["source_failed"] and new["coverage"]["proposal_revision"] == 2
        assert new["evidence_refs"][0]["version"] == "2"
        assert new["result_hash"] != old["result_hash"]
        assert conn.execute("SELECT id::text FROM work").fetchall() == [(proposal["work_id"],)]


def test_defer_until_revision(conn, tenant_a, proposal):
    svc = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    with tenant_transaction(conn, tenant_a):
        with pytest.raises(InsightError, match="RESERVED"):
            svc.append_discussion(conn, **key, speaker="MERCHANT", message_kind="DECISION",
                                  body={"schema": "improvement-window-v1"}, source_refs=[])
        svc.defer_proposal(conn, **key, expected_revision=1, reason="等待資料")
    with tenant_transaction(conn, tenant_a):
        assert svc.get_observation_window(conn, **key, revision=1, now=NOW)["state"] == "DEFERRED"
        with pytest.raises(InsightError, match="NOT_SCHEDULED"):
            svc.evaluate_observation_window(conn, **key, expected_revision=1, now=NOW, sources=[])
        svc.revise_proposal(conn, **key, expected_revision=1, **CHANGE)
        assert svc.set_observation_window(conn, **key, expected_revision=2, **WINDOW)["revision"] == 2


def test_scale_identity_and_replay(conn, tenant_a, proposal):
    svc = InsightService()
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    request = dict(key, expected_revision=1)
    sale = Order("a", "2026-01-01T12:00:00Z", "TWD", 100, 10, {}, currency_scale_ref="s1")
    rows = tuple(replace(sale, id=day + scale, at=f"2026-01-{day}T12:00:00Z", currency_scale_ref=scale)
                 for day in ("01", "02") for scale in ("s1", "s2"))
    source = Source(tenant_a, tenant_a, "ota", "7", NOW, "UTC", "order", rows)
    with tenant_transaction(conn, tenant_a):
        svc.set_observation_window(conn, **request, **dict(WINDOW, source_keys=[("order", "ota")]))
        first = svc.evaluate_observation_window(conn, **request, now=NOW, sources=[source])
        assert len({r["result_hash"] for r in first["results"]}) == 8
        assert [(r["coverage"]["period"], r["numerator"]["currency_scale_ref"],
                 r["numerator"]["value"]) for r in first["results"]] == [
            (period, scale, value) for period in ("baseline", "observation")
            for scale in ("s1", "s2") for value in (90, None)]
    with tenant_transaction(conn, tenant_a):
        replay = replace(source, rows=rows[::-1])
        assert svc.evaluate_observation_window(conn, **request, now=NOW, sources=[replay]) == first
        changed = replace(source, rows=(*rows[:-1], replace(rows[-1], currency_scale_ref="s3")))
        with pytest.raises(InsightError, match="RESULT_CONFLICT"):
            svc.evaluate_observation_window(conn, **request, now=NOW, sources=[changed])
        assert svc.get_observation_window(conn, **key, revision=1, now=NOW) == first
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (8,)
        assert conn.execute("SELECT count(*) FROM merchant_discussion_message").fetchone() == (2,)
