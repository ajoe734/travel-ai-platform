"""FV1-AGENCY-DEV-2 的資料庫邊界：跟催／查核工作以既有 execution_task 去重並可回查原操作。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier

from psycopg.conninfo import make_conninfo

from db.repository import db, execution_repository as tasks
from services.agency.hold_followup import (
    cancel_stale, persist_work, plan_work, reconcile_work, spec_from_task,
)
from services.agency.itinerary_state import Scope, Quote, Observation, aggregate_itinerary
from tests.full_v1.agency.test_itinerary_state import BASE, LEAD, ROWS

T0 = datetime(2026, 12, 16, 2, tzinfo=timezone.utc)
ROOM_DEADLINE = T0 + timedelta(minutes=60)
CASE = "case-db-1"
ORIGINS = {i: f"op-{i}" for i in ("room", "ride", "tour", "pass")}


def _fixture(tenant, work, deadline=ROOM_DEADLINE, revision=1):
    scope = Scope(tenant, work, "q1")
    quote = replace(BASE, scope=scope)
    rows = [
        replace(r, scope=scope, **(
            {"status": "HELD", "hold_until": deadline, "revision": revision}
            if r.item == "room" else {}))
        for r in ROWS
    ]
    return quote, rows


def _plan(tenant, work, now, **kw):
    quote, rows = _fixture(tenant, work, **kw)
    state = aggregate_itinerary(rows, quote=quote, now=now, lead=LEAD)
    return state, plan_work(state, case_id=CASE, origins=ORIGINS, now=now)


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
        existing = [spec_from_task(r) for r in tasks.list_tasks_for_work(
            conn, tenant_id=tenant_a, work_id=work)]
        create, stale = reconcile_work(state, existing, case_id=CASE, origins=ORIGINS, now=now)
        assert create == [] and stale == [old]
        result = cancel_stale(conn, stale)
        row = tasks.get_execution_task_by_business_key(
            conn, tenant_id=tenant_a, operation=old.operation, business_key=old.business_key)
    assert result["cancelled"] == [old.business_key] and row["status"] == "CANCELLED"

    # 已進入執行的舊工作不改寫
    _, (check,) = _plan(tenant_a, work, ROOM_DEADLINE + timedelta(minutes=1))
    with db.tenant_transaction(conn, tenant_a):
        (created,) = persist_work(conn, [check])
        tasks.update_task_status(conn, tenant_id=tenant_a, task_id=created["id"],
                                 expected_revision=created["revision"], new_status="WAITING")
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
        assert [r["tenant_id"] for r in tasks.list_tasks_for_work(
            conn, tenant_id=tenant_b, work_id=work_b)] == [tenant_b]
        assert tasks.list_tasks_for_work(conn, tenant_id=tenant_b, work_id=work_a) == []
