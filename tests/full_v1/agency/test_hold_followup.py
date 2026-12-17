from dataclasses import replace
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest

from services.agency.hold_followup import (
    is_actionable, next_wakeup, plan_work, reconcile_work, spec_from_task,
)
from services.agency.itinerary_state import aggregate_itinerary
from tests.full_v1.agency.test_itinerary_state import BASE, LEAD, ROWS, SCOPE

T0 = datetime(2026, 12, 16, 2, tzinfo=timezone.utc)
ORIGINS = {i: "op-" + i for i in ("room", "ride", "tour", "pass")}
CASE = "case-1"
# room 到期 T0+60m（風險 T0+45m）；tour 到期 T0+120m（風險 T0+105m）
HOLD = {"room": T0 + timedelta(minutes=60), "tour": T0 + timedelta(minutes=120)}


def rows(revision=1, holds=HOLD, **extra):
    out = []
    for r in ROWS:
        if r.item in holds:
            r = replace(r, status="HELD", hold_until=holds[r.item], revision=revision,
                        contact_sent=extra.get("contact_sent", False))
        out.append(r)
    return out


def state(now, rs=None):
    return aggregate_itinerary(rs or rows(), quote=BASE, now=now, lead=LEAD)


def plan(now, rs=None):
    return plan_work(state(now, rs), case_id=CASE, origins=ORIGINS, now=now)


def test_before_risk_nothing_and_wakeup_is_earliest_risk():
    now = T0 + timedelta(minutes=30)
    assert plan(now) == []
    assert next_wakeup(state(now), now=now) == HOLD["room"] - LEAD


def test_earliest_risk_followup_only_and_confirmed_segments_untouched():
    now = HOLD["room"] - LEAD
    (w,) = plan(now)
    assert (w.kind, w.item, w.origin_operation, w.operation) == (
        "FOLLOWUP", "room", "op-room", "agency.hold_followup")
    assert w.case_id == CASE and w.tenant_id == SCOPE.tenant_id
    assert {x.item for x in plan(now)} == {"room"}  # tour 與已確認段不受影響


def test_two_deadlines_are_independent():
    now = HOLD["tour"] - LEAD
    got = {(w.item, w.kind) for w in plan(now)}
    assert got == {("room", "CHECK"), ("tour", "FOLLOWUP")}


def test_exact_deadline_switches_to_check_only():
    now = HOLD["room"]
    (w,) = plan(now)
    assert (w.kind, w.run_at) == ("CHECK", HOLD["room"])
    assert plan(now - timedelta(microseconds=1))[0].kind == "FOLLOWUP"


def test_contact_sent_is_not_supply_confirmation():
    now = HOLD["room"] + timedelta(minutes=1)
    rs = rows(contact_sent=True)
    st = state(now, rs)
    assert st.segments["room"].effective_status == "EXPIRED"
    (w,) = [x for x in plan_work(st, case_id=CASE, origins=ORIGINS, now=now) if x.item == "room"]
    assert w.kind == "CHECK" and w.contact_sent
    assert w.snapshot["supply_confirmed"] is False
    assert w.snapshot["external_side_effects"] is False


def test_replay_is_deduplicated_and_deterministic():
    now = HOLD["room"] - LEAD
    first = plan(now)
    again = plan(now + timedelta(minutes=2))
    assert [w.business_key for w in first] == [w.business_key for w in again]
    assert first[0].task_id == again[0].task_id
    create, stale = reconcile_work(state(now), first, case_id=CASE, origins=ORIGINS, now=now)
    assert create == [] and stale == []


def test_concurrent_wakeups_yield_one_key():
    now = HOLD["room"] - LEAD
    with ThreadPoolExecutor(8) as pool:
        keys = list(pool.map(lambda _: tuple(w.task_id for w in plan(now)), range(16)))
    assert len(set(keys)) == 1


def test_reschedule_before_deadline_invalidates_old_work():
    now = HOLD["room"] - LEAD
    (old,) = plan(now)
    moved = {**HOLD, "room": HOLD["room"] + timedelta(hours=3)}
    rs = rows(revision=2, holds=moved)
    st = state(now, rs)
    assert not is_actionable(old, st, case_id=CASE, origins=ORIGINS, now=now)
    create, stale = reconcile_work(st, [old], case_id=CASE, origins=ORIGINS, now=now)
    assert create == [] and stale == [old]
    # 新期限到風險點才產生新版工作，key 與舊版不同
    later = moved["room"] - LEAD
    (new,) = [w for w in plan(later, rs) if w.item == "room"]
    assert new.business_key != old.business_key and new.observation_revision == 2


def test_withdrawn_or_confirmed_hold_does_not_trigger_old_work():
    now = HOLD["room"] + timedelta(minutes=5)
    old = [w for w in plan(now) if w.item == "room"][0]
    confirmed = [replace(r, revision=2, status="CONFIRMED", hold_until=None, evidence_ref="p")
                 if r.item == "room" else r for r in rows()]
    st = state(now, confirmed)
    assert not is_actionable(old, st, case_id=CASE, origins=ORIGINS, now=now)
    assert all(w.item != "room" for w in plan(now, confirmed))


def test_followup_becomes_stale_at_deadline():
    f = plan(HOLD["room"] - LEAD)[0]
    now = HOLD["room"]
    assert not is_actionable(f, state(now), case_id=CASE, origins=ORIGINS, now=now)


def test_tenant_and_origin_identity():
    now = HOLD["room"] - LEAD
    (w,) = plan(now)
    other = replace(w, tenant_id="t2")
    assert other.business_key != w.business_key
    with pytest.raises(ValueError):
        plan_work(state(now), case_id=CASE, origins={}, now=now)
    with pytest.raises(ValueError):
        plan_work(state(now), case_id=" ", origins=ORIGINS, now=now)


def test_roundtrip_from_task_row():
    (w,) = plan(HOLD["room"] - LEAD)
    row = {"tenant_id": w.tenant_id, "work_id": w.work_id, "operation": w.operation,
           "request_snapshot": w.snapshot}
    assert spec_from_task(row).business_key == w.business_key
