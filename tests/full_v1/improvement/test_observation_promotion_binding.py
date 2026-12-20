from copy import deepcopy
from dataclasses import replace
from datetime import date
from unittest.mock import patch

import pytest

from services.authorization.canonical_json import payload_hash
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import (
    Case, Order, Source, calculate_observations, calculate_periods,
)

from services.insights.service import _result_hash

SCOPE = dict(tenant_id="t", store_id="t", case_id="c")
DAYS = tuple(date(2026, 1, day) for day in (1, 2, 3))


@pytest.fixture(params=["case", "order"])
def sources(request):
    at = "2026-01-01T12:00:00Z"
    row = (Case("a", at, True) if request.param == "case" else
           Order("a", at, "USD", 100, 10, {"fee": 5}, currency_scale_ref="usd-2"))
    source = Source("t", "t", "a", "1", "2026-01-03T00:00:00Z", "UTC", request.param,
                    (row,), promotion=True)
    return [source, replace(source, ref="b", rows=(), promotion=False)]


@pytest.mark.parametrize("target,value", [
    ("coverage", False), ("first", False), ("coverage", 1), ("coverage", None),
    ("coverage", "missing"), ("first", 1), ("second", 0), ("second", None),
    ("second", "false"), ("second", "missing"),
])
def test_reject_before_hash_and_write(sources, target, value):
    item = calculate_observations(sources, **SCOPE, start=DAYS[0], end=DAYS[1])[0]
    first, second = item["evidence_refs"]
    assert (first["promotion"], second["promotion"]) == (True, False)
    assert item["coverage"]["promotion"] is True
    field = {"coverage": item["coverage"], "first": first, "second": second}[target]
    if value == "missing":
        del field["promotion"]
    else:
        field["promotion"] = value
    with patch("services.insights.service.repo.create_insight") as write, \
            patch("services.insights.service._result_hash", wraps=_result_hash) as digest:
        with pytest.raises(InsightError, match="^IMPROVEMENT_SOURCE_BINDING_INVALID$"):
            InsightService().record_observation(None, **item)
        digest.assert_not_called()
        write.assert_not_called()


@pytest.mark.parametrize("promoted", [True, False])
def test_single_and_adjacent_periods_preserve_evidence(sources, promoted):
    sources[0] = replace(sources[0], promotion=promoted, status="disconnected")
    periods = calculate_periods(sources, **SCOPE, boundaries=DAYS, minimum_sample=1)
    single = calculate_observations(sources[::-1], **SCOPE, start=DAYS[0], end=DAYS[1],
                                    minimum_sample=1)
    assert single == periods[0]
    for items in [single, *periods]:
        assert items
        for item in items:
            item["evidence_refs"].reverse()
            original = deepcopy(item)
            assert item["coverage"]["promotion"] is promoted
            assert item["coverage"]["causality"] == "not_established"
            expected = payload_hash({k: v for k, v in original.items()
                                     if k not in ("tenant_id", "case_id", "hypotheses")})
            with patch("services.insights.service.repo.create_insight") as write:
                InsightService().record_observation(None, **item)
            assert write.call_args.kwargs["result_hash"] == expected
            assert write.call_args.kwargs["evidence_refs"] == original["evidence_refs"]
            assert item == original
