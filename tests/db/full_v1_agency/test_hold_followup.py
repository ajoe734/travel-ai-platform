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


def _plan(tenant, work, now, **kw):
    quote, rows = _fixture(tenant, work, **kw)
    state = aggregate_itinerary(rows, quote=quote, now=now, lead=LEAD)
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


def _wait_for_pg_lock(admin_database_url: str, backend_pid: int, timeout_s: float = 5.0) -> bool:
    """觀測 PG backend 是否已進入唯一索引鎖等待，確保並發競爭路徑具確定性。"""
    deadline = time.monotonic() + timeout_s
    with psycopg.connect(admin_database_url, autocommit=True) as admin_conn:
        while time.monotonic() < deadline:
            row = admin_conn.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                (backend_pid,),
            ).fetchone()
            if row is not None and row[0] == "Lock":
                return True
            time.sleep(0.01)
    return False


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
    admin_database_url: str,
    tenant_id: str,
    winner_spec,
    loser_spec,
):
    dsn = make_conninfo(app_database_url, connect_timeout=5)
    inserted = Event()
    loser_entered = Event()
    loser_pid: list[int] = []
    unique_hits: list[bool] = []

    def winner_tx():
        with db.connect(dsn) as c1, db.tenant_transaction(c1, tenant_id):
            (row1,) = persist_work(c1, [winner_spec])
            inserted.set()
            assert loser_entered.wait(timeout=10)
            assert len(loser_pid) == 1
            assert _wait_for_pg_lock(admin_database_url, loser_pid[0])
            return row1

    def loser_tx():
        assert inserted.wait(timeout=10)
        with db.connect(dsn) as c2, db.tenant_transaction(c2, tenant_id):
            loser_pid.append(c2.info.backend_pid)
            return persist_work(c2, [loser_spec], repo=_observer_repo(loser_entered, unique_hits))[0]

    with ThreadPoolExecutor(2) as pool:
        f1 = pool.submit(winner_tx)
        f2 = pool.submit(loser_tx)
        return f1, f2, unique_hits


def test_pg_unique_violation_race_same_key_same_hash_returns_winner(
    conn, admin_database_url, app_database_url, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    now = ROOM_DEADLINE - LEAD
    _, (spec,) = _plan(tenant_a, work, now)

    f1, f2, unique_hits = _run_pg_unique_violation_race(
        app_database_url, admin_database_url, tenant_a, spec, spec
    )
    r1 = f1.result()
    r2 = f2.result()

    assert unique_hits == [True]
    assert r1["id"] == r2["id"]
    assert r1["request_hash"] == r2["request_hash"] == spec.request_hash
    with db.tenant_transaction(conn, tenant_a):
        assert len(tasks.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work)) == 1


def test_pg_unique_violation_race_same_key_different_hash_rejected(
    conn, admin_database_url, app_database_url, tenant_a, case_factory, work_factory
):
    work = work_factory(tenant_a, case_factory(tenant_a))
    now = ROOM_DEADLINE - LEAD
    _, (spec_a,) = _plan(tenant_a, work, now)
    spec_b = replace(spec_a, contact_sent=True)
    assert spec_a.business_key == spec_b.business_key
    assert spec_a.request_hash != spec_b.request_hash

    f1, f2, unique_hits = _run_pg_unique_violation_race(
        app_database_url, admin_database_url, tenant_a, spec_a, spec_b
    )
    winner_row = f1.result()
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
