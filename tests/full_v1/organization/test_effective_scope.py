from dataclasses import replace
from unittest.mock import Mock

import pytest

from services.authorization.errors import AuthorizationError
from services.organization import context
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
