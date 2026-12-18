"""正式 migration 與租戶交易下，拒絕無效日期不占用提案版本。"""
from datetime import date

import pytest

from db.repository.db import tenant_transaction
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import Case, Source


def _counts(conn):
    return conn.execute("""
        SELECT count(*) FILTER (WHERE message_kind = 'DECISION'),
               count(*) FILTER (WHERE message_kind = 'FACT'),
               (SELECT count(*) FROM operating_insight)
        FROM merchant_discussion_message
    """).fetchone()


def test_reject_then_schedule_and_replay(conn, tenant_a, tenant_b, case_factory, work_factory):
    svc = InsightService()
    case = case_factory(tenant_a)
    work = work_factory(tenant_a, case)
    with tenant_transaction(conn, tenant_a):
        proposal = svc.propose_change(
            conn, tenant_id=tenant_a, case_id=case, work_id=work, insight_id=None,
            evidence_refs=[{"ref": "brief"}], hypothesis_refs=[], content_diff={"title": "新版"},
            cost_impact={"labor": "1"}, shared_resource_impact={"guide": "shared"}, required_material=[])
    key = dict(tenant_id=tenant_a, proposal_id=proposal["id"])
    request = dict(key, expected_revision=1)
    keys = [("case", "crm")]
    for day, zone in [(1, "UTC"), (2, "Etc/GMT-8")]:
        with tenant_transaction(conn, tenant_a):
            assert _counts(conn) == (0, 0, 0)
            with pytest.raises(ValueError, match="^INVALID_OBSERVATION_WINDOW$"):
                svc.set_observation_window(conn, **request, start=date(1, 1, day),
                                           end=date(1, 1, day + 1), timezone=zone, source_keys=keys)
            assert _counts(conn) == (0, 0, 0)

    valid = dict(start=date(2024, 2, 29), end=date(2024, 3, 1), timezone="UTC", source_keys=keys)
    now = "2024-03-01T00:00:00Z"
    source = Source(tenant_a, tenant_a, "crm", "1", now, "UTC", "case",
                    (Case("a", "2024-02-29T00:00:00Z", True),))
    with tenant_transaction(conn, tenant_a):
        plan = svc.set_observation_window(conn, **request, **valid)
        assert _counts(conn) == (1, 0, 0)
        first = svc.evaluate_observation_window(conn, **request, now=now, sources=[source])
        assert first["state"] == "RECORDED"
        assert first["results"][-1]["numerator"]["value"] == 1
        assert _counts(conn) == (1, 1, 2)
    with tenant_transaction(conn, tenant_b):
        assert _counts(conn) == (0, 0, 0)
        with pytest.raises(InsightError, match="NOT_FOUND"):
            svc.get_observation_window(conn, tenant_id=tenant_b, proposal_id=proposal["id"], revision=1, now=now)
    with tenant_transaction(conn, tenant_a):
        fresh = InsightService()
        assert fresh.get_observation_window(conn, **key, revision=1, now=now) == first
        assert fresh.set_observation_window(conn, **request, **valid) == plan
        assert fresh.evaluate_observation_window(conn, **request, now=now, sources=[source]) == first
        assert _counts(conn) == (1, 1, 2)
