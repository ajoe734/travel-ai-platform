"""WorkbenchService + PostgresWorkbenchRepository + FV1-AUTH + ExecutionWorker 的 PG 測試。"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import db, execution_repository, full_v1, outbox_inbox_repository
from services.authorization import canonical_json
from services.authorization.errors import AuthorizationError
from services.workbench.errors import WorkNotFoundError
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.db.full_v1_execution._helpers import (
    create_store_case,
    make_mock_connector,
    record_publication_capability,
    setup_store,
)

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
    admin_database_url, app_database_url,
):
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_a, tenant_b, case_id, actor_id, account_id = (
        ctx["tenant_id"], ctx["south_tenant_id"], ctx["case_id"], ctx["actor"], ctx["account_id"]
    )
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_time = (now_dt - timedelta(minutes=5)).isoformat()

    open_tx_conns = [0]
    factory = _make_tracked_factory(app_database_url, open_tx_conns)
    repo = PostgresWorkbenchRepository(factory, actor_id=actor_id)
    with repo.short_tx(tenant_a) as setup_conn:
        record_publication_capability(setup_conn, tenant_id=tenant_a, account_id=account_id, checked_at=cap_time)
    connector = make_mock_connector(tenant_a, account_id, cap_time)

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
    dispatch_now = (now_dt + timedelta(seconds=5)).isoformat()
    waiting_work = svc.run_worker_tick(tenant_a, work["id"], now=dispatch_now)
    assert waiting_work["status"] == "WAITING_EXTERNAL"
    assert io_open_conns == [0, 0]

    # 模擬進程完全重啟：新建全新 PostgresWorkbenchRepository 與 WorkbenchService 讀回同一 Work/Decision/Task/Attempt
    restarted = WorkbenchService(
        repository=PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id),
        connector=connector,
    )
    status_before_complete = restarted.get_work_status(tenant_a, work["id"])
    assert status_before_complete["status"] == "WAITING_EXTERNAL"
    assert status_before_complete["channels"] == {"WEB": "pending", "PARTNER": "pending"}
    assert sum(len(v) for v in status_before_complete["attempts"].values()) == 2
    persisted_decision = restarted._repo.get_decision(tenant_a, decision["id"])
    assert persisted_decision["canonicalization_version"] == canonical_json.CANONICALIZATION_VERSION
    assert persisted_decision["payload_hash"] == canonical_json.payload_hash(persisted_decision["display_payload"])

    # 跨租戶隔離
    with pytest.raises(WorkNotFoundError):
        restarted.get_work_status(tenant_b, work["id"])
    assert all(item["work_id"] != work["id"] for item in restarted.get_home_view(tenant_b))

    # 渠道審核完成後再 tick -> COMPLETED + CompletionEvidence + Outbox
    persisted_tasks = {
        task["request_snapshot"]["channel"]: task
        for task in restarted._repo.list_tasks_for_work(tenant_a, work["id"])
        if task["kind"] == "ACTION" and task["operation"] == "publication.update"
    }
    assert set(persisted_tasks) == {"WEB", "PARTNER"}
    for channel_name, task in persisted_tasks.items():
        assert task["tenant_id"] == tenant_a
        assert task["work_id"] == {"tenant_id": tenant_a, "id": work["id"]}
        assert task["business_key"] == f"publication.update:{work['id']}:{channel_name.lower()}"
    with pytest.raises(PermissionError, match="tenant mismatch"):
        connector.advance_review(tenant_b, persisted_tasks["WEB"]["business_key"], "LIVE_VERIFIED")
    connector.advance_review(tenant_a, persisted_tasks["WEB"]["business_key"], "LIVE_VERIFIED")
    connector.advance_review(tenant_a, persisted_tasks["PARTNER"]["business_key"], "LIVE_VERIFIED")
    completed = restarted.run_worker_tick(tenant_a, work["id"], now=(now_dt + timedelta(minutes=2)).isoformat())
    assert completed["status"] == "COMPLETED"
    final_status = restarted.get_work_status(tenant_a, work["id"])
    assert final_status["channels"] == {"WEB": "live", "PARTNER": "live"}
    assert len(final_status["completion_evidence"]) == 2
    assert sum(len(v) for v in final_status["attempts"].values()) == 4

    with db.connect(app_database_url) as check_conn, full_v1.store_transaction(check_conn, tenant_id=tenant_a, actor_id=actor_id):
        outbox = outbox_inbox_repository.list_outbox_events(check_conn, tenant_id=tenant_a, aggregate_id=work["id"])
        assert "work.completed" in [e["event_type"] for e in outbox]
        tasks = execution_repository.list_tasks_for_work(check_conn, tenant_id=tenant_a, work_id=work["id"])
        group_task = next(t for t in tasks if t["kind"] == "GROUP")
        assert group_task["request_hash"] == canonical_json.payload_hash(group_task["request_snapshot"])
        assert group_task["request_hash"] == persisted_decision["payload_hash"]
        assert group_task["authorization_use_id"] is not None
        for child in (t for t in tasks if t["kind"] == "ACTION"):
            assert child["request_hash"] == canonical_json.payload_hash(child["request_snapshot"])
            assert child["authorization_use_id"] == group_task["authorization_use_id"]
            assert child["manifest_item_id"] is not None


def test_revoking_approval_blocks_unsent_dispatch_while_sent_task_reconciles(
    admin_database_url, app_database_url,
):
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_a, case_id, actor_id, account_id = ctx["tenant_id"], ctx["case_id"], ctx["actor"], ctx["account_id"]
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_time = (now_dt - timedelta(minutes=5)).isoformat()

    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_a) as setup_conn:
        record_publication_capability(setup_conn, tenant_id=tenant_a, account_id=account_id, checked_at=cap_time)
    connector = make_mock_connector(tenant_a, account_id, cap_time)
    svc = WorkbenchService(repository=repo, connector=connector)

    work = svc.propose_service_revision(
        tenant_a, {"tenant_id": tenant_a, "id": case_id}, employee,
        now=now, due_at=due, merchant_text=MERCHANT_TEXT, fields=_fields(("WEB", "PARTNER")),
    )
    svc.submit_missing_input(tenant_a, work["id"], now=now, asset_waived=True)
    work, decision, nonce_id = svc.request_decision_with_nonce(tenant_a, work["id"], now=now, expires_at=due)
    svc.submit_decision(
        tenant_a, decision["id"], now=now, selected_option_id="approve",
        if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
        approved_by=employee, verified_actor_ref="emp:1", nonce_id=nonce_id, idempotency_key=str(uuid.uuid4()),
    )

    from services.execution.worker import ExecutionWorker
    tasks = repo.list_tasks_for_work(tenant_a, work["id"])
    web_task = next(t for t in tasks if t["kind"] == "ACTION" and t["request_snapshot"]["channel"] == "WEB")
    partner_task = next(t for t in tasks if t["kind"] == "ACTION" and t["request_snapshot"]["channel"] == "PARTNER")

    worker = ExecutionWorker(repo.as_execution_storage(), connector)
    dispatch_now = (now_dt + timedelta(seconds=5)).isoformat()
    # 只送出 WEB；PARTNER 尚未送出
    worker.dispatch_task(tenant_a, web_task["id"], holder="w1", now=dispatch_now, aggregate=False)

    # 撤回批准：PARTNER 未送出必被擋下，已送出的 WEB 仍可查核完成
    with repo.short_tx(tenant_a) as conn:
        auth_svc = repo.build_auth_service(conn, tenant_a)
        approval_id = str(conn.execute("SELECT id FROM approval_record WHERE tenant_id = %s", (tenant_a,)).fetchone()[0])
        auth_svc.revoke_approval(
            tenant_id=tenant_a, approval_id=approval_id, revoked_by=employee,
            reason="merchant paused remaining channels", effective_at=dispatch_now, created_at=dispatch_now,
        )

    with pytest.raises(AuthorizationError):
        worker.dispatch_task(tenant_a, partner_task["id"], holder="w1", now=dispatch_now, aggregate=False)

    connector.advance_review(tenant_a, web_task["business_key"], "LIVE_VERIFIED")
    reconciled = worker.reconcile_task(tenant_a, web_task["id"], holder="w2", now=(now_dt + timedelta(minutes=1)).isoformat())
    assert reconciled["outcome"] == "SUCCEEDED"
    assert repo.get_task(tenant_a, partner_task["id"])["status"] == "NEW"
    assert repo.get_task(tenant_a, web_task["id"])["status"] == "DONE"


def test_unknown_reconcile_without_resend_and_pending_takeover_responsible_across_restart(
    admin_database_url, app_database_url,
):
    from services.execution.worker import ExecutionWorker

    ctx = setup_store(admin_database_url, app_database_url)
    tenant_a, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    dispatch_now = (now_dt + timedelta(seconds=5)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_time = (now_dt - timedelta(minutes=5)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}

    # 1) UNKNOWN + 重啟後僅查核不重送，直到查回 LIVE_VERIFIED 並取得證據後才 COMPLETED
    unknown_case_id = create_store_case(app_database_url, tenant_id=tenant_a, actor_id=actor_id)
    submit_calls: list[str] = []
    reconcile_calls: list[str] = []
    connector = make_mock_connector(tenant_a, account_id, cap_time)
    orig_submit = connector.submit_publication
    orig_reconcile = connector.reconcile

    def counted_submit(*args, **kwargs):
        submit_calls.append(args[1])
        return orig_submit(*args, **kwargs)

    def counted_reconcile(*args, **kwargs):
        reconcile_calls.append(args[1])
        return orig_reconcile(*args, **kwargs)

    connector.submit_publication = counted_submit  # type: ignore[method-assign]
    connector.reconcile = counted_reconcile  # type: ignore[method-assign]

    repo1 = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo1.short_tx(tenant_a) as setup_conn:
        record_publication_capability(setup_conn, tenant_id=tenant_a, account_id=account_id, checked_at=cap_time)
    svc1 = WorkbenchService(repository=repo1, connector=connector)
    u_work = svc1.propose_service_revision(
        tenant_a, {"tenant_id": tenant_a, "id": unknown_case_id}, employee,
        now=now, due_at=due, merchant_text=MERCHANT_TEXT, fields=_fields(("WEB",)),
    )
    svc1.submit_missing_input(tenant_a, u_work["id"], now=now, asset_waived=True)
    u_work, u_dec, u_nonce = svc1.request_decision_with_nonce(tenant_a, u_work["id"], now=now, expires_at=due)
    svc1.submit_decision(
        tenant_a, u_dec["id"], now=now, selected_option_id="approve",
        if_match_revision=u_dec["revision"], if_match_payload_hash=u_dec["payload_hash"],
        approved_by=employee, verified_actor_ref="emp:unknown-1", nonce_id=u_nonce, idempotency_key=str(uuid.uuid4()),
    )
    u_task = next(t for t in repo1.list_tasks_for_work(tenant_a, u_work["id"]) if t["kind"] == "ACTION")
    worker1 = ExecutionWorker(repo1.as_execution_storage(), connector)
    first = worker1.dispatch_task(
        tenant_a, u_task["id"], holder="w1", now=dispatch_now, simulate_response_lost=True,
    )
    assert first["outcome"] == "UNKNOWN"
    assert submit_calls == [u_task["business_key"]]
    assert reconcile_calls == []
    assert repo1.get_task(tenant_a, u_task["id"])["status"] == "UNKNOWN"
    status1 = svc1.get_work_status(tenant_a, u_work["id"])
    assert status1["status"] == "WAITING_EXTERNAL"
    assert status1["waiting_external"]["waiting_reason"] == "RESULT_UNKNOWN"

    # 模擬進程重啟：重建 repository 與 worker，再呼叫 dispatch_task 必須轉查核而非重送
    repo_restarted = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    worker_restarted = ExecutionWorker(repo_restarted.as_execution_storage(), connector)
    delegated = worker_restarted.dispatch_task(
        tenant_a, u_task["id"], holder="w2", now=(now_dt + timedelta(seconds=30)).isoformat(),
    )
    assert delegated["outcome"] == "PENDING"
    assert submit_calls == [u_task["business_key"]]
    assert reconcile_calls == [u_task["business_key"]]

    connector.advance_review(tenant_a, u_task["business_key"], "LIVE_VERIFIED")
    verified = worker_restarted.reconcile_task(
        tenant_a, u_task["id"], holder="w2", now=(now_dt + timedelta(minutes=1)).isoformat(),
    )
    assert verified["outcome"] == "SUCCEEDED"
    assert verified["work"]["status"] == "COMPLETED"
    assert submit_calls == [u_task["business_key"]]
    assert len(repo_restarted.list_evidence_for_work(tenant_a, u_work["id"])) == 1

    # 2) PENDING + 接手保留責任 + 重啟讀回 + 交還於交易外重讀來源
    pending_case_id = create_store_case(app_database_url, tenant_id=tenant_a, actor_id=actor_id)
    open_conns = [0]
    tracked_factory = _make_tracked_factory(app_database_url, open_conns)
    repo2 = PostgresWorkbenchRepository(tracked_factory, actor_id=actor_id)
    connector2 = make_mock_connector(tenant_a, account_id, cap_time)
    svc2 = WorkbenchService(repository=repo2, connector=connector2)
    p_work = svc2.propose_service_revision(
        tenant_a, {"tenant_id": tenant_a, "id": pending_case_id}, employee,
        now=now, due_at=due, merchant_text=MERCHANT_TEXT, fields=_fields(("PARTNER",)),
    )
    svc2.submit_missing_input(tenant_a, p_work["id"], now=now, asset_waived=True)
    p_work, p_dec, p_nonce = svc2.request_decision_with_nonce(tenant_a, p_work["id"], now=now, expires_at=due)
    svc2.submit_decision(
        tenant_a, p_dec["id"], now=now, selected_option_id="approve",
        if_match_revision=p_dec["revision"], if_match_payload_hash=p_dec["payload_hash"],
        approved_by=employee, verified_actor_ref="emp:pending-1", nonce_id=p_nonce, idempotency_key=str(uuid.uuid4()),
    )
    waiting = svc2.run_worker_tick(tenant_a, p_work["id"], now=dispatch_now)
    assert waiting["status"] == "WAITING_EXTERNAL"
    assert waiting["waiting_external"]["waiting_reason"] == "KNOWN_PENDING"

    human = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    taken = svc2.take_over(
        tenant_a,
        case_id=pending_case_id,
        work_id=p_work["id"],
        new_owner=human,
        reason="人工確認渠道審核進度",
        now=(now_dt + timedelta(minutes=1)).isoformat(),
        at_takeover_snapshot={"price": 680, "note": "orig"},
    )
    assert taken["owner_revision"] == 1
    assert taken["work"]["waiting_external"]["responsible"] == human

    svc2_restarted = WorkbenchService(
        repository=PostgresWorkbenchRepository(tracked_factory, actor_id=actor_id), connector=connector2
    )
    restarted_status = svc2_restarted.get_work_status(tenant_a, p_work["id"])
    assert restarted_status["status"] == "WAITING_EXTERNAL"
    assert restarted_status["waiting_external"]["waiting_reason"] == "KNOWN_PENDING"
    assert restarted_status["waiting_external"]["responsible"] == human

    io_open_conns: list[int] = []

    def source_reader():
        io_open_conns.append(open_conns[0])
        return {"price": 720, "note": "orig"}

    ai_owner = {"actor_kind": "AI_AGENT", "actor_id": str(uuid.uuid4())}
    returned = svc2_restarted.return_to_ai(
        tenant_a,
        case_id=pending_case_id,
        work_id=p_work["id"],
        ai_owner=ai_owner,
        source_reader=source_reader,
        ai_proposal={"price": 680, "note": "ai-updated"},
        now=(now_dt + timedelta(minutes=2)).isoformat(),
    )
    assert io_open_conns == [0]
    assert returned["owner_revision"] == 2
    assert returned["conflicts"] == ("price",)
    assert returned["merged"] == {"price": 720, "note": "ai-updated"}
    assert svc2_restarted.assert_ai_reply_allowed(tenant_a, case_id=pending_case_id, request_owner_revision=2)
