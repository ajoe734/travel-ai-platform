from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, call
from uuid import uuid4

import pytest

from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.organization import context, support
from services.organization.effective_scope import (
    Principal, Resource, ResourceKind, Scope, effective_scope, resolve_resource,
)

OWNER = Scope(Principal("tenant", "org", "owner"), 1, frozenset({"A", "B"}))
A = replace(OWNER, location_ids=frozenset({"A"}))
B = replace(OWNER, location_ids=frozenset({"B"}))


@pytest.mark.parametrize("kind", ResourceKind)
def test_switch_store(kind):
    old = Resource(kind, effective_scope(OWNER, A), "A", "old")
    assert resolve_resource(OWNER, A, kind, old) == "old"
    with pytest.raises(AuthorizationError, match="AUTHORIZATION_STALE"):
        resolve_resource(OWNER, B, kind, old)
    fresh = Resource(kind, effective_scope(OWNER, B), "B", "new")
    assert resolve_resource(OWNER, B, kind, fresh) == "new"


def test_aggregate_only_permitted_locations():
    assert effective_scope(OWNER, OWNER).location_ids == {"A", "B"}
    support = replace(A, principal=replace(A.principal, actor_id="support"))
    requested = replace(OWNER, principal=support.principal)
    assert effective_scope(support, requested).location_ids == {"A"}
    with pytest.raises(AuthorizationError):
        effective_scope(support, replace(B, principal=support.principal))


@pytest.mark.parametrize("field", ["tenant_id", "org_id", "actor_id"])
def test_foreign_selection_and_resource(field):
    foreign = replace(A, principal=replace(A.principal, **{field: "other"}))
    with pytest.raises(AuthorizationError):
        effective_scope(OWNER, foreign)
    with pytest.raises(AuthorizationError):
        resolve_resource(OWNER, A, ResourceKind.FILE, Resource(ResourceKind.FILE, foreign, "A", "file"))


@pytest.mark.parametrize("invalid", [frozenset(), frozenset({" "}), {"A"}, "AB", None])
def test_no_fallback(invalid):
    bad = replace(A, location_ids=invalid)
    with pytest.raises(AuthorizationError):
        effective_scope(bad, OWNER)
    with pytest.raises(AuthorizationError):
        effective_scope(OWNER, bad)


@pytest.mark.parametrize("kind", ResourceKind)
def test_revocation_and_switch_back(kind):
    old = Resource(kind, OWNER, "A", "aggregate")
    assert resolve_resource(OWNER, OWNER, kind, old) == "aggregate"
    assert effective_scope(A, OWNER) == A
    with pytest.raises(AuthorizationError):
        resolve_resource(A, OWNER, kind, old)
    with pytest.raises(AuthorizationError):
        resolve_resource(replace(A, location_ids=frozenset()), OWNER, kind, old)
    renewed = replace(OWNER, revision=3)
    with pytest.raises(AuthorizationError, match="AUTHORIZATION_STALE"):
        effective_scope(renewed, OWNER)
    with pytest.raises(AuthorizationError, match="AUTHORIZATION_STALE"):
        resolve_resource(renewed, renewed, kind, old)


def test_resource_location_and_kind():
    file = Resource(ResourceKind.FILE, A, "B", "file")
    with pytest.raises(AuthorizationError):
        resolve_resource(OWNER, A, ResourceKind.FILE, file)
    with pytest.raises(AuthorizationError):
        resolve_resource(OWNER, A, ResourceKind.TOOL_ACCOUNT, replace(file, location_id="A"))


def test_recover_members_without_active_execution_grant(monkeypatch):
    conn = Mock()
    conn.execute.side_effect = [Mock(), [
        ("downgraded", "VIEWER", None, True),
        ("expired", "OPERATOR", None, False),
        ("revoked", "MANAGER", None, False),
        ("revoked", "VIEWER", None, True),
        ("manager", "OPERATOR", None, False),
        ("manager", "MANAGER", None, True),
        ("operator", "VIEWER", None, True),
        ("operator", "OPERATOR", None, True),
    ]]
    manager = context.ExecutionContext(conn, A, "MANAGER")
    taken = []

    def fake_take(ctx, target):
        taken.append(target)
        return [target]

    monkeypatch.setattr(context, "_take_pending", fake_take)
    assert context.recover_expired(manager) == ["downgraded", "expired", "revoked"]
    assert taken == ["downgraded", "expired", "revoked"]
    for role in ("VIEWER", "OPERATOR"):
        with pytest.raises(PermissionError):
            context.recover_expired(replace(manager, role=role))
    stale_conn = Mock()
    stale_conn.execute.return_value.fetchone.return_value = None
    with pytest.raises(PermissionError):
        context.recover_expired(context.ExecutionContext(stale_conn, A, "MANAGER"))
    with pytest.raises(PermissionError):
        context.recover_expired(context.ExecutionContext(None, A, "MANAGER"))
    assert taken == ["downgraded", "expired", "revoked"]


@pytest.fixture
def support_approval(monkeypatch):
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    expires = now + timedelta(hours=1)
    ctx = Mock(spec=context.ExecutionContext, tenant=str(uuid4()), actor=str(uuid4()))
    ctx.conn.execute.return_value.fetchone.side_effect = [(now,), (1,)]
    target = dict(tenant_id=ctx.tenant, id=str(uuid4()))
    item = dict(item_id="inspect", operation="support.inspect", purpose="CONNECTION_DIAGNOSTICS",
                channel="SUPPORT", account="support_test", resource_ref=target,
                resource_revision=1, expires_at=expires.isoformat())
    payload = dict(schema_version="1.0", canonicalization_version="travel-canonical-json-v1",
                   tenant_id=ctx.tenant, purpose=item["purpose"], data_purpose=item["purpose"],
                   target_type="SOURCE_ACCOUNT", target_id=target, target_revision=1,
                   work_id=dict(tenant_id=ctx.tenant, id=str(uuid4())), work_revision=1, owner_revision=0,
                   root_business_key="support:" + str(uuid4()), operation=item["operation"],
                   service_or_policy_version="support-v1", expires_at=item["expires_at"],
                   manifest_items=[item], customer_impact="僅連線診斷", required_consent_refs=[],
                   approval_option_id="approve", subject=dict(actor_kind="EMPLOYEE", actor_id=str(uuid4())))
    record = dict(tenant_id=ctx.tenant, id=str(uuid4()), decision_id=str(uuid4()), reviewed_revision=1,
                  approved_by=dict(actor_kind="EMPLOYEE", actor_id=ctx.actor), verified_actor_ref="identity:1",
                  approved_payload=payload, policy_version="support-v1", payload_hash=payload_hash(payload),
                  canonicalization_version=payload["canonicalization_version"], scope_manifest=[item],
                  approved_at=now, expires_at=expires, confirmation_evidence=None, created_at=now)
    approvals = Mock(spec=support.approvals)
    monkeypatch.setattr(support, "approvals", approvals)
    approvals.approval_is_effective.return_value = True
    approvals.get_approval_record.return_value = record
    approvals.get_decision_request.return_value = dict(
        id=record["decision_id"], revision=1, decision_type="SUPPORT_ACCESS", status="APPROVED",
        display_payload=payload, payload_hash=record["payload_hash"], selected_option_id="approve", expires_at=expires)
    return ctx, approvals, record


@pytest.mark.parametrize("missing,reason", [
    pytest.param("approval", "支援批准失效", id="missing-approval"),
    pytest.param("decision", "批准內容不符", id="missing-decision"),
])
def test_missing_support_approval_or_decision_never_issues_ticket(support_approval, missing, reason):
    ctx, approvals, record = support_approval
    args = dict(tenant_id=ctx.tenant, approval_id=record["id"])
    expected = [
        call.approval_is_effective(ctx.conn, **args, now=record["approved_at"].isoformat()),
        call.get_approval_record(ctx.conn, **args),
    ]
    if missing == "approval":
        approvals.get_approval_record.return_value = None
    else:
        approvals.get_decision_request.return_value = None
        expected.append(call.get_decision_request(ctx.conn, tenant_id=ctx.tenant, decision_id=record["decision_id"]))

    with pytest.raises(PermissionError, match=reason):
        support.authorize_support(ctx, record["id"])
    ctx.require.assert_called_once_with("MANAGER")
    assert approvals.mock_calls == expected
    ctx.conn.execute.assert_called_once_with("SELECT clock_timestamp()")
    ctx.audit.assert_not_called()


def test_complete_support_approval_issues_ticket_and_audits(support_approval):
    ctx, _, record = support_approval
    support.authorize_support(ctx, record["id"])
    payload = record["approved_payload"]
    actor, account = payload["subject"]["actor_id"], payload["target_id"]["id"]
    statement, params = ctx.conn.execute.call_args.args
    assert statement.startswith("INSERT INTO support_ticket ")
    assert params == (ctx.tenant, record["id"], actor, "support_test", account, record["expires_at"])
    ctx.audit.assert_called_once_with("AUTHORIZE", record["id"], account=account, actor=actor,
                                      expires=payload["expires_at"])
