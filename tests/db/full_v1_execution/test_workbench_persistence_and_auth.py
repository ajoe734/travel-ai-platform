"""WorkbenchService + PostgresWorkbenchRepository + FV1-AUTH + ExecutionWorker 的 PG 測試。"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import db, execution_repository, outbox_inbox_repository
from services.authorization.errors import AuthorizationError
from services.workbench.errors import WorkNotFoundError
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService

MERCHANT_TEXT = "平日下午 60 分鐘茶席體驗，每人 680 元，最多 6 人，附中文導覽。"


def _fields(channels=("WEB", "PARTNER")):
    return {
        "name": "60 分鐘茶席",
        "content": MERCHANT_TEXT,
        "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
        "duration_minutes": 60,
        "capacity": 6,
        "available_times": "平日 14:00",
        "onsite_note": "中文導覽",
        "channels": list(channels),
    }


def _make_tracked_factory(app_database_url: str, open_tracker: list[int]):
    def factory():
        raw_conn = db.connect(app_database_url)
        open_tracker[0] += 1
        orig_close = raw_conn.close

        class TrackedConn:
            def __getattr__(self, name):
                return getattr(raw_conn, name)

            def execute(self, *args, **kwargs):
                return raw_conn.execute(*args, **kwargs)

            def cursor(self, *args, **kwargs):
                return raw_conn.cursor(*args, **kwargs)

            def transaction(self, *args, **kwargs):
                return raw_conn.transaction(*args, **kwargs)

            def commit(self):
                return raw_conn.commit()

            def rollback(self):
                return raw_conn.rollback()

            def close(self):
                open_tracker[0] -= 1
                return orig_close()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        return TrackedConn()

    return factory


def test_workbench_restart_persistence_fv1_auth_and_io_outside_tx(
    app_database_url, tenant_a, tenant_b, case_factory,
):
    case_id = case_factory(tenant_a)
    employee = {"actor_kind": "EMPLOYEE", "actor_id": str(uuid.uuid4())}
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()

    open_tx_conns = [0]
    factory = _make_tracked_factory(app_database_url, open_tx_conns)
    repo = PostgresWorkbenchRepository(factory)
    connector = OtaDelayedPublicationMock()

    io_open_conns: list[int] = []
    orig_submit = connector.submit_publication

    def spy_submit(*args, **kwargs):
        io_open_conns.append(open_tx_conns[0])
        return orig_submit(*args, **kwargs)

    connector.submit_publication = spy_submit  # type: ignore[method-assign]

    svc = WorkbenchService(repository=repo, connector=connector)
    work = svc.propose_service_revision(
        tenant_a,
        {"tenant_id": tenant_a, "id": case_id},
        employee,
        now=now,
        due_at=due,
        merchant_text=MERCHANT_TEXT,
        fields=_fields(("WEB", "PARTNER")),
    )
    svc.submit_missing_input(
        tenant_a, work["id"], now=now, asset_ref="asset-card-1", rights_confirmed=True
    )
    work, decision, nonce_id = svc.request_decision_with_nonce(
        tenant_a, work["id"], now=now, expires_at=due
    )
    assert nonce_id is not None

    running_work = svc.submit_decision(
        tenant_a,
        decision["id"],
        now=now,
        selected_option_id="approve",
        if_match_revision=decision["revision"],
        if_match_payload_hash=decision["payload_hash"],
        approved_by=employee,
        verified_actor_ref="employee:verified-1",
        nonce_id=nonce_id,
        idempotency_key=str(uuid.uuid4()),
    )
    assert running_work["status"] == "RUNNING"
    assert running_work["authority_context"]["execution_authorization_id"]["tenant_id"] == tenant_a

    # 執行第一次 worker tick：兩個渠道送出後為 WAITING_EXTERNAL，且外部 I/O 期間未開啟任何 DB 連線
    waiting_work = svc.run_worker_tick(tenant_a, work["id"], now=now)
    assert waiting_work["status"] == "WAITING_EXTERNAL"
    assert io_open_conns == [0, 0]

    # 模擬進程完全重啟：新建全新 PostgresWorkbenchRepository 與 WorkbenchService 讀回同一 Work/Decision/Task/Attempt
    restarted = WorkbenchService(repository=PostgresWorkbenchRepository(lambda: db.connect(app_database_url)), connector=connector)
    status_before_complete = restarted.get_work_status(tenant_a, work["id"])
    assert status_before_complete["status"] == "WAITING_EXTERNAL"
    assert status_before_complete["channels"] == {"WEB": "pending", "PARTNER": "pending"}
    assert sum(len(v) for v in status_before_complete["attempts"].values()) == 2

    # 跨租戶隔離
    with pytest.raises(WorkNotFoundError):
        restarted.get_work_status(tenant_b, work["id"])
    assert restarted.get_home_view(tenant_b) == []

    # 渠道審核完成後再 tick -> COMPLETED + CompletionEvidence + Outbox
    restarted.simulate_channel_review_result(tenant_a, work["id"], "WEB", "LIVE_VERIFIED")
    restarted.simulate_channel_review_result(tenant_a, work["id"], "PARTNER", "LIVE_VERIFIED")
    completed = restarted.run_worker_tick(tenant_a, work["id"], now=(now_dt + timedelta(minutes=2)).isoformat())
    assert completed["status"] == "COMPLETED"
    final_status = restarted.get_work_status(tenant_a, work["id"])
    assert final_status["channels"] == {"WEB": "live", "PARTNER": "live"}
    assert len(final_status["completion_evidence"]) == 2
    assert sum(len(v) for v in final_status["attempts"].values()) == 4

    with db.connect(app_database_url) as check_conn, db.tenant_transaction(check_conn, tenant_a):
        outbox = outbox_inbox_repository.list_outbox_events(check_conn, tenant_id=tenant_a, aggregate_id=work["id"])
        assert "work.completed" in [e["event_type"] for e in outbox]
        tasks = execution_repository.list_tasks_for_work(check_conn, tenant_id=tenant_a, work_id=work["id"])
        group_task = next(t for t in tasks if t["kind"] == "GROUP")
        assert group_task["authorization_use_id"] is not None
        for child in (t for t in tasks if t["kind"] == "ACTION"):
            assert child["authorization_use_id"] == group_task["authorization_use_id"]
            assert child["manifest_item_id"] is not None


def test_revoking_approval_blocks_unsent_dispatch_while_sent_task_reconciles(
    app_database_url, tenant_a, case_factory,
):
    case_id = case_factory(tenant_a)
    employee = {"actor_kind": "EMPLOYEE", "actor_id": str(uuid.uuid4())}
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()

    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url))
    connector = OtaDelayedPublicationMock()
    svc = WorkbenchService(repository=repo, connector=connector)

    work = svc.propose_service_revision(
        tenant_a, {"tenant_id": tenant_a, "id": case_id}, employee,
        now=now, due_at=due, merchant_text=MERCHANT_TEXT, fields=_fields(("WEB", "PARTNER")),
    )
    svc.submit_missing_input(tenant_a, work["id"], now=now, asset_waived=True)
    work, decision, nonce_id = svc.request_decision_with_nonce(tenant_a, work["id"], now=now, expires_at=due)
    running = svc.submit_decision(
        tenant_a, decision["id"], now=now, selected_option_id="approve",
        if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
        approved_by=employee, verified_actor_ref="emp:1", nonce_id=nonce_id, idempotency_key=str(uuid.uuid4()),
    )

    from services.execution.worker import ExecutionWorker
    tasks = repo.list_tasks_for_work(tenant_a, work["id"])
    web_task = next(t for t in tasks if t["kind"] == "ACTION" and t["request_snapshot"]["channel"] == "WEB")
    partner_task = next(t for t in tasks if t["kind"] == "ACTION" and t["request_snapshot"]["channel"] == "PARTNER")

    worker = ExecutionWorker(repo.as_execution_storage(), connector)
    # 只送出 WEB；PARTNER 尚未送出
    worker.dispatch_task(tenant_a, web_task["id"], holder="w1", now=now, aggregate=False)

    # 撤回批准：PARTNER 未送出必被擋下，已送出的 WEB 仍可查核完成
    with repo.short_tx(tenant_a) as conn:
        auth_svc = repo.build_auth_service(conn, tenant_a)
        approval_id = str(conn.execute("SELECT id FROM approval_record WHERE tenant_id = %s", (tenant_a,)).fetchone()[0])
        auth_svc.revoke_approval(
            tenant_id=tenant_a, approval_id=approval_id, revoked_by=employee,
            reason="merchant paused remaining channels", effective_at=now, created_at=now,
        )

    with pytest.raises(AuthorizationError):
        worker.dispatch_task(tenant_a, partner_task["id"], holder="w1", now=now, aggregate=False)

    connector.advance_review(tenant_a, web_task["business_key"], "LIVE_VERIFIED")
    reconciled = worker.reconcile_task(tenant_a, web_task["id"], holder="w2", now=(now_dt + timedelta(minutes=1)).isoformat())
    assert reconciled["outcome"] == "SUCCEEDED"
    assert repo.get_task(tenant_a, partner_task["id"])["status"] == "NEW"
    assert repo.get_task(tenant_a, web_task["id"])["status"] == "DONE"
