"""FV1-EXECUTION 停止、分項彙整、證據條件與必要通知責任的 PostgreSQL 測試。"""
import hashlib
import uuid
from uuid import uuid4

import psycopg
import pytest

from db.repository import case_repository, db, execution_repository as tasks, full_v1, work_repository
from db.seeds import full_v1 as seed
from services.execution import engine

NOW = "2026-12-01T00:00:00+00:00"
HASH = hashlib.sha256(b"{}").hexdigest()


def _task(conn, tenant, work_id, key, *, channel=None, kind="ACTION", parent_task_id=None):
    task_id = str(uuid.uuid4())
    snap = {"channel": channel} if channel else {}
    tasks.create_execution_task(
        conn, tenant_id=tenant, task_id=task_id, work_id=work_id, kind=kind,
        parent_task_id=parent_task_id, operation="publication.update",
        business_key=key, request_hash=HASH, request_snapshot=snap,
        postcondition_version="v1", postcondition={},
    )
    return task_id


def test_stop_cancels_unsent_only_and_keeps_dispatched_for_reconcile(
    conn, tenant_a, case_factory, work_factory,
):
    work_id = work_factory(tenant_a, case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        unsent, sent = _task(conn, tenant_a, work_id, "k:unsent"), _task(conn, tenant_a, work_id, "k:sent")
        claimed = tasks.claim_new_task_for_dispatch(
            conn, tenant_id=tenant_a, task_id=sent, holder="w", now=NOW, lease_until="2026-12-01T00:00:30+00:00",
        )
        assert claimed["status"] == "EXECUTING"
    with db.tenant_transaction(conn, tenant_a):
        result = engine.stop_work(conn, tenant_id=tenant_a, work_id=work_id, reason="商家停止", now=NOW)
    assert result["cancelled"] == [unsent] and result["reconcile"] == [sent]
    with db.tenant_transaction(conn, tenant_a):
        assert tasks.get_execution_task(conn, tenant_id=tenant_a, task_id=unsent)["status"] == "CANCELLED"
        assert tasks.get_execution_task(conn, tenant_id=tenant_a, task_id=sent)["status"] == "EXECUTING"
        assert tasks.cancel_unsent_task(conn, tenant_id=tenant_a, task_id=sent) is None
        assert work_repository.get_work(conn, tenant_id=tenant_a, work_id=work_id)["status"] == "WAITING_EXTERNAL"


def test_partial_success_missing_evidence_and_notification_obligation_in_pg(
    admin_database_url, conn,
):
    namespace, actor = uuid4(), uuid4()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
    store = seed.ids(namespace, "north")
    tenant_id, case_id = store["store"], store["case"]
    work_id = str(uuid4())
    notif_id = str(uuid4())

    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor):
        conn.execute(
            "INSERT INTO source_account VALUES (%s, %s, %s, 'DIRECT')",
            (tenant_id, store["account"], store["source"]),
        )
        work_repository.create_work(
            conn, tenant_id=tenant_id, work_id=work_id, case_id=case_id,
            work_type="SERVICE_REVISION", objective="測試部分完成與通知責任",
            completion_contract_version="v1",
            completion_conditions=[{"condition_id": "channel_web_live", "description": "WEB live", "satisfied": False}],
            principal={"actor_kind": "EMPLOYEE", "actor_id": str(actor)},
            status="RUNNING",
        )
        group_id = _task(conn, tenant_id, work_id, f"group:{work_id}", kind="GROUP")
        web_id = _task(conn, tenant_id, work_id, f"pub:{work_id}:web", channel="WEB", parent_task_id=group_id)
        partner_id = _task(conn, tenant_id, work_id, f"pub:{work_id}:partner", channel="PARTNER", parent_task_id=group_id)
        # 即使 WEB 與 PARTNER 都 DONE，若沒有 CompletionEvidence 也不得 COMPLETED
        for tid in (web_id, partner_id):
            tasks.update_task_status(conn, tenant_id=tenant_id, task_id=tid, expected_revision=1, new_status="DONE")
        verifying = engine.aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=NOW)
        assert verifying["status"] == "VERIFYING"

        # 補齊 WEB 證據，但 PARTNER 失敗 -> PARTIAL（不結案）
        web_ev_id = str(uuid4())
        work_repository.create_completion_evidence(
            conn, tenant_id=tenant_id, evidence_id=web_ev_id, work_id=work_id, task_id=web_id,
            evidence_type="CHANNEL_PUBLICATION_READBACK", environment="MOCK", external_ref="web-1",
            source_account=store["account"], source_revision="r1", observed_at=NOW, verified_at=NOW,
            payload_hash="a" * 64, verifier_version="v1",
        )
        tasks.update_task_status(conn, tenant_id=tenant_id, task_id=partner_id, expected_revision=2, new_status="FAILED")
        partial = engine.aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=NOW)
        assert partial["status"] == "PARTIAL"
        assert tasks.get_execution_task(conn, tenant_id=tenant_id, task_id=group_id)["status"] == "PARTIAL"
        assert partial["partial_summary"]["completed_items"] == ["WEB"]
        assert partial["partial_summary"]["incomplete_items"][0]["item"] == "PARTNER"

    # 另一條全部子任務 DONE 但必要通知尚未 DELIVERED -> WAITING_EXTERNAL，送達後才 COMPLETED
    work2_id = str(uuid4())
    notif2_id = str(uuid4())
    with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor):
        work_repository.create_work(
            conn, tenant_id=tenant_id, work_id=work2_id, case_id=case_id,
            work_type="SERVICE_REVISION", objective="通知完成條件驗證",
            completion_contract_version="v1",
            completion_conditions=[{"condition_id": "channel_web_live", "description": "WEB live", "satisfied": False}],
            principal={"actor_kind": "EMPLOYEE", "actor_id": str(actor)},
            status="RUNNING",
        )
        t_id = _task(conn, tenant_id, work2_id, f"pub:{work2_id}:web", channel="WEB")
        tasks.update_task_status(conn, tenant_id=tenant_id, task_id=t_id, expected_revision=1, new_status="DONE")
        work_repository.create_completion_evidence(
            conn, tenant_id=tenant_id, evidence_id=str(uuid4()), work_id=work2_id, task_id=t_id,
            evidence_type="CHANNEL_PUBLICATION_READBACK", environment="MOCK", external_ref="web-2",
            source_account=store["account"], source_revision="r1", observed_at=NOW, verified_at=NOW,
            payload_hash="b" * 64, verifier_version="v1",
        )
        full_v1.queue_notification(
            conn, tenant_id=tenant_id, notification_id=notif2_id, work_id=work2_id,
            contract_version="v1", condition_id="voucher", required=True,
            business_key=f"notice:{work2_id}", channel="DIRECT", external_ref="receipt-2",
        )
        blocked_by_notif = engine.aggregate_work(conn, tenant_id=tenant_id, work_id=work2_id, now=NOW)
        assert blocked_by_notif["status"] == "WAITING_EXTERNAL"

        notif_ev_id = str(uuid4())
        work_repository.create_completion_evidence(
            conn, tenant_id=tenant_id, evidence_id=notif_ev_id, work_id=work2_id,
            evidence_type="NOTIFICATION_DELIVERED", environment="MOCK", external_ref="receipt-2",
            source_account=store["account"], source_revision="r1", observed_at=NOW, verified_at=NOW,
            payload_hash="c" * 64, verifier_version="v1",
        )
        conn.execute(
            "UPDATE notification_condition SET status = 'DELIVERED', evidence_id = %s WHERE tenant_id = %s AND id = %s",
            (notif_ev_id, tenant_id, notif2_id),
        )
        completed = engine.aggregate_work(conn, tenant_id=tenant_id, work_id=work2_id, now=NOW)
        assert completed["status"] == "COMPLETED"
        assert completed["completion_record"]["evidence_refs"]


def test_stop_blocks_worker_dispatch_for_cancelled_while_reconciling_sent_in_pg(
    admin_database_url, app_database_url,
):
    from datetime import datetime, timedelta, timezone

    from services.execution.worker import ExecutionWorker
    from services.workbench.repository import PostgresWorkbenchRepository
    from services.workbench.service import WorkbenchService
    from tests.db.full_v1_execution._helpers import (
        create_store_case,
        make_mock_connector,
        record_publication_capability,
        setup_store,
    )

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

    submit_calls: list[str] = []
    connector = make_mock_connector(tenant_a, account_id, cap_time)
    orig_submit = connector.submit_publication

    def counted_submit(*args, **kwargs):
        submit_calls.append(args[1])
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
            "channels": ["WEB", "PARTNER"],
        },
    )
    svc.submit_missing_input(tenant_a, work["id"], now=now, asset_waived=True)
    work, decision, nonce_id = svc.request_decision_with_nonce(tenant_a, work["id"], now=now, expires_at=due)
    svc.submit_decision(
        tenant_a, decision["id"], now=now, selected_option_id="approve",
        if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
        approved_by=employee, verified_actor_ref="emp:stop-1", nonce_id=nonce_id, idempotency_key=str(uuid4()),
    )

    task_rows = repo.list_tasks_for_work(tenant_a, work["id"])
    web_task = next(t for t in task_rows if t["kind"] == "ACTION" and t["request_snapshot"]["channel"] == "WEB")
    partner_task = next(t for t in task_rows if t["kind"] == "ACTION" and t["request_snapshot"]["channel"] == "PARTNER")

    worker = ExecutionWorker(repo.as_execution_storage(), connector)
    dispatched = worker.dispatch_task(tenant_a, web_task["id"], holder="w1", now=dispatch_now, aggregate=False)
    assert dispatched["outcome"] == "PENDING"
    assert submit_calls == [web_task["business_key"]]

    stopped = svc.stop_work(tenant_a, work["id"], reason="商家暫停尚未送出渠道", now=now)
    assert stopped["cancelled"] == [partner_task["id"]]
    assert stopped["reconcile"] == [web_task["id"]]
    assert stopped["work"]["status"] == "WAITING_EXTERNAL"

    blocked = worker.dispatch_task(tenant_a, partner_task["id"], holder="w1", now=now)
    assert blocked["outcome"] == "ALREADY_CANCELLED"
    assert submit_calls == [web_task["business_key"]]

    connector.advance_review(tenant_a, web_task["business_key"], "LIVE_VERIFIED")
    reconciled = worker.reconcile_task(
        tenant_a, web_task["id"], holder="w2", now=(now_dt + timedelta(minutes=1)).isoformat(),
    )
    assert reconciled["outcome"] == "SUCCEEDED"
    assert reconciled["work"]["status"] == "PARTIAL"
    assert reconciled["work"]["partial_summary"]["completed_items"] == ["WEB"]
    assert reconciled["work"]["partial_summary"]["incomplete_items"][0]["item"] == "PARTNER"
    assert repo.get_task(tenant_a, partner_task["id"])["status"] == "CANCELLED"
    assert len(repo.list_evidence_for_work(tenant_a, work["id"])) == 1
