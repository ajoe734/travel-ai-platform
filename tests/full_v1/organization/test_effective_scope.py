from dataclasses import replace

import pytest

from services.authorization.errors import AuthorizationError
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
