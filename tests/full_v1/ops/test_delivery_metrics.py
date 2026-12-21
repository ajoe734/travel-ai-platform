"""正式 replay 之上的通知投遞延遲彙總規則。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from services.ops.delivery_metrics import _delivery_sample, _timestamp


UTC = timezone.utc
SENT = datetime(2026, 1, 1, tzinfo=UTC)


class Connection:
    def __init__(self, rows, started=SENT):
        self.rows, self.started = rows, started

    def execute(self, query, params):
        if "FROM inbox_event" in query:
            return SimpleNamespace(fetchall=lambda: self.rows)
        assert "FROM execution_attempt" in query
        return SimpleNamespace(fetchone=lambda: (self.started,))


def replay(*receipts, unlinked=(), quarantined=()):
    return SimpleNamespace(
        applied_receipts=tuple(receipt_id for receipt_id, _, _ in receipts),
        unlinked=unlinked,
        quarantined=quarantined,
        state=SimpleNamespace(receipts={receipt_id: (attempt, kind) for receipt_id, attempt, kind in receipts}),
    )


def test_actual_delivery_and_receipt_observation_delay_have_separate_bases():
    actual = SENT + timedelta(seconds=7)
    observed = actual.astimezone(timezone(timedelta(hours=8))) + timedelta(seconds=3)
    item = replay(("receipt", "attempt", "DELIVERED"))
    sample = _delivery_sample(Connection([("receipt", {"delivered_at": actual.isoformat()}, observed)]), "tenant", item)
    assert sample == (7, 3)


def test_duplicate_same_attempt_same_delivery_time_counts_one_sample():
    actual = SENT + timedelta(seconds=7)
    item = replay(("one", "attempt", "DELIVERED"), ("two", "attempt", "DELIVERED"))
    sample = _delivery_sample(Connection([
        ("one", {"delivered_at": actual.isoformat()}, actual + timedelta(seconds=4)),
        ("two", {"delivered_at": actual.isoformat()}, actual + timedelta(seconds=2)),
    ]), "tenant", item)
    assert sample == (7, 2)


def test_resend_or_late_delivery_from_different_attempt_is_not_guessed():
    actual = SENT + timedelta(seconds=7)
    item = replay(("one", "first", "DELIVERED"), ("two", "resend", "DELIVERED"))
    assert _delivery_sample(Connection([
        ("one", {"delivered_at": actual.isoformat()}, actual),
        ("two", {"delivered_at": actual.isoformat()}, actual),
    ]), "tenant", item) == "ambiguous_delivery_evidence"


def test_late_delivery_from_original_attempt_after_a_failed_resend_is_counted_once():
    actual = SENT + timedelta(seconds=7)
    item = replay(("late-original", "first", "DELIVERED"), ("failed-resend", "resend", "FAILED"))
    sample = _delivery_sample(Connection([
        ("late-original", {"delivered_at": actual.isoformat()}, actual + timedelta(seconds=2)),
    ]), "tenant", item)
    assert sample == (7, 2)


def test_untrusted_or_incomplete_evidence_is_excluded_not_inferred():
    accepted = replay(("accepted", "attempt", "ACCEPTED"))
    assert _delivery_sample(Connection([]), "tenant", accepted) == "accepted_only"
    delivered = replay(("receipt", "attempt", "DELIVERED"), unlinked=("stray",))
    assert _delivery_sample(Connection([],), "tenant", delivered) == "unlinked_receipt"
    assert _timestamp("2026-01-01T00:00:00") is None


def test_time_inversion_and_missing_actual_delivery_time_are_not_samples():
    item = replay(("receipt", "attempt", "DELIVERED"))
    assert _delivery_sample(Connection([("receipt", {}, SENT)]), "tenant", item) == "missing_delivery_timestamp"
    assert _delivery_sample(Connection([("receipt", {"delivered_at": (SENT - timedelta(seconds=1)).isoformat()}, SENT)]), "tenant", item) == "time_inversion"
