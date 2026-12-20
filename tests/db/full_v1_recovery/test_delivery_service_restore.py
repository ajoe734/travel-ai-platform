"""FV1-RECOVERY-DEV-6：正式通知服務跨 PostgreSQL 還原的送達證據。

此案例刻意不沿用 DEV-5 的 ``notification-v1`` 演練資料或其自訂完成
判定；通知由正式履約流程排程，還原後僅呼叫 delivery service 的
``review`` / ``receive``。供應商邊界為 Mock，沒有真實渠道 I/O。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from db.repository import db, execution_repository, full_v1, work_repository
from scripts.full_v1_recovery import (
    SOURCE_MARKER,
    TARGET_MARKER,
    _check_empty_and_marker,
    _sanitize_stderr,
    find_pg_tool,
    pg_subprocess_env,
)
from services.delivery.orders import CONTRACT, Notice
from services.delivery.policy_events import append_policy_event
from services.delivery.service import receive, review
from services.fulfillment.service import FulfillmentService
from tests.db.full_v1_execution._helpers import (
    create_store_case,
    make_mock_connector,
    setup_store,
)
from tests.db.full_v1_recovery.test_restore_rehearsal import mark_recovery_pair, recovery_sandbox
from tests.db.test_fulfillment_workflow import _accept_and_approve, connector
from tests.full_v1.booking.test_quote_availability import catalog_for


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    """不要讓 tests/db/conftest.py 對維護庫先行遷移或建立角色。"""
    pass


def _connect_store(dsn: str, actor: str):
    conn = db.connect(dsn)
    with conn.transaction():
        conn.execute("SELECT set_config('app.actor_id', %s, false)", (actor,))
    return conn


def _seed_formal_unknown(source_admin: dict[str, str], source_app: dict[str, str]) -> dict[str, object]:
    """以 production path 建立唯一一次 UNKNOWN 通知派送，不自行造 task。"""
    admin_dsn, app_dsn = make_conninfo(**source_admin), make_conninfo(**source_app)
    store = setup_store(admin_dsn, app_dsn)
    tenant, actor = store["tenant_id"], store["actor"]
    booking_connector = connector.__wrapped__(tenant)
    service = FulfillmentService(
        booking_connector,
        catalog=catalog_for(tenant, booking_connector, "fulfillment-test-session"),
        worker_connection_factory=lambda: _connect_store(app_dsn, actor),
    )
    delivery = Mock()
    delivery.authorize.return_value = True
    source = dict(connector_account_id=store["account_id"], environment="MOCK", producer="recovery-notify")
    delivery.plan.return_value = [Notice("VOUCHER", "recovery-channel", **source, voucher_ref="restore@v1", required=True)]
    delivery.send.side_effect = TimeoutError()
    service._delivery, service._worker_actor_id = delivery, actor

    with _connect_store(app_dsn, actor) as conn:
        case_id = create_store_case(app_dsn, tenant_id=tenant, actor_id=actor)
        accepted, approved = _accept_and_approve(service, conn, tenant, case_id)
        with db.tenant_transaction(conn, tenant):
            descriptor = replace(
                make_mock_connector(tenant, store["account_id"], "2026-12-01T00:00:00Z", contract_version=CONTRACT)
                .describe_capability("publication.update"),
                capability_key="notification.send",
            )
            from db.repository import full_v1
            full_v1.record_capability(conn, tenant_id=tenant, descriptor=descriptor, contract_version=CONTRACT)
            for kind in ("ACTIVE", "GRANTED"):
                append_policy_event(conn, tenant_id=tenant, subject_id=accepted["work"]["principal"]["actor_id"],
                                    channel_id="recovery-channel", resource_revision=1, event_type=kind,
                                    purpose="SERVICE" if kind == "GRANTED" else None,
                                    expires_at="2099-01-01T00:00:00+00:00", **source)
        service.dispatch_booking(conn, tenant_id=tenant, task_id=approved["task"]["id"], holder="seed",
                                 now="2026-12-01T00:10:00+00:00")
        with db.tenant_transaction(conn, tenant):
            note = conn.execute("SELECT id FROM notification_condition WHERE tenant_id=%s AND work_id=%s", (tenant, accepted["work"]["id"])).fetchone()[0]
        unknown = service.send_notification(tenant_id=tenant, work_id=accepted["work"]["id"], notification_id=str(note))
        assert unknown["status"] == "UNKNOWN" and delivery.send.call_count == 1
        sent = delivery.send.call_args.kwargs
        assert sent["tenant_id"] == tenant
        assert sent["business_key"]
        assert sent["attempt_id"]
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            task = conn.execute("""SELECT id, business_key FROM execution_task
                                   WHERE tenant_id=%s AND work_id=%s AND operation='notification.send'
                                   ORDER BY created_at""", (tenant, accepted["work"]["id"])).fetchone()
            assert task
            attempt = conn.execute("""SELECT id FROM execution_attempt WHERE tenant_id=%s AND task_id=%s
                                      AND attempt_kind='DISPATCH' ORDER BY attempt_no""", (tenant, task[0])).fetchone()
            assert attempt
    other_actor = str(uuid4())
    with psycopg.connect(**source_admin, autocommit=True) as admin:
        admin.execute("INSERT INTO store_membership (tenant_id, actor_id, login_role) VALUES (%s, %s, %s)",
                      (store["south_tenant_id"], other_actor, source_app["user"]))
    return {"tenant": tenant, "work": accepted["work"]["id"], "notification": str(note), "source": source,
            "actor": actor, "other_actor": other_actor, "task_id": str(task[0]), "business_key": task[1],
            "attempt_id": str(attempt[0]), "south_tenant_id": store["south_tenant_id"],
            "sent_business_key": sent["business_key"], "sent_attempt_id": sent["attempt_id"], "delivery": delivery}


def test_formal_delivery_service_restore_review_receipt_and_replay(recovery_sandbox, capsys):
    """UNKNOWN 不重送；合法 DELIVERY 的唯一證據只由正式 receive 寫入。"""
    env, cfg, maint_cfg = recovery_sandbox
    mark_recovery_pair(maint_cfg, cfg)
    source_admin, target_admin = cfg["source_admin"], cfg["target_admin"]
    from db import migrate
    with psycopg.connect(**source_admin, autocommit=True) as admin:
        _check_empty_and_marker(admin, source_admin["dbname"], SOURCE_MARKER, "來源未標記", "來源非空")
        migrate.upgrade(admin, migrate.discover_migrations(), None)
    seeded = _seed_formal_unknown(source_admin, cfg["source_app"])

    pg_dump, pg_restore = find_pg_tool("pg_dump"), find_pg_tool("pg_restore")
    with tempfile.TemporaryDirectory(prefix="fv1-delivery-service-") as directory:
        dump = Path(directory) / "delivery.dump"
        started = time.perf_counter()
        dumped = subprocess.run([pg_dump, "--format=custom", "--no-owner", "--host=127.0.0.1",
            f"--port={source_admin['port']}", "--username=postgres", f"--dbname={source_admin['dbname']}", f"--file={dump}"],
            env=pg_subprocess_env(source_admin["password"]), text=True, capture_output=True, timeout=120)
        dump_ms = round((time.perf_counter() - started) * 1000, 3)
        assert dumped.returncode == 0, _sanitize_stderr(dumped.stderr, (source_admin["password"],))
        with psycopg.connect(**target_admin, autocommit=True) as admin:
            _check_empty_and_marker(admin, target_admin["dbname"], TARGET_MARKER, "目標未標記", "目標非空")
        started = time.perf_counter()
        restored = subprocess.run([pg_restore, "--exit-on-error", "--single-transaction", "--no-owner", "--host=127.0.0.1",
            f"--port={target_admin['port']}", "--username=postgres", f"--dbname={target_admin['dbname']}", str(dump)],
            env=pg_subprocess_env(target_admin["password"]), text=True, capture_output=True, timeout=120)
        restore_ms = round((time.perf_counter() - started) * 1000, 3)
        assert restored.returncode == 0, _sanitize_stderr(restored.stderr, (target_admin["password"],))
        dump_info = {"bytes": dump.stat().st_size, "sha256": hashlib.sha256(dump.read_bytes()).hexdigest()}

    scope = dict(tenant_id=seeded["tenant"], work_id=seeded["work"], notification_id=seeded["notification"])
    app_dsn = make_conninfo(**cfg["target_app"])
    # 另一據點 actor 可讀自己的據點，但即使同一 app login 也不能讀取或完成原通知。
    with _connect_store(app_dsn, seeded["other_actor"]) as conn:
        with full_v1.store_transaction(conn, tenant_id=seeded["south_tenant_id"], actor_id=seeded["other_actor"]):
            assert str(conn.execute("SELECT id FROM tenant WHERE id=%s", (seeded["south_tenant_id"],)).fetchone()[0]) == seeded["south_tenant_id"]
        with pytest.raises(PermissionError, match="store access denied"):
            with full_v1.store_transaction(conn, tenant_id=scope["tenant_id"], actor_id=seeded["other_actor"]):
                review(conn, **scope)

    # 重新建立 target app 連線後，兩次正式 review 都保持 UNKNOWN，沒有派送入口。
    with _connect_store(app_dsn, seeded["actor"]) as conn:
        with full_v1.store_transaction(conn, tenant_id=scope["tenant_id"], actor_id=seeded["actor"]):
            first, second = review(conn, **scope), review(conn, **scope)
            assert (first["status"], second["status"], first["next_action"], second["next_action"]) == ("UNKNOWN", "UNKNOWN", "RECONCILE", "RECONCILE")
            assert seeded["attempt_id"] in first["attempts"] and seeded["attempt_id"] in second["attempts"]
            task = execution_repository.get_execution_task_by_business_key(
                conn, tenant_id=scope["tenant_id"], operation="notification.send", business_key=seeded["business_key"])
            assert str(task["id"]) == seeded["task_id"]
            assert seeded["sent_business_key"] == seeded["business_key"]
            assert seeded["sent_attempt_id"] == seeded["attempt_id"]
            assert task["status"] == "UNKNOWN" and task["postcondition_version"] == CONTRACT
            assert conn.execute("SELECT count(*) FROM execution_attempt WHERE tenant_id=%s AND task_id=%s AND attempt_kind='DISPATCH'", (scope["tenant_id"], task["id"])).fetchone()[0] == 1
            with pytest.raises(ValueError, match="unknown delivery task"):
                receive(conn, **dict(scope, work_id="00000000-0000-4000-8000-000000000001"),
                        attempt_id=seeded["attempt_id"], source_event_id="wrong-work", kind="DELIVERED",
                        source=seeded["source"])
            wrong_work_task = execution_repository.get_execution_task(conn, tenant_id=scope["tenant_id"], task_id=task["id"])
            wrong_work_condition = conn.execute("SELECT status, evidence_id FROM notification_condition WHERE tenant_id=%s AND id=%s", (scope["tenant_id"], scope["notification_id"])).fetchone()
            assert wrong_work_task["status"] == "UNKNOWN" and wrong_work_condition == ("UNKNOWN", None)
            wrong = receive(conn, **scope, attempt_id=seeded["attempt_id"], source_event_id="wrong-source", kind="DELIVERED", source=dict(seeded["source"], producer="wrong"))
            assert wrong["status"] == "UNKNOWN" and wrong["unlinked"]
            unresolved_work = work_repository.get_work(conn, tenant_id=scope["tenant_id"], work_id=scope["work_id"])
            after_wrong = execution_repository.get_execution_task(conn, tenant_id=scope["tenant_id"], task_id=task["id"])
            condition = conn.execute("SELECT status, evidence_id FROM notification_condition WHERE tenant_id=%s AND id=%s", (scope["tenant_id"], scope["notification_id"])).fetchone()
            assert after_wrong["status"] == "UNKNOWN" and unresolved_work["status"] != "COMPLETED"
            assert condition == ("UNKNOWN", None)
            assert conn.execute("SELECT count(*) FROM completion_evidence WHERE tenant_id=%s AND task_id=%s AND evidence_type='NOTIFICATION_DELIVERED'", (scope["tenant_id"], task["id"])).fetchone()[0] == 0
            delivered = receive(conn, **scope, attempt_id=seeded["attempt_id"], source_event_id="delivered-source", kind="DELIVERED", source=seeded["source"])
            replayed = receive(conn, **scope, attempt_id=seeded["attempt_id"], source_event_id="delivered-source", kind="DELIVERED", source=seeded["source"])
            evidence = conn.execute("""SELECT id, work_id, task_id FROM completion_evidence
                                       WHERE tenant_id=%s AND task_id=%s AND evidence_type='NOTIFICATION_DELIVERED'""", (scope["tenant_id"], task["id"])).fetchall()
            condition = conn.execute("SELECT status, evidence_id FROM notification_condition WHERE tenant_id=%s AND id=%s", (scope["tenant_id"], scope["notification_id"])).fetchone()
            completed_task = execution_repository.get_execution_task(conn, tenant_id=scope["tenant_id"], task_id=task["id"])
            assert delivered["status"] == replayed["status"] == "DELIVERED"
            assert len(evidence) == 1 and tuple(map(str, evidence[0][1:])) == (scope["work_id"], seeded["task_id"])
            assert condition == ("DELIVERED", evidence[0][0])
            assert completed_task["status"] == "DONE"
            dispatch_count = conn.execute("SELECT count(*) FROM execution_attempt WHERE tenant_id=%s AND task_id=%s AND attempt_kind='DISPATCH'", (scope["tenant_id"], task["id"])).fetchone()[0]
            evidence_count = conn.execute("SELECT count(*) FROM completion_evidence WHERE tenant_id=%s AND task_id=%s AND evidence_type='NOTIFICATION_DELIVERED'", (scope["tenant_id"], task["id"])).fetchone()[0]
            assert dispatch_count == 1 and evidence_count == 1
            assert work_repository.get_work(conn, tenant_id=scope["tenant_id"], work_id=scope["work_id"])["status"] == "COMPLETED"
    assert seeded["delivery"].send.call_count == 1
    with capsys.disabled():
        print(json.dumps({"task": "FV1-RECOVERY-DEV-6", "dump": {**dump_info, "elapsed_ms": dump_ms},
            "restore": {"elapsed_ms": restore_ms}, "counts": {"dispatch": dispatch_count, "delivery_evidence": evidence_count},
            "external_simulated_writes": seeded["delivery"].send.call_count,
            "skipped": ["real provider channel", "production database"]}), flush=True)
