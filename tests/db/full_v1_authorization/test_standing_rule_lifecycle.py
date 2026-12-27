"""PostgreSQL 16 (app_role + RLS + triggers + multi-connection) lifecycle tests for standing rules."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Barrier
import time
from uuid import uuid4

import psycopg
import pytest

from db.repository import db, execution_repository
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.policy import target_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.schema_validation import ContractShapeError
from services.authorization.service import AuthorizationService


def uid() -> str:
    return str(uuid4())


class Sources:
    def __init__(self, employee: dict) -> None:
        self.employee = employee
        self.active = True
        self.readers = {employee["actor_id"]}
        self.controllers = {employee["actor_id"]}
        self.retained = {employee["actor_id"]}
        self.evidence = None
        self.evidences: dict[str, dict] = {}
        self._evidence_seq = 0
        self.payload = None
        self.current_payloads: dict[tuple[str, str], dict] = {}

    def permits(self, tenant, actor, action, verified_ref, resource_id):
        if action == "execute":
            return actor["actor_kind"] == "AI_AGENT"
        if actor.get("actor_kind") not in ("EMPLOYEE", "SYSTEM"):
            return False
        actor_id = actor.get("actor_id")
        if action == "retain_approval":
            return self.active and actor_id in self.retained
        if action in ("list_standing_rules", "get_standing_rule", "preview_standing_rule_impact"):
            return self.active and actor_id in self.readers
        if action in ("pause_standing_rule", "resume_standing_rule", "revoke_approval"):
            return self.active and actor_id in self.controllers
        return self.active and actor == self.employee

    def current(self, tenant, work_id, root):
        return deepcopy(self.current_payloads.get((work_id, root), self.payload))

    def confirmation(self, tenant, evidence_ref):
        ev = self.evidences.get(evidence_ref)
        if ev is not None:
            return deepcopy(ev)
        if self.evidence is not None and evidence_ref == self.evidence.get("evidence_ref"):
            return deepcopy(self.evidence)
        return None


@pytest.fixture
def pg_env(conn, tenant_a, case_factory, work_factory):
    t = tenant_a
    case = case_factory(t)
    work = work_factory(t, case)
    now = datetime.now(timezone.utc)
    expiry = (now + timedelta(hours=1)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": uid()}
    src = Sources(employee)
    target = ref(t, uid())
    item = {
        "item_id": "return",
        "operation": "refund.create",
        "purpose": "REFUND",
        "channel": "psp",
        "account": "original",
        "resource_ref": target,
        "resource_revision": 1,
        "expires_at": expiry,
        "amount": {"amount_minor_units": "90", "currency": "TWD", "currency_scale_ref": "v1"},
    }
    p = src.payload = {
        "schema_version": "1.0",
        "canonicalization_version": "travel-canonical-json-v1",
        "tenant_id": t,
        "purpose": "REFUND",
        "target_type": "ORDER",
        "target_id": target,
        "target_revision": 1,
        "work_id": ref(t, work),
        "work_revision": 1,
        "owner_revision": 0,
        "root_business_key": f"refund:{uid()}",
        "operation": "refund.create",
        "service_or_policy_version": "returns-v1",
        "expires_at": expiry,
        "data_purpose": "original payment",
        "manifest_items": [item],
        "customer_impact": "原路退款",
        "required_consent_refs": [],
        "approval_option_id": "approve",
        "subject": {"actor_kind": "CUSTOMER", "actor_id": uid()},
    }
    src.evidence = {
        "tenant_id": t,
        "case_id": ref(t, case),
        "subject": p["subject"],
        "target_type": "ORDER",
        "target_id": target["id"],
        "target_revision": 1,
        "target_hash": target_hash(p),
        "purpose": "REFUND",
        "confirmation_nonce_id": uid(),
        "evidence_ref": "trusted:1",
        "issued_at": now.isoformat(),
        "expires_at": expiry,
        "method": "VOICE_CONFIRMATION",
        "response": "EXPLICIT_ACCEPT",
        "readback_hash": target_hash(p),
        "utterance_ref": "protected:1",
    }
    src.evidences["trusted:1"] = deepcopy(src.evidence)
    src._evidence_seq = 1
    src.tenant = t
    src.case_id = case
    src.now = now
    src.svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=t, authority=src))
    src.issue = {
        "tenant_id": t,
        "work_id": p["work_id"],
        "root_business_key": p["root_business_key"],
        "capabilities": [p["operation"]],
        "manifest": [item],
        "now": now.isoformat(),
        "issued_at": now.isoformat(),
    }
    return src


def _record_consent(src: Sources, *, evidence_ref: str = "trusted:1") -> None:
    t = src.tenant
    c = src.svc.record_customer_consent(tenant_id=t, evidence_ref=evidence_ref)
    src.issue["consent_refs"] = src.payload["required_consent_refs"] = [ref(t, c["id"])]


def _approve_rule(
    src: Sources,
    *,
    policy_version: str = "returns-v1",
    max_uses: int = 3,
    expires_at: str | None = None,
    resource_scope: str = "TENANT_TARGET_TYPE",
    amount_minor: str = "100",
) -> dict:
    p = deepcopy(src.payload)
    t = src.tenant
    exp = expires_at or p["expires_at"]
    p.update(
        max_uses=max_uses,
        principal_kind="AI_AGENT",
        resource_scope=resource_scope,
        required_consent_refs=[],
        service_or_policy_version=policy_version,
        expires_at=exp,
        root_business_key=f"policy:{uid()}",
    )
    p["manifest_items"][0]["expires_at"] = exp
    p["manifest_items"][0]["amount"]["amount_minor_units"] = amount_minor
    d, nonce = src.svc.create_decision(
        tenant_id=t,
        work_id=p["work_id"],
        decision_type="AUTHORITY_GRANT",
        options=[{"option_id": "approve", "description": "批准持續規則"}],
        display_payload=p,
        target_revision=1,
        expires_at=exp,
        requested_role="EMPLOYEE",
        created_at=src.issue["now"],
    )
    return src.svc.approve_decision(
        tenant_id=t,
        decision_id=d["id"],
        expected_revision=1,
        selected_option_id="approve",
        nonce_id=nonce,
        approved_by=src.employee,
        verified_actor_ref="identity:1",
        scope_manifest=p["manifest_items"],
        approved_at=src.issue["now"],
        idempotency_key=uid(),
        policy_version=policy_version,
        expires_at=exp,
    )


def _issue_for_new_work(
    src: Sources,
    work_factory,
    *,
    policy_version: str = "returns-v1",
    expiry: str | None = None,
):
    t = src.tenant
    work = ref(t, work_factory(t, src.case_id))
    root = f"refund:{uid()}"
    src.payload.update(
        work_id=work,
        root_business_key=root,
        service_or_policy_version=policy_version,
    )
    src._evidence_seq += 1
    evidence_ref = f"trusted:{src._evidence_seq}"
    ev = deepcopy(src.evidence)
    ev.update(
        evidence_ref=evidence_ref,
        target_hash=target_hash(src.payload),
        readback_hash=target_hash(src.payload),
        confirmation_nonce_id=uid(),
    )
    src.evidences[evidence_ref] = ev
    src.issue.update(work_id=work, root_business_key=root)
    _record_consent(src, evidence_ref=evidence_ref)
    src.current_payloads[(work["id"], root)] = deepcopy(src.payload)
    issue_args = dict(src.issue)
    if expiry is not None:
        issue_args["expiry"] = expiry
    auth = src.svc.try_issue_policy_covered_authorization(**issue_args)
    return auth, work, root


def _table_counts(conn, tenant_id: str) -> dict[str, int]:
    tables = (
        "decision_request",
        "approval_record",
        "approval_revocation",
        "execution_authorization",
        "authorization_use",
        "idempotency_key_record",
    )
    with db.tenant_transaction(conn, tenant_id):
        return {
            tbl: conn.execute(f"SELECT count(*) FROM {tbl} WHERE tenant_id = %s", (tenant_id,)).fetchone()[0]
            for tbl in tables
        }


def test_standing_rule_query_permissions_and_cross_tenant_store_switch(conn, tenant_b, pg_env, work_factory):
    src = pg_env
    t = src.tenant
    rule_active = _approve_rule(src, policy_version="v-active", max_uses=3)
    rule_paused = _approve_rule(src, policy_version="v-paused", max_uses=2)
    rule_revoked = _approve_rule(src, policy_version="v-revoked", max_uses=2)
    auth, work, root = _issue_for_new_work(src, work_factory, policy_version="v-active")
    assert auth is not None

    src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule_paused["id"], paused_by=src.employee,
        reason="暫停核對", expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    src.svc.revoke_approval(
        tenant_id=t, approval_id=rule_revoked["id"], revoked_by=src.employee,
        reason="永久撤回", effective_at=src.issue["now"], created_at=src.issue["now"],
    )

    rules = src.svc.list_standing_rules(tenant_id=t, actor=src.employee, verified_actor_ref="identity:1")
    statuses = {r["approval_id"]: r["status"] for r in rules}
    assert statuses[rule_active["id"]] == "ACTIVE"
    assert statuses[rule_paused["id"]] == "PAUSED"
    assert statuses[rule_revoked["id"]] == "REVOKED"

    detail = src.svc.get_standing_rule(
        tenant_id=t, approval_id=rule_active["id"], actor=src.employee, verified_actor_ref="identity:1"
    )
    assert detail["max_uses"] == 3
    assert detail["used_count"] == 1
    assert detail["remaining_uses"] == 2
    assert detail["policy_version"] == "v-active"
    assert detail["approved_by"] == src.employee
    assert detail["referenced_cases"][0]["case_id"] == src.case_id
    assert detail["referenced_cases"][0]["work_id"] == work["id"]
    assert detail["referenced_cases"][0]["authorization_id"] == auth["id"]
    assert detail["referenced_cases"][0]["root_business_key"] == root

    # Unauthorized actor denied on every read and control command
    stranger = {"actor_kind": "EMPLOYEE", "actor_id": uid()}
    for fn, kwargs in (
        (src.svc.list_standing_rules, dict(tenant_id=t, actor=stranger)),
        (src.svc.get_standing_rule, dict(tenant_id=t, approval_id=rule_active["id"], actor=stranger)),
        (src.svc.preview_standing_rule_impact, dict(tenant_id=t, action="PAUSE", approval_id=rule_active["id"], actor=stranger)),
        (src.svc.pause_standing_rule, dict(tenant_id=t, approval_id=rule_active["id"], paused_by=stranger, reason="x", expected_sequence=0, idempotency_key=uid())),
        (src.svc.resume_standing_rule, dict(tenant_id=t, approval_id=rule_paused["id"], resumed_by=stranger, reason="x", expected_sequence=1, expected_policy_version="v-paused", idempotency_key=uid())),
    ):
        with pytest.raises(AuthorizationError) as exc:
            fn(**kwargs)
        assert exc.value.code == "ACTOR_ROLE_MISMATCH"

    # Cross-tenant / store-switch rejected via repository tenant boundary AND RLS
    with pytest.raises(AuthorizationError) as exc:
        src.svc.get_standing_rule(tenant_id=tenant_b, approval_id=rule_active["id"], actor=src.employee)
    assert exc.value.code == "CROSS_TENANT_REFERENCE_REJECTED"

    other_svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant_b, authority=Sources(src.employee)))
    assert other_svc.list_standing_rules(tenant_id=tenant_b, actor=src.employee) == []
    with pytest.raises(AuthorizationError) as exc:
        other_svc.get_standing_rule(tenant_id=tenant_b, approval_id=rule_active["id"], actor=src.employee)
    assert exc.value.code == "CROSS_TENANT_REFERENCE_REJECTED"


def test_preview_conflict_resolution_and_zero_writes(conn, pg_env, work_factory):
    src = pg_env
    t = src.tenant
    rule_1 = _approve_rule(src, policy_version="returns-v1")
    auth_undispatched, _w1, _r1 = _issue_for_new_work(src, work_factory)
    auth_dispatched, w2, r2 = _issue_for_new_work(src, work_factory)
    assert auth_undispatched is not None and auth_dispatched is not None

    with db.tenant_transaction(conn, t):
        task = execution_repository.create_execution_task(
            conn, tenant_id=t, task_id=uid(), work_id=w2["id"], kind="ACTION",
            operation=src.payload["operation"], business_key=r2,
            request_hash=payload_hash(src.payload), request_snapshot=src.payload,
            postcondition_version="v1", postcondition={},
        )
    src.svc.consume_authorization_use(
        tenant_id=t, authorization_id=auth_dispatched["id"], root_task_id=ref(t, task["id"]),
        root_business_key=r2, request_hash=payload_hash(src.payload),
        used_at=src.issue["now"], now=src.issue["now"],
    )
    src.svc.mark_dispatched(tenant_id=t, authorization_id=auth_dispatched["id"], now=src.issue["now"])

    # Add second conflicting rule (same operation + policy_version)
    rule_2 = _approve_rule(src, policy_version="returns-v1")
    blocked_auth, _w3, _r3 = _issue_for_new_work(src, work_factory)
    assert blocked_auth is None

    before_counts = _table_counts(conn, t)
    candidate = deepcopy(src.payload)
    candidate.update(max_uses=2, principal_kind="AI_AGENT", resource_scope="TENANT_TARGET_TYPE", required_consent_refs=[])
    p_create = src.svc.preview_standing_rule_impact(
        tenant_id=t, action="CREATE", candidate_payload=candidate, actor=src.employee, verified_actor_ref="identity:1"
    )
    assert p_create["persisted"] is False
    assert p_create["auto_coverage"]["after_status"] == "BLOCKED_BY_AMBIGUITY"

    p_pause = src.svc.preview_standing_rule_impact(
        tenant_id=t, action="PAUSE", approval_id=rule_1["id"], actor=src.employee, verified_actor_ref="identity:1"
    )
    assert p_pause["persisted"] is False
    assert p_pause["auto_coverage"]["before_status"] == "BLOCKED_BY_AMBIGUITY"
    assert p_pause["auto_coverage"]["after_status"] == "SINGLE_EFFECTIVE_RULE"
    assert p_pause["auto_coverage"]["after_effective_rule_id"] == rule_2["id"]
    assert [a["authorization_id"] for a in p_pause["not_yet_dispatched_authorizations"]] == [auth_undispatched["id"]]
    assert [a["authorization_id"] for a in p_pause["dispatched_authorizations"]] == [auth_dispatched["id"]]

    p_revoke = src.svc.preview_standing_rule_impact(
        tenant_id=t, action="REVOKE", approval_id=rule_1["id"], actor=src.employee, verified_actor_ref="identity:1"
    )
    assert p_revoke["persisted"] is False
    assert p_revoke["auto_coverage"]["after_effective_rule_id"] == rule_2["id"]

    # Zero writes across all authorization tables
    assert _table_counts(conn, t) == before_counts

    # Pausing rule_1 actually unblocks rule_2
    pause_res = src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule_1["id"], paused_by=src.employee,
        reason="暫停衝突規則", expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    assert {a["authorization_id"]: a["outcome"] for a in pause_res["affected_authorizations"]} == {
        auth_undispatched["id"]: "NOT_YET_DISPATCHED_BLOCKED",
        auth_dispatched["id"]: "DISPATCHED_PROCEEDS_TO_RECONCILIATION",
    }
    resumed_flow_auth, _w4, _r4 = _issue_for_new_work(src, work_factory)
    assert resumed_flow_auth is not None
    assert resumed_flow_auth["grant_refs"] == [ref(t, rule_2["id"])]

    p_resume = src.svc.preview_standing_rule_impact(
        tenant_id=t, action="RESUME", approval_id=rule_1["id"],
        expected_policy_version="returns-v1", actor=src.employee, verified_actor_ref="identity:1",
    )
    assert p_resume["persisted"] is False
    assert p_resume["auto_coverage"]["after_status"] == "BLOCKED_BY_AMBIGUITY"
    assert [a["outcome"] for a in p_resume["dispatched_authorizations"]] == [
        "DISPATCHED_PROCEEDS_TO_RECONCILIATION"
    ]


def test_pause_resume_lifecycle_idempotency_policy_version_and_expiry(conn, pg_env):
    src = pg_env
    t = src.tenant
    rule = _approve_rule(src, policy_version="returns-v1", max_uses=2)

    with db.tenant_transaction(conn, t):
        approval_before = conn.execute(
            """SELECT approved_by, approved_payload, policy_version, expires_at, payload_hash, scope_manifest
               FROM approval_record WHERE tenant_id = %s AND id = %s""",
            (t, rule["id"]),
        ).fetchone()

    pause_key = uid()
    paused = src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
        reason="風控暫停", expected_sequence=0, idempotency_key=pause_key, verified_actor_ref="identity:1",
    )
    assert paused["status"] == "PAUSED"
    assert paused["control"]["sequence"] == 1

    replayed = src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
        reason="風控暫停", expected_sequence=0, idempotency_key=pause_key, verified_actor_ref="identity:1",
    )
    assert replayed["resent"] is True
    assert replayed["control"] == paused["control"]

    with pytest.raises(AuthorizationError) as exc:
        src.svc.pause_standing_rule(
            tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
            reason="改寫原因", expected_sequence=0, idempotency_key=pause_key, verified_actor_ref="identity:1",
        )
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"

    # Stale sequence rejected
    with pytest.raises(AuthorizationError) as exc:
        src.svc.resume_standing_rule(
            tenant_id=t, approval_id=rule["id"], resumed_by=src.employee,
            reason="舊序號", expected_sequence=0, expected_policy_version="returns-v1",
            idempotency_key=uid(), verified_actor_ref="identity:1",
        )
    assert exc.value.code == "VERSION_CONFLICT"

    # Wrong policy version rejected
    with pytest.raises(AuthorizationError) as exc:
        src.svc.resume_standing_rule(
            tenant_id=t, approval_id=rule["id"], resumed_by=src.employee,
            reason="錯版本", expected_sequence=1, expected_policy_version="returns-v2",
            idempotency_key=uid(), verified_actor_ref="identity:1",
        )
    assert exc.value.code == "AUTHORIZATION_STALE"

    # Revoked original approver authority blocks resume
    src.retained.remove(src.employee["actor_id"])
    with pytest.raises(AuthorizationError) as exc:
        src.svc.resume_standing_rule(
            tenant_id=t, approval_id=rule["id"], resumed_by=src.employee,
            reason="原批准人失權", expected_sequence=1, expected_policy_version="returns-v1",
            idempotency_key=uid(), verified_actor_ref="identity:1",
        )
    assert exc.value.code == "ACTOR_ROLE_MISMATCH"
    src.retained.add(src.employee["actor_id"])

    resumed = src.svc.resume_standing_rule(
        tenant_id=t, approval_id=rule["id"], resumed_by=src.employee,
        reason="正常恢復", expected_sequence=1, expected_policy_version="returns-v1",
        idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    assert resumed["status"] == "ACTIVE"
    assert resumed["control"]["sequence"] == 2

    # approval_record row is completely unchanged
    with db.tenant_transaction(conn, t):
        approval_after = conn.execute(
            """SELECT approved_by, approved_payload, policy_version, expires_at, payload_hash, scope_manifest
               FROM approval_record WHERE tenant_id = %s AND id = %s""",
            (t, rule["id"]),
        ).fetchone()
    assert approval_after == approval_before

    # Control records in idempotency_key_record are immutable (no UPDATE/DELETE for app_role)
    with pytest.raises(psycopg.Error):
        with db.tenant_transaction(conn, t):
            conn.execute(
                """UPDATE idempotency_key_record SET idempotency_key = '999'
                   WHERE tenant_id = %s AND actor_id = %s AND operation = 'authorization.standing_rule_control'""",
                (t, rule["id"]),
            )

    # Revoked rule cannot resume
    src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
        reason="再暫停", expected_sequence=2, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    src.svc.revoke_approval(
        tenant_id=t, approval_id=rule["id"], revoked_by=src.employee,
        reason="撤回", effective_at=src.issue["now"], created_at=src.issue["now"],
    )
    with pytest.raises(AuthorizationError) as exc:
        src.svc.resume_standing_rule(
            tenant_id=t, approval_id=rule["id"], resumed_by=src.employee,
            reason="撤回後恢復", expected_sequence=3, expected_policy_version="returns-v1",
            idempotency_key=uid(), verified_actor_ref="identity:1",
        )
    assert exc.value.code == "AUTHORIZATION_REVOKED"

    # Real short-TTL expiry via DB clock_timestamp() blocks resume
    short_exp = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
    expiring_rule = _approve_rule(src, policy_version="returns-exp", expires_at=short_exp)
    src.svc.pause_standing_rule(
        tenant_id=t, approval_id=expiring_rule["id"], paused_by=src.employee,
        reason="到期前暫停", expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    deadline = datetime.fromisoformat(short_exp)
    while datetime.now(timezone.utc) <= deadline:
        time.sleep(0.1)
    time.sleep(0.15)
    with pytest.raises(AuthorizationError) as exc:
        src.svc.resume_standing_rule(
            tenant_id=t, approval_id=expiring_rule["id"], resumed_by=src.employee,
            reason="到期後恢復", expected_sequence=1, expected_policy_version="returns-exp",
            idempotency_key=uid(), verified_actor_ref="identity:1",
        )
    assert exc.value.code == "AUTHORIZATION_STALE"
    assert src.svc.get_standing_rule(
        tenant_id=t, approval_id=expiring_rule["id"], actor=src.employee, verified_actor_ref="identity:1"
    )["status"] == "EXPIRED"


def test_pause_vs_dispatch_concurrency_and_reconciliation(conn, app_database_url, pg_env, work_factory):
    src = pg_env
    t = src.tenant
    rule = _approve_rule(src, policy_version="returns-v1", max_uses=3)
    auth, work, root = _issue_for_new_work(src, work_factory)
    assert auth is not None
    with db.tenant_transaction(conn, t):
        task = execution_repository.create_execution_task(
            conn, tenant_id=t, task_id=uid(), work_id=work["id"], kind="ACTION",
            operation=src.payload["operation"], business_key=root,
            request_hash=payload_hash(src.payload), request_snapshot=src.payload,
            postcondition_version="v1", postcondition={},
        )
    src.svc.consume_authorization_use(
        tenant_id=t, authorization_id=auth["id"], root_task_id=ref(t, task["id"]),
        root_business_key=root, request_hash=payload_hash(src.payload),
        used_at=src.issue["now"], now=src.issue["now"],
    )

    barrier = Barrier(2)

    def run_pause():
        with db.connect(app_database_url) as worker_conn:
            svc = AuthorizationService(PostgresAuthorizationRepository(worker_conn, tenant_id=t, authority=src))
            barrier.wait(timeout=10)
            return svc.pause_standing_rule(
                tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
                reason="並發暫停", expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
            )

    def run_dispatch():
        with db.connect(app_database_url) as worker_conn:
            svc = AuthorizationService(PostgresAuthorizationRepository(worker_conn, tenant_id=t, authority=src))
            barrier.wait(timeout=10)
            try:
                svc.mark_dispatched(tenant_id=t, authorization_id=auth["id"], now=src.issue["now"])
                return "DISPATCHED"
            except AuthorizationError as exc:
                return exc.code

    with ThreadPoolExecutor(2) as pool:
        f_pause = pool.submit(run_pause)
        f_dispatch = pool.submit(run_dispatch)
        pause_result = f_pause.result()
        dispatch_result = f_dispatch.result()

    outcome = pause_result["affected_authorizations"][0]["outcome"]
    with db.connect(app_database_url) as fresh_conn:
        repo = PostgresAuthorizationRepository(fresh_conn, tenant_id=t, authority=src)
        with db.tenant_transaction(fresh_conn, t):
            dispatched_flag = repo.is_dispatched(t, auth["id"])
        if dispatch_result == "DISPATCHED":
            assert outcome == "DISPATCHED_PROCEEDS_TO_RECONCILIATION"
            assert dispatched_flag is True
        else:
            assert dispatch_result == "AUTHORIZATION_REVOKED"
            assert outcome == "NOT_YET_DISPATCHED_BLOCKED"
            assert dispatched_flag is False

        fresh_svc = AuthorizationService(repo)
        with pytest.raises(AuthorizationError) as exc:
            fresh_svc.precheck_before_dispatch(tenant_id=t, authorization_id=auth["id"], now=src.issue["now"])
        assert exc.value.code == "AUTHORIZATION_REVOKED"

        detail = fresh_svc.get_standing_rule(
            tenant_id=t, approval_id=rule["id"], actor=src.employee, verified_actor_ref="identity:1"
        )
        assert detail["referenced_cases"][0]["root_business_key"] == root
        assert detail["referenced_cases"][0]["dispatched"] is dispatched_flag


def test_concurrent_resume_only_applies_once(app_database_url, pg_env):
    src = pg_env
    t = src.tenant
    rule = _approve_rule(src, policy_version="returns-v1", max_uses=2)
    src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
        reason="先暫停", expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
    )

    barrier = Barrier(2)

    def run_resume(key: str):
        with db.connect(app_database_url) as worker_conn:
            svc = AuthorizationService(PostgresAuthorizationRepository(worker_conn, tenant_id=t, authority=src))
            barrier.wait(timeout=10)
            try:
                res = svc.resume_standing_rule(
                    tenant_id=t, approval_id=rule["id"], resumed_by=src.employee,
                    reason="並發恢復", expected_sequence=1, expected_policy_version="returns-v1",
                    idempotency_key=key, verified_actor_ref="identity:1",
                )
                return ("OK", res["control"]["sequence"], res["resent"])
            except AuthorizationError as exc:
                return ("ERR", exc.code, None)

    # Different idempotency keys: exactly one succeeds, one gets VERSION_CONFLICT
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run_resume, [uid(), uid()]))
    assert sorted(r[:2] for r in results) == [("ERR", "VERSION_CONFLICT"), ("OK", 2)]

    # Pause again, then race same idempotency key: exactly one write + one replay
    src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
        reason="再暫停", expected_sequence=2, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    same_key = uid()
    same_barrier = Barrier(2)

    def run_resume_same(_):
        with db.connect(app_database_url) as worker_conn:
            svc = AuthorizationService(PostgresAuthorizationRepository(worker_conn, tenant_id=t, authority=src))
            same_barrier.wait(timeout=10)
            return svc.resume_standing_rule(
                tenant_id=t, approval_id=rule["id"], resumed_by=src.employee,
                reason="同鍵並發恢復", expected_sequence=3, expected_policy_version="returns-v1",
                idempotency_key=same_key, verified_actor_ref="identity:1",
            )

    with ThreadPoolExecutor(2) as pool:
        same_results = list(pool.map(run_resume_same, range(2)))
    assert sorted(r["resent"] for r in same_results) == [False, True]
    assert same_results[0]["control"] == same_results[1]["control"]

    detail = src.svc.get_standing_rule(
        tenant_id=t, approval_id=rule["id"], actor=src.employee, verified_actor_ref="identity:1"
    )
    assert [c["sequence"] for c in detail["control_history"]] == [1, 2, 3, 4]


def test_transaction_rollback_and_reconnect_readback(conn, app_database_url, pg_env, work_factory):
    src = pg_env
    t = src.tenant
    rule = _approve_rule(src, policy_version="returns-v1", max_uses=3)
    auth, _w, root = _issue_for_new_work(src, work_factory)
    assert auth is not None

    retry_key = uid()
    with pytest.raises(RuntimeError, match="outer rollback"):
        with db.tenant_transaction(conn, t):
            src.svc.pause_standing_rule(
                tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
                reason="應回滾", expected_sequence=0, idempotency_key=retry_key, verified_actor_ref="identity:1",
            )
            raise RuntimeError("outer rollback")

    with db.connect(app_database_url) as fresh_conn:
        fresh_repo = PostgresAuthorizationRepository(fresh_conn, tenant_id=t, authority=src)
        fresh_svc = AuthorizationService(fresh_repo)
        after_rb = fresh_svc.get_standing_rule(
            tenant_id=t, approval_id=rule["id"], actor=src.employee, verified_actor_ref="identity:1"
        )
        assert after_rb["status"] == "ACTIVE"
        assert after_rb["control_sequence"] == 0
        assert after_rb["control_history"] == []

        # Retry with the exact same idempotency key succeeds cleanly
        paused = fresh_svc.pause_standing_rule(
            tenant_id=t, approval_id=rule["id"], paused_by=src.employee,
            reason="回滾後重試", expected_sequence=0, idempotency_key=retry_key, verified_actor_ref="identity:1",
        )
        assert paused["status"] == "PAUSED"
        assert paused["resent"] is False

    # Third independent connection reads back full durable state
    with db.connect(app_database_url) as reconnect_conn:
        reconnect_svc = AuthorizationService(
            PostgresAuthorizationRepository(reconnect_conn, tenant_id=t, authority=src)
        )
        readback = reconnect_svc.get_standing_rule(
            tenant_id=t, approval_id=rule["id"], actor=src.employee, verified_actor_ref="identity:1"
        )
        assert readback["status"] == "PAUSED"
        assert readback["control_sequence"] == 1
        assert readback["remaining_uses"] == 2
        assert readback["control_history"][0]["reason"] == "回滾後重試"
        assert readback["referenced_cases"][0]["root_business_key"] == root


def test_exhausted_rule_peer_unblock_conflict_dispatch_block_and_scheduled_revocation(conn, pg_env, work_factory):
    src = pg_env
    t = src.tenant
    rule_1 = _approve_rule(src, policy_version="returns-v1", max_uses=1)
    auth_x, wx, rx = _issue_for_new_work(src, work_factory)
    assert auth_x is not None
    payload_x = deepcopy(src.current_payloads[(wx["id"], rx)])

    with db.tenant_transaction(conn, t):
        task_x = execution_repository.create_execution_task(
            conn, tenant_id=t, task_id=uid(), work_id=wx["id"], kind="ACTION",
            operation=payload_x["operation"], business_key=rx,
            request_hash=payload_hash(payload_x), request_snapshot=payload_x,
            postcondition_version="v1", postcondition={},
        )
    # Without AuthorizationUse, mark_dispatched is rejected
    with pytest.raises(AuthorizationError) as exc:
        src.svc.mark_dispatched(tenant_id=t, authorization_id=auth_x["id"], now=src.issue["now"])
    assert exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"

    src.svc.consume_authorization_use(
        tenant_id=t, authorization_id=auth_x["id"], root_task_id=ref(t, task_x["id"]),
        root_business_key=rx, request_hash=payload_hash(payload_x),
        used_at=src.issue["now"], now=src.issue["now"],
    )

    # Conflicting rule_2 blocks precheck and mark_dispatched for auth_x
    rule_2 = _approve_rule(src, policy_version="returns-v1", max_uses=3)
    with pytest.raises(AuthorizationError) as exc:
        src.svc.precheck_before_dispatch(tenant_id=t, authorization_id=auth_x["id"], now=src.issue["now"])
    assert exc.value.code == "POLICY_APPROVAL_REQUIRED"
    with pytest.raises(AuthorizationError) as exc:
        src.svc.mark_dispatched(tenant_id=t, authorization_id=auth_x["id"], now=src.issue["now"])
    assert exc.value.code == "POLICY_APPROVAL_REQUIRED"

    # CREATE preview rejects validate_display violations with AUTHORIZATION_SCOPE_MISMATCH
    for mut in (
        lambda p: p["manifest_items"][0].__setitem__("expires_at", (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()),
        lambda p: p["manifest_items"][0].__setitem__("operation", "booking.create"),
        lambda p: p.pop("approval_option_id"),
        lambda p: p.pop("root_business_key"),
    ):
        cand = deepcopy(payload_x)
        cand.update(max_uses=2, principal_kind="AI_AGENT", resource_scope="TENANT_TARGET_TYPE", required_consent_refs=[])
        mut(cand)
        with pytest.raises(AuthorizationError) as exc:
            src.svc.preview_standing_rule_impact(
                tenant_id=t, action="CREATE", candidate_payload=cand,
                actor=src.employee, verified_actor_ref="identity:1",
            )
        assert exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"

    # CREATE preview rejects invalid DecisionRequest shape (matching create_decision)
    for mut in (
        lambda p: p.__setitem__("work_id", "work-1"),
        lambda p: p.__setitem__("target_revision", None),
    ):
        cand = deepcopy(payload_x)
        cand.update(max_uses=2, principal_kind="AI_AGENT", resource_scope="TENANT_TARGET_TYPE", required_consent_refs=[])
        mut(cand)
        with pytest.raises(ContractShapeError):
            src.svc.preview_standing_rule_impact(
                tenant_id=t, action="CREATE", candidate_payload=cand,
                actor=src.employee, verified_actor_ref="identity:1",
            )

    # Preview PAUSE and REVOKE rule_2: rule_1 is exhausted, auth_x is unblocked
    for action in ("PAUSE", "REVOKE"):
        prev = src.svc.preview_standing_rule_impact(
            tenant_id=t, action=action, approval_id=rule_2["id"],
            actor=src.employee, verified_actor_ref="identity:1",
        )
        assert prev["auto_coverage"]["after_status"] == "SINGLE_RULE_EXHAUSTED"
        assert prev["auto_coverage"]["after_effective_rule_id"] is None
        assert prev["auto_coverage"]["after_can_issue_new_actions"] is False
        assert prev["auto_coverage"]["after_existing_authorizations_can_continue"] is True
        assert [
            (a["authorization_id"], a["outcome"]) for a in prev["not_yet_dispatched_authorizations"]
        ] == [(auth_x["id"], "NOT_YET_DISPATCHED_UNBLOCKED")]

    # Pause rule_2: new work cannot issue, existing auth_x dispatches cleanly
    src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule_2["id"], paused_by=src.employee,
        reason="只留已用罄規則1", expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    new_auth, _wn, _rn = _issue_for_new_work(src, work_factory)
    assert new_auth is None
    src.svc.precheck_before_dispatch(tenant_id=t, authorization_id=auth_x["id"], now=src.issue["now"])
    src.svc.mark_dispatched(tenant_id=t, authorization_id=auth_x["id"], now=src.issue["now"])

    # Future revocation is surfaced in scheduled_revocation and blocks REVOKE preview
    future_at = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    rev = src.svc.revoke_approval(
        tenant_id=t, approval_id=rule_2["id"], revoked_by=src.employee,
        reason="排程撤回", effective_at=future_at, created_at=src.issue["now"],
    )
    detail = src.svc.get_standing_rule(
        tenant_id=t, approval_id=rule_2["id"], actor=src.employee, verified_actor_ref="identity:1"
    )
    assert detail["status"] == "PAUSED"
    assert detail["revocation"] is None
    assert detail["scheduled_revocation"]["id"] == rev["revocation"]["id"]

    p_sched = src.svc.preview_standing_rule_impact(
        tenant_id=t, action="REVOKE", approval_id=rule_2["id"],
        actor=src.employee, verified_actor_ref="identity:1",
    )
    assert p_sched["can_apply"] is False
    assert "REVOCATION_ALREADY_SCHEDULED" in p_sched["blockers"]
    assert p_sched["scheduled_revocation"]["id"] == rev["revocation"]["id"]


def test_preview_expired_undispatched_authorization_matches_dispatch_stale(conn, pg_env, work_factory):
    src = pg_env
    t = src.tenant
    rule_1 = _approve_rule(src, policy_version="returns-v1", max_uses=3)
    short_exp = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
    auth_exp, w_exp, r_exp = _issue_for_new_work(src, work_factory, expiry=short_exp)
    assert auth_exp is not None
    payload_exp = deepcopy(src.current_payloads[(w_exp["id"], r_exp)])
    with db.tenant_transaction(conn, t):
        task_exp = execution_repository.create_execution_task(
            conn, tenant_id=t, task_id=uid(), work_id=w_exp["id"], kind="ACTION",
            operation=payload_exp["operation"], business_key=r_exp,
            request_hash=payload_hash(payload_exp), request_snapshot=payload_exp,
            postcondition_version="v1", postcondition={},
        )
    src.svc.consume_authorization_use(
        tenant_id=t, authorization_id=auth_exp["id"], root_task_id=ref(t, task_exp["id"]),
        root_business_key=r_exp, request_hash=payload_hash(payload_exp),
        used_at=src.issue["now"], now=src.issue["now"],
    )
    rule_2 = _approve_rule(src, policy_version="returns-v1", max_uses=3)

    deadline = datetime.fromisoformat(short_exp)
    while datetime.now(timezone.utc) <= deadline:
        time.sleep(0.1)
    time.sleep(0.15)

    for action in ("PAUSE", "REVOKE"):
        prev = src.svc.preview_standing_rule_impact(
            tenant_id=t, action=action, approval_id=rule_2["id"],
            actor=src.employee, verified_actor_ref="identity:1",
        )
        assert [
            (a["authorization_id"], a["outcome"]) for a in prev["not_yet_dispatched_authorizations"]
        ] == [(auth_exp["id"], "AUTHORIZATION_EXPIRED")]

    src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule_2["id"], paused_by=src.employee,
        reason="解衝突驗證過期授權", expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    with pytest.raises(AuthorizationError) as exc:
        src.svc.mark_dispatched(tenant_id=t, authorization_id=auth_exp["id"], now=src.issue["now"])
    assert exc.value.code == "AUTHORIZATION_STALE"

    src.svc.pause_standing_rule(
        tenant_id=t, approval_id=rule_1["id"], paused_by=src.employee,
        reason="暫停規則1", expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    p_resume = src.svc.preview_standing_rule_impact(
        tenant_id=t, action="RESUME", approval_id=rule_1["id"],
        expected_policy_version="returns-v1", actor=src.employee, verified_actor_ref="identity:1",
    )
    assert [
        (a["authorization_id"], a["outcome"]) for a in p_resume["not_yet_dispatched_authorizations"]
    ] == [(auth_exp["id"], "AUTHORIZATION_EXPIRED")]
