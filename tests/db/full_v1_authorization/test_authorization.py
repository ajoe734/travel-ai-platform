"""使用正式 migration、app_role、兩個獨立連線。只替代外部身分與證據來源。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest

from db.repository import db, execution_repository
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.policy import target_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService


def uid():
    return str(uuid4())


class Sources:
    active = True
    evidence = None

    def permits(self, tenant, actor, action, verified_ref, resource_id):
        if action == "execute":
            return actor["actor_kind"] == "AI_AGENT"
        return self.active and actor == self.employee

    def current(self, tenant, work_id, root):
        return deepcopy(self.payload)

    def confirmation(self, tenant, evidence_ref):
        return self.evidence if evidence_ref == "trusted:1" else None


@pytest.fixture
def scenario(conn, tenant_a, case_factory, work_factory):
    t = tenant_a
    case = case_factory(t)
    work = work_factory(t, case)
    now = datetime.now(timezone.utc)
    expiry = (now + timedelta(hours=1)).isoformat()
    src = Sources()
    src.employee = dict(actor_kind="EMPLOYEE", actor_id=uid())
    target = ref(t, uid())
    item = dict(item_id="return", operation="refund.create", purpose="REFUND", channel="psp",
                account="original", resource_ref=target, resource_revision=1, expires_at=expiry,
                amount=dict(amount_minor_units="90", currency="TWD", currency_scale_ref="v1"))
    p = src.payload = dict(schema_version="1.0", canonicalization_version="travel-canonical-json-v1",
        tenant_id=t, purpose="REFUND", target_type="ORDER", target_id=target, target_revision=1,
        work_id=ref(t, work), work_revision=1, owner_revision=0, root_business_key="refund:" + uid(),
        operation="refund.create", service_or_policy_version="returns-v1", expires_at=expiry,
        data_purpose="original payment", manifest_items=[item], customer_impact="原路退款",
        required_consent_refs=[], approval_option_id="approve", subject=dict(actor_kind="CUSTOMER", actor_id=uid()))
    src.evidence = dict(tenant_id=t, case_id=ref(t, case), subject=p["subject"], target_type="ORDER",
        target_id=target["id"], target_revision=1, target_hash=target_hash(p), purpose="REFUND",
        confirmation_nonce_id=uid(), evidence_ref="trusted:1", issued_at=now.isoformat(),
        expires_at=expiry, method="VOICE_CONFIRMATION", response="EXPLICIT_ACCEPT",
        readback_hash=target_hash(p), utterance_ref="protected:1")
    src.svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=t, authority=src))
    src.issue = dict(tenant_id=t, work_id=p["work_id"], root_business_key=p["root_business_key"],
                     capabilities=[p["operation"]], manifest=[item], now=now.isoformat(), issued_at=now.isoformat())
    return src


def approve(src, *, grant):
    p = deepcopy(src.payload)
    t = p["tenant_id"]
    if grant:
        p.update(max_uses=2, principal_kind="AI_AGENT", required_consent_refs=[],
                 root_business_key="policy:" + uid())
        p["manifest_items"][0]["amount"]["amount_minor_units"] = "100"
    d, nonce = src.svc.create_decision(tenant_id=t, work_id=p["work_id"],
        decision_type="AUTHORITY_GRANT" if grant else "REFUND_APPROVAL",
        options=[dict(option_id="approve", description="批准")], display_payload=p, target_revision=1,
        expires_at=p["expires_at"], requested_role="EMPLOYEE", created_at=src.issue["now"])
    args = dict(tenant_id=t, decision_id=d["id"], expected_revision=1, selected_option_id="approve",
        nonce_id=nonce, approved_by=src.employee, verified_actor_ref="identity:1", scope_manifest=p["manifest_items"],
        approved_at=src.issue["now"], idempotency_key=uid())
    with pytest.raises(AuthorizationError):
        src.svc.approve_decision(**dict(args, expected_revision=2))
    with pytest.raises(AuthorizationError):
        src.svc.approve_decision(**dict(args, nonce_id=uid()))
    with pytest.raises(AuthorizationError):
        src.svc.approve_decision(**dict(args, scope_manifest=[dict(p["manifest_items"][0], account="other")]))
    approval = src.svc.approve_decision(**args)
    assert src.svc.approve_decision(**args)["id"] == approval["id"]
    return approval["id"]


def consent(src):
    t = src.payload["tenant_id"]
    c = src.svc.record_customer_consent(tenant_id=t, evidence_ref="trusted:1")
    src.issue["consent_refs"] = src.payload["required_consent_refs"] = [ref(t, c["id"])]


@pytest.mark.parametrize("grant", [False, True])
def test_competing_use_and_revocation(conn, app_database_url, tenant_a, tenant_b, scenario, grant):
    src = scenario
    t, p = tenant_a, src.payload
    consent(src)
    key = approve(src, grant=grant)
    if grant:
        issue = src.svc.try_issue_policy_covered_authorization
        with pytest.raises(AuthorizationError):
            issue(**dict(src.issue, consent_refs=[]))
    else:
        issue = src.svc.issue_execution_authorization
        src.issue["approval_refs"] = [ref(t, key)]
    with pytest.raises(AuthorizationError):
        issue(**dict(src.issue, tenant_id=tenant_b))
    for change in (dict(resource_ref=ref(t, uid())), dict(account="different"), dict(resource_revision=2)):
        with pytest.raises(AuthorizationError):
            issue(**dict(src.issue, manifest=[dict(p["manifest_items"][0], **change)]))
    auth = issue(**src.issue)
    assert bool(auth.get("grant_refs")) == grant
    assert bool(auth.get("approval_refs")) != grant
    assert issue(**src.issue)["id"] == auth["id"]
    with db.tenant_transaction(conn, t):
        task = execution_repository.create_execution_task(conn, tenant_id=t, task_id=uid(),
            work_id=p["work_id"]["id"], kind="ACTION", operation=p["operation"], business_key=p["root_business_key"],
            request_hash=payload_hash(p), request_snapshot=p, postcondition_version="v1", postcondition={})
    gate = dict(tenant_id=t, authorization_id=auth["id"], now="2000-01-01T00:00:00Z")
    args = dict(gate, root_task_id=ref(t, task["id"]), root_business_key=p["root_business_key"],
                request_hash=payload_hash(p), used_at=src.issue["now"])
    with pytest.raises(AuthorizationError):
        src.svc.precheck_before_dispatch(**gate)
    with pytest.raises(AuthorizationError):
        src.svc.consume_authorization_use(**dict(args, request_hash="0" * 64))
    barrier = Barrier(2)

    def compete(_):
        with db.connect(app_database_url) as worker:
            service = AuthorizationService(PostgresAuthorizationRepository(worker, tenant_id=t, authority=src))
            barrier.wait(timeout=10)
            return service.consume_authorization_use(**args)["id"]

    with ThreadPoolExecutor(2) as workers:
        ids = list(workers.map(compete, range(2)))
    assert ids[0] == ids[1]
    with db.connect(app_database_url) as fresh:
        with db.tenant_transaction(fresh, t):
            repo = PostgresAuthorizationRepository(fresh, tenant_id=t, authority=src)
            assert repo.get_authorization_use(t, auth["id"])["id"] == ids[0]
            assert execution_repository.get_execution_task(fresh, tenant_id=t, task_id=task["id"])["authorization_use_id"] == ids[0]
    with pytest.raises(AuthorizationError):
        src.svc.consume_authorization_use(**dict(args, root_task_id=ref(t, uid())))
    src.svc.precheck_before_dispatch(**gate)
    src.active = False
    with pytest.raises(AuthorizationError):
        src.svc.precheck_before_dispatch(**gate)
    src.active = True
    p["target_revision"] += 1
    with pytest.raises(AuthorizationError):
        src.svc.mark_dispatched(**gate)
    p["target_revision"] -= 1
    src.svc.mark_dispatched(**gate)
    revoke = dict(tenant_id=t, approval_id=key, revoked_by=src.employee, reason="撤回",
                  effective_at=src.issue["now"], created_at=src.issue["now"])
    result = src.svc.revoke_approval(**revoke)
    assert result["affected_authorizations"][0]["outcome"] == "DISPATCHED_PROCEEDS_TO_RECONCILIATION"
    assert src.svc.revoke_approval(**revoke)["resent"]
    with pytest.raises(AuthorizationError):
        src.svc.precheck_before_dispatch(**gate)
    with pytest.raises(AuthorizationError):
        src.svc.consume_authorization_use(**args)


def test_consent_and_policy_limits(scenario):
    src = scenario
    t = src.payload["tenant_id"]
    approve(src, grant=True)
    for method in ("OAUTH", "MODEL", "SILENCE"):
        src.evidence["method"] = method
        with pytest.raises(AuthorizationError):
            src.svc.record_customer_consent(tenant_id=t, evidence_ref="trusted:1")
    src.evidence["method"] = "TEXT_CONFIRMATION"
    consent(src)
    src.payload["manifest_items"][0]["amount"]["amount_minor_units"] = "101"
    assert src.svc.try_issue_policy_covered_authorization(**src.issue) is None
    src.payload["manifest_items"][0]["amount"]["amount_minor_units"] = "80"
    with pytest.raises(AuthorizationError):
        src.svc.try_issue_policy_covered_authorization(**src.issue)


def test_policy_reusable_for_two_works_only(scenario, work_factory):
    src = scenario
    p = src.payload
    t = p["tenant_id"]
    approve(src, grant=True)
    original = None
    for n in range(3):
        work = ref(t, work_factory(t, src.evidence["case_id"]["id"]))
        root = "refund:" + uid()
        p.update(work_id=work, root_business_key=root)
        src.issue.update(work_id=work, root_business_key=root)
        src.evidence.update(target_hash=target_hash(p), readback_hash=target_hash(p), confirmation_nonce_id=uid())
        consent(src)
        result = src.svc.try_issue_policy_covered_authorization(**src.issue)
        if n == 2:
            assert result is None
        else:
            assert result["id"] != original
            original = result["id"]
            assert src.svc.try_issue_policy_covered_authorization(**src.issue)["id"] == original


def test_group_requires_covered_child(scenario, conn):
    src = scenario
    p = src.payload
    t, work = p["tenant_id"], p["work_id"]["id"]
    consent(src)
    approval = approve(src, grant=False)
    auth = src.svc.issue_execution_authorization(**src.issue, approval_refs=[ref(t, approval)])
    gate = dict(tenant_id=t, authorization_id=auth["id"], now=src.issue["now"])

    def task(kind, snapshot, parent=None):
        with db.tenant_transaction(conn, t):
            result = execution_repository.create_execution_task(conn, tenant_id=t, task_id=uid(),
                work_id=work, kind=kind, operation=p["operation"], parent_task_id=parent,
                business_key=p["root_business_key"] if parent is None else "child:" + uid(),
                request_hash=payload_hash(snapshot), request_snapshot=snapshot,
                postcondition_version="v1", postcondition={})
            return ref(t, result["id"])

    root = task("GROUP", p)
    src.svc.consume_authorization_use(**gate, root_task_id=root, root_business_key=p["root_business_key"],
                                      request_hash=payload_hash(p), used_at=src.issue["now"])
    with pytest.raises(AuthorizationError):
        src.svc.mark_dispatched(**gate)
    item = p["manifest_items"][0]
    wrong = task("ACTION", dict(item, account="other"), root["id"])
    with pytest.raises(AuthorizationError):
        src.svc.mark_dispatched(**gate, child_task_id=wrong)
    child = task("ACTION", item, root["id"])
    src.svc.precheck_before_dispatch(**gate, child_task_id=child)
    src.svc.mark_dispatched(**gate, child_task_id=child)
    with pytest.raises(AuthorizationError):
        src.svc.mark_dispatched(**gate, child_task_id=task("ACTION", item, root["id"]))


def test_approval_time_window(scenario):
    src = scenario
    p = src.payload
    consent(src)
    approval = approve(src, grant=False)
    args = dict(tenant_id=p["tenant_id"], approval_id=approval)
    assert not src.svc.is_approval_effective(**args, at="2000-01-01T00:00:00Z")
    assert not src.svc.is_approval_effective(**args, at=p["expires_at"])
    assert src.svc.is_approval_effective(**args, at=datetime.now(timezone.utc).isoformat())


def test_reject_stale_and_replayed_evidence(scenario):
    src = scenario
    t = src.payload["tenant_id"]
    src.evidence["method"] = "TEXT_CONFIRMATION"
    consent(src)
    first = src.issue["consent_refs"]
    consent(src)
    assert src.issue["consent_refs"] == first
    src.evidence["subject"] = dict(actor_kind="CUSTOMER", actor_id=uid())
    with pytest.raises(AuthorizationError):
        consent(src)


def test_conflicting_grants_and_explicit_grant_do_not_bypass_policy(scenario):
    src = scenario
    t = src.payload["tenant_id"]
    consent(src)
    key = approve(src, grant=True)
    approve(src, grant=True)
    assert src.svc.try_issue_policy_covered_authorization(**src.issue) is None
    with pytest.raises(AuthorizationError):
        src.svc.issue_execution_authorization(**src.issue, grant_refs=[ref(t, key)])
    with pytest.raises(AuthorizationError):
        src.svc.issue_execution_authorization(**src.issue, approval_refs=[ref(t, key)])


def test_paused_standing_rule_blocks_use_and_dispatch_until_resumed(conn, tenant_a, scenario):
    src = scenario
    t, p = tenant_a, src.payload
    consent(src)
    key = approve(src, grant=True)
    auth = src.svc.try_issue_policy_covered_authorization(**src.issue)
    assert auth is not None
    with db.tenant_transaction(conn, t):
        task = execution_repository.create_execution_task(
            conn, tenant_id=t, task_id=uid(), work_id=p["work_id"]["id"],
            kind="ACTION", operation=p["operation"], business_key=p["root_business_key"],
            request_hash=payload_hash(p), request_snapshot=p, postcondition_version="v1", postcondition={},
        )
    gate = dict(tenant_id=t, authorization_id=auth["id"], now=src.issue["now"])
    use_args = dict(gate, root_task_id=ref(t, task["id"]), root_business_key=p["root_business_key"],
                    request_hash=payload_hash(p), used_at=src.issue["now"])

    paused = src.svc.pause_standing_rule(
        tenant_id=t, approval_id=key, paused_by=src.employee, reason="暫停檢查",
        expected_sequence=0, idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    assert paused["status"] == "PAUSED"
    assert paused["affected_authorizations"] == [
        {"authorization_id": auth["id"], "outcome": "NOT_YET_DISPATCHED_BLOCKED"}
    ]
    assert not src.svc.is_approval_effective(tenant_id=t, approval_id=key, at=datetime.now(timezone.utc).isoformat())
    with pytest.raises(AuthorizationError) as exc:
        src.svc.consume_authorization_use(**use_args)
    assert exc.value.code == "AUTHORIZATION_REVOKED"
    with pytest.raises(AuthorizationError) as exc:
        src.svc.precheck_before_dispatch(**gate)
    assert exc.value.code == "AUTHORIZATION_REVOKED"
    with pytest.raises(AuthorizationError) as exc:
        src.svc.mark_dispatched(**gate)
    assert exc.value.code == "AUTHORIZATION_REVOKED"

    resumed = src.svc.resume_standing_rule(
        tenant_id=t, approval_id=key, resumed_by=src.employee, reason="恢復執行",
        expected_sequence=1, expected_policy_version="returns-v1",
        idempotency_key=uid(), verified_actor_ref="identity:1",
    )
    assert resumed["status"] == "ACTIVE"
    src.svc.consume_authorization_use(**use_args)
    src.svc.precheck_before_dispatch(**gate)
    src.svc.mark_dispatched(**gate)
