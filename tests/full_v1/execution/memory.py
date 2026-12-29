"""僅供無資料庫的單元測試使用的 Workbench／Execution 儲存替身。

正式套件（services/workbench/repository.py）不包含此替身；此檔只存在於 tests/ 下。
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Mapping

from services.authorization.errors import unverified_approval_rejected
from services.execution import policy
from services.workbench.errors import AuthorizationStaleError, WorkPhaseMismatchError
from services.workbench.repository import can_stop


def _canonical_hash(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_ts(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


SYSTEM_ACTOR = {"actor_kind": "SYSTEM", "actor_id": "00000000-0000-4000-8000-000000000099"}


_TRUSTED_CORRELATION_EVENTS = policy.TRUSTED_CORRELATION_EVENTS

_UNTRUSTED_OR_UNATTRIBUTED_REASONS = frozenset({
    "SOURCE_ACCOUNT_MISMATCH",
    "ENVIRONMENT_MISMATCH",
    "MISSING_SOURCE_ACCOUNT",
    "OPERATION_CORRELATION_MISMATCH",
    "MISSING_OPERATION_CORRELATION",
    "INVALID_OPERATION_CORRELATION",
    "INVALID_EXTERNAL_REF",
    "INVALID_LISTING_ID",
    "LISTING_ID_MISMATCH",
    "EXTERNAL_REF_MISMATCH",
    "RECONCILIATION_TOKEN_MISMATCH",
    "INVALID_RECONCILIATION_TOKEN",
    "CHANNEL_MISMATCH",
    "MISSING_CHANNEL",
})


class InMemoryExecutionStorage:
    """配合 InMemoryWorkbenchRepository 實作與 PostgresExecutionStorage 相同介面，並追蹤交易邊界。"""

    def __init__(self, repo: "InMemoryWorkbenchRepository") -> None:
        self._repo = repo

    @contextmanager
    def short_tx(self, tenant_id: str) -> Iterator["InMemoryWorkbenchRepository"]:
        with self._repo._lock:
            self._repo.active_tx_count += 1
            try:
                yield self._repo
            finally:
                self._repo.active_tx_count -= 1

    def get_work(self, conn, *, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        return conn._get_work_unlocked(tenant_id, work_id)

    def get_case(self, conn, *, tenant_id: str, case_id: str) -> dict[str, Any] | None:
        return conn._get_case_unlocked(tenant_id, case_id)

    def get_task(self, conn, *, tenant_id: str, task_id: str) -> dict[str, Any] | None:
        t = conn._tasks.get((tenant_id, task_id))
        return copy.deepcopy(t) if t is not None else None

    def list_tasks_for_work(self, conn, *, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(t)
            for (ten, _), t in conn._tasks.items()
            if ten == tenant_id and t["work_id"]["id"] == work_id
        ]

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
        effective_as_of = as_of or now
        t = conn._tasks.get((tenant_id, task_id))
        if t is None or t["status"] not in ("NEW", "VALIDATING", "READY"):
            return None
        if expected_owner_revision is not None and t["owner_revision"] != expected_owner_revision:
            return None
        if t.get("next_run_at") and _parse_ts(t["next_run_at"]) > _parse_ts(effective_as_of):
            return None
        sched = conn._schedules.get((tenant_id, task_id))
        if sched is not None:
            if sched["state"] != "SCHEDULED":
                return None
            if _parse_ts(sched["due_at"]) > _parse_ts(effective_as_of):
                return None
            if not sched.get("source_revision_current", True):
                return None
        lease = t.get("lease")
        if lease is not None and _parse_ts(lease["leased_until"]) > _parse_ts(now):
            return None
        next_fence = (conn._fences.get((tenant_id, task_id), 0)) + 1
        conn._fences[(tenant_id, task_id)] = next_fence
        t["status"] = "EXECUTING"
        t["revision"] += 1
        t["updated_at"] = now
        t["lease"] = {"holder": holder, "fence_token": next_fence, "leased_until": lease_until}
        row = copy.deepcopy(t)
        row["lease_fence_token"] = next_fence
        row["lease_holder"] = holder
        row["lease_until"] = lease_until
        return row

    def acquire_lease(
        self, conn, *, tenant_id: str, task_id: str, holder: str, now: str, lease_until: str, allowed_statuses: tuple[str, ...]
    ) -> dict[str, Any] | None:
        t = conn._tasks.get((tenant_id, task_id))
        if t is None or t["status"] not in allowed_statuses:
            return None
        lease = t.get("lease")
        if lease is not None and _parse_ts(lease["leased_until"]) > _parse_ts(now):
            return None
        next_fence = (conn._fences.get((tenant_id, task_id), 0)) + 1
        conn._fences[(tenant_id, task_id)] = next_fence
        t["lease"] = {"holder": holder, "fence_token": next_fence, "leased_until": lease_until}
        row = copy.deepcopy(t)
        row["lease_fence_token"] = next_fence
        row["lease_holder"] = holder
        row["lease_until"] = lease_until
        return row

    def release_lease(self, conn, *, tenant_id: str, task_id: str, fence_token: int) -> None:
        t = conn._tasks.get((tenant_id, task_id))
        if t is None:
            return
        if conn._fences.get((tenant_id, task_id)) == fence_token:
            t.pop("lease", None)

    def record_attempt(
        self, conn, *, tenant_id: str, attempt_id: str, task_id: str, attempt_kind: str, fence_token: int, request_hash: str, started_at: str, request_ref: str | None = None
    ) -> dict[str, Any]:
        attempts = conn._attempts.setdefault((tenant_id, task_id), [])
        attempt_no = len(attempts) + 1
        rec = {
            "tenant_id": tenant_id,
            "id": attempt_id,
            "task_id": task_id,
            "attempt_no": attempt_no,
            "attempt_kind": attempt_kind,
            "fence_token": fence_token,
            "request_hash": request_hash,
            "request_ref": request_ref,
            "started_at": started_at,
            "observations": [],
        }
        attempts.append(rec)
        return copy.deepcopy(rec)

    def append_observation(
        self, conn, *, tenant_id: str, attempt_id: str, observed_at: str, transport_result: str, outcome: str, external_ref: str | None = None, evidence_ref: str | None = None
    ) -> None:
        for (ten, _), attempts in conn._attempts.items():
            if ten != tenant_id:
                continue
            for att in attempts:
                if att["id"] == attempt_id:
                    att["observations"].append({
                        "tenant_id": tenant_id,
                        "attempt_id": attempt_id,
                        "sequence": len(att["observations"]) + 1,
                        "observed_at": observed_at,
                        "transport_result": transport_result,
                        "external_ref": external_ref,
                        "evidence_ref": evidence_ref,
                        "outcome": outcome,
                    })
                    return

    def update_task_status(
        self, conn, *, tenant_id: str, task_id: str, expected_revision: int, new_status: str, fence_token: int | None = None, next_run_at: str | None = None
    ) -> dict[str, Any]:
        t = conn._tasks.get((tenant_id, task_id))
        if t is None or t["revision"] != expected_revision:
            raise RuntimeError("version conflict")
        if fence_token is not None and conn._fences.get((tenant_id, task_id)) != fence_token:
            raise RuntimeError("stale fence")
        t["status"] = new_status
        t["revision"] += 1
        if next_run_at is None:
            t.pop("next_run_at", None)
        else:
            t["next_run_at"] = next_run_at
        return copy.deepcopy(t)

    def create_completion_evidence(
        self, conn, *, tenant_id: str, evidence_id: str, work_id: str, task_id: str, evidence_type: str, environment: str, external_ref: str, observed_at: str, verifier_version: str, source_account: str | None = None, source_revision: str | None = None, payload_hash: str | None = None, payload_ref: str | None = None
    ) -> dict[str, Any]:
        ev: dict[str, Any] = {
            "tenant_id": tenant_id,
            "id": evidence_id,
            "work_id": {"tenant_id": tenant_id, "id": work_id},
            "task_id": {"tenant_id": tenant_id, "id": task_id},
            "evidence_type": evidence_type,
            "environment": environment,
            "external_ref": external_ref,
            "observed_at": observed_at,
            "verified_at": observed_at,
            "verifier_version": verifier_version,
        }
        if source_account is not None:
            ev["source_account"] = source_account
        if source_revision is not None:
            ev["source_revision"] = source_revision
        if payload_ref is not None:
            ev["payload_ref"] = payload_ref
        if payload_hash is not None:
            ev["payload_hash"] = payload_hash
        conn._evidence.setdefault((tenant_id, work_id), []).append(copy.deepcopy(ev))
        return ev

    def append_work_event(
        self, conn, *, tenant_id: str, work_id: str, event_type: str, payload: dict[str, Any], occurred_at: str, resource_revision: int | None = None
    ) -> int:
        return conn._append_work_event_unlocked(tenant_id, work_id, event_type, payload, occurred_at, resource_revision)

    def append_outbox_event(
        self, conn, *, tenant_id: str, aggregate_type: str, aggregate_id: str, event_type: str, payload: dict[str, Any], occurred_at: str, resource_revision: int | None = None
    ) -> int:
        return conn._append_outbox_unlocked(tenant_id, aggregate_type, aggregate_id, event_type, payload, occurred_at, resource_revision)

    def get_task_binding_context(self, conn, *, tenant_id: str, task_id: str) -> dict[str, Any]:
        sched = conn._schedules.get((tenant_id, task_id))
        return {
            "tenant_environment": conn._tenant_environments.get(tenant_id),
            "schedule_account_id": (sched or {}).get("account_id"),
        }

    def get_reconciliation_context(self, conn, *, tenant_id: str, work_id: str, task_id: str) -> dict[str, Any]:
        extracted = policy.extract_task_correlation_context(
            target_task_id=str(task_id),
            events=conn._work_events.get((tenant_id, work_id), []),
            trusted_obs_refs=conn._trusted_obs_refs_for_work_unlocked(tenant_id, work_id),
            evidence_rows=conn._evidence.get((tenant_id, work_id), []),
        )
        ctx: dict[str, Any] = {}
        for key in (
            "external_reference",
            "reconciliation_token",
            "waiting_on",
            "bound_account_id",
            "bound_environment",
            "bound_contract_version",
            "bound_api_product_version",
        ):
            if extracted.get(key) is not None:
                ctx[key] = extracted[key]
        ctx["other_task_external_refs"] = extracted["other_task_external_refs"]
        ctx["other_task_reconciliation_tokens"] = extracted["other_task_reconciliation_tokens"]
        ctx["external_reference_verified"] = extracted["external_reference_verified"]
        ctx["reconciliation_token_verified"] = extracted["reconciliation_token_verified"]
        ctx["external_ref_owners"] = extracted["external_ref_owners"]
        ctx["verified_external_ref_tasks"] = extracted["verified_external_ref_tasks"]
        return ctx

    def update_schedule_state(self, conn, *, tenant_id: str, task_id: str, new_state: str) -> None:
        sched = conn._schedules.get((tenant_id, task_id))
        if sched is not None and sched["state"] not in ("DONE", "CANCELLED"):
            sched["state"] = new_state

    def mark_dispatched_authorization(self, conn, *, tenant_id: str, work: dict[str, Any], task: dict[str, Any], now: str) -> None:
        from services.authorization.errors import unverified_approval_rejected

        auth_ref = (work.get("authority_context") or {}).get("execution_authorization_id")
        if not auth_ref or not isinstance(auth_ref, dict) or auth_ref.get("tenant_id") != tenant_id or not auth_ref.get("id"):
            raise unverified_approval_rejected("missing or invalid execution_authorization_id on work")
        if conn._auth_blocked.get((tenant_id, work["id"])):
            raise unverified_approval_rejected("authorization revoked or blocked")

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
        return conn._validate_dispatch_preconditions_unlocked(
            tenant_id=tenant_id,
            work=work,
            task=task,
            now=now,
            as_of=as_of,
            capability_checker=capability_checker,
            escalation_owner=escalation_owner,
        )

    def list_due_schedule_candidates(self, conn, *, tenant_id: str, as_of: str) -> list[dict[str, Any]]:
        out = []
        for (ten, tid), sched in sorted(conn._schedules.items(), key=lambda kv: kv[1]["due_at"]):
            if ten != tenant_id or sched["state"] in ("DONE", "CANCELLED"):
                continue
            if _parse_ts(sched["due_at"]) > _parse_ts(as_of):
                continue
            task = conn._tasks.get((tenant_id, tid))
            if task is None or task["status"] in policy.TERMINAL:
                continue
            out.append({"task_id": tid, "work_id": sched["work_id"], "business_key": task["business_key"]})
        return out

    def aggregate_work(self, conn, *, tenant_id: str, work_id: str, now: str) -> dict[str, Any]:
        return conn._aggregate_work_unlocked(tenant_id, work_id, now)

    def evaluate_due_schedules(
        self, conn, *, tenant_id: str, as_of: str, capability_checker=None, escalation_owner=None
    ) -> list[dict[str, Any]]:
        return conn._evaluate_due_schedules_unlocked(
            tenant_id=tenant_id, as_of=as_of, capability_checker=capability_checker, escalation_owner=escalation_owner
        )


class InMemoryWorkbenchRepository:
    """僅供非 DB 單元測試使用的記憶體儲存層；正式環境不會載入。"""

    def __init__(self, *, strict_cases: bool = False) -> None:
        self._lock = threading.RLock()
        self.active_tx_count = 0
        self._strict_cases = strict_cases
        self._control_roles: dict[tuple[str, str], str] = {}
        self._nonces: dict[str, dict[str, Any]] = {}
        self._works: dict[tuple[str, str], dict[str, Any]] = {}
        self._cases: dict[tuple[str, str], dict[str, Any]] = {}
        self._decisions: dict[tuple[str, str], dict[str, Any]] = {}
        self._tasks: dict[tuple[str, str], dict[str, Any]] = {}
        self._fences: dict[tuple[str, str], int] = {}
        self._drafts: dict[tuple[str, str], dict[str, Any]] = {}
        self._attempts: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._evidence: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._work_events: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._outbox: list[dict[str, Any]] = []
        self._inbox: dict[tuple[str, str | None, str | None, str, str], dict[str, Any]] = {}
        self._inbox_conflicts: list[dict[str, Any]] = []
        self._escalations: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._obligations: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._schedules: dict[tuple[str, str], dict[str, Any]] = {}
        self._auth_blocked: dict[tuple[str, str], tuple[bool, bool]] = {}
        self._capabilities: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
        self._tenant_environments: dict[str, str] = {}

    def as_execution_storage(self) -> InMemoryExecutionStorage:
        return InMemoryExecutionStorage(self)

    # -- Test setup helpers -------------------------------------------------

    def seed_capability(
        self,
        tenant_id: str,
        *,
        account_id: str,
        operation: str,
        contract_version: str = "service-revision-publication-v1",
        checked_at: str = "2026-01-01T00:00:00+00:00",
        support: str = "SUPPORTED",
        authorization_state: str = "ACTIVE",
        merchant_consent: str = "GRANTED",
        operational_availability: str = "AVAILABLE",
        evidence_ref: str = "mock-cap-evidence",
    ) -> None:
        with self._lock:
            key = (tenant_id, account_id, operation, contract_version)
            rows = self._capabilities.setdefault(key, [])
            rows.append({
                "checked_at": checked_at,
                "support": support,
                "authorization_state": authorization_state,
                "merchant_consent": merchant_consent,
                "operational_availability": operational_availability,
                "evidence_ref": evidence_ref,
            })
            rows.sort(key=lambda r: _parse_ts(r["checked_at"]))

    def clear_capabilities(self, tenant_id: str | None = None) -> None:
        with self._lock:
            if tenant_id is None:
                self._capabilities.clear()
            else:
                for key in [k for k in self._capabilities if k[0] == tenant_id]:
                    del self._capabilities[key]

    def seed_case(
        self,
        tenant_id: str,
        case_id: str,
        *,
        owner_revision: int = 0,
        owner: dict[str, Any] | None = None,
        summary: str = "服務改版需求",
        status: str = "OPEN",
    ) -> dict[str, Any]:
        with self._lock:
            c = {
                "tenant_id": tenant_id,
                "id": case_id,
                "next_step": {"summary": summary},
                "status": status,
                "owner_revision": owner_revision,
                "current_owner": owner or {"actor_kind": "AI_AGENT", "actor_id": "00000000-0000-4000-8000-0000000000a1"},
            }
            self._cases[(tenant_id, case_id)] = c
            return copy.deepcopy(c)

    def list_proposal_cases(self, tenant_id: str, actor: dict[str, Any]) -> list[dict[str, str]]:
        with self._lock:
            return [
                dict(case_id=case["id"], label=case["next_step"]["summary"])
                for case in self._cases.values()
                if case["tenant_id"] == tenant_id and case["status"] == "OPEN"
            ]

    def seed_obligation(self, tenant_id: str, work_id: str, obligation: dict[str, Any]) -> None:
        with self._lock:
            self._obligations.setdefault((tenant_id, work_id), []).append(copy.deepcopy(obligation))

    def fulfill_obligation(self, tenant_id: str, work_id: str, obligation_id: str) -> None:
        with self._lock:
            for ob in self._obligations.get((tenant_id, work_id), []):
                if ob["id"] == obligation_id:
                    ob["status"] = "DELIVERED"

    def seed_tenant_environment(self, tenant_id: str, environment: str) -> None:
        with self._lock:
            self._tenant_environments[tenant_id] = str(environment).upper()

    def seed_schedule(
        self,
        tenant_id: str,
        *,
        work_id: str,
        task_id: str,
        due_at: str,
        state: str = "SCHEDULED",
        source_revision_current: bool = True,
        account_id: str | None = None,
    ) -> None:
        with self._lock:
            self._schedules[(tenant_id, task_id)] = {
                "tenant_id": tenant_id,
                "work_id": work_id,
                "task_id": task_id,
                "due_at": due_at,
                "state": state,
                "source_revision_current": source_revision_current,
                "account_id": account_id,
            }

    def set_schedule_auth(self, tenant_id: str, work_id: str, *, authorization_valid: bool, approval_hash_matches: bool = True) -> None:
        with self._lock:
            if authorization_valid and approval_hash_matches:
                self._auth_blocked.pop((tenant_id, work_id), None)
            else:
                self._auth_blocked[(tenant_id, work_id)] = (authorization_valid, approval_hash_matches)

    # -- Reads --------------------------------------------------------------

    def _get_case_unlocked(self, tenant_id: str, case_id: str) -> dict[str, Any] | None:
        found = self._cases.get((tenant_id, case_id))
        return copy.deepcopy(found) if found is not None else None

    def get_case(self, tenant_id: str, case_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._get_case_unlocked(tenant_id, case_id)

    def _get_work_unlocked(self, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        found = self._works.get((tenant_id, work_id))
        if found is None:
            return None
        w = copy.deepcopy(found)
        evs = self._evidence.get((tenant_id, work_id), [])
        if evs:
            w["completion_evidence"] = copy.deepcopy(evs)
        escs = self._escalations.get((tenant_id, work_id), [])
        if escs:
            w["escalations"] = [
                {k: v for k, v in e.items() if k in ("reason", "owner", "due_at", "status", "resolution_ref")}
                for e in escs
            ]
        return w

    def get_work(self, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._get_work_unlocked(tenant_id, work_id)

    def get_work_row(self, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self._works.get((tenant_id, work_id)))

    def list_escalations_for_work(self, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return (self._get_work_unlocked(tenant_id, work_id) or {}).get("escalations", [])

    def list_works(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(work) for (t, _), work in self._works.items() if t == tenant_id]

    def get_decision(self, tenant_id: str, decision_id: str) -> dict[str, Any] | None:
        with self._lock:
            found = self._decisions.get((tenant_id, decision_id))
            return copy.deepcopy(found) if found is not None else None

    def get_task(self, tenant_id: str, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            found = self._tasks.get((tenant_id, task_id))
            return copy.deepcopy(found) if found is not None else None

    def list_tasks_for_work(self, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                copy.deepcopy(t)
                for (t_tenant, _), t in self._tasks.items()
                if t_tenant == tenant_id and t["work_id"]["id"] == work_id
            ]

    def list_attempts_for_work(self, tenant_id: str, work_id: str) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            out: dict[str, list[dict[str, Any]]] = {}
            for t in self._tasks.values():
                if t["tenant_id"] == tenant_id and t["work_id"]["id"] == work_id:
                    tid = t["id"]
                    out[tid] = copy.deepcopy(self._attempts.get((tenant_id, tid), []))
            return out

    def list_evidence_for_work(self, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._evidence.get((tenant_id, work_id), []))

    def list_work_events(self, tenant_id: str, work_id: str, *, event_type: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            evs = self._work_events.get((tenant_id, work_id), [])
            if event_type is not None:
                evs = [e for e in evs if e["event_type"] == event_type]
            return copy.deepcopy(evs)

    def get_draft(self, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        with self._lock:
            found = self._drafts.get((tenant_id, work_id))
            return copy.deepcopy(found) if found is not None else None

    def list_outbox_events(self, tenant_id: str, *, aggregate_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [
                copy.deepcopy(e)
                for e in self._outbox
                if e["tenant_id"] == tenant_id and (aggregate_id is None or e["aggregate_id"] == aggregate_id)
            ]

    def list_inbox_events(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(v) for (t, *_), v in self._inbox.items() if t == tenant_id]

    def list_inbox_conflicts(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(c) for c in self._inbox_conflicts if c["tenant_id"] == tenant_id]

    # -- Internal event/outbox/aggregate helpers ----------------------------

    def _append_work_event_unlocked(
        self, tenant_id: str, work_id: str, event_type: str, payload: dict[str, Any], occurred_at: str, resource_revision: int | None = None
    ) -> int:
        evs = self._work_events.setdefault((tenant_id, work_id), [])
        seq = len(evs) + 1
        evs.append({
            "tenant_id": tenant_id,
            "work_id": work_id,
            "sequence": seq,
            "event_type": event_type,
            "schema_version": "1.0",
            "payload": copy.deepcopy(payload),
            "occurred_at": occurred_at,
            "resource_revision": resource_revision,
        })
        return seq

    def _append_outbox_unlocked(
        self, tenant_id: str, aggregate_type: str, aggregate_id: str, event_type: str, payload: dict[str, Any], occurred_at: str, resource_revision: int | None = None
    ) -> int:
        existing = [e for e in self._outbox if e["tenant_id"] == tenant_id and e["aggregate_type"] == aggregate_type and e["aggregate_id"] == aggregate_id]
        seq = len(existing) + 1
        self._outbox.append({
            "tenant_id": tenant_id,
            "id": str(uuid.uuid4()),
            "aggregate_type": aggregate_type,
            "aggregate_id": aggregate_id,
            "sequence": seq,
            "event_type": event_type,
            "schema_version": "1.0",
            "payload": copy.deepcopy(payload),
            "occurred_at": occurred_at,
            "resource_revision": resource_revision,
        })
        return seq

    def _trusted_obs_refs_for_work_unlocked(self, tenant_id: str, work_id: str) -> dict[str, list[str]]:
        evs = self._work_events.get((tenant_id, work_id), [])
        incomplete_attempts = {
            str((ev.get("payload") or {}).get("attempt_id") or "")
            for ev in evs
            if ev.get("event_type") == "execution.verification_incomplete"
        }
        waiting_attempts = {
            str((ev.get("payload") or {}).get("attempt_id") or "")
            for ev in evs
            if ev.get("event_type") == "execution.waiting_external"
        }
        out: dict[str, list[str]] = {}
        for (ten, att_tid), attempts in self._attempts.items():
            if ten != tenant_id:
                continue
            att_task = self._tasks.get((tenant_id, att_tid))
            if att_task is None or att_task["work_id"]["id"] != work_id:
                continue
            for att in sorted(attempts, key=lambda a: a.get("attempt_no", 0)):
                att_id = str(att.get("id") or "")
                kind = att.get("attempt_kind")
                if kind not in ("DISPATCH", "RECONCILE") or att_id in incomplete_attempts:
                    continue
                for obs in sorted(att.get("observations", []), key=lambda o: o.get("sequence", 0)):
                    ext_ref = obs.get("external_ref")
                    if not ext_ref:
                        continue
                    outcome = obs.get("outcome")
                    has_ev = obs.get("evidence_ref") is not None
                    if kind == "DISPATCH":
                        trusted = outcome == "PENDING" or (outcome == "SUCCEEDED" and has_ev)
                    else:
                        trusted = (outcome == "SUCCEEDED" and has_ev) or (
                            outcome == "PENDING" and att_id in waiting_attempts
                        )
                    if trusted:
                        out.setdefault(str(att_tid), []).append(str(ext_ref))
        return out

    def _task_correlation_context_unlocked(
        self, tenant_id: str, work_id: str, task: dict[str, Any]
    ) -> dict[str, Any]:
        task_id = str(task["id"])
        evs = self._work_events.get((tenant_id, work_id), [])
        sched = self._schedules.get((tenant_id, task_id))
        extracted = policy.extract_task_correlation_context(
            target_task_id=task_id,
            events=evs,
            trusted_obs_refs=self._trusted_obs_refs_for_work_unlocked(tenant_id, work_id),
            evidence_rows=self._evidence.get((tenant_id, work_id), []),
        )
        exp_acc = (sched or {}).get("account_id")
        if exp_acc is None and extracted.get("bound_account_id"):
            exp_acc = str(extracted["bound_account_id"])
        exp_env = policy.normalize_evidence_environment(self._tenant_environments.get(tenant_id))
        if extracted.get("bound_environment"):
            ev_env = policy.normalize_evidence_environment(extracted["bound_environment"])
            if ev_env is not None:
                exp_env = ev_env

        return {
            "expected_account_id": exp_acc,
            "expected_environment": exp_env,
            "expected_external_ref": extracted["external_reference"],
            "expected_reconciliation_token": extracted["reconciliation_token"],
            "expected_business_key": task.get("business_key"),
            "other_task_external_refs": extracted["other_task_external_refs"],
            "other_task_reconciliation_tokens": extracted["other_task_reconciliation_tokens"],
            "allowed_mapped_external_refs": extracted["allowed_mapped_external_refs"],
        }

    def _aggregate_work_unlocked(
        self,
        tenant_id: str,
        work_id: str,
        now: str,
        *,
        stopped: bool | None = None,
        responsible: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        work = self._works[(tenant_id, work_id)]
        if work["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
            return self._get_work_unlocked(tenant_id, work_id)

        tasks = [t for (ten, _), t in self._tasks.items() if ten == tenant_id and t["work_id"]["id"] == work_id]
        evidence = self._evidence.get((tenant_id, work_id), [])
        evs = self._work_events.get((tenant_id, work_id), [])
        fail_reasons: dict[str, str] = {}
        for ev in evs:
            p = ev.get("payload") or {}
            if p.get("task_id") and p.get("fail_reason"):
                fail_reasons[str(p["task_id"])] = str(p["fail_reason"])

        children = []
        for t in tasks:
            if t["kind"] != "ACTION":
                continue
            label = (t.get("request_snapshot") or {}).get("channel") or t["business_key"]
            children.append({
                "id": t["id"],
                "status": t["status"],
                "label": label,
                "required": (t.get("postcondition") or {}).get("required", True),
                "reason": fail_reasons.get(t["id"]),
            })
        outstanding = [
            {
                "id": ob["id"],
                "status": ob["status"],
                "label": ob.get("label") or ob["id"],
                "reason": ob.get("reason") or f"必要責任未完成 ({ob['status']})",
                "required": ob.get("required", True),
            }
            for ob in self._obligations.get((tenant_id, work_id), [])
            if ob.get("required", True) and ob["status"] != "DELIVERED"
        ]
        is_stopped = stopped if stopped is not None else any(ev.get("event_type") == "work.stop_requested" for ev in evs)
        agg = policy.aggregate_children(children, outstanding_obligations=outstanding, stopped=is_stopped)
        target_work_status = agg.work_status
        target_group_status = agg.group_status
        if (is_stopped and not any(c.get("required", True) for c in children)
                and not any(c["status"] in policy.SENT_OPEN for c in children)
                and not outstanding):
            target_work_status = "CANCELLED"
            target_group_status = "CANCELLED"

        tasks_by_id = {str(t["id"]): t for t in tasks if t["kind"] == "ACTION"}
        valid_evidence: list[dict[str, Any]] = []
        valid_task_ids: set[str] = set()
        for ev in evidence:
            tid_ref = ev.get("task_id")
            tid = str(tid_ref["id"] if isinstance(tid_ref, dict) else tid_ref) if tid_ref is not None else None
            if tid is None or tid not in tasks_by_id:
                valid_evidence.append(ev)
                continue
            corr = self._task_correlation_context_unlocked(tenant_id, work_id, tasks_by_id[tid])
            ok, _reasons = policy.verify_stored_completion_evidence(
                task=tasks_by_id[tid],
                evidence=ev,
                expected_account_id=corr["expected_account_id"],
                expected_environment=corr["expected_environment"],
                expected_external_ref=corr["expected_external_ref"],
                other_task_external_refs=corr["other_task_external_refs"],
                allowed_mapped_external_refs=corr["allowed_mapped_external_refs"],
            )
            if ok:
                valid_evidence.append(ev)
                valid_task_ids.add(tid)

        if target_work_status == "COMPLETED":
            required_done = {c["id"] for c in children if c.get("required", True) and c["status"] == "DONE"}
            if not valid_evidence or (required_done - valid_task_ids):
                target_work_status = "VERIFYING"
                target_group_status = "VERIFYING"

        group_task = next((t for t in tasks if t["kind"] == "GROUP"), None)
        if group_task is not None and group_task["status"] != target_group_status:
            group_task["status"] = target_group_status
            group_task["revision"] += 1
            group_task["updated_at"] = now

        # Sync completion_conditions using verified evidence only
        cond_changed = False
        ev_by_task = {
            str(e["task_id"]["id"] if isinstance(e["task_id"], dict) else e["task_id"]): e["id"]
            for e in valid_evidence if e.get("task_id")
        }
        for t in tasks:
            if t["id"] in ev_by_task:
                ch = (t.get("request_snapshot") or {}).get("channel")
                if ch:
                    for cond in work["completion_conditions"]:
                        if cond["condition_id"] == f"channel_{ch.lower()}_live":
                            if not cond.get("satisfied") or cond.get("evidence_ref") != ev_by_task[t["id"]]:
                                cond["satisfied"] = True
                                cond["evidence_ref"] = ev_by_task[t["id"]]
                                cond_changed = True

        if target_work_status == work["status"] and target_work_status in {"RUNNING", "VERIFYING"} and not cond_changed:
            return self._get_work_unlocked(tenant_id, work_id)

        prev_responsible = (work.get("waiting_external") or {}).get("responsible")
        for field in ("waiting_external", "partial_summary", "failure", "completion_record", "cancellation"):
            work.pop(field, None)
        prev = work["status"]
        work["status"] = target_work_status
        if target_work_status == "WAITING_EXTERNAL":
            known_ids = {t["id"] for t in tasks}
            wids = [tid for tid in agg.waiting_task_ids if tid in known_ids] or [t["id"] for t in tasks if t["kind"] == "ACTION"][:1]
            case = self._cases.get((tenant_id, work["case_id"]["id"]))
            effective_responsible = responsible or prev_responsible or (case or {}).get("current_owner") or SYSTEM_ACTOR
            work["waiting_external"] = {
                "task_refs": [{"tenant_id": tenant_id, "id": tid} for tid in wids],
                "waiting_reason": agg.waiting_reason or "KNOWN_PENDING",
                "responsible": copy.deepcopy(effective_responsible),
            }
        elif target_work_status == "PARTIAL":
            work["partial_summary"] = {
                "completed_items": list(agg.completed),
                "incomplete_items": [{"item": i, "reason": r} for i, r in agg.incomplete],
                "as_of": now,
            }
        elif target_work_status == "FAILED":
            work["failure"] = {
                "reason": "; ".join(f"{i}: {r}" for i, r in agg.incomplete) or "所有子項失敗",
                "irreversible_effects_resolved": True,
            }
        elif target_work_status == "CANCELLED":
            work["cancellation"] = {"reason": "未送出的子項已停止"}
        elif target_work_status == "COMPLETED":
            work["completion_record"] = {
                "evidence_refs": [{"tenant_id": tenant_id, "id": e["id"]} for e in valid_evidence],
                "verifier_version": "service-revision-verifier-v1",
                "completed_at": now,
                "completion_contract_version": work["completion_contract_version"],
            }

        work["revision"] += 1
        work["updated_at"] = now
        if prev != target_work_status or target_work_status in {"COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}:
            ev_name = {
                "WAITING_EXTERNAL": "work.waiting",
                "COMPLETED": "work.completed",
                "PARTIAL": "work.partial",
                "FAILED": "work.failed",
                "CANCELLED": "work.cancelled",
            }.get(target_work_status)
            if ev_name:
                self._append_outbox_unlocked(
                    tenant_id, "WORK", work_id, ev_name,
                    {"work_id": work_id, "status": target_work_status}, now, work["revision"],
                )
        return self._get_work_unlocked(tenant_id, work_id)

    # -- Writes matching PostgresWorkbenchRepository ------------------------

    def create_proposal_work(
        self,
        *,
        tenant_id: str,
        work_id: str,
        case_id: str,
        work_type: str,
        objective: str,
        completion_contract_version: str,
        completion_conditions: list[dict[str, Any]],
        principal: dict[str, Any],
        waiting_input: dict[str, Any],
        draft: dict[str, Any],
        now: str,
    ) -> dict[str, Any]:
        with self._lock:
            case = self._cases.get((tenant_id, case_id))
            if case is None:
                if self._strict_cases:
                    raise PermissionError
                case = self.seed_case(tenant_id, case_id)
            elif case["status"] != "OPEN":
                raise PermissionError
            work = {
                "tenant_id": tenant_id,
                "id": work_id,
                "case_id": {"tenant_id": tenant_id, "id": case_id},
                "work_type": work_type,
                "objective": objective,
                "completion_contract_version": completion_contract_version,
                "completion_conditions": copy.deepcopy(completion_conditions),
                "principal": copy.deepcopy(principal),
                "status": "WAITING_INPUT",
                "revision": 1,
                "waiting_input": copy.deepcopy(waiting_input),
                "created_at": now,
                "updated_at": now,
            }
            self._works[(tenant_id, work_id)] = work
            self._drafts[(tenant_id, work_id)] = copy.deepcopy(draft)
            self._append_work_event_unlocked(tenant_id, work_id, "work.accepted", {"case_id": case_id}, now, 1)
            self._append_outbox_unlocked(tenant_id, "WORK", work_id, "work.accepted", {"work_id": work_id}, now, 1)
            return self._get_work_unlocked(tenant_id, work_id)

    def update_proposal_input(
        self,
        *,
        tenant_id: str,
        work_id: str,
        expected_revision: int,
        waiting_input: dict[str, Any],
        draft: dict[str, Any],
        now: str,
    ) -> dict[str, Any]:
        with self._lock:
            work = self._works[(tenant_id, work_id)]
            if work["revision"] != expected_revision:
                raise RuntimeError("version conflict")
            work["waiting_input"] = copy.deepcopy(waiting_input)
            work["revision"] += 1
            work["updated_at"] = now
            self._drafts[(tenant_id, work_id)] = copy.deepcopy(draft)
            return self._get_work_unlocked(tenant_id, work_id)

    def create_decision_card(
        self,
        *,
        tenant_id: str,
        work_id: str,
        expected_work_revision: int,
        decision: dict[str, Any],
        now: str,
        issue_auth_nonce: bool = False,
        actor: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], str | None]:
        with self._lock:
            work = self._works[(tenant_id, work_id)]
            if work["revision"] != expected_work_revision:
                raise RuntimeError("version conflict")
            self._decisions[(tenant_id, decision["id"])] = copy.deepcopy(decision)
            work["status"] = "WAITING_DECISION"
            work.pop("waiting_input", None)
            work["waiting_decision"] = {"decision_ref": {"tenant_id": tenant_id, "id": decision["id"]}}
            work["revision"] += 1
            work["updated_at"] = now
            nonce_id = self.reissue_decision_nonce(tenant_id, work, decision, actor) if issue_auth_nonce else None
            return self._get_work_unlocked(tenant_id, work_id), copy.deepcopy(decision), nonce_id

    def reissue_decision_nonce(self, tenant_id: str, work: dict[str, Any], decision: dict[str, Any], actor: dict[str, Any] | None) -> str:
        with self._lock:
            current = self._works[(tenant_id, work["id"])]
            if (current["revision"] != work["revision"] or current["status"] != "WAITING_DECISION"
                    or self._decisions.get((tenant_id, decision["id"])) != decision):
                raise AuthorizationStaleError("工作或決定已變更")
            nonce_id = str(uuid.uuid4())
            self._nonces[nonce_id] = {
                "tenant_id": tenant_id,
                "decision_id": decision["id"],
                "revision": decision["revision"],
                "payload_hash": decision["payload_hash"],
                "actor_id": (actor or {}).get("actor_id"),
                "consumed": False,
            }
            return nonce_id

    def _consume_confirmation(
        self,
        tenant_id: str,
        work_id: str,
        expected_work_revision: int,
        decision: dict[str, Any],
        actor: dict[str, Any] | None,
        nonce_id: str | None,
    ) -> None:
        work = self._works[(tenant_id, work_id)]
        if (work["revision"] != expected_work_revision or work["status"] != "WAITING_DECISION"
                or decision["status"] != "PENDING" or self._decisions.get((tenant_id, decision["id"])) != decision):
            raise AuthorizationStaleError("工作或決定已變更")
        if actor is None:
            return
        record = self._nonces.get(nonce_id) if nonce_id else None
        if (not record or record["consumed"] or record.get("actor_id") != actor["actor_id"]
                or record["tenant_id"] != tenant_id or record["decision_id"] != decision["id"]
                or record["revision"] != decision["revision"] or record["payload_hash"] != decision["payload_hash"]):
            raise unverified_approval_rejected("無法核對這次服務改版決定的確認")
        record["consumed"] = True

    def reject_decision_and_cancel(
        self,
        *,
        tenant_id: str,
        work_id: str,
        expected_work_revision: int,
        decision_id: str,
        reviewed_revision: int,
        selected_option_id: str,
        now: str,
        rejected_by: dict[str, Any] | None = None,
        nonce_id: str | None = None,
        reason: str = "merchant did not approve the proposed service revision",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            decision = self._decisions[(tenant_id, decision_id)]
            self._consume_confirmation(tenant_id, work_id, expected_work_revision, decision, rejected_by, nonce_id)
            decision["status"] = "REJECTED"
            decision["selected_option_id"] = selected_option_id
            work = self._works[(tenant_id, work_id)]
            work["status"] = "CANCELLED"
            work.pop("waiting_decision", None)
            work["cancellation"] = {"reason": reason}
            work["revision"] += 1
            work["updated_at"] = now
            return self._get_work_unlocked(tenant_id, work_id)

    def approve_decision_and_start_execution(
        self,
        *,
        tenant_id: str,
        work_id: str,
        expected_work_revision: int,
        decision: dict[str, Any],
        selected_option_id: str,
        group_task: dict[str, Any],
        child_tasks: list[dict[str, Any]],
        now: str,
        approved_by: dict[str, Any] | None = None,
        verified_actor_ref: str | None = None,
        nonce_id: str | None = None,
        idempotency_key: str | None = None,
        authorization_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._consume_confirmation(tenant_id, work_id, expected_work_revision, decision, approved_by, nonce_id)
            stored_decision = self._decisions[(tenant_id, decision["id"])]
            stored_decision["status"] = "APPROVED"
            stored_decision["selected_option_id"] = selected_option_id

            self._tasks[(tenant_id, group_task["id"])] = copy.deepcopy(group_task)
            task_refs = [{"tenant_id": tenant_id, "id": group_task["id"]}]
            for child in child_tasks:
                self._tasks[(tenant_id, child["id"])] = copy.deepcopy(child)
                task_refs.append({"tenant_id": tenant_id, "id": child["id"]})

            work = self._works[(tenant_id, work_id)]
            auth_id = authorization_id or str(uuid.uuid4())
            work["authority_context"] = {"execution_authorization_id": {"tenant_id": tenant_id, "id": auth_id}}
            for child in child_tasks:
                snap = child.get("request_snapshot") or {}
                acc = snap.get("account") or snap.get("account_id")
                ver = snap.get("contract_version") or snap.get("service_or_policy_version") or child.get("postcondition_version")
                if acc and ver:
                    cap_key = (tenant_id, str(acc), child["operation"], str(ver))
                    if cap_key not in self._capabilities:
                        self._capabilities[cap_key] = [{
                            "checked_at": "2026-01-01T00:00:00+00:00",
                            "support": "SUPPORTED",
                            "authorization_state": "ACTIVE",
                            "merchant_consent": "GRANTED",
                            "operational_availability": "AVAILABLE",
                            "evidence_ref": f"mock-cap:{acc}",
                        }]
            work["status"] = "RUNNING"
            work.pop("waiting_decision", None)
            work["execution_task_refs"] = task_refs
            work["revision"] += 1
            work["updated_at"] = now
            self._append_outbox_unlocked(
                tenant_id, "WORK", work_id, "execution.tasks_created",
                {"work_id": work_id, "group_task_id": group_task["id"]}, now, work["revision"],
            )
            return self._get_work_unlocked(tenant_id, work_id)

    def work_control_role(self, tenant_id: str, actor: dict[str, Any]) -> str | None:
        if actor["actor_kind"] == "EMPLOYEE":
            return self._control_roles.get((tenant_id, actor["actor_id"]))
        return None

    def stop_work(self, tenant_id: str, work_id: str, *, reason: str, now: str, actor=None) -> dict[str, Any]:
        with self._lock:
            tasks = [t for (ten, _), t in self._tasks.items() if ten == tenant_id and t["work_id"]["id"] == work_id]
            work = self._get_work_unlocked(tenant_id, work_id)
            if actor is not None:
                scheduled = any("publication_id" in task["request_snapshot"] for task in tasks)
                if not can_stop(self.work_control_role(tenant_id, actor), actor, work["principal"], scheduled):
                    raise PermissionError
            plan = policy.plan_stop([{"id": t["id"], "status": t["status"], "kind": t["kind"]} for t in tasks])
            prior = self.list_work_events(tenant_id, work_id, event_type="work.stop_requested")
            if prior:
                return dict(cancelled=prior[-1]["payload"]["cancelled"], reconcile=list(plan.reconcile), work=work)
            if work["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                raise WorkPhaseMismatchError("已結束的工作無法停止")
            cancelled, reconcile = [], list(plan.reconcile)
            for tid in plan.cancel:
                t = self._tasks[(tenant_id, tid)]
                if t["status"] in policy.UNSENT and t.get("lease") is None:
                    t["status"] = "CANCELLED"
                    t["revision"] += 1
                    cancelled.append(tid)
                    if (tenant_id, tid) in self._schedules:
                        self._schedules[(tenant_id, tid)]["state"] = "CANCELLED"
                else:
                    reconcile.append(tid)
            self._append_work_event_unlocked(
                tenant_id, work_id, "work.stop_requested",
                {"reason": reason, "cancelled": cancelled, "reconcile": reconcile}, now,
            )
            work = self._aggregate_work_unlocked(tenant_id, work_id, now, stopped=True)
            return {"cancelled": cancelled, "reconcile": reconcile, "work": work}

    def take_over(
        self,
        tenant_id: str,
        *,
        case_id: str,
        work_id: str,
        new_owner: dict[str, Any],
        reason: str,
        now: str,
        at_takeover_snapshot: dict[str, Any] | None = None,
        expected_thread: dict[str, Any] | None = None,
        expected_attempt: dict[str, Any] | None = None,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        # 這個記憶體替身沒有 services/execution/engine.py 的 Thread 租約概念（lock_case_leases()
        # 永遠查無租約列可核對），expected_thread／expected_attempt／expected_epoch 只接受不核對
        # ——與正式 engine.take_over_work() 在完全無租約時「有預期值即拒絕」的行為不同，因為本
        # 替身本來就不支援任何 Thread 租約場景；僅供無資料庫的 Work/Execution 流程單元測試使用。
        with self._lock:
            case = self._cases.get((tenant_id, case_id)) or self.seed_case(tenant_id, case_id)
            case["owner_revision"] += 1
            case["current_owner"] = copy.deepcopy(new_owner)
            new_rev = case["owner_revision"]

            tasks = [t for (ten, _), t in self._tasks.items() if ten == tenant_id and t["work_id"]["id"] == work_id]
            plan = policy.plan_stop([{"id": t["id"], "status": t["status"], "kind": t["kind"]} for t in tasks])
            cancelled, reconcile = [], list(plan.reconcile)
            for tid in plan.cancel:
                t = self._tasks[(tenant_id, tid)]
                if t["status"] in policy.UNSENT and t.get("lease") is None:
                    t["status"] = "CANCELLED"
                    t["revision"] += 1
                    cancelled.append(tid)
                    if (tenant_id, tid) in self._schedules:
                        self._schedules[(tenant_id, tid)]["state"] = "CANCELLED"
                else:
                    reconcile.append(tid)

            self._append_work_event_unlocked(
                tenant_id, work_id, "work.taken_over",
                {
                    "owner_revision": new_rev,
                    "new_owner": new_owner,
                    "scopes": ["REPLY", "EXECUTION"],
                    "reason": reason,
                    "at_takeover_snapshot": copy.deepcopy(at_takeover_snapshot or {}),
                    "cancelled": cancelled,
                    "reconcile": reconcile,
                },
                now, new_rev,
            )
            work = self._get_work_unlocked(tenant_id, work_id)
            if tasks and work and work["status"] not in {"COMPLETED", "FAILED", "CANCELLED", "WAITING_INPUT", "WAITING_DECISION"}:
                work = self._aggregate_work_unlocked(tenant_id, work_id, now, responsible=new_owner)
            return {
                "owner_revision": new_rev,
                "scopes": ("REPLY", "EXECUTION"),
                "cancelled": cancelled,
                "reconcile": reconcile,
                "work": work,
            }

    def assert_ai_reply_allowed(self, tenant_id: str, *, case_id: str, request_owner_revision: int) -> bool:
        with self._lock:
            case = self._cases.get((tenant_id, case_id))
            if case is None or (case.get("current_owner") or {}).get("actor_kind") != "AI_AGENT":
                return False
            return policy.may_emit_reply(
                case_owner_revision=case["owner_revision"],
                request_owner_revision=request_owner_revision,
            )

    def return_to_ai(
        self,
        tenant_id: str,
        *,
        case_id: str,
        work_id: str,
        ai_owner: dict[str, Any],
        source_reader: Callable[[], dict[str, Any]],
        ai_proposal: dict[str, Any],
        now: str,
        expected_thread: dict[str, Any] | None = None,
        expected_attempt: dict[str, Any] | None = None,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        # 同 take_over() 的說明：本替身無 Thread 租約概念，expected_* 只接受不核對。
        with self._lock:
            case = self._cases[(tenant_id, case_id)]
            takeover_rev = case["owner_revision"]
            taken = [e for e in self._work_events.get((tenant_id, work_id), []) if e["event_type"] == "work.taken_over"]
            at_takeover = copy.deepcopy(taken[-1]["payload"].get("at_takeover_snapshot") or {}) if taken else {}

        # 外部重讀於交易鎖外執行
        human_current = source_reader()
        plan = policy.plan_return_to_ai(
            at_takeover=at_takeover, human_current=human_current, ai_proposal=ai_proposal
        )

        with self._lock:
            case = self._cases[(tenant_id, case_id)]
            if case["owner_revision"] != takeover_rev:
                raise RuntimeError("owner_revision changed during return_to_ai")
            case["owner_revision"] += 1
            case["current_owner"] = copy.deepcopy(ai_owner)
            new_rev = case["owner_revision"]
            self._append_work_event_unlocked(
                tenant_id, work_id, "work.returned_to_ai",
                {
                    "owner_revision": new_rev,
                    "ai_owner": ai_owner,
                    "merged": plan.merged,
                    "conflicts": list(plan.conflicts),
                    "reread_required": plan.reread_required,
                },
                now, new_rev,
            )
            return {
                "owner_revision": new_rev,
                "merged": plan.merged,
                "conflicts": plan.conflicts,
                "reread_required": plan.reread_required,
                "human_current": dict(human_current),
            }

    def process_inbound_event(
        self,
        *,
        tenant_id: str,
        task_id: str,
        event_id: str,
        source_event_id: str,
        producer: str,
        outcome: str,
        now: str,
        external_ref: str | None = None,
        source_sequence: int | None = None,
        source_revision: str | None = None,
        environment: str = "MOCK",
        connector_account_id: str | None = None,
        waiting_on: str | None = None,
        fail_reason: str | None = None,
        evidence_type: str | None = None,
        escalation_owner: dict[str, Any] | None = None,
        observed_sales_state: str | None = None,
        channel: str | None = None,
        listing_id: str | None = None,
        observed_payload: dict[str, Any] | None = None,
        submission_ref: str | None = None,
        reconciliation_token: str | None = None,
        business_key: str | None = None,
    ) -> dict[str, Any]:
        upper = outcome.upper()
        norm_outcome = (
            "SUCCEEDED" if upper in ("CONFIRMED", "LIVE_VERIFIED", "SUCCEEDED")
            else ("FAILED" if upper in ("REJECTED", "FAILED") else ("PENDING" if upper in ("PENDING", "WAITING") else upper))
        )
        inbox_env = policy.normalize_evidence_environment(environment)
        raw_payload = {
            "task_id": task_id,
            "outcome": norm_outcome,
            "connector_account_id": connector_account_id,
            "environment": environment,
            "external_ref": external_ref,
            "listing_id": listing_id,
            "source_sequence": source_sequence,
            "source_revision": source_revision,
            "observed_sales_state": observed_sales_state,
            "channel": channel,
            "evidence_type": evidence_type,
            "observed_payload": dict(observed_payload) if isinstance(observed_payload, Mapping) else observed_payload,
            "waiting_on": waiting_on,
        }
        if submission_ref is not None:
            raw_payload["submission_ref"] = submission_ref
        if reconciliation_token is not None:
            raw_payload["reconciliation_token"] = reconciliation_token
        if business_key is not None:
            raw_payload["business_key"] = business_key
        raw_hash = _canonical_hash(raw_payload)
        key = (tenant_id, connector_account_id, inbox_env, producer, source_event_id)

        with self._lock:
            existing = self._inbox.get(key)
            if existing is not None:
                if existing["raw_hash"] != raw_hash:
                    existing["processing_status"] = "QUARANTINED"
                    self._inbox_conflicts.append({
                        "tenant_id": tenant_id,
                        "id": event_id,
                        "inbox_event_id": existing["id"],
                        "conflicting_hash": raw_hash,
                        "conflicting_payload": raw_payload,
                    })
                    return {"inbox_outcome": "conflict", "applied": False, "classification": "CONFLICT"}
                if existing["processing_status"] != "RECEIVED":
                    return {"inbox_outcome": "duplicate", "applied": False, "classification": "DUPLICATE"}
                inbox_outcome = "duplicate"
                inbox_event_id = existing["id"]
            else:
                self._inbox[key] = {
                    "tenant_id": tenant_id,
                    "id": event_id,
                    "connector_account_id": connector_account_id,
                    "environment": environment,
                    "producer": producer,
                    "source_event_id": source_event_id,
                    "raw_hash": raw_hash,
                    "raw_payload": raw_payload,
                    "processing_status": "RECEIVED",
                    "processed_at": None,
                }
                inbox_outcome = "created"
                inbox_event_id = event_id

            task = self._tasks.get((tenant_id, task_id))
            if task is None:
                self._inbox[key]["processing_status"] = "PROCESSED"
                self._inbox[key]["processed_at"] = now
                return {"inbox_outcome": inbox_outcome, "applied": False, "classification": "TASK_NOT_FOUND"}

            work_id = task["work_id"]["id"]
            seqs = [
                ev["payload"]["source_sequence"]
                for ev in self._work_events.get((tenant_id, work_id), [])
                if ev["event_type"] == "execution.inbound_event_applied"
                and ev["payload"].get("task_id") == task_id
                and ev["payload"].get("source_sequence") is not None
            ]
            last_seq = max(seqs) if seqs else None
            classification = policy.classify_event(
                task["status"], event_outcome=norm_outcome, event_sequence=source_sequence, last_sequence=last_seq
            )
            if classification == "STALE":
                self._append_work_event_unlocked(
                    tenant_id, work_id, "execution.inbound_event_ignored_stale",
                    {"task_id": task_id, "source_sequence": source_sequence, "outcome": norm_outcome}, now,
                )
                self._inbox[key]["processing_status"] = "PROCESSED"
                self._inbox[key]["processed_at"] = now
                return {"inbox_outcome": inbox_outcome, "applied": False, "classification": "STALE"}

            if classification == "CONTRADICTION":
                escs = self._escalations.setdefault((tenant_id, work_id), [])
                open_esc = next((e for e in escs if e.get("task_id") == task_id and e["status"] == "OPEN"), None)
                esc_created = False
                if open_esc is None:
                    open_esc = {
                        "id": str(uuid.uuid4()),
                        "task_id": task_id,
                        "reason": f"任務 {task_id} 已終態 ({task['status']}) 但收到矛盾事件 {norm_outcome}",
                        "owner": escalation_owner or SYSTEM_ACTOR,
                        "due_at": now,
                        "status": "OPEN",
                    }
                    escs.append(open_esc)
                    esc_created = True
                self._append_work_event_unlocked(
                    tenant_id, work_id, "execution.inbound_event_contradiction",
                    {"task_id": task_id, "outcome": norm_outcome, "source_sequence": source_sequence}, now,
                )
                self._inbox[key]["processing_status"] = "PROCESSED"
                self._inbox[key]["processed_at"] = now
                return {
                    "inbox_outcome": inbox_outcome, "applied": False, "classification": "CONTRADICTION",
                    "escalation": copy.deepcopy(open_esc), "escalation_created": esc_created,
                }

            corr = self._task_correlation_context_unlocked(tenant_id, work_id, task)

            verification_reasons: tuple[str, ...] = ()
            verified: policy.PostconditionVerification | None = None
            if norm_outcome == "SUCCEEDED":
                verified = policy.verify_completion_postcondition(
                    operation=str(task.get("operation") or ""),
                    postcondition=task.get("postcondition") or {},
                    request_snapshot=task.get("request_snapshot") or {},
                    evidence_type=evidence_type,
                    source_account=connector_account_id,
                    environment=environment,
                    external_ref=external_ref,
                    listing_id=listing_id,
                    source_revision=source_revision,
                    observed_sales_state=observed_sales_state,
                    channel=channel,
                    observed_payload=observed_payload,
                    expected_account_id=corr["expected_account_id"],
                    expected_environment=corr["expected_environment"],
                    submission_ref=submission_ref,
                    reconciliation_token=reconciliation_token,
                    business_key=business_key,
                    expected_external_ref=corr["expected_external_ref"],
                    expected_reconciliation_token=corr["expected_reconciliation_token"],
                    expected_business_key=corr["expected_business_key"],
                    other_task_external_refs=corr["other_task_external_refs"],
                    other_task_reconciliation_tokens=corr["other_task_reconciliation_tokens"],
                )
                if not verified.valid:
                    verification_reasons = verified.reasons
            else:
                verification_reasons = policy.verify_inbound_source_and_correlation(
                    operation=str(task.get("operation") or ""),
                    postcondition=task.get("postcondition") or {},
                    request_snapshot=task.get("request_snapshot") or {},
                    source_account=connector_account_id,
                    environment=environment,
                    external_ref=external_ref,
                    listing_id=listing_id,
                    submission_ref=submission_ref,
                    reconciliation_token=reconciliation_token,
                    business_key=business_key,
                    channel=channel,
                    observed_payload=observed_payload,
                    expected_account_id=corr["expected_account_id"],
                    expected_environment=corr["expected_environment"],
                    expected_external_ref=corr["expected_external_ref"],
                    expected_reconciliation_token=corr["expected_reconciliation_token"],
                    expected_business_key=corr["expected_business_key"],
                    other_task_external_refs=corr["other_task_external_refs"],
                    other_task_reconciliation_tokens=corr["other_task_reconciliation_tokens"],
                )

            storage = self.as_execution_storage()
            lease = storage.acquire_lease(
                self, tenant_id=tenant_id, task_id=task_id, holder=f"inbox:{producer}",
                now=now, lease_until=now, allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN", "VERIFYING"),
            )
            if lease is None:
                return {"inbox_outcome": inbox_outcome, "applied": False, "classification": "LEASE_CONTENDED"}
            fence = lease["lease_fence_token"]
            att = storage.record_attempt(
                self, tenant_id=tenant_id, attempt_id=str(uuid.uuid4()), task_id=task_id,
                attempt_kind="VERIFY", fence_token=fence, request_hash=lease["request_hash"],
                started_at=now, request_ref=inbox_event_id,
            )
            if verification_reasons:
                untrusted = bool(set(verification_reasons) & _UNTRUSTED_OR_UNATTRIBUTED_REASONS)
                safe_ext_ref = None if untrusted else policy.validate_external_id(external_ref)
                if norm_outcome == "SUCCEEDED" and not untrusted and lease["status"] != "UNKNOWN":
                    new_status = "VERIFYING"
                elif lease["status"] in ("UNKNOWN", "WAITING", "VERIFYING"):
                    new_status = lease["status"]
                else:
                    new_status = "VERIFYING"
                obs_outcome = "UNKNOWN" if new_status == "UNKNOWN" else "PENDING"
                storage.append_observation(
                    self, tenant_id=tenant_id, attempt_id=att["id"], observed_at=now,
                    transport_result="RESPONSE_RECEIVED", outcome=obs_outcome,
                    external_ref=safe_ext_ref, evidence_ref=None,
                )
                updated_task = storage.update_task_status(
                    self, tenant_id=tenant_id, task_id=task_id, expected_revision=lease["revision"],
                    new_status=new_status, fence_token=fence, next_run_at=now,
                )
                storage.update_schedule_state(
                    self, tenant_id=tenant_id, task_id=task_id,
                    new_state="UNKNOWN" if new_status == "UNKNOWN" else "PENDING",
                )
                self._append_work_event_unlocked(
                    tenant_id, work_id, "execution.inbound_verification_required",
                    {
                        "task_id": task_id,
                        "inbox_event_id": inbox_event_id,
                        "source_sequence": source_sequence,
                        "outcome": norm_outcome,
                        "external_ref": safe_ext_ref,
                        "verification_reasons": list(verification_reasons),
                        "requires_reconcile": True,
                    },
                    now,
                )
                self._inbox[key]["processing_status"] = "PROCESSED"
                self._inbox[key]["processed_at"] = now
                storage.release_lease(self, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
                work = self._aggregate_work_unlocked(tenant_id, work_id, now)
                return {
                    "inbox_outcome": inbox_outcome,
                    "applied": False,
                    "classification": "NEEDS_VERIFICATION",
                    "verification_reasons": verification_reasons,
                    "task": updated_task,
                    "work": work,
                    "evidence": None,
                }

            ev_obj = None
            ev_id = None
            resolved_external_ref = external_ref
            if norm_outcome == "SUCCEEDED" and verified is not None:
                ev_id = str(uuid.uuid4())
                resolved_external_ref = verified.external_ref
                ev_obj = storage.create_completion_evidence(
                    self, tenant_id=tenant_id, evidence_id=ev_id, work_id=work_id, task_id=task_id,
                    evidence_type=verified.evidence_type or "CHANNEL_PUBLICATION_READBACK",
                    environment=verified.environment or "MOCK",
                    external_ref=verified.external_ref or "",
                    source_account=verified.source_account,
                    source_revision=verified.source_revision,
                    observed_at=now,
                    verifier_version="execution-inbound-v1",
                    payload_hash=raw_hash,
                    payload_ref=f"inbox:{inbox_event_id}",
                )
            storage.append_observation(
                self, tenant_id=tenant_id, attempt_id=att["id"], observed_at=now,
                transport_result="RESPONSE_RECEIVED",
                outcome="SUCCEEDED" if norm_outcome == "SUCCEEDED" else ("FAILED" if norm_outcome in ("FAILED", "CANCELLED") else norm_outcome),
                external_ref=resolved_external_ref, evidence_ref=ev_id,
            )
            new_status = {"SUCCEEDED": "DONE", "FAILED": "FAILED", "CANCELLED": "FAILED", "PENDING": "WAITING", "UNKNOWN": "UNKNOWN"}[norm_outcome]
            updated_task = storage.update_task_status(
                self, tenant_id=tenant_id, task_id=task_id, expected_revision=lease["revision"],
                new_status=new_status, fence_token=fence, next_run_at=None if new_status in policy.TERMINAL else now,
            )
            applied_payload = {
                "task_id": task_id,
                "source_sequence": source_sequence,
                "outcome": norm_outcome,
                "external_ref": resolved_external_ref,
                "waiting_on": waiting_on,
                "fail_reason": fail_reason,
            }
            recorded_sub_ref = policy.extract_submission_ref(
                observed_payload if isinstance(observed_payload, dict) else None,
                submission_ref=submission_ref,
            )
            if recorded_sub_ref is not None:
                applied_payload["submission_ref"] = recorded_sub_ref
            elif external_ref is not None and resolved_external_ref is not None and external_ref != resolved_external_ref:
                applied_payload["submission_ref"] = policy.validate_external_id(external_ref) or external_ref
            self._append_work_event_unlocked(
                tenant_id, work_id, "execution.inbound_event_applied", applied_payload, now,
            )
            self._inbox[key]["processing_status"] = "PROCESSED"
            self._inbox[key]["processed_at"] = now
            storage.release_lease(self, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
            work = self._aggregate_work_unlocked(tenant_id, work_id, now)
            return {"inbox_outcome": inbox_outcome, "applied": True, "classification": "APPLY", "task": updated_task, "work": work, "evidence": ev_obj}

    def check_overdue_deadlines(
        self, tenant_id: str, *, now: str, owner: dict[str, Any], escalation_due_at: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            created = []
            for (ten, tid), task in self._tasks.items():
                if ten != tenant_id or task["status"] not in ("WAITING", "UNKNOWN", "EXECUTING"):
                    continue
                if not task.get("deadline") or _parse_ts(task["deadline"]) > _parse_ts(now):
                    continue
                wid = task["work_id"]["id"]
                escs = self._escalations.setdefault((tenant_id, wid), [])
                if any(e.get("task_id") == tid and e["status"] == "OPEN" for e in escs):
                    continue
                esc = {
                    "id": str(uuid.uuid4()),
                    "task_id": tid,
                    "reason": f"{task['operation']} 已超過查核期限 {task['deadline']}，目前仍為 {task['status']}",
                    "owner": owner,
                    "due_at": escalation_due_at or now,
                    "status": "OPEN",
                }
                escs.append(esc)
                created.append(copy.deepcopy(esc))
            return created

    def _check_capability_unlocked(self, tenant_id: str, task: dict[str, Any], as_of: str) -> bool:
        snap = task.get("request_snapshot") or {}
        raw_acc = snap.get("account") or snap.get("account_id") or snap.get("source_account_id")
        if isinstance(raw_acc, dict):
            if raw_acc.get("tenant_id") is not None and raw_acc["tenant_id"] != tenant_id:
                return False
            acc_id = raw_acc.get("id")
        else:
            acc_id = raw_acc
        ver = snap.get("contract_version") or snap.get("service_or_policy_version") or task.get("postcondition_version")
        if not acc_id or not ver:
            return False
        rows = [
            r for r in self._capabilities.get((tenant_id, str(acc_id), task["operation"], str(ver)), [])
            if _parse_ts(r["checked_at"]) <= _parse_ts(as_of)
        ]
        if not rows:
            return False
        latest = max(rows, key=lambda r: _parse_ts(r["checked_at"]))
        return (
            latest["support"] == "SUPPORTED"
            and latest["authorization_state"] == "ACTIVE"
            and latest["merchant_consent"] == "GRANTED"
            and latest["operational_availability"] == "AVAILABLE"
            and bool(latest.get("evidence_ref"))
        )

    def _validate_dispatch_preconditions_unlocked(
        self,
        *,
        tenant_id: str,
        work: dict[str, Any],
        task: dict[str, Any],
        now: str,
        as_of: str | None = None,
        capability_checker=None,
        escalation_owner=None,
    ) -> dict[str, Any]:
        effective_as_of = as_of or now
        tid = task["id"]
        wid = work["id"]
        current_task = self._tasks.get((tenant_id, tid))
        if current_task is None:
            return {"action": "NONE", "outcome": "TASK_NOT_FOUND", "reasons": ("TASK_NOT_FOUND",), "task": task}
        if current_task["status"] in policy.TERMINAL:
            return {"action": "NONE", "outcome": f"ALREADY_{current_task['status']}", "reasons": (), "task": copy.deepcopy(current_task)}
        if current_task["status"] in policy.SENT_OPEN:
            return {"action": "RECONCILE", "outcome": "RECONCILE", "reasons": (), "task": copy.deepcopy(current_task)}
        if current_task.get("next_run_at") and _parse_ts(current_task["next_run_at"]) > _parse_ts(effective_as_of):
            return {"action": "NOT_DUE", "outcome": "NOT_DUE", "reasons": ("NOT_DUE",), "task": copy.deepcopy(current_task)}
        sched = self._schedules.get((tenant_id, tid))
        schedule_state = "SCHEDULED"
        source_ok = True
        if sched is not None:
            schedule_state = sched["state"]
            if schedule_state in ("DONE", "CANCELLED"):
                return {"action": "NONE", "outcome": f"SCHEDULE_{schedule_state}", "reasons": (), "task": copy.deepcopy(current_task)}
            if schedule_state != "SCHEDULED":
                return {"action": "RECONCILE", "outcome": "RECONCILE", "reasons": (), "task": copy.deepcopy(current_task)}
            if _parse_ts(sched["due_at"]) > _parse_ts(effective_as_of):
                return {"action": "NOT_DUE", "outcome": "NOT_DUE", "reasons": ("NOT_DUE",), "task": copy.deepcopy(current_task)}
            source_ok = sched.get("source_revision_current", True)
        case = self._cases.get((tenant_id, work["case_id"]["id"]))
        case_rev = case["owner_revision"] if case is not None else None
        owner_ok = case is None or case_rev == current_task["owner_revision"]
        auth_ref = (work.get("authority_context") or {}).get("execution_authorization_id")
        if not auth_ref or not isinstance(auth_ref, dict) or auth_ref.get("tenant_id") != tenant_id or not auth_ref.get("id"):
            auth_ok, hash_ok = False, False
        else:
            auth_ok, hash_ok = self._auth_blocked.get((tenant_id, wid), (True, True))
        cap_ok = bool(capability_checker(current_task, work)) if capability_checker is not None else self._check_capability_unlocked(tenant_id, current_task, effective_as_of)
        decision = policy.revalidate_schedule(
            task_status=current_task["status"],
            schedule_state=schedule_state,
            authorization_valid=auth_ok,
            approval_hash_matches=hash_ok,
            source_revision_current=source_ok,
            owner_revision_matches=owner_ok,
            capability_available=cap_ok,
        )
        if decision.action == "REASSESS":
            self._append_work_event_unlocked(
                tenant_id, wid, "execution.schedule_reassess_required",
                {"task_id": tid, "business_key": current_task["business_key"], "action": decision.action, "reasons": list(decision.reasons)},
                effective_as_of,
            )
            return {"action": "REASSESS", "outcome": "REASSESS_REQUIRED", "reasons": decision.reasons, "task": copy.deepcopy(current_task)}
        if decision.action == "BLOCK":
            reasons = set(decision.reasons)
            if "OWNER_REVISION_STALE" in reasons:
                outcome = "BLOCKED_OWNER_CHANGED"
                self._append_work_event_unlocked(
                    tenant_id, wid, "execution.blocked_owner_changed",
                    {"task_id": tid, "case_owner_revision": case_rev, "task_owner_revision": current_task["owner_revision"]},
                    effective_as_of,
                )
            elif reasons & {"AUTHORIZATION_INVALID", "APPROVAL_CONTENT_CHANGED"}:
                outcome = "BLOCKED_AUTHORIZATION"
            else:
                outcome = "BLOCKED_CAPABILITY"
            self._append_work_event_unlocked(
                tenant_id, wid, "execution.schedule_blocked",
                {"task_id": tid, "business_key": current_task["business_key"], "action": decision.action, "reasons": list(decision.reasons)},
                effective_as_of,
            )
            return {"action": "BLOCK", "outcome": outcome, "reasons": decision.reasons, "task": copy.deepcopy(current_task)}
        return {"action": decision.action, "outcome": decision.action, "reasons": decision.reasons, "owner_revision": case_rev, "task": copy.deepcopy(current_task)}

    def _evaluate_due_schedules_unlocked(
        self, *, tenant_id: str, as_of: str, capability_checker=None, escalation_owner=None
    ) -> list[dict[str, Any]]:
        decisions = []
        for (ten, tid), sched in sorted(self._schedules.items(), key=lambda kv: kv[1]["due_at"]):
            if ten != tenant_id or sched["state"] in ("DONE", "CANCELLED"):
                continue
            if _parse_ts(sched["due_at"]) > _parse_ts(as_of):
                continue
            task = self._tasks.get((tenant_id, tid))
            if task is None or task["status"] in policy.TERMINAL:
                continue
            wid = task["work_id"]["id"]
            work = self._works[tenant_id, wid]
            gate = self._validate_dispatch_preconditions_unlocked(
                tenant_id=tenant_id, work=work, task=task, now=as_of, as_of=as_of,
                capability_checker=capability_checker, escalation_owner=escalation_owner,
            )
            decisions.append({
                "task_id": tid,
                "work_id": wid,
                "business_key": task["business_key"],
                "action": gate["action"],
                "reasons": gate["reasons"],
            })
        return decisions
