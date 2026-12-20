from copy import deepcopy
from dataclasses import replace
from datetime import date

import pytest

from db.repository.db import connect, tenant_transaction
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import Case, Order, Source, calculate_observations


@pytest.mark.parametrize("kind", ["case", "order"])
def test_promotion_rejections_leave_only_original(conn, app_database_url, tenant_a, case_factory, kind):
    at = "2026-01-01T12:00:00Z"
    row = (Case("a", at, True) if kind == "case" else
           Order("a", at, "USD", 100, 10, {"fee": 5}, currency_scale_ref="usd-2"))
    plain = Source(tenant_a, tenant_a, "a", "1", "2026-01-02T00:00:00Z", "UTC", kind, (row,))
    promo = replace(plain, ref="b", rows=(), promotion=True)
    item = calculate_observations([promo, plain], tenant_id=tenant_a, store_id=tenant_a,
                                  case_id=case_factory(tenant_a), start=date(2026, 1, 1),
                                  end=date(2026, 1, 2))[0]
    item["evidence_refs"].reverse()
    svc = InsightService()
    with tenant_transaction(conn, tenant_a):
        saved = svc.record_observation(conn, **item)
        assert saved["coverage"]["promotion"] is True
        assert saved["evidence_refs"] == item["evidence_refs"]
        original = conn.execute("SELECT * FROM operating_insight").fetchall()
        assert len(original) == 1

    # 在同一交易內捕捉拒絕並正常提交，避免回滾掩蓋多寫的資料。
    with tenant_transaction(conn, tenant_a):
        for edit in ("summary", "evidence", "missing", "integer", "null", "numeric_summary"):
            changed = deepcopy(item)
            first, second = changed["evidence_refs"]
            if edit == "summary":
                changed["coverage"]["promotion"] = False
            elif edit == "evidence":
                first["promotion"] = False
            elif edit == "missing":
                del second["promotion"]
            elif edit == "numeric_summary":
                changed["coverage"]["promotion"] = 1
            else:
                second["promotion"] = 0 if edit == "integer" else None
            with pytest.raises(InsightError, match="^IMPROVEMENT_SOURCE_BINDING_INVALID$"):
                svc.record_observation(conn, **changed)
            assert conn.execute("SELECT * FROM operating_insight").fetchall() == original

    with connect(app_database_url) as fresh, tenant_transaction(fresh, tenant_a):
        assert fresh.execute("SELECT * FROM operating_insight").fetchall() == original
