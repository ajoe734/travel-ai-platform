from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from services.agency.itinerary_state import (
    Line,
    LineDifference,
    Observation,
    Quote,
    Scope,
    aggregate_itinerary,
)

SCOPE = Scope("t1", "w1", "q1")
NOW = datetime(2026, 12, 16, 10, tzinfo=timezone(timedelta(hours=8)))
LEAD = timedelta(minutes=15)
RIDE = Line("ride", "接送", "JPY", 3600, "r1")
BASE = Quote(
    SCOPE,
    2,
    "snapshot-v2",
    frozenset(
        {
            Line("room", "住宿", "TWD", 10400, "h1"),
            RIDE,
            Line("tour", "體驗", "USD", 3200, "x1"),
            Line("pass", "票券", "JPY", 1400, "p1"),
        }
    ),
)
ROWS = tuple(
    Observation(
        SCOPE,
        item,
        1,
        "CONFIRMED",
        "ops-" + item,
        NOW + LEAD,
        impact,
        cancellation,
        frozenset(deps),
        evidence_ref="proof-" + item,
    )
    for item, impact, cancellation, deps in (
        ("room", "獨立入住", "房晚另計", []),
        ("ride", "影響體驗報到", "查派車費", []),
        ("tour", "核對到場時間", "查場次退費", ["ride"]),
        ("pass", "可獨立入場", "票券不可退", []),
    )
)


def project(rows=ROWS, **options):
    return aggregate_itinerary(
        rows, **{"quote": BASE, "now": NOW, "lead": LEAD, **options}
    )


@pytest.mark.parametrize(
    "status,action",
    [
        ("REQUESTED", "等待"),
        ("PENDING", "等待"),
        ("UNKNOWN", "查核"),
    ],
)
def test_contact_is_not_supply(status, action):
    ride = replace(
        ROWS[1], revision=2, status=status, contact_sent=True, evidence_ref=None
    )
    state = project([ride, *ROWS, ride])
    assert state.supply_label == "部分確認"
    segment = state.segments["ride"]
    assert segment.effective_status == status
    assert segment.next_action == action
    assert segment.source.owner == "ops-ride"
    assert segment.source.due_at == NOW + LEAD
    assert segment.source.connection_impact == "影響體驗報到"
    assert state.affected == {"ride", "tour"}
    assert state == project([*reversed(ROWS), ride])


def test_earliest_hold_boundary_and_fresh_result():
    deadline = NOW + LEAD
    early = replace(
        ROWS[1], revision=2, status="HELD", hold_until=deadline.astimezone(timezone.utc)
    )
    late = replace(ROWS[0], revision=2, status="HELD", hold_until=deadline + 3 * LEAD)
    rows = [late, *ROWS, early]
    before = project(rows, now=NOW - timedelta(microseconds=1))
    assert before.earliest_hold == deadline
    assert before.segments["ride"].risk_at == NOW
    assert before.segments["ride"].next_action == "等待"
    assert project(rows).segments["ride"].next_action == "跟催"
    assert project(rows).segments["room"].next_action == "等待"
    for instant in (deadline, deadline + timedelta(seconds=1)):
        expired = project(rows, now=instant)
        assert expired.segments["ride"].effective_status == "EXPIRED"
        assert expired.segments["ride"].next_action == "重查"
        assert expired.earliest_hold == late.hold_until
        assert expired.segments["ride"].source == early
    fresh = replace(ROWS[1], revision=3, evidence_ref="new-confirmation")
    checked = project([fresh, *rows, early], now=deadline)
    assert checked.segments["ride"].effective_status == "CONFIRMED"
    assert checked.segments["ride"].risk_at is None


def revise(**changes):
    return Quote(
        SCOPE, 3, "snapshot-v3", (BASE.lines - {RIDE}) | {replace(RIDE, **changes)}
    )


def test_price_change_keeps_supply_and_requires_full_snapshot():
    new = revise(amount_minor=3900)
    baseline = project(valid_consent=BASE)
    assert baseline.supply_label == "全部確認"
    for consent in (
        None,
        BASE,
        replace(new, content_hash="other"),
        revise(amount_minor=3901),
        revise(amount_minor=3900, terms_hash="other"),
        replace(new, scope=replace(SCOPE, tenant_id="t2")),
    ):
        state = project(quote=new, previous=BASE, valid_consent=consent)
        assert state.required_consent == new
        assert state.delta_minor == {"JPY": 300}
        assert state.changed == {"ride"}
        assert state.affected == {"ride", "tour"}
        assert state.segments == baseline.segments
    assert project(quote=new, previous=BASE, valid_consent=new).required_consent is None
    switched = project(quote=revise(currency="USD", amount_minor=2500), previous=BASE)
    assert switched.line_differences == {
        "ride": LineDifference(RIDE, replace(RIDE, currency="USD", amount_minor=2500))
    }
    assert switched.delta_minor == {"JPY": -3600, "USD": 2500}


def test_cancel_one_preserves_other_results_and_assessments():
    cancelled = replace(
        ROWS[1], revision=3, status="CANCELLED", evidence_ref="void-ride"
    )
    pending = replace(ROWS[1], revision=2, status="UNKNOWN", evidence_ref=None)
    state = project([cancelled, pending, *ROWS, cancelled])
    assert state == project([*ROWS, pending, cancelled])
    assert state.supply_label == "部分確認"
    assert state.segments["ride"].effective_status == "CANCELLED"
    assert state.affected == {"ride", "tour"}
    for item in ("room", "tour", "pass"):
        segment = state.segments[item]
        assert segment == project().segments[item]
        assert segment.source.cancellation_impact and segment.source.connection_impact


@pytest.mark.parametrize(
    "change",
    [
        {"scope": replace(SCOPE, tenant_id="t2")},
        {"scope": replace(SCOPE, work_id="w2")},
        {"scope": replace(SCOPE, quote_id="q2")},
        {"depends_on": frozenset({"outside"})},
        {"evidence_ref": None, "contact_sent": True},
        {"owner": " "},
        {"due_at": NOW.replace(tzinfo=None)},
        {"status": "HELD"},
        {"hold_until": NOW},
        {"status": "SENT"},
        {"connection_impact": ""},
    ],
)
def test_invalid_observation(change):
    with pytest.raises(ValueError):
        project([replace(ROWS[0], **change), *ROWS[1:]])


def test_reject_conflicting_history_even_when_superseded():
    with pytest.raises(ValueError, match="衝突"):
        project([replace(ROWS[0], revision=2), *ROWS, replace(ROWS[0], owner="other")])
    with pytest.raises(ValueError):
        project(ROWS[:-1])
    with pytest.raises(ValueError):
        project(lead=timedelta(0))
    with pytest.raises(ValueError):
        project(previous=BASE, quote=replace(revise(amount_minor=3900), revision=2))


def test_terms_change_and_connection_chain_do_not_overwrite_suppliers():
    rows = [*ROWS[:3], replace(ROWS[3], depends_on=frozenset({"tour"}))]
    new = revise(terms_hash="new-time")
    state = project(rows, previous=BASE, quote=new, valid_consent=BASE)
    assert state.required_consent == new
    assert state.changed == {"ride"}
    assert state.affected == {"ride", "tour", "pass"}
    assert state.segments == project(rows).segments
    assert state.line_differences == {
        "ride": LineDifference(RIDE, replace(RIDE, terms_hash="new-time"))
    }
    assert state.delta_minor == {"JPY": 0}
