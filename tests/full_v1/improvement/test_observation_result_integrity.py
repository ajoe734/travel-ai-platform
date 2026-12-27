"""只模擬儲存介面，讀取結果仍走正式 repository 的排序與驗證。"""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock

import pytest

from db.repository import insight_repository as repo
from services.insights import InsightService, observation_window as ow
from services.insights.improvement_metrics import Case, Source
from services.insights.review import _build_comparisons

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
    def insert(conn, *, insight_id, **item):
        for field in ("period_start", "period_end"):
            item[field] = datetime.fromisoformat(item[field]).astimezone(timezone.utc)
        row = dict(item, id=insight_id)
        rows.append(row)
        return row

    monkeypatch.setattr(repo, "create_insight", insert)
    conn.execute.return_value.fetchall.side_effect = lambda: [
        tuple(row[k] for k in repo._INSIGHT) for row in reversed(rows)]
    service = InsightService()
    service.set_observation_window(conn, **KEY, expected_revision=1, start=date(2026, 1, 2),
                                   end=date(2026, 1, 3), timezone="Asia/Taipei", source_keys=[("case", "crm")])
    return service, conn, binding, events, rows


def test_extend_keeps_original_baseline_and_replays_two_actual_periods(planned):
    service, conn, binding, events, rows = planned
    change = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    original = events[ow.event_id(binding, "decision")]
    service.control_observation(conn, **change, control="EXTEND", sequence=0, end="2026-01-05")
    view = service.get_observation_window(conn, **KEY, revision=1, now=NOW)
    assert original["end"] == "2026-01-03"
    assert view["plan"]["original_end"] == "2026-01-03"
    written = service.evaluate_observation_window(
        conn, **KEY, expected_revision=1, now="2026-01-06T00:00:00Z", sources=[SOURCE])
    assert written == service.get_observation_window(
        conn, **KEY, revision=1, now="2026-01-06T00:00:00Z")
    assert [(row["period_start"].date(), row["period_end"].date()) for row in written["results"]] == [
        (date(2025, 12, 31), date(2026, 1, 1)),
        (date(2026, 1, 1), date(2026, 1, 4)),
    ]
    comparison, = _build_comparisons(written["results"], partial_execution=False, extended=True)
    assert comparison["delta"] is None
    assert comparison["count_delta"] is None
    assert comparison["comparable"] is False
    assert "period_length_changed" in comparison["caveats"]


def test_stop_tracking_preserves_original_decision_and_no_reactivation(planned, monkeypatch):
    service, conn, binding, events, rows = planned
    change = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    original = dict(events[ow.event_id(binding, "decision")])
    service.control_observation(conn, **change, control="EXTEND", sequence=0, end="2026-01-05")
    service.control_observation(conn, **change, control="STOP", sequence=1)
    monkeypatch.setattr(ow, "observations", lambda *args: pytest.fail("stopped window calculated sources"))
    stopped = service.evaluate_observation_window(conn, **KEY, expected_revision=1,
                                                  now="2026-01-09T00:00:00Z", sources=[SOURCE])
    assert stopped["state"] == "STOPPED" and stopped["results"] == [] and not rows
    assert events[ow.event_id(binding, "decision")] == original
    with pytest.raises(ValueError, match="OBSERVATION_CLOSED"):
        service.control_observation(conn, **change, control="EXTEND", sequence=2, end="2026-01-06")


def test_stop_skips_source_calculation_before_result(planned, monkeypatch):
    service, conn, binding, events, rows = planned
    change = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    service.control_observation(conn, **change, control="EXTEND", sequence=0, end="2026-01-05")
    service.control_observation(conn, **change, control="STOP", sequence=1)
    monkeypatch.setattr(ow, "observations", lambda *args: pytest.fail("stopped window calculated sources"))
    stopped = service.evaluate_observation_window(conn, **KEY, expected_revision=1,
                                                  now="2026-01-09T00:00:00Z", sources=[SOURCE])
    assert stopped["state"] == "STOPPED" and stopped["results"] == [] and not rows
    assert len(events) == 3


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


@pytest.mark.parametrize("actor_id", [None, "", " "])
def test_control_rejects_missing_actor_as_unauthorized_before_binding(actor_id):
    conn = MagicMock()
    with pytest.raises(ValueError, match="OBSERVATION_ACTOR_UNAUTHORIZED"):
        InsightService().control_observation(
            conn, **KEY, expected_revision=1, case_id="c", work_id="w", actor_id=actor_id,
            control="STOP", sequence=0, now=NOW)
    assert conn.execute.call_count == 0


@pytest.mark.parametrize("damage", [
    lambda event: event.pop("end"),
    lambda event: event.update(end=5),
    lambda event: event.update(end="2026-13-01"),
    lambda event: event.pop("actor_id"),
    lambda event: event.pop("changed_at"),
    lambda event: event.update(work_id="other"),
    lambda event: event.update(case_id="other"),
    lambda event: event.update(plan_hash="0" * 64),
    lambda event: event.update(sequence=2),
])
def test_control_history_rejects_malformed_or_misbound_events(planned, damage):
    service, conn, binding, events, _ = planned
    change = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    service.control_observation(conn, **change, control="EXTEND", sequence=0, end="2026-01-05")
    damage(events[ow.event_id(binding, "control:1")])
    with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
        service.get_observation_window(conn, **KEY, revision=1, now=NOW)


@pytest.mark.parametrize("damage", [
    lambda first, second: first.update(sequence=2),
    lambda first, second: second.update(end="2026-01-04"),
    lambda first, second: second.update(control="EXTEND"),
])
def test_control_history_rejects_bad_sequence_stop_end_or_events_after_stop(planned, damage):
    service, conn, binding, events, _ = planned
    change = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    service.control_observation(conn, **change, control="EXTEND", sequence=0, end="2026-01-05")
    service.control_observation(conn, **change, control="STOP", sequence=1)
    first = events[ow.event_id(binding, "control:1")]
    second = events[ow.event_id(binding, "control:2")]
    damage(first, second)
    with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
        service.get_observation_window(conn, **KEY, revision=1, now=NOW)


@pytest.mark.parametrize("end", ["2026-01-03", "2026-01-02"])
def test_extend_requires_end_after_current_window_even_before_due(planned, end):
    service, conn, _, _, _ = planned
    request = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager",
                   now="2026-01-02T00:00:00Z")
    with pytest.raises(ValueError, match="INVALID_OBSERVATION_WINDOW"):
        service.control_observation(conn, **request, control="EXTEND", sequence=0, end=end)


def test_control_refuses_stop_after_results_are_recorded(planned):
    service, conn, _, events, _ = planned
    request = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager",
                   now="2026-01-04T00:00:00Z")
    service.evaluate_observation_window(conn, **KEY, expected_revision=1,
                                        now="2026-01-03T00:00:00Z", sources=[SOURCE])
    with pytest.raises(ValueError, match="OBSERVATION_CLOSED"):
        service.control_observation(conn, **request, control="STOP", sequence=0)
    assert len(events) == 2  # immutable decision and result only


def test_extend_refuses_a_window_that_is_already_due(planned):
    service, conn, _, events, _ = planned
    request = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager",
                   now="2026-01-09T00:00:00Z")
    with pytest.raises(ValueError, match="INVALID_OBSERVATION_WINDOW"):
        service.control_observation(conn, **request, control="EXTEND", sequence=0, end="2026-01-05")
    assert len(events) == 1


@pytest.mark.parametrize("control,sequence,end", [
    ("PAUSE", 0, None), ("EXTEND", True, "2026-01-05"),
    ("EXTEND", -1, "2026-01-05"), ("EXTEND", "0", "2026-01-05"),
    ("STOP", 0, "2026-01-03"),
])
def test_control_rejects_invalid_shape_without_writing(planned, control, sequence, end):
    service, conn, _, events, _ = planned
    request = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    with pytest.raises(ValueError, match="INVALID_OBSERVATION_CONTROL"):
        service.control_observation(conn, **request, control=control, sequence=sequence, end=end)
    assert len(events) == 1


def test_control_history_rejects_independent_sequence_and_event_id_damage(planned):
    service, conn, binding, events, _ = planned
    request = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    service.control_observation(conn, **request, control="EXTEND", sequence=0, end="2026-01-05")
    control_key = ow.event_id(binding, "control:1")
    events[control_key]["sequence"] = 2
    with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
        service.get_observation_window(conn, **KEY, revision=1, now=NOW)
    events[control_key]["sequence"] = 1
    events[ow.event_id(binding, "control:99")] = events.pop(control_key)
    with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
        service.get_observation_window(conn, **KEY, revision=1, now=NOW)


def test_control_history_rejects_extend_after_a_legal_stop(planned):
    service, conn, binding, events, _ = planned
    request = dict(**KEY, expected_revision=1, case_id="c", work_id="w", actor_id="manager", now=NOW)
    stopped = service.control_observation(conn, **request, control="STOP", sequence=0)
    later = dict(stopped, control="EXTEND", sequence=2, end="2026-01-04", changed_at="2026-01-03T00:00:00Z")
    events[ow.event_id(binding, "control:2")] = later
    with pytest.raises(ValueError, match="OBSERVATION_LINEAGE_INVALID"):
        service.get_observation_window(conn, **KEY, revision=1, now="2026-01-04T00:00:00Z")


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
