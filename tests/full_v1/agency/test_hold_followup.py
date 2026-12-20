from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import re

import psycopg
import pytest

from db.repository.errors import IdempotencyConflict, VersionConflict
from services.agency.hold_followup import (
    CHECK_OPERATION,
    FOLLOWUP_OPERATION,
    HOLD_OPERATIONS,
    ProjectionVersion,
    WorkSpec,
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
        spec_from_task({**base_row, "business_key": "agency.hold.followup:v3:tampered"})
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


# --- Finding 4：lead 調整導致 run_at 變更時之跟催辨識與舊排程防倒退 ---


def test_lead_adjustment_in_window_replaces_followup_and_keeps_actionable():
    # Codex 最小重現：lead=15m (02:45) 寫入後，於風險窗內 02:55 合法調為 lead=10m (02:50)
    (old,) = plan(HOLD["room"] - LEAD)
    now = HOLD["room"] - timedelta(minutes=5)
    b = aggregate_itinerary(rows(), quote=BASE, now=now, lead=timedelta(minutes=10))
    kw = dict(case_id=CASE, origins=ORIGINS, now=now, authoritative=projection_version(b))

    (new,) = plan_work(b, **kw)
    assert new.kind == "FOLLOWUP" and new.run_at == HOLD["room"] - timedelta(minutes=10)
    assert old.business_key != new.business_key
    assert old.task_id != new.task_id
    assert not is_actionable(old, b, **kw)
    assert is_actionable(new, b, **kw)
    assert reconcile_work(b, [old], **kw) == ([new], [old])

    # 窗內反向延長 lead (10m -> 20m，02:50 -> 02:40) 亦應替換為新版有效跟催
    b_longer = aggregate_itinerary(rows(), quote=BASE, now=now, lead=timedelta(minutes=20))
    kw_longer = dict(
        case_id=CASE, origins=ORIGINS, now=now, authoritative=projection_version(b_longer)
    )
    (new_longer,) = plan_work(b_longer, **kw_longer)
    assert new_longer.run_at == HOLD["room"] - timedelta(minutes=20)
    assert new_longer.business_key != new.business_key
    assert not is_actionable(new, b_longer, **kw_longer)
    assert is_actionable(new_longer, b_longer, **kw_longer)
    assert reconcile_work(b_longer, [new], **kw_longer) == ([new_longer], [new])


def test_lead_adjustment_before_new_risk_cancels_old_then_creates_new_at_risk():
    # 在 02:45 將 lead 從 15m 改為 10m（新風險點 02:50 尚未到達）
    t_0245 = HOLD["room"] - LEAD
    (old,) = plan(t_0245)
    b_early = aggregate_itinerary(
        rows(), quote=BASE, now=t_0245, lead=timedelta(minutes=10)
    )
    kw_early = dict(
        case_id=CASE, origins=ORIGINS, now=t_0245, authoritative=projection_version(b_early)
    )

    assert plan_work(b_early, **kw_early) == []
    assert next_wakeup(b_early, now=t_0245) == HOLD["room"] - timedelta(minutes=10)
    assert not is_actionable(old, b_early, **kw_early)
    assert reconcile_work(b_early, [old], **kw_early) == ([], [old])

    # 到新風險點 02:50 與窗內 02:55 時可無衝突建立新跟催
    for t_due in (
        HOLD["room"] - timedelta(minutes=10),
        HOLD["room"] - timedelta(minutes=5),
    ):
        b_due = aggregate_itinerary(
            rows(), quote=BASE, now=t_due, lead=timedelta(minutes=10)
        )
        kw_due = dict(
            case_id=CASE, origins=ORIGINS, now=t_due, authoritative=projection_version(b_due)
        )
        create, stale = reconcile_work(b_due, [], **kw_due)
        assert len(create) == 1 and stale == []
        new = create[0]
        assert new.kind == "FOLLOWUP" and new.run_at == HOLD["room"] - timedelta(minutes=10)
        assert new.business_key != old.business_key
        assert is_actionable(new, b_due, **kw_due)


def test_stale_lead_wakeup_replay_cannot_regress_schedule():
    # 權威已改為 lead=10m (02:50)；舊喚醒仍帶 lead=15m (02:45)
    (old_15m,) = plan(HOLD["room"] - LEAD)
    t_0250 = HOLD["room"] - timedelta(minutes=10)
    b_auth_10m = aggregate_itinerary(
        rows(), quote=BASE, now=t_0250, lead=timedelta(minutes=10)
    )
    auth_10m = projection_version(b_auth_10m)
    (new_10m,) = plan_work(
        b_auth_10m, case_id=CASE, origins=ORIGINS, now=t_0250, authoritative=auth_10m
    )

    # 1) 新風險前 (02:46)：舊喚醒不得建立過時 02:45 FOLLOWUP，old_15m 不可執行
    t_0246 = HOLD["room"] - timedelta(minutes=14)
    st_stale_0246 = aggregate_itinerary(rows(), quote=BASE, now=t_0246, lead=LEAD)
    assert (
        plan_work(
            st_stale_0246, case_id=CASE, origins=ORIGINS, now=t_0246, authoritative=auth_10m
        )
        == []
    )
    assert (
        reconcile_work(
            st_stale_0246, [], case_id=CASE, origins=ORIGINS, now=t_0246, authoritative=auth_10m
        )
        == ([], [])
    )
    assert not is_actionable(
        old_15m, st_stale_0246, case_id=CASE, origins=ORIGINS, now=t_0246, authoritative=auth_10m
    )

    # 2) 窗內 (02:55)：舊喚醒不得撤銷已存在的新版 new_10m；若殘留混合僅清 old_15m
    t_0255 = HOLD["room"] - timedelta(minutes=5)
    st_stale_0255 = aggregate_itinerary(rows(), quote=BASE, now=t_0255, lead=LEAD)
    assert (
        reconcile_work(
            st_stale_0255,
            [new_10m],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0255,
            authoritative=auth_10m,
        )
        == ([], [])
    )
    assert (
        reconcile_work(
            st_stale_0255,
            [old_15m, new_10m],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0255,
            authoritative=auth_10m,
        )
        == ([], [old_15m])
    )

    # 極早時鐘 (02:40) + 過時 lead=15m 重播：仍不可誤保留 old_15m，必須保留 new_10m
    t_0240 = HOLD["room"] - timedelta(minutes=20)
    st_stale_0240 = aggregate_itinerary(rows(), quote=BASE, now=t_0240, lead=LEAD)
    assert (
        reconcile_work(
            st_stale_0240,
            [old_15m, new_10m],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0240,
            authoritative=auth_10m,
        )
        == ([], [old_15m])
    )

    # 3) 反向延長：權威為 lead=20m (02:40)，舊喚醒帶 lead=10m (02:50)
    b_auth_20m = aggregate_itinerary(
        rows(), quote=BASE, now=t_0240, lead=timedelta(minutes=20)
    )
    auth_20m = projection_version(b_auth_20m)
    (new_20m,) = plan_work(
        b_auth_20m, case_id=CASE, origins=ORIGINS, now=t_0240, authoritative=auth_20m
    )
    for t_replay in (HOLD["room"] - timedelta(minutes=15), t_0255):
        st_stale_10m = aggregate_itinerary(
            rows(), quote=BASE, now=t_replay, lead=timedelta(minutes=10)
        )
        assert (
            reconcile_work(
                st_stale_10m,
                [new_20m],
                case_id=CASE,
                origins=ORIGINS,
                now=t_replay,
                authoritative=auth_20m,
            )
            == ([], [])
        )
        assert (
            reconcile_work(
                st_stale_10m,
                [new_10m, new_20m],
                case_id=CASE,
                origins=ORIGINS,
                now=t_replay,
                authoritative=auth_20m,
            )
            == ([], [new_10m])
        )

    # 4) 權威同版已非 HELD（segment_risk_at={"room": None}）：舊喚醒不建立亦清掉殘留 FOLLOWUP
    auth_confirmed_same_rev = ProjectionVersion(
        scope=SCOPE,
        segment_revisions=auth_10m.segment_revisions,
        segment_risk_at={**dict(auth_10m.segment_risk_at or {}), "room": None},
    )
    assert (
        plan_work(
            st_stale_0255,
            case_id=CASE,
            origins=ORIGINS,
            now=t_0255,
            authoritative=auth_confirmed_same_rev,
        )
        == []
    )
    assert not is_actionable(
        old_15m,
        st_stale_0255,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0255,
        authoritative=auth_confirmed_same_rev,
    )
    assert (
        reconcile_work(
            st_stale_0255,
            [old_15m],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0255,
            authoritative=auth_confirmed_same_rev,
        )
        == ([], [old_15m])
    )


def test_lead_adjustments_keep_expiry_check_unique():
    leads = [
        timedelta(minutes=15),
        timedelta(minutes=10),
        timedelta(minutes=20),
        timedelta(minutes=1),
    ]
    checks = []
    for instant in (HOLD["room"], HOLD["room"] + timedelta(minutes=5)):
        for ld in leads:
            st = aggregate_itinerary(rows(), quote=BASE, now=instant, lead=ld)
            (chk,) = [
                w
                for w in plan_work(
                    st,
                    case_id=CASE,
                    origins=ORIGINS,
                    now=instant,
                    authoritative=projection_version(st),
                )
                if w.item == "room"
            ]
            assert chk.kind == "CHECK" and chk.run_at == HOLD["room"]
            checks.append(chk)

    assert len({c.business_key for c in checks}) == 1
    assert len({c.task_id for c in checks}) == 1
    assert len({c.request_hash for c in checks}) == 1
    canonical_check = checks[0]

    # 到期時，不同 lead 遺留的多個 FOLLOWUP 皆轉 stale，只建立一筆唯一 CHECK
    followups = []
    for ld in leads:
        t_f = HOLD["room"] - ld
        st_f = aggregate_itinerary(rows(), quote=BASE, now=t_f, lead=ld)
        followups.extend(plan_work(st_f, case_id=CASE, origins=ORIGINS, now=t_f))
    assert len({f.business_key for f in followups}) == len(leads)

    st_due = aggregate_itinerary(
        rows(), quote=BASE, now=HOLD["room"], lead=timedelta(minutes=10)
    )
    create, stale = reconcile_work(
        st_due,
        followups,
        case_id=CASE,
        origins=ORIGINS,
        now=HOLD["room"],
        authoritative=projection_version(st_due),
    )
    assert create == [canonical_check]
    assert {s.business_key for s in stale} == {f.business_key for f in followups}

    # 到期後收到舊 lead 喚醒（到期與未到期時鐘）皆保 CHECK 且不補建 FOLLOWUP
    for replay_now in (HOLD["room"], HOLD["room"] - timedelta(minutes=5)):
        st_replay = aggregate_itinerary(rows(), quote=BASE, now=replay_now, lead=LEAD)
        assert (
            reconcile_work(
                st_replay,
                [canonical_check],
                case_id=CASE,
                origins=ORIGINS,
                now=replay_now,
                authoritative=projection_version(st_due),
            )
            == ([], [])
        )


def test_reconcile_rejects_same_key_different_hash_conflict():
    now = HOLD["room"] - LEAD
    (w,) = plan(now)
    mismatched = replace(w, contact_sent=True)
    assert mismatched.business_key == w.business_key
    assert mismatched.request_hash != w.request_hash
    with pytest.raises(ValueError, match="同鍵異內容衝突"):
        reconcile_work(state(now), [mismatched], case_id=CASE, origins=ORIGINS, now=now)


def test_work_spec_validates_run_at_invariants():
    now = HOLD["room"] - LEAD
    (f,) = plan(now)
    with pytest.raises(ValueError):
        WorkSpec(
            "FOLLOWUP",
            f.tenant_id,
            f.case_id,
            f.work_id,
            f.quote_id,
            f.item,
            f.origin_operation,
            f.observation_revision,
            f.hold_until,
            f.hold_until,
        )
    with pytest.raises(ValueError):
        WorkSpec(
            "CHECK",
            f.tenant_id,
            f.case_id,
            f.work_id,
            f.quote_id,
            f.item,
            f.origin_operation,
            f.observation_revision,
            f.hold_until,
            f.hold_until - timedelta(minutes=1),
        )


def test_room_lead_shortened_from_15m_to_5m_single_followup_no_stale_cancel_and_unique_check():
    t_0245 = HOLD["room"] - timedelta(minutes=15)
    t_0250 = HOLD["room"] - timedelta(minutes=10)
    t_0255 = HOLD["room"] - timedelta(minutes=5)
    t_0257 = HOLD["room"] - timedelta(minutes=3)

    (old_15m,) = plan(t_0245)
    assert old_15m.kind == "FOLLOWUP" and old_15m.run_at == t_0245

    # 1) 提前量由 15 分鐘改為 5 分鐘：新風險點 (02:55) 之前取消舊跟催且尚無新工作
    st_5m_early = aggregate_itinerary(
        rows(), quote=BASE, now=t_0250, lead=timedelta(minutes=5)
    )
    auth_5m = projection_version(st_5m_early)
    kw_early = dict(case_id=CASE, origins=ORIGINS, now=t_0250, authoritative=auth_5m)
    assert plan_work(st_5m_early, **kw_early) == []
    assert next_wakeup(st_5m_early, now=t_0250) == t_0255
    assert not is_actionable(old_15m, st_5m_early, **kw_early)
    assert reconcile_work(st_5m_early, [old_15m], **kw_early) == ([], [old_15m])

    # 2) 新風險點 (02:55) 與窗內 (02:57)：僅一筆有效新版跟催
    new_5m = None
    for t_win in (t_0255, t_0257):
        st_5m = aggregate_itinerary(
            rows(), quote=BASE, now=t_win, lead=timedelta(minutes=5)
        )
        kw_win = dict(
            case_id=CASE, origins=ORIGINS, now=t_win, authoritative=projection_version(st_5m)
        )
        create, stale = reconcile_work(st_5m, [old_15m], **kw_win)
        assert len(create) == 1 and stale == [old_15m]
        new_5m = create[0]
        assert new_5m.kind == "FOLLOWUP" and new_5m.run_at == t_0255
        assert new_5m.business_key != old_15m.business_key
        assert new_5m.task_id != old_15m.task_id
        assert is_actionable(new_5m, st_5m, **kw_win)
        assert not is_actionable(old_15m, st_5m, **kw_win)

    assert new_5m is not None

    # 3) 舊喚醒 (lead=15m) 重播：不補建 old_15m、不撤銷新版 new_5m
    for t_replay in (t_0250, t_0257):
        st_replay = aggregate_itinerary(
            rows(), quote=BASE, now=t_replay, lead=timedelta(minutes=15)
        )
        assert (
            plan_work(
                st_replay,
                case_id=CASE,
                origins=ORIGINS,
                now=t_replay,
                authoritative=auth_5m,
            )
            == []
        )
        assert (
            reconcile_work(
                st_replay,
                [new_5m],
                case_id=CASE,
                origins=ORIGINS,
                now=t_replay,
                authoritative=auth_5m,
            )
            == ([], [])
        )
        assert (
            reconcile_work(
                st_replay,
                [old_15m, new_5m],
                case_id=CASE,
                origins=ORIGINS,
                now=t_replay,
                authoritative=auth_5m,
            )
            == ([], [old_15m])
        )

    # 4) 到期 (03:00)：兩種提前量產生同一筆唯一原操作 CHECK，舊跟催皆失效
    st_due_5m = aggregate_itinerary(
        rows(), quote=BASE, now=HOLD["room"], lead=timedelta(minutes=5)
    )
    st_due_15m = aggregate_itinerary(
        rows(), quote=BASE, now=HOLD["room"], lead=timedelta(minutes=15)
    )
    (chk_5m,) = plan_work(
        st_due_5m,
        case_id=CASE,
        origins=ORIGINS,
        now=HOLD["room"],
        authoritative=projection_version(st_due_5m),
    )
    (chk_15m,) = plan_work(
        st_due_15m,
        case_id=CASE,
        origins=ORIGINS,
        now=HOLD["room"],
        authoritative=projection_version(st_due_15m),
    )
    assert chk_5m.kind == "CHECK" and chk_5m.origin_operation == "op-room"
    assert chk_5m.run_at == HOLD["room"] and chk_5m.snapshot["supply_confirmed"] is False
    assert chk_5m.business_key == chk_15m.business_key
    assert chk_5m.task_id == chk_15m.task_id
    assert chk_5m.request_hash == chk_15m.request_hash

    create_due, stale_due = reconcile_work(
        st_due_5m,
        [old_15m, new_5m],
        case_id=CASE,
        origins=ORIGINS,
        now=HOLD["room"],
        authoritative=projection_version(st_due_5m),
    )
    assert create_due == [chk_5m]
    assert {s.business_key for s in stale_due} == {old_15m.business_key, new_5m.business_key}


# --- Finding 5a：同版延期 hold_until 獨立比對（887e3280 退修 ①） ---


def test_same_rev_deadline_extension_blocks_old_check_and_preserves_new_followup():
    lead15 = timedelta(minutes=15)
    t_0300 = T0 + timedelta(minutes=60)
    t_0310 = T0 + timedelta(minutes=70)
    t_0330 = T0 + timedelta(minutes=90)
    holds_0300 = {**HOLD, "room": t_0300}
    holds_0310 = {**HOLD, "room": t_0310}
    holds_0330 = {**HOLD, "room": t_0330}

    st_old_0300 = aggregate_itinerary(
        rows(revision=1, holds=holds_0300), quote=BASE, now=t_0300, lead=lead15
    )
    (old_check,) = plan_work(
        st_old_0300,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0300,
        authoritative=projection_version(st_old_0300),
    )
    assert old_check.kind == "CHECK" and old_check.hold_until == t_0300

    # 1) 同版延期 03:00 -> 03:10，now=03:00 最新僅有 FOLLOWUP
    st_new_0310 = aggregate_itinerary(
        rows(revision=1, holds=holds_0310), quote=BASE, now=t_0300, lead=lead15
    )
    auth_0310 = projection_version(st_new_0310)
    (new_followup,) = plan_work(
        st_new_0310, case_id=CASE, origins=ORIGINS, now=t_0300, authoritative=auth_0310
    )
    assert new_followup.kind == "FOLLOWUP" and new_followup.hold_until == t_0310

    assert (
        plan_work(
            st_old_0300,
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0310,
        )
        == []
    )
    assert (
        reconcile_work(
            st_old_0300,
            [new_followup],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0310,
        )
        == ([], [])
    )
    assert (
        reconcile_work(
            st_old_0300,
            [old_check, new_followup],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0310,
        )
        == ([], [old_check])
    )
    assert not is_actionable(
        old_check,
        st_old_0300,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0300,
        authoritative=auth_0310,
    )
    assert is_actionable(
        new_followup,
        st_new_0310,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0300,
        authoritative=auth_0310,
    )

    # 2) 同版延期 03:00 -> 03:30，now=03:00 最新 plan=[] 亦不得補建舊 CHECK
    st_new_0330 = aggregate_itinerary(
        rows(revision=1, holds=holds_0330), quote=BASE, now=t_0300, lead=lead15
    )
    auth_0330 = projection_version(st_new_0330)
    assert (
        plan_work(
            st_new_0330, case_id=CASE, origins=ORIGINS, now=t_0300, authoritative=auth_0330
        )
        == []
    )
    assert (
        plan_work(
            st_old_0300, case_id=CASE, origins=ORIGINS, now=t_0300, authoritative=auth_0330
        )
        == []
    )
    assert (
        reconcile_work(
            st_old_0300, [], case_id=CASE, origins=ORIGINS, now=t_0300, authoritative=auth_0330
        )
        == ([], [])
    )
    assert (
        reconcile_work(
            st_old_0300,
            [old_check],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0330,
        )
        == ([], [old_check])
    )
    assert not is_actionable(
        old_check,
        st_old_0300,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0300,
        authoritative=auth_0330,
    )

    # 3) 同時延期並拉長 lead 使 risk_at 相同 (02:45) 但 hold_until 不同 (03:00 vs 03:10)
    st_same_risk_new_hold = aggregate_itinerary(
        rows(revision=1, holds=holds_0310),
        quote=BASE,
        now=t_0300,
        lead=timedelta(minutes=25),
    )
    auth_same_risk = projection_version(st_same_risk_new_hold)
    (new_same_risk_fu,) = plan_work(
        st_same_risk_new_hold,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0300,
        authoritative=auth_same_risk,
    )
    assert new_same_risk_fu.run_at == T0 + timedelta(minutes=45)
    assert new_same_risk_fu.hold_until == t_0310
    (old_0300_fu,) = plan_work(
        aggregate_itinerary(
            rows(revision=1, holds=holds_0300),
            quote=BASE,
            now=T0 + timedelta(minutes=50),
            lead=lead15,
        ),
        case_id=CASE,
        origins=ORIGINS,
        now=T0 + timedelta(minutes=50),
    )
    assert old_0300_fu.run_at == new_same_risk_fu.run_at
    assert not is_actionable(
        old_0300_fu,
        st_old_0300,
        case_id=CASE,
        origins=ORIGINS,
        now=T0 + timedelta(minutes=50),
        authoritative=auth_same_risk,
    )
    assert (
        reconcile_work(
            st_old_0300,
            [old_0300_fu, old_check, new_same_risk_fu],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_same_risk,
        )
        == ([], [old_0300_fu, old_check])
    )

    # 4) 同版提前 03:10 -> 03:00，now=03:00 重播舊 03:10 投影仍保留最新 CHECK(03:00)
    auth_0300 = projection_version(st_old_0300)
    assert (
        reconcile_work(
            st_new_0310,
            [old_check],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0300,
        )
        == ([], [])
    )
    assert (
        reconcile_work(
            st_new_0310,
            [new_followup, old_check],
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0300,
        )
        == ([], [new_followup])
    )

    # 5) 僅改 lead（15m -> 5m，hold_until=03:00 不變）：到期仍唯一 CHECK 且可執行
    st_due_5m = aggregate_itinerary(
        rows(revision=1, holds=holds_0300),
        quote=BASE,
        now=t_0300,
        lead=timedelta(minutes=5),
    )
    auth_due_5m = projection_version(st_due_5m)
    assert plan_work(
        st_old_0300,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0300,
        authoritative=auth_due_5m,
    ) == [old_check]
    assert is_actionable(
        old_check,
        st_old_0300,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0300,
        authoritative=auth_due_5m,
    )


def test_projection_version_validates_segment_hold_until():
    naive = datetime(2026, 12, 16, 3, 0)
    with pytest.raises(ValueError, match="時區"):
        ProjectionVersion(
            scope=SCOPE,
            segment_revisions={"room": 1},
            segment_hold_until={"room": naive},
        )
    with pytest.raises(ValueError, match="缺少權威版本"):
        ProjectionVersion(
            scope=SCOPE,
            segment_revisions={"room": 1},
            segment_hold_until={"tour": HOLD["tour"]},
        )
    with pytest.raises(ValueError, match="無權威期限"):
        ProjectionVersion(
            scope=SCOPE,
            segment_revisions={"room": 1},
            segment_risk_at={"room": HOLD["room"] - LEAD},
            segment_hold_until={"room": None},
        )
    with pytest.raises(ValueError, match="必須早於期限"):
        ProjectionVersion(
            scope=SCOPE,
            segment_revisions={"room": 1},
            segment_risk_at={"room": HOLD["room"]},
            segment_hold_until={"room": HOLD["room"]},
        )


# --- Finding 5b：15m -> 5m -> 15m 改回原值重啟未派送 CANCELLED 列（887e3280 退修 ②） ---


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeExecutionRepoConn:
    """模擬正式 execution_repository SQL 邊界：保留 _COLUMNS 與 _LEASE_COLUMNS 差異。"""

    def __init__(self, row: dict, *, attempt_count: int = 0):
        self.row = dict(row)
        self.attempt_count = attempt_count
        self.queries: list[str] = []
        self.updates: int = 0

    def transaction(self):
        return _DummyTx()

    def _base_tuple(self):
        r = self.row
        return (
            r["tenant_id"],
            r["id"],
            r["work_id"],
            r["kind"],
            r["parent_task_id"],
            r["operation"],
            r["business_key"],
            r["request_hash"],
            r["request_snapshot"],
            r["status"],
            r["revision"],
            r["owner_revision"],
            r["postcondition_version"],
            r["postcondition"],
            r["authorization_use_id"],
            r["manifest_item_id"],
            r["deadline"],
            r["next_run_at"],
            r["created_at"],
            r["updated_at"],
        )

    def _lease_tuple(self):
        r = self.row
        return self._base_tuple() + (
            r["lease_holder"],
            r["lease_fence_token"],
            r["lease_until"],
        )

    def execute(self, sql, params=None):
        norm = " ".join(sql.split())
        self.queries.append(norm)
        if "FROM execution_task" in norm and "FOR UPDATE" in norm:
            tenant_id, op, bkey = params
            if (tenant_id, op, bkey) == (
                self.row["tenant_id"],
                self.row["operation"],
                self.row["business_key"],
            ):
                return _FakeResult(self._base_tuple())
            return _FakeResult(None)
        if "FROM execution_task" in norm and "lease_fence_token" in norm:
            return _FakeResult(self._lease_tuple())
        if "FROM execution_attempt" in norm:
            return _FakeResult((self.attempt_count + 1,))
        if norm.startswith("UPDATE execution_task"):
            new_status, next_run_at, deadline, tenant_id, task_id, expected_rev, fence1, fence2 = params
            if (
                tenant_id != self.row["tenant_id"]
                or task_id != self.row["id"]
                or expected_rev != self.row["revision"]
                or (fence1 is not None and fence1 != self.row["lease_fence_token"])
            ):
                return _FakeResult(None)
            self.row["status"] = new_status
            self.row["revision"] += 1
            self.row["next_run_at"] = next_run_at
            if deadline is not None:
                self.row["deadline"] = deadline
            self.updates += 1
            return _FakeResult(self._base_tuple())
        raise AssertionError(f"未預期的 SQL：{norm}")


def _task_row_from_spec(spec: WorkSpec, *, status: str, revision: int, **extra):
    base = {
        "tenant_id": spec.tenant_id,
        "id": spec.task_id,
        "work_id": spec.work_id,
        "kind": "ACTION",
        "parent_task_id": None,
        "operation": spec.operation,
        "business_key": spec.business_key,
        "request_hash": spec.request_hash,
        "request_snapshot": spec.snapshot,
        "status": status,
        "revision": revision,
        "owner_revision": 0,
        "postcondition_version": "hold-followup-v1",
        "postcondition": {"requires": "contact_logged"},
        "authorization_use_id": None,
        "manifest_item_id": None,
        "deadline": spec.hold_until.isoformat(),
        "next_run_at": None,
        "created_at": T0.isoformat(),
        "updated_at": T0.isoformat(),
        "lease_holder": None,
        "lease_fence_token": None,
        "lease_until": None,
    }
    base.update(extra)
    return base


def test_lead_revert_15m_to_5m_to_15m_reactivates_cancelled_task_via_execution_repository():
    t_0245 = T0 + timedelta(minutes=45)
    t_0250 = T0 + timedelta(minutes=50)
    t_0252 = T0 + timedelta(minutes=52)
    lead15 = timedelta(minutes=15)
    lead5 = timedelta(minutes=5)

    st_0245 = aggregate_itinerary(rows(), quote=BASE, now=t_0245, lead=lead15)
    (old_15m,) = plan_work(
        st_0245,
        case_id=CASE,
        origins=ORIGINS,
        now=t_0245,
        authoritative=projection_version(st_0245),
    )

    st_0250 = aggregate_itinerary(rows(), quote=BASE, now=t_0250, lead=lead5)
    create_50, stale_50 = reconcile_work(
        st_0250,
        [old_15m],
        case_id=CASE,
        origins=ORIGINS,
        now=t_0250,
        authoritative=projection_version(st_0250),
    )
    assert create_50 == [] and stale_50 == [old_15m]

    st_0252 = aggregate_itinerary(rows(), quote=BASE, now=t_0252, lead=lead15)
    auth_0252 = projection_version(st_0252)
    create_52, stale_52 = reconcile_work(
        st_0252, [], case_id=CASE, origins=ORIGINS, now=t_0252, authoritative=auth_0252
    )
    assert stale_52 == [] and len(create_52) == 1
    assert create_52[0].business_key == old_15m.business_key
    assert create_52[0].request_hash == old_15m.request_hash
    assert is_actionable(
        create_52[0], st_0252, case_id=CASE, origins=ORIGINS, now=t_0252, authoritative=auth_0252
    )

    # 1) 透過正式 execution_repository 將未派送 CANCELLED(rev=2) 轉回 NEW(rev=3)
    conn = _FakeExecutionRepoConn(
        _task_row_from_spec(old_15m, status="CANCELLED", revision=2), attempt_count=0
    )
    (reactivated,) = persist_work(conn, create_52)
    assert reactivated["id"] == old_15m.task_id
    assert reactivated["status"] == "NEW"
    assert reactivated["revision"] == 3
    assert conn.updates == 1

    # 2) 重播維持 NEW 且不重複 UPDATE
    (replayed,) = persist_work(conn, create_52)
    assert replayed["status"] == "NEW" and replayed["revision"] == 3
    assert conn.updates == 1

    # 3) 在途（WAITING/EXECUTING）與其他終態（DONE/FAILED）皆不改寫
    for status in ("WAITING", "EXECUTING", "DONE", "FAILED"):
        c_keep = _FakeExecutionRepoConn(
            _task_row_from_spec(old_15m, status=status, revision=4)
        )
        (kept,) = persist_work(c_keep, create_52)
        assert kept["status"] == status and kept["revision"] == 4
        assert c_keep.updates == 0

    # 4) 曾經取得租約、已有 attempt 或 hash 不符的 CANCELLED 列皆必須拒絕
    leased_conn = _FakeExecutionRepoConn(
        _task_row_from_spec(
            old_15m,
            status="CANCELLED",
            revision=3,
            lease_holder="worker-1",
            lease_fence_token=1,
            lease_until=t_0252.isoformat(),
        )
    )
    with pytest.raises(IdempotencyConflict):
        persist_work(leased_conn, create_52)
    assert leased_conn.updates == 0

    attempted_conn = _FakeExecutionRepoConn(
        _task_row_from_spec(old_15m, status="CANCELLED", revision=3), attempt_count=1
    )
    with pytest.raises(IdempotencyConflict):
        persist_work(attempted_conn, create_52)
    assert attempted_conn.updates == 0

    mismatched_conn = _FakeExecutionRepoConn(
        _task_row_from_spec(
            old_15m, status="CANCELLED", revision=2, request_hash="0" * 64
        )
    )
    with pytest.raises(IdempotencyConflict):
        persist_work(mismatched_conn, create_52)
    assert mismatched_conn.updates == 0


def test_persist_work_reactivation_handles_concurrent_version_conflict():
    (w,) = plan(HOLD["room"] - LEAD)
    cancelled_row = _task_row_from_spec(w, status="CANCELLED", revision=2)
    reactivated_row = _task_row_from_spec(w, status="NEW", revision=3)

    class _RaceRepo:
        def __init__(self, final_row):
            self.final_row = final_row

        def create_execution_task(self, *args, **kwargs):
            return cancelled_row

        def get_execution_task(self, *args, **kwargs):
            return cancelled_row

        def next_attempt_no(self, *args, **kwargs):
            return 1

        def update_task_status(self, *args, **kwargs):
            raise VersionConflict("concurrent reactivation")

        def get_execution_task_by_business_key(self, *args, **kwargs):
            return self.final_row

    assert persist_work(_DummyConn(), [w], repo=_RaceRepo(reactivated_row)) == [
        reactivated_row
    ]

    with pytest.raises(VersionConflict):
        persist_work(_DummyConn(), [w], repo=_RaceRepo(cancelled_row))
