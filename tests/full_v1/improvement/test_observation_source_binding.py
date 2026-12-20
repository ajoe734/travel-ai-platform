from copy import deepcopy
from dataclasses import replace
from datetime import date
from unittest.mock import patch

import pytest

from services.authorization.canonical_json import payload_hash
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import Case, Order, Source, calculate_observations


@pytest.fixture(params=["case", "order"])
def observation(request):
    at = "2026-01-01T12:00:00Z"
    row = (Case("a", at, True) if request.param == "case" else
           Order("a", at, "USD", 100, 10, {"fee": 5}, currency_scale_ref="usd-2"))
    source = Source("t", "t", " src ", " v1 ", "2026-01-02T00:00:00Z", "UTC", request.param, (row,))
    other = replace(source, ref="src", version="v2", status="partial", rows=())
    return calculate_observations([other, source], tenant_id="t", store_id="t", case_id="c",
                                  start=date(2026, 1, 1), end=date(2026, 1, 2))[0]


@pytest.mark.parametrize("edit", [
    "version", "status", "source_ref", "missing", "duplicate", "extra", "duplicate_fact",
    "empty", "blank_version", "unknown_status", "missing_version", "swap_versions",
])
def test_reject_before_repository(observation, edit):
    facts, refs = observation["observed_facts"], observation["evidence_refs"]
    if edit in ("version", "status", "source_ref"):
        facts[0][edit] = {"version": "v1", "status": "failed", "source_ref": "other"}[edit]
    elif edit == "missing":
        refs.pop()
    elif edit == "duplicate":
        refs.append(refs[0].copy())
    elif edit == "extra":
        refs.append(dict(refs[0], ref="other"))
    elif edit == "duplicate_fact":
        facts[1] = facts[0].copy()
    elif edit == "empty":
        facts.clear()
        refs.clear()
    elif edit == "blank_version":
        facts[0]["version"] = refs[0]["version"] = " "
    elif edit == "unknown_status":
        facts[0]["status"] = refs[0]["status"] = "unknown"
    elif edit == "missing_version":
        del refs[0]["version"]
    elif edit == "swap_versions":
        facts[0]["version"], facts[1]["version"] = facts[1]["version"], facts[0]["version"]
    with patch("services.insights.service.repo.create_insight", autospec=True) as write:
        with pytest.raises(InsightError, match="^IMPROVEMENT_SOURCE_BINDING_INVALID$"):
            InsightService().record_observation(None, **observation)
        write.assert_not_called()


def test_match_by_original_ref_without_reordering_payload(observation):
    observation["evidence_refs"].reverse()
    original = deepcopy(observation)
    expected = payload_hash({k: v for k, v in original.items()
                             if k not in ("tenant_id", "case_id", "hypotheses")})
    with patch("services.insights.service.repo.create_insight", autospec=True) as write:
        InsightService().record_observation(None, **observation)
    assert observation == original
    assert write.call_args.kwargs["result_hash"] == expected
    for key in original:
        assert write.call_args.kwargs[key] == original[key]
