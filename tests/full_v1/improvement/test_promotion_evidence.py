"""同店快照的促銷標記須能由來源證據重算。"""
from dataclasses import replace
from datetime import date

import pytest

from services.insights.improvement_metrics import (
    Case, Source, calculate_observations, calculate_periods,
)

DAYS = (date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3))
SCOPE = dict(tenant_id="t", store_id="shop", case_id="c", minimum_sample=2)
CRM = Source("t", "shop", "crm", "1", "2026-12-03T00:00:00Z", "UTC", "case", (
    Case("before", "2026-12-01T12:00:00Z", True),
    Case("after", "2026-12-02T00:00:00Z", False),
))


@pytest.mark.parametrize("flag", ["false", "true", "", 0, 1, None, [], {}])
@pytest.mark.parametrize("status", ["ok", "partial", "failed", "disconnected"])
@pytest.mark.parametrize("query,dates", [
    (calculate_observations, dict(start=DAYS[0], end=DAYS[1])),
    (calculate_periods, dict(boundaries=DAYS)),
])
def test_reject_invalid_promotion(query, dates, status, flag):
    # 前一來源已標示促銷，仍須逐筆檢查後續來源。
    sources = [replace(CRM, promotion=True), replace(CRM, ref="pos", status=status, promotion=flag)]
    with pytest.raises(ValueError, match="promotion"):
        query(sources, **dates, **SCOPE)


@pytest.mark.parametrize("status", ["ok", "partial", "failed", "disconnected"])
@pytest.mark.parametrize("flag", [False, True])
def test_period_evidence(status, flag):
    pos = replace(CRM, ref="pos", version="2", promotion=flag, status=status,
                  rows=(Case("extra", "2026-12-01T15:00:00Z", False),))
    sources = [pos, CRM, replace(CRM, tenant_id="other", promotion="false"),
               replace(CRM, store_id="other", promotion=1)]
    periods = calculate_periods(sources, boundaries=DAYS, **SCOPE)
    assert periods == [
        calculate_observations([CRM, pos], start=a, end=b, **SCOPE)
        for a, b in zip(DAYS, DAYS[1:])
    ]
    for index, (item,) in enumerate(periods):
        crm_ref, pos_ref = item["evidence_refs"]
        assert [(r["ref"], r["version"], r["status"], r["updated_at"]) for r in (crm_ref, pos_ref)] == [
            ("crm", "1", "ok", CRM.updated_at), ("pos", "2", status, pos.updated_at)]
        assert crm_ref["promotion"] is False
        assert pos_ref["promotion"] is flag
        coverage = item["coverage"]
        assert coverage["promotion"] is flag
        assert coverage["causality"] == "not_established"
        assert coverage["partial"] is (status != "ok")
        assert coverage["source_failed"] is (status == "failed")
        assert coverage["disconnected"] is (status == "disconnected")
        count = 2 if index == 0 and status in ("ok", "partial") else 1
        assert item["denominator"]["value"] == count
        assert item["numerator"]["value"] == (1 if index == 0 else 0)
        assert coverage["insufficient_sample"] is (count < 2)
