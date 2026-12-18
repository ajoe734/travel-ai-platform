"""只模擬儲存介面，讀取結果仍走正式 repository 的排序與驗證。"""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock

import pytest

from db.repository import insight_repository as repo
from services.insights import InsightService, observation_window as ow
from services.insights.improvement_metrics import Case, Source

NOW = "2026-01-02T16:00:00Z"
KEY = dict(tenant_id="t", proposal_id="p")
SOURCE = Source("t", "t", "crm", "1", NOW, "Asia/Taipei", "case",
                (Case("a", "2026-01-02T00:00:00Z", True),))


@pytest.fixture
def recorded(monkeypatch):
    conn = MagicMock()
    events, rows = {}, []
    binding = dict(KEY, case_id="c", work_id="w", revision=1, status="DISCUSSING")

    def append(conn, *, message_id, body, **kwargs):
        assert message_id not in events
        events[message_id] = body

    def insert(conn, *, insight_id, **item):
        for field in ("period_start", "period_end"):
            item[field] = datetime.fromisoformat(item[field]).astimezone(timezone.utc)
        rows.append(dict(item, id=insight_id))
        return rows[-1]

    monkeypatch.setattr(repo, "lock_observation_binding", lambda *a, **kw: binding)
    monkeypatch.setattr(repo, "observation_event", lambda conn, binding, key: events.get(key))
    monkeypatch.setattr(repo, "append_discussion", append)
    monkeypatch.setattr(repo, "create_insight", insert)
    conn.execute.return_value.fetchall.side_effect = lambda: [
        tuple(row[k] for k in repo._INSIGHT) for row in reversed(rows)]
    svc = InsightService()
    svc.set_observation_window(conn, **KEY, expected_revision=1, start=date(2026, 1, 2),
                               end=date(2026, 1, 3), timezone="Asia/Taipei", source_keys=[("case", "crm")])

    def replay():
        return svc.evaluate_observation_window(conn, **KEY, expected_revision=1, now=NOW, sources=[SOURCE])

    def read():
        return svc.get_observation_window(conn, **KEY, revision=1, now=NOW)

    first = replay()
    return rows, events[ow.event_id(binding, "result")], first, read, replay


def test_duplicate_event_id(recorded):
    rows, event, first, read, replay = recorded
    event["ids"].append(event["ids"][0])
    for call in (read, replay):
        with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
            call()


def test_order_and_all_fields(recorded):
    rows, event, first, read, replay = recorded
    assert first["state"] == "RECORDED"
    assert [r["coverage"]["period"] for r in first["results"]] == ["baseline", "observation"]
    assert first["results"] == rows
    assert read() == replay() == first
    assert len(rows) == 2


@pytest.mark.parametrize("damage", [
    lambda rows, event: rows.pop(),
    lambda rows, event: rows.append(rows[0]),
    lambda rows, event: rows[0].update(tenant_id="other"),
    lambda rows, event: rows[0].update(case_id="other"),
    lambda rows, event: rows[0]["coverage"].update(work_id="other"),
    lambda rows, event: rows[0].update(result_hash="0" * 64),
    lambda rows, event: rows[0].update(numerator={"value": 42}),
    lambda rows, event: rows[0].update(hypotheses=[{"text": "假說"}]),
    lambda rows, event: rows[0].update(period_end=rows[1]["period_end"]),
    lambda rows, event: event["ids"].reverse(),
    lambda rows, event: event.update(digest="0" * 64),
    lambda rows, event: event.update(ids=[]),
])
def test_corruption_rejected(recorded, damage):
    rows, event, first, read, replay = recorded
    damage(rows, event)
    for call in (read, replay):
        with pytest.raises(ValueError, match="OBSERVATION_(LINEAGE_INVALID|RESULT_CONFLICT)"):
            call()


def test_same_result_under_another_id(recorded):
    rows, event, first, read, replay = recorded
    rows[1] = dict(rows[0], id=rows[1]["id"])
    for call in (read, replay):
        with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
            call()
