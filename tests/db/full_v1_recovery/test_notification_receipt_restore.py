"""FV1-RECOVERY-DEV-5：隔離 PostgreSQL 還原驗證通知回執來源與重啟後零重送。

僅使用隔離且具明確標記的可拋棄來源／目標資料庫執行遷移、pg_dump / pg_restore
及跨程序重新連線重播查核；不修改原卡 FV1-RECOVERY 演練腳本，也不取代其外部驗收。
"""
from __future__ import annotations

import dis
import hashlib
import inspect
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest

from connectors.idempotency import request_hash
from db import migrate
from db.repository import (
    case_repository,
    db,
    execution_repository,
    outbox_inbox_repository,
    work_repository,
)
from scripts.full_v1_recovery import (
    ProviderCallRecorder,
    REHEARSAL_ACTOR,
    REHEARSAL_LOCK_KEY,
    SOURCE_MARKER,
    StartupError,
    SyntheticNotificationMock,
    TARGET_MARKER,
    _check_empty_and_marker,
    _sanitize_stderr,
    _verify_app_role_posture,
    configuration,
    find_pg_tool,
    offline,
    pg_subprocess_env,
    require,
)
from services.delivery.notification_events import (
    append_notification_dispatch,
    append_notification_result,
)
from services.delivery.notification_state import project_notification
from services.delivery.policy_events import append_policy_event
from services.delivery.receipt_replay import (
    RECEIPT_SCHEMA,
    ReplayResult,
    _interleave,
    replay_notification,
)
from services.delivery.resend_policy import ResendDecision
from tests.db.full_v1_recovery.test_restore_rehearsal import (
    mark_recovery_pair,
    recovery_sandbox,
)

ROOT = Path(__file__).resolve().parents[3]

ACCOUNT_A = "00000000-0000-4000-8000-0000000001a1"
ACCOUNT_B = "00000000-0000-4000-8000-0000000002b2"
EXPECTED_SOURCE = {
    "connector_account_id": ACCOUNT_A,
    "environment": "MOCK",
    "producer": "sms-gateway-a",
}
ROUTE = {
    "subject_id": "guest-recovery",
    "channel_id": "sms-recovery",
    "purpose": "SERVICE",
    "kind": "NOTICE",
}

T_DISPATCH = "2026-12-01T00:10:00+00:00"
T_DISPATCH_LEASE = "2026-12-01T00:10:30+00:00"
T_RECONCILE_DUE = "2026-12-01T00:11:00+00:00"
T_RESTART = "2026-12-01T00:12:00+00:00"
T_RESTART_LEASE = "2026-12-01T00:12:30+00:00"
T_REPLAY_1 = "2026-12-01T00:13:00+00:00"
T_REPLAY_2 = "2026-12-01T00:14:00+00:00"
T_DEADLINE = "2026-12-02T00:00:00+00:00"
POLICY_EXPIRES = "2099-01-01T00:00:00+00:00"

TRACKED_TABLES = (
    "tenant",
    "store_membership",
    "case_record",
    "work",
    "execution_task",
    "execution_attempt",
    "execution_attempt_observation",
    "outbox_event",
    "inbox_event",
    "completion_evidence",
)


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    # 覆寫 tests/db/conftest.py 的自動遷移，避免對維護庫執行遷移。
    pass


def _delivery_evidence_candidate(replay: ReplayResult) -> tuple[str, str] | None:
    """只以正式 replay_notification 狀態判定是否可產生送達完成證據。"""
    if replay.state.status != "DELIVERED" or not replay.state.requirement_met:
        return None
    for receipt_id in replay.applied_receipts:
        attempt_id, kind = replay.state.receipts[receipt_id]
        if kind == "DELIVERED":
            return receipt_id, attempt_id
    return None


def _snapshot_notification_state(app_cfg: dict[str, str], tenants: dict[str, str]) -> dict[str, Any]:
    dsn = make_conninfo(**app_cfg)
    counts: dict[str, dict[str, int]] = {}
    keys: dict[str, dict[str, list[Any]]] = {}
    with db.connect(dsn) as conn:
        conn.read_only = True
        for label, tenant_id in tenants.items():
            with db.tenant_transaction(conn, tenant_id):
                require(conn.execute("SELECT current_user").fetchone() == ("app_role",), "必須以 app_role 讀取快照")
                require(int(conn.execute("SELECT count(*) FROM tenant").fetchone()[0]) == 1, "RLS 下應僅可見本租戶")
                require(
                    int(conn.execute("SELECT count(*) FROM store_membership").fetchone()[0]) == 1,
                    "RLS 下應僅可見本租戶有效成員資格",
                )
                tenant_counts = {
                    "tenant": int(conn.execute("SELECT count(*) FROM tenant WHERE id = %s", (tenant_id,)).fetchone()[0])
                }
                for table in TRACKED_TABLES[1:]:
                    row = conn.execute(
                        sql.SQL("SELECT count(*) FROM {} WHERE tenant_id = %s").format(sql.Identifier(table)),
                        (tenant_id,),
                    ).fetchone()
                    tenant_counts[table] = int(row[0])
                require(
                    tenant_counts["tenant"] == 1 and tenant_counts["store_membership"] == 1,
                    "本租戶與成員資格計數異常",
                )
                counts[label] = tenant_counts
                keys[label] = {
                    "execution_task": [
                        [str(r[0]), r[1], r[2], r[3], r[4], int(r[5]), r[6], r[7]]
                        for r in conn.execute(
                            """SELECT id, kind, operation, business_key, status, revision,
                                      request_hash, request_snapshot->>'notification_id'
                               FROM execution_task WHERE tenant_id = %s
                               ORDER BY business_key, id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "execution_attempt": [
                        [str(r[0]), str(r[1]), int(r[2]), r[3], r[4]]
                        for r in conn.execute(
                            """SELECT id, task_id, attempt_no, attempt_kind, request_hash
                               FROM execution_attempt WHERE tenant_id = %s
                               ORDER BY task_id, attempt_no, id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "outbox_event": [
                        [str(r[0]), r[1], str(r[2]), int(r[3]), r[4], r[5]]
                        for r in conn.execute(
                            """SELECT id, aggregate_type, aggregate_id, sequence, event_type, schema_version
                               FROM outbox_event WHERE tenant_id = %s
                               ORDER BY aggregate_type, aggregate_id, sequence, id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "inbox_event": [
                        [str(r[0]), str(r[1]) if r[1] is not None else None, r[2], r[3], r[4], r[5], r[6]]
                        for r in conn.execute(
                            """SELECT id, connector_account_id, environment, producer,
                                      source_event_id, raw_hash, processing_status
                               FROM inbox_event WHERE tenant_id = %s
                               ORDER BY source_event_id, id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                    "completion_evidence": [
                        [str(r[0]), str(r[1]), str(r[2]) if r[2] is not None else None, r[3], r[4], r[5], r[6]]
                        for r in conn.execute(
                            """SELECT id, work_id, task_id, evidence_type, source_account, environment, external_ref
                               FROM completion_evidence WHERE tenant_id = %s
                               ORDER BY task_id, id""",
                            (tenant_id,),
                        ).fetchall()
                    ],
                }
    return {"counts": counts, "keys": keys}


class SyntheticNotificationBlockedError(AssertionError):
    """合成通知送出邊界守衛攔截到未授權的 send 或 lookup_delivery 呼叫。"""


class _SyntheticNotificationSendGuard:
    """在 SyntheticNotificationMock 邊界攔截並可觀測記錄所有通知 WRITE／READ。"""

    def __init__(
        self,
        *,
        recorder: ProviderCallRecorder | None = None,
        block_writes: bool = True,
        block_reads: bool = True,
    ) -> None:
        self.recorder = recorder or ProviderCallRecorder()
        self.notifier = SyntheticNotificationMock(self.recorder)
        self.block_writes = block_writes
        self.block_reads = block_reads
        self._orig_send: Any = None
        self._orig_lookup: Any = None

    def set_phase(self, phase: str) -> None:
        self.recorder.phase = phase

    def write_count(self, phase: str | None = None) -> int:
        return self.recorder.count(phase=phase, domain="notification", kind="WRITE")

    def read_count(self, phase: str | None = None) -> int:
        return self.recorder.count(phase=phase, domain="notification", kind="READ")

    def __enter__(self) -> _SyntheticNotificationSendGuard:
        guard = self
        orig_send = SyntheticNotificationMock.send
        orig_lookup = SyntheticNotificationMock.lookup_delivery
        self._orig_send = orig_send
        self._orig_lookup = orig_lookup

        def guarded_send(
            mock_self: SyntheticNotificationMock,
            tenant_id: str,
            business_key: str,
            *,
            order_id: str,
            channel: str,
            now: str,
        ) -> dict[str, Any]:
            if guard.block_writes:
                guard.recorder.record(
                    domain="notification",
                    kind="WRITE",
                    capability="notification.send",
                    tenant_id=tenant_id,
                    business_key=business_key,
                )
                if mock_self._recorder is not guard.recorder:
                    mock_self._recorder.record(
                        domain="notification",
                        kind="WRITE",
                        capability="notification.send",
                        tenant_id=tenant_id,
                        business_key=business_key,
                    )
                raise SyntheticNotificationBlockedError(
                    f"階段 {guard.recorder.phase} 禁止呼叫 SyntheticNotificationMock.send: {business_key}"
                )
            result = orig_send(
                mock_self,
                tenant_id,
                business_key,
                order_id=order_id,
                channel=channel,
                now=now,
            )
            if mock_self._recorder is not guard.recorder:
                guard.recorder.record(
                    domain="notification",
                    kind="WRITE",
                    capability="notification.send",
                    tenant_id=tenant_id,
                    business_key=business_key,
                )
            return result

        def guarded_lookup(
            mock_self: SyntheticNotificationMock,
            tenant_id: str,
            business_key: str,
        ) -> dict[str, Any]:
            if guard.block_reads:
                guard.recorder.record(
                    domain="notification",
                    kind="READ",
                    capability="notification.lookup",
                    tenant_id=tenant_id,
                    business_key=business_key,
                )
                if mock_self._recorder is not guard.recorder:
                    mock_self._recorder.record(
                        domain="notification",
                        kind="READ",
                        capability="notification.lookup",
                        tenant_id=tenant_id,
                        business_key=business_key,
                    )
                raise SyntheticNotificationBlockedError(
                    f"階段 {guard.recorder.phase} 禁止呼叫 SyntheticNotificationMock.lookup_delivery: {business_key}"
                )
            result = orig_lookup(mock_self, tenant_id, business_key)
            if mock_self._recorder is not guard.recorder:
                guard.recorder.record(
                    domain="notification",
                    kind="READ",
                    capability="notification.lookup",
                    tenant_id=tenant_id,
                    business_key=business_key,
                )
            return result

        SyntheticNotificationMock.send = guarded_send  # type: ignore[method-assign]
        SyntheticNotificationMock.lookup_delivery = guarded_lookup  # type: ignore[method-assign]
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        SyntheticNotificationMock.send = self._orig_send  # type: ignore[method-assign]
        SyntheticNotificationMock.lookup_delivery = self._orig_lookup  # type: ignore[method-assign]


def _db_dispatch_counts(snapshot: dict[str, Any]) -> dict[str, Any]:
    """從資料庫快照核計 DISPATCH 嘗試與通知 DISPATCH outbox 筆數（非外部通道寫入）。"""
    per_tenant: dict[str, dict[str, int]] = {}
    total_attempts = 0
    total_outbox = 0
    for label, table_rows in snapshot["keys"].items():
        attempts = sum(1 for row in table_rows["execution_attempt"] if row[3] == "DISPATCH")
        outbox_dispatches = sum(
            1 for row in table_rows["outbox_event"] if row[1] == "notification" and row[4] == "DISPATCH"
        )
        per_tenant[label] = {
            "dispatch_attempts": attempts,
            "dispatch_outbox_events": outbox_dispatches,
        }
        total_attempts += attempts
        total_outbox += outbox_dispatches
    return {
        "per_tenant": per_tenant,
        "total_dispatch_attempts": total_attempts,
        "total_dispatch_outbox_events": total_outbox,
    }


def _snapshot_table_deltas(before: dict[str, Any], after: dict[str, Any]) -> int:
    """計算兩個快照在各租戶追蹤表的總筆數差異（絕對值加總）。"""
    tenants = set(before["counts"]) | set(after["counts"])
    total = 0
    for label in tenants:
        before_counts = before["counts"].get(label, {})
        after_counts = after["counts"].get(label, {})
        for table in set(before_counts) | set(after_counts):
            total += abs(after_counts.get(table, 0) - before_counts.get(table, 0))
    return total


def _reconcile_restored_notification(
    conn: Any,
    *,
    tenant_id: str,
    work_id: str,
    task_id: str,
    notification_id: str,
    expected_account: str,
    holder: str,
    now: str,
    lease_until: str,
) -> dict[str, Any]:
    """透過正式 replay_notification 重建狀態，絕不呼叫外部或 mock lookup 推定送達。"""
    with db.tenant_transaction(conn, tenant_id):
        try:
            replay = replay_notification(conn, tenant_id=tenant_id, notification_id=notification_id)
        except ValueError as exc:
            current = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
            return {
                "outcome": "rejected",
                "error": str(exc),
                "task_status": current["status"] if current else None,
                "evidence_written": False,
                "replay": None,
            }

        current = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
        require(current is not None, f"遺失通知任務: {task_id}")
        candidate = _delivery_evidence_candidate(replay)
        if candidate is None:
            return {
                "outcome": "held",
                "status": replay.state.status,
                "requirement_met": replay.state.requirement_met,
                "applied_receipts": replay.applied_receipts,
                "unlinked": replay.unlinked,
                "quarantined": replay.quarantined,
                "resend_action": replay.resend.action,
                "resend_reason": replay.resend.reason,
                "task_status": current["status"],
                "evidence_written": False,
                "replay": replay,
            }

        if current["status"] == "DONE":
            return {
                "outcome": "already_done",
                "status": replay.state.status,
                "requirement_met": replay.state.requirement_met,
                "applied_receipts": replay.applied_receipts,
                "unlinked": replay.unlinked,
                "quarantined": replay.quarantined,
                "resend_action": replay.resend.action,
                "resend_reason": replay.resend.reason,
                "task_status": current["status"],
                "evidence_written": False,
                "replay": replay,
            }

        lease = execution_repository.acquire_lease(
            conn,
            tenant_id=tenant_id,
            task_id=task_id,
            holder=holder,
            now=now,
            lease_until=lease_until,
            allowed_statuses=("UNKNOWN",),
        )
        require(lease is not None, f"無法取得通知查核租約: {task_id}")
        fence = lease["lease_fence_token"]
        receipt_id, _attempt_id = candidate
        updated = execution_repository.update_task_status(
            conn,
            tenant_id=tenant_id,
            task_id=task_id,
            expected_revision=lease["revision"],
            new_status="DONE",
            fence_token=fence,
            next_run_at=None,
        )
        work_repository.create_completion_evidence(
            conn,
            tenant_id=tenant_id,
            evidence_id=str(uuid4()),
            work_id=work_id,
            task_id=task_id,
            evidence_type="NOTIFICATION_DELIVERY_CONFIRMATION",
            source_account=expected_account,
            environment="MOCK",
            external_ref=receipt_id,
            observed_at=now,
            verified_at=now,
            payload_ref=f"inbox_event:{receipt_id}",
            verifier_version="receipt-replay-v1",
        )
        execution_repository.release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
        return {
            "outcome": "delivered",
            "status": replay.state.status,
            "requirement_met": replay.state.requirement_met,
            "applied_receipts": replay.applied_receipts,
            "unlinked": replay.unlinked,
            "quarantined": replay.quarantined,
            "resend_action": replay.resend.action,
            "resend_reason": replay.resend.reason,
            "task_status": updated["status"],
            "evidence_written": True,
            "evidence_external_ref": receipt_id,
            "replay": replay,
        }


def _assert_offline_hook_active() -> None:
    for call in (
        lambda: socket.getaddrinfo("supplier.invalid", 443),
        lambda: socket.socket().connect(("192.0.2.1", 443)),
        lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("192.0.2.1", 443)),
    ):
        try:
            call()
        except StartupError:
            continue
        raise AssertionError("worker 子程序允許了外部網路連線")


def _seed_case(
    app_conn: Any,
    *,
    tenant_id: str,
    other_tenant_id: str,
    work_id: str,
    name: str,
    receipt_kind: str = "DELIVERED",
    receipt_source_overrides: dict[str, Any] | None = None,
    use_wrong_attempt: bool = False,
    omit_dispatch: bool = False,
    wrong_attempt_hash: bool = False,
    task_kind: str = "ACTION",
    cross_tenant_receipt: bool = False,
    include_receipt: bool = True,
) -> dict[str, Any]:
    notification_id = str(uuid4())
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    result_args = {
        "transaction_id": f"order-recovery-{name}",
        "voucher_ref": f"voucher-{name}@v1",
        "required": True,
        "route": ROUTE,
    }
    snapshot = {**result_args, **EXPECTED_SOURCE, "notification_id": notification_id}
    req_hash = request_hash(snapshot)
    attempt_hash = "b" * 64 if wrong_attempt_hash else req_hash
    business_key = f"notification.send:{notification_id}"

    with db.tenant_transaction(app_conn, tenant_id):
        append_notification_result(
            app_conn,
            tenant_id=tenant_id,
            notification_id=notification_id,
            **result_args,
        )
        execution_repository.create_execution_task(
            app_conn,
            tenant_id=tenant_id,
            task_id=task_id,
            work_id=work_id,
            kind=task_kind,
            operation="notification.send",
            business_key=business_key,
            request_hash=req_hash,
            request_snapshot=snapshot,
            postcondition_version="notification-v1",
            postcondition={"delivered_or_accepted": True},
            deadline=T_DEADLINE,
        )
        claimed = execution_repository.claim_new_task_for_dispatch(
            app_conn,
            tenant_id=tenant_id,
            task_id=task_id,
            holder="notif-worker-pre",
            now=T_DISPATCH,
            lease_until=T_DISPATCH_LEASE,
        )
        require(claimed is not None, f"無法認領通知任務: {name}")
        execution_repository.record_attempt(
            app_conn,
            tenant_id=tenant_id,
            attempt_id=attempt_id,
            task_id=task_id,
            attempt_no=1,
            attempt_kind="DISPATCH",
            fence_token=claimed["lease_fence_token"],
            request_hash=attempt_hash,
            started_at=T_DISPATCH,
        )
        if not omit_dispatch:
            if wrong_attempt_hash or task_kind != "ACTION":
                # 正式通知寫入端會拒絕不符契約的嘗試，直接以 outbox repository 還原歷史異常資料。
                outbox_inbox_repository.append_outbox_event(
                    app_conn,
                    tenant_id=tenant_id,
                    event_id=str(uuid4()),
                    aggregate_type="notification",
                    aggregate_id=notification_id,
                    sequence=2,
                    event_type="DISPATCH",
                    schema_version="v1",
                    payload={**EXPECTED_SOURCE, "task_id": task_id, "attempt_id": attempt_id},
                    correlation_id=notification_id,
                    causation_id=attempt_id,
                    occurred_at=T_DISPATCH,
                )
            else:
                append_notification_dispatch(
                    app_conn,
                    tenant_id=tenant_id,
                    notification_id=notification_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                )
        execution_repository.append_observation(
            app_conn,
            tenant_id=tenant_id,
            attempt_id=attempt_id,
            sequence=1,
            observed_at=T_DISPATCH,
            transport_result="TIMEOUT",
            outcome="UNKNOWN",
        )
        execution_repository.update_task_status(
            app_conn,
            tenant_id=tenant_id,
            task_id=task_id,
            expected_revision=claimed["revision"],
            new_status="UNKNOWN",
            fence_token=claimed["lease_fence_token"],
            next_run_at=T_RECONCILE_DUE,
        )
        execution_repository.release_lease(
            app_conn,
            tenant_id=tenant_id,
            task_id=task_id,
            fence_token=claimed["lease_fence_token"],
        )

    receipt_ids: dict[str, str] = {}
    if include_receipt:
        receipt_source = {**EXPECTED_SOURCE, **(receipt_source_overrides or {})}
        target_attempt = str(uuid4()) if use_wrong_attempt else attempt_id
        if cross_tenant_receipt:
            # 1) 他租戶 inbox 寫入同 notification_id/attempt_id 的 DELIVERED 回執（RLS 隔離）
            foreign_payload = {
                "schema": RECEIPT_SCHEMA,
                "notification_id": notification_id,
                "attempt_id": target_attempt,
                "receipt_kind": receipt_kind,
            }
            with db.tenant_transaction(app_conn, other_tenant_id):
                foreign_row = outbox_inbox_repository.record_inbound_event(
                    app_conn,
                    tenant_id=other_tenant_id,
                    event_id=str(uuid4()),
                    connector_account_id=receipt_source["connector_account_id"],
                    environment=receipt_source["environment"],
                    producer=receipt_source["producer"],
                    source_event_id=f"src-{name}-foreign",
                    raw_hash=request_hash(foreign_payload),
                    raw_payload=foreign_payload,
                )
            receipt_ids["foreign"] = str(foreign_row.row["id"])
            # 2) 本租戶 inbox 夾帶自報他租戶 tenant_id 的回執（payload 歸屬拒絕）
            spoof_payload = {**foreign_payload, "tenant_id": other_tenant_id}
            with db.tenant_transaction(app_conn, tenant_id):
                spoof_row = outbox_inbox_repository.record_inbound_event(
                    app_conn,
                    tenant_id=tenant_id,
                    event_id=str(uuid4()),
                    connector_account_id=receipt_source["connector_account_id"],
                    environment=receipt_source["environment"],
                    producer=receipt_source["producer"],
                    source_event_id=f"src-{name}-spoof",
                    raw_hash=request_hash(spoof_payload),
                    raw_payload=spoof_payload,
                )
            receipt_ids["primary"] = str(spoof_row.row["id"])
        else:
            payload = {
                "schema": RECEIPT_SCHEMA,
                "notification_id": notification_id,
                "attempt_id": target_attempt,
                "receipt_kind": receipt_kind,
            }
            with db.tenant_transaction(app_conn, tenant_id):
                row = outbox_inbox_repository.record_inbound_event(
                    app_conn,
                    tenant_id=tenant_id,
                    event_id=str(uuid4()),
                    connector_account_id=receipt_source["connector_account_id"],
                    environment=receipt_source["environment"],
                    producer=receipt_source["producer"],
                    source_event_id=f"src-{name}",
                    raw_hash=request_hash(payload),
                    raw_payload=payload,
                )
            receipt_ids["primary"] = str(row.row["id"])

    return {
        "name": name,
        "notification_id": notification_id,
        "task_id": task_id,
        "attempt_id": attempt_id,
        "business_key": business_key,
        "request_hash": req_hash,
        "receipt_ids": receipt_ids,
    }


def _seed_source_worker(cfg: dict[str, dict[str, str]]) -> dict[str, Any]:
    started = time.perf_counter()
    source_admin_cfg = cfg["source_admin"]
    source_app_cfg = cfg["source_app"]
    target_admin_cfg = cfg["target_admin"]
    target_app_cfg = cfg["target_app"]
    source_app_dsn = make_conninfo(**source_app_cfg)

    with psycopg.connect(**source_admin_cfg, autocommit=True) as source_admin:
        source_oid = _check_empty_and_marker(
            source_admin,
            source_admin_cfg["dbname"],
            SOURCE_MARKER,
            "來源資料庫未標記為隔離可拋棄來源",
            "來源資料庫必須為全新空庫",
        )
        require(
            source_admin.execute("SELECT pg_try_advisory_lock(%s)", (REHEARSAL_LOCK_KEY,)).fetchone()[0],
            "已有隔離備份還原演練進行中",
        )
        with psycopg.connect(**target_admin_cfg, autocommit=True) as target_admin:
            target_oid = _check_empty_and_marker(
                target_admin,
                target_admin_cfg["dbname"],
                TARGET_MARKER,
                "還原目標資料庫未標記為隔離可拋棄目標",
                "還原目標資料庫必須為全新空庫，禁止覆蓋既有資料",
            )
        require(source_oid != target_oid, "來源與還原目標不可指向同一資料庫 OID")
        require(source_app_cfg["user"] == target_app_cfg["user"], "來源與目標應用登入角色必須一致")
        _verify_app_role_posture(source_app_cfg)
        _verify_app_role_posture(target_app_cfg)

        migrations = migrate.discover_migrations()
        require([m.version for m in migrations[:14]] == [f"{i:04}" for i in range(1, 15)], "缺少 0001–0014 遷移")
        migrate.upgrade(source_admin, migrations, None)
        applied = source_admin.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall()
        expected_migrations = [[m.version, m.name] for m in migrations]
        require([list(r) for r in applied] == expected_migrations, "來源資料庫遷移結果與正式遷移清單不符")

        organization_id = str(uuid4())
        source_admin.execute(
            "INSERT INTO operating_organization (id, name) VALUES (%s, %s)",
            (organization_id, f"fv1-rec-notif-org-{organization_id[:8]}"),
        )
        tenant_a, tenant_b = str(uuid4()), str(uuid4())
        for label, tid in (("a", tenant_a), ("b", tenant_b)):
            source_admin.execute(
                "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                (tid, f"fv1-rec-notif-{label}-{tid[:8]}", organization_id),
            )
            source_admin.execute(
                "INSERT INTO store_membership (tenant_id, actor_id, login_role) VALUES (%s, %s, %s)",
                (tid, REHEARSAL_ACTOR, source_app_cfg["user"]),
            )
        require(
            source_admin.execute("SELECT count(*) FROM tenant WHERE environment = 'PRODUCTION'").fetchone()[0] == 0,
            "演練資料庫不得包含 PRODUCTION 租戶",
        )

    tenants = {"tenant_a": tenant_a, "tenant_b": tenant_b}
    works: dict[str, str] = {}
    with _SyntheticNotificationSendGuard() as seed_guard:
        seed_guard.set_phase("pre_backup_seed")
        with db.connect(source_app_dsn) as app_conn:
            for label, tid in tenants.items():
                case_id = str(uuid4())
                work_id = str(uuid4())
                with db.tenant_transaction(app_conn, tid):
                    case_repository.create_case(
                        app_conn,
                        tenant_id=tid,
                        case_id=case_id,
                        case_type="BOOKING",
                        demand_revision=1,
                        current_owner={"actor_kind": "AI_AGENT", "actor_id": str(uuid4())},
                        next_step={"summary": "notification receipt restore rehearsal"},
                    )
                    work_repository.create_work(
                        app_conn,
                        tenant_id=tid,
                        work_id=work_id,
                        case_id=case_id,
                        work_type="BOOKING",
                        objective="合成通知回執還原驗證",
                        completion_contract_version="notification-v1",
                        completion_conditions=[{"condition_id": "notification_delivered", "satisfied": False}],
                        principal={"actor_kind": "AI_AGENT", "actor_id": str(uuid4())},
                        status="RUNNING",
                    )
                    append_policy_event(
                        app_conn,
                        tenant_id=tid,
                        subject_id=ROUTE["subject_id"],
                        channel_id=ROUTE["channel_id"],
                        connector_account_id=ACCOUNT_A,
                        environment="MOCK",
                        producer=EXPECTED_SOURCE["producer"],
                        resource_revision=1,
                        event_type="ACTIVE",
                        expires_at=POLICY_EXPIRES,
                    )
                    append_policy_event(
                        app_conn,
                        tenant_id=tid,
                        subject_id=ROUTE["subject_id"],
                        channel_id=ROUTE["channel_id"],
                        connector_account_id=ACCOUNT_A,
                        environment="MOCK",
                        producer=EXPECTED_SOURCE["producer"],
                        resource_revision=1,
                        event_type="GRANTED",
                        purpose="SERVICE",
                        expires_at=POLICY_EXPIRES,
                    )
                works[label] = work_id

            scenario_specs: tuple[tuple[str, dict[str, Any]], ...] = (
                ("delivered_match", {}),
                ("wrong_source_account", {"receipt_source_overrides": {"connector_account_id": ACCOUNT_B}}),
                ("wrong_source_environment", {"receipt_source_overrides": {"environment": "SANDBOX"}}),
                ("wrong_source_producer", {"receipt_source_overrides": {"producer": "sms-gateway-b"}}),
                ("wrong_attempt", {"use_wrong_attempt": True}),
                ("accepted_only", {"receipt_kind": "ACCEPTED"}),
                ("cross_tenant_receipt", {"cross_tenant_receipt": True}),
                ("missing_dispatch_outbox", {"omit_dispatch": True}),
                ("mismatched_attempt_hash", {"wrong_attempt_hash": True}),
                ("non_action_task_kind", {"task_kind": "GROUP"}),
            )
            cases = {
                name: _seed_case(
                    app_conn,
                    tenant_id=tenant_a,
                    other_tenant_id=tenant_b,
                    work_id=works["tenant_a"],
                    name=name,
                    **kwargs,
                )
                for name, kwargs in scenario_specs
            }
            tenant_b_case = _seed_case(
                app_conn,
                tenant_id=tenant_b,
                other_tenant_id=tenant_a,
                work_id=works["tenant_b"],
                name="tenant_b_control",
                include_receipt=False,
            )

        pre_backup_synthetic_sends = seed_guard.write_count("pre_backup_seed")
        require(pre_backup_synthetic_sends == 0, "備份前僅寫入資料庫嘗試與事件，不應觸發合成通知送出")
        require(seed_guard.read_count("pre_backup_seed") == 0, "備份前不應觸發合成通知查核")

    source_snapshot = _snapshot_notification_state(source_app_cfg, tenants)
    pre_backup_db_dispatches = _db_dispatch_counts(source_snapshot)
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
    return {
        "pid": os.getpid(),
        "migrations": expected_migrations,
        "tenants": tenants,
        "works": works,
        "cases": cases,
        "tenant_b_case": tenant_b_case,
        "pre_backup_db_dispatches": pre_backup_db_dispatches,
        "pre_backup_synthetic_sends": pre_backup_synthetic_sends,
        "source_snapshot": source_snapshot,
        "elapsed_ms": elapsed_ms,
    }


def _assert_scenario_outcomes(
    outcomes: dict[str, dict[str, Any]],
    cases: dict[str, dict[str, Any]],
    *,
    is_first_pass: bool,
) -> None:
    delivered = outcomes["delivered_match"]
    good_receipt = cases["delivered_match"]["receipt_ids"]["primary"]
    assert delivered["outcome"] == ("delivered" if is_first_pass else "already_done")
    assert delivered["status"] == "DELIVERED"
    assert delivered["requirement_met"] is True
    assert delivered["applied_receipts"] == (good_receipt,)
    assert delivered["unlinked"] == ()
    assert delivered["quarantined"] == ()
    assert delivered["resend_action"] == "NONE"
    assert delivered["task_status"] == "DONE"
    assert delivered["evidence_written"] is is_first_pass

    for name in (
        "wrong_source_account",
        "wrong_source_environment",
        "wrong_source_producer",
        "wrong_attempt",
    ):
        row = outcomes[name]
        bad_receipt = cases[name]["receipt_ids"]["primary"]
        assert row["outcome"] == "held"
        assert row["status"] == "UNKNOWN"
        assert row["requirement_met"] is False
        assert row["applied_receipts"] == ()
        assert row["unlinked"] == (bad_receipt,)
        assert row["task_status"] == "UNKNOWN"
        assert row["evidence_written"] is False

    accepted = outcomes["accepted_only"]
    acc_receipt = cases["accepted_only"]["receipt_ids"]["primary"]
    assert accepted["outcome"] == "held"
    assert accepted["status"] == "ACCEPTED"
    assert accepted["requirement_met"] is False
    assert accepted["applied_receipts"] == (acc_receipt,)
    assert accepted["unlinked"] == ()
    assert accepted["resend_action"] == "WAIT"
    assert accepted["task_status"] == "UNKNOWN"
    assert accepted["evidence_written"] is False

    cross = outcomes["cross_tenant_receipt"]
    spoof_receipt = cases["cross_tenant_receipt"]["receipt_ids"]["primary"]
    foreign_receipt = cases["cross_tenant_receipt"]["receipt_ids"]["foreign"]
    assert cross["outcome"] == "held"
    assert cross["status"] == "UNKNOWN"
    assert cross["requirement_met"] is False
    assert cross["applied_receipts"] == ()
    assert cross["unlinked"] == (spoof_receipt,)
    assert foreign_receipt not in cross["applied_receipts"]
    assert foreign_receipt not in cross["unlinked"]
    assert cross["task_status"] == "UNKNOWN"
    assert cross["evidence_written"] is False

    missing = outcomes["missing_dispatch_outbox"]
    assert missing["outcome"] == "rejected"
    assert "lacks dispatch outbox" in missing["error"]
    assert missing["task_status"] == "UNKNOWN"
    assert missing["evidence_written"] is False

    for name in ("mismatched_attempt_hash", "non_action_task_kind"):
        row = outcomes[name]
        assert row["outcome"] == "rejected"
        assert "persisted notification attempt" in row["error"]
        assert row["task_status"] == "UNKNOWN"
        assert row["evidence_written"] is False


class _RollbackProbe(Exception):
    pass


def _verify_target_worker(cfg: dict[str, dict[str, str]], seed_report: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter()
    target_admin_cfg = cfg["target_admin"]
    target_app_cfg = cfg["target_app"]
    target_app_dsn = make_conninfo(**target_app_cfg)
    tenants = seed_report["tenants"]
    tenant_a, tenant_b = tenants["tenant_a"], tenants["tenant_b"]
    works = seed_report["works"]
    cases = seed_report["cases"]

    with psycopg.connect(**target_admin_cfg) as target_admin:
        applied = [
            list(r)
            for r in target_admin.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall()
        ]
        require(applied == seed_report["migrations"], "還原後 schema_migrations 與來源不一致")

    restored_snapshot = _snapshot_notification_state(target_app_cfg, tenants)
    require(restored_snapshot == seed_report["source_snapshot"], "還原後筆數、操作識別或任務快照與來源不符")

    def _run_pass(phase: str, now: str) -> dict[str, dict[str, Any]]:
        with db.connect(target_app_dsn) as conn:
            outcomes = {
                name: _reconcile_restored_notification(
                    conn,
                    tenant_id=tenant_a,
                    work_id=works["tenant_a"],
                    task_id=case["task_id"],
                    notification_id=case["notification_id"],
                    expected_account=ACCOUNT_A,
                    holder=f"reconciler-{phase}",
                    now=now,
                    lease_until=T_RESTART_LEASE,
                )
                for name, case in cases.items()
            }
            # 租戶 B 不得查見或重建租戶 A 的通知
            with db.tenant_transaction(conn, tenant_b):
                try:
                    replay_notification(
                        conn, tenant_id=tenant_b, notification_id=cases["cross_tenant_receipt"]["notification_id"],
                    )
                except ValueError as exc:
                    require("missing original result" in str(exc), f"租戶 B 重播錯誤不符: {exc}")
                else:
                    raise AssertionError("租戶 B 不應能重建租戶 A 通知")
        return outcomes

    with _SyntheticNotificationSendGuard() as send_guard:
        # Pass 1: 還原後首次重連查核
        send_guard.set_phase("restart_first_check")
        t1 = time.perf_counter()
        first_outcomes = _run_pass("restart_first_check", T_RESTART)
        _assert_scenario_outcomes(first_outcomes, cases, is_first_pass=True)
        after_first_snapshot = _snapshot_notification_state(target_app_cfg, tenants)
        require(after_first_snapshot["counts"]["tenant_a"]["completion_evidence"] == 1, "僅應有 1 筆送達完成證據")
        require(
            after_first_snapshot["keys"]["tenant_a"]["completion_evidence"][0][2:]
            == [
                cases["delivered_match"]["task_id"],
                "NOTIFICATION_DELIVERY_CONFIRMATION",
                ACCOUNT_A,
                "MOCK",
                cases["delivered_match"]["receipt_ids"]["primary"],
            ],
            "送達完成證據內容不符",
        )
        require(send_guard.write_count("restart_first_check") == 0, "首次重連查核發生合成通知送出")
        require(send_guard.read_count("restart_first_check") == 0, "首次重連查核發生合成通知查詢")
        first_elapsed_ms = round((time.perf_counter() - t1) * 1000.0, 3)

        # Pass 2: 重新連線第一次重播 + 防重送寫入保護驗證
        send_guard.set_phase("replay_1")
        t2 = time.perf_counter()
        replay_1_outcomes = _run_pass("replay_1", T_REPLAY_1)
        _assert_scenario_outcomes(replay_1_outcomes, cases, is_first_pass=False)
        for name in cases:
            assert replay_1_outcomes[name]["replay"] == first_outcomes[name]["replay"]

        with db.connect(target_app_dsn) as guard_conn, db.tenant_transaction(guard_conn, tenant_a):
            for case in cases.values():
                require(
                    execution_repository.claim_new_task_for_dispatch(
                        guard_conn,
                        tenant_id=tenant_a,
                        task_id=case["task_id"],
                        holder="dup-claim-replay",
                        now=T_REPLAY_1,
                        lease_until=T_RESTART_LEASE,
                    ) is None,
                    "已派送還原任務不應被重新 claim",
                )
            require(
                execution_repository.acquire_lease(
                    guard_conn,
                    tenant_id=tenant_a,
                    task_id=cases["delivered_match"]["task_id"],
                    holder="dup-lease-done",
                    now=T_REPLAY_1,
                    lease_until=T_RESTART_LEASE,
                    allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN"),
                ) is None,
                "DONE 通知任務不應再取得租約",
            )
            for probe_name in ("delivered_match", "accepted_only", "wrong_source_account"):
                case = cases[probe_name]
                try:
                    with guard_conn.transaction():
                        second_attempt = str(uuid4())
                        execution_repository.record_attempt(
                            guard_conn,
                            tenant_id=tenant_a,
                            attempt_id=second_attempt,
                            task_id=case["task_id"],
                            attempt_no=2,
                            attempt_kind="DISPATCH",
                            fence_token=1,
                            request_hash=case["request_hash"],
                            started_at=T_REPLAY_1,
                        )
                        try:
                            append_notification_dispatch(
                                guard_conn,
                                tenant_id=tenant_a,
                                notification_id=case["notification_id"],
                                task_id=case["task_id"],
                                attempt_id=second_attempt,
                            )
                        except ValueError as exc:
                            require("dispatch not allowed" in str(exc), f"非預期補送錯誤: {exc}")
                            raise _RollbackProbe() from exc
                        raise AssertionError(f"{probe_name} 不應允許新增派送")
                except _RollbackProbe:
                    pass

        after_replay_1_snapshot = _snapshot_notification_state(target_app_cfg, tenants)
        replay_1_db_deltas = _snapshot_table_deltas(after_first_snapshot, after_replay_1_snapshot)
        require(replay_1_db_deltas == 0, "第一次重播產生追蹤表筆數變化")
        require(after_replay_1_snapshot == after_first_snapshot, "第一次重播不得新增任何派送或資料庫寫入")
        require(send_guard.write_count("replay_1") == 0, "第一次重播發生合成通知送出")
        require(send_guard.read_count("replay_1") == 0, "第一次重播發生合成通知查詢")
        replay_1_elapsed_ms = round((time.perf_counter() - t2) * 1000.0, 3)

        # Pass 3: 重新連線第二次重播
        send_guard.set_phase("replay_2")
        t3 = time.perf_counter()
        replay_2_outcomes = _run_pass("replay_2", T_REPLAY_2)
        _assert_scenario_outcomes(replay_2_outcomes, cases, is_first_pass=False)
        for name in cases:
            assert replay_2_outcomes[name]["replay"] == first_outcomes[name]["replay"]
        after_replay_2_snapshot = _snapshot_notification_state(target_app_cfg, tenants)
        replay_2_db_deltas = _snapshot_table_deltas(after_first_snapshot, after_replay_2_snapshot)
        require(replay_2_db_deltas == 0, "第二次重播產生追蹤表筆數變化")
        require(after_replay_2_snapshot == after_first_snapshot, "第二次重播不得新增任何派送或資料庫寫入")
        require(send_guard.write_count("replay_2") == 0, "第二次重播發生合成通知送出")
        require(send_guard.read_count("replay_2") == 0, "第二次重播發生合成通知查詢")
        replay_2_elapsed_ms = round((time.perf_counter() - t3) * 1000.0, 3)

        # 反例驗證：同一守衛必須攔截並計數一次刻意的合成通知送出（且不變更資料庫）。
        send_guard.set_phase("counterexample_send")
        try:
            send_guard.notifier.send(
                tenant_a,
                cases["delivered_match"]["business_key"],
                order_id=cases["delivered_match"]["notification_id"],
                channel=ROUTE["channel_id"],
                now=T_REPLAY_2,
            )
        except SyntheticNotificationBlockedError:
            pass
        else:
            raise AssertionError("刻意合成通知送出反例未被守衛攔截")
        require(send_guard.write_count("counterexample_send") == 1, "守衛應精確記錄 1 筆刻意合成送出反例")
        require(send_guard.notifier.write_count == 0, "遭攔截的合成送出不得實際寫入模擬通道")
        after_counterexample_snapshot = _snapshot_notification_state(target_app_cfg, tenants)
        require(after_counterexample_snapshot == after_replay_2_snapshot, "刻意合成送出反例不應改動資料庫")

        post_restore_synthetic_sends = (
            send_guard.write_count("restart_first_check")
            + send_guard.write_count("replay_1")
            + send_guard.write_count("replay_2")
        )
        post_restore_synthetic_lookups = (
            send_guard.read_count("restart_first_check")
            + send_guard.read_count("replay_1")
            + send_guard.read_count("replay_2")
        )
        require(post_restore_synthetic_sends == 0, "還原及重播期間發生合成通知送出")
        require(post_restore_synthetic_lookups == 0, "還原及重播期間發生合成通知查詢")
        counterexample_blocked_sends = send_guard.write_count("counterexample_send")

    # 驗證保留原 business operation key 與唯一 DISPATCH 嘗試，且租戶 B 完整不變
    require(
        after_replay_2_snapshot["counts"]["tenant_b"] == seed_report["source_snapshot"]["counts"]["tenant_b"]
        and after_replay_2_snapshot["keys"]["tenant_b"] == seed_report["source_snapshot"]["keys"]["tenant_b"],
        "租戶 B 對照資料在還原與重播後遭改動",
    )
    source_tasks = {row[0]: (row[2], row[3], row[6], row[7]) for row in seed_report["source_snapshot"]["keys"]["tenant_a"]["execution_task"]}
    final_tasks = {row[0]: (row[2], row[3], row[6], row[7]) for row in after_replay_2_snapshot["keys"]["tenant_a"]["execution_task"]}
    require(final_tasks == source_tasks, "重播後原 operation / business_key / request_hash / notification_id 遭改動")
    require(
        after_replay_2_snapshot["keys"]["tenant_a"]["execution_attempt"]
        == seed_report["source_snapshot"]["keys"]["tenant_a"]["execution_attempt"],
        "重播後新增了未授權嘗試",
    )
    post_replay_db_dispatches = _db_dispatch_counts(after_replay_2_snapshot)
    require(
        post_replay_db_dispatches == seed_report["pre_backup_db_dispatches"],
        "重播後資料庫 DISPATCH 嘗試或 outbox 筆數與備份前不符",
    )

    total_elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
    return {
        "pid": os.getpid(),
        "elapsed_ms": {
            "total": total_elapsed_ms,
            "restart_first_check": first_elapsed_ms,
            "replay_1": replay_1_elapsed_ms,
            "replay_2": replay_2_elapsed_ms,
        },
        "counts": {
            "restored": restored_snapshot["counts"],
            "after_first_check": after_first_snapshot["counts"],
            "after_replay_1": after_replay_1_snapshot["counts"],
            "after_replay_2": after_replay_2_snapshot["counts"],
        },
        "post_replay_db_dispatches": post_replay_db_dispatches,
        "write_counts": {
            "restart_first_check_synthetic_sends": send_guard.write_count("restart_first_check"),
            "replay_1_synthetic_sends": send_guard.write_count("replay_1"),
            "replay_2_synthetic_sends": send_guard.write_count("replay_2"),
            "post_restore_synthetic_sends": post_restore_synthetic_sends,
            "post_restore_synthetic_lookups": post_restore_synthetic_lookups,
            "counterexample_blocked_synthetic_sends": counterexample_blocked_sends,
            "replay_1_db_deltas": replay_1_db_deltas,
            "replay_2_db_deltas": replay_2_db_deltas,
        },
        "business_keys_preserved": True,
        "scenario_outcomes": {
            name: {
                "first_outcome": first_outcomes[name]["outcome"],
                "first_status": first_outcomes[name].get("status"),
                "task_status": replay_2_outcomes[name]["task_status"],
                "replay_1_outcome": replay_1_outcomes[name]["outcome"],
                "replay_2_outcome": replay_2_outcomes[name]["outcome"],
            }
            for name in cases
        },
    }


def _launch_worker(phase: str, env: dict[str, str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    script = (
        "import json, sys; "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "sys.addaudithook(__import__('scripts.full_v1_recovery', fromlist=['offline']).offline); "
        "from tests.db.full_v1_recovery.test_notification_receipt_restore import _run_worker; "
        f"print(json.dumps(_run_worker({phase!r})))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        input=json.dumps(payload or {}),
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert proc.returncode == 0, f"phase={phase} stdout={proc.stdout}\nstderr={proc.stderr}"
    return json.loads(proc.stdout)


def _run_worker(phase: str) -> dict[str, Any]:
    _assert_offline_hook_active()
    cfg = configuration(os.environ)
    if phase == "seed_source":
        return _seed_source_worker(cfg)
    if phase == "verify_target":
        seed_report = json.load(sys.stdin)
        return _verify_target_worker(cfg, seed_report)
    raise ValueError(f"unknown phase: {phase}")


def test_delivery_evidence_candidate_requires_verified_delivered_state():
    base_result = {
        "tenant_id": "t-a",
        "notification_id": "n-1",
        "event_type": "RESULT",
        "transaction_id": "ord-1",
        "voucher_ref": "v@1",
        "required": True,
    }
    dispatch = {"tenant_id": "t-a", "notification_id": "n-1", "event_type": "DISPATCH", "attempt_id": "a-1"}

    unknown_state = project_notification([base_result, dispatch], tenant_id="t-a", notification_id="n-1")
    assert _delivery_evidence_candidate(
        ReplayResult(unknown_state, (), ("u-1",), (), ResendDecision("RECONCILE", "UNKNOWN"))
    ) is None

    accepted_state = project_notification(
        [
            base_result,
            dispatch,
            {"tenant_id": "t-a", "notification_id": "n-1", "event_type": "ACCEPTED", "attempt_id": "a-1", "receipt_id": "r-acc"},
            {"tenant_id": "t-a", "notification_id": "n-1", "event_type": "READ"},
        ],
        tenant_id="t-a",
        notification_id="n-1",
    )
    assert accepted_state.status == "ACCEPTED" and accepted_state.read
    assert _delivery_evidence_candidate(
        ReplayResult(accepted_state, ("r-acc",), (), (), ResendDecision("WAIT", "ACCEPTED"))
    ) is None

    failed_state = project_notification(
        [
            base_result,
            dispatch,
            {"tenant_id": "t-a", "notification_id": "n-1", "event_type": "FAILED", "attempt_id": "a-1", "receipt_id": "r-fail"},
        ],
        tenant_id="t-a",
        notification_id="n-1",
    )
    assert _delivery_evidence_candidate(
        ReplayResult(failed_state, ("r-fail",), (), (), ResendDecision("REVIEW_ALTERNATIVE", "CHANNEL_NOT_CURRENT"))
    ) is None

    delivered_state = project_notification(
        [
            base_result,
            dispatch,
            {"tenant_id": "t-a", "notification_id": "n-1", "event_type": "ACCEPTED", "attempt_id": "a-1", "receipt_id": "r-acc"},
            {"tenant_id": "t-a", "notification_id": "n-1", "event_type": "DELIVERED", "attempt_id": "a-1", "receipt_id": "r-del"},
        ],
        tenant_id="t-a",
        notification_id="n-1",
    )
    assert _delivery_evidence_candidate(
        ReplayResult(delivered_state, ("r-acc", "r-del"), (), (), ResendDecision("NONE", "DELIVERED"))
    ) == ("r-del", "a-1")


def test_second_dispatch_rejected_when_prior_attempt_not_failed():
    base_result = {
        "tenant_id": "t-a",
        "notification_id": "n-1",
        "event_type": "RESULT",
        "transaction_id": "ord-1",
        "voucher_ref": "v@1",
        "required": True,
    }
    events = [
        base_result,
        {"tenant_id": "t-a", "notification_id": "n-1", "event_type": "DISPATCH", "attempt_id": "a-1"},
        {"tenant_id": "t-a", "notification_id": "n-1", "event_type": "DISPATCH", "attempt_id": "a-2"},
    ]
    for receipts in (
        [],
        [{"tenant_id": "t-a", "notification_id": "n-1", "event_type": "ACCEPTED", "attempt_id": "a-1", "receipt_id": "r-acc"}],
        [{"tenant_id": "t-a", "notification_id": "n-1", "event_type": "DELIVERED", "attempt_id": "a-1", "receipt_id": "r-del"}],
    ):
        with pytest.raises(ValueError, match="dispatch not allowed"):
            project_notification(_interleave(events, receipts), tenant_id="t-a", notification_id="n-1")


def test_worker_rejects_unsafe_env_and_enforces_offline_hook():
    probe = (
        "import os, sys; "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "sys.addaudithook(__import__('scripts.full_v1_recovery', fromlist=['offline']).offline); "
        "from tests.db.full_v1_recovery.test_notification_receipt_restore import _assert_offline_hook_active, configuration; "
        "_assert_offline_hook_active(); "
        "configuration(os.environ)"
    )
    bad_env = {
        "PATH": os.environ.get("PATH", ""),
        "FV1_RECOVERY_SOURCE_DB": "fv1_rec_src_0123456789abcdef",
        "FV1_RECOVERY_TARGET_DB": "fv1_rec_dst_fedcba9876543210",
        "FV1_RECOVERY_PORT": "5432",
        "FV1_RECOVERY_ADMIN_PASSWORD": "admin-secret-value",
        "FV1_RECOVERY_APP_PASSWORD": "app-secret-value",
        "FV1_RECOVERY_ISOLATED_CONFIRMED": "no",
        "FV1_PROVIDER_MODE": "offline",
    }
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        env=bad_env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 1
    assert "未確認隔離" in proc.stderr
    assert "admin-secret-value" not in proc.stderr
    assert "app-secret-value" not in proc.stderr


def test_synthetic_notification_send_guard_detects_and_blocks_under_offline_hook():
    probe = "\n".join(
        [
            "import sys",
            f"sys.path.insert(0, {str(ROOT)!r})",
            "from scripts.full_v1_recovery import offline",
            "sys.addaudithook(offline)",
            "from tests.db.full_v1_recovery.test_notification_receipt_restore import (",
            "    ProviderCallRecorder,",
            "    SyntheticNotificationBlockedError,",
            "    SyntheticNotificationMock,",
            "    T_DISPATCH,",
            "    _SyntheticNotificationSendGuard,",
            "    _assert_offline_hook_active,",
            ")",
            "_assert_offline_hook_active()",
            "raw_recorder = ProviderCallRecorder()",
            "raw_mock = SyntheticNotificationMock(raw_recorder)",
            "raw_mock.send('t-a', 'notif:baseline', order_id='o-1', channel='SMS', now=T_DISPATCH)",
            "assert raw_recorder.count(domain='notification', kind='WRITE') == 1",
            "assert raw_mock.write_count == 1",
            "with _SyntheticNotificationSendGuard() as guard:",
            "    for phase in ('restart_first_check', 'replay_1', 'replay_2'):",
            "        guard.set_phase(phase)",
            "        assert guard.write_count(phase) == 0 and guard.read_count(phase) == 0",
            "    guard.set_phase('counterexample_send')",
            "    try:",
            "        guard.notifier.send('t-a', 'notif:ce-1', order_id='o-1', channel='SMS', now=T_DISPATCH)",
            "        raise AssertionError('guard.notifier.send was not blocked')",
            "    except SyntheticNotificationBlockedError:",
            "        pass",
            "    other_recorder = ProviderCallRecorder()",
            "    other_mock = SyntheticNotificationMock(other_recorder)",
            "    try:",
            "        other_mock.send('t-a', 'notif:ce-2', order_id='o-1', channel='SMS', now=T_DISPATCH)",
            "        raise AssertionError('fresh SyntheticNotificationMock.send was not blocked')",
            "    except SyntheticNotificationBlockedError:",
            "        pass",
            "    assert guard.write_count('counterexample_send') == 2",
            "    assert guard.notifier.write_count == 0",
            "    assert other_mock.write_count == 0",
            "    assert other_recorder.count(domain='notification', kind='WRITE') == 1",
            "    guard.set_phase('counterexample_lookup')",
            "    try:",
            "        guard.notifier.lookup_delivery('t-a', 'notif:ce-1')",
            "        raise AssertionError('guard.notifier.lookup_delivery was not blocked')",
            "    except SyntheticNotificationBlockedError:",
            "        pass",
            "    assert guard.read_count('counterexample_lookup') == 1",
            "    for phase in ('restart_first_check', 'replay_1', 'replay_2'):",
            "        assert guard.write_count(phase) == 0 and guard.read_count(phase) == 0",
            "after_recorder = ProviderCallRecorder()",
            "after_mock = SyntheticNotificationMock(after_recorder)",
            "after_mock.send('t-a', 'notif:restored', order_id='o-2', channel='SMS', now=T_DISPATCH)",
            "after_mock.lookup_delivery('t-a', 'notif:restored')",
            "assert after_recorder.count(domain='notification', kind='WRITE') == 1",
            "assert after_recorder.count(domain='notification', kind='READ') == 1",
            "assert after_mock.write_count == 1",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_reconcile_guard_and_db_dispatch_count_helpers():
    assert "forbidden_external_call" not in inspect.signature(_reconcile_restored_notification).parameters
    deleted_args = [
        instr.argval
        for instr in dis.get_instructions(_reconcile_restored_notification)
        if instr.opname == "DELETE_FAST"
    ]
    assert "forbidden_external_call" not in deleted_args

    snapshot = {
        "counts": {"tenant_a": {"execution_attempt": 3, "outbox_event": 4}, "tenant_b": {"execution_attempt": 1, "outbox_event": 2}},
        "keys": {
            "tenant_a": {
                "execution_attempt": [
                    ["a1", "t1", 1, "DISPATCH", "h1"],
                    ["a2", "t1", 2, "RECONCILE", "h1"],
                    ["a3", "t2", 1, "DISPATCH", "h2"],
                ],
                "outbox_event": [
                    ["e1", "notification", "n1", 1, "RESULT", "v1"],
                    ["e2", "notification", "n1", 2, "DISPATCH", "v1"],
                    ["e3", "notification", "n2", 1, "RESULT", "v1"],
                    ["e4", "other", "x1", 1, "DISPATCH", "v1"],
                ],
            },
            "tenant_b": {
                "execution_attempt": [["b1", "tb", 1, "DISPATCH", "hb"]],
                "outbox_event": [
                    ["eb1", "notification", "nb", 1, "RESULT", "v1"],
                    ["eb2", "notification", "nb", 2, "DISPATCH", "v1"],
                ],
            },
        },
    }
    assert _db_dispatch_counts(snapshot) == {
        "per_tenant": {
            "tenant_a": {"dispatch_attempts": 2, "dispatch_outbox_events": 1},
            "tenant_b": {"dispatch_attempts": 1, "dispatch_outbox_events": 1},
        },
        "total_dispatch_attempts": 3,
        "total_dispatch_outbox_events": 2,
    }
    assert _snapshot_table_deltas(snapshot, snapshot) == 0
    changed = {
        "counts": {
            "tenant_a": {"execution_attempt": 4, "outbox_event": 3},
            "tenant_b": {"execution_attempt": 1, "outbox_event": 2},
        }
    }
    assert _snapshot_table_deltas(snapshot, changed) == 2


def test_isolated_pg_restore_notification_receipt_source_and_zero_resend(recovery_sandbox, capsys):
    env, cfg, maint_cfg = recovery_sandbox
    source_admin_cfg = cfg["source_admin"]
    target_admin_cfg = cfg["target_admin"]
    mark_recovery_pair(maint_cfg, cfg)

    pg_dump_bin = find_pg_tool("pg_dump")
    pg_restore_bin = find_pg_tool("pg_restore")

    seed_report = _launch_worker("seed_source", env)

    with tempfile.TemporaryDirectory(prefix="fv1-rec-notif-") as tmpdir:
        dump_path = Path(tmpdir) / "notification_rehearsal.dump"

        t_dump = time.perf_counter()
        dump_proc = subprocess.run(
            [
                pg_dump_bin,
                "--format=custom",
                "--no-owner",
                "--host=127.0.0.1",
                f"--port={source_admin_cfg['port']}",
                "--username=postgres",
                f"--dbname={source_admin_cfg['dbname']}",
                f"--file={dump_path}",
            ],
            env=pg_subprocess_env(source_admin_cfg["password"]),
            capture_output=True,
            text=True,
            timeout=120,
        )
        dump_ms = round((time.perf_counter() - t_dump) * 1000.0, 3)
        assert dump_proc.returncode == 0, _sanitize_stderr(
            dump_proc.stderr, (source_admin_cfg["password"], cfg["source_app"]["password"])
        )
        assert dump_path.is_file() and dump_path.stat().st_size > 0
        dump_bytes = dump_path.stat().st_size
        dump_sha256 = hashlib.sha256(dump_path.read_bytes()).hexdigest()

        with psycopg.connect(**target_admin_cfg, autocommit=True) as target_admin:
            _check_empty_and_marker(
                target_admin,
                target_admin_cfg["dbname"],
                TARGET_MARKER,
                "還原目標資料庫未標記為隔離可拋棄目標",
                "還原前目標資料庫必須維持全新空庫",
            )

        t_restore = time.perf_counter()
        restore_proc = subprocess.run(
            [
                pg_restore_bin,
                "--exit-on-error",
                "--single-transaction",
                "--no-owner",
                "--host=127.0.0.1",
                f"--port={target_admin_cfg['port']}",
                "--username=postgres",
                f"--dbname={target_admin_cfg['dbname']}",
                str(dump_path),
            ],
            env=pg_subprocess_env(target_admin_cfg["password"]),
            capture_output=True,
            text=True,
            timeout=120,
        )
        restore_ms = round((time.perf_counter() - t_restore) * 1000.0, 3)
        assert restore_proc.returncode == 0, _sanitize_stderr(
            restore_proc.stderr, (target_admin_cfg["password"], cfg["target_app"]["password"])
        )

    expected_db_dispatches = {
        "per_tenant": {
            "tenant_a": {"dispatch_attempts": 10, "dispatch_outbox_events": 9},
            "tenant_b": {"dispatch_attempts": 1, "dispatch_outbox_events": 1},
        },
        "total_dispatch_attempts": 11,
        "total_dispatch_outbox_events": 10,
    }
    assert seed_report["pre_backup_synthetic_sends"] == 0
    assert seed_report["pre_backup_db_dispatches"] == expected_db_dispatches

    verify_report = _launch_worker("verify_target", env, seed_report)
    assert seed_report["pid"] != verify_report["pid"]
    assert verify_report["business_keys_preserved"] is True
    assert verify_report["post_replay_db_dispatches"] == seed_report["pre_backup_db_dispatches"]
    assert verify_report["write_counts"] == {
        "restart_first_check_synthetic_sends": 0,
        "replay_1_synthetic_sends": 0,
        "replay_2_synthetic_sends": 0,
        "post_restore_synthetic_sends": 0,
        "post_restore_synthetic_lookups": 0,
        "counterexample_blocked_synthetic_sends": 1,
        "replay_1_db_deltas": 0,
        "replay_2_db_deltas": 0,
    }

    # 來源資料庫全程保持原 UNKNOWN 狀態，且無送達完成證據
    with psycopg.connect(**source_admin_cfg) as source_admin:
        tenant_a = seed_report["tenants"]["tenant_a"]
        statuses = dict(
            source_admin.execute(
                "SELECT id::text, status FROM execution_task WHERE tenant_id = %s",
                (tenant_a,),
            ).fetchall()
        )
        assert len(statuses) == len(seed_report["cases"])
        assert set(statuses.values()) == {"UNKNOWN"}
        assert source_admin.execute(
            "SELECT count(*) FROM completion_evidence WHERE tenant_id = %s",
            (tenant_a,),
        ).fetchone() == (0,)

    with capsys.disabled():
        print(
            json.dumps(
                {
                    "task": "FV1-RECOVERY-DEV-5",
                    "processes": {"seed": seed_report["pid"], "verify": verify_report["pid"]},
                    "dump": {"bytes": dump_bytes, "sha256": dump_sha256, "elapsed_ms": dump_ms},
                    "restore": {"elapsed_ms": restore_ms},
                    "seed_elapsed_ms": seed_report["elapsed_ms"],
                    "verify_elapsed_ms": verify_report["elapsed_ms"],
                    "pre_backup_db_dispatches": seed_report["pre_backup_db_dispatches"],
                    "pre_backup_synthetic_sends": seed_report["pre_backup_synthetic_sends"],
                    "post_replay_db_dispatches": verify_report["post_replay_db_dispatches"],
                    "write_counts": verify_report["write_counts"],
                    "counts": verify_report["counts"],
                    "scenario_outcomes": verify_report["scenario_outcomes"],
                }
            ),
            flush=True,
        )
