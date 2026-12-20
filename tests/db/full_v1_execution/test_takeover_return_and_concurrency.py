"""FV1-EXECUTION 原子接手、交還重讀與多執行者競爭的 PostgreSQL 實測。"""
from __future__ import annotations

import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
import time

import psycopg
import pytest

from db.repository import case_repository, db, execution_repository, full_v1, outbox_inbox_repository, work_repository
from db.repository.errors import VersionConflict
from db.seeds import full_v1 as seed
from services.execution import engine
from services.execution.worker import ExecutionWorker
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.db.full_v1_execution._helpers import (
    create_store_case,
    make_mock_connector,
    record_publication_capability,
    setup_store,
)

NOW = "2026-12-17T01:00:00+00:00"
HASH = hashlib.sha256(b'{"channel":"WEB"}').hexdigest()


def test_atomic_takeover_blocks_stale_ai_and_return_rereads_outside_tx(
    admin_database_url, app_database_url, conn,
):
    namespace, actor = uuid.uuid4(), uuid.uuid4()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
    store = seed.ids(namespace, "north")
    tenant_id, case_id, work_id = store["store"], store["case"], store["work"]

    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor):
        unsent_id = str(uuid.uuid4())
        sent_id = str(uuid.uuid4())
        for tid, key in ((unsent_id, "k:unsent"), (sent_id, "k:sent")):
            execution_repository.create_execution_task(
                conn, tenant_id=tenant_id, task_id=tid, work_id=work_id, kind="ACTION",
                operation="publication.update", business_key=key, request_hash=HASH,
                request_snapshot={"channel": "WEB"}, postcondition_version="v1", postcondition={},
                owner_revision=0,
            )
        execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_id, task_id=sent_id, holder="w1", now=NOW,
            lease_until="2026-12-17T01:05:00+00:00",
        )
        assert engine.assert_ai_reply_allowed(conn, tenant_id=tenant_id, case_id=case_id, request_owner_revision=0)

        human = {"actor_kind": "EMPLOYEE", "actor_id": str(actor)}
        taken = engine.take_over_work(
            conn, tenant_id=tenant_id, case_id=case_id, work_id=work_id, new_owner=human,
            reason="商家人工接手", now=NOW, at_takeover_snapshot={"price": 680, "note": "orig"},
        )
        assert taken["owner_revision"] == 1
        assert taken["scopes"] == ("REPLY", "EXECUTION")
        assert taken["cancelled"] == [unsent_id]
        assert taken["reconcile"] == [sent_id]
        assert not engine.assert_ai_reply_allowed(conn, tenant_id=tenant_id, case_id=case_id, request_owner_revision=0)

        ownership_rows = conn.execute(
            "SELECT scope, owner_revision FROM ownership WHERE tenant_id = %s AND case_id = %s ORDER BY scope",
            (tenant_id, case_id),
        ).fetchall()
        assert ownership_rows == [("EXECUTION", 1), ("REPLY", 1)]

    # 追蹤外部重讀時沒有開啟任何交易連線
    open_conns = [0]

    def tracked_factory():
        raw = db.connect(app_database_url)
        open_conns[0] += 1
        orig_close = raw.close

        class Wrapper:
            def __getattr__(self, name):
                return getattr(raw, name)

            def execute(self, *a, **kw):
                return raw.execute(*a, **kw)

            def cursor(self, *a, **kw):
                return raw.cursor(*a, **kw)

            def transaction(self, *a, **kw):
                return raw.transaction(*a, **kw)

            def commit(self):
                return raw.commit()

            def rollback(self):
                return raw.rollback()

            def close(self):
                open_conns[0] -= 1
                return orig_close()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        return Wrapper()

    io_tx_state: list[int] = []

    def source_reader():
        io_tx_state.append(open_conns[0])
        return {"price": 750, "note": "orig"}

    ai_owner = {"actor_kind": "AI_AGENT", "actor_id": str(uuid.uuid4())}
    returned = engine.return_work_to_ai(
        tracked_factory,
        tenant_id=tenant_id,
        case_id=case_id,
        work_id=work_id,
        ai_owner=ai_owner,
        source_reader=source_reader,
        ai_proposal={"price": 680, "note": "ai-updated"},
        now="2026-12-17T01:10:00+00:00",
        actor_id=str(actor),
    )
    assert io_tx_state == [0]
    assert returned["owner_revision"] == 2
    assert returned["conflicts"] == ("price",)
    assert returned["merged"] == {"price": 750, "note": "ai-updated"}
    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor):
        assert engine.assert_ai_reply_allowed(conn, tenant_id=tenant_id, case_id=case_id, request_owner_revision=2)


def test_two_workers_racing_execution_worker_cause_single_external_side_effect(
    admin_database_url, app_database_url,
):
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_a, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    case_id = create_store_case(app_database_url, tenant_id=tenant_a, actor_id=actor_id)
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    dispatch_now = (now_dt + timedelta(seconds=5)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_time = (now_dt - timedelta(minutes=5)).isoformat()
    merchant_text = "平日下午 60 分鐘茶席體驗，每人 680 元，最多 6 人，附中文導覽。"

    connector = make_mock_connector(tenant_a, account_id, cap_time)
    external_calls: list[str] = []
    orig_submit = connector.submit_publication

    def counted_submit(*args, **kwargs):
        external_calls.append(args[1])
        return orig_submit(*args, **kwargs)

    connector.submit_publication = counted_submit  # type: ignore[method-assign]
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_a) as setup_conn:
        record_publication_capability(setup_conn, tenant_id=tenant_a, account_id=account_id, checked_at=cap_time)
    svc = WorkbenchService(repository=repo, connector=connector)
    work = svc.propose_service_revision(
        tenant_a, {"tenant_id": tenant_a, "id": case_id}, employee,
        now=now, due_at=due, merchant_text=merchant_text,
        fields={
            "name": "60 分鐘茶席",
            "content": merchant_text,
            "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
            "duration_minutes": 60,
            "capacity": 6,
            "available_times": "平日 14:00",
            "onsite_note": "中文導覽",
            "channels": ["WEB"],
        },
    )
    svc.submit_missing_input(tenant_a, work["id"], now=now, asset_waived=True)
    work, decision, nonce_id = svc.request_decision_with_nonce(tenant_a, work["id"], now=now, expires_at=due)
    svc.submit_decision(
        tenant_a, decision["id"], now=now, selected_option_id="approve",
        if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
        approved_by=employee, verified_actor_ref="emp:race-1", nonce_id=nonce_id, idempotency_key=str(uuid.uuid4()),
    )
    task = next(t for t in repo.list_tasks_for_work(tenant_a, work["id"]) if t["kind"] == "ACTION")
    worker = ExecutionWorker(repo.as_execution_storage(), connector)

    barrier = Barrier(2, timeout=10)

    def race(holder: str):
        barrier.wait()
        return worker.dispatch_task(tenant_a, task["id"], holder=holder, now=dispatch_now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, ("worker-a", "worker-b"), timeout=30))

    assert len(external_calls) == 1
    outcomes = {r["outcome"] for r in results}
    assert "PENDING" in outcomes
    assert outcomes <= {"PENDING", "LEASE_CONTENDED"}


def test_return_to_ai_concurrent_human_takeover_conflicts_and_writes_no_event(
    admin_database_url, app_database_url,
):
    """Finding 3 回歸：return_work_to_ai TX2 鎖定 Case 並原子比版，並發真人接手提交後舊交還必衝突且不寫成功事件。"""
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, case_id, work_id, actor_id = ctx["tenant_id"], ctx["case_id"], ctx["work_id"], ctx["actor"]
    human1 = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    human2 = {"actor_kind": "EMPLOYEE", "actor_id": str(uuid.uuid4())}
    ai_owner = {"actor_kind": "AI_AGENT", "actor_id": str(uuid.uuid4())}

    with db.connect(app_database_url) as conn1, full_v1.store_transaction(conn1, tenant_id=tenant_id, actor_id=actor_id):
        taken1 = engine.take_over_work(
            conn1, tenant_id=tenant_id, case_id=case_id, work_id=work_id,
            new_owner=human1, reason="human1 接手", now=NOW, at_takeover_snapshot={"price": 680},
        )
        assert taken1["owner_revision"] == 1

    reader_done = Event()
    error_box: list[BaseException] = []

    def run_return():
        try:
            engine.return_work_to_ai(
                lambda: db.connect(app_database_url),
                tenant_id=tenant_id,
                case_id=case_id,
                work_id=work_id,
                ai_owner=ai_owner,
                source_reader=lambda: (reader_done.set(), {"price": 680})[1],
                ai_proposal={"price": 680},
                now="2026-12-17T01:05:00+00:00",
                actor_id=actor_id,
            )
        except BaseException as exc:
            error_box.append(exc)

    with db.connect(app_database_url) as conn2:
        with full_v1.store_transaction(conn2, tenant_id=tenant_id, actor_id=actor_id):
            taken2 = engine.take_over_work(
                conn2, tenant_id=tenant_id, case_id=case_id, work_id=work_id,
                new_owner=human2, reason="human2 並發接手", now="2026-12-17T01:04:00+00:00",
            )
            assert taken2["owner_revision"] == 2
            thread = ThreadPoolExecutor(max_workers=1)
            future = thread.submit(run_return)
            assert reader_done.wait(timeout=5)
            # 等候 return_work_to_ai TX2 進入 case_record FOR UPDATE 列鎖等待（可觀測到 Lock 等待）。
            deadline = time.monotonic() + 5.0
            with psycopg.connect(admin_database_url, autocommit=True) as obs:
                while time.monotonic() < deadline:
                    row = obs.execute(
                        """
                        SELECT count(*) FROM pg_stat_activity
                        WHERE wait_event_type = 'Lock'
                          AND query LIKE '%FROM case_record%'
                          AND state = 'active'
                        """
                    ).fetchone()
                    if row and row[0] >= 1:
                        break
                    time.sleep(0.02)
        # conn2 在此提交 human2 的 owner_revision = 2
    future.result(timeout=10)
    thread.shutdown(wait=True)

    assert len(error_box) == 1
    assert isinstance(error_box[0], VersionConflict)

    with db.connect(app_database_url) as check, full_v1.store_transaction(check, tenant_id=tenant_id, actor_id=actor_id):
        case_after = case_repository.get_case(check, tenant_id=tenant_id, case_id=case_id)
        assert case_after["owner_revision"] == 2
        assert case_after["current_owner"] == human2
        ownership_rows = check.execute(
            """
            SELECT scope, owner_revision, actor_kind, actor_id::text
            FROM ownership
            WHERE tenant_id = %s AND case_id = %s
            ORDER BY owner_revision, scope
            """,
            (tenant_id, case_id),
        ).fetchall()
        assert all(r[1] <= 2 for r in ownership_rows)
        assert all(r[2] == "EMPLOYEE" for r in ownership_rows)
        assert work_repository.list_work_events(
            check, tenant_id=tenant_id, work_id=work_id, event_type="work.returned_to_ai"
        ) == []
        outbox = outbox_inbox_repository.list_outbox_events(check, tenant_id=tenant_id, aggregate_id=work_id)
        assert [e for e in outbox if e["event_type"] == "work.returned_to_ai"] == []
