"""FV1-EXECUTION inbox 去重/亂序/矛盾、UNKNOWN 逾期升級與排程重驗的 PostgreSQL 實測。"""
from __future__ import annotations

import hashlib
import uuid

import psycopg

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import case_repository, db, execution_repository, full_v1, outbox_inbox_repository, work_repository
from db.seeds import full_v1 as seed
from services.execution import engine
from services.execution.worker import ExecutionWorker, PostgresExecutionStorage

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


def test_schedule_revalidates_source_version_and_owner_and_already_sent(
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
        conn.execute("INSERT INTO source_account VALUES (%s, %s, %s, 'OTA')", (tenant_id, store["account"], store["source"]))
        full_v1.record_source(conn, seed.source(store), version_id=store["version"], revision=1, fragment_ref="terms", confirmed=True)

        due_ok_task = str(uuid.uuid4())
        sent_task = str(uuid.uuid4())
        stale_owner_task = str(uuid.uuid4())
        for tid, key, owner_rev in (
            (due_ok_task, "sched:ok", 0),
            (sent_task, "sched:sent", 0),
            (stale_owner_task, "sched:stale-owner", 0),
        ):
            execution_repository.create_execution_task(
                conn, tenant_id=tenant_id, task_id=tid, work_id=work_id, kind="ACTION",
                operation="publication.update", business_key=key, request_hash=HASH,
                request_snapshot={"channel": "WEB", "resource_revision": 1},
                postcondition_version="v1", postcondition={}, owner_revision=owner_rev,
            )
            conn.execute(
                "INSERT INTO operation_schedule VALUES (%s, %s, %s, %s, 1, %s, 'SCHEDULED')",
                (tenant_id, work_id, tid, store["version"], NOW),
            )
        # sent_task 標記已送出但未判定；stale_owner_task 在 bump owner_revision 後應被擋下
        claimed = execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant_id, task_id=sent_task, holder="prev", now=NOW,
            lease_until="2026-12-16T00:00:05+00:00",
        )
        execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=sent_task, expected_revision=claimed["revision"],
            new_status="UNKNOWN", fence_token=claimed["lease_fence_token"],
        )
        execution_repository.release_lease(
            conn, tenant_id=tenant_id, task_id=sent_task, fence_token=claimed["lease_fence_token"]
        )
        # 情況 1：未送出項因來源改版/撤回被標 REASSESS，但已送出的 sent_task 仍走 RECONCILE
        full_v1.record_source(
            conn, dict(seed.source(store), usage="HISTORICAL_ONLY"),
            version_id=store["version"], revision=2, fragment_ref="withdrawn", confirmed=True,
        )
        decisions = engine.evaluate_due_schedules(conn, tenant_id=tenant_id, as_of=NOW)
        by_key = {d["business_key"]: d for d in decisions}
        assert by_key["sched:ok"]["action"] == "REASSESS"
        assert by_key["sched:stale-owner"]["action"] == "REASSESS"
        assert by_key["sched:sent"]["action"] == "RECONCILE"

        # 情況 2：來源恢復新版 ACTIVE，但人工接手使 owner_revision 落後 -> BLOCK(OWNER_REVISION_STALE)
        full_v1.record_source(
            conn, dict(seed.source(store), source_revision="etag-2", observed_at="2026-12-16T00:01:00Z"),
            version_id=store["version"], revision=3, fragment_ref="terms-v3", confirmed=True,
        )
        conn.execute(
            "UPDATE operation_schedule SET source_version_revision = 3 WHERE tenant_id = %s AND task_id IN (%s, %s)",
            (tenant_id, due_ok_task, stale_owner_task),
        )
        case_repository.take_over_ownership(
            conn, tenant_id=tenant_id, case_id=case_id,
            new_owner={"actor_kind": "EMPLOYEE", "actor_id": str(actor)},
        )
        decisions2 = engine.evaluate_due_schedules(
            conn, tenant_id=tenant_id, as_of="2026-12-16T00:02:00+00:00",
            escalation_owner={"actor_kind": "EMPLOYEE", "actor_id": str(actor)},
        )
        by_key2 = {d["business_key"]: d for d in decisions2}
        assert by_key2["sched:ok"]["action"] == "BLOCK"
        assert "OWNER_REVISION_STALE" in by_key2["sched:ok"]["reasons"]
        assert by_key2["sched:sent"]["action"] == "RECONCILE"

        # 情況 3：capability_evidence 商家同意撤回 -> BLOCK(CAPABILITY_UNAVAILABLE)；恢復後通過
        conn.execute(
            """
            UPDATE execution_task SET owner_revision = 1
            WHERE tenant_id = %s AND id = %s
            """,
            (tenant_id, due_ok_task),
        )
        conn.execute(
            """
            INSERT INTO capability_evidence
                (tenant_id, account_id, operation, environment, contract_version, api_product_version,
                 checked_at, support, authorization_state, merchant_consent, operational_availability,
                 production_enabled, evidence_ref)
            VALUES (%s, %s, 'publication.update', 'TEST', 'v1', 'api-1',
                    '2026-12-16T00:02:30+00:00', 'SUPPORTED', 'ACTIVE', 'WITHDRAWN', 'AVAILABLE',
                    false, 'cap-withdrawn')
            """,
            (tenant_id, store["account"]),
        )
        decisions3 = engine.evaluate_due_schedules(
            conn, tenant_id=tenant_id, as_of="2026-12-16T00:03:00+00:00",
        )
        by_key3 = {d["business_key"]: d for d in decisions3}
        assert by_key3["sched:ok"]["action"] == "BLOCK"
        assert "CAPABILITY_UNAVAILABLE" in by_key3["sched:ok"]["reasons"]
        assert by_key3["sched:sent"]["action"] == "RECONCILE"

        conn.execute(
            """
            INSERT INTO capability_evidence
                (tenant_id, account_id, operation, environment, contract_version, api_product_version,
                 checked_at, support, authorization_state, merchant_consent, operational_availability,
                 production_enabled, evidence_ref)
            VALUES (%s, %s, 'publication.update', 'TEST', 'v1', 'api-1',
                    '2026-12-16T00:03:30+00:00', 'SUPPORTED', 'ACTIVE', 'GRANTED', 'AVAILABLE',
                    false, 'cap-granted')
            """,
            (tenant_id, store["account"]),
        )
        decisions4 = engine.evaluate_due_schedules(
            conn, tenant_id=tenant_id, as_of="2026-12-16T00:04:00+00:00",
        )
        by_key4 = {d["business_key"]: d for d in decisions4}
        assert by_key4["sched:ok"]["action"] == "DISPATCH"
