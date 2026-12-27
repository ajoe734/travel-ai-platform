"""Standing rule lifecycle, preview, pause/resume, dispatch guard, and permission tests.

Exercises ``AuthorizationService`` with ``InMemoryAuthorizationRepository`` configured
with ``tenant_id`` and ``authority`` to mirror PostgreSQL transaction/permission/RLS
semantics.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from typing import Any
from uuid import uuid4

import pytest

from tests.full_v1.authorization.memory import InMemoryAuthorizationRepository
from services.authorization.errors import AuthorizationError
from services.authorization.schema_validation import ContractShapeError
from services.authorization.service import AuthorizationService

TENANT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
TENANT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CASE_1 = "00000000-0000-4000-8000-000000001001"
CASE_2 = "00000000-0000-4000-8000-000000001002"
CASE_3 = "00000000-0000-4000-8000-000000001003"
WORK_1 = "00000000-0000-4000-8000-000000002001"
WORK_2 = "00000000-0000-4000-8000-000000002002"
WORK_3 = "00000000-0000-4000-8000-000000002003"
EMP_1 = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-0000000000e1"}
EMP_2 = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-0000000000e2"}
VIEWER = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-0000000000e9"}
CUSTOMER = {"actor_kind": "CUSTOMER", "actor_id": "00000000-0000-4000-8000-0000000000c1"}
AI_AGENT = {"actor_kind": "AI_AGENT", "actor_id": "00000000-0000-4000-8000-0000000000a1"}
TARGET_ORDER = {"tenant_id": TENANT_A, "id": "00000000-0000-4000-8000-000000009001"}


def _uid() -> str:
    return str(uuid4())


def _ref(tenant_id: str, obj_id: str) -> dict[str, str]:
    return {"tenant_id": tenant_id, "id": obj_id}


class FakeAuthority:
    def __init__(self, tenant_id: str = TENANT_A) -> None:
        self.tenant_id = tenant_id
        self.approvers: set[str] = {EMP_1["actor_id"], EMP_2["actor_id"]}
        self.readers: set[str] = {EMP_1["actor_id"], EMP_2["actor_id"]}
        self.controllers: set[str] = {EMP_1["actor_id"], EMP_2["actor_id"]}
        self.retained: set[str] = {EMP_1["actor_id"], EMP_2["actor_id"]}
        self.current_payload: dict[str, Any] | None = None
        self.current_payloads: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[tuple[str, str, str]] = []

    def permits(self, tenant: str, actor: dict[str, Any], action: str, verified_ref: str | None, resource_id: Any) -> bool:
        actor_id = actor.get("actor_id", "")
        self.calls.append((tenant, action, actor_id))
        if tenant != self.tenant_id:
            return False
        if action == "execute":
            return actor.get("actor_kind") == "AI_AGENT"
        if action == "retain_approval":
            return actor.get("actor_kind") == "EMPLOYEE" and actor_id in self.retained
        if action in ("list_standing_rules", "get_standing_rule", "preview_standing_rule_impact"):
            return actor.get("actor_kind") == "EMPLOYEE" and actor_id in self.readers
        if action in ("pause_standing_rule", "resume_standing_rule", "revoke_approval"):
            return actor.get("actor_kind") in ("EMPLOYEE", "SYSTEM") and actor_id in self.controllers
        if action in ("approve_decision", "reject_decision"):
            return actor.get("actor_kind") == "EMPLOYEE" and actor_id in self.approvers
        return False

    def current(self, tenant: str, work_id: str, root_business_key: str) -> dict[str, Any] | None:
        if tenant != self.tenant_id:
            return None
        payload = self.current_payloads.get((work_id, root_business_key), self.current_payload)
        if payload is None:
            return None
        return deepcopy(payload)

    def confirmation(self, tenant: str, evidence_ref: str) -> dict[str, Any] | None:
        return None


def _make_rule_payload(
    *,
    tenant_id: str = TENANT_A,
    work_id: str = WORK_1,
    operation: str = "refund.create",
    purpose: str = "REFUND",
    policy_version: str = "returns-v1",
    expires_at: str = "2027-01-01T00:00:00Z",
    max_uses: int = 3,
    amount_minor: str = "100",
    channel: str = "psp",
    account: str = "original",
    resource_scope: str = "TENANT_TARGET_TYPE",
    resource_ref: dict[str, str] | None = None,
    resource_revision: int = 1,
    root_business_key: str | None = None,
) -> dict[str, Any]:
    target = resource_ref or TARGET_ORDER
    item = {
        "item_id": "limit-1",
        "operation": operation,
        "purpose": purpose,
        "channel": channel,
        "account": account,
        "resource_ref": target,
        "resource_revision": resource_revision,
        "expires_at": expires_at,
        "amount": {
            "amount_minor_units": amount_minor,
            "currency": "TWD",
            "currency_scale_ref": "v1",
        },
    }
    return {
        "schema_version": "1.0",
        "canonicalization_version": "travel-canonical-json-v1",
        "tenant_id": tenant_id,
        "purpose": purpose,
        "target_type": "ORDER",
        "target_id": target,
        "target_revision": 1,
        "work_id": _ref(tenant_id, work_id),
        "work_revision": 1,
        "owner_revision": 0,
        "root_business_key": root_business_key or f"policy:{_uid()}",
        "operation": operation,
        "service_or_policy_version": policy_version,
        "expires_at": expires_at,
        "data_purpose": "original payment",
        "manifest_items": [item],
        "customer_impact": "原路退款政策上限",
        "required_consent_refs": [],
        "approval_option_id": "approve",
        "max_uses": max_uses,
        "principal_kind": "AI_AGENT",
        "resource_scope": resource_scope,
    }


def _create_and_approve_rule(
    svc: AuthorizationService,
    *,
    tenant_id: str = TENANT_A,
    approver: dict[str, Any] = EMP_1,
    created_at: str = "2026-12-01T00:00:00Z",
    policy_version: str = "returns-v1",
    expires_at: str = "2027-01-01T00:00:00Z",
    approval_expires_at: str | None = None,
    max_uses: int = 3,
    operation: str = "refund.create",
    amount_minor: str = "100",
    channel: str = "psp",
    account: str = "original",
    resource_scope: str = "TENANT_TARGET_TYPE",
    resource_ref: dict[str, str] | None = None,
    resource_revision: int = 1,
) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = _make_rule_payload(
        tenant_id=tenant_id,
        operation=operation,
        policy_version=policy_version,
        expires_at=expires_at,
        max_uses=max_uses,
        amount_minor=amount_minor,
        channel=channel,
        account=account,
        resource_scope=resource_scope,
        resource_ref=resource_ref,
        resource_revision=resource_revision,
    )
    decision, nonce_id = svc.create_decision(
        tenant_id=tenant_id,
        work_id=payload["work_id"],
        decision_type="AUTHORITY_GRANT",
        options=[{"option_id": "approve", "description": "核准持續規則"}],
        display_payload=payload,
        target_revision=1,
        expires_at=expires_at,
        requested_role="EMPLOYEE",
        created_at=created_at,
    )
    approval = svc.approve_decision(
        tenant_id=tenant_id,
        decision_id=decision["id"],
        expected_revision=1,
        selected_option_id="approve",
        nonce_id=nonce_id,
        approved_by=approver,
        verified_actor_ref=f"session:{approver['actor_id']}",
        scope_manifest=payload["manifest_items"],
        approved_at=created_at,
        idempotency_key=f"approve:{_uid()}",
        policy_version=policy_version,
        expires_at=approval_expires_at or expires_at,
    )
    return decision, approval


def _new_env(tenant_id: str = TENANT_A) -> tuple[AuthorizationService, InMemoryAuthorizationRepository, FakeAuthority]:
    authority = FakeAuthority(tenant_id=tenant_id)
    repo = InMemoryAuthorizationRepository(tenant_id=tenant_id, authority=authority)
    repo.register_work_case(tenant_id, WORK_1, CASE_1)
    repo.register_work_case(tenant_id, WORK_2, CASE_2)
    repo.register_work_case(tenant_id, WORK_3, CASE_3)
    svc = AuthorizationService(repo)
    return svc, repo, authority


def _issue_for_work(
    svc: AuthorizationService,
    authority: FakeAuthority,
    *,
    work_id: str = WORK_1,
    root_key: str = "refund:w1",
    operation: str = "refund.create",
    policy_version: str = "returns-v1",
    amount_minor: str = "80",
    now: str = "2026-12-01T01:00:00Z",
    expires_at: str = "2027-01-01T00:00:00Z",
    auth_expiry: str | None = None,
) -> dict[str, Any] | None:
    payload = _make_rule_payload(
        work_id=work_id,
        root_business_key=root_key,
        operation=operation,
        policy_version=policy_version,
        amount_minor=amount_minor,
        expires_at=expires_at,
    )
    authority.current_payload = payload
    authority.current_payloads[(work_id, root_key)] = deepcopy(payload)
    issue_kwargs: dict[str, Any] = {
        "tenant_id": TENANT_A,
        "work_id": _ref(TENANT_A, work_id),
        "root_business_key": root_key,
        "capabilities": [operation],
        "manifest": payload["manifest_items"],
        "issued_at": now,
        "now": now,
    }
    if auth_expiry is not None:
        issue_kwargs["expiry"] = auth_expiry
    return svc.try_issue_policy_covered_authorization(**issue_kwargs)


def test_list_and_get_standing_rules_return_all_fields_and_separate_statuses():
    svc, _repo, authority = _new_env()
    _d_active, active = _create_and_approve_rule(svc, policy_version="v-active", max_uses=3)
    _d_paused, paused = _create_and_approve_rule(svc, policy_version="v-paused", max_uses=2)
    _d_revoked, revoked = _create_and_approve_rule(svc, policy_version="v-revoked", max_uses=2)
    _d_expired, expired = _create_and_approve_rule(
        svc,
        policy_version="v-expired",
        created_at="2026-12-01T00:00:00Z",
        expires_at="2026-12-01T00:30:00Z",
    )

    auth1 = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:a1", policy_version="v-active")
    assert auth1 is not None

    svc.pause_standing_rule(
        tenant_id=TENANT_A,
        approval_id=paused["id"],
        paused_by=EMP_1,
        reason="暫停檢查",
        expected_sequence=0,
        idempotency_key="pause-1",
        now="2026-12-01T01:00:00Z",
    )
    svc.revoke_approval(
        tenant_id=TENANT_A,
        approval_id=revoked["id"],
        revoked_by=EMP_1,
        reason="永久撤回",
        effective_at="2026-12-01T01:00:00Z",
        created_at="2026-12-01T01:00:00Z",
    )

    all_rules = svc.list_standing_rules(tenant_id=TENANT_A, actor=EMP_1, now="2026-12-01T02:00:00Z")
    by_id = {r["approval_id"]: r for r in all_rules}
    assert by_id[active["id"]]["status"] == "ACTIVE"
    assert by_id[paused["id"]]["status"] == "PAUSED"
    assert by_id[revoked["id"]]["status"] == "REVOKED"
    assert by_id[expired["id"]]["status"] == "EXPIRED"

    assert len(svc.list_standing_rules(tenant_id=TENANT_A, actor=EMP_1, now="2026-12-01T02:00:00Z", status="PAUSED")) == 1
    assert len(svc.list_standing_rules(tenant_id=TENANT_A, actor=EMP_1, now="2026-12-01T02:00:00Z", operation="booking.create")) == 0

    detail = svc.get_standing_rule(tenant_id=TENANT_A, approval_id=active["id"], actor=EMP_1, now="2026-12-01T02:00:00Z")
    assert detail["principal_kind"] == "AI_AGENT"
    assert detail["target_type"] == "ORDER"
    assert detail["operation"] == "refund.create"
    assert detail["purpose"] == "REFUND"
    assert detail["channel"] == "psp"
    assert detail["account"] == "original"
    assert detail["amount_limit"]["amount_minor_units"] == "100"
    assert detail["max_uses"] == 3
    assert detail["used_count"] == 1
    assert detail["remaining_uses"] == 2
    assert detail["policy_version"] == "v-active"
    assert detail["approved_by"] == EMP_1
    assert detail["effective"] is True
    assert detail["control_sequence"] == 0
    assert detail["control_history"] == []
    assert detail["referenced_cases"] == [
        {
            "case_id": CASE_1,
            "work_id": WORK_1,
            "authorization_id": auth1["id"],
            "root_business_key": "refund:a1",
            "issued_at": "2026-12-01T01:00:00Z",
            "dispatched": False,
        }
    ]

    paused_detail = svc.get_standing_rule(tenant_id=TENANT_A, approval_id=paused["id"], actor=EMP_1, now="2026-12-01T02:00:00Z")
    assert paused_detail["status"] == "PAUSED"
    assert paused_detail["effective"] is False
    assert paused_detail["control_sequence"] == 1
    assert len(paused_detail["control_history"]) == 1
    assert paused_detail["control_history"][0]["action"] == "PAUSE"
    assert paused_detail["control_history"][0]["reason"] == "暫停檢查"
    assert paused_detail["control_history"][0]["actor"] == EMP_1


def test_permission_and_cross_tenant_store_switch_rejections():
    svc_a, _repo_a, _auth_a = _new_env(TENANT_A)
    _d, approval = _create_and_approve_rule(svc_a)

    # Unauthorized employee (VIEWER) rejected on every read and control method
    for fn, kwargs in (
        (svc_a.list_standing_rules, dict(tenant_id=TENANT_A, actor=VIEWER, now="2026-12-01T01:00:00Z")),
        (svc_a.get_standing_rule, dict(tenant_id=TENANT_A, approval_id=approval["id"], actor=VIEWER, now="2026-12-01T01:00:00Z")),
        (svc_a.preview_standing_rule_impact, dict(tenant_id=TENANT_A, action="PAUSE", approval_id=approval["id"], actor=VIEWER, now="2026-12-01T01:00:00Z")),
        (svc_a.pause_standing_rule, dict(tenant_id=TENANT_A, approval_id=approval["id"], paused_by=VIEWER, reason="x", expected_sequence=0, idempotency_key="k1", now="2026-12-01T01:00:00Z")),
        (svc_a.resume_standing_rule, dict(tenant_id=TENANT_A, approval_id=approval["id"], resumed_by=VIEWER, reason="x", expected_sequence=0, expected_policy_version="returns-v1", idempotency_key="k2", now="2026-12-01T01:00:00Z")),
        (svc_a.pause_standing_rule, dict(tenant_id=TENANT_A, approval_id=approval["id"], paused_by=CUSTOMER, reason="x", expected_sequence=0, idempotency_key="k3", now="2026-12-01T01:00:00Z")),
        (svc_a.resume_standing_rule, dict(tenant_id=TENANT_A, approval_id=approval["id"], resumed_by=AI_AGENT, reason="x", expected_sequence=0, expected_policy_version="returns-v1", idempotency_key="k4", now="2026-12-01T01:00:00Z")),
    ):
        with pytest.raises(AuthorizationError) as exc:
            fn(**kwargs)
        assert exc.value.code == "ACTOR_ROLE_MISMATCH"

    # Cross-tenant / store-switch rejected
    for fn, kwargs in (
        (svc_a.list_standing_rules, dict(tenant_id=TENANT_B, actor=EMP_1, now="2026-12-01T01:00:00Z")),
        (svc_a.get_standing_rule, dict(tenant_id=TENANT_B, approval_id=approval["id"], actor=EMP_1, now="2026-12-01T01:00:00Z")),
        (svc_a.preview_standing_rule_impact, dict(tenant_id=TENANT_B, action="PAUSE", approval_id=approval["id"], actor=EMP_1, now="2026-12-01T01:00:00Z")),
        (svc_a.pause_standing_rule, dict(tenant_id=TENANT_B, approval_id=approval["id"], paused_by=EMP_1, reason="x", expected_sequence=0, idempotency_key="kt1", now="2026-12-01T01:00:00Z")),
        (svc_a.resume_standing_rule, dict(tenant_id=TENANT_B, approval_id=approval["id"], resumed_by=EMP_1, reason="x", expected_sequence=0, expected_policy_version="returns-v1", idempotency_key="kt2", now="2026-12-01T01:00:00Z")),
    ):
        with pytest.raises(AuthorizationError) as exc:
            fn(**kwargs)
        assert exc.value.code == "CROSS_TENANT_REFERENCE_REJECTED"

    # Unknown approval in same tenant returns CROSS_TENANT_REFERENCE_REJECTED (no existence leak)
    with pytest.raises(AuthorizationError) as exc:
        svc_a.get_standing_rule(tenant_id=TENANT_A, approval_id=_uid(), actor=EMP_1, now="2026-12-01T01:00:00Z")
    assert exc.value.code == "CROSS_TENANT_REFERENCE_REJECTED"


def test_preview_conflict_resolution_and_zero_writes():
    svc, repo, authority = _new_env()
    _d1, rule_1 = _create_and_approve_rule(svc, policy_version="returns-v1")
    auth_undispatched = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:u1")
    auth_dispatched = _issue_for_work(svc, authority, work_id=WORK_2, root_key="refund:d1")
    assert auth_undispatched is not None and auth_dispatched is not None
    repo.mark_dispatched(TENANT_A, auth_dispatched["id"], "2026-12-01T01:05:00Z")

    # Add a second conflicting rule (same operation + policy_version)
    _d2, rule_2 = _create_and_approve_rule(svc, policy_version="returns-v1")

    # find_covering_grant refuses auto-coverage when 2 candidates conflict
    assert _issue_for_work(svc, authority, work_id=WORK_3, root_key="refund:w3") is None

    controls_before = len(repo.list_standing_rule_controls(TENANT_A, rule_1["id"]))
    preview_pause = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A,
        action="PAUSE",
        approval_id=rule_1["id"],
        actor=EMP_1,
        now="2026-12-01T01:10:00Z",
    )
    assert preview_pause["persisted"] is False
    assert preview_pause["can_apply"] is True
    assert preview_pause["auto_coverage"]["before_status"] == "BLOCKED_BY_AMBIGUITY"
    assert preview_pause["auto_coverage"]["after_status"] == "SINGLE_EFFECTIVE_RULE"
    assert preview_pause["auto_coverage"]["after_effective_rule_id"] == rule_2["id"]
    assert {r["approval_id"] for r in preview_pause["conflicting_rules"]} == {rule_2["id"]}
    assert {r["approval_id"] for r in preview_pause["overlapping_rules"]} == {rule_2["id"]}
    assert [a["authorization_id"] for a in preview_pause["not_yet_dispatched_authorizations"]] == [auth_undispatched["id"]]
    assert [a["authorization_id"] for a in preview_pause["dispatched_authorizations"]] == [auth_dispatched["id"]]
    assert len(repo.list_standing_rule_controls(TENANT_A, rule_1["id"])) == controls_before

    # CREATE preview detects conflict and does not persist
    candidate = _make_rule_payload(policy_version="returns-v1")
    preview_create = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A,
        action="CREATE",
        candidate_payload=candidate,
        actor=EMP_1,
        now="2026-12-01T01:10:00Z",
    )
    assert preview_create["persisted"] is False
    assert preview_create["auto_coverage"]["after_status"] == "BLOCKED_BY_AMBIGUITY"
    assert len(svc.list_standing_rules(tenant_id=TENANT_A, actor=EMP_1, now="2026-12-01T01:10:00Z")) == 2

    # REVOKE preview shows same surviving rule & affected authorizations
    preview_revoke = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A,
        action="REVOKE",
        approval_id=rule_1["id"],
        actor=EMP_1,
        now="2026-12-01T01:10:00Z",
    )
    assert preview_revoke["persisted"] is False
    assert preview_revoke["auto_coverage"]["after_effective_rule_id"] == rule_2["id"]
    assert svc.is_approval_effective(tenant_id=TENANT_A, approval_id=rule_1["id"], at="2026-12-01T01:10:00Z") is True

    # Actually pausing rule_1 unblocks rule_2 for WORK_3
    pause_res = svc.pause_standing_rule(
        tenant_id=TENANT_A,
        approval_id=rule_1["id"],
        paused_by=EMP_1,
        reason="消解衝突",
        expected_sequence=0,
        idempotency_key="pause-resolve",
        now="2026-12-01T01:15:00Z",
    )
    assert pause_res["status"] == "PAUSED"
    assert {a["authorization_id"]: a["outcome"] for a in pause_res["affected_authorizations"]} == {
        auth_undispatched["id"]: "NOT_YET_DISPATCHED_BLOCKED",
        auth_dispatched["id"]: "DISPATCHED_PROCEEDS_TO_RECONCILIATION",
    }
    # Before the pause effective_at (01:15), both rules were still active and conflicted
    assert _issue_for_work(svc, authority, work_id=WORK_3, root_key="refund:w3", now="2026-12-01T01:00:00Z") is None
    # After pausing rule_1 at 01:15, rule_2 is uniquely effective for WORK_3
    auth_w3 = _issue_for_work(svc, authority, work_id=WORK_3, root_key="refund:w3", now="2026-12-01T01:16:00Z")
    assert auth_w3 is not None
    assert auth_w3["grant_refs"] == [_ref(TENANT_A, rule_2["id"])]

    # RESUME preview for rule_1 warns it will reintroduce ambiguity
    preview_resume = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A,
        action="RESUME",
        approval_id=rule_1["id"],
        expected_policy_version="returns-v1",
        actor=EMP_1,
        now="2026-12-01T01:20:00Z",
    )
    assert preview_resume["persisted"] is False
    assert preview_resume["can_apply"] is True
    assert preview_resume["auto_coverage"]["before_effective_rule_id"] == rule_2["id"]
    assert preview_resume["auto_coverage"]["after_status"] == "BLOCKED_BY_AMBIGUITY"
    assert [a["outcome"] for a in preview_resume["dispatched_authorizations"]] == [
        "DISPATCHED_PROCEEDS_TO_RECONCILIATION"
    ]


def test_pause_blocks_all_dispatch_paths_and_resume_preserves_usage():
    svc, repo, authority = _new_env()
    _d, rule = _create_and_approve_rule(svc, max_uses=2)
    auth1 = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:r1")
    assert auth1 is not None

    original_approval = repo.get_approval(TENANT_A, rule["id"])
    paused = svc.pause_standing_rule(
        tenant_id=TENANT_A,
        approval_id=rule["id"],
        paused_by=EMP_1,
        reason="風控暫停",
        expected_sequence=0,
        idempotency_key="p-1",
        now="2026-12-01T01:10:00Z",
    )
    assert paused["status"] == "PAUSED"
    assert paused["resent"] is False
    assert repo.get_approval(TENANT_A, rule["id"]) == original_approval

    # Idempotent resend returns same control record
    paused_again = svc.pause_standing_rule(
        tenant_id=TENANT_A,
        approval_id=rule["id"],
        paused_by=EMP_1,
        reason="風控暫停",
        expected_sequence=0,
        idempotency_key="p-1",
        now="2026-12-01T01:11:00Z",
    )
    assert paused_again["resent"] is True
    assert paused_again["control"] == paused["control"]

    # Same key with different reason -> IDEMPOTENCY_CONFLICT
    with pytest.raises(AuthorizationError) as exc:
        svc.pause_standing_rule(
            tenant_id=TENANT_A,
            approval_id=rule["id"],
            paused_by=EMP_1,
            reason="不同原因",
            expected_sequence=0,
            idempotency_key="p-1",
            now="2026-12-01T01:11:00Z",
        )
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"

    # Every dispatch / issuance path rejects the paused rule
    assert _issue_for_work(svc, authority, work_id=WORK_2, root_key="refund:r2", now="2026-12-01T01:12:00Z") is None
    with pytest.raises(AuthorizationError) as exc:
        svc.issue_execution_authorization(
            tenant_id=TENANT_A,
            work_id=_ref(TENANT_A, WORK_2),
            root_business_key="refund:r2",
            capabilities=["refund.create"],
            manifest=authority.current_payload["manifest_items"],
            grant_refs=[_ref(TENANT_A, rule["id"])],
            issued_at="2026-12-01T01:12:00Z",
            now="2026-12-01T01:12:00Z",
        )
    assert exc.value.code == "AUTHORIZATION_REVOKED"
    with pytest.raises(AuthorizationError) as exc:
        svc.consume_authorization_use(
            tenant_id=TENANT_A,
            authorization_id=auth1["id"],
            root_task_id=_ref(TENANT_A, _uid()),
            root_business_key="refund:r1",
            request_hash="a" * 64,
            used_at="2026-12-01T01:12:00Z",
            now="2026-12-01T01:12:00Z",
        )
    assert exc.value.code == "AUTHORIZATION_REVOKED"
    with pytest.raises(AuthorizationError) as exc:
        svc.precheck_before_dispatch(tenant_id=TENANT_A, authorization_id=auth1["id"], now="2026-12-01T01:12:00Z")
    assert exc.value.code == "AUTHORIZATION_REVOKED"
    with pytest.raises(AuthorizationError) as exc:
        svc.mark_dispatched(tenant_id=TENANT_A, authorization_id=auth1["id"], now="2026-12-01T01:12:00Z")
    assert exc.value.code == "AUTHORIZATION_REVOKED"

    # Resume rechecks policy version, sequence, approver retention, revocation, expiry
    with pytest.raises(AuthorizationError) as exc:
        svc.resume_standing_rule(
            tenant_id=TENANT_A,
            approval_id=rule["id"],
            resumed_by=EMP_1,
            reason="恢復",
            expected_sequence=0,
            expected_policy_version="returns-v1",
            idempotency_key="r-stale-seq",
            now="2026-12-01T01:20:00Z",
        )
    assert exc.value.code == "VERSION_CONFLICT"

    with pytest.raises(AuthorizationError) as exc:
        svc.resume_standing_rule(
            tenant_id=TENANT_A,
            approval_id=rule["id"],
            resumed_by=EMP_1,
            reason="恢復",
            expected_sequence=1,
            expected_policy_version="returns-v2",
            idempotency_key="r-bad-ver",
            now="2026-12-01T01:20:00Z",
        )
    assert exc.value.code == "AUTHORIZATION_STALE"

    authority.retained.remove(EMP_1["actor_id"])
    with pytest.raises(AuthorizationError) as exc:
        svc.resume_standing_rule(
            tenant_id=TENANT_A,
            approval_id=rule["id"],
            resumed_by=EMP_2,
            reason="恢復",
            expected_sequence=1,
            expected_policy_version="returns-v1",
            idempotency_key="r-lost-approver",
            now="2026-12-01T01:20:00Z",
        )
    assert exc.value.code == "ACTOR_ROLE_MISMATCH"
    authority.retained.add(EMP_1["actor_id"])

    with pytest.raises(AuthorizationError) as exc:
        svc.resume_standing_rule(
            tenant_id=TENANT_A,
            approval_id=rule["id"],
            resumed_by=EMP_1,
            reason="過期後恢復",
            expected_sequence=1,
            expected_policy_version="returns-v1",
            idempotency_key="r-expired",
            now="2027-01-01T00:00:00Z",
        )
    assert exc.value.code == "AUTHORIZATION_STALE"

    resumed = svc.resume_standing_rule(
        tenant_id=TENANT_A,
        approval_id=rule["id"],
        resumed_by=EMP_1,
        reason="核對完畢恢復",
        expected_sequence=1,
        expected_policy_version="returns-v1",
        idempotency_key="r-ok",
        now="2026-12-01T01:20:00Z",
    )
    assert resumed["status"] == "ACTIVE"
    assert resumed["control"]["sequence"] == 2

    # Usage count is preserved (1 used, 1 remaining)
    detail = svc.get_standing_rule(tenant_id=TENANT_A, approval_id=rule["id"], actor=EMP_1, now="2026-12-01T01:21:00Z")
    assert detail["used_count"] == 1
    assert detail["remaining_uses"] == 1
    assert [c["sequence"] for c in detail["control_history"]] == [1, 2]

    # Can use the 2nd slot, cannot exceed max_uses=2
    assert _issue_for_work(svc, authority, work_id=WORK_2, root_key="refund:r2", now="2026-12-01T01:22:00Z") is not None
    assert _issue_for_work(svc, authority, work_id=WORK_3, root_key="refund:r3", now="2026-12-01T01:23:00Z") is None

    # Once revoked, rule cannot be paused or resumed again
    svc.pause_standing_rule(
        tenant_id=TENANT_A,
        approval_id=rule["id"],
        paused_by=EMP_1,
        reason="再暫停",
        expected_sequence=2,
        idempotency_key="p-2",
        now="2026-12-01T01:24:00Z",
    )
    svc.revoke_approval(
        tenant_id=TENANT_A,
        approval_id=rule["id"],
        revoked_by=EMP_1,
        reason="撤回",
        effective_at="2026-12-01T01:25:00Z",
        created_at="2026-12-01T01:25:00Z",
    )
    with pytest.raises(AuthorizationError) as exc:
        svc.resume_standing_rule(
            tenant_id=TENANT_A,
            approval_id=rule["id"],
            resumed_by=EMP_1,
            reason="撤回後嘗試恢復",
            expected_sequence=3,
            expected_policy_version="returns-v1",
            idempotency_key="r-after-revoke",
            now="2026-12-01T01:26:00Z",
        )
    assert exc.value.code == "AUTHORIZATION_REVOKED"


def test_concurrency_pause_vs_dispatch_and_resume_once():
    svc, repo, authority = _new_env()
    _d, rule = _create_and_approve_rule(svc, max_uses=3)
    auth = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:race")
    assert auth is not None
    svc.consume_authorization_use(
        tenant_id=TENANT_A,
        authorization_id=auth["id"],
        root_task_id=_ref(TENANT_A, _uid()),
        root_business_key="refund:race",
        request_hash="b" * 64,
        used_at="2026-12-01T01:05:00Z",
        now="2026-12-01T01:05:00Z",
    )

    barrier = Barrier(2)

    def run_pause():
        barrier.wait(timeout=5)
        return svc.pause_standing_rule(
            tenant_id=TENANT_A,
            approval_id=rule["id"],
            paused_by=EMP_1,
            reason="競態暫停",
            expected_sequence=0,
            idempotency_key="race-pause",
            now="2026-12-01T01:10:00Z",
        )

    def run_dispatch():
        barrier.wait(timeout=5)
        try:
            svc.mark_dispatched(tenant_id=TENANT_A, authorization_id=auth["id"], now="2026-12-01T01:10:00Z")
            return "DISPATCHED"
        except AuthorizationError as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        f_pause = pool.submit(run_pause)
        f_dispatch = pool.submit(run_dispatch)
        pause_result = f_pause.result()
        dispatch_result = f_dispatch.result()

    outcome = pause_result["affected_authorizations"][0]["outcome"]
    if dispatch_result == "DISPATCHED":
        assert outcome == "DISPATCHED_PROCEEDS_TO_RECONCILIATION"
        assert repo.is_dispatched(TENANT_A, auth["id"]) is True
    else:
        assert dispatch_result == "AUTHORIZATION_REVOKED"
        assert outcome == "NOT_YET_DISPATCHED_BLOCKED"
        assert repo.is_dispatched(TENANT_A, auth["id"]) is False

    # Two concurrent resumes with different keys: only one succeeds
    r_barrier = Barrier(2)

    def run_resume(key: str):
        r_barrier.wait(timeout=5)
        try:
            return svc.resume_standing_rule(
                tenant_id=TENANT_A,
                approval_id=rule["id"],
                resumed_by=EMP_1,
                reason="並發恢復",
                expected_sequence=1,
                expected_policy_version="returns-v1",
                idempotency_key=key,
                now="2026-12-01T01:20:00Z",
            )["control"]["sequence"]
        except AuthorizationError as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run_resume, ["rk-1", "rk-2"]))
    assert results.count(2) == 1
    assert results.count("VERSION_CONFLICT") == 1
    assert len(repo.list_standing_rule_controls(TENANT_A, rule["id"])) == 2


def test_transaction_rollback_leaves_no_control_record():
    svc, repo, _authority = _new_env()
    _d, rule = _create_and_approve_rule(svc)

    with pytest.raises(RuntimeError, match="boom"):
        with repo.transaction():
            svc.pause_standing_rule(
                tenant_id=TENANT_A,
                approval_id=rule["id"],
                paused_by=EMP_1,
                reason="會回滾",
                expected_sequence=0,
                idempotency_key="rollback-k1",
                now="2026-12-01T01:10:00Z",
            )
            raise RuntimeError("boom")

    assert repo.list_standing_rule_controls(TENANT_A, rule["id"]) == []
    assert svc.get_standing_rule(tenant_id=TENANT_A, approval_id=rule["id"], actor=EMP_1, now="2026-12-01T01:11:00Z")["status"] == "ACTIVE"

    # Retrying with the same key succeeds after rollback
    res = svc.pause_standing_rule(
        tenant_id=TENANT_A,
        approval_id=rule["id"],
        paused_by=EMP_1,
        reason="回滾後重試",
        expected_sequence=0,
        idempotency_key="rollback-k1",
        now="2026-12-01T01:12:00Z",
    )
    assert res["status"] == "PAUSED"
    assert res["resent"] is False


def test_standing_rule_validation_and_same_key_concurrent_resume():
    svc, repo, _authority = _new_env()
    _d, rule = _create_and_approve_rule(svc)

    with pytest.raises(ValueError):
        svc.list_standing_rules(tenant_id=TENANT_A, actor=EMP_1, status="UNKNOWN", now="2026-12-01T01:00:00Z")
    with pytest.raises(ValueError):
        svc.preview_standing_rule_impact(tenant_id=TENANT_A, action="DELETE", approval_id=rule["id"], actor=EMP_1, now="2026-12-01T01:00:00Z")
    with pytest.raises(ValueError):
        svc.pause_standing_rule(
            tenant_id=TENANT_A, approval_id=rule["id"], paused_by=EMP_1,
            reason=" ", expected_sequence=0, idempotency_key="bad-reason", now="2026-12-01T01:00:00Z",
        )
    with pytest.raises(ValueError):
        svc.pause_standing_rule(
            tenant_id=TENANT_A, approval_id=rule["id"], paused_by=EMP_1,
            reason="ok", expected_sequence=0, idempotency_key=" ", now="2026-12-01T01:00:00Z",
        )
    with pytest.raises(AuthorizationError) as exc:
        svc.resume_standing_rule(
            tenant_id=TENANT_A, approval_id=rule["id"], resumed_by=EMP_1,
            reason="未暫停", expected_sequence=0, expected_policy_version="returns-v1",
            idempotency_key="resume-active", now="2026-12-01T01:00:00Z",
        )
    assert exc.value.code == "VERSION_CONFLICT"

    svc.pause_standing_rule(
        tenant_id=TENANT_A, approval_id=rule["id"], paused_by=EMP_1,
        reason="暫停", expected_sequence=0, idempotency_key="p-once", now="2026-12-01T01:05:00Z",
    )
    with pytest.raises(AuthorizationError) as exc:
        svc.pause_standing_rule(
            tenant_id=TENANT_A, approval_id=rule["id"], paused_by=EMP_1,
            reason="重複暫停", expected_sequence=1, idempotency_key="p-twice", now="2026-12-01T01:06:00Z",
        )
    assert exc.value.code == "VERSION_CONFLICT"

    # Concurrent resume with the SAME idempotency_key creates exactly one control record
    barrier = Barrier(2)

    def resume_same_key(_):
        barrier.wait(timeout=5)
        return svc.resume_standing_rule(
            tenant_id=TENANT_A, approval_id=rule["id"], resumed_by=EMP_1,
            reason="同鍵並發恢復", expected_sequence=1, expected_policy_version="returns-v1",
            idempotency_key="r-same", now="2026-12-01T01:10:00Z",
        )

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(resume_same_key, range(2)))
    assert sorted(r["resent"] for r in results) == [False, True]
    assert results[0]["control"] == results[1]["control"]
    assert len(repo.list_standing_rule_controls(TENANT_A, rule["id"])) == 2

    # Unapproved/foreign actor_id or missing actor shape is denied
    with pytest.raises(AuthorizationError) as exc:
        svc.list_standing_rules(tenant_id=TENANT_A, actor={}, now="2026-12-01T01:11:00Z")
    assert exc.value.code == "ACTOR_ROLE_MISMATCH"


def test_preview_pause_and_revoke_list_unblocked_peer_authorizations():
    svc, _repo, authority = _new_env()
    _d1, rule_1 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    auth_x = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:peer-x")
    assert auth_x is not None
    _d2, rule_2 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)

    p_pause = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="PAUSE", approval_id=rule_2["id"],
        actor=EMP_1, now="2026-12-01T01:10:00Z",
    )
    assert p_pause["auto_coverage"]["before_status"] == "BLOCKED_BY_AMBIGUITY"
    assert p_pause["auto_coverage"]["after_status"] == "SINGLE_EFFECTIVE_RULE"
    assert p_pause["auto_coverage"]["after_effective_rule_id"] == rule_1["id"]
    assert p_pause["auto_coverage"]["after_can_issue_new_actions"] is True
    assert p_pause["auto_coverage"]["after_existing_authorizations_can_continue"] is True
    assert [
        (a["authorization_id"], a["outcome"]) for a in p_pause["not_yet_dispatched_authorizations"]
    ] == [(auth_x["id"], "NOT_YET_DISPATCHED_UNBLOCKED")]

    p_revoke = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="REVOKE", approval_id=rule_2["id"],
        actor=EMP_1, now="2026-12-01T01:10:00Z",
    )
    assert p_revoke["auto_coverage"]["after_status"] == "SINGLE_EFFECTIVE_RULE"
    assert p_revoke["auto_coverage"]["after_effective_rule_id"] == rule_1["id"]
    assert [
        (a["authorization_id"], a["outcome"]) for a in p_revoke["not_yet_dispatched_authorizations"]
    ] == [(auth_x["id"], "NOT_YET_DISPATCHED_UNBLOCKED")]

    # With a 3rd conflicting rule, pausing rule_2 leaves rule_1's auth blocked by conflict
    _d3, _rule_3 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    p_pause_3 = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="PAUSE", approval_id=rule_2["id"],
        actor=EMP_1, now="2026-12-01T01:10:00Z",
    )
    assert p_pause_3["auto_coverage"]["after_status"] == "BLOCKED_BY_AMBIGUITY"
    assert [
        (a["authorization_id"], a["outcome"]) for a in p_pause_3["not_yet_dispatched_authorizations"]
    ] == [(auth_x["id"], "REMAINS_BLOCKED_BY_CONFLICT")]


def test_preview_exhausted_rule_and_create_candidate_effective_consistency():
    svc, _repo, authority = _new_env()
    # CREATE with no conflicting peer -> candidate_becomes_effective=True
    p_create_ok = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="CREATE",
        candidate_payload=_make_rule_payload(policy_version="returns-v1"),
        actor=EMP_1, now="2026-12-01T01:00:00Z",
    )
    assert p_create_ok["auto_coverage"]["after_status"] == "SINGLE_EFFECTIVE_RULE"
    assert p_create_ok["auto_coverage"]["candidate_becomes_effective"] is True
    assert p_create_ok["auto_coverage"]["after_can_issue_new_actions"] is True

    _d1, rule_1 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=1)
    auth_x = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:exhaust-x")
    assert auth_x is not None
    svc.consume_authorization_use(
        tenant_id=TENANT_A, authorization_id=auth_x["id"],
        root_task_id=_ref(TENANT_A, _uid()), root_business_key="refund:exhaust-x",
        request_hash="c" * 64, used_at="2026-12-01T01:02:00Z", now="2026-12-01T01:02:00Z",
    )

    # CREATE with conflicting peer -> BLOCKED_BY_AMBIGUITY & candidate_becomes_effective=False
    p_create_conflict = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="CREATE",
        candidate_payload=_make_rule_payload(policy_version="returns-v1"),
        actor=EMP_1, now="2026-12-01T01:03:00Z",
    )
    assert p_create_conflict["auto_coverage"]["after_status"] == "BLOCKED_BY_AMBIGUITY"
    assert p_create_conflict["auto_coverage"]["candidate_becomes_effective"] is False
    assert p_create_conflict["auto_coverage"]["after_can_issue_new_actions"] is False

    _d2, rule_2 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    p_pause = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="PAUSE", approval_id=rule_2["id"],
        actor=EMP_1, now="2026-12-01T01:05:00Z",
    )
    assert p_pause["auto_coverage"]["before_status"] == "BLOCKED_BY_AMBIGUITY"
    assert p_pause["auto_coverage"]["after_status"] == "SINGLE_RULE_EXHAUSTED"
    assert p_pause["auto_coverage"]["after_effective_rule_id"] is None
    assert p_pause["auto_coverage"]["after_can_issue_new_actions"] is False
    assert p_pause["auto_coverage"]["after_existing_authorizations_can_continue"] is True
    assert p_pause["auto_coverage"]["active_rule_ids_after"] == [rule_1["id"]]
    assert [
        (a["authorization_id"], a["outcome"]) for a in p_pause["not_yet_dispatched_authorizations"]
    ] == [(auth_x["id"], "NOT_YET_DISPATCHED_UNBLOCKED")]

    # Actually pause rule_2: new issuance fails (returns None), existing auth_x still dispatches
    svc.pause_standing_rule(
        tenant_id=TENANT_A, approval_id=rule_2["id"], paused_by=EMP_1,
        reason="只留已用罄規則1", expected_sequence=0, idempotency_key="p-r2",
        now="2026-12-01T01:06:00Z",
    )
    assert _issue_for_work(svc, authority, work_id=WORK_2, root_key="refund:new-w2", now="2026-12-01T01:07:00Z") is None
    svc.precheck_before_dispatch(tenant_id=TENANT_A, authorization_id=auth_x["id"], now="2026-12-01T01:07:00Z")
    svc.mark_dispatched(tenant_id=TENANT_A, authorization_id=auth_x["id"], now="2026-12-01T01:07:00Z")


def test_resume_preview_keeps_dispatched_for_reconciliation():
    svc, _repo, authority = _new_env()
    _d1, rule_1 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    auth_d = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:disp")
    auth_u = _issue_for_work(svc, authority, work_id=WORK_2, root_key="refund:undisp")
    assert auth_d is not None and auth_u is not None
    svc.consume_authorization_use(
        tenant_id=TENANT_A, authorization_id=auth_d["id"],
        root_task_id=_ref(TENANT_A, _uid()), root_business_key="refund:disp",
        request_hash="d" * 64, used_at="2026-12-01T01:01:00Z", now="2026-12-01T01:01:00Z",
    )
    svc.mark_dispatched(tenant_id=TENANT_A, authorization_id=auth_d["id"], now="2026-12-01T01:02:00Z")
    svc.pause_standing_rule(
        tenant_id=TENANT_A, approval_id=rule_1["id"], paused_by=EMP_1,
        reason="暫停", expected_sequence=0, idempotency_key="p-res", now="2026-12-01T01:03:00Z",
    )

    p_resume = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="RESUME", approval_id=rule_1["id"],
        expected_policy_version="returns-v1", actor=EMP_1, now="2026-12-01T01:05:00Z",
    )
    assert [(a["authorization_id"], a["outcome"]) for a in p_resume["dispatched_authorizations"]] == [
        (auth_d["id"], "DISPATCHED_PROCEEDS_TO_RECONCILIATION")
    ]
    assert [(a["authorization_id"], a["outcome"]) for a in p_resume["not_yet_dispatched_authorizations"]] == [
        (auth_u["id"], "ELIGIBLE_ON_RESUME")
    ]

    # Even when RESUME is blocked (policy version mismatch), dispatched stays reconciliation
    p_blocked = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="RESUME", approval_id=rule_1["id"],
        expected_policy_version="returns-v2", actor=EMP_1, now="2026-12-01T01:05:00Z",
    )
    assert p_blocked["can_apply"] is False
    assert [(a["authorization_id"], a["outcome"]) for a in p_blocked["dispatched_authorizations"]] == [
        (auth_d["id"], "DISPATCHED_PROCEEDS_TO_RECONCILIATION")
    ]
    assert [(a["authorization_id"], a["outcome"]) for a in p_blocked["not_yet_dispatched_authorizations"]] == [
        (auth_u["id"], "REMAINS_BLOCKED")
    ]


def test_create_preview_shares_validate_display_rules():
    svc, _repo, _authority = _new_env()
    base = _make_rule_payload(policy_version="returns-v1")
    for mut in (
        lambda p: p["manifest_items"][0].__setitem__("expires_at", "2028-01-01T00:00:00Z"),
        lambda p: p["manifest_items"][0].__setitem__("operation", "booking.create"),
        lambda p: p.pop("approval_option_id"),
        lambda p: p.pop("root_business_key"),
        lambda p: p["manifest_items"][0].__setitem__("purpose", "OTHER"),
        lambda p: p["manifest_items"][0].__setitem__("resource_revision", 0),
    ):
        cand = deepcopy(base)
        mut(cand)
        with pytest.raises(AuthorizationError) as exc:
            svc.preview_standing_rule_impact(
                tenant_id=TENANT_A, action="CREATE", candidate_payload=cand,
                actor=EMP_1, now="2026-12-01T01:10:00Z",
            )
        assert exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"


def test_memory_recheck_enforces_use_and_blocks_conflict_until_paused():
    svc, repo, authority = _new_env()
    _d1, rule_1 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    auth_x = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:recheck-x")
    assert auth_x is not None

    # Without AuthorizationUse, precheck and mark_dispatched both fail
    with pytest.raises(AuthorizationError) as exc:
        svc.precheck_before_dispatch(tenant_id=TENANT_A, authorization_id=auth_x["id"], now="2026-12-01T01:05:00Z")
    assert exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"
    with pytest.raises(AuthorizationError) as exc:
        svc.mark_dispatched(tenant_id=TENANT_A, authorization_id=auth_x["id"], now="2026-12-01T01:05:00Z")
    assert exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"
    assert repo.is_dispatched(TENANT_A, auth_x["id"]) is False

    svc.consume_authorization_use(
        tenant_id=TENANT_A, authorization_id=auth_x["id"],
        root_task_id=_ref(TENANT_A, _uid()), root_business_key="refund:recheck-x",
        request_hash="e" * 64, used_at="2026-12-01T01:05:00Z", now="2026-12-01T01:05:00Z",
    )

    # Approving conflicting rule_2 blocks precheck and mark_dispatched
    _d2, rule_2 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    with pytest.raises(AuthorizationError) as exc:
        svc.precheck_before_dispatch(tenant_id=TENANT_A, authorization_id=auth_x["id"], now="2026-12-01T01:06:00Z")
    assert exc.value.code == "POLICY_APPROVAL_REQUIRED"
    with pytest.raises(AuthorizationError) as exc:
        svc.mark_dispatched(tenant_id=TENANT_A, authorization_id=auth_x["id"], now="2026-12-01T01:06:00Z")
    assert exc.value.code == "POLICY_APPROVAL_REQUIRED"
    assert repo.is_dispatched(TENANT_A, auth_x["id"]) is False

    # Pausing rule_2 unblocks dispatch
    svc.pause_standing_rule(
        tenant_id=TENANT_A, approval_id=rule_2["id"], paused_by=EMP_1,
        reason="解衝突", expected_sequence=0, idempotency_key="p-unblock", now="2026-12-01T01:07:00Z",
    )
    svc.precheck_before_dispatch(tenant_id=TENANT_A, authorization_id=auth_x["id"], now="2026-12-01T01:08:00Z")
    svc.mark_dispatched(tenant_id=TENANT_A, authorization_id=auth_x["id"], now="2026-12-01T01:08:00Z")
    assert repo.is_dispatched(TENANT_A, auth_x["id"]) is True


def test_scheduled_future_revocation_disclosed_in_read_and_preview():
    svc, _repo, authority = _new_env()
    _d1, rule = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    auth_u = _issue_for_work(svc, authority, work_id=WORK_1, root_key="refund:sched")
    assert auth_u is not None

    future_at = "2026-12-10T00:00:00Z"
    rev = svc.revoke_approval(
        tenant_id=TENANT_A, approval_id=rule["id"], revoked_by=EMP_1,
        reason="排程撤回", effective_at=future_at, created_at="2026-12-01T01:00:00Z",
    )
    assert rev["resent"] is False

    detail = svc.get_standing_rule(tenant_id=TENANT_A, approval_id=rule["id"], actor=EMP_1, now="2026-12-01T01:10:00Z")
    assert detail["status"] == "ACTIVE"
    assert detail["revocation"] is None
    assert detail["scheduled_revocation"] is not None
    assert detail["scheduled_revocation"]["id"] == rev["revocation"]["id"]
    assert detail["scheduled_revocation"]["effective_at"] == future_at

    listed = svc.list_standing_rules(tenant_id=TENANT_A, actor=EMP_1, now="2026-12-01T01:10:00Z")
    assert listed[0]["scheduled_revocation"]["id"] == rev["revocation"]["id"]

    p_revoke = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="REVOKE", approval_id=rule["id"],
        actor=EMP_1, now="2026-12-01T01:10:00Z",
    )
    assert p_revoke["can_apply"] is False
    assert "REVOCATION_ALREADY_SCHEDULED" in p_revoke["blockers"]
    assert p_revoke["scheduled_revocation"]["id"] == rev["revocation"]["id"]
    assert p_revoke["auto_coverage"]["after_status"] == p_revoke["auto_coverage"]["before_status"]
    assert [(a["authorization_id"], a["outcome"]) for a in p_revoke["not_yet_dispatched_authorizations"]] == [
        (auth_u["id"], "SCHEDULED_REVOCATION_PENDING")
    ]

    # Resending an immediate revocation keeps the existing future revocation (first wins)
    rev_again = svc.revoke_approval(
        tenant_id=TENANT_A, approval_id=rule["id"], revoked_by=EMP_1,
        reason="立即撤回", effective_at="2026-12-01T01:10:00Z", created_at="2026-12-01T01:10:00Z",
    )
    assert rev_again["resent"] is True
    assert rev_again["revocation"]["effective_at"] == future_at

    # Once effective_at passes, revocation moves to revocation and scheduled_revocation clears
    after = svc.get_standing_rule(tenant_id=TENANT_A, approval_id=rule["id"], actor=EMP_1, now="2026-12-10T00:00:00Z")
    assert after["status"] == "REVOKED"
    assert after["revocation"]["id"] == rev["revocation"]["id"]
    assert after["scheduled_revocation"] is None


def test_preview_marks_expired_undispatched_authorizations_consistently():
    svc, _repo, authority = _new_env()
    _d1, rule_1 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=5)
    auth_expired = _issue_for_work(
        svc, authority, work_id=WORK_1, root_key="refund:exp-undisp",
        auth_expiry="2026-12-01T01:30:00Z",
    )
    auth_valid = _issue_for_work(
        svc, authority, work_id=WORK_2, root_key="refund:valid-undisp",
        auth_expiry="2026-12-01T05:00:00Z",
    )
    auth_dispatched = _issue_for_work(
        svc, authority, work_id=WORK_3, root_key="refund:exp-disp",
        auth_expiry="2026-12-01T01:30:00Z",
    )
    assert auth_expired is not None and auth_valid is not None and auth_dispatched is not None
    for auth, root_key in (
        (auth_expired, "refund:exp-undisp"),
        (auth_valid, "refund:valid-undisp"),
        (auth_dispatched, "refund:exp-disp"),
    ):
        svc.consume_authorization_use(
            tenant_id=TENANT_A,
            authorization_id=auth["id"],
            root_task_id=_ref(TENANT_A, _uid()),
            root_business_key=root_key,
            request_hash="f" * 64,
            used_at="2026-12-01T01:05:00Z",
            now="2026-12-01T01:05:00Z",
        )
    svc.mark_dispatched(
        tenant_id=TENANT_A, authorization_id=auth_dispatched["id"], now="2026-12-01T01:10:00Z"
    )

    def _outcomes(res: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
        return (
            {a["authorization_id"]: a["outcome"] for a in res["not_yet_dispatched_authorizations"]},
            {a["authorization_id"]: a["outcome"] for a in res["dispatched_authorizations"]},
        )

    # Check both exact boundary (01:30) and strictly after (03:00)
    for check_now in ("2026-12-01T01:30:00Z", "2026-12-01T03:00:00Z"):
        p_create = svc.preview_standing_rule_impact(
            tenant_id=TENANT_A, action="CREATE",
            candidate_payload=_make_rule_payload(policy_version="returns-v1"),
            actor=EMP_1, now=check_now,
        )
        undisp, disp = _outcomes(p_create)
        assert undisp == {
            auth_expired["id"]: "AUTHORIZATION_EXPIRED",
            auth_valid["id"]: "NOT_YET_DISPATCHED_BLOCKED_BY_CONFLICT",
        }
        assert disp == {auth_dispatched["id"]: "DISPATCHED_PROCEEDS_TO_RECONCILIATION"}

        for action in ("PAUSE", "REVOKE"):
            p_self = svc.preview_standing_rule_impact(
                tenant_id=TENANT_A, action=action, approval_id=rule_1["id"],
                actor=EMP_1, now=check_now,
            )
            undisp, disp = _outcomes(p_self)
            assert undisp == {
                auth_expired["id"]: "AUTHORIZATION_EXPIRED",
                auth_valid["id"]: "NOT_YET_DISPATCHED_BLOCKED",
            }
            assert disp == {auth_dispatched["id"]: "DISPATCHED_PROCEEDS_TO_RECONCILIATION"}

    _d2, rule_2 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    for action in ("PAUSE", "REVOKE"):
        p_peer = svc.preview_standing_rule_impact(
            tenant_id=TENANT_A, action=action, approval_id=rule_2["id"],
            actor=EMP_1, now="2026-12-01T03:00:00Z",
        )
        undisp, disp = _outcomes(p_peer)
        assert undisp == {
            auth_expired["id"]: "AUTHORIZATION_EXPIRED",
            auth_valid["id"]: "NOT_YET_DISPATCHED_UNBLOCKED",
        }
        assert disp == {auth_dispatched["id"]: "DISPATCHED_PROCEEDS_TO_RECONCILIATION"}

    # Actual pause of rule_2 confirms expired auth fails with AUTHORIZATION_STALE while valid succeeds
    svc.pause_standing_rule(
        tenant_id=TENANT_A, approval_id=rule_2["id"], paused_by=EMP_1,
        reason="解衝突驗證過期授權", expected_sequence=0, idempotency_key="p-exp-r2",
        now="2026-12-01T03:00:00Z",
    )
    with pytest.raises(AuthorizationError) as exc:
        svc.mark_dispatched(
            tenant_id=TENANT_A, authorization_id=auth_expired["id"], now="2026-12-01T03:00:00Z"
        )
    assert exc.value.code == "AUTHORIZATION_STALE"
    svc.precheck_before_dispatch(
        tenant_id=TENANT_A, authorization_id=auth_valid["id"], now="2026-12-01T03:00:00Z"
    )

    # RESUME preview of rule_1 without conflict
    svc.pause_standing_rule(
        tenant_id=TENANT_A, approval_id=rule_1["id"], paused_by=EMP_1,
        reason="暫停規則1", expected_sequence=0, idempotency_key="p-exp-r1",
        now="2026-12-01T03:05:00Z",
    )
    p_resume = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="RESUME", approval_id=rule_1["id"],
        expected_policy_version="returns-v1", actor=EMP_1, now="2026-12-01T03:10:00Z",
    )
    undisp, disp = _outcomes(p_resume)
    assert undisp == {
        auth_expired["id"]: "AUTHORIZATION_EXPIRED",
        auth_valid["id"]: "ELIGIBLE_ON_RESUME",
    }
    assert disp == {auth_dispatched["id"]: "DISPATCHED_PROCEEDS_TO_RECONCILIATION"}

    # RESUME preview of rule_1 when a conflicting rule_3 is active (including peer's expired auth)
    _d3, _rule_3 = _create_and_approve_rule(svc, policy_version="returns-v1", max_uses=3)
    p_resume_conflict = svc.preview_standing_rule_impact(
        tenant_id=TENANT_A, action="RESUME", approval_id=rule_1["id"],
        expected_policy_version="returns-v1", actor=EMP_1, now="2026-12-01T03:10:00Z",
    )
    undisp, disp = _outcomes(p_resume_conflict)
    assert undisp == {
        auth_expired["id"]: "AUTHORIZATION_EXPIRED",
        auth_valid["id"]: "REMAINS_BLOCKED_BY_CONFLICT",
    }
    assert disp == {auth_dispatched["id"]: "DISPATCHED_PROCEEDS_TO_RECONCILIATION"}


def test_create_preview_validates_decision_request_schema():
    svc, _repo, _authority = _new_env()
    base = _make_rule_payload(policy_version="returns-v1")
    for mut in (
        lambda p: p.__setitem__("work_id", "work-1"),
        lambda p: p.__setitem__("work_id", {"tenant_id": TENANT_A, "id": "not-a-uuid"}),
        lambda p: p.__setitem__("target_revision", None),
        lambda p: p.__setitem__("target_revision", 0),
    ):
        cand = deepcopy(base)
        mut(cand)
        with pytest.raises(ContractShapeError):
            svc.preview_standing_rule_impact(
                tenant_id=TENANT_A, action="CREATE", candidate_payload=cand,
                actor=EMP_1, now="2026-12-01T01:10:00Z",
            )
