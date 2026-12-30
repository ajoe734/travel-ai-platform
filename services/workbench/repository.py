"""PostgreSQL 耐久工作台儲存層。

取代原 ENG-06 的記憶體暫存：所有 Work、proposal draft、DecisionRequest、
ApprovalRecord、ExecutionAuthorization、AuthorizationUse、ExecutionTask、
ExecutionAttempt、ExecutionAttemptObservation、CompletionEvidence、Escalation
與 outbox/inbox 事件全部讀寫 PostgreSQL 正式表。

僅提供正式 PostgreSQL 儲存層（PostgresWorkbenchRepository、WorkbenchAuthority），不內建記憶體預設值，亦不提供動態屬性相容轉接或測試替身匯入。
"""
from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from services.authorization.canonical_json import payload_hash
from services.authorization.errors import unverified_approval_rejected
from services.execution import engine, policy
from services.execution.worker import PostgresExecutionStorage

from .errors import (
    AuthorizationStaleError,
    InvalidServiceRevisionFieldError,
    WorkNotFoundError,
    WorkPhaseMismatchError,
)


def can_stop(role, actor, principal, scheduled):
    """店長管理排程。一般員工僅能停止自己交代且無發布排程的工作。"""
    return role == "MANAGER" or (role == "OPERATOR" and principal == actor and not scheduled)


_CHANNEL_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def parse_managed_publication_item_id(item_id: str, *, channel: str, account: str) -> tuple[str, int]:
    """Parse single canonical managed improvement item_id:
    ``publish:<version_uuid>:<channel>:<account_uuid>:<access_revision>``.
    Rejects legacy 3-part format and any non-canonical UUID, channel mismatch,
    account mismatch, or non-positive/leading-zero revision.
    """
    if not isinstance(item_id, str) or not isinstance(channel, str) or not isinstance(account, str):
        raise ValueError("invalid types")
    parts = item_id.split(":")
    if len(parts) != 5:
        raise ValueError("expected 5 colon-separated parts")
    prefix, version, id_channel, id_account, access_rev_text = parts
    if prefix != "publish":
        raise ValueError("invalid prefix")
    if str(uuid.UUID(version)) != version:
        raise ValueError("non-canonical version uuid")
    if not _CHANNEL_TOKEN_RE.fullmatch(channel) or id_channel != channel:
        raise ValueError("invalid or mismatched channel")
    if str(uuid.UUID(account)) != account or id_account != account:
        raise ValueError("invalid or mismatched account")
    if not access_rev_text.isdigit() or access_rev_text.startswith("0"):
        raise ValueError("invalid access_revision")
    access_rev = int(access_rev_text)
    if access_rev < 1:
        raise ValueError("access_revision must be >= 1")
    return version, access_rev


def current_publication_target(conn, tenant, case, version, account, channel, environment, *, lock_rows: bool = True):
    """交辦、取回決策和確認共用同一據點、在用版本、渠道權限與案件主體查核。"""
    lock = " FOR SHARE OF c,p" if lock_rows else ""
    row = conn.execute(
        """SELECT v.service_id::text,v.version,p.revision,c.current_owner,c.owner_revision
           FROM service_version v
           JOIN source_account a ON a.tenant_id=v.tenant_id AND a.id=%s AND a.channel=%s
           JOIN channel_publication_access p ON (p.tenant_id,p.connector_account_id,p.channel)=
                                                (a.tenant_id,a.id::text,a.channel)
           JOIN case_record c ON c.tenant_id=v.tenant_id AND c.id=%s
           WHERE v.tenant_id=%s AND v.id=%s AND p.environment=%s AND p.publication_enabled
             AND c.status='OPEN' AND c.current_owner->>'actor_kind'='AI_AGENT'
             AND NOT EXISTS (SELECT FROM thread_case tc JOIN reply_lease l USING (tenant_id,thread_id)
                             WHERE tc.tenant_id=c.tenant_id AND tc.case_id=c.id)
             AND NOT EXISTS (SELECT FROM service_version newer WHERE newer.tenant_id=v.tenant_id
                             AND newer.service_id=v.service_id AND newer.version>v.version)""" + lock,
        (account, channel, case, tenant, version, environment),
    ).fetchone()
    if not row or not isinstance(row[3], dict) or not row[3].get("actor_id"):
        return None
    return dict(service=row[0], revision=row[1], access_revision=row[2], principal=row[3], owner_revision=row[4])


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).isoformat()
        return value.replace(tzinfo=timezone.utc).isoformat()
    return str(value)


def _ref(tenant_id: str, obj_id: str) -> dict[str, str]:
    return {"tenant_id": str(tenant_id), "id": str(obj_id)}


def _work_to_wire(
    row: dict[str, Any],
    *,
    tasks: list[dict[str, Any]] | None = None,
    evidence: list[dict[str, Any]] | None = None,
    escalations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    tenant_id = str(row["tenant_id"])
    work: dict[str, Any] = {
        "tenant_id": tenant_id,
        "id": str(row["id"]),
        "case_id": _ref(tenant_id, row["case_id"]),
        "work_type": row["work_type"],
        "objective": row["objective"],
        "completion_contract_version": row["completion_contract_version"],
        "completion_conditions": row["completion_conditions"],
        "principal": row["principal"],
        "status": row["status"],
        "revision": row["revision"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }
    if row.get("authority_context") is not None:
        work["authority_context"] = row["authority_context"]
    for opt in (
        "waiting_input",
        "waiting_decision",
        "waiting_external",
        "completion_record",
        "partial_summary",
        "failure",
        "cancellation",
    ):
        if row.get(opt) is not None:
            work[opt] = row[opt]
    if tasks:
        work["execution_task_refs"] = [_ref(tenant_id, t["id"]) for t in tasks]
    if evidence:
        work["completion_evidence"] = [_evidence_to_wire(e) for e in evidence]
    if escalations:
        work["escalations"] = [_escalation_to_wire(esc) for esc in escalations]
    return work


def _evidence_to_wire(row: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(row["tenant_id"])
    ev: dict[str, Any] = {
        "tenant_id": tenant_id,
        "id": str(row["id"]),
        "work_id": _ref(tenant_id, row["work_id"]),
        "evidence_type": row["evidence_type"],
        "environment": row["environment"],
        "external_ref": row["external_ref"],
        "observed_at": _iso(row["observed_at"]),
        "verifier_version": row["verifier_version"],
    }
    if row.get("task_id") is not None:
        ev["task_id"] = _ref(tenant_id, row["task_id"])
    for opt in ("source_account", "source_revision", "payload_ref", "payload_hash"):
        if row.get(opt) is not None:
            ev[opt] = row[opt]
    if row.get("verified_at") is not None:
        ev["verified_at"] = _iso(row["verified_at"])
    return ev


def _escalation_to_wire(row: dict[str, Any]) -> dict[str, Any]:
    esc: dict[str, Any] = {
        "reason": row["reason"],
        "owner": row["owner"],
        "due_at": _iso(row["due_at"]),
        "status": row["status"],
    }
    if row.get("resolution_ref") is not None:
        esc["resolution_ref"] = row["resolution_ref"]
    return esc


def _decision_to_wire(row: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(row["tenant_id"])
    decision: dict[str, Any] = {
        "tenant_id": tenant_id,
        "id": str(row["id"]),
        "work_id": _ref(tenant_id, row["work_id"]),
        "decision_type": row["decision_type"],
        "revision": row["revision"],
        "status": row["status"],
        "options": row["options"],
        "payload_hash": row["payload_hash"],
        "canonicalization_version": row["canonicalization_version"],
        "target_revision": row["target_revision"],
        "expires_at": _iso(row["expires_at"]),
        "requested_role": row["requested_role"],
        "created_at": _iso(row["created_at"]),
    }
    if row.get("context_refs"):
        decision["context_refs"] = row["context_refs"]
    if row.get("selected_option_id") is not None:
        decision["selected_option_id"] = row["selected_option_id"]
    if row.get("impact_summary") is not None:
        decision["impact_summary"] = row["impact_summary"]
    if row.get("display_payload") is not None:
        decision["display_payload"] = row["display_payload"]
    return decision


def _task_to_wire(row: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(row["tenant_id"])
    task: dict[str, Any] = {
        "tenant_id": tenant_id,
        "id": str(row["id"]),
        "work_id": _ref(tenant_id, row["work_id"]),
        "kind": row["kind"],
        "operation": row["operation"],
        "business_key": row["business_key"],
        "request_hash": row["request_hash"],
        "request_snapshot": row["request_snapshot"],
        "status": row["status"],
        "revision": row["revision"],
        "owner_revision": row["owner_revision"],
        "postcondition_version": row["postcondition_version"],
        "postcondition": row["postcondition"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }
    if row.get("parent_task_id") is not None:
        task["parent_task_id"] = _ref(tenant_id, row["parent_task_id"])
    if row.get("authorization_use_id") is not None:
        task["authorization_use_id"] = _ref(tenant_id, row["authorization_use_id"])
    if row.get("manifest_item_id") is not None:
        task["manifest_item_id"] = row["manifest_item_id"]
    if row.get("deadline") is not None:
        task["deadline"] = _iso(row["deadline"])
    if row.get("next_run_at") is not None:
        task["next_run_at"] = _iso(row["next_run_at"])
    if row.get("lease_holder") is not None and row.get("lease_fence_token") is not None and row.get("lease_until") is not None:
        task["lease"] = {
            "holder": row["lease_holder"],
            "fence_token": row["lease_fence_token"],
            "leased_until": _iso(row["lease_until"]),
        }
    return task


class WorkbenchAuthority:
    """從 PostgreSQL 讀取 Work、Case 與 DecisionRequest 的可信服務端 Authority。"""

    supports_readonly_current = True

    def __init__(self, conn, tenant_id: str, *, permits_cb: Callable[..., bool] | None = None) -> None:
        self._conn = conn
        self._tenant_id = str(tenant_id)
        self._permits_cb = permits_cb

    def permits(self, tenant: str, actor: dict[str, Any], action: str, verified_ref: str | None, resource_id: str | None) -> bool:
        if str(tenant) != self._tenant_id:
            return False
        if self._permits_cb is not None:
            return bool(self._permits_cb(tenant, actor, action, verified_ref, resource_id))
        kind = (actor or {}).get("actor_kind")
        if action in ("approve_decision", "reject_decision", "retain_approval", "revoke_approval"):
            if kind != "EMPLOYEE":
                return False
            # 若此租戶有據點成員限制，驗證該成員目前仍有效。
            org = self._conn.execute("SELECT organization_id FROM tenant WHERE id = %s", (tenant,)).fetchone()
            if org is not None and org[0] is not None and action != "retain_approval":
                return bool(actor.get("actor_id"))
            return True
        if action == "execute":
            row = self._conn.execute(
                "SELECT principal FROM work WHERE tenant_id = %s AND id = %s",
                (tenant, resource_id),
            ).fetchone()
            return row is not None and row[0] == actor
        return False

    def current(self, tenant: str, work_id: str, root_business_key: str, *, readonly: bool = False) -> dict[str, Any]:
        if str(tenant) != self._tenant_id:
            return {}
        work_row = self._conn.execute(
            "SELECT work_type, case_id::text, principal, revision, status FROM work WHERE tenant_id = %s AND id = %s",
            (tenant, work_id),
        ).fetchone()
        if work_row is None:
            return {}
        work_type, case_id, work_principal, work_revision, work_status = work_row
        if work_type == "IMPROVEMENT":
            # 派發必須核對已授權的根任務；未建立根任務前（核准/核發授權期間），重驗原待決或已核准決策。
            task = self._conn.execute(
                """SELECT t.request_snapshot,t.request_hash,w.case_id::text,
                          w.principal,w.revision,i.response_snapshot->>'decision_id',
                          EXISTS (
                            SELECT FROM execution_authorization e
                            WHERE e.tenant_id=w.tenant_id AND e.work_id=w.id
                              AND e.root_business_key=t.business_key
                              AND w.authority_context->'execution_authorization_id'->>'tenant_id'=w.tenant_id::text
                              AND e.id::text=w.authority_context->'execution_authorization_id'->>'id'
                              AND EXISTS (
                                SELECT FROM approval_record a
                                JOIN decision_request d
                                  ON d.tenant_id=a.tenant_id AND d.id=a.decision_id
                                 AND d.revision=a.reviewed_revision
                                WHERE a.tenant_id=e.tenant_id
                                  AND ((e.grant_refs @> jsonb_build_array(jsonb_build_object('tenant_id',e.tenant_id,'id',a.id))
                                        AND d.decision_type='AUTHORITY_GRANT')
                                    OR (e.approval_refs @> jsonb_build_array(jsonb_build_object('tenant_id',e.tenant_id,'id',a.id))
                                        AND d.decision_type='IMPROVEMENT_COMMERCIAL_DECISION'))
                                  AND approval_manager_retained(a.id))
                              AND NOT EXISTS (
                                SELECT FROM approval_record a
                                WHERE a.tenant_id=e.tenant_id
                                  AND (e.grant_refs @> jsonb_build_array(jsonb_build_object('tenant_id',e.tenant_id,'id',a.id))
                                    OR e.approval_refs @> jsonb_build_array(jsonb_build_object('tenant_id',e.tenant_id,'id',a.id)))
                                  AND NOT approval_manager_retained(a.id)))
                   FROM execution_task t JOIN work w ON (w.tenant_id,w.id)=(t.tenant_id,t.work_id)
                   LEFT JOIN idempotency_key_record i ON i.tenant_id=w.tenant_id AND i.actor_id=w.tenant_id
                     AND i.operation='improvement.launch_work' AND i.idempotency_key=t.business_key
                   WHERE t.tenant_id=%s AND t.work_id=%s AND t.business_key=%s
                     AND t.operation='publication.update' AND t.kind='GROUP' AND w.work_type='IMPROVEMENT'""",
                (tenant, work_id, root_business_key),
            ).fetchone()
            if task:
                payload, digest, case, principal, revision, decision, retained = task
                if not retained or not isinstance(payload, dict) or payload_hash(payload) != digest:
                    return {}
                try:
                    PostgresWorkbenchRepository._review_improvement(
                        self._conn, tenant, work_id, revision, decision, payload, case, principal,
                        lock_rows=not readonly,
                    )
                except (AuthorizationStaleError, PermissionError):
                    return {}
                return dict(payload)
            dec_row = self._conn.execute(
                """SELECT id::text, display_payload
                   FROM decision_request
                   WHERE tenant_id = %s AND work_id = %s
                     AND decision_type = 'IMPROVEMENT_COMMERCIAL_DECISION'
                     AND display_payload->>'root_business_key' = %s
                   ORDER BY revision DESC
                   LIMIT 1""",
                (tenant, work_id, root_business_key),
            ).fetchone()
            if dec_row is None or not isinstance(dec_row[1], dict):
                return {}
            decision_id, payload = dec_row
            expected_rev = work_revision + 1 if work_status == "WAITING_DECISION" else work_revision
            try:
                PostgresWorkbenchRepository._review_improvement(
                    self._conn, tenant, work_id, expected_rev, decision_id, payload, case_id, work_principal,
                    lock_rows=not readonly,
                )
            except (AuthorizationStaleError, PermissionError):
                return {}
            return dict(payload)
        row = self._conn.execute(
            """
            SELECT display_payload
            FROM decision_request
            WHERE tenant_id = %s AND work_id = %s
              AND display_payload->>'root_business_key' = %s
            ORDER BY revision DESC
            LIMIT 1
            """,
            (tenant, work_id, root_business_key),
        ).fetchone()
        if row is None or row[0] is None:
            return {}
        return dict(row[0])

    def confirmation(self, tenant: str, evidence_ref: str) -> dict[str, Any] | None:
        return None


class PostgresWorkbenchRepository:
    """工作台與耐久執行引擎共用的 PostgreSQL 儲存層。"""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        actor_id: str | None = None,
        permits_cb: Callable[..., bool] | None = None,
        authority_factory: Callable[[Any, str], Any] | None = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._actor_id = actor_id
        self._permits_cb = permits_cb
        self._authority_factory = authority_factory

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

    def build_authority(self, conn, tenant_id: str):
        if self._authority_factory is not None:
            return self._authority_factory(conn, tenant_id)
        return WorkbenchAuthority(conn, tenant_id, permits_cb=self._permits_cb)

    def build_auth_service(self, conn, tenant_id: str):
        from services.authorization.repository import PostgresAuthorizationRepository
        from services.authorization.service import AuthorizationService

        return AuthorizationService(
            PostgresAuthorizationRepository(
                conn,
                tenant_id=tenant_id,
                authority=self.build_authority(conn, tenant_id),
                nonce_actor_id=self._actor_id,
            )
        )

    def as_execution_storage(self) -> PostgresExecutionStorage:
        return PostgresExecutionStorage(
            self._connection_factory,
            actor_id=self._actor_id,
            authorization_factory=self.build_auth_service,
        )

    # -- Reads (all from PostgreSQL) ---------------------------------------

    def get_work_row(self, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        """只讀工作本身。逐筆追蹤授權前不可預載任務、證據或升級紀錄。"""
        from db.repository import work_repository

        with self.short_tx(tenant_id) as conn:
            row = work_repository.get_work(conn, tenant_id=tenant_id, work_id=work_id)
            return _work_to_wire(row) if row else None

    def list_escalations_for_work(self, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
        from db.repository import work_repository

        with self.short_tx(tenant_id) as conn:
            return [_escalation_to_wire(e) for e in work_repository.list_escalations_for_work(
                conn, tenant_id=tenant_id, work_id=work_id)]

    def get_work(self, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        from db.repository import execution_repository, work_repository

        with self.short_tx(tenant_id) as conn:
            row = work_repository.get_work(conn, tenant_id=tenant_id, work_id=work_id)
            if row is None:
                return None
            tasks = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
            evidence = work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=work_id)
            escalations = work_repository.list_escalations_for_work(conn, tenant_id=tenant_id, work_id=work_id)
            return _work_to_wire(row, tasks=tasks, evidence=evidence, escalations=escalations)

    def list_works(self, tenant_id: str) -> list[dict[str, Any]]:
        from db.repository import work_repository

        # 清單先讓工作台判斷逐筆讀權。任務、證據與升級紀錄由獲准後的詳情讀取。
        with self.short_tx(tenant_id) as conn:
            return [_work_to_wire(row) for row in work_repository.list_works(conn, tenant_id=tenant_id)]

    def _store_role(self, conn, tenant_id: str, actor: dict[str, Any]) -> str | None:
        if (not self._actor_id or actor.get("actor_kind") != "EMPLOYEE"
                or actor.get("actor_id") != self._actor_id):
            raise PermissionError
        # RLS 核對登入、據點、期限和撤權。未安裝組織擴充時沒有 store_role。
        row = conn.execute(
            """SELECT to_jsonb(m)->>'store_role' FROM store_membership m
               WHERE m.tenant_id=%s AND m.actor_id=%s ORDER BY m.granted_at DESC LIMIT 1""",
            (tenant_id, self._actor_id),
        ).fetchone()
        return row[0] if row else None

    def work_control_role(self, tenant_id: str, actor: dict[str, Any]) -> str | None:
        with self.short_tx(tenant_id) as conn:
            return self._store_role(conn, tenant_id, actor)

    def _require_proposal_writer(self, conn, tenant_id: str, actor: dict[str, Any]) -> None:
        if self._store_role(conn, tenant_id, actor) not in ("OPERATOR", "MANAGER"):
            raise PermissionError

    def list_proposal_cases(self, tenant_id: str, actor: dict[str, Any]) -> list[dict[str, str]]:
        with self.short_tx(tenant_id) as conn:
            self._require_proposal_writer(conn, tenant_id, actor)
            # 工作台沒有 Thread 擬稿時的 reply_binding，與 proposal_fence 的條件一致。
            rows = conn.execute(
                """SELECT c.id::text, COALESCE(NULLIF(btrim(c.next_step->>'summary'),''), c.case_type)
                   FROM case_record c WHERE c.tenant_id=%s AND c.status='OPEN'
                   AND NOT EXISTS (
                       SELECT FROM thread_case tc JOIN reply_lease l USING (tenant_id,thread_id)
                       WHERE tc.tenant_id=c.tenant_id AND tc.case_id=c.id)
                   ORDER BY c.updated_at DESC,c.id""",
                (tenant_id,),
            ).fetchall()
            return [dict(case_id=case_id, label=label) for case_id, label in rows]

    def get_case(self, tenant_id: str, case_id: str) -> dict[str, Any] | None:
        from db.repository import case_repository

        with self.short_tx(tenant_id) as conn:
            return case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id)

    def get_decision(self, tenant_id: str, decision_id: str) -> dict[str, Any] | None:
        from db.repository import approval_repository

        with self.short_tx(tenant_id) as conn:
            row = approval_repository.get_decision_request(conn, tenant_id=tenant_id, decision_id=decision_id)
            return _decision_to_wire(row) if row is not None else None

    def get_task(self, tenant_id: str, task_id: str) -> dict[str, Any] | None:
        from db.repository import execution_repository

        with self.short_tx(tenant_id) as conn:
            row = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
            return _task_to_wire(row) if row is not None else None

    def list_tasks_for_work(self, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
        from db.repository import execution_repository

        with self.short_tx(tenant_id) as conn:
            rows = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
            return [_task_to_wire(r) for r in rows]

    def list_attempts_for_work(self, tenant_id: str, work_id: str) -> dict[str, list[dict[str, Any]]]:
        from db.repository import execution_repository

        with self.short_tx(tenant_id) as conn:
            tasks = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
            by_task: dict[str, list[dict[str, Any]]] = {}
            for task in tasks:
                tid = str(task["id"])
                attempts = execution_repository.list_attempts_for_task(conn, tenant_id=tenant_id, task_id=tid)
                for att in attempts:
                    att["started_at"] = _iso(att["started_at"])
                    att["created_at"] = _iso(att["created_at"])
                    obs = execution_repository.list_observations_for_attempt(
                        conn, tenant_id=tenant_id, attempt_id=str(att["id"])
                    )
                    for o in obs:
                        o["observed_at"] = _iso(o["observed_at"])
                        o["created_at"] = _iso(o["created_at"])
                    att["observations"] = obs
                by_task[tid] = attempts
            return by_task

    def list_evidence_for_work(self, tenant_id: str, work_id: str) -> list[dict[str, Any]]:
        from db.repository import work_repository

        with self.short_tx(tenant_id) as conn:
            return [_evidence_to_wire(e) for e in work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=work_id)]

    def list_work_events(self, tenant_id: str, work_id: str, *, event_type: str | None = None) -> list[dict[str, Any]]:
        from db.repository import work_repository

        with self.short_tx(tenant_id) as conn:
            return work_repository.list_work_events(conn, tenant_id=tenant_id, work_id=work_id, event_type=event_type)

    def get_draft(self, tenant_id: str, work_id: str) -> dict[str, Any] | None:
        from db.repository import work_repository

        with self.short_tx(tenant_id) as conn:
            events = work_repository.list_work_events(
                conn, tenant_id=tenant_id, work_id=work_id, event_type="work.proposal_draft_updated"
            )
            if not events:
                return None
            return dict(events[-1]["payload"]["draft"])

    def get_task_context(self, tenant_id: str, task_id: str) -> dict[str, Any] | None:
        from db.repository import execution_repository, work_repository
        from services.execution import engine

        with self.short_tx(tenant_id) as conn:
            task = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
            if task is None:
                return None
            work_id = str(task["work_id"])
            recon = engine.get_task_reconciliation_context(
                conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id
            )
            ctx: dict[str, Any] = {}
            for key in ("reconciliation_token", "external_reference", "waiting_on"):
                if recon.get(key) is not None:
                    ctx[key] = recon[key]
            events = work_repository.list_work_events(conn, tenant_id=tenant_id, work_id=work_id)
            for ev in events:
                if ev.get("event_type") not in ("execution.failed", "execution.inbound_event_applied"):
                    continue
                p = ev.get("payload") or {}
                if str(p.get("task_id") or "") == str(task_id) and p.get("fail_reason") is not None:
                    ctx["fail_reason"] = p["fail_reason"]
            return ctx

    # -- Writes (transactional) --------------------------------------------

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
        reply_binding: dict | None = None,
    ) -> dict[str, Any]:
        from db.repository import approval_repository, case_repository, outbox_inbox_repository, work_repository

        with self.short_tx(tenant_id) as conn:
            # 與核准路徑同序鎖定授權及 Thread，取得案件鎖後才重驗目前的角色與期限。
            approval_repository.lock_authority(conn, tenant_id)
            work_repository.proposal_fence(conn, tenant_id, case_id, reply_binding)
            case = case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id, for_update=True)
            if not case or case["status"] != "OPEN":
                raise PermissionError
            self._require_proposal_writer(conn, tenant_id, principal)
            if not conn.execute("SELECT %s::timestamptz > clock_timestamp()", (waiting_input["due_at"],)).fetchone()[0]:
                raise InvalidServiceRevisionFieldError("補件期限須晚於目前時間")
            row = work_repository.create_work(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                case_id=case_id,
                work_type=work_type,
                objective=objective,
                completion_contract_version=completion_contract_version,
                completion_conditions=completion_conditions,
                principal=principal,
                status="WAITING_INPUT",
                waiting_input=waiting_input,
            )
            work_repository.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="work.accepted",
                schema_version="1.0",
                payload={"case_id": case_id, "work_type": work_type, "reply_binding": reply_binding},
                occurred_at=now,
                resource_revision=row["revision"],
            )
            work_repository.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="work.proposal_draft_updated",
                schema_version="1.0",
                payload={"draft": dict(draft)},
                occurred_at=now,
                resource_revision=row["revision"],
            )
            outbox_inbox_repository.append_next_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_id=str(uuid.uuid4()),
                aggregate_type="WORK",
                aggregate_id=work_id,
                event_type="work.accepted",
                schema_version="1.0",
                payload={"work_id": work_id, "case_id": case_id, "status": "WAITING_INPUT"},
                occurred_at=now,
                resource_revision=row["revision"],
            )
            return _work_to_wire(row)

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
        from db.repository import work_repository

        with self.short_tx(tenant_id) as conn:
            work_repository.check_work_fence(conn, tenant_id, work_id)
            row = work_repository.update_work_status(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                expected_revision=expected_revision,
                new_status="WAITING_INPUT",
                waiting_input=waiting_input,
            )
            work_repository.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="work.proposal_draft_updated",
                schema_version="1.0",
                payload={"draft": dict(draft)},
                occurred_at=now,
                resource_revision=row["revision"],
            )
            return _work_to_wire(row)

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
        from db.repository import approval_repository, outbox_inbox_repository, work_repository

        with self.short_tx(tenant_id) as conn:
            approval_repository.lock_authority(conn, tenant_id)
            if actor is not None:
                self._require_proposal_writer(conn, tenant_id, actor)
            work_repository.check_work_fence(conn, tenant_id, work_id)
            nonce_id: str | None = None
            if issue_auth_nonce:
                auth_svc = self.build_auth_service(conn, tenant_id)
                created_decision, nonce_id = auth_svc.create_decision(
                    tenant_id=tenant_id,
                    work_id=decision["work_id"],
                    decision_type=decision["decision_type"],
                    options=decision["options"],
                    display_payload=decision["display_payload"],
                    target_revision=decision["target_revision"],
                    expires_at=decision["expires_at"],
                    requested_role=decision["requested_role"],
                    created_at=now,
                    id=decision["id"],
                )
            else:
                approval_repository.create_decision_request(
                    conn,
                    tenant_id=tenant_id,
                    decision_id=decision["id"],
                    revision=decision["revision"],
                    work_id=work_id,
                    decision_type=decision["decision_type"],
                    options=decision["options"],
                    payload_hash=decision["payload_hash"],
                    target_revision=decision["target_revision"],
                    expires_at=decision["expires_at"],
                    requested_role=decision["requested_role"],
                    display_payload=decision["display_payload"],
                )
                row = approval_repository.get_decision_request(
                    conn, tenant_id=tenant_id, decision_id=decision["id"], revision=decision["revision"]
                )
                if row is None:
                    raise AuthorizationStaleError("無法讀回剛建立的決定")
                created_decision = _decision_to_wire(row)

            work_row = work_repository.update_work_status(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                expected_revision=expected_work_revision,
                new_status="WAITING_DECISION",
                waiting_decision={"decision_ref": _ref(tenant_id, decision["id"])},
            )
            work_repository.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="work.waiting",
                schema_version="1.0",
                payload={"reason": "WAITING_DECISION", "decision_id": decision["id"]},
                occurred_at=now,
                resource_revision=work_row["revision"],
            )
            outbox_inbox_repository.append_next_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_id=str(uuid.uuid4()),
                aggregate_type="WORK",
                aggregate_id=work_id,
                event_type="work.waiting",
                schema_version="1.0",
                payload={"work_id": work_id, "decision_id": decision["id"], "status": "WAITING_DECISION"},
                occurred_at=now,
                resource_revision=work_row["revision"],
            )
            return _work_to_wire(work_row), created_decision, nonce_id

    def _review_digest(self, conn, tenant_id, work_id, work_revision, decision_id, revision, actor):
        """持有授權鎖後，再查核當前成員、工作和最新決定，不能延長原決定的期限。"""
        from db.repository import work_repository

        role = self._store_role(conn, tenant_id, actor)
        if role not in ("OPERATOR", "MANAGER"):
            raise PermissionError
        work_repository.check_work_fence(conn, tenant_id, work_id)
        row = conn.execute(
            """SELECT w.revision, w.waiting_decision, d.revision, d.status, d.payload_hash,
                      d.expires_at > clock_timestamp(), w.work_type, d.display_payload,
                      w.case_id::text, w.principal
               FROM work w JOIN decision_request d ON d.tenant_id=w.tenant_id AND d.work_id=w.id
               WHERE w.tenant_id=%s AND w.id=%s AND w.status='WAITING_DECISION'
                 AND (w.work_type, d.decision_type) IN (
                   ('SERVICE_REVISION', 'SERVICE_REVISION_APPROVAL'),
                   ('IMPROVEMENT', 'IMPROVEMENT_COMMERCIAL_DECISION'))
                 AND d.id=%s
               ORDER BY d.revision DESC LIMIT 1 FOR UPDATE OF w,d""",
            (tenant_id, work_id, decision_id),
        ).fetchone()
        if (not row or row[0] != work_revision or (row[1] or {}).get("decision_ref") != _ref(tenant_id, decision_id)
                or row[2] != revision or row[3] != "PENDING" or not row[5]):
            raise AuthorizationStaleError("工作或決定已變更或過期")
        if row[6] == "IMPROVEMENT":
            if role != "MANAGER":
                raise PermissionError
            self._review_improvement(conn, tenant_id, work_id, work_revision + 1, decision_id, row[7], row[8], row[9])
        return row[4]

    @staticmethod
    def _review_improvement(conn, tenant, work, revision, decision, payload, case, principal, *, lock_rows: bool = True):
        from db.repository import conversation_repository

        if not isinstance(payload, dict):
            raise AuthorizationStaleError("原改善工作已變更")
        root_key = payload.get("root_business_key")
        items = payload.get("manifest_items")
        if not isinstance(root_key, str) or not root_key or not isinstance(items, list) or not items:
            raise AuthorizationStaleError("原改善工作已變更")
        lock = " FOR SHARE OF p" if lock_rows else ""
        # 只接受由受管發布批次建立、相同提案版本且未改寫的工作。原決定另須通過核准服務。
        launched = conn.execute(
            """SELECT p.content_diff,p.cost_impact,p.shared_resource_impact
               FROM idempotency_key_record i JOIN change_proposal p ON p.tenant_id=i.tenant_id
                   AND i.resource_ref->>'proposal_id'=p.id::text AND i.resource_ref->>'work_id'=p.work_id::text
               WHERE i.tenant_id=%s AND i.actor_id=i.tenant_id AND i.operation='improvement.launch_work'
                 AND i.idempotency_key=%s AND i.response_snapshot->>'decision_id' IS NOT DISTINCT FROM %s::text
                 AND p.case_id=%s AND p.work_id=%s AND p.revision=1 AND p.status='DISCUSSING'
                 AND i.response_snapshot->>'publication_batch' = 'true'""" + lock,
            (tenant, root_key, decision, case, work),
        ).fetchone()
        if (not launched or launched != (payload.get("content_diff"), payload.get("cost_impact"), payload.get("shared_resource_impact"))
                or revision != payload.get("work_revision")):
            raise AuthorizationStaleError("原改善工作已變更")
        active_store, environment = conversation_repository.scope(conn)
        if active_store != tenant:
            raise PermissionError
        seen_items: list[str] = []
        seen_targets: set[tuple[str, str]] = set()
        for item in items:
            if not isinstance(item, dict):
                raise AuthorizationStaleError("無有效的發布版本與帳號")
            try:
                item_id = item["item_id"]
                channel = item["channel"]
                account = item["account"]
                version, access_revision = parse_managed_publication_item_id(
                    item_id, channel=channel, account=account
                )
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise AuthorizationStaleError("無有效的發布版本與帳號") from exc
            if (channel, account) in seen_targets:
                raise AuthorizationStaleError("發布分項順序或識別重複")
            seen_targets.add((channel, account))
            source = current_publication_target(
                conn, tenant, case, version, account, channel, environment, lock_rows=lock_rows
            )
            if (not source or source["principal"] != principal
                    or source["owner_revision"] != payload.get("owner_revision")
                    or source["access_revision"] != access_revision
                    or not _ref(tenant, source["service"]) == payload.get("target_id") == item.get("resource_ref")
                    or not source["revision"] == payload.get("target_revision") == item.get("resource_revision")):
                raise AuthorizationStaleError("發布範圍或渠道權限已變更")
            seen_items.append(item_id)
        if seen_items != sorted(set(seen_items)):
            raise AuthorizationStaleError("發布分項順序或識別重複")

    def reissue_decision_nonce(self, tenant_id, work, decision, actor):
        from db.repository import approval_repository

        with self.short_tx(tenant_id) as conn:
            approval_repository.lock_authority(conn, tenant_id)
            digest = self._review_digest(
                conn, tenant_id, work["id"], work["revision"], decision["id"], decision["revision"], actor
            )
            if digest != decision["payload_hash"]:
                raise AuthorizationStaleError("決定內容已變更")
            repo = self.build_auth_service(conn, tenant_id).repository
            return repo.issue_nonce(tenant_id, decision["id"], decision["revision"], digest)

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
        from db.repository import approval_repository, outbox_inbox_repository, work_repository

        with self.short_tx(tenant_id) as conn:
            if rejected_by is not None:
                approval_repository.lock_authority(conn, tenant_id)
                digest = self._review_digest(
                    conn, tenant_id, work_id, expected_work_revision, decision_id, reviewed_revision, rejected_by
                )
                auth_svc = self.build_auth_service(conn, tenant_id)
                record = auth_svc.repository.consume_nonce(nonce_id) if nonce_id else None
                if (not record or record["tenant_id"] != tenant_id or record["decision_id"] != decision_id
                        or record["revision"] != reviewed_revision or record["payload_hash"] != digest):
                    raise unverified_approval_rejected("無法核對這次服務改版決定的確認")
                auth_svc.reject_decision(
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    expected_revision=reviewed_revision,
                    selected_option_id=selected_option_id,
                    rejected_by=rejected_by,
                    reason=reason,
                    idempotency_key=idempotency_key or f"reject:{decision_id}:{reviewed_revision}",
                )
            else:
                work_type_row = conn.execute(
                    "SELECT work_type FROM work WHERE tenant_id = %s AND id = %s",
                    (tenant_id, work_id),
                ).fetchone()
                if work_type_row is None or work_type_row[0] != "SERVICE_REVISION":
                    raise unverified_approval_rejected("受管改善決定須經受信任確認流程與 nonce 核對")
                approval_repository.reject_decision(
                    conn,
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    reviewed_revision=reviewed_revision,
                    selected_option_id=selected_option_id,
                )
            work_row = work_repository.update_work_status(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                expected_revision=expected_work_revision,
                new_status="CANCELLED",
                cancellation={"reason": reason},
            )
            work_repository.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="work.cancelled",
                schema_version="1.0",
                payload={"decision_id": decision_id, "reason": reason},
                occurred_at=now,
                resource_revision=work_row["revision"],
            )
            outbox_inbox_repository.append_next_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_id=str(uuid.uuid4()),
                aggregate_type="WORK",
                aggregate_id=work_id,
                event_type="work.cancelled",
                schema_version="1.0",
                payload={"work_id": work_id, "decision_id": decision_id},
                occurred_at=now,
                resource_revision=work_row["revision"],
            )
            return _work_to_wire(work_row)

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
        from db.repository import execution_repository, outbox_inbox_repository, work_repository

        with self.short_tx(tenant_id) as conn:
            from db.repository import approval_repository
            approval_repository.lock_authority(conn, tenant_id)
            display_payload = decision["display_payload"]
            use_fv1_auth = nonce_id is not None and approved_by is not None
            auth_context = None
            if use_fv1_auth:
                digest = self._review_digest(
                    conn, tenant_id, work_id, expected_work_revision, decision["id"], decision["revision"], approved_by
                )
                if digest != decision["payload_hash"]:
                    raise AuthorizationStaleError("決定內容已變更")
                auth_id = authorization_id or str(uuid.uuid4())
                auth_context = {"execution_authorization_id": _ref(tenant_id, auth_id)}
                auth_svc = self.build_auth_service(conn, tenant_id)
                approval = auth_svc.approve_decision(
                    tenant_id=tenant_id,
                    decision_id=decision["id"],
                    expected_revision=decision["revision"],
                    selected_option_id=selected_option_id,
                    nonce_id=nonce_id,
                    approved_by=approved_by,
                    verified_actor_ref=verified_actor_ref or "workbench:verified-actor",
                    scope_manifest=list(display_payload["manifest_items"]),
                    approved_at=now,
                    idempotency_key=idempotency_key or f"approve:{decision['id']}:{decision['revision']}",
                    policy_version=display_payload["service_or_policy_version"],
                    expires_at=display_payload["expires_at"],
                )
            else:
                # 兼容既有六參數呼叫，直接轉移 SERVICE_REVISION 的 decision_request 為 APPROVED。
                work_type_row = conn.execute(
                    "SELECT work_type FROM work WHERE tenant_id = %s AND id = %s",
                    (tenant_id, work_id),
                ).fetchone()
                if (work_type_row is None or work_type_row[0] != "SERVICE_REVISION"
                        or decision.get("decision_type") != "SERVICE_REVISION_APPROVAL"):
                    raise unverified_approval_rejected("受管改善決定須經受信任確認流程與 nonce 核對")
                work_repository.check_work_fence(conn, tenant_id, work_id)
                conn.execute(
                    """
                    UPDATE decision_request
                    SET status = 'APPROVED', selected_option_id = %s
                    WHERE tenant_id = %s AND id = %s AND revision = %s AND status = 'PENDING'
                    """,
                    (selected_option_id, tenant_id, decision["id"], decision["revision"]),
                )

            work_row = work_repository.update_work_status(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                expected_revision=expected_work_revision,
                new_status="RUNNING",
                authority_context=auth_context,
            )

            if use_fv1_auth:
                auth_svc.issue_execution_authorization(
                    tenant_id=tenant_id,
                    work_id=_ref(tenant_id, work_id),
                    root_business_key=display_payload["root_business_key"],
                    capabilities=[display_payload["operation"]],
                    manifest=list(display_payload["manifest_items"]),
                    approval_refs=[_ref(tenant_id, approval["id"])],
                    policy_versions=[display_payload["service_or_policy_version"]],
                    issued_at=now,
                    now=now,
                    expiry=display_payload["expires_at"],
                    id=auth_id,
                )

            created_tasks = []
            gt = execution_repository.create_execution_task(
                conn,
                tenant_id=tenant_id,
                task_id=group_task["id"],
                work_id=work_id,
                kind="GROUP",
                operation=group_task["operation"],
                business_key=group_task["business_key"],
                request_hash=group_task["request_hash"],
                request_snapshot=group_task["request_snapshot"],
                postcondition_version=group_task["postcondition_version"],
                postcondition=group_task["postcondition"],
                owner_revision=group_task["owner_revision"],
                status=group_task["status"],
            )
            created_tasks.append(gt)

            for child in child_tasks:
                ct = execution_repository.create_execution_task(
                    conn,
                    tenant_id=tenant_id,
                    task_id=child["id"],
                    work_id=work_id,
                    kind="ACTION",
                    parent_task_id=group_task["id"],
                    operation=child["operation"],
                    business_key=child["business_key"],
                    request_hash=child["request_hash"],
                    request_snapshot=child["request_snapshot"],
                    postcondition_version=child["postcondition_version"],
                    postcondition=child["postcondition"],
                    owner_revision=child["owner_revision"],
                    status=child["status"],
                    deadline=child.get("deadline"),
                    next_run_at=child.get("next_run_at"),
                )
                created_tasks.append(ct)

            if use_fv1_auth:
                auth_svc.consume_authorization_use(
                    tenant_id=tenant_id,
                    authorization_id=auth_id,
                    root_task_id=_ref(tenant_id, group_task["id"]),
                    root_business_key=display_payload["root_business_key"],
                    request_hash=group_task["request_hash"],
                    used_at=now,
                    now=now,
                )

            work_repository.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="execution.tasks_created",
                schema_version="1.0",
                payload={"group_task_id": group_task["id"], "child_task_ids": [c["id"] for c in child_tasks]},
                occurred_at=now,
                resource_revision=work_row["revision"],
            )
            outbox_inbox_repository.append_next_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_id=str(uuid.uuid4()),
                aggregate_type="WORK",
                aggregate_id=work_id,
                event_type="execution.tasks_created",
                schema_version="1.0",
                payload={"work_id": work_id, "group_task_id": group_task["id"]},
                occurred_at=now,
                resource_revision=work_row["revision"],
            )
            return _work_to_wire(work_row, tasks=created_tasks)

    # -- Work / Execution control operations (delegate to engine.py) -------

    def stop_work(self, tenant_id: str, work_id: str, *, reason: str, now: str, actor=None) -> dict[str, Any]:
        from db.repository import approval_repository, execution_repository, work_repository

        if actor is None:
            actor = dict(actor_kind="EMPLOYEE", actor_id=self._actor_id)
        with self.short_tx(tenant_id) as conn:
            approval_repository.lock_authority(conn, tenant_id)
            # 與排程控制序列化。等候工作鎖後重讀任務、最新角色和停止事件。
            if not conn.execute(
                "SELECT 1 FROM work WHERE tenant_id=%s AND id=%s FOR UPDATE",
                (tenant_id, work_id),
            ).fetchone():
                raise WorkNotFoundError("找不到工作")
            work = work_repository.get_work(conn, tenant_id=tenant_id, work_id=work_id)
            if work is None:
                raise WorkNotFoundError("找不到工作")
            tasks = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
            scheduled = any("publication_id" in task["request_snapshot"] for task in tasks)
            if not can_stop(self._store_role(conn, tenant_id, actor), actor, work["principal"], scheduled):
                raise PermissionError
            prior = work_repository.list_work_events(
                conn, tenant_id=tenant_id, work_id=work_id, event_type="work.stop_requested"
            )
            if prior:
                pending = policy.plan_stop(engine.tasks_as_dicts(tasks)).reconcile
                return dict(cancelled=prior[-1]["payload"]["cancelled"], reconcile=list(pending),
                            work=_work_to_wire(work))
            if work["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                raise WorkPhaseMismatchError("已結束的工作無法停止")
            res = engine.stop_work(conn, tenant_id=tenant_id, work_id=work_id, reason=reason, now=now)
            work_row = res["work"]
            if work_row["status"] == "RUNNING" and not any(t["kind"] == "ACTION" for t in tasks):
                obligations = work_repository.list_outstanding_obligations(conn, tenant_id=tenant_id, work_id=work_id)
                if not obligations["notifications"] and not obligations["supply_items"]:
                    work_row = work_repository.update_work_status(
                        conn,
                        tenant_id=tenant_id,
                        work_id=work_id,
                        expected_revision=work_row["revision"],
                        new_status="CANCELLED",
                        cancellation={"reason": "未送出的子項已停止"},
                    )
            return {
                "cancelled": res["cancelled"],
                "reconcile": res["reconcile"],
                "work": _work_to_wire(work_row),
            }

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
        with self.short_tx(tenant_id) as conn:
            res = engine.take_over_work(
                conn,
                tenant_id=tenant_id,
                case_id=case_id,
                work_id=work_id,
                new_owner=new_owner,
                reason=reason,
                now=now,
                at_takeover_snapshot=at_takeover_snapshot,
                expected_thread=expected_thread,
                expected_attempt=expected_attempt,
                expected_epoch=expected_epoch,
            )
            if res.get("work") is not None:
                res["work"] = _work_to_wire(res["work"])
            return res

    def assert_ai_reply_allowed(self, tenant_id: str, *, case_id: str, request_owner_revision: int) -> bool:
        with self.short_tx(tenant_id) as conn:
            return engine.assert_ai_reply_allowed(
                conn, tenant_id=tenant_id, case_id=case_id, request_owner_revision=request_owner_revision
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
        return engine.return_work_to_ai(
            self._connection_factory,
            tenant_id=tenant_id,
            case_id=case_id,
            work_id=work_id,
            ai_owner=ai_owner,
            source_reader=source_reader,
            ai_proposal=ai_proposal,
            now=now,
            actor_id=self._actor_id,
            expected_thread=expected_thread,
            expected_attempt=expected_attempt,
            expected_epoch=expected_epoch,
        )

    def process_inbound_event(self, **kwargs) -> dict[str, Any]:
        tenant_id = kwargs["tenant_id"]
        with self.short_tx(tenant_id) as conn:
            res = engine.process_inbound_event(conn, **kwargs)
            if res.get("work") is not None:
                res["work"] = _work_to_wire(res["work"])
            if res.get("task") is not None:
                res["task"] = _task_to_wire(res["task"])
            return res

    def check_overdue_deadlines(
        self, tenant_id: str, *, now: str, owner: dict[str, Any], escalation_due_at: str | None = None
    ) -> list[dict[str, Any]]:
        with self.short_tx(tenant_id) as conn:
            return engine.check_overdue_deadlines(
                conn, tenant_id=tenant_id, now=now, owner=owner, escalation_due_at=escalation_due_at
            )

    def list_outbox_events(self, tenant_id: str, *, aggregate_id: str | None = None) -> list[dict[str, Any]]:
        from db.repository import outbox_inbox_repository

        with self.short_tx(tenant_id) as conn:
            return outbox_inbox_repository.list_outbox_events(
                conn, tenant_id=tenant_id, aggregate_id=aggregate_id
            )
