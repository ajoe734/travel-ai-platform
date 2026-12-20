from datetime import date

import pytest

from db.repository.db import connect, tenant_transaction
from services.authorization.canonical_json import payload_hash
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import Case, Source, calculate_observations


@pytest.mark.parametrize("facts", [
    [{}],
    [{"source_ref": " \t\n\u3000"}],
    [{"source_ref": "crm:7"}, {"source_ref": " "}],
])
def test_rejection_leaves_only_valid_result(conn, app_database_url, tenant_a, case_factory, facts):
    case_id = case_factory(tenant_a)
    source = Source(tenant_a, tenant_a, " crm:7 ", "v1", "2026-01-02T00:00:00Z", "UTC", "case",
                    (Case("a", "2026-01-01T12:00:00Z", True),))
    item, = calculate_observations([source], tenant_id=tenant_a, store_id=tenant_a, case_id=case_id,
                                   start=date(2026, 1, 1), end=date(2026, 1, 2))
    expected = payload_hash({k: v for k, v in item.items()
                             if k not in ("tenant_id", "case_id", "hypotheses")})
    svc = InsightService()
    with tenant_transaction(conn, tenant_a):
        valid = svc.record_observation(conn, **item)
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (1,)
        # 在交易內捕捉錯誤，避免外層回滾掩蓋部分寫入。
        with pytest.raises(InsightError, match="^OBSERVED_FACT_SOURCE_REQUIRED$"):
            svc.record_observation(conn, **dict(item, observed_facts=facts))
        assert conn.execute("SELECT count(*) FROM operating_insight").fetchone() == (1,)

    with connect(app_database_url) as fresh, tenant_transaction(fresh, tenant_a):
        rows = fresh.execute("SELECT id::text, observed_facts, result_hash FROM operating_insight").fetchall()
        assert rows == [(str(valid["id"]), item["observed_facts"], expected)]
        assert rows[0][1][0]["source_ref"] == " crm:7 "
