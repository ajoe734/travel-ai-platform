from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from services.authorization.canonical_json import payload_hash
from services.insights import InsightError, InsightService
from services.insights.improvement_metrics import Case, Source, calculate_observations


@pytest.fixture
def observation():
    source = Source("t", "t", " crm:7 ", "v1", "2026-01-02T00:00:00Z", "UTC", "case",
                    (Case("a", "2026-01-01T12:00:00Z", True),))
    item, = calculate_observations([source], tenant_id="t", store_id="t", case_id="c",
                                   start=date(2026, 1, 1), end=date(2026, 1, 2))
    return item


@pytest.mark.parametrize("facts", [
    [{"source_ref": " \t\n\u3000"}],
    [{}],
    [{"source_ref": None}],
    [{"source_ref": ""}],
    [{"source_ref": 7}],
    [{"source_ref": "crm:7"}, {"source_ref": " "}, {"source_ref": "crm:9"}],
])
def test_invalid_source_prevents_write(observation, facts):
    observation["observed_facts"] = facts
    with patch("services.insights.service.repo.create_insight", autospec=True) as write:
        with pytest.raises(InsightError, match="^OBSERVED_FACT_SOURCE_REQUIRED$"):
            InsightService().record_observation(None, **observation)
        write.assert_not_called()


def test_observation_write_requires_returned_repository_row(observation):
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = None
    with pytest.raises(RuntimeError, match="^INSERT_RESULT_MISSING$"):
        InsightService().record_observation(conn, **observation)


def test_source_preserved_in_result_hash(observation):
    expected = payload_hash({k: v for k, v in observation.items()
                             if k not in ("tenant_id", "case_id", "hypotheses")})
    with patch("services.insights.service.repo.create_insight", autospec=True) as write:
        InsightService().record_observation(None, **observation)
    write.assert_called_once()
    assert write.call_args.kwargs["observed_facts"][0]["source_ref"] == " crm:7 "
    assert write.call_args.kwargs["result_hash"] == expected
