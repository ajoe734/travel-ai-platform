from datetime import date
from unittest.mock import MagicMock

import pytest

from services.insights import InsightService, service

REQUEST = dict(tenant_id="t", proposal_id="p", expected_revision=1,
               start=date(2026, 1, 2), end=date(2026, 1, 3), timezone="Asia/Taipei")


@pytest.fixture
def storage(monkeypatch):
    repo = MagicMock(spec=service.repo)
    monkeypatch.setattr(service, "repo", repo)
    repo.lock_observation_binding.return_value = dict(
        tenant_id="t", proposal_id="p", case_id="c", work_id="w", revision=1, status="DISCUSSING")
    repo.observation_event.return_value = None
    return MagicMock(), repo


@pytest.mark.parametrize("source_keys", [
    pytest.param([{"order": "ignored", "ota": "ignored"}], id="mapping-pair"),
    [{"order", "ota"}], [frozenset(("order", "ota"))],
    {("order", "ota"): "ignored"}, {("order", "ota")},
    None, 1, [], "ab", [None], [1], ["ab"], [()], [("order",)], [("order", "ota", "extra")],
    [(None, "ota")], [("unknown", "ota")], [("case", "  ")], [("work", 1)],
    [("order", "ota"), ["order", "ota"]], [("case", "crm"), {"work": 1, "ops": 2}],
])
def test_invalid_before_transaction(storage, source_keys):
    conn, repo = storage
    with pytest.raises(ValueError, match="^INVALID_OBSERVATION_WINDOW$"):
        InsightService().set_observation_window(conn, **REQUEST, source_keys=source_keys)
    conn.transaction.assert_not_called()
    repo.append_discussion.assert_not_called()
    assert not repo.mock_calls


def test_sorted_decision_replays_once(storage):
    conn, repo = storage
    keys = [["work", "ops"], ("order", "ota"), ["case", "crm"], ("order", "direct")]
    plan = InsightService().set_observation_window(conn, **REQUEST, source_keys=keys)
    assert plan["sources"] == [["case", "crm"], ["order", "direct"], ["order", "ota"], ["work", "ops"]]
    repo.append_discussion.assert_called_once()
    written = repo.append_discussion.call_args.kwargs
    assert written["message_kind"] == "DECISION"
    assert written["body"] == plan
    repo.observation_event.return_value = written["body"]
    replay = InsightService().set_observation_window(conn, **REQUEST, source_keys=tuple(reversed(plan["sources"])))
    assert replay == plan
    repo.append_discussion.assert_called_once()
