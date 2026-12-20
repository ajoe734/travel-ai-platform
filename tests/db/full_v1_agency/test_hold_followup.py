"""FV1-AGENCY-DEV-2 的資料庫邊界：跟催／查核工作以既有 execution_task 去重並可回查原操作。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
import time

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from db.repository import db, execution_repository as tasks
from db.repository.errors import IdempotencyConflict
from services.agency.hold_followup import (
    HOLD_OPERATIONS,
    cancel_stale,
    is_actionable,
    persist_work,
    plan_work,
    projection_version,
    reconcile_work,
    spec_from_task,
)
from services.agency.itinerary_state import Line, Observation, Quote, Scope, aggregate_itinerary
from tests.full_v1.agency.test_itinerary_state import BASE, LEAD, ROWS

T0 = datetime(2026, 12, 16, 2, tzinfo=timezone.utc)
ROOM_DEADLINE = T0 + timedelta(minutes=60)
CASE = "case-db-1"
ORIGINS = {i: f"op-{i}" for i in ("room", "ride", "tour", "pass")}


def _fixture(tenant, work, deadline=ROOM_DEADLINE, revision=1, quote_id="q1"):
    scope = Scope(tenant, work, quote_id)
    quote = replace(BASE, scope=scope)
    rows = [
        replace(
            r,
            scope=scope,
            **(
                {"status": "HELD", "hold_until": deadline, "revision": revision}
                if r.item == "room"
                else {}
            ),
        )
        for r in ROWS
    ]
    return quote, rows


def _plan(tenant, work, now, lead=LEAD, **kw):
    quote, rows = _fixture(tenant, work, **kw)
    state = aggregate_itinerary(rows, quote=quote, now=now, lead=lead)
    return state, plan_work(state, case_id=CASE, origins=ORIGINS, now=now)


def _active_hold_specs(conn, tenant_id, work_id):
    return [
        spec_from_task(r)
        for r in tasks.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
        if r["operation"] in HOLD_OPERATIONS
        and r["status"] not in {"CANCELLED", "DONE", "FAILED"}
    ]


def test_replay_creates_one_task_and_traces_origin(conn, tenant_a, case_factory, work_factory):
    work = work_factory(tenant_a, case_factory(tenant_a))
    now = ROOM_DEADLINE - LEAD
    _, specs = _plan(tenant_a, work, now)
    with db.tenant_transaction(conn, tenant_a):
        first = persist_work(conn, specs)
        again = persist_work(conn, specs)
        listed = tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)
    assert [r["id"] for r in first] == [r["id"] for r in again]
    assert len(listed) == 1
    row = listed[0]
    assert row["operation"] == "agency.hold_followup"
    assert row["request_snapshot"]["origin_operation"] == "op-room"
    assert spec_from_task(row).business_key == specs[0].business_key


def test_concurrent_wakeups_create_once(conn, app_database_url, tenant_a, case_factory, work_factory):
    work = work_factory(tenant_a, case_factory(tenant_a))
    _, specs = _plan(tenant_a, work, ROOM_DEADLINE + timedelta(minutes=1))
    assert specs[0].kind == "CHECK"
    barrier = Barrier(4, timeout=10)
    dsn = make_conninfo(app_database_url, connect_timeout=5)

    def wake(_):
        with db.connect(dsn) as worker, db.tenant_transaction(worker, tenant_a):
            barrier.wait()
            return [r["id"] for r in persist_work(worker, specs)]

    with ThreadPoolExecutor(4) as pool:
        ids = list(pool.map(wake, range(4)))
    assert len({tuple(i) for i in ids}) == 1
    with db.tenant_transaction(conn, tenant_a):
        assert len(tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)) == 1


def test_reschedule_cancels_unclaimed_old_task_and_spares_in_flight(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    now = ROOM_DEADLINE - LEAD
    _, (old,) = _plan(tenant_a, work, now)
    with db.tenant_transaction(conn, tenant_a):
        persist_work(conn, [old])
    quote, rows = _fixture(tenant_a, work, deadline=ROOM_DEADLINE + timedelta(hours=3), revision=2)
    state = aggregate_itinerary(rows, quote=quote, now=now, lead=LEAD)
    with db.tenant_transaction(conn, tenant_a):
        existing = _active_hold_specs(conn, tenant_a, work)
        create, stale = reconcile_work(state, existing, case_id=CASE, origins=ORIGINS, now=now)
        assert create == [] and stale == [old]
        result = cancel_stale(conn, stale)
        row = tasks.get_execution_task_by_business_key(
            conn, tenant_id=tenant_a, operation=old.operation, business_key=old.business_key
        )
    assert result["cancelled"] == [old.business_key] and row["status"] == "CANCELLED"

    # 已進入執行的舊工作不改寫
    _, (check,) = _plan(tenant_a, work, ROOM_DEADLINE + timedelta(minutes=1))
    with db.tenant_transaction(conn, tenant_a):
        (created,) = persist_work(conn, [check])
        tasks.update_task_status(
            conn,
            tenant_id=tenant_a,
            task_id=created["id"],
            expected_revision=created["revision"],
            new_status="WAITING",
        )
        result = cancel_stale(conn, [check])
        row = tasks.get_execution_task(conn, tenant_id=tenant_a, task_id=created["id"])
    assert result["left_in_flight"] == [check.business_key] and row["status"] == "WAITING"


def test_tenant_isolation(conn, tenant_a, tenant_b, case_factory, work_factory):
    work_a = work_factory(tenant_a, case_factory(tenant_a))
    work_b = work_factory(tenant_b, case_factory(tenant_b))
    now = ROOM_DEADLINE - LEAD
    _, sa = _plan(tenant_a, work_a, now)
    _, sb = _plan(tenant_b, work_b, now)
    with db.tenant_transaction(conn, tenant_a):
        persist_work(conn, sa)
    with db.tenant_transaction(conn, tenant_b):
        persist_work(conn, sb)
        assert [
            r["tenant_id"]
            for r in tasks.list_tasks_for_work(conn, tenant_id=tenant_b, work_id=work_b)
        ] == [tenant_b]
        assert tasks.list_tasks_for_work(conn, tenant_id=tenant_b, work_id=work_a) == []


def _observer_repo(entered: Event, unique_hits: list[bool]):
    """觀測正式 create_execution_task 是否觸發 UniqueViolation，不替代任何 SQL 或契約。"""

    class _Proxy:
        def __getattr__(self, name):
            return getattr(tasks, name)

        def create_execution_task(self, *args, **kwargs):
            entered.set()
            try:
                return tasks.create_execution_task(*args, **kwargs)
            except psycopg.errors.UniqueViolation:
                unique_hits.append(True)
                raise

    return _Proxy()


def _run_pg_unique_violation_race(
    app_database_url: str,
    tenant_id: str,
    winner_spec,
    loser_spec,
):
    dsn = make_conninfo(app_database_url, connect_timeout=5)
    loser_entered = Event()
    unique_hits: list[bool] = []

    def loser_tx(c2):
        with db.tenant_transaction(c2, tenant_id):
            c2.execute("SET LOCAL statement_timeout = '15s'")
            return persist_work(
                c2, [loser_spec], repo=_observer_repo(loser_entered, unique_hits)
            )[0]

    with db.connect(dsn) as c1, db.connect(dsn) as c2, ThreadPoolExecutor(max_workers=1) as pool:
        loser_pid = c2.info.backend_pid
        assert loser_pid != c1.info.backend_pid
        with db.tenant_transaction(c1, tenant_id):
            (winner_row,) = persist_work(c1, [winner_spec])
            pending = pool.submit(loser_tx, c2)
            deadline = time.monotonic() + 8.0
            while not c1.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                (loser_pid,),
            ).fetchone()[0]:
                if pending.done():
                    pytest.fail(f"loser request finished before blocking: {pending.result()}")
                assert time.monotonic() < deadline, "loser request did not wait for winner"
                time.sleep(0.01)

    assert loser_entered.is_set()
    return winner_row, pending, unique_hits


def test_pg_unique_violation_race_same_key_same_hash_returns_winner(
    conn, app_database_url, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    now = ROOM_DEADLINE - LEAD
    _, (spec,) = _plan(tenant_a, work, now)

    r1, f2, unique_hits = _run_pg_unique_violation_race(
        app_database_url, tenant_a, spec, spec
    )
    r2 = f2.result()

    assert unique_hits == [True]
    assert r1["id"] == r2["id"]
    assert r1["request_hash"] == r2["request_hash"] == spec.request_hash
    with db.tenant_transaction(conn, tenant_a):
        assert len(tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)) == 1


def test_pg_unique_violation_race_same_key_different_hash_rejected(
    conn, app_database_url, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    now = ROOM_DEADLINE - LEAD
    _, (spec_a,) = _plan(tenant_a, work, now)
    spec_b = replace(spec_a, contact_sent=True)
    assert spec_a.business_key == spec_b.business_key
    assert spec_a.request_hash != spec_b.request_hash

    winner_row, f2, unique_hits = _run_pg_unique_violation_race(
        app_database_url, tenant_a, spec_a, spec_b
    )
    with pytest.raises(IdempotencyConflict):
        f2.result()
    assert unique_hits == [True]

    with db.tenant_transaction(conn, tenant_a):
        rows = tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)
        assert len(rows) == 1
        assert rows[0]["id"] == winner_row["id"]
        assert rows[0]["request_hash"] == spec_a.request_hash
        with pytest.raises(IdempotencyConflict):
            persist_work(conn, [spec_b])


def test_pg_unique_violation_without_matching_business_key_raises(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    now = ROOM_DEADLINE - LEAD
    _, (spec,) = _plan(tenant_a, work, now)

    with db.tenant_transaction(conn, tenant_a):
        # 佔用相同 (tenant_id, id) 但不同 (operation, business_key)，觸發 PK UniqueViolation
        tasks.create_execution_task(
            conn,
            tenant_id=tenant_a,
            task_id=spec.task_id,
            work_id=work,
            kind="ACTION",
            operation="agency.other_op",
            business_key="agency.other:v1:pk-collision",
            request_hash="a" * 64,
            request_snapshot={"other": True},
            postcondition_version="v1",
            postcondition={"requires": "other"},
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            persist_work(conn, [spec])


def test_pg_delimiter_collision_segments_persist_and_trace_separately(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    scope = Scope(tenant_a, work, "q-delim")
    deadline = ROOM_DEADLINE
    quote = Quote(
        scope,
        1,
        "hash-delim",
        frozenset(
            {
                Line("a", "住宿", "TWD", 100, "t1"),
                Line("a|b", "接送", "TWD", 100, "t2"),
                Line("tour", "體驗", "TWD", 100, "t3"),
                Line("pass", "票券", "TWD", 100, "t4"),
            }
        ),
    )
    obs = [
        Observation(scope, "a", 1, "HELD", "ops", deadline, "i", "c", hold_until=deadline, evidence_ref="e1"),
        Observation(scope, "a|b", 1, "HELD", "ops", deadline, "i", "c", hold_until=deadline, evidence_ref="e2"),
        Observation(scope, "tour", 1, "CONFIRMED", "ops", deadline, "i", "c", evidence_ref="e3"),
        Observation(scope, "pass", 1, "CONFIRMED", "ops", deadline, "i", "c", evidence_ref="e4"),
    ]
    origins = {"a": "b|c", "a|b": "c", "tour": "op-tour", "pass": "op-pass"}
    state = aggregate_itinerary(obs, quote=quote, now=deadline, lead=LEAD)
    create, stale = reconcile_work(state, [], case_id=CASE, origins=origins, now=deadline)
    assert len(create) == 2 and stale == []

    with db.tenant_transaction(conn, tenant_a):
        persist_work(conn, create)
        stored = tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)
        assert len(stored) == 2
        restored = [spec_from_task(r) for r in stored]
        assert {(s.item, s.origin_operation) for s in restored} == {("a", "b|c"), ("a|b", "c")}
        for spec in create:
            by_key = tasks.get_execution_task_by_business_key(
                conn, tenant_id=tenant_a, operation=spec.operation, business_key=spec.business_key
            )
            assert by_key is not None and spec_from_task(by_key) == spec


def test_pg_cross_quote_invalidation_and_rev1_replay_preserves_rev2(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    now = ROOM_DEADLINE - LEAD
    st_q1, (spec_q1,) = _plan(tenant_a, work, now, quote_id="q1")
    with db.tenant_transaction(conn, tenant_a):
        persist_work(conn, [spec_q1])

    st_q2, (spec_q2,) = _plan(tenant_a, work, now, quote_id="q2")
    with db.tenant_transaction(conn, tenant_a):
        existing = _active_hold_specs(conn, tenant_a, work)
        create, stale = reconcile_work(
            st_q2, existing, case_id=CASE, origins=ORIGINS, now=now, authoritative=projection_version(st_q2)
        )
        assert create == [spec_q2] and stale == [spec_q1]
        cancel_res = cancel_stale(conn, stale)
        persist_work(conn, create)
        q1_row = tasks.get_execution_task_by_business_key(
            conn, tenant_id=tenant_a, operation=spec_q1.operation, business_key=spec_q1.business_key
        )
    assert cancel_res["cancelled"] == [spec_q1.business_key]
    assert q1_row["status"] == "CANCELLED"

    # 同報價 q2 升至 rev2 並提前 1 分鐘；重播 q2 rev1 或舊報價 q1 皆不得取消 q2 rev2
    st_q2_rev2, (spec_q2_rev2,) = _plan(
        tenant_a, work, now, deadline=ROOM_DEADLINE - timedelta(minutes=1), revision=2, quote_id="q2"
    )
    with db.tenant_transaction(conn, tenant_a):
        active = _active_hold_specs(conn, tenant_a, work)
        c_up, s_up = reconcile_work(st_q2_rev2, active, case_id=CASE, origins=ORIGINS, now=now)
        assert c_up == [spec_q2_rev2] and s_up == [spec_q2]
        cancel_stale(conn, s_up)
        persist_work(conn, c_up)

        active_after = _active_hold_specs(conn, tenant_a, work)
        c_replay, s_replay = reconcile_work(
            st_q2, active_after, case_id=CASE, origins=ORIGINS, now=now
        )
        assert c_replay == [] and s_replay == []

        c_q1_replay, s_q1_replay = reconcile_work(
            st_q1,
            active_after,
            case_id=CASE,
            origins=ORIGINS,
            now=now,
            authoritative=projection_version(st_q2_rev2),
        )
        assert c_q1_replay == [] and s_q1_replay == []

        rev2_row = tasks.get_execution_task_by_business_key(
            conn,
            tenant_id=tenant_a,
            operation=spec_q2_rev2.operation,
            business_key=spec_q2_rev2.business_key,
        )
    assert rev2_row["status"] == "NEW"


def test_pg_lead_adjustment_cancels_old_rebuilds_new_and_keeps_check_unique(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    t_0245 = ROOM_DEADLINE - LEAD
    _, (old_15m,) = _plan(tenant_a, work, t_0245, lead=LEAD)
    with db.tenant_transaction(conn, tenant_a):
        persist_work(conn, [old_15m])

    # 1) 02:45 將 lead 調整為 10m（新風險點 02:50 之前）：取消舊工作且尚無新工作
    st_early_10m, empty_early = _plan(tenant_a, work, t_0245, lead=timedelta(minutes=10))
    assert empty_early == []
    auth_10m = projection_version(st_early_10m)
    with db.tenant_transaction(conn, tenant_a):
        create, stale = reconcile_work(
            st_early_10m,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0245,
            authoritative=auth_10m,
        )
        assert create == [] and stale == [old_15m]
        cancel_res = cancel_stale(conn, stale)
        assert cancel_res["cancelled"] == [old_15m.business_key]
        old_row = tasks.get_execution_task_by_business_key(
            conn, tenant_id=tenant_a, operation=old_15m.operation, business_key=old_15m.business_key
        )
        assert old_row["status"] == "CANCELLED"

        # 2) 02:46 收到過時 lead=15m 喚醒重播，搭配 authoritative 不得重建舊工作
        t_0246 = ROOM_DEADLINE - timedelta(minutes=14)
        st_stale_0246, _ = _plan(tenant_a, work, t_0246, lead=LEAD)
        c_replay, s_replay = reconcile_work(
            st_stale_0246,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0246,
            authoritative=auth_10m,
        )
        assert c_replay == [] and s_replay == []
        assert _active_hold_specs(conn, tenant_a, work) == []

    # 3) 02:50 到新風險點：reconcile_work 產出 new_10m 並可無衝突 persist 與回查
    t_0250 = ROOM_DEADLINE - timedelta(minutes=10)
    st_due_10m, (new_10m,) = _plan(tenant_a, work, t_0250, lead=timedelta(minutes=10))
    assert new_10m.business_key != old_15m.business_key
    with db.tenant_transaction(conn, tenant_a):
        c_due, s_due = reconcile_work(
            st_due_10m,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0250,
            authoritative=projection_version(st_due_10m),
        )
        assert c_due == [new_10m] and s_due == []
        persist_work(conn, c_due)

        old_lookup = tasks.get_execution_task_by_business_key(
            conn, tenant_id=tenant_a, operation=old_15m.operation, business_key=old_15m.business_key
        )
        new_lookup = tasks.get_execution_task_by_business_key(
            conn, tenant_id=tenant_a, operation=new_10m.operation, business_key=new_10m.business_key
        )
        assert old_lookup["status"] == "CANCELLED"
        assert new_lookup["status"] == "NEW"
        assert new_lookup["request_snapshot"]["origin_operation"] == "op-room"

        # 4) 02:55 收到舊喚醒 lead=15m 重播：不撤銷 new_10m 亦不補建 old_15m
        t_0255 = ROOM_DEADLINE - timedelta(minutes=5)
        st_stale_0255, _ = _plan(tenant_a, work, t_0255, lead=LEAD)
        c_0255, s_0255 = reconcile_work(
            st_stale_0255,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0255,
            authoritative=auth_10m,
        )
        assert c_0255 == [] and s_0255 == []

        # 5) new_10m 進入在途 (WAITING)，再於窗內調整 lead=20m：不改寫在途工作，另建 new_20m
        tasks.update_task_status(
            conn,
            tenant_id=tenant_a,
            task_id=new_lookup["id"],
            expected_revision=new_lookup["revision"],
            new_status="WAITING",
        )
        st_20m, (new_20m,) = _plan(tenant_a, work, t_0255, lead=timedelta(minutes=20))
        c_20m, s_20m = reconcile_work(
            st_20m,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0255,
            authoritative=projection_version(st_20m),
        )
        assert c_20m == [new_20m] and s_20m == [new_10m]
        cancel_in_flight = cancel_stale(conn, s_20m)
        assert cancel_in_flight["left_in_flight"] == [new_10m.business_key]
        persist_work(conn, c_20m)
        assert (
            tasks.get_execution_task(conn, tenant_id=tenant_a, task_id=new_lookup["id"])["status"]
            == "WAITING"
        )
        assert (
            tasks.get_execution_task_by_business_key(
                conn, tenant_id=tenant_a, operation=new_20m.operation, business_key=new_20m.business_key
            )["status"]
            == "NEW"
        )

    # 6) 03:00 到期：不同 lead 皆產生同一筆唯一 CHECK，取消未領取的 new_20m，不改寫在途 new_10m
    st_due_chk_10m, (chk_10m,) = _plan(
        tenant_a, work, ROOM_DEADLINE, lead=timedelta(minutes=10)
    )
    _, (chk_15m,) = _plan(tenant_a, work, ROOM_DEADLINE, lead=LEAD)
    assert chk_10m.business_key == chk_15m.business_key
    assert chk_10m.request_hash == chk_15m.request_hash

    with db.tenant_transaction(conn, tenant_a):
        c_chk, s_chk = reconcile_work(
            st_due_chk_10m,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=ROOM_DEADLINE,
            authoritative=projection_version(st_due_chk_10m),
        )
        assert c_chk == [chk_10m]
        assert {s.business_key for s in s_chk} == {new_10m.business_key, new_20m.business_key}
        cancel_chk_res = cancel_stale(conn, s_chk)
        assert cancel_chk_res["cancelled"] == [new_20m.business_key]
        assert cancel_chk_res["left_in_flight"] == [new_10m.business_key]
        persist_work(conn, c_chk)
        # 以另一 lead 重播 CHECK 仍為等冪同一列
        persist_work(conn, [chk_15m])

        all_rows = tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)
        check_rows = [r for r in all_rows if r["operation"] == "agency.hold_expiry_check"]
        assert len(check_rows) == 1
        assert check_rows[0]["business_key"] == chk_10m.business_key
        assert (
            tasks.get_execution_task_by_business_key(
                conn, tenant_id=tenant_a, operation=new_20m.operation, business_key=new_20m.business_key
            )["status"]
            == "CANCELLED"
        )
        assert (
            tasks.get_execution_task(conn, tenant_id=tenant_a, task_id=new_lookup["id"])["status"]
            == "WAITING"
        )


def test_pg_room_lead_15m_to_5m_single_followup_and_origin_check(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    t_0245 = ROOM_DEADLINE - timedelta(minutes=15)
    t_0255 = ROOM_DEADLINE - timedelta(minutes=5)
    t_0257 = ROOM_DEADLINE - timedelta(minutes=3)

    _, (old_15m,) = _plan(tenant_a, work, t_0245, lead=timedelta(minutes=15))
    with db.tenant_transaction(conn, tenant_a):
        persist_work(conn, [old_15m])

    # 1) 02:55 將房段提前量縮短為 5 分鐘：取消 old_15m，只保留唯一有效新版 new_5m
    st_5m, (new_5m,) = _plan(tenant_a, work, t_0255, lead=timedelta(minutes=5))
    auth_5m = projection_version(st_5m)
    assert new_5m.business_key != old_15m.business_key
    with db.tenant_transaction(conn, tenant_a):
        create, stale = reconcile_work(
            st_5m,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0255,
            authoritative=auth_5m,
        )
        assert create == [new_5m] and stale == [old_15m]
        assert cancel_stale(conn, stale)["cancelled"] == [old_15m.business_key]
        persist_work(conn, create)
        assert _active_hold_specs(conn, tenant_a, work) == [new_5m]
        assert (
            tasks.get_execution_task_by_business_key(
                conn,
                tenant_id=tenant_a,
                operation=old_15m.operation,
                business_key=old_15m.business_key,
            )["status"]
            == "CANCELLED"
        )
        assert (
            tasks.get_execution_task_by_business_key(
                conn,
                tenant_id=tenant_a,
                operation=new_5m.operation,
                business_key=new_5m.business_key,
            )["status"]
            == "NEW"
        )

        # 2) 02:57 收到舊 lead=15m 喚醒重播：不撤銷 new_5m，亦不補建 old_15m
        st_replay, _ = _plan(tenant_a, work, t_0257, lead=timedelta(minutes=15))
        c_rep, s_rep = reconcile_work(
            st_replay,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0257,
            authoritative=auth_5m,
        )
        assert c_rep == [] and s_rep == []
        assert (
            tasks.get_execution_task_by_business_key(
                conn,
                tenant_id=tenant_a,
                operation=new_5m.operation,
                business_key=new_5m.business_key,
            )["status"]
            == "NEW"
        )

    # 3) 03:00 到期：取消 new_5m，僅建立一筆原操作查核 CHECK（5m 與 15m 重播等冪）
    st_due_5m, (chk_5m,) = _plan(tenant_a, work, ROOM_DEADLINE, lead=timedelta(minutes=5))
    _, (chk_15m,) = _plan(tenant_a, work, ROOM_DEADLINE, lead=timedelta(minutes=15))
    assert chk_5m.business_key == chk_15m.business_key
    assert chk_5m.request_hash == chk_15m.request_hash
    with db.tenant_transaction(conn, tenant_a):
        c_due, s_due = reconcile_work(
            st_due_5m,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=ROOM_DEADLINE,
            authoritative=projection_version(st_due_5m),
        )
        assert c_due == [chk_5m] and s_due == [new_5m]
        assert cancel_stale(conn, s_due)["cancelled"] == [new_5m.business_key]
        persist_work(conn, c_due)
        persist_work(conn, [chk_15m])

        all_rows = tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)
        checks = [r for r in all_rows if r["operation"] == "agency.hold_expiry_check"]
        assert len(checks) == 1
        assert checks[0]["business_key"] == chk_5m.business_key
        assert checks[0]["request_snapshot"]["origin_operation"] == "op-room"
        assert checks[0]["request_snapshot"]["supply_confirmed"] is False
        assert _active_hold_specs(conn, tenant_a, work) == [chk_5m]


def test_pg_same_rev_deadline_extension_blocks_old_check_and_keeps_new_followup(
    conn, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    t_0245 = T0 + timedelta(minutes=45)
    t_0300 = T0 + timedelta(minutes=60)
    t_0310 = T0 + timedelta(minutes=70)
    t_0330 = T0 + timedelta(minutes=90)
    lead15 = timedelta(minutes=15)

    st_old_0245, (old_fu,) = _plan(tenant_a, work, t_0245, deadline=t_0300, revision=1, lead=lead15)
    st_old_0300, (old_chk,) = _plan(tenant_a, work, t_0300, deadline=t_0300, revision=1, lead=lead15)
    assert st_old_0245.segments["room"].source.revision == 1
    with db.tenant_transaction(conn, tenant_a):
        persist_work(conn, [old_fu])

    # 1) 同版延期 03:00 -> 03:10，於 03:00 取消 old_fu 並建立 new_fu
    st_0310, (new_fu,) = _plan(tenant_a, work, t_0300, deadline=t_0310, revision=1, lead=lead15)
    auth_0310 = projection_version(st_0310)
    with db.tenant_transaction(conn, tenant_a):
        create, stale = reconcile_work(
            st_0310,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0310,
        )
        assert create == [new_fu] and stale == [old_fu]
        assert cancel_stale(conn, stale)["cancelled"] == [old_fu.business_key]
        persist_work(conn, create)

        # 重播舊 03:00 投影：不得建立舊 CHECK、不得撤銷 new_fu
        c_rep, s_rep = reconcile_work(
            st_old_0300,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0310,
        )
        assert c_rep == [] and s_rep == []
        assert not is_actionable(
            old_chk, st_old_0300, case_id=CASE, origins=ORIGINS, now=t_0300, authoritative=auth_0310
        )
        assert _active_hold_specs(conn, tenant_a, work) == [new_fu]
        all_rows = tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)
        assert [r for r in all_rows if r["operation"] == "agency.hold_expiry_check"] == []

    # 2) 再延至 03:30：now=03:00 最新 plan=[]，取消 new_fu 後重播舊 03:00 仍不補 CHECK
    st_0330, empty_plan = _plan(tenant_a, work, t_0300, deadline=t_0330, revision=1, lead=lead15)
    assert empty_plan == []
    auth_0330 = projection_version(st_0330)
    with db.tenant_transaction(conn, tenant_a):
        c_ext, s_ext = reconcile_work(
            st_0330,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0300,
            authoritative=auth_0330,
        )
        assert c_ext == [] and s_ext == [new_fu]
        assert cancel_stale(conn, s_ext)["cancelled"] == [new_fu.business_key]
        assert (
            reconcile_work(
                st_old_0300,
                _active_hold_specs(conn, tenant_a, work),
                case_id=CASE,
                origins=ORIGINS,
                now=t_0300,
                authoritative=auth_0330,
            )
            == ([], [])
        )
        assert _active_hold_specs(conn, tenant_a, work) == []

    # 3) 於 03:10 到期（lead=15m 與 lead=5m）仍產生同一唯一 CHECK
    st_due_15, (chk_15,) = _plan(tenant_a, work, t_0310, deadline=t_0310, revision=1, lead=lead15)
    _, (chk_5,) = _plan(tenant_a, work, t_0310, deadline=t_0310, revision=1, lead=timedelta(minutes=5))
    assert chk_15.business_key == chk_5.business_key
    with db.tenant_transaction(conn, tenant_a):
        c_due, s_due = reconcile_work(
            st_due_15,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0310,
            authoritative=projection_version(st_due_15),
        )
        assert c_due == [chk_15] and s_due == []
        persist_work(conn, c_due)
        persist_work(conn, [chk_5])
        all_rows = tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)
        checks = [r for r in all_rows if r["operation"] == "agency.hold_expiry_check"]
        assert len(checks) == 1
        assert checks[0]["request_snapshot"]["origin_operation"] == "op-room"


def test_pg_room_lead_15m_to_5m_to_15m_reactivates_cancelled_and_preserves_in_flight(
    conn, app_database_url, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    t_0245 = ROOM_DEADLINE - timedelta(minutes=15)
    t_0250 = ROOM_DEADLINE - timedelta(minutes=10)
    t_0252 = ROOM_DEADLINE - timedelta(minutes=8)
    t_0253 = ROOM_DEADLINE - timedelta(minutes=7)
    t_0255 = ROOM_DEADLINE - timedelta(minutes=5)
    t_0257 = ROOM_DEADLINE - timedelta(minutes=3)
    lead15 = timedelta(minutes=15)
    lead5 = timedelta(minutes=5)

    # 1) 02:45 以 lead=15m 建立 NEW(rev=1)
    _, (old_15m,) = _plan(tenant_a, work, t_0245, lead=lead15)
    with db.tenant_transaction(conn, tenant_a):
        (created,) = persist_work(conn, [old_15m])
        assert created["status"] == "NEW" and created["revision"] == 1

    # 2) 02:50 縮短為 lead=5m 並取消 old_15m -> CANCELLED(rev=2)
    st_0250, empty_50 = _plan(tenant_a, work, t_0250, lead=lead5)
    assert empty_50 == []
    with db.tenant_transaction(conn, tenant_a):
        c_50, s_50 = reconcile_work(
            st_0250,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0250,
            authoritative=projection_version(st_0250),
        )
        assert c_50 == [] and s_50 == [old_15m]
        assert cancel_stale(conn, s_50)["cancelled"] == [old_15m.business_key]
        assert _active_hold_specs(conn, tenant_a, work) == []

    # 3) 02:52 權威改回 15m：並發 4 執行緒重新生效，僅一筆 NEW(rev=3)
    st_0252, (recreated,) = _plan(tenant_a, work, t_0252, lead=lead15)
    auth_0252 = projection_version(st_0252)
    assert recreated.business_key == old_15m.business_key
    assert recreated.request_hash == old_15m.request_hash
    with db.tenant_transaction(conn, tenant_a):
        c_52, s_52 = reconcile_work(
            st_0252,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0252,
            authoritative=auth_0252,
        )
        assert c_52 == [recreated] and s_52 == []
        assert is_actionable(
            recreated, st_0252, case_id=CASE, origins=ORIGINS, now=t_0252, authoritative=auth_0252
        )

    barrier = Barrier(4, timeout=10)
    dsn = make_conninfo(app_database_url, connect_timeout=5)

    def reactivate(_):
        with db.connect(dsn) as worker, db.tenant_transaction(worker, tenant_a):
            barrier.wait()
            (row,) = persist_work(worker, c_52)
            return (row["id"], row["status"], row["revision"])

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(reactivate, range(4)))
    assert set(results) == {(old_15m.task_id, "NEW", 3)}

    with db.tenant_transaction(conn, tenant_a):
        # 02:53 重播保持唯一 NEW(rev=3)
        (replayed,) = persist_work(conn, [old_15m])
        assert (replayed["id"], replayed["status"], replayed["revision"]) == (
            old_15m.task_id,
            "NEW",
            3,
        )
        assert _active_hold_specs(conn, tenant_a, work) == [old_15m]
        assert len(tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)) == 1
        assert (
            tasks.get_execution_task(conn, tenant_id=tenant_a, task_id=old_15m.task_id)[
                "request_snapshot"
            ]["origin_operation"]
            == "op-room"
        )

        # 4) 轉為在途 WAITING 後再做 5m -> 15m，不得改寫 WAITING
        waiting = tasks.update_task_status(
            conn,
            tenant_id=tenant_a,
            task_id=old_15m.task_id,
            expected_revision=3,
            new_status="WAITING",
            next_run_at=(t_0253 + timedelta(minutes=1)).isoformat(),
        )
        st_0255, (new_5m,) = _plan(tenant_a, work, t_0255, lead=lead5)
        c_55, s_55 = reconcile_work(
            st_0255,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0255,
            authoritative=projection_version(st_0255),
        )
        assert c_55 == [new_5m] and s_55 == [old_15m]
        assert cancel_stale(conn, s_55)["left_in_flight"] == [old_15m.business_key]
        persist_work(conn, c_55)

        st_0257, _ = _plan(tenant_a, work, t_0257, lead=lead15)
        c_57, s_57 = reconcile_work(
            st_0257,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=t_0257,
            authoritative=projection_version(st_0257),
        )
        assert c_57 == [] and s_57 == [new_5m]
        assert cancel_stale(conn, s_57)["cancelled"] == [new_5m.business_key]
        (kept,) = persist_work(conn, [old_15m])
        assert kept["status"] == "WAITING" and kept["revision"] == waiting["revision"]

    # 5) 另一筆工作：曾被派送領取（有 lease_fence_token）後取消，不可重新啟用
    leased_work = work_factory(tenant_a, case_factory(tenant_a))
    _, (leased_spec,) = _plan(tenant_a, leased_work, t_0245, lead=lead15)
    with db.tenant_transaction(conn, tenant_a):
        persist_work(conn, [leased_spec])
        claimed = tasks.claim_new_task_for_dispatch(
            conn,
            tenant_id=tenant_a,
            task_id=leased_spec.task_id,
            holder="worker-1",
            now=t_0245.isoformat(),
            lease_until=(t_0245 + timedelta(minutes=5)).isoformat(),
        )
        assert claimed is not None and claimed["lease_fence_token"] == 1
        tasks.update_task_status(
            conn,
            tenant_id=tenant_a,
            task_id=leased_spec.task_id,
            expected_revision=claimed["revision"],
            new_status="CANCELLED",
            fence_token=claimed["lease_fence_token"],
            next_run_at=None,
        )
        with pytest.raises(IdempotencyConflict):
            persist_work(conn, [leased_spec])

    # 6) 到期 03:00：僅產生唯一 CHECK（origin=op-room, supply_confirmed=False）
    st_due, (chk,) = _plan(tenant_a, work, ROOM_DEADLINE, lead=lead15)
    with db.tenant_transaction(conn, tenant_a):
        c_due, s_due = reconcile_work(
            st_due,
            _active_hold_specs(conn, tenant_a, work),
            case_id=CASE,
            origins=ORIGINS,
            now=ROOM_DEADLINE,
            authoritative=projection_version(st_due),
        )
        assert c_due == [chk] and s_due == [old_15m]
        assert cancel_stale(conn, s_due)["left_in_flight"] == [old_15m.business_key]
        persist_work(conn, c_due)
        all_rows = tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)
        checks = [r for r in all_rows if r["operation"] == "agency.hold_expiry_check"]
        assert len(checks) == 1
        assert checks[0]["request_snapshot"]["origin_operation"] == "op-room"
        assert checks[0]["request_snapshot"]["supply_confirmed"] is False
