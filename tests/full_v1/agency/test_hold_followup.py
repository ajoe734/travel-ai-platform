from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import re

import psycopg
import pytest

from db.repository.errors import IdempotencyConflict
from services.agency.hold_followup import (
    CHECK_OPERATION,
    FOLLOWUP_OPERATION,
    HOLD_OPERATIONS,
    cancel_stale,
    is_actionable,
    next_wakeup,
    persist_work,
    plan_work,
    projection_version,
    reconcile_work,
    spec_from_task,
)
from services.agency.itinerary_state import Line, Observation, Quote, Scope, aggregate_itinerary
from tests.full_v1.agency.test_itinerary_state import BASE, LEAD, ROWS, SCOPE

T0 = datetime(2026, 12, 16, 2, tzinfo=timezone.utc)
ORIGINS = {i: "op-" + i for i in ("room", "ride", "tour", "pass")}
CASE = "case-1"
# room 到期 T0+60m（風險 T0+45m）；tour 到期 T0+120m（風險 T0+105m）
HOLD = {"room": T0 + timedelta(minutes=60), "tour": T0 + timedelta(minutes=120)}
_BUSINESS_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]*:[A-Za-z0-9_.:-]+$")


def rows(revision=1, holds=HOLD, **extra):
    out = []
    for r in ROWS:
        if r.item in holds:
            r = replace(
                r,
                status="HELD",
                hold_until=holds[r.item],
                revision=revision,
                contact_sent=extra.get("contact_sent", False),
            )
        out.append(r)
    return out


def state(now, rs=None, quote=BASE):
    return aggregate_itinerary(rs or rows(), quote=quote, now=now, lead=LEAD)


def plan(now, rs=None, quote=BASE, **kw):
    return plan_work(state(now, rs, quote=quote), case_id=CASE, origins=ORIGINS, now=now, **kw)


def test_before_risk_nothing_and_wakeup_is_earliest_risk():
    now = T0 + timedelta(minutes=30)
    assert plan(now) == []
    assert next_wakeup(state(now), now=now) == HOLD["room"] - LEAD


def test_earliest_risk_followup_only_and_confirmed_segments_untouched():
    now = HOLD["room"] - LEAD
    (w,) = plan(now)
    assert (w.kind, w.item, w.origin_operation, w.operation) == (
        "FOLLOWUP",
        "room",
        "op-room",
        "agency.hold_followup",
    )
    assert HOLD_OPERATIONS == frozenset({FOLLOWUP_OPERATION, CHECK_OPERATION})
    assert w.operation in HOLD_OPERATIONS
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
    confirmed = [
        replace(r, revision=2, status="CONFIRMED", hold_until=None, evidence_ref="p")
        if r.item == "room"
        else r
        for r in rows()
    ]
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
    row = {
        "tenant_id": w.tenant_id,
        "work_id": w.work_id,
        "operation": w.operation,
        "business_key": w.business_key,
        "request_hash": w.request_hash,
        "request_snapshot": w.snapshot,
    }
    assert spec_from_task(row).business_key == w.business_key


# --- Finding 1：防止舊投影版本倒退（改期、撤回、亂序競爭） ---


def test_stale_rev1_replay_does_not_recreate_or_cancel_rev2():
    now = HOLD["room"] - LEAD
    rs_rev2 = rows(revision=2, holds={**HOLD, "room": HOLD["room"] - timedelta(minutes=1)})
    st_rev2 = state(now, rs_rev2)
    rev2_specs = plan_work(st_rev2, case_id=CASE, origins=ORIGINS, now=now)
    assert len(rev2_specs) == 1 and rev2_specs[0].observation_revision == 2

    st_rev1 = state(now, rows(revision=1))
    create, stale = reconcile_work(st_rev1, rev2_specs, case_id=CASE, origins=ORIGINS, now=now)
    assert create == []
    assert stale == []


def test_stale_rev1_replay_cleans_only_superseded_work_below_watermark():
    now = HOLD["room"] - LEAD
    st_rev1 = state(now, rows(revision=1))
    (rev1_spec,) = plan_work(st_rev1, case_id=CASE, origins=ORIGINS, now=now)

    rs_rev2 = rows(revision=2, holds={**HOLD, "room": HOLD["room"] - timedelta(minutes=1)})
    (rev2_spec,) = plan_work(state(now, rs_rev2), case_id=CASE, origins=ORIGINS, now=now)

    # 現場同時留有 rev1 與 rev2，重播 rev1 只能清 rev1，不能撤銷 rev2 或補建 rev1
    create, stale = reconcile_work(
        st_rev1, [rev1_spec, rev2_spec], case_id=CASE, origins=ORIGINS, now=now
    )
    assert create == []
    assert stale == [rev1_spec]

    # 若 authoritative 已推進至 rev3（已確認），現場殘留的 rev2 也應被標為 stale，但不補建 rev1
    rs_rev3_confirmed = [
        replace(r, revision=3, status="CONFIRMED", hold_until=None, evidence_ref="conf-3")
        if r.item == "room"
        else r
        for r in rows()
    ]
    auth_rev3 = projection_version(state(now, rs_rev3_confirmed))
    create_a, stale_a = reconcile_work(
        st_rev1, [rev2_spec], case_id=CASE, origins=ORIGINS, now=now, authoritative=auth_rev3
    )
    assert create_a == []
    assert stale_a == [rev2_spec]


@pytest.mark.parametrize(
    "rev2_rows_builder",
    [
        lambda: rows(revision=2, holds={**HOLD, "room": HOLD["room"] + timedelta(hours=3)}),
        lambda: [
            replace(r, revision=2, status="CONFIRMED", hold_until=None, evidence_ref="conf-2")
            if r.item == "room"
            else r
            for r in rows()
        ],
        lambda: [
            replace(r, revision=2, status="CANCELLED", hold_until=None, evidence_ref="void-2")
            if r.item == "room"
            else r
            for r in rows()
        ],
    ],
)
def test_reschedule_or_withdraw_with_authoritative_version_blocks_rev1_replay(rev2_rows_builder):
    now = HOLD["room"] - LEAD
    st_rev1 = state(now, rows(revision=1))
    (rev1_spec,) = plan_work(st_rev1, case_id=CASE, origins=ORIGINS, now=now)

    st_rev2 = state(now, rev2_rows_builder())
    auth = projection_version(st_rev2)

    assert plan_work(st_rev1, case_id=CASE, origins=ORIGINS, now=now, authoritative=auth) == []
    assert not is_actionable(
        rev1_spec, st_rev1, case_id=CASE, origins=ORIGINS, now=now, authoritative=auth
    )
    assert reconcile_work(
        st_rev1, [], case_id=CASE, origins=ORIGINS, now=now, authoritative=auth
    ) == ([], [])
    # 若現場尚有殘留 rev1 工作，僅可列為 stale 清理，不可補建 rev1
    assert reconcile_work(
        st_rev1, [rev1_spec], case_id=CASE, origins=ORIGINS, now=now, authoritative=auth
    ) == ([], [rev1_spec])


def test_out_of_order_multi_segment_and_clock_regression_protection():
    # room 已到 rev2（提前 1 分鐘），tour 升至 rev2；亂序舊事件帶 room=rev1, tour=rev2
    now = HOLD["tour"] - LEAD
    rs_room_rev2 = rows(revision=2, holds={**HOLD, "room": HOLD["room"] - timedelta(minutes=1)})
    st_room_rev2 = state(now, rs_room_rev2)
    room_rev2 = [
        w
        for w in plan_work(st_room_rev2, case_id=CASE, origins=ORIGINS, now=now)
        if w.item == "room"
    ][0]

    mixed_rows = [
        replace(r, revision=2, status="HELD", hold_until=HOLD["tour"])
        if r.item == "tour"
        else r
        for r in rows(revision=1)
    ]
    st_mixed = state(now, mixed_rows)
    create, stale = reconcile_work(st_mixed, [room_rev2], case_id=CASE, origins=ORIGINS, now=now)
    assert [w.item for w in create] == ["tour"]
    assert create[0].observation_revision == 2
    assert stale == []

    # 同版同期限已進入 CHECK，舊時鐘（risk_at）重播不得補建 FOLLOWUP 或取消 CHECK
    st_rev1_due = state(HOLD["room"], rows(revision=1))
    (check_spec,) = [
        w
        for w in plan_work(st_rev1_due, case_id=CASE, origins=ORIGINS, now=HOLD["room"])
        if w.item == "room"
    ]
    early_now = HOLD["room"] - LEAD
    st_rev1_early = state(early_now, rows(revision=1))
    assert reconcile_work(
        st_rev1_early, [check_spec], case_id=CASE, origins=ORIGINS, now=early_now
    ) == ([], [])

    # 同版同期限已進入 FOLLOWUP，更早時鐘（risk_at 之前）重播不得取消 FOLLOWUP
    (followup_spec,) = plan_work(st_rev1_early, case_id=CASE, origins=ORIGINS, now=early_now)
    before_risk = T0 + timedelta(minutes=30)
    st_rev1_before_risk = state(before_risk, rows(revision=1))
    assert reconcile_work(
        st_rev1_before_risk, [followup_spec], case_id=CASE, origins=ORIGINS, now=before_risk
    ) == ([], [])

    # 若同 slot 同時存在 FOLLOWUP 與 CHECK，更早時鐘重播保留 CHECK 並將已退位的 FOLLOWUP 標為 stale
    assert reconcile_work(
        st_rev1_before_risk,
        [followup_spec, check_spec],
        case_id=CASE,
        origins=ORIGINS,
        now=before_risk,
    ) == ([], [followup_spec])


def test_reconcile_rejects_cross_scope_existing():
    now = HOLD["room"] - LEAD
    (w,) = plan(now)
    st = state(now)
    for bad in (
        replace(w, tenant_id="other-tenant"),
        replace(w, work_id="other-work"),
        replace(w, case_id="other-case"),
    ):
        with pytest.raises(ValueError):
            reconcile_work(st, [bad], case_id=CASE, origins=ORIGINS, now=now)


# --- Finding 2：無歧義識別編碼與完整 scope 核對 ---


@pytest.mark.parametrize(
    "item_a,origin_a,item_b,origin_b",
    [
        ("a", "b|c", "a|b", "c"),
        ('a","b', "c", "a", '","b":"c'),
        ("a:b\\c", "d", "a", "b\\c:d"),
    ],
)
def test_delimiter_collision_segments_stay_distinct_and_match_contract(
    item_a, origin_a, item_b, origin_b
):
    deadline = HOLD["room"]
    q = Quote(
        SCOPE,
        1,
        "hash-collision-case",
        frozenset(
            {
                Line(item_a, "住宿", "TWD", 100, "t1"),
                Line(item_b, "接送", "TWD", 100, "t2"),
                Line("tour", "體驗", "TWD", 100, "t3"),
                Line("pass", "票券", "TWD", 100, "t4"),
            }
        ),
    )
    obs = [
        Observation(SCOPE, item_a, 1, "HELD", "ops", deadline, "i", "c", hold_until=deadline, evidence_ref="e1"),
        Observation(SCOPE, item_b, 1, "HELD", "ops", deadline, "i", "c", hold_until=deadline, evidence_ref="e2"),
        Observation(SCOPE, "tour", 1, "CONFIRMED", "ops", deadline, "i", "c", evidence_ref="e3"),
        Observation(SCOPE, "pass", 1, "CONFIRMED", "ops", deadline, "i", "c", evidence_ref="e4"),
    ]
    st = aggregate_itinerary(obs, quote=q, now=deadline, lead=LEAD)
    origins = {item_a: origin_a, item_b: origin_b, "tour": "op-tour", "pass": "op-pass"}

    planned = plan_work(st, case_id=CASE, origins=origins, now=deadline)
    assert len(planned) == 2
    assert len({w.business_key for w in planned}) == 2
    assert len({w.task_id for w in planned}) == 2
    for w in planned:
        assert len(w.business_key) <= 200
        assert _BUSINESS_KEY_RE.fullmatch(w.business_key)

    create, stale = reconcile_work(st, [], case_id=CASE, origins=origins, now=deadline)
    assert {(w.item, w.origin_operation) for w in create} == {(item_a, origin_a), (item_b, origin_b)}
    assert stale == []

    roundtripped = [
        spec_from_task(
            {
                "tenant_id": w.tenant_id,
                "work_id": w.work_id,
                "operation": w.operation,
                "business_key": w.business_key,
                "request_hash": w.request_hash,
                "request_snapshot": w.snapshot,
            }
        )
        for w in create
    ]
    assert roundtripped == create


def test_cross_quote_scope_invalidates_old_work_and_prevents_replay():
    now = HOLD["room"] - LEAD
    st_q1 = state(now, rows(revision=1), quote=BASE)
    (spec_q1,) = plan_work(st_q1, case_id=CASE, origins=ORIGINS, now=now)

    scope_q2 = replace(SCOPE, quote_id="q2")
    quote_q2 = replace(BASE, scope=scope_q2)
    rows_q2 = [replace(r, scope=scope_q2) for r in rows(revision=1)]
    st_q2 = state(now, rows_q2, quote=quote_q2)
    (spec_q2,) = plan_work(st_q2, case_id=CASE, origins=ORIGINS, now=now)

    assert spec_q1.business_key != spec_q2.business_key
    assert spec_q1.task_id != spec_q2.task_id
    assert not is_actionable(spec_q1, st_q2, case_id=CASE, origins=ORIGINS, now=now)

    create, stale = reconcile_work(st_q2, [spec_q1], case_id=CASE, origins=ORIGINS, now=now)
    assert create == [spec_q2]
    assert stale == [spec_q1]

    auth_q2 = projection_version(st_q2)
    assert plan_work(st_q1, case_id=CASE, origins=ORIGINS, now=now, authoritative=auth_q2) == []
    assert reconcile_work(
        st_q1, [spec_q2], case_id=CASE, origins=ORIGINS, now=now, authoritative=auth_q2
    ) == ([], [])


def test_is_actionable_rejects_any_scope_mismatch():
    now = HOLD["room"] - LEAD
    st = state(now)
    (w,) = plan_work(st, case_id=CASE, origins=ORIGINS, now=now)
    for bad in (
        replace(w, tenant_id="t-other"),
        replace(w, work_id="w-other"),
        replace(w, case_id="case-other"),
        replace(w, quote_id="q-other"),
    ):
        assert not is_actionable(bad, st, case_id=CASE, origins=ORIGINS, now=now)


def test_spec_from_task_rejects_mismatched_key_or_hash_or_facts():
    (w,) = plan(HOLD["room"] - LEAD)
    base_row = {
        "tenant_id": w.tenant_id,
        "work_id": w.work_id,
        "operation": w.operation,
        "business_key": w.business_key,
        "request_hash": w.request_hash,
        "request_snapshot": w.snapshot,
    }
    with pytest.raises(ValueError):
        spec_from_task({**base_row, "business_key": "agency.hold.followup:v2:tampered"})
    with pytest.raises(ValueError):
        spec_from_task({**base_row, "request_hash": "0" * 64})
    with pytest.raises(ValueError):
        spec_from_task(
            {
                **base_row,
                "request_snapshot": {**w.snapshot, "supply_confirmed": True},
            }
        )
    with pytest.raises(ValueError):
        spec_from_task(
            {
                **base_row,
                "request_snapshot": {**w.snapshot, "external_side_effects": True},
            }
        )


# --- Finding 3（單元 stub 邊界，僅驗證 UniqueViolation 分支；真實 PG 行為見 tests/db） ---


class _DummyTx:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _DummyConn:
    def transaction(self):
        return _DummyTx()


class _UniqueConflictRepo:
    def __init__(self, winner):
        self.winner = winner

    def create_execution_task(self, *args, **kwargs):
        raise psycopg.errors.UniqueViolation("duplicate key")

    def get_execution_task_by_business_key(self, *args, **kwargs):
        return self.winner


def test_persist_work_unique_violation_enforces_winner_existence_and_hash():
    (w,) = plan(HOLD["room"] - LEAD)
    matching_winner = {
        "id": w.task_id,
        "tenant_id": w.tenant_id,
        "work_id": w.work_id,
        "operation": w.operation,
        "business_key": w.business_key,
        "request_hash": w.request_hash,
        "status": "NEW",
    }
    assert persist_work(_DummyConn(), [w], repo=_UniqueConflictRepo(matching_winner)) == [
        matching_winner
    ]

    mismatched_hash_winner = {**matching_winner, "request_hash": "0" * 64}
    with pytest.raises(IdempotencyConflict):
        persist_work(_DummyConn(), [w], repo=_UniqueConflictRepo(mismatched_hash_winner))

    mismatched_work_winner = {**matching_winner, "work_id": "w-other"}
    with pytest.raises(IdempotencyConflict):
        persist_work(_DummyConn(), [w], repo=_UniqueConflictRepo(mismatched_work_winner))

    with pytest.raises(psycopg.errors.UniqueViolation):
        persist_work(_DummyConn(), [w], repo=_UniqueConflictRepo(None))


def test_cancel_stale_rejects_mismatched_hash():
    (w,) = plan(HOLD["room"] - LEAD)

    class _MismatchRepo:
        def get_execution_task_by_business_key(self, *args, **kwargs):
            return {
                "id": w.task_id,
                "tenant_id": w.tenant_id,
                "work_id": w.work_id,
                "operation": w.operation,
                "business_key": w.business_key,
                "request_hash": "0" * 64,
                "status": "NEW",
                "revision": 1,
            }

    with pytest.raises(IdempotencyConflict):
        cancel_stale(_DummyConn(), [w], repo=_MismatchRepo())
