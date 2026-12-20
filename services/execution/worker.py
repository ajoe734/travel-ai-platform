"""統一耐久執行 worker：短交易邊界、lease/fence 競爭控制、FV1-AUTH 派送前重查與唯讀查核。

TX1（短交易）：檢查狀態與授權 -> 取得原子 lease/fence -> 寫入不可變 ExecutionAttempt -> outbox -> commit。
外部 I/O（交易外）：呼叫 connector 派送或唯讀查核。
TX2（短交易）：核對 fence_token 未過期 -> 寫入 ExecutionAttemptObservation、CompletionEvidence、狀態、outbox -> 釋放 lease -> commit。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator

from connectors.types import Failed, OperationResult, Pending, Succeeded, Unknown

from . import engine, policy

SYSTEM_ACTOR = {"actor_kind": "SYSTEM", "actor_id": "00000000-0000-4000-8000-000000000099"}


def _add_seconds(timestamp: str, seconds: float) -> str:
    dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt + timedelta(seconds=seconds)).isoformat()


def _canonical_hash(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _task_fence(task: dict[str, Any]) -> int | None:
    if "lease_fence_token" in task:
        return task["lease_fence_token"]
    lease = task.get("lease")
    return lease.get("fence_token") if isinstance(lease, dict) else None


def _ref_id(val: Any) -> str:
    if isinstance(val, dict):
        return str(val["id"])
    return str(val)


class PostgresExecutionStorage:
    """以 db/repository 實作 ExecutionWorker 的短交易儲存邊界。"""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        actor_id: str | None = None,
        authorization_factory: Callable[[Any, str], Any] | None = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._actor_id = actor_id
        self._authorization_factory = authorization_factory

    @contextmanager
    def short_tx(self, tenant_id: str) -> Iterator[Any]:
        from db.repository import db, full_v1

        conn = self._connection_factory()
        try:
            if self._actor_id is not None:
                with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=self._actor_id):
                    yield conn
            else:
                with db.tenant_transaction(conn, tenant_id):
                    yield conn
        finally:
            conn.close()

    def get_work(self, conn, *, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        from db.repository import work_repository
        return work_repository.get_work(conn, tenant_id=tenant_id, work_id=work_id)

    def get_case(self, conn, *, tenant_id: str, case_id: str) -> dict[str, Any] | None:
        from db.repository import case_repository
        return case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id)

    def get_task(self, conn, *, tenant_id: str, task_id: str) -> dict[str, Any] | None:
        from db.repository import execution_repository
        return execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)

    def list_tasks_for_work(self, conn, *, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
        from db.repository import execution_repository
        return execution_repository.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)

    def claim_unsent_task_for_dispatch(
        self,
        conn,
        *,
        tenant_id: str,
        task_id: str,
        holder: str,
        now: str,
        lease_until: str,
        expected_owner_revision: int | None,
        as_of: str | None = None,
    ) -> dict[str, Any] | None:
        from db.repository import execution_repository
        return execution_repository.claim_unsent_task_for_dispatch(
            conn,
            tenant_id=tenant_id,
            task_id=task_id,
            holder=holder,
            now=now,
            lease_until=lease_until,
            expected_owner_revision=expected_owner_revision,
            as_of=as_of,
        )

    def acquire_lease(
        self, conn, *, tenant_id: str, task_id: str, holder: str, now: str, lease_until: str, allowed_statuses: tuple[str, ...]
    ) -> dict[str, Any] | None:
        from db.repository import execution_repository
        return execution_repository.acquire_lease(
            conn,
            tenant_id=tenant_id,
            task_id=task_id,
            holder=holder,
            now=now,
            lease_until=lease_until,
            allowed_statuses=allowed_statuses,
        )

    def release_lease(self, conn, *, tenant_id: str, task_id: str, fence_token: int) -> None:
        from db.repository import execution_repository
        execution_repository.release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence_token)

    def record_attempt(
        self, conn, *, tenant_id: str, attempt_id: str, task_id: str, attempt_kind: str, fence_token: int, request_hash: str, started_at: str, request_ref: str | None = None
    ) -> dict[str, Any]:
        from db.repository import execution_repository
        attempt_no = execution_repository.next_attempt_no(conn, tenant_id=tenant_id, task_id=task_id)
        execution_repository.record_attempt(
            conn,
            tenant_id=tenant_id,
            attempt_id=attempt_id,
            task_id=task_id,
            attempt_no=attempt_no,
            attempt_kind=attempt_kind,
            fence_token=fence_token,
            request_hash=request_hash,
            started_at=started_at,
            request_ref=request_ref,
        )
        return {"id": attempt_id, "attempt_no": attempt_no, "attempt_kind": attempt_kind, "fence_token": fence_token}

    def append_observation(
        self, conn, *, tenant_id: str, attempt_id: str, observed_at: str, transport_result: str, outcome: str, external_ref: str | None = None, evidence_ref: str | None = None
    ) -> None:
        from db.repository import execution_repository
        existing = execution_repository.list_observations_for_attempt(conn, tenant_id=tenant_id, attempt_id=attempt_id)
        execution_repository.append_observation(
            conn,
            tenant_id=tenant_id,
            attempt_id=attempt_id,
            sequence=len(existing) + 1,
            observed_at=observed_at,
            transport_result=transport_result,
            outcome=outcome,
            external_ref=external_ref,
            evidence_ref=evidence_ref,
        )

    def update_task_status(
        self, conn, *, tenant_id: str, task_id: str, expected_revision: int, new_status: str, fence_token: int | None = None, next_run_at: str | None = None
    ) -> dict[str, Any]:
        from db.repository import execution_repository
        return execution_repository.update_task_status(
            conn,
            tenant_id=tenant_id,
            task_id=task_id,
            expected_revision=expected_revision,
            new_status=new_status,
            fence_token=fence_token,
            next_run_at=next_run_at,
        )

    def create_completion_evidence(
        self, conn, *, tenant_id: str, evidence_id: str, work_id: str, task_id: str, evidence_type: str, environment: str, external_ref: str, observed_at: str, verifier_version: str, source_account: str | None = None, source_revision: str | None = None, payload_hash: str | None = None, payload_ref: str | None = None
    ) -> dict[str, Any]:
        from db.repository import work_repository
        return work_repository.create_completion_evidence(
            conn,
            tenant_id=tenant_id,
            evidence_id=evidence_id,
            work_id=work_id,
            task_id=task_id,
            evidence_type=evidence_type,
            source_account=source_account,
            environment=environment,
            external_ref=external_ref,
            source_revision=source_revision,
            observed_at=observed_at,
            verified_at=observed_at,
            payload_ref=payload_ref,
            payload_hash=payload_hash,
            verifier_version=verifier_version,
        )

    def append_work_event(
        self, conn, *, tenant_id: str, work_id: str, event_type: str, payload: dict[str, Any], occurred_at: str, resource_revision: int | None = None
    ) -> int:
        from db.repository import work_repository
        return work_repository.append_work_event(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type=event_type,
            schema_version="1.0",
            payload=payload,
            occurred_at=occurred_at,
            resource_revision=resource_revision,
        )

    def append_outbox_event(
        self, conn, *, tenant_id: str, aggregate_type: str, aggregate_id: str, event_type: str, payload: dict[str, Any], occurred_at: str, resource_revision: int | None = None
    ) -> int:
        from db.repository import outbox_inbox_repository
        return outbox_inbox_repository.append_next_outbox_event(
            conn,
            tenant_id=tenant_id,
            event_id=str(uuid.uuid4()),
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            event_type=event_type,
            schema_version="1.0",
            payload=payload,
            occurred_at=occurred_at,
            resource_revision=resource_revision,
        )

    def get_reconciliation_context(self, conn, *, tenant_id: str, work_id: str, task_id: str) -> dict[str, Any]:
        from db.repository import work_repository
        events = work_repository.list_work_events(conn, tenant_id=tenant_id, work_id=work_id)
        ctx: dict[str, Any] = {}
        for ev in events:
            p = ev.get("payload") or {}
            if str(p.get("task_id") or "") == str(task_id):
                if p.get("reconciliation_token"):
                    ctx["reconciliation_token"] = p["reconciliation_token"]
                if p.get("external_reference"):
                    ctx["external_reference"] = p["external_reference"]
                if p.get("waiting_on"):
                    ctx["waiting_on"] = p["waiting_on"]
        return ctx

    def update_schedule_state(self, conn, *, tenant_id: str, task_id: str, new_state: str) -> None:
        conn.execute(
            """
            UPDATE operation_schedule SET state = %s
            WHERE tenant_id = %s AND task_id = %s AND state NOT IN ('DONE', 'CANCELLED')
            """,
            (new_state, tenant_id, task_id),
        )

    def mark_dispatched_authorization(self, conn, *, tenant_id: str, work: dict[str, Any], task: dict[str, Any], now: str) -> None:
        from services.authorization.errors import unverified_approval_rejected

        auth_ref = (work.get("authority_context") or {}).get("execution_authorization_id")
        if not auth_ref:
            raise unverified_approval_rejected(
                "missing execution_authorization_id on work; refusing to dispatch without authorization"
            )
        auth_id = engine._extract_scoped_ref_id(auth_ref, tenant_id=tenant_id)
        if auth_id is None:
            raise unverified_approval_rejected(
                "invalid or cross-tenant execution_authorization_id on work; refusing to dispatch"
            )
        if self._authorization_factory is not None:
            auth_service = self._authorization_factory(conn, tenant_id)
        else:
            from services.authorization.repository import PostgresAuthorizationRepository
            from services.authorization.service import AuthorizationService
            from services.workbench.repository import WorkbenchAuthority

            auth_service = AuthorizationService(
                PostgresAuthorizationRepository(
                    conn, tenant_id=tenant_id, authority=WorkbenchAuthority(conn, tenant_id)
                )
            )
        auth_service.mark_dispatched(
            tenant_id=tenant_id,
            authorization_id=str(auth_id),
            now=now,
            child_task_id={"tenant_id": tenant_id, "id": str(task["id"])},
        )

    def validate_dispatch_preconditions(
        self,
        conn,
        *,
        tenant_id: str,
        work: dict[str, Any],
        task: dict[str, Any],
        now: str,
        as_of: str | None = None,
        capability_checker=None,
        escalation_owner=None,
    ) -> dict[str, Any]:
        return engine.validate_dispatch_preconditions(
            conn,
            tenant_id=tenant_id,
            work=work,
            task=task,
            now=now,
            as_of=as_of,
            capability_checker=capability_checker,
            escalation_owner=escalation_owner,
            lock_rows=True,
            record_events=True,
        )

    def list_due_schedule_candidates(self, conn, *, tenant_id: str, as_of: str) -> list[dict[str, Any]]:
        from db.repository import full_v1

        rows = full_v1.due_operations(conn, as_of=as_of)
        return [
            {
                "task_id": str(row["task_id"]),
                "work_id": str(row["work_id"]),
                "business_key": row["business_key"],
            }
            for row in rows
        ]

    def aggregate_work(self, conn, *, tenant_id: str, work_id: str, now: str) -> dict[str, Any]:
        return engine.aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=now)

    def evaluate_due_schedules(
        self, conn, *, tenant_id: str, as_of: str, capability_checker=None, escalation_owner=None
    ) -> list[dict[str, Any]]:
        return engine.evaluate_due_schedules(
            conn, tenant_id=tenant_id, as_of=as_of,
            capability_checker=capability_checker, escalation_owner=escalation_owner,
        )


class ExecutionWorker:
    """跨 PostgreSQL 與測試雙共用同一條耐久執行路徑（不含第二套狀態機）。"""

    def __init__(
        self,
        storage,
        connector: Any,
        *,
        lease_seconds: float = 30.0,
        reconcile_after_seconds: float = 60.0,
        dispatcher: Callable[[dict[str, Any], str], OperationResult] | None = None,
        reconciler: Callable[[dict[str, Any], str, str], OperationResult] | None = None,
    ) -> None:
        self._storage = storage
        self._connector = connector
        self._lease_seconds = lease_seconds
        self._reconcile_after_seconds = reconcile_after_seconds
        self._dispatcher = dispatcher
        self._reconciler = reconciler

    def _default_reconcile_token(self, tenant_id: str, task: dict[str, Any]) -> str:
        account = getattr(self._connector, "account", None)
        if account is not None:
            return account.reference("publication.reconcile", task["business_key"])
        return f"recon-{tenant_id}:{task['business_key']}"

    def _call_dispatch(self, tenant_id: str, task: dict[str, Any], now: str, *, simulate_response_lost: bool) -> OperationResult:
        if self._dispatcher is not None:
            return self._dispatcher(task, now)
        snap = task.get("request_snapshot") or {}
        channel = snap.get("channel") or "WEB"
        version = str(snap.get("resource_revision") or task["revision"])
        return self._connector.submit_publication(
            tenant_id,
            task["business_key"],
            channel,
            version,
            now,
            simulate_response_lost=simulate_response_lost,
        )

    def _call_reconcile(self, tenant_id: str, task: dict[str, Any], token: str, now: str) -> OperationResult:
        if self._reconciler is not None:
            return self._reconciler(task, token, now)
        return self._connector.reconcile(tenant_id, task["business_key"], token, now)

    def dispatch_task(
        self,
        tenant_id: str,
        task_id: str,
        *,
        holder: str,
        now: str,
        as_of: str | None = None,
        capability_checker: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
        escalation_owner: dict[str, Any] | None = None,
        raise_on_auth_error: bool = True,
        simulate_crash_after_external: bool = False,
        simulate_response_lost: bool = False,
        aggregate: bool = True,
    ) -> dict[str, Any]:
        # TX1：共同閘道驗證狀態/到期/來源/歸屬/授權/能力、競爭取得 lease/fence、寫入不可變 attempt 與 outbox。
        effective_as_of = as_of or now
        with self._storage.short_tx(tenant_id) as conn:
            task = self._storage.get_task(conn, tenant_id=tenant_id, task_id=task_id)
            if task is None:
                raise LookupError(f"execution_task {task_id} not found")
            step = policy.next_step(task["status"])
            if step == "NONE":
                return {"task": task, "outcome": f"ALREADY_{task['status']}", "action": "NONE", "reasons": ()}
            delegate_reconcile = step == "RECONCILE"

            if not delegate_reconcile:
                work_id = _ref_id(task["work_id"])
                work = self._storage.get_work(conn, tenant_id=tenant_id, work_id=work_id)
                if work is None:
                    raise LookupError(f"work {work_id} not found")

                gate = self._storage.validate_dispatch_preconditions(
                    conn,
                    tenant_id=tenant_id,
                    work=work,
                    task=task,
                    now=now,
                    as_of=effective_as_of,
                    capability_checker=capability_checker,
                    escalation_owner=escalation_owner,
                )
                task = gate.get("task", task)
                action = gate["action"]
                if action == "RECONCILE":
                    delegate_reconcile = True
                elif action in ("NONE", "NOT_DUE", "REASSESS"):
                    return {
                        "task": task,
                        "outcome": gate["outcome"],
                        "action": action,
                        "reasons": tuple(gate.get("reasons", ())),
                    }
                elif action == "BLOCK":
                    if raise_on_auth_error and gate["outcome"] == "BLOCKED_AUTHORIZATION":
                        from services.authorization.errors import unverified_approval_rejected

                        self._storage.mark_dispatched_authorization(
                            conn, tenant_id=tenant_id, work=work, task=task, now=now
                        )
                        raise unverified_approval_rejected(
                            f"dispatch authorization blocked: {','.join(gate.get('reasons', ()))}"
                        )
                    return {
                        "task": task,
                        "outcome": gate["outcome"],
                        "action": "BLOCK",
                        "reasons": tuple(gate.get("reasons", ())),
                    }

                if not delegate_reconcile:
                    expected_owner_rev = gate.get("owner_revision")
                    claimed = None

                    class _RollbackClaim(Exception):
                        pass

                    if hasattr(conn, "transaction"):
                        try:
                            with conn.transaction():
                                self._storage.mark_dispatched_authorization(
                                    conn, tenant_id=tenant_id, work=work, task=task, now=now
                                )
                                claimed = self._storage.claim_unsent_task_for_dispatch(
                                    conn,
                                    tenant_id=tenant_id,
                                    task_id=task_id,
                                    holder=holder,
                                    now=now,
                                    lease_until=_add_seconds(now, self._lease_seconds),
                                    expected_owner_revision=expected_owner_rev,
                                    as_of=effective_as_of,
                                )
                                if claimed is None:
                                    raise _RollbackClaim()
                        except _RollbackClaim:
                            claimed = None
                    else:
                        self._storage.mark_dispatched_authorization(
                            conn, tenant_id=tenant_id, work=work, task=task, now=now
                        )
                        claimed = self._storage.claim_unsent_task_for_dispatch(
                            conn,
                            tenant_id=tenant_id,
                            task_id=task_id,
                            holder=holder,
                            now=now,
                            lease_until=_add_seconds(now, self._lease_seconds),
                            expected_owner_revision=expected_owner_rev,
                            as_of=effective_as_of,
                        )
                    if claimed is None:
                        current = self._storage.get_task(conn, tenant_id=tenant_id, task_id=task_id)
                        if current is not None and current["status"] == "CANCELLED":
                            return {"task": current, "outcome": "CANCELLED_BEFORE_DISPATCH", "action": "NONE", "reasons": ()}
                        if current is not None and current["status"] in policy.SENT_OPEN:
                            return {"task": current, "outcome": "LEASE_CONTENDED", "action": "RECONCILE", "reasons": ()}
                        return {"task": current, "outcome": "LEASE_CONTENDED", "action": "NONE", "reasons": ()}

                    fence = claimed["lease_fence_token"]
                    attempt_id = str(uuid.uuid4())
                    self._storage.record_attempt(
                        conn,
                        tenant_id=tenant_id,
                        attempt_id=attempt_id,
                        task_id=task_id,
                        attempt_kind="DISPATCH",
                        fence_token=fence,
                        request_hash=claimed["request_hash"],
                        started_at=now,
                    )
                    self._storage.update_schedule_state(conn, tenant_id=tenant_id, task_id=task_id, new_state="SENT")
                    self._storage.append_outbox_event(
                        conn,
                        tenant_id=tenant_id,
                        aggregate_type="EXECUTION_TASK",
                        aggregate_id=task_id,
                        event_type="execution.dispatch_started",
                        payload={"task_id": task_id, "attempt_id": attempt_id, "fence_token": fence, "business_key": claimed["business_key"]},
                        occurred_at=now,
                        resource_revision=claimed["revision"],
                    )
                    task = claimed

        if delegate_reconcile:
            res = self.reconcile_task(tenant_id, task_id, holder=holder, now=now, aggregate=aggregate)
            return {**res, "action": "RECONCILE"}

        # 外部 I/O 在資料庫短交易外執行。
        result = self._call_dispatch(tenant_id, task, now, simulate_response_lost=simulate_response_lost)
        if simulate_crash_after_external:
            raise RuntimeError("simulated worker crash after external dispatch before TX2")

        res = self._commit_observation(
            tenant_id=tenant_id,
            task_id=task_id,
            work_id=_ref_id(task["work_id"]),
            attempt_id=attempt_id,
            fence=fence,
            result=result,
            now=now,
            aggregate=aggregate,
        )
        return {**res, "action": "DISPATCH"}

    def reconcile_task(
        self,
        tenant_id: str,
        task_id: str,
        *,
        holder: str,
        now: str,
        aggregate: bool = True,
    ) -> dict[str, Any]:
        # TX1：取得查核 lease/fence 並記錄唯讀 RECONCILE 嘗試。
        with self._storage.short_tx(tenant_id) as conn:
            task = self._storage.get_task(conn, tenant_id=tenant_id, task_id=task_id)
            if task is None:
                raise LookupError(f"execution_task {task_id} not found")
            if task["status"] in policy.TERMINAL:
                return {"task": task, "outcome": f"ALREADY_{task['status']}"}
            if task["status"] not in policy.SENT_OPEN:
                return {"task": task, "outcome": f"NOT_DISPATCHED_{task['status']}"}
            lease = self._storage.acquire_lease(
                conn,
                tenant_id=tenant_id,
                task_id=task_id,
                holder=holder,
                now=now,
                lease_until=_add_seconds(now, self._lease_seconds),
                allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN", "VERIFYING"),
            )
            if lease is None:
                return {"task": task, "outcome": "LEASE_CONTENDED"}
            fence = lease["lease_fence_token"]
            attempt_id = str(uuid.uuid4())
            self._storage.record_attempt(
                conn,
                tenant_id=tenant_id,
                attempt_id=attempt_id,
                task_id=task_id,
                attempt_kind="RECONCILE",
                fence_token=fence,
                request_hash=lease["request_hash"],
                started_at=now,
            )
            ctx = self._storage.get_reconciliation_context(conn, tenant_id=tenant_id, work_id=_ref_id(lease["work_id"]), task_id=task_id)
            token = ctx.get("reconciliation_token") or self._default_reconcile_token(tenant_id, lease)
            task = lease

        # 外部唯讀查核在資料庫交易外執行。
        result = self._call_reconcile(tenant_id, task, token, now)
        return self._commit_observation(
            tenant_id=tenant_id,
            task_id=task_id,
            work_id=_ref_id(task["work_id"]),
            attempt_id=attempt_id,
            fence=fence,
            result=result,
            now=now,
            aggregate=aggregate,
        )

    def _commit_observation(
        self,
        *,
        tenant_id: str,
        task_id: str,
        work_id: str,
        attempt_id: str,
        fence: int,
        result: OperationResult,
        now: str,
        aggregate: bool,
    ) -> dict[str, Any]:
        with self._storage.short_tx(tenant_id) as conn:
            current = self._storage.get_task(conn, tenant_id=tenant_id, task_id=task_id)
            if current is None or _task_fence(current) != fence:
                # 過期 worker 晚到回覆：不可覆寫新狀態，只留線索事件。
                if current is not None:
                    self._storage.append_work_event(
                        conn,
                        tenant_id=tenant_id,
                        work_id=work_id,
                        event_type="execution.stale_worker_observation",
                        payload={"task_id": task_id, "stale_fence": fence, "current_fence": _task_fence(current)},
                        occurred_at=now,
                    )
                return {"task": current, "outcome": "STALE_FENCE"}

            evidence = None
            evidence_id = None
            next_run = None
            transport_result = "RESPONSE_RECEIVED"
            event_type = "execution.result_observed"
            event_payload: dict[str, Any] = {"task_id": task_id, "attempt_id": attempt_id, "fence_token": fence}

            if isinstance(result, Pending):
                new_status = "WAITING"
                obs_outcome = "PENDING"
                external_ref = result.external_reference
                next_run = _add_seconds(now, self._reconcile_after_seconds)
                event_type = "execution.waiting_external"
                event_payload.update({
                    "reconciliation_token": result.reconciliation_token,
                    "external_reference": result.external_reference,
                    "waiting_on": result.pending_reason,
                })
                sched_state = "PENDING"
            elif isinstance(result, Unknown):
                new_status = "UNKNOWN"
                obs_outcome = "UNKNOWN"
                external_ref = None
                reason_code = (result.reason_code or "").upper()
                if "TIMEOUT" in reason_code:
                    transport_result = "TIMEOUT"
                elif any(key in reason_code for key in ("RESET", "LOST", "DISCONNECT")):
                    transport_result = "CONNECTION_RESET"
                elif "PARSE" in reason_code:
                    transport_result = "PARSE_ERROR"
                next_run = _add_seconds(now, self._reconcile_after_seconds)
                event_type = "execution.result_unknown"
                event_payload.update({
                    "reconciliation_token": result.reconciliation_token,
                    "reason_code": result.reason_code,
                    "waiting_on": result.reason_code,
                })
                sched_state = "UNKNOWN"
            elif isinstance(result, Succeeded):
                new_status = "DONE"
                obs_outcome = "SUCCEEDED"
                external_ref = result.external_reference
                evidence_id = str(uuid.uuid4())
                account = getattr(self._connector, "account", None)
                source_account = account.account_id if account is not None else getattr(self._connector, "_account_id", "mock-ota-account")
                env = (getattr(self._connector, "_environment", "SANDBOX") or "SANDBOX").upper()
                if env == "TEST":
                    env = "MOCK"
                op = str(current.get("operation") or "")
                if op.startswith("notification."):
                    evidence_type = "NOTIFICATION_DELIVERED"
                elif op.startswith(("booking.", "supplier.")):
                    evidence_type = "BOOKING_CONFIRMATION_READBACK"
                elif op.startswith("refund."):
                    evidence_type = "REFUND_RECEIPT"
                else:
                    evidence_type = "CHANNEL_PUBLICATION_READBACK"
                source_revision = result.source_revision or str(
                    (current.get("request_snapshot") or {}).get("resource_revision") or current["revision"]
                )
                evidence = self._storage.create_completion_evidence(
                    conn,
                    tenant_id=tenant_id,
                    evidence_id=evidence_id,
                    work_id=work_id,
                    task_id=task_id,
                    evidence_type=evidence_type,
                    source_account=source_account,
                    environment=env,
                    external_ref=result.external_reference,
                    source_revision=source_revision,
                    observed_at=result.observed_at,
                    payload_hash=_canonical_hash(result.data),
                    payload_ref=result.evidence_refs[0] if result.evidence_refs else None,
                    verifier_version="service-revision-verifier-v1",
                )
                event_type = "execution.verified"
                event_payload.update({
                    "external_reference": result.external_reference,
                    "evidence_id": evidence_id,
                    "source_revision": source_revision,
                })
                sched_state = "DONE"
            elif isinstance(result, Failed):
                new_status = "FAILED"
                obs_outcome = "FAILED"
                external_ref = None
                event_type = "execution.failed"
                event_payload.update({
                    "fail_code": result.code,
                    "fail_reason": result.message,
                })
                sched_state = "CANCELLED"
            else:
                raise TypeError(f"unhandled OperationResult: {result!r}")

            self._storage.append_observation(
                conn,
                tenant_id=tenant_id,
                attempt_id=attempt_id,
                observed_at=now,
                transport_result=transport_result,
                outcome=obs_outcome,
                external_ref=external_ref,
                evidence_ref=evidence_id,
            )
            updated_task = self._storage.update_task_status(
                conn,
                tenant_id=tenant_id,
                task_id=task_id,
                expected_revision=current["revision"],
                new_status=new_status,
                fence_token=fence,
                next_run_at=next_run,
            )
            self._storage.update_schedule_state(conn, tenant_id=tenant_id, task_id=task_id, new_state=sched_state)
            self._storage.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type=event_type,
                payload=event_payload,
                occurred_at=now,
            )
            self._storage.append_outbox_event(
                conn,
                tenant_id=tenant_id,
                aggregate_type="EXECUTION_TASK",
                aggregate_id=task_id,
                event_type=event_type,
                payload=event_payload,
                occurred_at=now,
                resource_revision=updated_task["revision"],
            )
            self._storage.release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
            work = self._storage.aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=now) if aggregate else None
            return {"task": updated_task, "work": work, "evidence": evidence, "outcome": obs_outcome}

    def tick_work(
        self,
        tenant_id: str,
        work_id: str,
        *,
        holder: str,
        now: str,
        capability_checker: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
        escalation_owner: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """取代舊簡化 tick：對非終態子任務逐一以共同 TX1 閘道 + 外部 I/O 執行派送或查核，最後統一彙整 Work。"""
        with self._storage.short_tx(tenant_id) as conn:
            work = self._storage.get_work(conn, tenant_id=tenant_id, work_id=work_id)
            if work is None:
                from services.workbench.errors import WorkNotFoundError
                raise WorkNotFoundError(f"no work {work_id} for this tenant")
            if work["status"] not in ("RUNNING", "WAITING_EXTERNAL", "VERIFYING"):
                from services.workbench.errors import WorkPhaseMismatchError
                raise WorkPhaseMismatchError(f"Work is {work['status']}, not RUNNING/WAITING_EXTERNAL")
            tasks = self._storage.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
            children = [t for t in tasks if t["kind"] == "ACTION"]

        for child in children:
            step = policy.next_step(child["status"])
            if step == "DISPATCH":
                self.dispatch_task(
                    tenant_id,
                    str(child["id"]),
                    holder=holder,
                    now=now,
                    as_of=now,
                    capability_checker=capability_checker,
                    escalation_owner=escalation_owner,
                    aggregate=False,
                )
            elif step == "RECONCILE":
                self.reconcile_task(tenant_id, str(child["id"]), holder=holder, now=now, aggregate=False)

        with self._storage.short_tx(tenant_id) as conn:
            return self._storage.aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=now)

    def run_due_schedules(
        self,
        tenant_id: str,
        *,
        as_of: str,
        holder: str,
        now: str,
        capability_checker: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
        escalation_owner: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """只先讀取到期候選清單；到期、來源版本、授權與能力重驗、記派送與 claim 全部在共同 TX1 內完成。"""
        with self._storage.short_tx(tenant_id) as conn:
            candidates = self._storage.list_due_schedule_candidates(conn, tenant_id=tenant_id, as_of=as_of)

        results: list[dict[str, Any]] = []
        for item in candidates:
            res = self.dispatch_task(
                tenant_id,
                item["task_id"],
                holder=holder,
                now=now,
                as_of=as_of,
                capability_checker=capability_checker,
                escalation_owner=escalation_owner,
                aggregate=True,
                raise_on_auth_error=False,
            )
            action = res.get("action")
            reasons = tuple(res.get("reasons", ()))
            if action in ("BLOCK", "REASSESS", "NOT_DUE", "NONE"):
                results.append({
                    **item,
                    "action": action,
                    "reasons": reasons,
                    "execution": None,
                })
            elif action == "RECONCILE":
                results.append({
                    **item,
                    "action": "RECONCILE",
                    "reasons": reasons,
                    "execution": res,
                })
            else:
                results.append({
                    **item,
                    "action": "DISPATCH",
                    "reasons": reasons,
                    "execution": res,
                })
        return results
