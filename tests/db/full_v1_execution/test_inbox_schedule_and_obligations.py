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
    acct_id = str(uuid.uuid4())
    wrong_acct_id = str(uuid.uuid4())

    with db.tenant_transaction(conn, tenant_a):
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_a, task_id=task_id, work_id=work_id, kind="ACTION",
            operation="publication.update", business_key=f"pub:{task_id}", request_hash=HASH,
            request_snapshot={"channel": "WEB", "account": acct_id, "resource_revision": 1},
            postcondition_version="v1", postcondition={"channel_live_with_evidence": True},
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

        # 1) 缺 external_ref / 帳號 / 版本 / 上架狀態的 CONFIRMED -> NEEDS_VERIFICATION、0 證據、保留查核
        inc = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-incomplete", producer="ota", outcome="CONFIRMED",
            external_ref=None, source_sequence=1, now="2026-12-16T02:06:00+00:00",
        )
        assert not inc["applied"] and inc["classification"] == "NEEDS_VERIFICATION"
        assert "MISSING_EXTERNAL_REF" in inc["verification_reasons"]
        assert "MISSING_SOURCE_ACCOUNT" in inc["verification_reasons"]
        assert "MISSING_SOURCE_REVISION" in inc["verification_reasons"]
        assert "MISSING_OR_INVALID_SALES_STATE" in inc["verification_reasons"]
        assert execution_repository.get_execution_task(conn, tenant_id=tenant_a, task_id=task_id)["status"] == "UNKNOWN"
        assert work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id) == []

        # 缺值重播 -> DUPLICATE，仍不得結案
        inc_dup = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-incomplete", producer="ota", outcome="CONFIRMED",
            external_ref=None, source_sequence=1, now="2026-12-16T02:06:30+00:00",
        )
        assert inc_dup["inbox_outcome"] == "duplicate" and not inc_dup["applied"]
        assert work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id) == []

        # 2) 錯帳號（帶高序號 99 不得污染 last_applied_event_sequence）
        bad_acc = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-wrong-acct", producer="ota", outcome="CONFIRMED",
            connector_account_id=wrong_acct_id, environment="MOCK",
            external_ref="ota-listing-1", source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="WEB",
            source_sequence=99, now="2026-12-16T02:07:00+00:00",
        )
        assert not bad_acc["applied"] and bad_acc["classification"] == "NEEDS_VERIFICATION"
        assert "SOURCE_ACCOUNT_MISMATCH" in bad_acc["verification_reasons"]
        assert work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id) == []

        # 3) 錯環境（tenant_a 為 TEST/MOCK，傳 SANDBOX）
        bad_env = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-wrong-env", producer="ota", outcome="CONFIRMED",
            connector_account_id=acct_id, environment="SANDBOX",
            external_ref="ota-listing-1", source_revision="1",
            observed_sales_state="LIVE_VERIFIED", channel="WEB",
            source_sequence=2, now="2026-12-16T02:07:30+00:00",
        )
        assert not bad_env["applied"] and bad_env["classification"] == "NEEDS_VERIFICATION"
        assert "ENVIRONMENT_MISMATCH" in bad_env["verification_reasons"]

        # 4) 錯版本（期望 1，收到 999）
        bad_rev = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-wrong-rev", producer="ota", outcome="CONFIRMED",
            connector_account_id=acct_id, environment="MOCK",
            external_ref="ota-listing-1", source_revision="999",
            observed_sales_state="LIVE_VERIFIED", channel="WEB",
            source_sequence=2, now="2026-12-16T02:08:00+00:00",
        )
        assert not bad_rev["applied"] and bad_rev["classification"] == "NEEDS_VERIFICATION"
        assert "SOURCE_REVISION_MISMATCH" in bad_rev["verification_reasons"]

        # 5) 非上架狀態（SUBMITTED）
        bad_state = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-not-live", producer="ota", outcome="CONFIRMED",
            connector_account_id=acct_id, environment="MOCK",
            external_ref="ota-listing-1", source_revision="1",
            observed_sales_state="SUBMITTED", channel="WEB",
            source_sequence=2, now="2026-12-16T02:08:30+00:00",
        )
        assert not bad_state["applied"] and bad_state["classification"] == "NEEDS_VERIFICATION"
        assert "MISSING_OR_INVALID_SALES_STATE" in bad_state["verification_reasons"]
        assert work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id) == []

        # 5b) 無效 listing_id 型別（空物件、陣列、布林，含高序號 98）-> NEEDS_VERIFICATION、0 證據、不推進序號
        for idx, bad_id in enumerate(({}, [], True, False)):
            r_bad_id = engine.process_inbound_event(
                conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
                source_event_id=f"evt-bad-id-{idx}", producer="ota", outcome="CONFIRMED",
                connector_account_id=acct_id, environment="MOCK",
                external_ref=None, source_revision="1", observed_sales_state="LIVE_VERIFIED",
                observed_payload={"listing_id": bad_id},
                channel="WEB", source_sequence=98, now=f"2026-12-16T02:09:{10 + idx:02d}+00:00",
            )
            assert not r_bad_id["applied"] and r_bad_id["classification"] == "NEEDS_VERIFICATION"
            assert "INVALID_LISTING_ID" in r_bad_id["verification_reasons"]
            assert execution_repository.get_execution_task(conn, tenant_id=tenant_a, task_id=task_id)["status"] == "UNKNOWN"
            assert work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id) == []

        # 6) 序列 2 合法讀回到達（listing_id 透過 observed_payload 提供）-> DONE + CompletionEvidence + COMPLETED
        valid_kwargs = dict(
            tenant_id=tenant_a, task_id=task_id, source_event_id="evt-2", producer="ota",
            outcome="CONFIRMED", connector_account_id=acct_id, environment="MOCK",
            external_ref=None, source_revision="1",
            observed_sales_state="LIVE_VERIFIED",
            observed_payload={"listing_id": "ota-listing-1"},
            channel="WEB", source_sequence=2,
        )
        applied = engine.process_inbound_event(
            conn, event_id=str(uuid.uuid4()), now="2026-12-16T02:10:00+00:00", **valid_kwargs
        )
        assert applied["applied"] and applied["work"]["status"] == "COMPLETED"
        evs = work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id)
        assert len(evs) == 1
        assert evs[0]["source_account"] == acct_id
        assert evs[0]["environment"] == "MOCK"
        assert evs[0]["external_ref"] == "ota-listing-1"
        assert evs[0]["source_revision"] == "1"

        # 同 source_event_id + 同 payload 重播 -> DUPLICATE no-op
        dup = engine.process_inbound_event(
            conn, event_id=str(uuid.uuid4()), now="2026-12-16T02:11:00+00:00", **valid_kwargs
        )
        assert dup["inbox_outcome"] == "duplicate" and not dup["applied"]

        # 同 source_event_id + 不同 payload -> CONFLICT quarantined
        conf = engine.process_inbound_event(
            conn, event_id=str(uuid.uuid4()), now="2026-12-16T02:12:00+00:00",
            **{**valid_kwargs, "outcome": "FAILED"},
        )
        assert conf["inbox_outcome"] == "conflict"
        assert conn.execute("SELECT count(*) FROM inbox_event_conflict WHERE tenant_id = %s", (tenant_a,)).fetchone()[0] == 1

        # 亂序舊序列 (sequence=1 <= 2) -> STALE
        stale = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-1", producer="ota", outcome="PENDING",
            connector_account_id=acct_id, environment="MOCK",
            external_ref="ota-listing-1", source_sequence=1, now="2026-12-16T02:13:00+00:00",
        )
        assert stale["classification"] == "STALE" and not stale["applied"]

        # 終態後矛盾事件 -> CONTRADICTION（不回退 DONE、保留原證據、觸發查核/Escalation）
        work_repository.resolve_escalation(conn, tenant_id=tenant_a, escalation_id=escs1[0]["id"], resolution_ref="checked")
        contra = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
            source_event_id="evt-3", producer="ota", outcome="FAILED",
            connector_account_id=acct_id, environment="MOCK",
            external_ref="ota-listing-1", source_sequence=3, now="2026-12-16T02:14:00+00:00",
            escalation_owner=owner,
        )
        assert contra["classification"] == "CONTRADICTION" and contra["escalation_created"]
        assert work_repository.get_work(conn, tenant_id=tenant_a, work_id=work_id)["status"] == "COMPLETED"
        assert len(work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id)) == 1


def test_invalid_stored_completion_evidence_keeps_work_verifying_in_pg(
    conn, tenant_a, case_factory, work_factory,
):
    """Finding 2 回歸（PG）：aggregate_work 必須核對證據內容（帳號/環境/版號/非 inbox ref）。"""
    work_id = work_factory(tenant_a, case_factory(tenant_a))
    task_id = str(uuid.uuid4())
    acct_id = str(uuid.uuid4())
    with db.tenant_transaction(conn, tenant_a):
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_a, task_id=task_id, work_id=work_id, kind="ACTION",
            operation="publication.update", business_key=f"pub:{task_id}", request_hash=HASH,
            request_snapshot={"channel": "WEB", "account": acct_id, "resource_revision": 2},
            postcondition_version="v1", postcondition={"channel_live_with_evidence": True},
        )
        execution_repository.update_task_status(
            conn, tenant_id=tenant_a, task_id=task_id, expected_revision=1, new_status="DONE"
        )
        # 寫入錯帳號 + 錯版號 + inbox 偽造 ref 的證據 -> aggregate 仍維持 VERIFYING
        work_repository.create_completion_evidence(
            conn, tenant_id=tenant_a, evidence_id=str(uuid.uuid4()), work_id=work_id, task_id=task_id,
            evidence_type="CHANNEL_PUBLICATION_READBACK", source_account=str(uuid.uuid4()),
            environment="MOCK", external_ref="inbox:fake", source_revision="1",
            observed_at=NOW, verified_at=NOW, payload_hash="a" * 64, verifier_version="v1",
        )
        assert engine.aggregate_work(conn, tenant_id=tenant_a, work_id=work_id, now=NOW)["status"] == "VERIFYING"

        # 寫入合法帳號/環境/版號但為字串化空物件/陣列/布林 external_ref -> aggregate 仍維持 VERIFYING
        for bad_ref in ("{}", "[]", "True", "False"):
            work_repository.create_completion_evidence(
                conn, tenant_id=tenant_a, evidence_id=str(uuid.uuid4()), work_id=work_id, task_id=task_id,
                evidence_type="CHANNEL_PUBLICATION_READBACK", source_account=acct_id,
                environment="MOCK", external_ref=bad_ref, source_revision="2",
                observed_at=NOW, verified_at=NOW, payload_hash="a" * 64, verifier_version="v1",
            )
            assert engine.aggregate_work(conn, tenant_id=tenant_a, work_id=work_id, now=NOW)["status"] == "VERIFYING"

        # 補齊合法讀回證據後才 COMPLETED
        good_ev_id = str(uuid.uuid4())
        work_repository.create_completion_evidence(
            conn, tenant_id=tenant_a, evidence_id=good_ev_id, work_id=work_id, task_id=task_id,
            evidence_type="CHANNEL_PUBLICATION_READBACK", source_account=acct_id,
            environment="MOCK", external_ref="ota-real-listing-2", source_revision="2",
            observed_at=NOW, verified_at=NOW, payload_hash="b" * 64, verifier_version="v1",
        )
        done = engine.aggregate_work(conn, tenant_id=tenant_a, work_id=work_id, now=NOW)
        assert done["status"] == "COMPLETED"
        assert [r["id"] for r in done["completion_record"]["evidence_refs"]] == [good_ev_id]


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

    # 情況 3：接手後舊 ExecutionAuthorization 的 payload 仍綁 owner_revision=0，
    # 唯讀閘道必須繼續 BLOCK；不能為了讓舊 Work 派送而直接改 task revision。
    # 商家需要重新走正式決策，新的 Work/approval/authorization 才會綁定 revision=1。
    _replacement_repo, _replacement_svc, replacement_work, replacement_task = _create_approved_publication_work(
        app_database_url=app_database_url, tenant_id=tenant_id, case_id=ok_case,
        actor_id=actor_id, connector=connector, now=now, due=due, channel="WEB",
    )
    assert replacement_task["owner_revision"] == 1

    with db.connect(app_database_url) as conn, full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
        old_auth = conn.execute(
            """
            SELECT approval.approved_payload->>'owner_revision'
            FROM execution_authorization AS execution_auth
            JOIN approval_record approval
              ON approval.tenant_id = execution_auth.tenant_id
             AND approval.id = (execution_auth.approval_refs->0->>'id')::uuid
            WHERE execution_auth.tenant_id = %s AND execution_auth.work_id = %s
            """,
            (tenant_id, ok_work["id"]),
        ).fetchone()
        assert old_auth is not None and old_auth[0] == "0"
        replacement_auth = conn.execute(
            """
            SELECT approval.approved_payload->>'owner_revision'
            FROM execution_authorization AS execution_auth
            JOIN approval_record approval
              ON approval.tenant_id = execution_auth.tenant_id
             AND approval.id = (execution_auth.approval_refs->0->>'id')::uuid
            WHERE execution_auth.tenant_id = %s AND execution_auth.work_id = %s
            """,
            (tenant_id, replacement_work["id"]),
        ).fetchone()
        assert replacement_auth is not None and replacement_auth[0] == "1"
        conn.execute(
            "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 3, %s, 'SCHEDULED')",
            (tenant_id, replacement_work["id"], replacement_task["id"], version_id, now),
        )

        # capability_evidence 商家同意撤回時，舊授權仍因 owner revision 而 BLOCK；
        # 重新核准的授權另因 capability 而 BLOCK，兩者均不能被派送。
        record_publication_capability(
            conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t1,
            merchant_consent=MerchantConsentState.WITHDRAWN,
        )
        decisions3 = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=exec_now)
        by_key3 = {d["business_key"]: d for d in decisions3}
        assert by_key3[ok_task["business_key"]]["action"] == "BLOCK"
        assert "OWNER_REVISION_STALE" in by_key3[ok_task["business_key"]]["reasons"]
        assert by_key3[replacement_task["business_key"]]["action"] == "BLOCK"
        assert "CAPABILITY_UNAVAILABLE" in by_key3[replacement_task["business_key"]]["reasons"]
        assert by_key3[sent_task["business_key"]]["action"] == "RECONCILE"

        record_publication_capability(
            conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t2,
            merchant_consent=MerchantConsentState.GRANTED,
        )
        decisions4 = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=exec_now)
        by_key4 = {d["business_key"]: d for d in decisions4}
        assert by_key4[ok_task["business_key"]]["action"] == "BLOCK"
        assert "OWNER_REVISION_STALE" in by_key4[ok_task["business_key"]]["reasons"]
        assert by_key4[replacement_task["business_key"]]["action"] == "DISPATCH"
        old_task_state = conn.execute(
            """
            SELECT status, lease_holder, lease_fence_token, authorization_use_id
            FROM execution_task WHERE tenant_id = %s AND id = %s
            """,
            (tenant_id, ok_task["id"]),
        ).fetchone()
        old_attempts = conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s",
            (tenant_id, ok_task["id"]),
        ).fetchone()[0]
        assert old_task_state == ("NEW", None, None, None)
        assert old_attempts == 0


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
    reconcile_calls_a: list[str] = []
    orig_submit_a = conn_a.submit_publication
    orig_reconcile_a = conn_a.reconcile
    conn_a.submit_publication = lambda *a, **kw: (calls_a.append(a[1]), orig_submit_a(*a, **kw))[1]  # type: ignore[method-assign]
    conn_a.reconcile = lambda *a, **kw: (reconcile_calls_a.append(a[1]), orig_reconcile_a(*a, **kw))[1]  # type: ignore[method-assign]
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
    reconcile_calls_b: list[str] = []
    orig_submit_b = conn_b.submit_publication
    orig_reconcile_b = conn_b.reconcile
    conn_b.submit_publication = lambda *a, **kw: (calls_b.append(a[1]), orig_submit_b(*a, **kw))[1]  # type: ignore[method-assign]
    conn_b.reconcile = lambda *a, **kw: (reconcile_calls_b.append(a[1]), orig_reconcile_b(*a, **kw))[1]  # type: ignore[method-assign]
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

    # 77264aee Finding 1 回歸：A 撤回 B 有效時，worker_a 跑全租戶排程與直接指定 B 皆不得用 A 寫入、消耗授權或搶 B lease
    sched_by_a = worker_a.run_due_schedules(tenant_id, as_of=exec_now, holder="w-a-sched", now=exec_now)
    entry_b_from_a = next(r for r in sched_by_a if r["task_id"] == task_b["id"])
    assert entry_b_from_a["action"] == "BLOCK"
    assert "CONNECTOR_ACCOUNT_MISMATCH" in entry_b_from_a["reasons"]
    # 驗證已移除替代 I/O 參數 dispatcher=/reconciler=（011997a 獨審 Finding 1）
    with pytest.raises(TypeError):
        ExecutionWorker(
            repo.as_execution_storage(),
            conn_a,
            dispatcher=lambda task, now: conn_b.submit_publication(tenant_id, task["business_key"], "WEB", "1", now),
        )
    with pytest.raises(TypeError):
        ExecutionWorker(
            repo.as_execution_storage(),
            conn_a,
            reconciler=lambda task, token, now: conn_b.reconcile(tenant_id, task["business_key"], token, now),
        )
    assert calls_a == [] and reconcile_calls_a == [] and calls_b == []

    # 驗證 connector_resolver 錯路由至 A 亦在消耗授權與 claim 前拒絕任務 B
    bad_router_a = ExecutionWorker(
        repo.as_execution_storage(), conn_b, connector_resolver=lambda _t, _tk: conn_a
    )
    bad_route_res = bad_router_a.dispatch_task(tenant_id, task_b["id"], holder="w-bad-route", now=exec_now)
    assert bad_route_res["action"] == "BLOCK"
    assert bad_route_res["outcome"] == "CONNECTOR_MISMATCH"
    assert "CONNECTOR_ACCOUNT_MISMATCH" in bad_route_res["reasons"]
    assert calls_a == [] and reconcile_calls_a == [] and calls_b == []

    direct_b_from_a = worker_a.dispatch_task(tenant_id, task_b["id"], holder="w-a-direct", now=exec_now)
    assert direct_b_from_a["action"] == "BLOCK"
    assert direct_b_from_a["outcome"] == "CONNECTOR_MISMATCH"
    assert calls_a == [] and reconcile_calls_a == [] and calls_b == []
    assert repo.get_task(tenant_id, task_b["id"])["status"] == "NEW"
    with repo.short_tx(tenant_id) as conn:
        b_row = conn.execute(
            "SELECT status, lease_holder, lease_fence_token, authorization_use_id FROM execution_task WHERE tenant_id = %s AND id = %s",
            (tenant_id, task_b["id"]),
        ).fetchone()
        b_attempts = conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s",
            (tenant_id, task_b["id"]),
        ).fetchone()[0]
        b_dispatch_events = conn.execute(
            "SELECT count(*) FROM work_event WHERE tenant_id = %s AND work_id = %s AND event_type = 'execution.dispatch_started'",
            (tenant_id, work_b["id"]),
        ).fetchone()[0]
        b_dispatch_outbox = conn.execute(
            "SELECT count(*) FROM outbox_event WHERE tenant_id = %s AND aggregate_id = %s AND event_type = 'execution.dispatch_started'",
            (tenant_id, task_b["id"]),
        ).fetchone()[0]
    assert b_row == ("NEW", None, None, None)
    assert b_attempts == 0 and b_dispatch_events == 0 and b_dispatch_outbox == 0

    # B 的任務經實際 worker_b 正常派送一次
    res_b = worker_b.dispatch_task(tenant_id, task_b["id"], holder="w-b", now=exec_now)
    assert res_b["outcome"] == "PENDING"
    assert calls_b == [task_b["business_key"]]
    assert repo.get_task(tenant_id, task_b["id"])["status"] == "WAITING"
    assert calls_a == [] and reconcile_calls_a == []

    # B 已送出後，worker_a（全租戶排程/直接 dispatch/直接 reconcile）與錯環境/錯版本重啟 worker 皆不得查核 B
    with repo.short_tx(tenant_id) as conn:
        attempts_b_before = conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s",
            (tenant_id, task_b["id"]),
        ).fetchone()[0]
    sched_after_b_sent = worker_a.run_due_schedules(tenant_id, as_of=exec_now, holder="w-a-sched2", now=exec_now)
    assert next(r for r in sched_after_b_sent if r["task_id"] == task_b["id"])["action"] == "BLOCK"
    assert worker_a.dispatch_task(tenant_id, task_b["id"], holder="w-a-disp2", now=exec_now)["action"] == "BLOCK"
    assert worker_a.reconcile_task(tenant_id, task_b["id"], holder="w-a-rec", now=exec_now)["action"] == "BLOCK"
    bad_rec_router = ExecutionWorker(
        repo.as_execution_storage(), conn_b, connector_resolver=lambda _t, _tk: conn_a
    )
    assert bad_rec_router.reconcile_task(tenant_id, task_b["id"], holder="w-bad-rec-route", now=exec_now)["action"] == "BLOCK"
    assert reconcile_calls_a == []

    wrong_restarts = [
        ("CONNECTOR_ENVIRONMENT_MISMATCH", make_mock_connector(tenant_id, acc_b, t2, environment="sandbox")),
        ("CONNECTOR_CONTRACT_VERSION_MISMATCH", make_mock_connector(tenant_id, acc_b, t2, contract_version="wrong-v99")),
        ("CONNECTOR_API_VERSION_MISMATCH", make_mock_connector(tenant_id, acc_b, t2, api_product_version="mock-v2")),
    ]
    for exp_reason, bad_conn in wrong_restarts:
        bad_w = ExecutionWorker(repo.as_execution_storage(), bad_conn)
        rr = bad_w.reconcile_task(tenant_id, task_b["id"], holder="bad-restart", now=(now_dt + timedelta(seconds=8)).isoformat())
        assert rr["action"] == "BLOCK" and exp_reason in rr["reasons"]
    with repo.short_tx(tenant_id) as conn:
        attempts_b_after_blocks = conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s",
            (tenant_id, task_b["id"]),
        ).fetchone()[0]
    assert attempts_b_after_blocks == attempts_b_before

    # 重啟同帳號 B + 同環境 test + 同版本 worker 正常一次查核完成
    conn_b.advance_review(tenant_id, task_b["business_key"], "LIVE_VERIFIED")
    worker_b_restarted = ExecutionWorker(repo.as_execution_storage(), conn_b)
    done_b = worker_b_restarted.reconcile_task(tenant_id, task_b["id"], holder="w-b-restart", now=(now_dt + timedelta(seconds=10)).isoformat())
    assert done_b["outcome"] == "SUCCEEDED"
    assert done_b["work"]["status"] == "COMPLETED"
    assert calls_b == [task_b["business_key"]]
    assert reconcile_calls_b == [task_b["business_key"]]
    assert len(repo.list_evidence_for_work(tenant_id, work_b["id"])) == 1

    # A 補回較新 GRANTED 後，經實際 worker 合法派送成功
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=acc_a, checked_at=t3, merchant_consent=MerchantConsentState.GRANTED)
    res_a = worker_a.run_due_schedules(tenant_id, as_of=exec_now, holder="w-a", now=exec_now)
    entry_a = next(r for r in res_a if r["task_id"] == task_a["id"])
    assert entry_a["action"] == "DISPATCH"
    assert calls_a == [task_a["business_key"]]
    assert repo.get_task(tenant_id, task_a["id"])["status"] == "WAITING"


def test_notification_postcondition_delivered_and_accepted_in_pg(
    conn, tenant_a, case_factory, work_factory,
):
    """Finding 3 回歸（PG）：通知 DELIVERED / ACCEPTED 均須正向驗證，缺狀態/未送達/未知值不建證據且不推進序號。"""
    acct_id = str(uuid.uuid4())
    for req_mode, rejected_payloads, accepted_status, exp_ev_type, exp_reason in (
        (
            "DELIVERED",
            [None, {}, {"delivery_status": "UNDELIVERED"}, {"delivery_status": "ACCEPTED"}, {"delivery_status": "UNKNOWN_STATE"}],
            "DELIVERED",
            "NOTIFICATION_DELIVERED",
            "NOTIFICATION_NOT_DELIVERED",
        ),
        (
            "ACCEPTED",
            [None, {}, {"delivery_status": "UNDELIVERED"}, {"delivery_status": "QUEUED"}, {"delivery_status": "UNKNOWN_STATE"}],
            "ACCEPTED",
            "NOTIFICATION_ACCEPTED",
            "NOTIFICATION_NOT_ACCEPTED",
        ),
    ):
        work_id = work_factory(tenant_a, case_factory(tenant_a))
        task_id = str(uuid.uuid4())
        with db.tenant_transaction(conn, tenant_a):
            execution_repository.create_execution_task(
                conn, tenant_id=tenant_a, task_id=task_id, work_id=work_id, kind="ACTION",
                operation="notification.send", business_key=f"notif:{req_mode}:{task_id}", request_hash=HASH,
                request_snapshot={"channel": "SMS", "account": acct_id, "resource_revision": 1},
                postcondition_version="v1", postcondition={"delivery_requirement": req_mode},
            )
            claimed = execution_repository.claim_unsent_task_for_dispatch(
                conn, tenant_id=tenant_a, task_id=task_id, holder="w1", now=NOW,
                lease_until="2026-12-16T00:00:30+00:00",
            )
            execution_repository.update_task_status(
                conn, tenant_id=tenant_a, task_id=task_id, expected_revision=claimed["revision"],
                new_status="WAITING", fence_token=claimed["lease_fence_token"],
                next_run_at="2026-12-16T00:01:00+00:00",
            )
            execution_repository.release_lease(
                conn, tenant_id=tenant_a, task_id=task_id, fence_token=claimed["lease_fence_token"]
            )
            for idx, payload in enumerate(rejected_payloads):
                rr = engine.process_inbound_event(
                    conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
                    source_event_id=f"notif-{req_mode}-bad-{idx}", producer="notifier", outcome="SUCCEEDED",
                    connector_account_id=acct_id, environment="MOCK",
                    external_ref="msg-1", source_revision="1", observed_payload=payload,
                    source_sequence=50, now=f"2026-12-16T00:02:{idx:02d}+00:00",
                )
                assert not rr["applied"] and rr["classification"] == "NEEDS_VERIFICATION"
                assert exp_reason in rr["verification_reasons"]
                assert work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id) == []
                assert work_repository.get_work(conn, tenant_id=tenant_a, work_id=work_id)["status"] != "COMPLETED"

            ok = engine.process_inbound_event(
                conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
                source_event_id=f"notif-{req_mode}-ok", producer="notifier", outcome="SUCCEEDED",
                connector_account_id=acct_id, environment="MOCK",
                external_ref="msg-1", source_revision="1",
                observed_payload={"delivery_status": accepted_status},
                source_sequence=2, now="2026-12-16T00:03:00+00:00",
            )
            assert ok["applied"] and ok["work"]["status"] == "COMPLETED"
            evs = work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id)
            assert len(evs) == 1 and evs[0]["evidence_type"] == exp_ev_type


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


def _create_approved_dual_channel_work(
    *,
    app_database_url: str,
    tenant_id: str,
    case_id: str,
    actor_id: str,
    connector,
    now: str,
    due: str,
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
            "channels": ["WEB", "PARTNER"],
        },
    )
    svc.submit_missing_input(tenant_id, work["id"], now=now, asset_ref="asset-1", rights_confirmed=True)
    _, decision, nonce_id = svc.request_decision_with_nonce(
        tenant_id, work["id"], now=now, expires_at=due
    )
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
        idempotency_key=f"approve-{work['id']}",
    )
    tasks = [t for t in repo.list_tasks_for_work(tenant_id, work["id"]) if t["kind"] == "ACTION"]
    return repo, svc, work, {t["request_snapshot"]["channel"]: t for t in tasks}


def test_cross_channel_and_unattributed_inbound_rejected_with_mapping_in_pg(
    admin_database_url, app_database_url,
):
    """ed6b5866 Findings 1 & 2 回歸（PG）：跨渠道/缺渠道/缺帳號(NULL)/缺關聯拒收；合法映射與低序號正常收尾。"""
    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=5)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)

    # --- Finding 1: Cross-channel & omitted channel rejected; legal submission->listing mapping completes ---
    _, svc1, w1, tasks1 = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    worker = ExecutionWorker(repo.as_execution_storage(), connector)
    for t in tasks1.values():
        res = worker.dispatch_task(tenant_id, t["id"], holder="w-pg-1", now=exec_now, aggregate=False)
        assert res["outcome"] == "PENDING"
    with repo.short_tx(tenant_id) as conn:
        assert engine.aggregate_work(conn, tenant_id=tenant_id, work_id=w1["id"], now=exec_now)["status"] == "WAITING_EXTERNAL"
    web_ref = connector._backend[(tenant_id, tasks1["WEB"]["business_key"])].external_reference
    partner_ref = connector._backend[(tenant_id, tasks1["PARTNER"]["business_key"])].external_reference

    # PARTNER receives WEB ref + outer PARTNER masking inner payload WEB (high seq 50)
    r_cross = svc1.process_inbound_event(
        tenant_id=tenant_id, task_id=tasks1["PARTNER"]["id"], event_id=str(uuid.uuid4()),
        source_event_id="pg-evt-cross", producer="ota", environment="MOCK",
        connector_account_id=account_id, source_sequence=50,
        now=(now_dt + timedelta(seconds=10)).isoformat(), outcome="CONFIRMED",
        source_revision="1", observed_sales_state="LIVE_VERIFIED", channel="PARTNER",
        observed_payload={"channel": "WEB", "observed_sales_state": "LIVE_VERIFIED"},
        external_ref=web_ref,
    )
    assert not r_cross["applied"] and r_cross["classification"] == "NEEDS_VERIFICATION"
    assert "EXTERNAL_REF_MISMATCH" in r_cross["verification_reasons"]
    assert "OPERATION_CORRELATION_MISMATCH" in r_cross["verification_reasons"]
    assert "CHANNEL_MISMATCH" in r_cross["verification_reasons"]

    # Both tasks omit channel & payload with WEB ref (high seq 51)
    for ch, t in tasks1.items():
        r_omit = svc1.process_inbound_event(
            tenant_id=tenant_id, task_id=t["id"], event_id=str(uuid.uuid4()),
            source_event_id=f"pg-evt-omit-{ch}", producer="ota", environment="MOCK",
            connector_account_id=account_id, source_sequence=51,
            now=(now_dt + timedelta(seconds=15)).isoformat(), outcome="CONFIRMED",
            source_revision="1", observed_sales_state="LIVE_VERIFIED", external_ref=web_ref,
        )
        assert not r_omit["applied"] and r_omit["classification"] == "NEEDS_VERIFICATION"
        assert "MISSING_CHANNEL" in r_omit["verification_reasons"]
    assert repo.list_evidence_for_work(tenant_id, w1["id"]) == []
    assert repo.get_work(tenant_id, w1["id"])["status"] == "WAITING_EXTERNAL"

    # Legal receipts at low seq 2 (PARTNER maps submission -> listing)
    r_web_ok = svc1.process_inbound_event(
        tenant_id=tenant_id, task_id=tasks1["WEB"]["id"], event_id=str(uuid.uuid4()),
        source_event_id="pg-evt-web-ok", producer="ota", environment="MOCK",
        connector_account_id=account_id, source_sequence=2,
        now=(now_dt + timedelta(seconds=20)).isoformat(), outcome="CONFIRMED",
        source_revision="1", observed_sales_state="LIVE_VERIFIED", channel="WEB",
        observed_payload={"channel": "WEB", "observed_sales_state": "LIVE_VERIFIED"},
        external_ref=web_ref,
    )
    assert r_web_ok["applied"] and r_web_ok["work"]["status"] != "COMPLETED"

    r_partner_ok = svc1.process_inbound_event(
        tenant_id=tenant_id, task_id=tasks1["PARTNER"]["id"], event_id=str(uuid.uuid4()),
        source_event_id="pg-evt-partner-ok", producer="ota", environment="MOCK",
        connector_account_id=account_id, source_sequence=2,
        now=(now_dt + timedelta(seconds=25)).isoformat(), outcome="CONFIRMED",
        source_revision="1", observed_sales_state="LIVE_VERIFIED", channel="PARTNER",
        observed_payload={
            "channel": "PARTNER",
            "observed_sales_state": "LIVE_VERIFIED",
            "listing_id": "pg-partner-listing-1",
        },
        external_ref=partner_ref,
    )
    assert r_partner_ok["applied"] and r_partner_ok["work"]["status"] == "COMPLETED"
    assert sorted(e["external_ref"] for e in repo.list_evidence_for_work(tenant_id, w1["id"])) == sorted(
        [web_ref, "pg-partner-listing-1"]
    )

    # --- Finding 1 stored evidence: cross-task external_ref keeps Work VERIFYING ---
    _, _svc_e, we, tasks_e = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    for t in tasks_e.values():
        assert worker.dispatch_task(tenant_id, t["id"], holder="w-pg-e", now=exec_now, aggregate=False)["outcome"] == "PENDING"
    e_web_ref = connector._backend[(tenant_id, tasks_e["WEB"]["business_key"])].external_reference
    with repo.short_tx(tenant_id) as conn:
        for ch, t in tasks_e.items():
            cur = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=t["id"])
            execution_repository.update_task_status(
                conn, tenant_id=tenant_id, task_id=t["id"], expected_revision=cur["revision"], new_status="DONE"
            )
            work_repository.create_completion_evidence(
                conn, tenant_id=tenant_id, evidence_id=str(uuid.uuid4()), work_id=we["id"], task_id=t["id"],
                evidence_type="CHANNEL_PUBLICATION_READBACK", source_account=account_id, environment="MOCK",
                external_ref=e_web_ref, source_revision="1", observed_at=now, verified_at=now,
                payload_hash="a" * 64, verifier_version="v1",
            )
        agg_cross = engine.aggregate_work(conn, tenant_id=tenant_id, work_id=we["id"], now=now)
        assert agg_cross["status"] == "VERIFYING"

    # --- Finding 2: NULL connector_account_id & missing/wrong correlation on FAILED/CANCELLED ---
    for term_outcome in ("FAILED", "CANCELLED"):
        _, svc2, w2, tasks2 = _create_approved_dual_channel_work(
            app_database_url=app_database_url, tenant_id=tenant_id,
            case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
            actor_id=actor_id, connector=connector, now=now, due=due,
        )
        for t in tasks2.values():
            assert worker.dispatch_task(tenant_id, t["id"], holder="w-pg-2", now=exec_now, aggregate=False)["outcome"] == "PENDING"
        with repo.short_tx(tenant_id) as conn:
            assert engine.aggregate_work(conn, tenant_id=tenant_id, work_id=w2["id"], now=exec_now)["status"] == "WAITING_EXTERNAL"
        refs2 = {
            ch: connector._backend[(tenant_id, t["business_key"])].external_reference
            for ch, t in tasks2.items()
        }
        # High seq 50 without connector_account_id (stored as NULL in inbox_event) or correlation
        for ch, t in tasks2.items():
            null_ev_id = str(uuid.uuid4())
            r_null = svc2.process_inbound_event(
                tenant_id=tenant_id, task_id=t["id"], event_id=null_ev_id,
                source_event_id=f"pg-null-{term_outcome}-{ch}", producer="ota", environment="MOCK",
                source_sequence=50, now=(now_dt + timedelta(seconds=10)).isoformat(), outcome=term_outcome,
            )
            assert not r_null["applied"] and r_null["classification"] == "NEEDS_VERIFICATION"
            assert "MISSING_SOURCE_ACCOUNT" in r_null["verification_reasons"]
            assert "MISSING_OPERATION_CORRELATION" in r_null["verification_reasons"]
            with repo.short_tx(tenant_id) as conn:
                acct_row = conn.execute(
                    "SELECT connector_account_id FROM inbox_event WHERE tenant_id = %s AND id = %s",
                    (tenant_id, null_ev_id),
                ).fetchone()
                assert acct_row is not None and acct_row[0] is None

        # Valid account, wrong channel ref at high seq 51
        r_bad_ref = svc2.process_inbound_event(
            tenant_id=tenant_id, task_id=tasks2["PARTNER"]["id"], event_id=str(uuid.uuid4()),
            source_event_id=f"pg-badref-{term_outcome}", producer="ota", environment="MOCK",
            connector_account_id=account_id, external_ref=refs2["WEB"], source_sequence=51,
            now=(now_dt + timedelta(seconds=15)).isoformat(), outcome=term_outcome,
        )
        assert not r_bad_ref["applied"] and r_bad_ref["classification"] == "NEEDS_VERIFICATION"
        assert "OPERATION_CORRELATION_MISMATCH" in r_bad_ref["verification_reasons"]
        assert repo.get_work(tenant_id, w2["id"])["status"] == "WAITING_EXTERNAL"

        # Valid low seq 2 closes out cleanly
        for ch, t in tasks2.items():
            r_ok = svc2.process_inbound_event(
                tenant_id=tenant_id, task_id=t["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"pg-ok-{term_outcome}-{ch}", producer="ota", environment="MOCK",
                connector_account_id=account_id, external_ref=refs2[ch], source_sequence=2,
                now=(now_dt + timedelta(seconds=20)).isoformat(), outcome=term_outcome,
            )
            assert r_ok["applied"]
        assert repo.get_work(tenant_id, w2["id"])["status"] == "FAILED"


def test_postcondition_evidence_type_conflict_rejected_in_pg(
    conn, tenant_a, case_factory, work_factory,
):
    """ed6b5866 Finding 3 回歸（PG）：postcondition.evidence_type 不可降級或跳過必要通知送達驗證。"""
    acct_id = str(uuid.uuid4())
    for override_type in ("NOTIFICATION_ACCEPTED", "CHANNEL_PUBLICATION_READBACK"):
        work_id = work_factory(tenant_a, case_factory(tenant_a))
        task_id = str(uuid.uuid4())
        with db.tenant_transaction(conn, tenant_a):
            execution_repository.create_execution_task(
                conn, tenant_id=tenant_a, task_id=task_id, work_id=work_id, kind="ACTION",
                operation="notification.send", business_key=f"notif-conflict:{task_id}", request_hash=HASH,
                request_snapshot={"account": acct_id, "resource_revision": 1},
                postcondition_version="v1",
                postcondition={"delivery_requirement": "DELIVERED", "evidence_type": override_type},
            )
            claimed = execution_repository.claim_unsent_task_for_dispatch(
                conn, tenant_id=tenant_a, task_id=task_id, holder="w1", now=NOW,
                lease_until="2026-12-16T00:00:30+00:00",
            )
            execution_repository.update_task_status(
                conn, tenant_id=tenant_a, task_id=task_id, expected_revision=claimed["revision"],
                new_status="WAITING", fence_token=claimed["lease_fence_token"],
                next_run_at="2026-12-16T00:01:00+00:00",
            )
            execution_repository.release_lease(
                conn, tenant_id=tenant_a, task_id=task_id, fence_token=claimed["lease_fence_token"]
            )
            rr = engine.process_inbound_event(
                conn, tenant_id=tenant_a, task_id=task_id, event_id=str(uuid.uuid4()),
                source_event_id=f"pg-notif-conflict-{override_type}", producer="notifier",
                outcome="SUCCEEDED", connector_account_id=acct_id, environment="MOCK",
                external_ref="msg-1", source_revision="1",
                observed_payload={"delivery_status": "ACCEPTED"},
                source_sequence=50, now="2026-12-16T00:02:00+00:00",
            )
            assert not rr["applied"] and rr["classification"] == "NEEDS_VERIFICATION"
            assert "POSTCONDITION_EVIDENCE_TYPE_CONFLICT" in rr["verification_reasons"]
            assert "NOTIFICATION_NOT_DELIVERED" in rr["verification_reasons"]
            assert rr["work"]["status"] == "VERIFYING"
            assert work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=work_id) == []

            cur = execution_repository.get_execution_task(conn, tenant_id=tenant_a, task_id=task_id)
            execution_repository.update_task_status(
                conn, tenant_id=tenant_a, task_id=task_id, expected_revision=cur["revision"], new_status="DONE"
            )
            work_repository.create_completion_evidence(
                conn, tenant_id=tenant_a, evidence_id=str(uuid.uuid4()), work_id=work_id, task_id=task_id,
                evidence_type=override_type, source_account=acct_id, environment="MOCK",
                external_ref="msg-1", source_revision="1", observed_at=NOW, verified_at=NOW,
                payload_hash="a" * 64, verifier_version="v1",
            )
            assert engine.aggregate_work(conn, tenant_id=tenant_a, work_id=work_id, now=NOW)["status"] == "VERIFYING"

    # Matching explicit postcondition.evidence_type + DELIVERED completes normally at low seq 2
    ok_work_id = work_factory(tenant_a, case_factory(tenant_a))
    ok_task_id = str(uuid.uuid4())
    with db.tenant_transaction(conn, tenant_a):
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_a, task_id=ok_task_id, work_id=ok_work_id, kind="ACTION",
            operation="notification.send", business_key=f"notif-ok:{ok_task_id}", request_hash=HASH,
            request_snapshot={"account": acct_id, "resource_revision": 1},
            postcondition_version="v1",
            postcondition={"delivery_requirement": "DELIVERED", "evidence_type": "NOTIFICATION_DELIVERED"},
        )
        claimed = execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_a, task_id=ok_task_id, holder="w1", now=NOW,
            lease_until="2026-12-16T00:00:30+00:00",
        )
        execution_repository.update_task_status(
            conn, tenant_id=tenant_a, task_id=ok_task_id, expected_revision=claimed["revision"],
            new_status="WAITING", fence_token=claimed["lease_fence_token"],
            next_run_at="2026-12-16T00:01:00+00:00",
        )
        execution_repository.release_lease(
            conn, tenant_id=tenant_a, task_id=ok_task_id, fence_token=claimed["lease_fence_token"]
        )
        ok = engine.process_inbound_event(
            conn, tenant_id=tenant_a, task_id=ok_task_id, event_id=str(uuid.uuid4()),
            source_event_id="pg-notif-consistent-ok", producer="notifier",
            outcome="SUCCEEDED", connector_account_id=acct_id, environment="MOCK",
            external_ref="msg-ok", source_revision="1",
            observed_payload={"delivery_status": "DELIVERED"},
            source_sequence=2, now="2026-12-16T00:03:00+00:00",
        )
        assert ok["applied"] and ok["work"]["status"] == "COMPLETED"
        evs = work_repository.list_completion_evidence(conn, tenant_id=tenant_a, work_id=ok_work_id)
        assert len(evs) == 1 and evs[0]["evidence_type"] == "NOTIFICATION_DELIVERED"


def test_repeated_rejected_reconcile_refs_isolated_in_pg(
    admin_database_url, app_database_url,
):
    """d0fac7a5 回歸（PG）：連續 RECONCILE 拒收 ref 不污染可信關聯、observation 及讀側防禦。"""
    from connectors.types import Pending, Succeeded

    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=5)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)

    # 1) Dual-channel: WEB reconcile returns PARTNER ref twice without mapping -> rejected, isolated, restart-safe
    _, _svc1, w1, tasks1 = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    worker = ExecutionWorker(repo.as_execution_storage(), connector)
    for t in tasks1.values():
        assert worker.dispatch_task(tenant_id, t["id"], holder="w-pg-r1", now=exec_now, aggregate=False)["outcome"] == "PENDING"
    web_ref = connector._backend[(tenant_id, tasks1["WEB"]["business_key"])].external_reference
    partner_ref = connector._backend[(tenant_id, tasks1["PARTNER"]["business_key"])].external_reference
    orig_reconcile = connector.reconcile

    connector.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
        external_reference=partner_ref,
        data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
        evidence_refs=("pg-ev-bad",),
        observed_at=a[3],
        source_revision="1",
    )
    for delta in (60, 120):
        rr = worker.reconcile_task(
            tenant_id, tasks1["WEB"]["id"], holder="w-pg-r1", now=(now_dt + timedelta(seconds=delta)).isoformat()
        )
        assert rr["task"]["status"] == "VERIFYING"
        assert rr["evidence"] is None
    assert repo.list_evidence_for_work(tenant_id, w1["id"]) == []

    # Verify DB rows: RECONCILE observations have NULL external_ref; incomplete events omit external_reference
    with repo.short_tx(tenant_id) as conn:
        obs_rows = conn.execute(
            """
            SELECT o.external_ref
            FROM execution_attempt a
            JOIN execution_attempt_observation o
              ON o.tenant_id = a.tenant_id AND o.attempt_id = a.id
            WHERE a.tenant_id = %s AND a.task_id = %s AND a.attempt_kind = 'RECONCILE'
            """,
            (tenant_id, tasks1["WEB"]["id"]),
        ).fetchall()
        assert len(obs_rows) == 2 and all(r[0] is None for r in obs_rows)
        inc_events = work_repository.list_work_events(
            conn, tenant_id=tenant_id, work_id=w1["id"], event_type="execution.verification_incomplete"
        )
        assert len(inc_events) == 2
        for ev in inc_events:
            assert "external_reference" not in ev["payload"]
            assert ev["payload"]["rejected_external_ref"] == partner_ref

        # Read-side defense: legacy polluted incomplete event & unverified RECONCILE/PENDING obs are ignored
        poison_att_id = str(uuid.uuid4())
        execution_repository.record_attempt(
            conn, tenant_id=tenant_id, attempt_id=poison_att_id, task_id=tasks1["WEB"]["id"],
            attempt_no=execution_repository.next_attempt_no(conn, tenant_id=tenant_id, task_id=tasks1["WEB"]["id"]),
            attempt_kind="RECONCILE", fence_token=1, request_hash=tasks1["WEB"]["request_hash"],
            started_at=(now_dt + timedelta(seconds=130)).isoformat(),
        )
        execution_repository.append_observation(
            conn, tenant_id=tenant_id, attempt_id=poison_att_id, sequence=1,
            observed_at=(now_dt + timedelta(seconds=131)).isoformat(),
            transport_result="RESPONSE_RECEIVED", outcome="PENDING",
            external_ref="legacy-poison-ref", evidence_ref=None,
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=w1["id"],
            event_type="execution.verification_incomplete", schema_version="1.0",
            payload={"task_id": tasks1["WEB"]["id"], "external_reference": "legacy-poison-ref", "attempt_id": poison_att_id},
            occurred_at=(now_dt + timedelta(seconds=132)).isoformat(),
        )
        trusted_refs = execution_repository.list_trusted_external_refs_for_work(conn, tenant_id=tenant_id, work_id=w1["id"])
        assert trusted_refs[tasks1["WEB"]["id"]] == [web_ref]
        rctx = engine.get_task_reconciliation_context(
            conn, tenant_id=tenant_id, work_id=w1["id"], task_id=tasks1["WEB"]["id"]
        )
        assert rctx["external_reference"] == web_ref
        assert partner_ref in rctx["other_task_external_refs"]

    # Check workbench get_task_context across restart too
    restarted_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    assert restarted_repo.get_task_context(tenant_id, tasks1["WEB"]["id"])["external_reference"] == web_ref

    # PARTNER completes normally -> Work not COMPLETED yet
    connector.reconcile = orig_reconcile  # type: ignore[method-assign]
    connector.advance_review(tenant_id, tasks1["PARTNER"]["business_key"], "LIVE_VERIFIED")
    restarted_worker = ExecutionWorker(restarted_repo.as_execution_storage(), connector)
    rp = restarted_worker.reconcile_task(
        tenant_id, tasks1["PARTNER"]["id"], holder="w-pg-r2", now=(now_dt + timedelta(seconds=150)).isoformat()
    )
    assert rp["task"]["status"] == "DONE" and rp["work"]["status"] != "COMPLETED"

    # Legal submission -> listing mapping on WEB completes Work with distinct evidence refs
    connector.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
        external_reference=web_ref,
        data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB", "listing_id": "pg-web-mapped-1"},
        evidence_refs=("pg-ev-web-ok",),
        observed_at=a[3],
        source_revision="1",
    )
    rw = restarted_worker.reconcile_task(
        tenant_id, tasks1["WEB"]["id"], holder="w-pg-r2", now=(now_dt + timedelta(seconds=180)).isoformat()
    )
    assert rw["task"]["status"] == "DONE" and rw["work"]["status"] == "COMPLETED"
    assert sorted(e["external_ref"] for e in restarted_repo.list_evidence_for_work(tenant_id, w1["id"])) == sorted(
        [partner_ref, "pg-web-mapped-1"]
    )

    # 2) Single WEB: unrelated-999 twice then original ref completes
    _, _svc2, w2, tasks2 = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    # Mark PARTNER optional/cancel? Use WEB + PARTNER: dispatch both, test WEB unrelated-999 x2 then original
    connector.reconcile = orig_reconcile  # type: ignore[method-assign]
    for t in tasks2.values():
        assert worker.dispatch_task(tenant_id, t["id"], holder="w-pg-u", now=exec_now, aggregate=False)["outcome"] == "PENDING"
    w2_web_ref = connector._backend[(tenant_id, tasks2["WEB"]["business_key"])].external_reference
    connector.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
        external_reference="unrelated-999",
        data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
        evidence_refs=("pg-ev-u",),
        observed_at=a[3],
        source_revision="1",
    )
    for delta in (60, 120):
        ru = worker.reconcile_task(
            tenant_id, tasks2["WEB"]["id"], holder="w-pg-u", now=(now_dt + timedelta(seconds=delta)).isoformat()
        )
        assert ru["task"]["status"] == "VERIFYING" and ru["evidence"] is None
    connector.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
        external_reference=w2_web_ref,
        data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
        evidence_refs=("pg-ev-w2-ok",),
        observed_at=a[3],
        source_revision="1",
    )
    assert worker.reconcile_task(
        tenant_id, tasks2["WEB"]["id"], holder="w-pg-u", now=(now_dt + timedelta(seconds=150)).isoformat()
    )["task"]["status"] == "DONE"
    connector.reconcile = orig_reconcile  # type: ignore[method-assign]
    connector.advance_review(tenant_id, tasks2["PARTNER"]["business_key"], "LIVE_VERIFIED")
    r_w2 = worker.reconcile_task(
        tenant_id, tasks2["PARTNER"]["id"], holder="w-pg-u", now=(now_dt + timedelta(seconds=180)).isoformat()
    )
    assert r_w2["work"]["status"] == "COMPLETED"

    # 3) UNKNOWN recovery in PG: rejected cross-task Succeeded/Pending keep UNKNOWN; original ref recovers
    _, _svc3, w3, tasks3 = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    r_unk = worker.dispatch_task(
        tenant_id, tasks3["WEB"]["id"], holder="w-pg-unk", now=exec_now,
        aggregate=False, simulate_response_lost=True,
    )
    assert r_unk["task"]["status"] == "UNKNOWN"
    assert worker.dispatch_task(
        tenant_id, tasks3["PARTNER"]["id"], holder="w-pg-unk", now=exec_now, aggregate=False
    )["outcome"] == "PENDING"
    w3_partner_ref = connector._backend[(tenant_id, tasks3["PARTNER"]["business_key"])].external_reference
    w3_web_ref = connector._backend[(tenant_id, tasks3["WEB"]["business_key"])].external_reference

    connector.reconcile = lambda *a, **kw: Succeeded(  # type: ignore[method-assign]
        external_reference=w3_partner_ref,
        data={"observed_sales_state": "LIVE_VERIFIED", "channel": "WEB"},
        evidence_refs=("pg-ev-unk-bad",),
        observed_at=a[3],
        source_revision="1",
    )
    assert worker.reconcile_task(
        tenant_id, tasks3["WEB"]["id"], holder="w-pg-unk", now=(now_dt + timedelta(seconds=60)).isoformat()
    )["task"]["status"] == "UNKNOWN"

    connector.reconcile = lambda *a, **kw: Pending(  # type: ignore[method-assign]
        external_reference=w3_partner_ref,
        reconciliation_token=a[2],
        pending_reason="WAITING_CHANNEL_REVIEW",
        evidence_refs=("pg-ev-unk-bad-p",),
        observed_at=a[3],
    )
    assert worker.reconcile_task(
        tenant_id, tasks3["WEB"]["id"], holder="w-pg-unk", now=(now_dt + timedelta(seconds=90)).isoformat()
    )["task"]["status"] == "UNKNOWN"

    connector.reconcile = orig_reconcile  # type: ignore[method-assign]
    connector.advance_review(tenant_id, tasks3["WEB"]["business_key"], "LIVE_VERIFIED")
    connector.advance_review(tenant_id, tasks3["PARTNER"]["business_key"], "LIVE_VERIFIED")
    assert worker.reconcile_task(
        tenant_id, tasks3["WEB"]["id"], holder="w-pg-unk", now=(now_dt + timedelta(seconds=120)).isoformat()
    )["task"]["status"] == "DONE"
    r_w3 = worker.reconcile_task(
        tenant_id, tasks3["PARTNER"]["id"], holder="w-pg-unk", now=(now_dt + timedelta(seconds=150)).isoformat()
    )
    assert r_w3["work"]["status"] == "COMPLETED"
    assert sorted(e["external_ref"] for e in repo.list_evidence_for_work(tenant_id, w3["id"])) == sorted(
        [w3_web_ref, w3_partner_ref]
    )


def test_mismatched_reconciliation_token_isolated_and_restart_recovers_in_pg(
    admin_database_url, app_database_url,
):
    """e67bd591 回歸（PG）：Pending/Unknown 跨任務 reconciliation_token 隔離、舊污染事件重讀一致與重啟恢復。"""
    from connectors.types import Pending, Unknown

    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=5)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)
    orig_reconcile = connector.reconcile

    # 1) Pending(web_ref, partner_token) on WEB
    _, _svc1, w1, tasks1 = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    worker = ExecutionWorker(repo.as_execution_storage(), connector)
    for t in tasks1.values():
        assert worker.dispatch_task(tenant_id, t["id"], holder="w-pg-t1", now=exec_now, aggregate=False)["outcome"] == "PENDING"
    with repo.short_tx(tenant_id) as conn:
        w1_ctx = engine.get_task_reconciliation_context(conn, tenant_id=tenant_id, work_id=w1["id"], task_id=tasks1["WEB"]["id"])
        p1_ctx = engine.get_task_reconciliation_context(conn, tenant_id=tenant_id, work_id=w1["id"], task_id=tasks1["PARTNER"]["id"])
    w1_ref, w1_tok = w1_ctx["external_reference"], w1_ctx["reconciliation_token"]
    p1_ref, p1_tok = p1_ctx["external_reference"], p1_ctx["reconciliation_token"]

    connector.reconcile = lambda t, b, tok, ts: Pending(  # type: ignore[method-assign]
        w1_ref, p1_tok, "WAITING_CHANNEL_REVIEW", ("pg-ev-bad-tok",), ts
    )
    r_bad_p = worker.reconcile_task(
        tenant_id, tasks1["WEB"]["id"], holder="w-pg-t1", now=(now_dt + timedelta(seconds=60)).isoformat()
    )
    assert r_bad_p["task"]["status"] == "VERIFYING"
    with repo.short_tx(tenant_id) as conn:
        inc_p = work_repository.list_work_events(
            conn, tenant_id=tenant_id, work_id=w1["id"], event_type="execution.verification_incomplete"
        )
        assert len(inc_p) == 1
        assert "reconciliation_token" not in inc_p[0]["payload"]
        assert "external_reference" not in inc_p[0]["payload"]
        assert inc_p[0]["payload"]["rejected_reconciliation_token"] == p1_tok
        assert "RECONCILIATION_TOKEN_MISMATCH" in inc_p[0]["payload"]["verification_reasons"]
        obs_p = conn.execute(
            """
            SELECT o.external_ref
            FROM execution_attempt a
            JOIN execution_attempt_observation o
              ON o.tenant_id = a.tenant_id AND o.attempt_id = a.id
            WHERE a.tenant_id = %s AND a.task_id = %s AND a.attempt_kind = 'RECONCILE'
            """,
            (tenant_id, tasks1["WEB"]["id"]),
        ).fetchall()
        assert len(obs_p) == 1 and obs_p[0][0] is None

        # Inject legacy polluted waiting_external & result_unknown events with partner's token
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=w1["id"],
            event_type="execution.waiting_external", schema_version="1.0",
            payload={"task_id": tasks1["WEB"]["id"], "external_reference": w1_ref, "reconciliation_token": p1_tok},
            occurred_at=(now_dt + timedelta(seconds=70)).isoformat(),
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=w1["id"],
            event_type="execution.result_unknown", schema_version="1.0",
            payload={"task_id": tasks1["WEB"]["id"], "external_reference": p1_ref, "reconciliation_token": p1_tok},
            occurred_at=(now_dt + timedelta(seconds=75)).isoformat(),
        )

    # Restarted repository & worker keep unpoisoned context and complete cleanly without re-dispatching
    restarted_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    wb_ctx_w1 = restarted_repo.get_task_context(tenant_id, tasks1["WEB"]["id"])
    wb_ctx_p1 = restarted_repo.get_task_context(tenant_id, tasks1["PARTNER"]["id"])
    assert wb_ctx_w1["reconciliation_token"] == w1_tok
    assert wb_ctx_w1["external_reference"] == w1_ref
    assert wb_ctx_p1["reconciliation_token"] == p1_tok
    assert wb_ctx_p1["external_reference"] == p1_ref

    with restarted_repo.short_tx(tenant_id) as conn:
        in_bad = engine.process_inbound_event(
            conn, tenant_id=tenant_id, task_id=tasks1["WEB"]["id"],
            event_id=str(uuid.uuid4()), source_event_id="pg-evt-bad-tok", producer="ota",
            outcome="CONFIRMED", connector_account_id=account_id, environment="MOCK",
            external_ref=w1_ref, reconciliation_token=p1_tok,
            source_revision="1", observed_sales_state="LIVE_VERIFIED", channel="WEB",
            source_sequence=1, now=(now_dt + timedelta(seconds=80)).isoformat(),
        )
        assert not in_bad["applied"]
        assert in_bad["classification"] == "NEEDS_VERIFICATION"
        assert "RECONCILIATION_TOKEN_MISMATCH" in in_bad["verification_reasons"]
        assert "ENVIRONMENT_MISMATCH" not in in_bad["verification_reasons"]

    connector.reconcile = orig_reconcile  # type: ignore[method-assign]
    connector.advance_review(tenant_id, tasks1["WEB"]["business_key"], "LIVE_VERIFIED")
    connector.advance_review(tenant_id, tasks1["PARTNER"]["business_key"], "LIVE_VERIFIED")
    restarted_worker = ExecutionWorker(restarted_repo.as_execution_storage(), connector)
    r_w1 = restarted_worker.reconcile_task(
        tenant_id, tasks1["WEB"]["id"], holder="w-pg-t1-r", now=(now_dt + timedelta(seconds=120)).isoformat()
    )
    r_p1 = restarted_worker.reconcile_task(
        tenant_id, tasks1["PARTNER"]["id"], holder="w-pg-t1-r", now=(now_dt + timedelta(seconds=130)).isoformat()
    )
    assert r_w1["task"]["status"] == "DONE"
    assert r_p1["task"]["status"] == "DONE"
    assert r_p1["work"]["status"] == "COMPLETED"
    assert sorted(e["external_ref"] for e in restarted_repo.list_evidence_for_work(tenant_id, w1["id"])) == sorted(
        [w1_ref, p1_ref]
    )
    with restarted_repo.short_tx(tenant_id) as conn:
        disp_cnt = conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s AND attempt_kind = 'DISPATCH'",
            (tenant_id, tasks1["WEB"]["id"]),
        ).fetchone()[0]
        assert disp_cnt == 1

    # 2) Unknown(partner_token, "TIMEOUT", "pg-ev", ts, partner_ref) on WEB
    _, _svc2, w2, tasks2 = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    for t in tasks2.values():
        assert worker.dispatch_task(tenant_id, t["id"], holder="w-pg-t2", now=exec_now, aggregate=False)["outcome"] == "PENDING"
    with repo.short_tx(tenant_id) as conn:
        w2_ctx = engine.get_task_reconciliation_context(conn, tenant_id=tenant_id, work_id=w2["id"], task_id=tasks2["WEB"]["id"])
        p2_ctx = engine.get_task_reconciliation_context(conn, tenant_id=tenant_id, work_id=w2["id"], task_id=tasks2["PARTNER"]["id"])
    w2_ref, w2_tok = w2_ctx["external_reference"], w2_ctx["reconciliation_token"]
    p2_ref, p2_tok = p2_ctx["external_reference"], p2_ctx["reconciliation_token"]

    connector.reconcile = lambda t, b, tok, ts: Unknown(  # type: ignore[method-assign]
        p2_tok, "TIMEOUT", "pg-ev-bad-unk", ts, p2_ref
    )
    ru = worker.reconcile_task(
        tenant_id, tasks2["WEB"]["id"], holder="w-pg-t2", now=(now_dt + timedelta(seconds=60)).isoformat()
    )
    assert ru["task"]["status"] == "UNKNOWN"
    with repo.short_tx(tenant_id) as conn:
        inc_u = work_repository.list_work_events(
            conn, tenant_id=tenant_id, work_id=w2["id"], event_type="execution.verification_incomplete"
        )
        assert len(inc_u) == 1
        assert "reconciliation_token" not in inc_u[0]["payload"]
        assert "external_reference" not in inc_u[0]["payload"]
        assert inc_u[0]["payload"]["rejected_reconciliation_token"] == p2_tok
        assert inc_u[0]["payload"]["rejected_external_ref"] == p2_ref
        obs_u = conn.execute(
            """
            SELECT o.transport_result, o.external_ref
            FROM execution_attempt a
            JOIN execution_attempt_observation o
              ON o.tenant_id = a.tenant_id AND o.attempt_id = a.id
            WHERE a.tenant_id = %s AND a.task_id = %s AND a.attempt_kind = 'RECONCILE'
            """,
            (tenant_id, tasks2["WEB"]["id"]),
        ).fetchall()
        assert obs_u == [("TIMEOUT", None)]

    connector.reconcile = orig_reconcile  # type: ignore[method-assign]
    connector.advance_review(tenant_id, tasks2["WEB"]["business_key"], "LIVE_VERIFIED")
    connector.advance_review(tenant_id, tasks2["PARTNER"]["business_key"], "LIVE_VERIFIED")
    restarted_repo2 = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    assert restarted_repo2.get_task_context(tenant_id, tasks2["WEB"]["id"])["reconciliation_token"] == w2_tok
    assert restarted_repo2.get_task_context(tenant_id, tasks2["WEB"]["id"])["external_reference"] == w2_ref
    restarted_worker2 = ExecutionWorker(restarted_repo2.as_execution_storage(), connector)
    r_w2 = restarted_worker2.reconcile_task(
        tenant_id, tasks2["WEB"]["id"], holder="w-pg-t2-r", now=(now_dt + timedelta(seconds=120)).isoformat()
    )
    r_p2 = restarted_worker2.reconcile_task(
        tenant_id, tasks2["PARTNER"]["id"], holder="w-pg-t2-r", now=(now_dt + timedelta(seconds=130)).isoformat()
    )
    assert r_w2["task"]["status"] == "DONE"
    assert r_p2["work"]["status"] == "COMPLETED"
    with restarted_repo2.short_tx(tenant_id) as conn:
        disp_cnt2 = conn.execute(
            "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s AND attempt_kind = 'DISPATCH'",
            (tenant_id, tasks2["WEB"]["id"]),
        ).fetchone()[0]
        assert disp_cnt2 == 1

    # 3) Positive control with original web_token completes DONE after restart
    _, _svc3, w3_ctrl, tasks3_ctrl = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    for t in tasks3_ctrl.values():
        assert worker.dispatch_task(tenant_id, t["id"], holder="w-pg-t3", now=exec_now, aggregate=False)["outcome"] == "PENDING"
    with repo.short_tx(tenant_id) as conn:
        w3_ctx = engine.get_task_reconciliation_context(conn, tenant_id=tenant_id, work_id=w3_ctrl["id"], task_id=tasks3_ctrl["WEB"]["id"])
    w3_ref, w3_tok = w3_ctx["external_reference"], w3_ctx["reconciliation_token"]
    connector.reconcile = lambda t, b, tok, ts: Pending(  # type: ignore[method-assign]
        w3_ref, w3_tok, "WAITING_CHANNEL_REVIEW", ("pg-ev-ok",), ts
    )
    assert worker.reconcile_task(
        tenant_id, tasks3_ctrl["WEB"]["id"], holder="w-pg-t3", now=(now_dt + timedelta(seconds=60)).isoformat()
    )["task"]["status"] == "WAITING"
    connector.reconcile = orig_reconcile  # type: ignore[method-assign]
    connector.advance_review(tenant_id, tasks3_ctrl["WEB"]["business_key"], "LIVE_VERIFIED")
    restarted_worker3 = ExecutionWorker(
        PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
        connector,
    )
    assert restarted_worker3.reconcile_task(
        tenant_id, tasks3_ctrl["WEB"]["id"], holder="w-pg-t3-r", now=(now_dt + timedelta(seconds=120)).isoformat()
    )["task"]["status"] == "DONE"
    # Inbound with valid web_token also accepted on PARTNER after matching ref/token
    with repo.short_tx(tenant_id) as conn:
        p3_ctx = engine.get_task_reconciliation_context(conn, tenant_id=tenant_id, work_id=w3_ctrl["id"], task_id=tasks3_ctrl["PARTNER"]["id"])
        in_ok = engine.process_inbound_event(
            conn, tenant_id=tenant_id, task_id=tasks3_ctrl["PARTNER"]["id"],
            event_id=str(uuid.uuid4()), source_event_id="pg-evt-ok-tok", producer="ota",
            outcome="CONFIRMED", connector_account_id=account_id, environment="MOCK",
            external_ref=p3_ctx["external_reference"], reconciliation_token=p3_ctx["reconciliation_token"],
            source_revision="1", observed_sales_state="LIVE_VERIFIED", channel="PARTNER",
            source_sequence=1, now=(now_dt + timedelta(seconds=130)).isoformat(),
        )
        assert in_ok["applied"]
        assert in_ok["task"]["status"] == "DONE"
        assert in_ok["work"]["status"] == "COMPLETED"


def test_initial_dispatch_mismatched_reconciliation_token_isolated_and_restart_recovers_in_pg(
    admin_database_url, app_database_url,
):
    """c3601e6e 回歸（PG）：首次 dispatch 錯配 token 不得成為錨點或占用兄弟 token，重啟後可唯讀恢復。"""
    import dataclasses

    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=60)).isoformat()
    reconcile_now = (now_dt + timedelta(seconds=120)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)
    orig_submit = connector.submit_publication

    def _wrap_replace(bad_token: str):
        def wrapped(*args, **kwargs):
            return dataclasses.replace(orig_submit(*args, **kwargs), reconciliation_token=bad_token)
        return wrapped

    def _dispatch_count(r_repo, task_id: str) -> int:
        with r_repo.short_tx(tenant_id) as conn:
            return conn.execute(
                "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s AND attempt_kind = 'DISPATCH'",
                (tenant_id, task_id),
            ).fetchone()[0]

    # 1) WEB first (Pending mismatch, simulate_response_lost=False) -> PARTNER normal
    # 2) WEB first (Unknown mismatch, simulate_response_lost=True) -> PARTNER normal
    for idx, (simulate_lost, expected_web_status) in enumerate(
        ((False, "VERIFYING"), (True, "UNKNOWN")), start=1
    ):
        _, _svc, work, tasks = _create_approved_dual_channel_work(
            app_database_url=app_database_url, tenant_id=tenant_id,
            case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
            actor_id=actor_id, connector=connector, now=now, due=due,
        )
        web, partner = tasks["WEB"], tasks["PARTNER"]
        w_tok = connector._token(tenant_id, web["business_key"])
        p_tok = connector._token(tenant_id, partner["business_key"])
        worker = ExecutionWorker(repo.as_execution_storage(), connector)

        connector.submit_publication = _wrap_replace(p_tok)  # type: ignore[method-assign]
        rw = worker.dispatch_task(
            tenant_id, web["id"], holder=f"w-pg-d{idx}", now=exec_now,
            simulate_response_lost=simulate_lost, aggregate=False,
        )
        connector.submit_publication = orig_submit  # type: ignore[method-assign]
        assert rw["task"]["status"] == expected_web_status

        with repo.short_tx(tenant_id) as conn:
            ds_events = [
                e for e in work_repository.list_work_events(
                    conn, tenant_id=tenant_id, work_id=work["id"], event_type="execution.dispatch_started"
                )
                if e["payload"]["task_id"] == web["id"]
            ]
            assert len(ds_events) == 1
            assert ds_events[0]["payload"]["reconciliation_token"] == w_tok

            inc_events = [
                e for e in work_repository.list_work_events(
                    conn, tenant_id=tenant_id, work_id=work["id"], event_type="execution.verification_incomplete"
                )
                if e["payload"]["task_id"] == web["id"]
            ]
            assert len(inc_events) == 1
            assert "reconciliation_token" not in inc_events[0]["payload"]
            assert "external_reference" not in inc_events[0]["payload"]
            assert inc_events[0]["payload"]["rejected_reconciliation_token"] == p_tok
            assert "RECONCILIATION_TOKEN_MISMATCH" in inc_events[0]["payload"]["verification_reasons"]

            obs = conn.execute(
                """
                SELECT o.transport_result, o.external_ref
                FROM execution_attempt a
                JOIN execution_attempt_observation o
                  ON o.tenant_id = a.tenant_id AND o.attempt_id = a.id
                WHERE a.tenant_id = %s AND a.task_id = %s AND a.attempt_kind = 'DISPATCH'
                """,
                (tenant_id, web["id"]),
            ).fetchall()
            assert len(obs) == 1 and obs[0][1] is None
            if simulate_lost:
                assert obs[0][0] == "CONNECTION_RESET"

            w_ctx = engine.get_task_reconciliation_context(
                conn, tenant_id=tenant_id, work_id=work["id"], task_id=web["id"]
            )
            assert w_ctx["reconciliation_token"] == w_tok
            assert w_ctx.get("external_reference") is None

        rp = worker.dispatch_task(
            tenant_id, partner["id"], holder=f"w-pg-d{idx}", now=exec_now, aggregate=False
        )
        assert rp["task"]["status"] == "WAITING"

        connector.advance_review(tenant_id, web["business_key"], "LIVE_VERIFIED")
        connector.advance_review(tenant_id, partner["business_key"], "LIVE_VERIFIED")
        restarted_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
        restarted_worker = ExecutionWorker(restarted_repo.as_execution_storage(), connector)
        assert restarted_worker.reconcile_task(
            tenant_id, web["id"], holder=f"w-pg-d{idx}-r", now=reconcile_now
        )["task"]["status"] == "DONE"
        rp_done = restarted_worker.reconcile_task(
            tenant_id, partner["id"], holder=f"w-pg-d{idx}-r", now=(now_dt + timedelta(seconds=125)).isoformat()
        )
        assert rp_done["task"]["status"] == "DONE"
        assert rp_done["work"]["status"] == "COMPLETED"
        assert _dispatch_count(restarted_repo, web["id"]) == 1
        assert _dispatch_count(restarted_repo, partner["id"]) == 1

    # 3) PARTNER first normal -> WEB Pending & Unknown mismatch
    for idx, (simulate_lost, expected_web_status) in enumerate(
        ((False, "VERIFYING"), (True, "UNKNOWN")), start=3
    ):
        _, _svc, work, tasks = _create_approved_dual_channel_work(
            app_database_url=app_database_url, tenant_id=tenant_id,
            case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
            actor_id=actor_id, connector=connector, now=now, due=due,
        )
        web, partner = tasks["WEB"], tasks["PARTNER"]
        p_tok = connector._token(tenant_id, partner["business_key"])
        worker = ExecutionWorker(repo.as_execution_storage(), connector)
        assert worker.dispatch_task(
            tenant_id, partner["id"], holder=f"w-pg-d{idx}", now=exec_now, aggregate=False
        )["task"]["status"] == "WAITING"

        connector.submit_publication = _wrap_replace(p_tok)  # type: ignore[method-assign]
        rw = worker.dispatch_task(
            tenant_id, web["id"], holder=f"w-pg-d{idx}", now=exec_now,
            simulate_response_lost=simulate_lost, aggregate=False,
        )
        connector.submit_publication = orig_submit  # type: ignore[method-assign]
        assert rw["task"]["status"] == expected_web_status

        connector.advance_review(tenant_id, web["business_key"], "LIVE_VERIFIED")
        connector.advance_review(tenant_id, partner["business_key"], "LIVE_VERIFIED")
        restarted_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
        restarted_worker = ExecutionWorker(restarted_repo.as_execution_storage(), connector)
        assert restarted_worker.reconcile_task(
            tenant_id, web["id"], holder=f"w-pg-d{idx}-r", now=reconcile_now
        )["task"]["status"] == "DONE"
        rp_done = restarted_worker.reconcile_task(
            tenant_id, partner["id"], holder=f"w-pg-d{idx}-r", now=(now_dt + timedelta(seconds=125)).isoformat()
        )
        assert rp_done["task"]["status"] == "DONE"
        assert rp_done["work"]["status"] == "COMPLETED"
        assert _dispatch_count(restarted_repo, web["id"]) == 1
        assert _dispatch_count(restarted_repo, partner["id"]) == 1

    # 4) Positive control (unmodified WEB & PARTNER) -> both WAITING -> DONE / COMPLETED
    _, _svc_c, work_c, tasks_c = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    worker_c = ExecutionWorker(repo.as_execution_storage(), connector)
    assert worker_c.dispatch_task(
        tenant_id, tasks_c["WEB"]["id"], holder="w-pg-ctrl", now=exec_now, aggregate=False
    )["task"]["status"] == "WAITING"
    assert worker_c.dispatch_task(
        tenant_id, tasks_c["PARTNER"]["id"], holder="w-pg-ctrl", now=exec_now, aggregate=False
    )["task"]["status"] == "WAITING"
    connector.advance_review(tenant_id, tasks_c["WEB"]["business_key"], "LIVE_VERIFIED")
    connector.advance_review(tenant_id, tasks_c["PARTNER"]["business_key"], "LIVE_VERIFIED")
    restarted_repo_c = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    restarted_worker_c = ExecutionWorker(restarted_repo_c.as_execution_storage(), connector)
    assert restarted_worker_c.reconcile_task(
        tenant_id, tasks_c["WEB"]["id"], holder="w-pg-ctrl-r", now=reconcile_now
    )["task"]["status"] == "DONE"
    rp_c = restarted_worker_c.reconcile_task(
        tenant_id, tasks_c["PARTNER"]["id"], holder="w-pg-ctrl-r", now=(now_dt + timedelta(seconds=125)).isoformat()
    )
    assert rp_c["task"]["status"] == "DONE"
    assert rp_c["work"]["status"] == "COMPLETED"
    assert _dispatch_count(restarted_repo_c, tasks_c["WEB"]["id"]) == 1
    assert _dispatch_count(restarted_repo_c, tasks_c["PARTNER"]["id"]) == 1


def test_legacy_polluted_token_and_mismatched_initial_external_ref_recover_in_pg(
    app_database_url: str, admin_database_url: str
) -> None:
    """P1-A 與 P1-B 回歸（PG 16.2 + RLS）：舊污染 token 耐久修復不占兄弟；初次錯配 ref 以綁定來源核實恢復。"""
    import dataclasses

    from connectors.types import Pending
    from db.repository import db, work_repository
    from services.execution.worker import ExecutionWorker, _extract_connector_identity
    from services.workbench.repository import PostgresWorkbenchRepository

    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=60)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    conn_ident = _extract_connector_identity(connector)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)
    orig_submit = connector.submit_publication

    def _dispatch_count(target_repo: PostgresWorkbenchRepository, task_id: str) -> int:
        with target_repo.short_tx(tenant_id) as conn:
            return conn.execute(
                "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s AND attempt_kind = 'DISPATCH'",
                (tenant_id, task_id),
            ).fetchone()[0]

    # --- P1-A in PG: legacy WEB dispatch_started without token + waiting_external with PARTNER token ---
    # Construct legacy append-only work_event rows directly (no UPDATE on immutable work_event).
    _, a_svc, a_work, a_tasks = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    a_web, a_partner = a_tasks["WEB"], a_tasks["PARTNER"]
    a_web_tok = connector._token(tenant_id, a_web["business_key"])
    a_partner_tok = connector._token(tenant_id, a_partner["business_key"])
    a_storage = repo.as_execution_storage()
    with a_storage.short_tx(tenant_id) as conn:
        a_work_row = a_storage.get_work(conn, tenant_id=tenant_id, work_id=a_work["id"])
        a_task_row = a_storage.get_task(conn, tenant_id=tenant_id, task_id=a_web["id"])
        a_gate = a_storage.validate_dispatch_preconditions(
            conn, tenant_id=tenant_id, work=a_work_row, task=a_task_row, now=exec_now, as_of=exec_now
        )
        assert a_gate["action"] == "DISPATCH"
        a_storage.mark_dispatched_authorization(
            conn, tenant_id=tenant_id, work=a_work_row, task=a_task_row, now=exec_now
        )
        a_claimed = a_storage.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_id, task_id=a_web["id"], holder="w-pg-p1a",
            now=exec_now, as_of=exec_now, lease_until=(now_dt + timedelta(seconds=90)).isoformat(),
            expected_owner_revision=a_gate.get("owner_revision"),
        )
        assert a_claimed is not None
        a_att_id = str(uuid.uuid4())
        a_storage.record_attempt(
            conn, tenant_id=tenant_id, attempt_id=a_att_id, task_id=a_web["id"],
            attempt_kind="DISPATCH", fence_token=a_claimed["lease_fence_token"],
            request_hash=a_claimed["request_hash"], started_at=exec_now,
        )
        # Legacy dispatch_started without reconciliation_token
        a_storage.append_work_event(
            conn, tenant_id=tenant_id, work_id=a_work["id"],
            event_type="execution.dispatch_started",
            payload={
                "task_id": a_web["id"],
                "attempt_id": a_att_id,
                "fence_token": a_claimed["lease_fence_token"],
                "business_key": a_web["business_key"],
                "bound_account_id": account_id,
                "bound_environment": conn_ident["environment"],
                "bound_contract_version": conn_ident["contract_version"],
                "bound_api_product_version": conn_ident["api_product_version"],
            },
            occurred_at=exec_now,
            resource_revision=a_claimed["revision"],
        )
    a_disp_res = connector.submit_publication(
        tenant_id, a_web["business_key"], "WEB", str(a_claimed["request_snapshot"].get("resource_revision") or a_claimed["revision"]), exec_now
    )
    a_web_ref = connector._backend[(tenant_id, a_web["business_key"])].external_reference
    with a_storage.short_tx(tenant_id) as conn:
        a_storage.append_observation(
            conn, tenant_id=tenant_id, attempt_id=a_att_id, observed_at=exec_now,
            transport_result="RESPONSE_RECEIVED", outcome="PENDING", external_ref=a_web_ref, evidence_ref=None,
        )
        a_storage.update_task_status(
            conn, tenant_id=tenant_id, task_id=a_web["id"],
            expected_revision=a_claimed["revision"], new_status="WAITING",
            fence_token=a_claimed["lease_fence_token"], next_run_at=(now_dt + timedelta(seconds=120)).isoformat(),
        )
        # Legacy waiting_external mistakenly persisted PARTNER's token
        a_storage.append_work_event(
            conn, tenant_id=tenant_id, work_id=a_work["id"],
            event_type="execution.waiting_external",
            payload={
                "task_id": a_web["id"],
                "attempt_id": a_att_id,
                "fence_token": a_claimed["lease_fence_token"],
                "reconciliation_token": a_partner_tok,
                "external_reference": a_web_ref,
                "waiting_on": a_disp_res.pending_reason,
                "bound_account_id": account_id,
                "bound_environment": conn_ident["environment"],
                "bound_contract_version": conn_ident["contract_version"],
                "bound_api_product_version": conn_ident["api_product_version"],
            },
            occurred_at=exec_now,
        )
        a_storage.release_lease(conn, tenant_id=tenant_id, task_id=a_web["id"], fence_token=a_claimed["lease_fence_token"])

    connector.advance_review(tenant_id, a_web["business_key"], "LIVE_VERIFIED")
    a_restarted_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    a_restarted = ExecutionWorker(a_restarted_repo.as_execution_storage(), connector)
    assert a_restarted.reconcile_task(
        tenant_id, a_web["id"], holder="w-pg-p1a-r", now=(now_dt + timedelta(seconds=120)).isoformat(), aggregate=False
    )["task"]["status"] == "DONE"
    assert a_restarted.dispatch_task(
        tenant_id, a_partner["id"], holder="w-pg-p1a-r", now=(now_dt + timedelta(seconds=125)).isoformat(), aggregate=False
    )["task"]["status"] == "WAITING"

    a_partner_ref = connector._backend[(tenant_id, a_partner["business_key"])].external_reference
    in_bad = a_svc.process_inbound_event(
        tenant_id=tenant_id, task_id=a_partner["id"], event_id=str(uuid.uuid4()),
        source_event_id="evt-pg-p1a-bad", producer="ota", outcome="PENDING",
        connector_account_id=account_id, environment="MOCK",
        external_ref=a_partner_ref, reconciliation_token=a_web_tok,
        channel="PARTNER", source_sequence=1, now=(now_dt + timedelta(seconds=130)).isoformat(),
    )
    assert not in_bad["applied"]
    assert "RECONCILIATION_TOKEN_MISMATCH" in in_bad["verification_reasons"]
    in_ok = a_svc.process_inbound_event(
        tenant_id=tenant_id, task_id=a_partner["id"], event_id=str(uuid.uuid4()),
        source_event_id="evt-pg-p1a-ok", producer="ota", outcome="PENDING",
        connector_account_id=account_id, environment="MOCK",
        external_ref=a_partner_ref, reconciliation_token=a_partner_tok,
        channel="PARTNER", source_sequence=2, now=(now_dt + timedelta(seconds=135)).isoformat(),
    )
    assert in_ok["applied"]

    connector.advance_review(tenant_id, a_partner["business_key"], "LIVE_VERIFIED")
    a_restarted2_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    a_restarted2 = ExecutionWorker(a_restarted2_repo.as_execution_storage(), connector)
    a_p_done = a_restarted2.reconcile_task(
        tenant_id, a_partner["id"], holder="w-pg-p1a-r2", now=(now_dt + timedelta(seconds=140)).isoformat()
    )
    assert a_p_done["task"]["status"] == "DONE"
    assert a_p_done["work"]["status"] == "COMPLETED"
    assert _dispatch_count(a_restarted2_repo, a_web["id"]) == 1
    assert _dispatch_count(a_restarted2_repo, a_partner["id"]) == 1
    with a_restarted2_repo.short_tx(tenant_id) as conn:
        cv = work_repository.list_work_events(
            conn, tenant_id=tenant_id, work_id=a_work["id"], event_type="execution.correlation_verified"
        )
        assert cv and cv[0]["payload"]["reconciliation_token"] == a_web_tok
        assert cv[0]["payload"]["superseded_reconciliation_token"] == a_partner_tok

    # --- P1-B in PG: both reconcile orders recover after WEB initial ref == PARTNER ref ---
    for idx, order in enumerate(("WEB_FIRST", "PARTNER_FIRST"), start=1):
        _, _b_svc, b_work, b_tasks = _create_approved_dual_channel_work(
            app_database_url=app_database_url, tenant_id=tenant_id,
            case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
            actor_id=actor_id, connector=connector, now=now, due=due,
        )
        b_web, b_partner = b_tasks["WEB"], b_tasks["PARTNER"]
        b_worker = ExecutionWorker(repo.as_execution_storage(), connector)
        assert b_worker.dispatch_task(
            tenant_id, b_partner["id"], holder=f"w-pg-p1b-{idx}", now=exec_now,
            simulate_response_lost=True, aggregate=False,
        )["task"]["status"] == "UNKNOWN"
        b_partner_ref = connector._backend[(tenant_id, b_partner["business_key"])].external_reference

        def _wrap_bad_ref(*args, _ref=b_partner_ref, **kwargs):
            return dataclasses.replace(orig_submit(*args, **kwargs), external_reference=_ref)

        connector.submit_publication = _wrap_bad_ref  # type: ignore[method-assign]
        assert b_worker.dispatch_task(
            tenant_id, b_web["id"], holder=f"w-pg-p1b-{idx}", now=exec_now, aggregate=False
        )["task"]["status"] == "WAITING"
        connector.submit_publication = orig_submit  # type: ignore[method-assign]
        b_web_ref = connector._backend[(tenant_id, b_web["business_key"])].external_reference

        connector.advance_review(tenant_id, b_web["business_key"], "LIVE_VERIFIED")
        connector.advance_review(tenant_id, b_partner["business_key"], "LIVE_VERIFIED")
        b_restarted_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
        b_restarted = ExecutionWorker(b_restarted_repo.as_execution_storage(), connector)
        first_t, second_t = (b_web, b_partner) if order == "WEB_FIRST" else (b_partner, b_web)
        assert b_restarted.reconcile_task(
            tenant_id, first_t["id"], holder=f"w-pg-p1b-{idx}-r", now=(now_dt + timedelta(seconds=120)).isoformat()
        )["task"]["status"] == "DONE"
        r2 = b_restarted.reconcile_task(
            tenant_id, second_t["id"], holder=f"w-pg-p1b-{idx}-r", now=(now_dt + timedelta(seconds=130)).isoformat()
        )
        assert r2["task"]["status"] == "DONE"
        assert r2["work"]["status"] == "COMPLETED"
        assert _dispatch_count(b_restarted_repo, b_web["id"]) == 1
        assert _dispatch_count(b_restarted_repo, b_partner["id"]) == 1
        with b_restarted_repo.short_tx(tenant_id) as conn:
            evs = work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=b_work["id"])
            assert sorted(e["external_ref"] for e in evs) == sorted([b_web_ref, b_partner_ref])
            cv_b = work_repository.list_work_events(
                conn, tenant_id=tenant_id, work_id=b_work["id"], event_type="execution.correlation_verified"
            )
            assert len(cv_b) == 2

    # --- P1-B negative control in PG: genuine cross-task spoofing stays UNKNOWN ---
    _, _n_svc, n_work, n_tasks = _create_approved_dual_channel_work(
        app_database_url=app_database_url, tenant_id=tenant_id,
        case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
        actor_id=actor_id, connector=connector, now=now, due=due,
    )
    n_web, n_partner = n_tasks["WEB"], n_tasks["PARTNER"]
    n_worker = ExecutionWorker(repo.as_execution_storage(), connector)
    n_worker.dispatch_task(tenant_id, n_web["id"], holder="w-pg-neg", now=exec_now, simulate_response_lost=True, aggregate=False)
    n_worker.dispatch_task(tenant_id, n_partner["id"], holder="w-pg-neg", now=exec_now, aggregate=False)
    n_partner_ref = connector._backend[(tenant_id, n_partner["business_key"])].external_reference
    orig_rec = connector.reconcile

    def _spoof_rec(t, b, tok, ts):
        if b == n_web["business_key"]:
            return Pending(n_partner_ref, tok, "WAITING_CHANNEL_REVIEW", ("ev-pg-spoof",), ts)
        return orig_rec(t, b, tok, ts)

    connector.reconcile = _spoof_rec  # type: ignore[method-assign]
    n_res = n_worker.reconcile_task(
        tenant_id, n_web["id"], holder="w-pg-neg-r", now=(now_dt + timedelta(seconds=120)).isoformat()
    )
    connector.reconcile = orig_rec  # type: ignore[method-assign]
    assert n_res["task"]["status"] == "UNKNOWN"
    with repo.short_tx(tenant_id) as conn:
        assert work_repository.list_work_events(
            conn, tenant_id=tenant_id, work_id=n_work["id"], event_type="execution.correlation_verified"
        ) == []
        inc = work_repository.list_work_events(
            conn, tenant_id=tenant_id, work_id=n_work["id"], event_type="execution.verification_incomplete"
        )
        assert inc and "EXTERNAL_REF_MISMATCH" in inc[-1]["payload"]["verification_reasons"]


def test_sibling_submission_to_listing_mapping_protects_submission_ref_in_pg(
    app_database_url: str, admin_database_url: str
) -> None:
    """PG 16.2 回歸：兄弟合法 submission_ref→listing_id 映射不得釋放 P 或誤寫完成證據。"""
    import dataclasses

    from db.repository import db, work_repository
    from services.execution.worker import ExecutionWorker
    from services.workbench.repository import PostgresWorkbenchRepository

    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=60)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)
    orig_reconcile = connector.reconcile

    def _dispatch_count(wb_repo: PostgresWorkbenchRepository, task_id: str) -> int:
        with wb_repo.short_tx(tenant_id) as conn:
            return int(
                conn.execute(
                    "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s AND attempt_kind = 'DISPATCH'",
                    (tenant_id, task_id),
                ).fetchone()[0]
            )

    for order in ("WEB_FIRST", "PARTNER_FIRST"):
        repo, svc, work, tasks = _create_approved_dual_channel_work(
            app_database_url=app_database_url,
            tenant_id=tenant_id,
            case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
            actor_id=actor_id,
            connector=connector,
            now=now,
            due=due,
        )
        web, partner = tasks["WEB"], tasks["PARTNER"]
        w0 = ExecutionWorker(repo.as_execution_storage(), connector)
        assert w0.dispatch_task(
            tenant_id, web["id"], holder=f"w0-{order}", now=exec_now, simulate_response_lost=True, aggregate=False
        )["task"]["status"] == "UNKNOWN"
        assert w0.dispatch_task(
            tenant_id, partner["id"], holder=f"w0-{order}", now=exec_now, aggregate=False
        )["task"]["status"] == "WAITING"
        p_sub = connector._backend[(tenant_id, partner["business_key"])].external_reference
        w_sub = connector._backend[(tenant_id, web["business_key"])].external_reference
        connector.advance_review(tenant_id, web["business_key"], "LIVE_VERIFIED")
        connector.advance_review(tenant_id, partner["business_key"], "LIVE_VERIFIED")

        web_calls = {"n": 0}

        def _wrapped(t, b, tok, ts, _orig=orig_reconcile, _p=p_sub, _wb=web["business_key"], _pb=partner["business_key"], _wc=web_calls):
            z = _orig(t, b, tok, ts)
            if b == _pb:
                return dataclasses.replace(
                    z,
                    external_reference="listing-partner-123",
                    data={**z.data, "submission_ref": _p, "listing_id": "listing-partner-123"},
                )
            if b == _wb:
                _wc["n"] += 1
                if _wc["n"] == 1:
                    return dataclasses.replace(z, external_reference=_p, data={**z.data, "listing_id": _p})
            return z

        connector.reconcile = _wrapped  # type: ignore[method-assign]
        try:
            if order == "WEB_FIRST":
                r_w1 = ExecutionWorker(
                    PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                    connector,
                ).reconcile_task(tenant_id, web["id"], holder="w1", now=(now_dt + timedelta(seconds=120)).isoformat())
                assert r_w1["task"]["status"] == "UNKNOWN"
                r_p1 = ExecutionWorker(
                    PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                    connector,
                ).reconcile_task(tenant_id, partner["id"], holder="w2", now=(now_dt + timedelta(seconds=130)).isoformat())
                assert r_p1["task"]["status"] == "DONE"
                r_p2 = ExecutionWorker(
                    PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                    connector,
                ).reconcile_task(tenant_id, partner["id"], holder="w3", now=(now_dt + timedelta(seconds=140)).isoformat())
                assert r_p2["task"]["status"] == "DONE"
            else:
                r_p1 = ExecutionWorker(
                    PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                    connector,
                ).reconcile_task(tenant_id, partner["id"], holder="w1", now=(now_dt + timedelta(seconds=120)).isoformat())
                assert r_p1["task"]["status"] == "DONE"
                r_w1 = ExecutionWorker(
                    PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                    connector,
                ).reconcile_task(tenant_id, web["id"], holder="w2", now=(now_dt + timedelta(seconds=130)).isoformat())
                assert r_w1["task"]["status"] == "UNKNOWN"

            # Verify zero correlation_verified and zero WEB evidence before real readback
            check_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
            with check_repo.short_tx(tenant_id) as conn:
                assert work_repository.list_work_events(
                    conn, tenant_id=tenant_id, work_id=work["id"], event_type="execution.correlation_verified"
                ) == []
                evs_mid = work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=work["id"])
                assert [(str(e["task_id"]), e["external_ref"]) for e in evs_mid] == [(partner["id"], "listing-partner-123")]

            # Inbox cross-task spoofing referencing P or listing-partner-123 stays rejected
            in_bad_p = svc.process_inbound_event(
                tenant_id=tenant_id, task_id=web["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"evt-pg-map-bad-p-{order}", producer="ota", outcome="PENDING",
                connector_account_id=account_id, environment="MOCK",
                external_ref=p_sub, reconciliation_token=connector._token(tenant_id, web["business_key"]),
                channel="WEB", source_sequence=1, now=(now_dt + timedelta(seconds=145)).isoformat(),
            )
            assert not in_bad_p["applied"]
            assert "EXTERNAL_REF_MISMATCH" in in_bad_p["verification_reasons"]
            in_bad_l = svc.process_inbound_event(
                tenant_id=tenant_id, task_id=web["id"], event_id=str(uuid.uuid4()),
                source_event_id=f"evt-pg-map-bad-l-{order}", producer="ota", outcome="PENDING",
                connector_account_id=account_id, environment="MOCK",
                external_ref="listing-partner-123", reconciliation_token=connector._token(tenant_id, web["business_key"]),
                channel="WEB", source_sequence=2, now=(now_dt + timedelta(seconds=146)).isoformat(),
            )
            assert not in_bad_l["applied"]
            assert "EXTERNAL_REF_MISMATCH" in in_bad_l["verification_reasons"]

            # Real WEB readback recovers cleanly without resend
            final_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
            r_w2 = ExecutionWorker(final_repo.as_execution_storage(), connector).reconcile_task(
                tenant_id, web["id"], holder="w4", now=(now_dt + timedelta(seconds=150)).isoformat()
            )
            assert r_w2["task"]["status"] == "DONE"
            assert r_w2["work"]["status"] == "COMPLETED"
            assert _dispatch_count(final_repo, web["id"]) == 1
            assert _dispatch_count(final_repo, partner["id"]) == 1
            with final_repo.short_tx(tenant_id) as conn:
                evs_end = work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=work["id"])
                assert sorted(e["external_ref"] for e in evs_end) == sorted([w_sub, "listing-partner-123"])
                assert work_repository.list_work_events(
                    conn, tenant_id=tenant_id, work_id=work["id"], event_type="execution.correlation_verified"
                ) == []
        finally:
            connector.reconcile = orig_reconcile  # type: ignore[method-assign]


def test_invalid_sibling_succeeded_probe_cannot_release_ref_in_pg(
    app_database_url: str, admin_database_url: str
) -> None:
    """PG 16.2 回歸（5fb8e256 P1）：兄弟 Succeeded 缺失/過期來源版本或後置條件未通過，不得釋放 P。"""
    import dataclasses

    from db.repository import db, work_repository
    from services.execution.worker import ExecutionWorker
    from services.workbench.repository import PostgresWorkbenchRepository

    ctx = setup_store(admin_database_url, app_database_url)
    tenant_id, actor_id, account_id = ctx["tenant_id"], ctx["actor"], ctx["account_id"]
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    exec_now = (now_dt + timedelta(seconds=60)).isoformat()
    due = (now_dt + timedelta(hours=2)).isoformat()
    cap_t = (now_dt - timedelta(minutes=10)).isoformat()
    t_conflict = (now_dt + timedelta(seconds=120)).isoformat()
    t_recover_1 = (now_dt + timedelta(seconds=130)).isoformat()
    t_recover_2 = (now_dt + timedelta(seconds=140)).isoformat()

    connector = make_mock_connector(tenant_id, account_id, cap_t)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
    with repo.short_tx(tenant_id) as conn:
        record_publication_capability(conn, tenant_id=tenant_id, account_id=account_id, checked_at=cap_t)
    orig_reconcile = connector.reconcile

    def _dispatch_count(wb_repo: PostgresWorkbenchRepository, task_id: str) -> int:
        with wb_repo.short_tx(tenant_id) as conn:
            return int(
                conn.execute(
                    "SELECT count(*) FROM execution_attempt WHERE tenant_id = %s AND task_id = %s AND attempt_kind = 'DISPATCH'",
                    (tenant_id, task_id),
                ).fetchone()[0]
            )

    for variant in ("missing_rev", "stale_rev", "bad_sales_state"):
        for order in ("WEB_FIRST", "PARTNER_FIRST"):
            repo, _svc, work, tasks = _create_approved_dual_channel_work(
                app_database_url=app_database_url,
                tenant_id=tenant_id,
                case_id=create_store_case(app_database_url, tenant_id=tenant_id, actor_id=actor_id),
                actor_id=actor_id,
                connector=connector,
                now=now,
                due=due,
            )
            web, partner = tasks["WEB"], tasks["PARTNER"]
            w0 = ExecutionWorker(repo.as_execution_storage(), connector)
            assert w0.dispatch_task(
                tenant_id, web["id"], holder=f"w0-{variant}-{order}", now=exec_now, simulate_response_lost=True, aggregate=False
            )["task"]["status"] == "UNKNOWN"
            assert w0.dispatch_task(
                tenant_id, partner["id"], holder=f"w0-{variant}-{order}", now=exec_now, aggregate=False
            )["task"]["status"] == "WAITING"
            p_ref = connector._backend[(tenant_id, partner["business_key"])].external_reference
            w_ref = connector._backend[(tenant_id, web["business_key"])].external_reference
            connector.advance_review(tenant_id, web["business_key"], "LIVE_VERIFIED")
            connector.advance_review(tenant_id, partner["business_key"], "LIVE_VERIFIED")

            def _wrapped(t, b, tok, ts, _orig=orig_reconcile, _p=p_ref, _wb=web["business_key"], _pb=partner["business_key"], _var=variant):
                z = _orig(t, b, tok, ts)
                if ts == t_conflict:
                    if b == _wb:
                        return dataclasses.replace(z, external_reference=_p)
                    if b == _pb:
                        if _var == "missing_rev":
                            return dataclasses.replace(z, external_reference="unrelated-123", source_revision=None)
                        if _var == "stale_rev":
                            return dataclasses.replace(z, external_reference="unrelated-123", source_revision="stale")
                        return dataclasses.replace(
                            z, external_reference="unrelated-123", data={**z.data, "observed_sales_state": "SUBMITTED"}
                        )
                return z

            connector.reconcile = _wrapped  # type: ignore[method-assign]
            try:
                if order == "WEB_FIRST":
                    r_w1 = ExecutionWorker(
                        PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                        connector,
                    ).reconcile_task(tenant_id, web["id"], holder="w1", now=t_conflict)
                    assert r_w1["task"]["status"] == "UNKNOWN"
                else:
                    r_p1 = ExecutionWorker(
                        PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                        connector,
                    ).reconcile_task(tenant_id, partner["id"], holder="w1", now=t_conflict)
                    assert r_p1["task"]["status"] == "VERIFYING"
                    r_w1 = ExecutionWorker(
                        PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                        connector,
                    ).reconcile_task(tenant_id, web["id"], holder="w2", now=t_conflict)
                    assert r_w1["task"]["status"] == "UNKNOWN"

                check_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
                with check_repo.short_tx(tenant_id) as conn:
                    assert work_repository.list_work_events(
                        conn, tenant_id=tenant_id, work_id=work["id"], event_type="execution.correlation_verified"
                    ) == []
                    assert [
                        e for e in work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=work["id"])
                        if str(e["task_id"]) == web["id"]
                    ] == []

                r_p2 = ExecutionWorker(
                    PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id).as_execution_storage(),
                    connector,
                ).reconcile_task(tenant_id, partner["id"], holder="w3", now=t_recover_1)
                assert r_p2["task"]["status"] == "DONE"
                final_repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor_id)
                r_w2 = ExecutionWorker(final_repo.as_execution_storage(), connector).reconcile_task(
                    tenant_id, web["id"], holder="w4", now=t_recover_2
                )
                assert r_w2["task"]["status"] == "DONE"
                assert r_w2["work"]["status"] == "COMPLETED"
                assert _dispatch_count(final_repo, web["id"]) == 1
                assert _dispatch_count(final_repo, partner["id"]) == 1
                with final_repo.short_tx(tenant_id) as conn:
                    evs_end = work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=work["id"])
                    assert sorted(e["external_ref"] for e in evs_end) == sorted([w_ref, p_ref])
                    assert work_repository.list_work_events(
                        conn, tenant_id=tenant_id, work_id=work["id"], event_type="execution.correlation_verified"
                    ) == []
            finally:
                connector.reconcile = orig_reconcile  # type: ignore[method-assign]
