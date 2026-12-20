"""FV1-EXECUTION inbox 去重/亂序/矛盾、UNKNOWN 逾期升級與排程重驗的 PostgreSQL 實測。"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from connectors.types import MerchantConsentState
from db.repository import case_repository, db, execution_repository, full_v1, work_repository
from db.seeds import full_v1 as seed
from services.authorization.errors import AuthorizationError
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

NOW = "2026-12-16T00:00:00+00:00"
HASH = hashlib.sha256(b'{"channel":"WEB"}').hexdigest()


def test_inbox_dedupe_conflict_stale_and_contradiction_in_pg(
    conn, tenant_a, case_factory, work_factory,
):
    work_id = work_factory(tenant_a, case_factory(tenant_a))
    task_id = str(uuid.uuid4())
    owner = {"actor_kind": "EMPLOYEE", "actor_id": str(uuid.uuid4())}

    with db.tenant_transaction(conn, tenant_a):
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_a, task_id=task_id, work_id=work_id, kind="ACTION",
            operation="publication.update", business_key=f"pub:{task_id}", request_hash=HASH,
            request_snapshot={"channel": "WEB"}, postcondition_version="v1", postcondition={},
            deadline="2026-12-16T01:00:00+00:00",
        )
        claimed = execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_a, task_id=task_id, holder="w1", now=NOW,
            lease_until="2026-12-16T00:00:30+00:00",
        )
        execution_repository.update_task_status(
            conn, tenant_id=tenant_a, task_id=task_id, expected_revision=claimed["revision"],
            new_status="UNKNOWN", fence_token=claimed["lease_fence_token"],
            next_run_at="2026-12-16T00:01:00+00:00",
        )
        execution_repository.release_lease(
            conn, tenant_id=tenant_a, task_id=task_id, fence_token=claimed["lease_fence_token"]
        )
        # UNKNOWN 逾期只建 Escalation，不可改為 FAILED
        escs1 = engine.check_overdue_deadlines(conn, tenant_id=tenant_a, now="2026-12-16T02:00:00+00:00", owner=owner)
        escs2 = engine.check_overdue_deadlines(conn, tenant_id=tenant_a, now="2026-12-16T02:05:00+00:00", owner=owner)
        assert len(escs1) == 1 and escs2 == []
        assert execution_repository.get_execution_task(conn, tenant_id=tenant_a, task_id=task_id)["status"] == "UNKNOWN"

        # 序列 2 到達 -> DONE + CompletionEvidence
        applied = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-2", producer="ota", outcome="CONFIRMED",
            external_ref="ota-ext-1", source_sequence=2, now="2026-12-16T02:10:00+00:00",
        )
        assert applied["applied"] and applied["work"]["status"] == "COMPLETED"

        # 同 event_id + 同 payload 重播 -> DUPLICATE no-op
        dup = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-2", producer="ota", outcome="CONFIRMED",
            external_ref="ota-ext-1", source_sequence=2, now="2026-12-16T02:11:00+00:00",
        )
        assert dup["inbox_outcome"] == "duplicate" and not dup["applied"]

        # 同 event_id + 不同 payload -> CONFLICT quarantined
        conf = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-2", producer="ota", outcome="FAILED",
            external_ref="ota-ext-1", source_sequence=2, now="2026-12-16T02:12:00+00:00",
        )
        assert conf["inbox_outcome"] == "conflict"
        assert conn.execute("SELECT count(*) FROM inbox_event_conflict WHERE tenant_id = %s", (tenant_a,)).fetchone()[0] == 1

        # 亂序舊序列 (sequence=1 <= 2) -> STALE
        stale = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-1", producer="ota", outcome="PENDING",
            external_ref="ota-ext-1", source_sequence=1, now="2026-12-16T02:13:00+00:00",
        )
        assert stale["classification"] == "STALE" and not stale["applied"]

        # 終態後矛盾事件 -> CONTRADICTION（不回退 DONE、保留原證據、觸發查核/Escalation）
        # 先把之前 UNKNOWN 逾期的 Escalation 解掉以觀察新的矛盾 Escalation
        work_repository.resolve_escalation(conn, tenant_id=tenant_a, escalation_id=escs1[0]["id"], resolution_ref="checked")
        contra = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-3", producer="ota", outcome="FAILED",
            external_ref="ota-ext-1", source_sequence=3, now="2026-12-16T02:14:00+00:00",
            escalation_owner=owner,
        )
        assert contra["classification"] == "CONTRADICTION" and contra["escalation_created"]
        assert work_repository.get_work(conn, tenant_id=tenant_a, work_id=work_id)["status"] == "COMPLETED"
        assert len(work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id)) == 1


def _create_approved_publication_work(
    *,
    app_database_url: str,
    tenant_id: str,
    case_id: str,
    actor_id: str,
    connector,
    now: str,
    due: str,
    channel: str = "WEB",
):
    merchant_text = "平日下午 60 分鐘茶席體驗，每人 680 元，最多 6 人，附中文導覽。"
    employee = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    svc = WorkbenchService(repository=repo, connector=connector)
    work = svc.propose_service_revision(
        tenant_id,
        {"tenant_id": tenant_id, "id": case_id},
        employee,
        now=now,
        due_at=due,
        merchant_text=merchant_text,
        fields={
            "name": "60 分鐘茶席",
            "content": merchant_text,
            "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
            "duration_minutes": 60,
            "capacity": 6,
            "available_times": "平日 14:00",
            "onsite_note": "中文導覽",
            "channels": [channel],
        },
    )
    svc.submit_missing_input(tenant_id, work["id"], now=now, asset_waived=True)
    work, decision, nonce_id = svc.request_decision_with_nonce(tenant_id, work["id"], now=now, expires_at=due)
    work = svc.submit_decision(
        tenant_id,
        decision["id"],
        now=now,
        selected_option_id="approve",
        if_match_revision=decision["revision"],
        if_match_payload_hash=decision["payload_hash"],
        approved_by=employee,
        verified_actor_ref=f"emp:{actor_id}",
        nonce_id=nonce_id,
        idempotency_key=str(uuid.uuid4()),
    )
    task = next(t for t in repo.list_tasks_for_work(tenant_id, work["id"]) if t["kind"] == "ACTION")
    return repo, svc, work, task


def _record_source_version(conn, *, tenant_id: str, account_id: str, source_id: str, version_id: str, revision: int, observed_at: str, usage: str = "ACTIVE", external_ref: str = "room-1", etag: str | None = None):
    rec = {
        "schema_version": "1.0",
        "tenant_id": tenant_id,
        "account": {"tenant_id": tenant_id, "id": account_id},
        "source": {"tenant_id": tenant_id, "id": source_id},
        "scope": {"tenant_id": tenant_id, "id": tenant_id},
        "external_ref": external_ref,
        "purpose": "QUOTE",
        "usage": usage,
        "observed_at": observed_at,
        "source_revision": etag or f"etag-{revision}",
    }
    full_v1.record_source(conn, rec, version_id=version_id, revision=revision, fragment_ref=f"frag-{revision}", confirmed=True)


def test_schedule_revalidates_source_version_and_owner_and_already_sent(
    admin_database_url, app_database_url,
):
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id, source_id = (
        ctx["tenant_id"], ctx["actor"], ctx["account_id"], ctx["source_id"]
    )
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=5)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t0 = (now_dt - timedelta(minutes=10)).isoformat()
    cap_t1 = (now_dt - timedelta(minutes=5)).isoformat()
    cap_t2 = (now_dt - timedelta(minutes=1)).isoformat()
    src_t1 = (now_dt - timedelta(minutes=8)).isoformat()
    src_t2 = (now_dt - timedelta(minutes=6)).isoformat()
    src_t3 = (now_dt - timedelta(minutes=4)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t0)
    ok_case = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id)
    sent_case = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id)
    repo, _svc, ok_work, ok_task = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id, case_id=ok_case,
        actor_id=actor_id, connector=connector, now=now, due=due, channel="WEB",
    )
    _repo_s, _svc_s, sent_work, sent_task = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id, case_id=sent_case,
        actor_id=actor_id, connector=connector, now=now, due=due, channel="PARTNER",
    )
    version_id = str(uuid.uuid4())

    with db.connect(app_database_url) as conn, full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        _record_source_version(conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id, version_id=version_id, revision=1, observed_at=src_t1)
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t0)
        conn.execute(
            "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
            (tenant_id, ok_work["id"], ok_task["id"], version_id, now),
        )
        conn.execute(
            "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
            (tenant_id, sent_work["id"], sent_task["id"], version_id, now),
        )
        claimed = execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_id, task_id=sent_task["id"], holder="prev", now=now,
            lease_until=(now_dt + timedelta(seconds=5)).isoformat(),
        )
        execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=sent_task["id"], expected_revision=claimed["revision"],
            new_status="UNKNOWN", fence_token=claimed["lease_fence_token"],
        )
        execution_repository.release_lease(
            conn, tenant_id=tenant_id, task_id=sent_task["id"], fence_token=claimed["lease_fence_token"]
        )

        # 情況 1：未送出項因來源改版/撤回被標 REASSESS，但已送出的 sent_task 仍走 RECONCILE
        _record_source_version(conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id, version_id=version_id, revision=2, observed_at=src_t2, usage="HISTORICAL_ONLY")
        decisions = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=exec_now)
        by_key = {d["business_key"]: d for d in decisions}
        assert by_key[ok_task["business_key"]]["action"] == "REASSESS"
        assert by_key[sent_task["business_key"]]["action"] == "RECONCILE"

        # 情況 2：來源恢復新版 ACTIVE，但人工接手使 owner_revision 落後 -> BLOCK(OWNER_REVISION_STALE)
        _record_source_version(conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id, version_id=version_id, revision=3, observed_at=src_t3, usage="ACTIVE")
        conn.execute(
            "UPDATE operation_schedule SET source_version_revision = 3 WHERE tenant_id = %s AND task_id = %s",
            (tenant_id, ok_task["id"]),
        )
        case_repository.take_over_ownership(
            conn, tenant_id=tenant_id, case_id=ok_case,
            new_owner={"actor_kind": "EMPLOYEE", "actor_id": actor_id},
        )
        decisions2 = engine.evaluate_due_schedules(
            conn, tenant_id=tenant_id, as_of=exec_now,
            escalation_owner={"actor_kind": "EMPLOYEE", "actor_id": actor_id},
        )
        by_key2 = {d["business_key"]: d for d in decisions2}
        assert by_key2[ok_task["business_key"]]["action"] == "BLOCK"
        assert "OWNER_REVISION_STALE" in by_key2[ok_task["business_key"]]["reasons"]
        assert by_key2[sent_task["business_key"]]["action"] == "RECONCILE"

        # 情況 3：capability_evidence 商家同意撤回 -> BLOCK(CAPABILITY_UNAVAILABLE)；恢復後通過
        conn.execute(
            "UPDATE execution_task SET owner_revision = 1 WHERE tenant_id = %s AND id = %s",
            (tenant_id, ok_task["id"]),
        )
        record_publication_capability(
            conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t1,
            merchant_consent=MerchantConsentState.WITHDRAWN,
        )
        decisions3 = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=exec_now)
        by_key3 = {d["business_key"]: d for d in decisions3}
        assert by_key3[ok_task["business_key"]]["action"] == "BLOCK"
        assert "CAPABILITY_UNAVAILABLE" in by_key3[ok_task["business_key"]]["reasons"]
        assert by_key3[sent_task["business_key"]]["action"] == "RECONCILE"

        record_publication_capability(
            conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t2,
            merchant_consent=MerchantConsentState.GRANTED,
        )
        decisions4 = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=exec_now)
        by_key4 = {d["business_key"]: d for d in decisions4}
        assert by_key4[ok_task["business_key"]]["action"] == "DISPATCH"


def test_capability_account_version_and_missing_evidence_fail_closed_to_worker_boundary(
    admin_database_url, app_database_url,
):
    """Finding 2 回歸：缺授權、缺能力證據、版本不符與雙帳號撤回皆在實際 ExecutionWorker 邊界阻擋派送。"""
    acc_b = str(uuid.uuid4())
    ctx = setup_store(admin_database_url, app_database_url, extra_accounts=(acc_b,))
    tenant_id, actor_id, acc_a, source_id = (
        ctx["tenant_id"], ctx["actor"], ctx["account_id"], ctx["source_id"]
    )
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=5)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    src_t = (now_dt - timedelta(minutes=10)).isoformat()
    t0 = (now_dt - timedelta(minutes=9)).isoformat()
    t1 = (now_dt - timedelta(minutes=7)).isoformat()
    t2 = (now_dt - timedelta(minutes=5)).isoformat()
    t3 = (now_dt - timedelta(minutes=1)).isoformat()

    # A) 缺 execution_authorization_id：evaluate_due_schedules / run_due_schedules / dispatch_task 均 fail-closed
    no_auth_case = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id)
    no_auth_work = str(uuid.uuid4())
    no_auth_task = str(uuid.uuid4())
    no_auth_ver = str(uuid.uuid4())
    conn_a = make_mock_connector(tenant_id, acc_a, t0)
    calls_a: list[str] = []
    orig_submit_a = conn_a.submit_publication
    conn_a.submit_publication = lambda *a, **kw: (calls_a.append(a[1]), orig_submit_a(*a, **kw))[1]  # type: ignore[method-assign]
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    worker_a = ExecutionWorker(repo.as_execution_storage(), conn_a)

    with repo.short_tx(tenant_id) as conn:
        _record_source_version(conn, tenant_id=tenant_id, account_id=acc_a, source_id=source_id, version_id=no_auth_ver, revision=1, observed_at=src_t, external_ref="no-auth")
        work_repository.create_work(
            conn, tenant_id=tenant_id, work_id=no_auth_work, case_id=no_auth_case,
            work_type="SERVICE_REVISION", objective="無授權測試",
            completion_contract_version="v1",
            completion_conditions=[{"condition_id": "c1", "description": "done", "satisfied": False}],
            principal={"actor_kind": "EMPLOYEE", "actor_id": actor_id}, status="RUNNING",
        )
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_id, task_id=no_auth_task, work_id=no_auth_work, kind="ACTION",
            operation="publication.update", business_key=f"noauth:{no_auth_task}", request_hash=HASH,
            request_snapshot={"channel": "WEB", "account": acc_a},
            postcondition_version="service-revision-publication-v1", postcondition={}, owner_revision=0,
        )
        conn.execute(
            "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
            (tenant_id, no_auth_work, no_auth_task, no_auth_ver, exec_now),
        )
        eval_no_auth = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=exec_now)
        by_tid = {d["task_id"]: d for d in eval_no_auth}
        assert by_tid[no_auth_task]["action"] == "BLOCK"
        assert "AUTHORIZATION_INVALID" in by_tid[no_auth_task]["reasons"]

    with pytest.raises(AuthorizationError):
        worker_a.dispatch_task(tenant_id, no_auth_task, holder="w1", now=exec_now)
    sched_no_auth = worker_a.run_due_schedules(tenant_id, as_of=exec_now, holder="sched", now=exec_now)
    assert next(r for r in sched_no_auth if r["task_id"] == no_auth_task)["action"] == "BLOCK"
    assert calls_a == []
    assert repo.get_task(tenant_id, no_auth_task)["status"] == "NEW"

    # 將 no_auth_task 排程取消，避免干擾後續案例
    with repo.short_tx(tenant_id) as conn:
        conn.execute("UPDATE operation_schedule SET state = 'CANCELLED' WHERE tenant_id = %s AND task_id = %s", (tenant_id, no_auth_task))

    # B) 合法授權但缺 capability_evidence -> 全部入口皆阻擋（CAPABILITY_UNAVAILABLE）
    case_a = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id)
    _repo_a, svc_a, work_a, task_a = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id, case_id=case_a,
        actor_id=actor_id, connector=conn_a, now=now, due=due, channel="WEB",
    )
    ver_a = str(uuid.uuid4())
    with repo.short_tx(tenant_id) as conn:
        _record_source_version(conn, tenant_id=tenant_id, account_id=acc_a, source_id=source_id, version_id=ver_a, revision=1, observed_at=src_t, external_ref="acct-a")
        conn.execute(
            "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
            (tenant_id, work_a["id"], task_a["id"], ver_a, exec_now),
        )
        ev_missing = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=exec_now)
        assert ev_missing[0]["action"] == "BLOCK"
        assert "CAPABILITY_UNAVAILABLE" in ev_missing[0]["reasons"]

    assert worker_a.dispatch_task(tenant_id, task_a["id"], holder="w1", now=exec_now)["outcome"] == "BLOCKED_CAPABILITY"
    assert worker_a.run_due_schedules(tenant_id, as_of=exec_now, holder="sched", now=exec_now)[0]["action"] == "BLOCK"
    assert svc_a.run_worker_tick(tenant_id, work_a["id"], now=exec_now)["status"] == "RUNNING"
    assert calls_a == []
    assert repo.get_task(tenant_id, task_a["id"])["status"] == "NEW"

    # C) 只有其他契約版本的 GRANTED 證據 -> 仍不可放行
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(
            conn, tenant_id=tenant_id, account_id=acc_a, checked_at=t0,
            contract_version="other-v99", merchant_consent=MerchantConsentState.GRANTED,
        )
    assert worker_a.dispatch_task(tenant_id, task_a["id"], holder="w1", now=exec_now)["outcome"] == "BLOCKED_CAPABILITY"
    assert calls_a == []

    # D) 雙帳號隔離：A 先 GRANTED 後 WITHDRAWN，B 較新 GRANTED -> A 仍阻擋、B 合法派送、A 補新 GRANTED 後才派送
    conn_b = make_mock_connector(tenant_id, acc_b, t2)
    calls_b: list[str] = []
    orig_submit_b = conn_b.submit_publication
    conn_b.submit_publication = lambda *a, **kw: (calls_b.append(a[1]), orig_submit_b(*a, **kw))[1]  # type: ignore[method-assign]
    worker_b = ExecutionWorker(repo.as_execution_storage(), conn_b)

    case_b = create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id)
    _repo_b, _svc_b, work_b, task_b = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id, case_id=case_b,
        actor_id=actor_id, connector=conn_b, now=now, due=due, channel="WEB",
    )
    ver_b = str(uuid.uuid4())
    with repo.short_tx(tenant_id) as conn:
        _record_source_version(conn, tenant_id=tenant_id, account_id=acc_b, source_id=source_id, version_id=ver_b, revision=1, observed_at=src_t, external_ref="acct-b")
        conn.execute(
            "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
            (tenant_id, work_b["id"], task_b["id"], ver_b, exec_now),
        )
        record_publication_capability(conn, tenant_id=tenant_id, account_id=acc_a, checked_at=t0, merchant_consent=MerchantConsentState.GRANTED)
        record_publication_capability(conn, tenant_id=tenant_id, account_id=acc_a, checked_at=t1, merchant_consent=MerchantConsentState.WITHDRAWN)
        record_publication_capability(conn, tenant_id=tenant_id, account_id=acc_b, checked_at=t2, merchant_consent=MerchantConsentState.GRANTED)

    assert worker_a.dispatch_task(tenant_id, task_a["id"], holder="w1", now=exec_now)["outcome"] == "BLOCKED_CAPABILITY"
    assert svc_a.run_worker_tick(tenant_id, work_a["id"], now=exec_now)["status"] == "RUNNING"
    assert calls_a == []
    assert repo.get_task(tenant_id, task_a["id"])["status"] == "NEW"

    # B 的任務經實際 worker 邊界合法派送並查核完成（避免 worker_a 誤用帳號 A 的 connector 查核帳號 B）
    res_b = worker_b.dispatch_task(tenant_id, task_b["id"], holder="w-b", now=exec_now)
    assert res_b["outcome"] == "PENDING"
    assert calls_b == [task_b["business_key"]]
    assert repo.get_task(tenant_id, task_b["id"])["status"] == "WAITING"
    assert calls_a == []
    conn_b.advance_review(tenant_id, task_b["business_key"], "LIVE_VERIFIED")
    done_b = worker_b.reconcile_task(tenant_id, task_b["id"], holder="w-b", now=(now_dt + timedelta(seconds=10)).isoformat())
    assert done_b["outcome"] == "SUCCEEDED"
    assert done_b["work"]["status"] == "COMPLETED"

    # A 補回較新 GRANTED 後，經實際 worker 合法派送成功
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=acc_a, checked_at=t3, merchant_consent=MerchantConsentState.GRANTED)
    res_a = worker_a.run_due_schedules(tenant_id, as_of=exec_now, holder="w-a", now=exec_now)
    entry_a = next(r for r in res_a if r["task_id"] == task_a["id"])
    assert entry_a["action"] == "DISPATCH"
    assert calls_a == [task_a["business_key"]]
    assert repo.get_task(tenant_id, task_a["id"])["status"] == "WAITING"


def test_dispatch_gate_blocks_undue_and_post_revalidation_source_change_across_entrypoints_in_pg(
    admin_database_url, app_database_url,
):
    """Finding 1 回歸（PG）：未到期、重驗後改版、一般 tick 與到期合法派送各入口皆於共同 TX1 守護；已送出只查核。"""
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id, source_id = (
        ctx["tenant_id"], ctx["actor"], ctx["account_id"], ctx["source_id"]
    )
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=5)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    future_due = "2099-01-01T00:00:00+00:00"
    src_t1 = (now_dt - timedelta(minutes=10)).isoformat()
    src_t2 = (now_dt - timedelta(minutes=5)).isoformat()
    src_t3 = (now_dt - timedelta(minutes=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    submit_calls: list[str] = []
    reconcile_calls: list[str] = []
    orig_submit = connector.submit_publication
    orig_reconcile = connector.reconcile
    connector.submit_publication = lambda *a, **kw: (submit_calls.append(a[1]), orig_submit(*a, **kw))[1]  # type: ignore[method-assign]
    connector.reconcile = lambda *a, **kw: (reconcile_calls.append(a[1]), orig_reconcile(*a, **kw))[1]  # type: ignore[method-assign]

    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    worker = ExecutionWorker(repo.as_execution_storage(), connector)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)

    # 1) 未到期 next_run_at：run_worker_tick / dispatch_task / claim_unsent_task_for_dispatch 全擋
    _, svc1, w1, t1 = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due, channel="WEB",
    )
    with repo.short_tx(tenant_id) as conn:
        conn.execute("UPDATE execution_task SET next_run_at = %s WHERE tenant_id = %s AND id = %s", (future_due, tenant_id, t1["id"]))
        assert execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_id, task_id=t1["id"], holder="raw", now=exec_now,
            lease_until=(now_dt + timedelta(seconds=35)).isoformat(),
        ) is None
    assert svc1.run_worker_tick(tenant_id, w1["id"], now=exec_now)["status"] == "RUNNING"
    assert worker.dispatch_task(tenant_id, t1["id"], holder="w1", now=exec_now)["outcome"] == "NOT_DUE"
    assert submit_calls == []
    assert repo.get_task(tenant_id, t1["id"])["status"] == "NEW"

    # 2) 未到期 operation_schedule.due_at（next_run_at IS NULL）：所有入口全擋
    _, svc2, w2, t2 = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due, channel="WEB",
    )
    ver_id = str(uuid.uuid4())
    with repo.short_tx(tenant_id) as conn:
        _record_source_version(conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id, version_id=ver_id, revision=1, observed_at=src_t1)
        conn.execute(
            "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
            (tenant_id, w2["id"], t2["id"], ver_id, future_due),
        )
        assert execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_id, task_id=t2["id"], holder="raw", now=exec_now,
            lease_until=(now_dt + timedelta(seconds=35)).isoformat(),
        ) is None
    assert svc2.run_worker_tick(tenant_id, w2["id"], now=exec_now)["status"] == "RUNNING"
    assert worker.dispatch_task(tenant_id, t2["id"], holder="w1", now=exec_now)["outcome"] == "NOT_DUE"
    assert worker.run_due_schedules(tenant_id, as_of=exec_now, holder="sched", now=exec_now) == []
    assert submit_calls == []
    assert repo.get_task(tenant_id, t2["id"])["status"] == "NEW"

    # 3) 重驗後改版（TOCTOU）：先 evaluate_due_schedules 回 DISPATCH，隨後另一交易寫入 HISTORICAL_ONLY rev 2，所有入口必攔截
    with repo.short_tx(tenant_id) as conn:
        conn.execute("UPDATE operation_schedule SET due_at = %s WHERE tenant_id = %s AND task_id = %s", (exec_now, tenant_id, t2["id"]))
        first_eval = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=exec_now)
        assert next(d for d in first_eval if d["task_id"] == t2["id"])["action"] == "DISPATCH"

    with db.connect(app_database_url) as other_conn, full_v1.store_transaction(other_conn, tenant_id=tenant_id, actor_id=actor_id):
        _record_source_version(other_conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id, version_id=ver_id, revision=2, observed_at=src_t2, usage="HISTORICAL_ONLY")

    with repo.short_tx(tenant_id) as conn:
        assert execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_id, task_id=t2["id"], holder="raw", now=exec_now,
            lease_until=(now_dt + timedelta(seconds=35)).isoformat(),
        ) is None
    assert worker.dispatch_task(tenant_id, t2["id"], holder="w1", now=exec_now)["action"] == "REASSESS"
    assert svc2.run_worker_tick(tenant_id, w2["id"], now=exec_now)["status"] == "RUNNING"
    sched_after_change = worker.run_due_schedules(tenant_id, as_of=exec_now, holder="sched", now=exec_now)
    assert next(r for r in sched_after_change if r["task_id"] == t2["id"])["action"] == "REASSESS"
    assert submit_calls == []
    assert repo.get_task(tenant_id, t2["id"])["status"] == "NEW"

    # 4) 已送出任務在來源改版後仍只走唯讀 RECONCILE
    _, svc3, w3, t3 = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due, channel="PARTNER",
    )
    first_send = worker.dispatch_task(tenant_id, t3["id"], holder="w3", now=exec_now)
    assert first_send["outcome"] == "PENDING"
    assert submit_calls == [t3["business_key"]]
    with repo.short_tx(tenant_id) as conn:
        conn.execute(
            "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'PENDING')",
            (tenant_id, w3["id"], t3["id"], ver_id, exec_now),
        )
    sched_sent = worker.run_due_schedules(tenant_id, as_of=exec_now, holder="sched", now=exec_now)
    assert next(r for r in sched_sent if r["task_id"] == t3["id"])["action"] == "RECONCILE"
    assert submit_calls == [t3["business_key"]]
    assert reconcile_calls == [t3["business_key"]]

    # 5) 來源切至最新 ACTIVE rev 3 且到期後，才合法派送並可查核完成
    with repo.short_tx(tenant_id) as conn:
        _record_source_version(conn, tenant_id=tenant_id, account_id=account_id, source_id=source_id, version_id=ver_id, revision=3, observed_at=src_t3, usage="ACTIVE")
        conn.execute(
            "UPDATE operation_schedule SET source_version_revision = 3, due_at = %s WHERE tenant_id = %s AND task_id = %s",
            (exec_now, tenant_id, t2["id"]),
        )
    dispatched = worker.run_due_schedules(tenant_id, as_of=exec_now, holder="sched", now=exec_now)
    entry2 = next(r for r in dispatched if r["task_id"] == t2["id"])
    assert entry2["action"] == "DISPATCH"
    assert t2["business_key"] in submit_calls
    assert repo.get_task(tenant_id, t2["id"])["status"] == "WAITING"

    connector.advance_review(tenant_id, t2["business_key"], "LIVE_VERIFIED")
    completed = svc2.run_worker_tick(tenant_id, w2["id"], now=(now_dt + timedelta(minutes=1)).isoformat())
    assert completed["status"] == "COMPLETED"
    assert len(repo.list_evidence_for_work(tenant_id, w2["id"])) == 1
