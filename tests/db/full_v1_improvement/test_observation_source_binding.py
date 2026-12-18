from copy import deepcopy
from dataclasses import replace
from datetime import date

import pytest

from db.repository.db import connect, tenant_transaction
from services.authorization.canonical_json import payload_hash
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import Case, Order, Source, calculate_observations


@pytest.mark.parametrize("kind", ["case", "order"])
def test_rejections_preserve_committed_observation(conn, app_database_url, tenant_a, case_factory, kind):
    case_id = case_factory(tenant_a)
    at = "2026-01-01T12:00:00Z"
    row = (Case("a", at, True) if kind == "case" else
           Order("a", at, "USD", 100, 10, {"fee": 5}, currency_scale_ref="usd-2"))
    source = Source(tenant_a, tenant_a, " src ", " v1 ", "2026-01-02T00:00:00Z", "UTC", kind, (row,))
    other = replace(source, ref="src", version="v2", rows=(), status="disconnected")
    item = calculate_observations([source, other], tenant_id=tenant_a, store_id=tenant_a,
                                  case_id=case_id, start=date(2026, 1, 1), end=date(2026, 1, 2))[0]
    expected = payload_hash({k: v for k, v in item.items()
                             if k not in ("tenant_id", "case_id", "hypotheses")})
    svc = InsightService()
    with tenant_transaction(conn, tenant_a):
        valid = svc.record_observation(conn, **item)
        original = conn.execute("SELECT * FROM operating_insight").fetchall()
        assert len(original) == 1
        assert valid["result_hash"] == expected
        assert valid["observed_facts"] == item["observed_facts"]
        assert valid["evidence_refs"] == item["evidence_refs"]

    # 交易內攔截拒絕，正常提交，避免 rollback 掩蓋多寫的結果。
    with tenant_transaction(conn, tenant_a):
        for edit in ("version", "status", "source_ref", "missing", "duplicate"):
            changed = deepcopy(item)
            refs = changed["evidence_refs"]
            if edit == "missing":
                refs.pop()
            elif edit == "duplicate":
                refs.append(refs[0].copy())
            else:
                changed["observed_facts"][0][edit] = {
                    "version": "v1", "status": "partial", "source_ref": "other",
                }[edit]
            with pytest.raises(InsightError, match="^IMPROVEMENT_SOURCE_BINDING_INVALID$"):
                svc.record_observation(conn, **changed)
            assert conn.execute("SELECT * FROM operating_insight").fetchall() == original

    with connect(app_database_url) as fresh, tenant_transaction(fresh, tenant_a):
        assert fresh.execute("SELECT * FROM operating_insight").fetchall() == original
        assert fresh.execute("SELECT id::text, result_hash FROM operating_insight").fetchall() == [
            (str(valid["id"]), expected)]
