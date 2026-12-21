"""固定時鐘驗證每段未知的分母與等待時間。"""
from datetime import datetime, timedelta, timezone

import pytest

from services.ops.reconciliation_metrics import measure_observations

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOW = START + timedelta(seconds=100)


def row(attempt, sequence, seconds, outcome):
    return dict(attempt_no=attempt, observation_sequence=sequence,
                observed_at=START + timedelta(seconds=seconds), outcome=outcome)


def test_repeated_unknown_pending_and_second_open_interval():
    report = measure_observations([
        row(1, 1, 2, "UNKNOWN"), row(2, 1, 10, "UNKNOWN"),
        row(2, 2, 32, "PENDING"), row(3, 1, 40, "PENDING"),
        row(4, 1, 60, "UNKNOWN"), row(5, 1, 90, "UNKNOWN"),
    ], now=NOW)
    assert report.unreadable_reason is None
    assert report.sample_count == 2
    assert [(s.outcome, s.wait_seconds) for s in report.resolved] == [("PENDING", 30)]
    assert report.open_wait_seconds == 40


def test_known_outcomes_close_once_and_equal_instants_are_valid():
    same = row(1, 2, 0, "SUCCEEDED")
    same["observed_at"] = START.astimezone(timezone(timedelta(hours=8)))
    report = measure_observations([
        row(1, 1, 0, "UNKNOWN"), same, row(2, 1, 10, "UNKNOWN"),
        row(3, 1, 27, "FAILED"), row(4, 1, 30, "UNKNOWN"),
        row(4, 2, 51.5, "SUCCEEDED"),
    ], now=NOW)
    assert report.sample_count == 3
    assert [(s.outcome, s.wait_seconds) for s in report.resolved] == [
        ("SUCCEEDED", 0), ("FAILED", 17), ("SUCCEEDED", 21.5)]
    assert report.open_wait_seconds is None


def test_pending_alone_is_readable_without_unknown_samples():
    report = measure_observations([row(1, 1, 0, "PENDING")], now=NOW)
    assert report.unreadable_reason is None
    assert report.sample_count == 0


@pytest.mark.parametrize("rows", [
    [], [dict(attempt_no=1, observation_sequence=None, observed_at=None, outcome=None)],
    [dict(row(1, 1, 0, "UNKNOWN"), observed_at=None)],
    [dict(row(1, 1, 0, "UNKNOWN"), observed_at=START.replace(tzinfo=None))],
    [row(1, 1, 101, "UNKNOWN")], [row(1, 1, 1, None)],
    [row(1, 1, 1, "UNKNOWN"), row(2, 1, 0, "PENDING")],
    [row(1, 1, 1, "UNKNOWN"), row(1, 3, 2, "FAILED")],
    [row(1, 1, 1, "UNKNOWN"), row(3, 1, 2, "SUCCEEDED")],
    [row(1, 1, 1, "UNKNOWN"), row(1, 1, 2, "SUCCEEDED")],
])
def test_incomplete_or_inconsistent_trace_has_no_fabricated_wait(rows):
    report = measure_observations(rows, now=NOW)
    assert report.unreadable_reason
    assert report.sample_count == 0
    assert not report.resolved and report.open_wait_seconds is None
