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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Iterator
from unittest.mock import NonCallableMock

from connectors.types import Failed, OperationResult, Pending, Succeeded, Unknown
from services.authorization.errors import AuthorizationError

from . import engine, policy

SYSTEM_ACTOR = {"actor_kind": "SYSTEM", "actor_id": "00000000-0000-4000-8000-000000000099"}


@dataclass(frozen=True)
class _ProbeCorrelationClaim:
    anchor_ref: str
    external_ref: str
    listing_id: str | None
    submission_ref: str | None
    all_refs: frozenset[str]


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


def _canonical_connector_env(value: Any) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    upper = raw.upper()
    if upper in ("TEST", "MOCK"):
        return "TEST"
    if upper in ("SANDBOX", "PRODUCTION"):
        return upper
    return upper


def _extract_snapshot_account_id(snapshot: dict[str, Any], *, tenant_id: str) -> tuple[str | None, bool]:
    """Return ``(account_id, invalid)`` from task request_snapshot."""
    for key in ("account", "account_id", "source_account_id"):
        if key not in snapshot or snapshot.get(key) is None:
            continue
        raw = snapshot.get(key)
        if isinstance(raw, dict):
            ref_tenant = raw.get("tenant_id")
            if ref_tenant is not None and str(ref_tenant) != str(tenant_id):
                return None, True
            acc = raw.get("id")
        else:
            acc = raw
        if not isinstance(acc, str) or not acc.strip():
            return None, True
        return acc.strip(), False
    return None, False


def _extract_connector_identity(connector: Any) -> dict[str, Any]:
    account = getattr(connector, "account", None)
    tenant_id = getattr(account, "tenant_id", None) if account is not None else None
    raw_acc = (
        getattr(account, "account_id", None)
        if account is not None
        else getattr(connector, "_account_id", None)
    )
    account_id = raw_acc.strip() if isinstance(raw_acc, str) and raw_acc.strip() else None
    raw_env = (
        getattr(account, "environment", None)
        if account is not None
        else getattr(connector, "_environment", None)
    )
    environment = _canonical_connector_env(raw_env)
    raw_contract = (
        getattr(account, "contract_version", None)
        if account is not None
        else getattr(connector, "contract_version", None)
    )
    contract_version = raw_contract.strip() if isinstance(raw_contract, str) and raw_contract.strip() else None
    raw_api = (
        getattr(account, "api_product_version", None)
        if account is not None
        else getattr(connector, "api_product_version", None)
    )
    api_product_version = raw_api.strip() if isinstance(raw_api, str) and raw_api.strip() else None
    return {
        "tenant_id": str(tenant_id) if tenant_id is not None else None,
        "account_id": account_id,
        "environment": environment,
        "contract_version": contract_version,
        "api_product_version": api_product_version,
    }


def _validate_connector_binding(
    connector: Any,
    *,
    tenant_id: str,
    task: dict[str, Any],
    binding_ctx: dict[str, Any] | None = None,
    reconcile_ctx: dict[str, Any] | None = None,
) -> tuple[tuple[str, ...], dict[str, Any]]:
    """Verify the selected connector matches the task's approved account, environment, and versions."""
    if connector is None:
        return ("CONNECTOR_UNBOUND",), {}

    bctx = binding_ctx or {}
    rctx = reconcile_ctx or {}
    reasons: list[str] = []
    conn_id = _extract_connector_identity(connector)

    task_tenant = str(task.get("tenant_id") or tenant_id)
    if task_tenant != str(tenant_id):
        reasons.append("CONNECTOR_TENANT_MISMATCH")
    elif conn_id["tenant_id"] is not None and conn_id["tenant_id"] != str(tenant_id):
        reasons.append("CONNECTOR_TENANT_MISMATCH")

    snapshot = task.get("request_snapshot") if isinstance(task.get("request_snapshot"), dict) else {}
    snap_acc, snap_acc_invalid = _extract_snapshot_account_id(snapshot, tenant_id=tenant_id)
    sched_acc_raw = bctx.get("schedule_account_id")
    sched_acc = str(sched_acc_raw).strip() if sched_acc_raw is not None and str(sched_acc_raw).strip() else None
    bound_acc_raw = rctx.get("bound_account_id")
    bound_acc = str(bound_acc_raw).strip() if bound_acc_raw is not None and str(bound_acc_raw).strip() else None

    expected_accounts = [a for a in (snap_acc, sched_acc, bound_acc) if a is not None]
    expected_account_id: str | None = None
    if snap_acc_invalid:
        reasons.append("CONNECTOR_ACCOUNT_MISMATCH")
    elif len(set(expected_accounts)) > 1:
        reasons.append("CONNECTOR_ACCOUNT_MISMATCH")
    elif not expected_accounts:
        reasons.append("CONNECTOR_ACCOUNT_MISSING")
    else:
        expected_account_id = expected_accounts[0]
        if conn_id["account_id"] is None or conn_id["account_id"] != expected_account_id:
            reasons.append("CONNECTOR_ACCOUNT_MISMATCH")

    snap_env = _canonical_connector_env(snapshot.get("environment"))
    tenant_env = _canonical_connector_env(bctx.get("tenant_environment"))
    bound_env = _canonical_connector_env(rctx.get("bound_environment"))
    expected_envs = [e for e in (snap_env, tenant_env, bound_env) if e is not None]
    expected_environment: str | None = None
    if len(set(expected_envs)) > 1:
        reasons.append("CONNECTOR_ENVIRONMENT_MISMATCH")
    elif conn_id["environment"] is None:
        reasons.append("CONNECTOR_ENVIRONMENT_MISMATCH")
    elif expected_envs:
        expected_environment = expected_envs[0]
        if conn_id["environment"] != expected_environment:
            reasons.append("CONNECTOR_ENVIRONMENT_MISMATCH")

    snap_contract_raw = (
        snapshot.get("contract_version")
        or snapshot.get("service_or_policy_version")
        or task.get("postcondition_version")
    )
    snap_contract = (
        snap_contract_raw.strip() if isinstance(snap_contract_raw, str) and snap_contract_raw.strip() else None
    )
    bound_contract_raw = rctx.get("bound_contract_version")
    bound_contract = (
        bound_contract_raw.strip() if isinstance(bound_contract_raw, str) and bound_contract_raw.strip() else None
    )
    if snap_contract is not None and bound_contract is not None and snap_contract != bound_contract:
        reasons.append("CONNECTOR_CONTRACT_VERSION_MISMATCH")
    elif bound_contract is not None:
        if conn_id["contract_version"] != bound_contract:
            reasons.append("CONNECTOR_CONTRACT_VERSION_MISMATCH")
    elif conn_id["contract_version"] is not None and snap_contract is not None:
        if conn_id["contract_version"] != snap_contract:
            reasons.append("CONNECTOR_CONTRACT_VERSION_MISMATCH")

    snap_api_raw = snapshot.get("api_product_version")
    snap_api = snap_api_raw.strip() if isinstance(snap_api_raw, str) and snap_api_raw.strip() else None
    bound_api_raw = rctx.get("bound_api_product_version")
    bound_api = bound_api_raw.strip() if isinstance(bound_api_raw, str) and bound_api_raw.strip() else None
    expected_apis = [a for a in (snap_api, bound_api) if a is not None]
    if len(set(expected_apis)) > 1:
        reasons.append("CONNECTOR_API_VERSION_MISMATCH")
    elif expected_apis:
        if conn_id["api_product_version"] != expected_apis[0]:
            reasons.append("CONNECTOR_API_VERSION_MISMATCH")

    bound_info = {
        "account_id": conn_id["account_id"],
        "environment": conn_id["environment"],
        "evidence_environment": policy.normalize_evidence_environment(conn_id["environment"]),
        "contract_version": conn_id["contract_version"],
        "api_product_version": conn_id["api_product_version"],
        "expected_account_id": expected_account_id,
        "expected_environment": expected_environment,
        "expected_evidence_environment": policy.normalize_evidence_environment(expected_environment),
    }
    return tuple(dict.fromkeys(reasons)), bound_info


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

    def get_task_binding_context(self, conn, *, tenant_id: str, task_id: str) -> dict[str, Any]:
        env_row = conn.execute("SELECT environment FROM tenant WHERE id = %s", (tenant_id,)).fetchone()
        tenant_env = str(env_row[0]).upper() if env_row is not None and env_row[0] else None
        sched_row = conn.execute(
            """
            SELECT v.account_id
            FROM operation_schedule s
            JOIN source_version v
              ON (s.tenant_id, s.source_version_id, s.source_version_revision)
               = (v.tenant_id, v.id, v.revision)
            WHERE s.tenant_id = %s AND s.task_id = %s
            """,
            (tenant_id, task_id),
        ).fetchone()
        sched_account_id = str(sched_row[0]) if sched_row is not None and sched_row[0] is not None else None
        return {
            "tenant_environment": tenant_env,
            "schedule_account_id": sched_account_id,
        }

    def get_reconciliation_context(self, conn, *, tenant_id: str, work_id: str, task_id: str) -> dict[str, Any]:
        return engine.get_task_reconciliation_context(
            conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id
        )

    def update_schedule_state(self, conn, *, tenant_id: str, task_id: str, new_state: str) -> None:
        conn.execute(
            """
            UPDATE operation_schedule SET state = %s
            WHERE tenant_id = %s AND task_id = %s AND state NOT IN ('DONE', 'CANCELLED')
            """,
            (new_state, tenant_id, task_id),
        )

    def record_schedule_blocked(
        self, conn, *, tenant_id: str, work_id: str, task_id: str, business_key: str,
        reasons: tuple[str, ...], occurred_at: str, escalation_owner=None,
    ) -> None:
        engine.record_schedule_blocked(
            conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id,
            business_key=business_key, reasons=reasons, occurred_at=occurred_at,
            escalation_owner=escalation_owner,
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
            authorization_factory=self._authorization_factory,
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
            authorization_factory=self._authorization_factory,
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
        connector_resolver: Callable[[str, dict[str, Any]], Any | None] | None = None,
    ) -> None:
        self._storage = storage
        self._connector = connector
        self._lease_seconds = lease_seconds
        self._reconcile_after_seconds = reconcile_after_seconds
        self._connector_resolver = connector_resolver

    def _resolve_connector(self, tenant_id: str, task: dict[str, Any]) -> Any:
        if self._connector_resolver is not None:
            return self._connector_resolver(tenant_id, task)
        return self._connector

    def _default_reconcile_token(self, tenant_id: str, task: dict[str, Any], connector: Any = None) -> str:
        target = connector if connector is not None else self._connector
        bkey = task["business_key"]
        if target is not None and not isinstance(target, NonCallableMock):
            for attr in ("reconciliation_token_for", "_token"):
                fn = getattr(target, attr, None)
                if callable(fn):
                    tok = policy._strict_str(fn(tenant_id, bkey))
                    if tok is not None:
                        return tok
            account = getattr(target, "account", None)
            if account is not None and not isinstance(account, NonCallableMock):
                tok = policy._strict_str(account.reference("publication.reconcile", bkey))
                if tok is not None:
                    return tok
        return f"recon-{tenant_id}:{bkey}"

    def _call_dispatch(
        self,
        tenant_id: str,
        task: dict[str, Any],
        now: str,
        *,
        simulate_response_lost: bool,
        connector: Any,
    ) -> OperationResult:
        if connector is None:
            raise RuntimeError("validated connector is required for dispatch")
        snap = task.get("request_snapshot") or {}
        channel = snap.get("channel") or "WEB"
        version = str(snap.get("resource_revision") or task["revision"])
        return connector.submit_publication(
            tenant_id,
            task["business_key"],
            channel,
            version,
            now,
            simulate_response_lost=simulate_response_lost,
        )

    def _call_reconcile(
        self,
        tenant_id: str,
        task: dict[str, Any],
        token: str,
        now: str,
        *,
        connector: Any,
    ) -> OperationResult:
        if connector is None:
            raise RuntimeError("validated connector is required for reconcile")
        return connector.reconcile(tenant_id, task["business_key"], token, now)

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
        # TX1：先核對 connector 與批准帳號/環境/版本綁定，再驗證狀態/到期/來源/歸屬/授權/能力、
        # 競爭取得 lease/fence、寫入不可變 attempt、work_event 綁定上下文與 outbox。
        effective_as_of = as_of or now
        selected_connector: Any = None
        bound_info: dict[str, Any] = {}
        dispatch_reconcile_token: str | None = None
        with self._storage.short_tx(tenant_id) as conn:
            task = self._storage.get_task(conn, tenant_id=tenant_id, task_id=task_id)
            if task is None:
                raise LookupError(f"execution_task {task_id} not found")
            step = policy.next_step(task["status"])
            if step == "NONE":
                return {"task": task, "outcome": f"ALREADY_{task['status']}", "action": "NONE", "reasons": ()}
            delegate_reconcile = step == "RECONCILE"

            if not delegate_reconcile:
                binding_ctx = self._storage.get_task_binding_context(conn, tenant_id=tenant_id, task_id=task_id)
                selected_connector = self._resolve_connector(tenant_id, task)
                bind_reasons, bound_info = _validate_connector_binding(
                    selected_connector,
                    tenant_id=tenant_id,
                    task=task,
                    binding_ctx=binding_ctx,
                )
                if bind_reasons:
                    return {
                        "task": task,
                        "outcome": "CONNECTOR_MISMATCH",
                        "action": "BLOCK",
                        "reasons": bind_reasons,
                    }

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

                    authorization_error = None

                    try:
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
                    except AuthorizationError as error:
                        if raise_on_auth_error:
                            raise
                        authorization_error = error

                    if authorization_error is not None:
                        reasons = ("AUTHORIZATION_INVALID",)
                        recorder = getattr(self._storage, "record_schedule_blocked", None)
                        if recorder is not None:
                            recorder(
                                conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id,
                                business_key=task["business_key"], reasons=reasons,
                                occurred_at=effective_as_of, escalation_owner=escalation_owner,
                            )
                        else:  # 記憶體測試儲存不具 outbox/escalation，保留最小事件契約。
                            self._storage.append_work_event(
                                conn, tenant_id=tenant_id, work_id=work_id,
                                event_type="execution.schedule_blocked",
                                payload={"task_id": task_id, "business_key": task["business_key"],
                                         "action": "BLOCK", "reasons": list(reasons)},
                                occurred_at=effective_as_of,
                            )
                        return {
                            "task": task,
                            "outcome": "BLOCKED_AUTHORIZATION",
                            "action": "BLOCK",
                            "reasons": reasons,
                        }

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
                    dispatch_reconcile_token = self._default_reconcile_token(
                        tenant_id, claimed, connector=selected_connector
                    )
                    dispatch_payload = {
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "fence_token": fence,
                        "business_key": claimed["business_key"],
                        "reconciliation_token": dispatch_reconcile_token,
                        "bound_account_id": bound_info.get("account_id"),
                        "bound_environment": bound_info.get("environment"),
                        "bound_contract_version": bound_info.get("contract_version"),
                        "bound_api_product_version": bound_info.get("api_product_version"),
                    }
                    self._storage.append_work_event(
                        conn,
                        tenant_id=tenant_id,
                        work_id=_ref_id(claimed["work_id"]),
                        event_type="execution.dispatch_started",
                        payload=dispatch_payload,
                        occurred_at=now,
                        resource_revision=claimed["revision"],
                    )
                    self._storage.append_outbox_event(
                        conn,
                        tenant_id=tenant_id,
                        aggregate_type="EXECUTION_TASK",
                        aggregate_id=task_id,
                        event_type="execution.dispatch_started",
                        payload=dispatch_payload,
                        occurred_at=now,
                        resource_revision=claimed["revision"],
                    )
                    task = claimed

        if delegate_reconcile:
            res = self.reconcile_task(tenant_id, task_id, holder=holder, now=now, aggregate=aggregate)
            if res.get("action") == "BLOCK":
                return res
            return {**res, "action": "RECONCILE"}

        # TX1 後可能換手或逾期。此時已記錄 attempt，只允許原鍵查回。
        if isinstance(self._storage, PostgresExecutionStorage):
            from db.repository import work_repository

            with self._storage.short_tx(tenant_id) as conn:
                try:
                    work_repository.check_work_fence(conn, tenant_id, work_id)
                except PermissionError:
                    return {"task": task, "outcome": "BLOCKED_OWNER_CHANGED",
                            "action": "RECONCILE", "reasons": ("REPLY_LEASE",)}
        # 外部 I/O 在資料庫短交易外執行。
        result = self._call_dispatch(
            tenant_id,
            task,
            now,
            simulate_response_lost=simulate_response_lost,
            connector=selected_connector,
        )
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
            connector=selected_connector,
            bound_info=bound_info,
            request_reconciliation_token=dispatch_reconcile_token,
            attempt_kind="DISPATCH",
        )
        return {**res, "action": "DISPATCH"}

    def _verify_succeeded_probe_postcondition(
        self,
        task: dict[str, Any],
        result: Succeeded,
        *,
        expected_token: str | None,
        bound_info: dict[str, Any] | None,
        connector: Any,
        expected_external_ref: str | None,
        other_task_external_refs: Iterable[str] = (),
        other_task_reconciliation_tokens: Iterable[str] = (),
    ) -> policy.PostconditionVerification:
        conn_identity = _extract_connector_identity(connector) if connector is not None else {}
        binfo = bound_info or {}
        source_account = binfo.get("account_id") or conn_identity.get("account_id")
        env = policy.normalize_evidence_environment(
            binfo.get("evidence_environment") or binfo.get("environment") or conn_identity.get("environment")
        )
        # Worker reconcile/dispatch already looked up the provider by this task's
        # persisted business_key and reconciliation_token under the bound connector.
        # Only attach those context correlation fields when no external_ref was
        # persisted yet (e.g. after UNKNOWN response-lost); once external_ref is
        # persisted, a conflicting returned external_ref must still fail unless
        # accompanied by explicit mapping metadata in result.data.
        pass_recon = expected_token if expected_external_ref is None else None
        pass_bkey = task.get("business_key") if expected_external_ref is None else None
        return policy.verify_completion_postcondition(
            operation=str(task.get("operation") or ""),
            postcondition=task.get("postcondition") or {},
            request_snapshot=task.get("request_snapshot") or {},
            source_account=source_account,
            environment=env,
            external_ref=result.external_reference,
            source_revision=result.source_revision,
            observed_payload=result.data,
            expected_account_id=binfo.get("expected_account_id"),
            expected_environment=binfo.get("expected_evidence_environment") or binfo.get("expected_environment"),
            reconciliation_token=pass_recon,
            business_key=pass_bkey,
            expected_external_ref=expected_external_ref,
            expected_reconciliation_token=expected_token,
            expected_business_key=task.get("business_key"),
            other_task_external_refs=other_task_external_refs,
            other_task_reconciliation_tokens=other_task_reconciliation_tokens,
        )

    def _extract_verified_probe_claim(
        self,
        task: dict[str, Any],
        result: OperationResult,
        expected_token: str,
        *,
        persisted_ref: str | None = None,
        bound_info: dict[str, Any] | None = None,
        connector: Any = None,
    ) -> _ProbeCorrelationClaim | None:
        if not isinstance(result, (Pending, Succeeded)):
            return None
        clean_ext = policy.validate_external_id(result.external_reference)
        if clean_ext is None:
            return None
        if isinstance(result, Pending):
            if policy._strict_str(result.reconciliation_token) != expected_token:
                return None
            return _ProbeCorrelationClaim(
                anchor_ref=clean_ext,
                external_ref=clean_ext,
                listing_id=None,
                submission_ref=None,
                all_refs=frozenset({clean_ext}),
            )
        if result.data is not None and not isinstance(result.data, dict):
            return None
        data = result.data if isinstance(result.data, dict) else {}
        if str(task.get("operation") or "").startswith("publication."):
            ch_reasons = policy._verify_channel_binding(
                postcondition=task.get("postcondition") or {},
                snapshot=task.get("request_snapshot") or {},
                channel=None,
                payload=data,
                require_channel=True,
            )
            if ch_reasons:
                return None
        if "reconciliation_token" in data and data.get("reconciliation_token") is not None:
            if policy._strict_str(data.get("reconciliation_token")) != expected_token:
                return None
        if "business_key" in data and data.get("business_key") is not None:
            if policy._strict_str(data.get("business_key")) != policy._strict_str(task.get("business_key")):
                return None
        clean_listing: str | None = None
        if "listing_id" in data and data.get("listing_id") is not None:
            clean_listing = policy.validate_external_id(data.get("listing_id"))
            if clean_listing is None:
                return None
        sub_candidates: list[str] = []
        for sub_key in ("submission_ref", "operation_ref", "dispatch_ref"):
            if sub_key in data and data.get(sub_key) is not None:
                clean_sub = policy.validate_external_id(data.get(sub_key))
                if clean_sub is None:
                    return None
                sub_candidates.append(clean_sub)
        if len(set(sub_candidates)) > 1:
            return None
        obs_sub = sub_candidates[0] if sub_candidates else None
        if clean_listing is not None and clean_ext != clean_listing:
            if obs_sub is not None:
                if obs_sub != clean_ext:
                    return None
            elif persisted_ref is None or clean_ext != persisted_ref:
                return None
        anchor_ref = obs_sub if obs_sub is not None else clean_ext
        all_refs = frozenset(r for r in (clean_ext, clean_listing, obs_sub) if r is not None)
        ver = self._verify_succeeded_probe_postcondition(
            task,
            result,
            expected_token=expected_token,
            bound_info=bound_info,
            connector=connector,
            expected_external_ref=anchor_ref,
        )
        if not ver.valid:
            return None
        return _ProbeCorrelationClaim(
            anchor_ref=anchor_ref,
            external_ref=clean_ext,
            listing_id=clean_listing,
            submission_ref=obs_sub,
            all_refs=all_refs,
        )

    def _resolve_unverified_ref_conflict(
        self,
        *,
        tenant_id: str,
        work_id: str,
        task: dict[str, Any],
        result: OperationResult,
        expected_token: str,
        bound_info: dict[str, Any],
        recon_ctx: dict[str, Any],
        now: str,
        connector: Any = None,
    ) -> list[dict[str, Any]]:
        """Read-only bound-source conflict check when an unverified initial external_ref conflicts.

        Only runs outside DB transactions on reconcile when the target's response is internally
        consistent with its own task/token/channel. Never writes or resends to any provider, and
        fails closed (returns []) unless a sibling's bound source positively proves ownership
        with fully disjoint correlation sets (including submission_ref/operation_ref/dispatch_ref
        and listing_id mappings).
        """
        target_tid = str(task["id"])
        target_conn = connector if connector is not None else self._connector
        persisted_ext_ref = policy.validate_external_id(recon_ctx.get("external_reference"))
        target_claim = self._extract_verified_probe_claim(
            task,
            result,
            expected_token,
            persisted_ref=persisted_ext_ref,
            bound_info=bound_info,
            connector=target_conn,
        )
        if target_claim is None:
            return []

        target_ref_verified = bool(recon_ctx.get("external_reference_verified"))
        other_refs = {
            r for r in (policy.validate_external_id(x) for x in (recon_ctx.get("other_task_external_refs") or ()))
            if r is not None
        }
        ref_owners = dict(recon_ctx.get("external_ref_owners") or {})
        verified_ref_tasks = {str(t) for t in (recon_ctx.get("verified_external_ref_tasks") or ())}

        case_self = (
            persisted_ext_ref is not None
            and not target_ref_verified
            and persisted_ext_ref not in target_claim.all_refs
        )
        cross_refs = target_claim.all_refs & other_refs
        if cross_refs:
            for r in cross_refs:
                owner = ref_owners.get(r)
                if owner is None or str(owner) == target_tid or str(owner) in verified_ref_tasks:
                    return []
            cross_owners = {str(ref_owners[r]) for r in cross_refs}
            if len(cross_owners) != 1:
                return []
            owner_tid = next(iter(cross_owners))
            if (
                persisted_ext_ref is not None
                and persisted_ext_ref not in target_claim.all_refs
                and target_ref_verified
            ):
                return []
            case_cross = True
        else:
            owner_tid = None
            case_cross = False
        if not case_self and not case_cross:
            return []

        # Short read-only DB transaction to gather candidate siblings and their binding contexts.
        candidates: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        with self._storage.short_tx(tenant_id) as conn:
            siblings = self._storage.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
            for sib in siblings:
                if sib.get("kind") != "ACTION":
                    continue
                sib_tid = str(sib["id"])
                if sib_tid == target_tid or sib.get("status") not in policy.SENT_OPEN:
                    continue
                if case_cross:
                    if sib_tid != owner_tid:
                        continue
                elif sib_tid in verified_ref_tasks:
                    continue
                sib_binding_ctx = self._storage.get_task_binding_context(conn, tenant_id=tenant_id, task_id=sib_tid)
                sib_ctx = self._storage.get_reconciliation_context(
                    conn, tenant_id=tenant_id, work_id=work_id, task_id=sib_tid
                )
                candidates.append((sib, sib_binding_ctx, sib_ctx))

        # Outside DB TX: read-only reconcile probe per candidate sibling using its bound connector.
        for sib, sib_binding_ctx, sib_ctx in candidates:
            sib_tid = str(sib["id"])
            sib_conn = self._resolve_connector(tenant_id, sib)
            sib_bind_reasons, sib_binfo = _validate_connector_binding(
                sib_conn,
                tenant_id=tenant_id,
                task=sib,
                binding_ctx=sib_binding_ctx,
                reconcile_ctx=sib_ctx,
            )
            if sib_bind_reasons:
                continue
            sib_token = self._default_reconcile_token(tenant_id, sib, connector=sib_conn)
            try:
                sib_res = self._call_reconcile(tenant_id, sib, sib_token, now, connector=sib_conn)
            except Exception:
                continue
            sib_persisted_ref = policy.validate_external_id(sib_ctx.get("external_reference"))
            sib_claim = self._extract_verified_probe_claim(
                sib,
                sib_res,
                sib_token,
                persisted_ref=sib_persisted_ref,
                bound_info=sib_binfo,
                connector=sib_conn,
            )
            if sib_claim is None:
                continue
            if not sib_claim.all_refs.isdisjoint(target_claim.all_refs):
                continue

            if case_cross and sib_tid == owner_tid:
                if sib_persisted_ref is None or cross_refs != {sib_persisted_ref}:
                    continue
                if isinstance(sib_res, Succeeded):
                    sib_corr_reasons, _r, _c, _l = policy._verify_operation_correlation(
                        external_ref=sib_res.external_reference,
                        payload=sib_res.data if isinstance(sib_res.data, dict) else {},
                        expected_external_ref=sib_persisted_ref,
                        expected_reconciliation_token=sib_token,
                        expected_business_key=sib.get("business_key"),
                        require_ref=True,
                        require_correlation_when_bound=True,
                    )
                    if not sib_corr_reasons:
                        continue
                if any(
                    ref_owners.get(r) not in (None, owner_tid)
                    and not (case_self and r == persisted_ext_ref)
                    for r in sib_claim.all_refs
                ):
                    continue
                if case_self and persisted_ext_ref is not None and persisted_ext_ref not in sib_claim.all_refs:
                    continue
                return [
                    {
                        "task_id": owner_tid,
                        "external_reference": sib_claim.anchor_ref,
                        "all_refs": tuple(sorted(sib_claim.all_refs)),
                        "reconciliation_token": sib_token,
                        "superseded_external_reference": sib_persisted_ref,
                        "bound_info": sib_binfo,
                        "probe_result": sib_res,
                        "connector": sib_conn,
                    },
                    {
                        "task_id": target_tid,
                        "external_reference": target_claim.anchor_ref,
                        "all_refs": tuple(sorted(target_claim.all_refs)),
                        "reconciliation_token": expected_token,
                        "superseded_external_reference": (
                            persisted_ext_ref
                            if (case_self and persisted_ext_ref != target_claim.anchor_ref)
                            else None
                        ),
                        "bound_info": bound_info,
                        "probe_result": result,
                        "connector": target_conn,
                    },
                ]
            if (
                case_self
                and not case_cross
                and persisted_ext_ref is not None
                and persisted_ext_ref in sib_claim.all_refs
            ):
                if sib_persisted_ref is not None and sib_persisted_ref not in sib_claim.all_refs:
                    continue
                if any(ref_owners.get(r) not in (None, target_tid) for r in target_claim.all_refs):
                    continue
                if any(
                    ref_owners.get(r) not in (None, sib_tid) and r != persisted_ext_ref
                    for r in sib_claim.all_refs
                ):
                    continue
                return [
                    {
                        "task_id": sib_tid,
                        "external_reference": sib_claim.anchor_ref,
                        "all_refs": tuple(sorted(sib_claim.all_refs)),
                        "reconciliation_token": sib_token,
                        "superseded_external_reference": None,
                        "bound_info": sib_binfo,
                        "probe_result": sib_res,
                        "connector": sib_conn,
                    },
                    {
                        "task_id": target_tid,
                        "external_reference": target_claim.anchor_ref,
                        "all_refs": tuple(sorted(target_claim.all_refs)),
                        "reconciliation_token": expected_token,
                        "superseded_external_reference": persisted_ext_ref,
                        "bound_info": bound_info,
                        "probe_result": result,
                        "connector": target_conn,
                    },
                ]
        return []

    def _append_correlation_verified(
        self,
        conn,
        *,
        tenant_id: str,
        work_id: str,
        target_task_id: str,
        verified_by_task_id: str,
        attempt_id: str,
        fence: int,
        now: str,
        reconciliation_token: str | None = None,
        external_reference: str | None = None,
        superseded_external_reference: str | None = None,
        superseded_reconciliation_token: str | None = None,
        mapped_external_references: Iterable[str] = (),
        bound_info: dict[str, Any] | None = None,
        resource_revision: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "task_id": target_task_id,
            "attempt_id": attempt_id,
            "fence_token": fence,
            "verified_by_task_id": verified_by_task_id,
        }
        if reconciliation_token is not None:
            payload["reconciliation_token"] = reconciliation_token
        if external_reference is not None:
            payload["external_reference"] = external_reference
        if superseded_external_reference is not None:
            payload["superseded_external_reference"] = superseded_external_reference
        if superseded_reconciliation_token is not None:
            payload["superseded_reconciliation_token"] = superseded_reconciliation_token
        mapped_refs = sorted(
            {
                m
                for m in (policy.validate_external_id(x) for x in mapped_external_references)
                if m is not None and m != external_reference
            }
        )
        if mapped_refs:
            payload["mapped_external_references"] = mapped_refs
        binfo = bound_info or {}
        for src_key, dst_key in (
            ("account_id", "bound_account_id"),
            ("environment", "bound_environment"),
            ("contract_version", "bound_contract_version"),
            ("api_product_version", "bound_api_product_version"),
        ):
            if binfo.get(src_key) is not None:
                payload[dst_key] = binfo[src_key]
        self._storage.append_work_event(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type="execution.correlation_verified",
            payload=payload,
            occurred_at=now,
            resource_revision=resource_revision,
        )
        self._storage.append_outbox_event(
            conn,
            tenant_id=tenant_id,
            aggregate_type="EXECUTION_TASK",
            aggregate_id=target_task_id,
            event_type="execution.correlation_verified",
            payload=payload,
            occurred_at=now,
            resource_revision=resource_revision,
        )

    def reconcile_task(
        self,
        tenant_id: str,
        task_id: str,
        *,
        holder: str,
        now: str,
        aggregate: bool = True,
    ) -> dict[str, Any]:
        # TX1：核對 connector 綁定（帳號、環境與版本）後，才取得查核 lease/fence 並記錄唯讀 RECONCILE 嘗試。
        selected_connector: Any = None
        bound_info: dict[str, Any] = {}
        with self._storage.short_tx(tenant_id) as conn:
            task = self._storage.get_task(conn, tenant_id=tenant_id, task_id=task_id)
            if task is None:
                raise LookupError(f"execution_task {task_id} not found")
            if task["status"] in policy.TERMINAL:
                return {"task": task, "outcome": f"ALREADY_{task['status']}"}
            if task["status"] not in policy.SENT_OPEN:
                return {"task": task, "outcome": f"NOT_DISPATCHED_{task['status']}"}
            work_id = _ref_id(task["work_id"])
            binding_ctx = self._storage.get_task_binding_context(conn, tenant_id=tenant_id, task_id=task_id)
            ctx = self._storage.get_reconciliation_context(conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id)
            selected_connector = self._resolve_connector(tenant_id, task)
            bind_reasons, bound_info = _validate_connector_binding(
                selected_connector,
                tenant_id=tenant_id,
                task=task,
                binding_ctx=binding_ctx,
                reconcile_ctx=ctx,
            )
            if bind_reasons:
                return {
                    "task": task,
                    "outcome": "CONNECTOR_MISMATCH",
                    "action": "BLOCK",
                    "reasons": bind_reasons,
                }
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
            expected_token = self._default_reconcile_token(
                tenant_id, lease, connector=selected_connector
            )
            persisted_token = policy._strict_str(ctx.get("reconciliation_token"))
            token = persisted_token if persisted_token == expected_token else expected_token
            task = lease

        # 外部唯讀查核在資料庫交易外執行。
        result = self._call_reconcile(tenant_id, task, token, now, connector=selected_connector)
        verified_repairs = self._resolve_unverified_ref_conflict(
            tenant_id=tenant_id,
            work_id=_ref_id(task["work_id"]),
            task=task,
            result=result,
            expected_token=token,
            bound_info=bound_info,
            recon_ctx=ctx,
            now=now,
            connector=selected_connector,
        )
        return self._commit_observation(
            tenant_id=tenant_id,
            task_id=task_id,
            work_id=_ref_id(task["work_id"]),
            attempt_id=attempt_id,
            fence=fence,
            result=result,
            now=now,
            aggregate=aggregate,
            connector=selected_connector,
            bound_info=bound_info,
            request_reconciliation_token=token,
            attempt_kind="RECONCILE",
            verified_correlation_repairs=verified_repairs,
        )

    def _check_and_project_correlation_repairs(
        self,
        conn,
        *,
        tenant_id: str,
        work_id: str,
        task_id: str,
        recon_ctx: dict[str, Any],
        repairs: list[dict[str, Any]] | None,
    ) -> dict[str, Any] | None:
        """Validate live TOCTOU invariants without DB writes and return a projected context."""
        if not repairs:
            return None
        live_owners = dict(recon_ctx.get("external_ref_owners") or {})
        live_verified_tasks = {str(t) for t in (recon_ctx.get("verified_external_ref_tasks") or ())}
        superseded_map: dict[str, str] = {}
        seen_all_refs: set[str] = set()
        parsed_entries: list[tuple[str, str, set[str], str | None, str | None, dict[str, Any]]] = []

        for entry in repairs:
            entry_tid = str(entry["task_id"])
            entry_ref = policy.validate_external_id(entry.get("external_reference"))
            if entry_ref is None:
                return None
            raw_all = entry.get("all_refs") or (entry_ref,)
            entry_all = {
                r for r in (policy.validate_external_id(x) for x in raw_all) if r is not None
            }
            entry_all.add(entry_ref)
            if not entry_all.isdisjoint(seen_all_refs):
                return None
            seen_all_refs.update(entry_all)
            sup_raw = entry.get("superseded_external_reference")
            sup_ref = policy.validate_external_id(sup_raw) if sup_raw is not None else None
            if sup_raw is not None and sup_ref is None:
                return None
            if sup_ref is not None:
                if entry_tid in live_verified_tasks or sup_ref in entry_all:
                    return None
                entry_ctx = self._storage.get_reconciliation_context(
                    conn, tenant_id=tenant_id, work_id=work_id, task_id=entry_tid
                )
                if policy.validate_external_id(entry_ctx.get("external_reference")) != sup_ref:
                    return None
                if live_owners.get(sup_ref) not in (None, entry_tid):
                    return None
                superseded_map[entry_tid] = sup_ref
            if entry_tid in live_verified_tasks:
                entry_ctx = self._storage.get_reconciliation_context(
                    conn, tenant_id=tenant_id, work_id=work_id, task_id=entry_tid
                )
                entry_verified_ref = policy.validate_external_id(entry_ctx.get("external_reference"))
                if entry_verified_ref is not None and entry_verified_ref != entry_ref:
                    return None
            entry_tok = policy._strict_str(entry.get("reconciliation_token"))
            parsed_entries.append((entry_tid, entry_ref, entry_all, sup_ref, entry_tok, entry))

        for entry_tid, _entry_ref, entry_all, _sup_ref, _entry_tok, _entry in parsed_entries:
            for r in entry_all:
                owner = live_owners.get(r)
                if owner is not None and str(owner) != entry_tid:
                    if str(owner) in live_verified_tasks or superseded_map.get(str(owner)) != r:
                        return None

        superseded_refs = set(superseded_map.values())
        for entry_tid, entry_ref, entry_all, _sup_ref, entry_tok, entry in parsed_entries:
            if entry_tid == str(task_id):
                continue
            probe_result = entry.get("probe_result")
            if not isinstance(probe_result, (Pending, Succeeded)):
                return None
            live_sib = self._storage.get_task(conn, tenant_id=tenant_id, task_id=entry_tid)
            if live_sib is None or live_sib.get("status") not in policy.SENT_OPEN:
                return None
            live_sib_bctx = self._storage.get_task_binding_context(conn, tenant_id=tenant_id, task_id=entry_tid)
            live_sib_ctx = self._storage.get_reconciliation_context(
                conn, tenant_id=tenant_id, work_id=work_id, task_id=entry_tid
            )
            sib_conn = entry.get("connector") or self._resolve_connector(tenant_id, live_sib)
            sib_bind_reasons, live_sib_binfo = _validate_connector_binding(
                sib_conn,
                tenant_id=tenant_id,
                task=live_sib,
                binding_ctx=live_sib_bctx,
                reconcile_ctx=live_sib_ctx,
            )
            if sib_bind_reasons:
                return None
            projected_sib_ctx = dict(live_sib_ctx)
            projected_sib_ctx["external_reference"] = entry_ref
            if entry_tok is not None:
                projected_sib_ctx["reconciliation_token"] = entry_tok
            sib_other_refs = {
                r
                for r in (policy.validate_external_id(x) for x in (live_sib_ctx.get("other_task_external_refs") or ()))
                if r is not None and r not in superseded_refs
            }
            sib_other_refs.difference_update(entry_all)
            sib_other_tokens = {
                t
                for t in (policy._strict_str(x) for x in (live_sib_ctx.get("other_task_reconciliation_tokens") or ()))
                if t is not None
            }
            if entry_tok is not None:
                sib_other_tokens.discard(entry_tok)
            for other_tid, _other_ref, other_all, _other_sup, other_tok, _other_entry in parsed_entries:
                if other_tid == entry_tid:
                    continue
                sib_other_refs.update(other_all)
                if other_tok is not None:
                    sib_other_tokens.add(other_tok)
            projected_sib_ctx["other_task_external_refs"] = tuple(sorted(sib_other_refs))
            projected_sib_ctx["other_task_reconciliation_tokens"] = tuple(sorted(sib_other_tokens))
            if isinstance(probe_result, Succeeded):
                sib_ver = self._verify_succeeded_probe_postcondition(
                    live_sib,
                    probe_result,
                    expected_token=entry_tok,
                    bound_info=live_sib_binfo,
                    connector=sib_conn,
                    expected_external_ref=projected_sib_ctx["external_reference"],
                    other_task_external_refs=projected_sib_ctx["other_task_external_refs"],
                    other_task_reconciliation_tokens=projected_sib_ctx["other_task_reconciliation_tokens"],
                )
                if not sib_ver.valid:
                    return None
            else:
                (_pe, _pr, _er, _ce, _cr, sib_corr_reasons, _rr, _tr) = (
                    self._evaluate_pending_unknown_correlation(
                        tenant_id=tenant_id,
                        current=live_sib,
                        result=probe_result,
                        recon_ctx=projected_sib_ctx,
                        connector=sib_conn,
                        request_reconciliation_token=entry_tok,
                    )
                )
                if sib_corr_reasons:
                    return None

        projected_other_refs = {
            r
            for r in (policy.validate_external_id(x) for x in (recon_ctx.get("other_task_external_refs") or ()))
            if r is not None and r not in superseded_refs
        }
        projected_other_tokens = {
            t
            for t in (policy._strict_str(x) for x in (recon_ctx.get("other_task_reconciliation_tokens") or ()))
            if t is not None
        }
        projected = dict(recon_ctx)
        for entry_tid, entry_ref, entry_all, _sup_ref, entry_tok, _entry in parsed_entries:
            if entry_tid == str(task_id):
                projected["external_reference"] = entry_ref
                if entry_tok is not None:
                    projected["reconciliation_token"] = entry_tok
                projected_other_refs.difference_update(entry_all)
            else:
                projected_other_refs.update(entry_all)
                if entry_tok is not None:
                    projected_other_tokens.add(entry_tok)
        projected["other_task_external_refs"] = tuple(sorted(projected_other_refs))
        projected["other_task_reconciliation_tokens"] = tuple(sorted(projected_other_tokens))
        return projected

    def _persist_verified_correlation_repairs(
        self,
        conn,
        *,
        tenant_id: str,
        work_id: str,
        task_id: str,
        attempt_id: str,
        fence: int,
        now: str,
        repairs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        for entry in repairs:
            entry_ref = policy.validate_external_id(entry.get("external_reference"))
            entry_all = {
                r
                for r in (policy.validate_external_id(x) for x in (entry.get("all_refs") or ()))
                if r is not None
            }
            mapped = sorted(entry_all - ({entry_ref} if entry_ref is not None else set()))
            self._append_correlation_verified(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                target_task_id=str(entry["task_id"]),
                verified_by_task_id=task_id,
                attempt_id=attempt_id,
                fence=fence,
                now=now,
                reconciliation_token=entry.get("reconciliation_token"),
                external_reference=entry_ref,
                superseded_external_reference=entry.get("superseded_external_reference"),
                mapped_external_references=mapped,
                bound_info=entry.get("bound_info"),
            )
        return self._storage.get_reconciliation_context(conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id)

    def _evaluate_pending_unknown_correlation(
        self,
        *,
        tenant_id: str,
        current: dict[str, Any],
        result: Pending | Unknown,
        recon_ctx: dict[str, Any],
        connector: Any,
        request_reconciliation_token: str | None,
    ) -> tuple[str | None, str | None, str | None, str | None, str | None, list[str], bool, bool]:
        persisted_ext_ref = policy.validate_external_id(recon_ctx.get("external_reference"))
        persisted_recon = policy._strict_str(recon_ctx.get("reconciliation_token"))
        target_connector = connector if connector is not None else self._connector
        connector_expected_recon = (
            policy._strict_str(
                self._default_reconcile_token(tenant_id, current, connector=target_connector)
            )
            if target_connector is not None
            else None
        )
        expected_recon = (
            connector_expected_recon
            or policy._strict_str(request_reconciliation_token)
            or persisted_recon
        )
        other_task_refs = {
            r
            for r in (
                policy.validate_external_id(x) for x in (recon_ctx.get("other_task_external_refs") or ())
            )
            if r is not None
        }
        other_task_tokens = {
            t
            for t in (
                policy._strict_str(x) for x in (recon_ctx.get("other_task_reconciliation_tokens") or ())
            )
            if t is not None
        }
        corr_reasons: list[str] = []
        ref_rejected = False
        token_rejected = False
        clean_ext = (
            policy.validate_external_id(result.external_reference)
            if result.external_reference is not None
            else None
        )
        if result.external_reference is not None and clean_ext is None:
            corr_reasons.append("INVALID_EXTERNAL_REF")
            ref_rejected = True
        elif clean_ext is not None:
            if clean_ext in other_task_refs:
                corr_reasons.append("EXTERNAL_REF_MISMATCH")
                corr_reasons.append("OPERATION_CORRELATION_MISMATCH")
                ref_rejected = True
            if persisted_ext_ref is not None and clean_ext != persisted_ext_ref:
                corr_reasons.append("EXTERNAL_REF_MISMATCH")
                corr_reasons.append("OPERATION_CORRELATION_MISMATCH")
                ref_rejected = True
        clean_recon = policy._strict_str(result.reconciliation_token)
        if clean_recon is None:
            corr_reasons.append("INVALID_RECONCILIATION_TOKEN")
            corr_reasons.append("INVALID_OPERATION_CORRELATION")
            token_rejected = True
        elif clean_recon in other_task_tokens or (
            expected_recon is not None and clean_recon != expected_recon
        ):
            corr_reasons.append("RECONCILIATION_TOKEN_MISMATCH")
            corr_reasons.append("OPERATION_CORRELATION_MISMATCH")
            token_rejected = True
        return (
            persisted_ext_ref,
            persisted_recon,
            expected_recon,
            clean_ext,
            clean_recon,
            corr_reasons,
            ref_rejected,
            token_rejected,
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
        connector: Any = None,
        bound_info: dict[str, Any] | None = None,
        request_reconciliation_token: str | None = None,
        attempt_kind: str = "DISPATCH",
        verified_correlation_repairs: list[dict[str, Any]] | None = None,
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

            if isinstance(result, (Pending, Unknown)):
                recon_ctx = self._storage.get_reconciliation_context(
                    conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id
                )
                (
                    persisted_ext_ref,
                    persisted_recon,
                    expected_recon,
                    clean_ext,
                    clean_recon,
                    corr_reasons,
                    ref_rejected,
                    token_rejected,
                ) = self._evaluate_pending_unknown_correlation(
                    tenant_id=tenant_id,
                    current=current,
                    result=result,
                    recon_ctx=recon_ctx,
                    connector=connector,
                    request_reconciliation_token=request_reconciliation_token,
                )
                if corr_reasons and isinstance(result, Pending) and verified_correlation_repairs:
                    projected_ctx = self._check_and_project_correlation_repairs(
                        conn,
                        tenant_id=tenant_id,
                        work_id=work_id,
                        task_id=task_id,
                        recon_ctx=recon_ctx,
                        repairs=verified_correlation_repairs,
                    )
                    if projected_ctx is not None:
                        (_pe, _pr, _er, _ce, _cr, projected_reasons, _rr, _tr) = (
                            self._evaluate_pending_unknown_correlation(
                                tenant_id=tenant_id,
                                current=current,
                                result=result,
                                recon_ctx=projected_ctx,
                                connector=connector,
                                request_reconciliation_token=request_reconciliation_token,
                            )
                        )
                        if not projected_reasons:
                            recon_ctx = self._persist_verified_correlation_repairs(
                                conn,
                                tenant_id=tenant_id,
                                work_id=work_id,
                                task_id=task_id,
                                attempt_id=attempt_id,
                                fence=fence,
                                now=now,
                                repairs=verified_correlation_repairs,
                            )
                            (
                                persisted_ext_ref,
                                persisted_recon,
                                expected_recon,
                                clean_ext,
                                clean_recon,
                                corr_reasons,
                                ref_rejected,
                                token_rejected,
                            ) = self._evaluate_pending_unknown_correlation(
                                tenant_id=tenant_id,
                                current=current,
                                result=result,
                                recon_ctx=recon_ctx,
                                connector=connector,
                                request_reconciliation_token=request_reconciliation_token,
                            )

                if isinstance(result, Pending):
                    if corr_reasons:
                        keep_unknown = current.get("status") == "UNKNOWN"
                        new_status = "UNKNOWN" if keep_unknown else "VERIFYING"
                        obs_outcome = "UNKNOWN" if keep_unknown else "PENDING"
                        external_ref = None
                        next_run = _add_seconds(now, self._reconcile_after_seconds)
                        event_type = "execution.verification_incomplete"
                        event_payload.update({
                            "rejected_external_ref": clean_ext if ref_rejected else None,
                            "rejected_reconciliation_token": clean_recon if token_rejected else None,
                            "verification_reasons": list(dict.fromkeys(corr_reasons)),
                            "requires_reconcile": True,
                        })
                        sched_state = "UNKNOWN" if keep_unknown else "PENDING"
                    else:
                        new_status = "WAITING"
                        obs_outcome = "PENDING"
                        external_ref = clean_ext
                        next_run = _add_seconds(now, self._reconcile_after_seconds)
                        is_reconcile_verified_tok = (
                            attempt_kind == "RECONCILE"
                            and expected_recon is not None
                            and clean_recon == expected_recon
                        )
                        if is_reconcile_verified_tok and persisted_recon != expected_recon:
                            self._append_correlation_verified(
                                conn,
                                tenant_id=tenant_id,
                                work_id=work_id,
                                target_task_id=task_id,
                                verified_by_task_id=task_id,
                                attempt_id=attempt_id,
                                fence=fence,
                                now=now,
                                reconciliation_token=expected_recon,
                                external_reference=clean_ext,
                                superseded_reconciliation_token=persisted_recon,
                                bound_info=bound_info,
                            )
                        event_type = "execution.waiting_external"
                        event_payload.update({
                            "reconciliation_token": clean_recon,
                            "external_reference": clean_ext,
                            "waiting_on": result.pending_reason,
                            "ref_verified": attempt_kind == "RECONCILE",
                            "reconciliation_token_verified": is_reconcile_verified_tok,
                            "bound_account_id": (bound_info or {}).get("account_id"),
                            "bound_environment": (bound_info or {}).get("environment"),
                            "bound_contract_version": (bound_info or {}).get("contract_version"),
                            "bound_api_product_version": (bound_info or {}).get("api_product_version"),
                        })
                        sched_state = "PENDING"
                else:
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
                    if corr_reasons:
                        event_type = "execution.verification_incomplete"
                        event_payload.update({
                            "reason_code": result.reason_code,
                            "rejected_external_ref": clean_ext if ref_rejected else None,
                            "rejected_reconciliation_token": clean_recon if token_rejected else None,
                            "verification_reasons": list(dict.fromkeys(corr_reasons)),
                            "requires_reconcile": True,
                        })
                    else:
                        if (
                            attempt_kind == "RECONCILE"
                            and expected_recon is not None
                            and clean_recon == expected_recon
                            and persisted_recon != expected_recon
                        ):
                            self._append_correlation_verified(
                                conn,
                                tenant_id=tenant_id,
                                work_id=work_id,
                                target_task_id=task_id,
                                verified_by_task_id=task_id,
                                attempt_id=attempt_id,
                                fence=fence,
                                now=now,
                                reconciliation_token=expected_recon,
                                superseded_reconciliation_token=persisted_recon,
                                bound_info=bound_info,
                            )
                        event_type = "execution.result_unknown"
                        event_payload.update({
                            "reconciliation_token": clean_recon,
                            "reason_code": result.reason_code,
                            "waiting_on": result.reason_code,
                            "bound_account_id": (bound_info or {}).get("account_id"),
                            "bound_environment": (bound_info or {}).get("environment"),
                            "bound_contract_version": (bound_info or {}).get("contract_version"),
                            "bound_api_product_version": (bound_info or {}).get("api_product_version"),
                        })
                    sched_state = "UNKNOWN"
            elif isinstance(result, Succeeded):
                target_connector = connector if connector is not None else self._connector
                binfo = bound_info or {}
                recon_ctx = self._storage.get_reconciliation_context(
                    conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id
                )
                connector_expected_recon = (
                    policy._strict_str(
                        self._default_reconcile_token(tenant_id, current, connector=target_connector)
                    )
                    if target_connector is not None
                    else None
                )

                def _verify_succeeded(ctx: dict[str, Any]):
                    p_ext = ctx.get("external_reference")
                    p_recon = ctx.get("reconciliation_token")
                    exp_recon = (
                        connector_expected_recon
                        or policy._strict_str(request_reconciliation_token)
                        or policy._strict_str(p_recon)
                    )
                    v_res = self._verify_succeeded_probe_postcondition(
                        current,
                        result,
                        expected_token=exp_recon,
                        bound_info=binfo,
                        connector=target_connector,
                        expected_external_ref=p_ext,
                        other_task_external_refs=ctx.get("other_task_external_refs") or (),
                        other_task_reconciliation_tokens=ctx.get("other_task_reconciliation_tokens") or (),
                    )
                    return p_ext, p_recon, exp_recon, v_res

                persisted_ext_ref, persisted_recon, expected_recon, ver = _verify_succeeded(recon_ctx)
                if not ver.valid and verified_correlation_repairs:
                    projected_ctx = self._check_and_project_correlation_repairs(
                        conn,
                        tenant_id=tenant_id,
                        work_id=work_id,
                        task_id=task_id,
                        recon_ctx=recon_ctx,
                        repairs=verified_correlation_repairs,
                    )
                    if projected_ctx is not None:
                        _p_ext, _p_recon, _exp_recon, projected_ver = _verify_succeeded(projected_ctx)
                        if projected_ver.valid:
                            recon_ctx = self._persist_verified_correlation_repairs(
                                conn,
                                tenant_id=tenant_id,
                                work_id=work_id,
                                task_id=task_id,
                                attempt_id=attempt_id,
                                fence=fence,
                                now=now,
                                repairs=verified_correlation_repairs,
                            )
                            persisted_ext_ref, persisted_recon, expected_recon, ver = _verify_succeeded(recon_ctx)
                if not ver.valid:
                    untrusted_source = bool(set(ver.reasons) & engine._UNTRUSTED_OR_UNATTRIBUTED_REASONS)
                    keep_unknown = current.get("status") == "UNKNOWN" and untrusted_source
                    new_status = "UNKNOWN" if keep_unknown else "VERIFYING"
                    obs_outcome = "UNKNOWN" if keep_unknown else "PENDING"
                    external_ref = None
                    rejected_ext = policy.validate_external_id(result.external_reference)
                    next_run = _add_seconds(now, self._reconcile_after_seconds)
                    event_type = "execution.verification_incomplete"
                    event_payload.update({
                        "rejected_external_ref": rejected_ext,
                        "verification_reasons": list(ver.reasons),
                        "requires_reconcile": True,
                    })
                    if (
                        isinstance(result.data, dict)
                        and "reconciliation_token" in result.data
                        and (
                            "RECONCILIATION_TOKEN_MISMATCH" in ver.reasons
                            or "OPERATION_CORRELATION_MISMATCH" in ver.reasons
                        )
                    ):
                        event_payload["rejected_reconciliation_token"] = policy._strict_str(
                            result.data.get("reconciliation_token")
                        )
                    sched_state = "UNKNOWN" if keep_unknown else "PENDING"
                else:
                    new_status = "DONE"
                    obs_outcome = "SUCCEEDED"
                    external_ref = ver.external_ref
                    evidence_id = str(uuid.uuid4())
                    evidence = self._storage.create_completion_evidence(
                        conn,
                        tenant_id=tenant_id,
                        evidence_id=evidence_id,
                        work_id=work_id,
                        task_id=task_id,
                        evidence_type=ver.evidence_type or "CHANNEL_PUBLICATION_READBACK",
                        source_account=ver.source_account,
                        environment=ver.environment or "MOCK",
                        external_ref=ver.external_ref or "",
                        source_revision=ver.source_revision,
                        observed_at=result.observed_at,
                        payload_hash=_canonical_hash(result.data),
                        payload_ref=result.evidence_refs[0] if result.evidence_refs else None,
                        verifier_version="service-revision-verifier-v1",
                    )
                    obs_sub_ref = policy.extract_submission_ref(
                        result.data if isinstance(result.data, dict) else None
                    )
                    if (
                        attempt_kind == "RECONCILE"
                        and expected_recon is not None
                        and persisted_recon != expected_recon
                    ):
                        anchor_ref = persisted_ext_ref or obs_sub_ref or ver.external_ref
                        mapped_refs = (
                            [ver.external_ref]
                            if (ver.external_ref is not None and ver.external_ref != anchor_ref)
                            else ()
                        )
                        self._append_correlation_verified(
                            conn,
                            tenant_id=tenant_id,
                            work_id=work_id,
                            target_task_id=task_id,
                            verified_by_task_id=task_id,
                            attempt_id=attempt_id,
                            fence=fence,
                            now=now,
                            reconciliation_token=expected_recon,
                            external_reference=anchor_ref,
                            superseded_reconciliation_token=persisted_recon,
                            mapped_external_references=mapped_refs,
                            bound_info=binfo,
                        )
                    event_type = "execution.verified"
                    event_payload.update({
                        "external_reference": ver.external_ref,
                        "evidence_id": evidence_id,
                        "source_revision": ver.source_revision,
                    })
                    if expected_recon is not None:
                        event_payload["reconciliation_token"] = expected_recon
                    for src_key, dst_key in (
                        ("account_id", "bound_account_id"),
                        ("environment", "bound_environment"),
                        ("contract_version", "bound_contract_version"),
                        ("api_product_version", "bound_api_product_version"),
                    ):
                        if binfo.get(src_key) is not None:
                            event_payload[dst_key] = binfo[src_key]
                    recorded_sub_ref = persisted_ext_ref or obs_sub_ref
                    if recorded_sub_ref is not None and ver.external_ref != recorded_sub_ref:
                        event_payload["submission_ref"] = recorded_sub_ref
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
