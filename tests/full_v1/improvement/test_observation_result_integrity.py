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
    monkeypatch.setattr(repo, "observation_controls", lambda conn, binding: [
        (key, body) for key, body in events.items()
        if body.get("control") and body.get("revision") == binding["revision"]])
    monkeypatch.setattr("services.insights.service._control_actor", lambda *args: None)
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


@pytest.fixture
def planned(monkeypatch):
    conn = MagicMock()
    events, rows = {}, []
    binding = dict(KEY, case_id="c", work_id="w", revision=1, status="DISCUSSING")
    monkeypatch.setattr(repo, "lock_observation_binding", lambda *a, **kw: binding)
    monkeypatch.setattr(repo, "observation_event", lambda conn, binding, key: events.get(key))
    monkeypatch.setattr(repo, "observation_controls", lambda conn, binding: [
        (key, body) for key, body in events.items()
        if body.get("control") and body.get("revision") == binding["revision"]])
    monkeypatch.setattr("services.insights.service._control_actor", lambda *args: None)
    monkeypatch.setattr(repo, "append_discussion", lambda conn, *, message_id, body, **kw: events.setdefault(message_id, body))
    monkeypatch.setattr(repo, "create_insight", lambda conn, *, insight_id, **item: rows.append(dict(item, id=insight_id)))
    service = InsightService()
    service.set_observation_window(conn, **KEY, expected_revision=1, start=date(2026, 1, 2),
                                   end=date(2026, 1, 3), timezone="Asia/Taipei", source_keys=[("case", "crm")])
    return service, conn, binding, events, rows


def test_extend_preserves_baseline_and_stop_skips_source_calculation(planned, monkeypatch):
    service, conn, binding, events, rows = planned
    change = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    original = events[ow.event_id(binding, "decision")]
    service.control_observation(conn, **change, control="EXTEND", sequence=0, end="2026-01-05")
    view = service.get_observation_window(conn, **KEY, revision=1, now=NOW)
    assert original["end"] == "2026-01-03"
    assert view["plan"]["original_end"] == "2026-01-03"
    service.control_observation(conn, **change, control="STOP", sequence=1)
    monkeypatch.setattr(ow, "observations", lambda *args: pytest.fail("stopped window calculated sources"))
    stopped = service.evaluate_observation_window(conn, **KEY, expected_revision=1,
                                                  now="2026-01-09T00:00:00Z", sources=[SOURCE])
    assert stopped["state"] == "STOPPED" and stopped["results"] == [] and not rows
    with pytest.raises(ValueError, match="OBSERVATION_(VERSION_CONFLICT|CLOSED)"):
        service.control_observation(conn, **change, control="EXTEND", sequence=1, end="2026-01-06")


def test_control_rejects_stale_or_wrong_proposal_scope(planned):
    service, conn, _, _, _ = planned
    request = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    with pytest.raises(ValueError, match="SCOPE_MISMATCH"):
        service.control_observation(conn, **dict(request, work_id="other"), control="STOP", sequence=0)
    service.control_observation(conn, **request, control="EXTEND", sequence=0, end="2026-01-04")
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        service.control_observation(conn, **request, control="STOP", sequence=0)


def test_control_requires_authenticated_session_actor_before_any_write(monkeypatch):
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = ("someone-else",)
    with pytest.raises(ValueError, match="OBSERVATION_ACTOR_UNAUTHORIZED"):
        InsightService().control_observation(
            conn, **KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager",
            control="STOP", sequence=0, now=NOW)
    # The rejection precedes the binding lookup and discussion append.
    assert conn.execute.call_count == 1


@pytest.mark.parametrize("damage", [
    lambda event: event.pop("end"),
    lambda event: event.update(end=5),
    lambda event: event.update(end="2026-13-01"),
    lambda event: event.pop("actor_id"),
    lambda event: event.pop("changed_at"),
    lambda event: event.update(work_id="other"),
    lambda event: event.update(case_id="other"),
    lambda event: event.update(plan_hash="0" * 64),
])
def test_control_history_rejects_malformed_or_misbound_events(planned, damage):
    service, conn, binding, events, _ = planned
    change = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    service.control_observation(conn, **change, control="EXTEND", sequence=0, end="2026-01-05")
    damage(events[ow.event_id(binding, "control:1")])
    with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
        service.get_observation_window(conn, **KEY, revision=1, now=NOW)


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
