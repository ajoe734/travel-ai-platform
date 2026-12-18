"""FV1-EXECUTION 原子接手、交還重讀與多執行者競爭的 PostgreSQL 實測。"""
from __future__ import annotations

import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import case_repository, db, execution_repository, full_v1, work_repository
from db.seeds import full_v1 as seed
from services.execution import engine
from services.execution.worker import ExecutionWorker, PostgresExecutionStorage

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
    app_database_url, conn, tenant_a, case_factory, work_factory,
):
    work_id = work_factory(tenant_a, case_factory(tenant_a))
    task_id = str(uuid.uuid4())
    with db.tenant_transaction(conn, tenant_a):
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_a, task_id=task_id, work_id=work_id, kind="ACTION",
            operation="publication.update", business_key=f"publication.update:{work_id}:web",
            request_hash=HASH, request_snapshot={"channel": "WEB", "resource_revision": 1},
            postcondition_version="v1", postcondition={},
        )

    connector = OtaDelayedPublicationMock()
    external_calls = []
    orig_submit = connector.submit_publication

    def counted_submit(*args, **kwargs):
        external_calls.append(args[1])
        return orig_submit(*args, **kwargs)

    connector.submit_publication = counted_submit  # type: ignore[method-assign]
    storage = PostgresExecutionStorage(lambda: db.connect(app_database_url))
    worker = ExecutionWorker(storage, connector)

    barrier = Barrier(2, timeout=10)

    def race(holder: str):
        barrier.wait()
        return worker.dispatch_task(tenant_a, task_id, holder=holder, now=NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(race, ("worker-a", "worker-b"), timeout=30))

    assert len(external_calls) == 1
    outcomes = {r["outcome"] for r in results}
    assert "PENDING" in outcomes
    assert outcomes <= {"PENDING", "LEASE_CONTENDED"}
