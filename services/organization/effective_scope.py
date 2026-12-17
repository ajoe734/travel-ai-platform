"""當次據點範圍。呼叫端每次從可信來源重新取得授權與選取狀態。"""
from dataclasses import dataclass
from enum import Enum

from services.authorization.errors import authorization_scope_mismatch, authorization_stale


class ResourceKind(Enum):
    DRAFT = "draft"
    QUERY = "query"
    FILE = "file"
    NOTIFICATION = "notification"
    TOOL_ACCOUNT = "tool_account"


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    org_id: str
    actor_id: str


@dataclass(frozen=True)
class Scope:
    principal: Principal
    revision: int
    location_ids: frozenset[str]


@dataclass(frozen=True)
class Resource:
    kind: ResourceKind
    scope: Scope
    location_id: str
    resource_id: str


def _identifier(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def effective_scope(grants: Scope, selection: Scope) -> Scope:
    """revision 是可信端當次範圍版本，選取只能縮小可用集合。"""
    principal = grants.principal
    if principal != selection.principal or not all(
        _identifier(key) for key in (principal.tenant_id, principal.org_id, principal.actor_id)
    ):
        raise authorization_scope_mismatch("身分或組織不符")
    for scope in (grants, selection):
        if type(scope.revision) is not int or scope.revision < 1 or scope.revision != grants.revision:
            raise authorization_stale("範圍版本失效")
        if not isinstance(scope.location_ids, frozenset) or not all(map(_identifier, scope.location_ids)):
            raise authorization_scope_mismatch("據點集合無效")
    locations = grants.location_ids & selection.location_ids
    if not locations:
        raise authorization_scope_mismatch("無可用據點")
    return Scope(principal, grants.revision, locations)


def resolve_resource(grants: Scope, selection: Scope, kind: ResourceKind, resource: Resource) -> str:
    """只解析由可信儲存層綁定範圍的資源。"""
    current = effective_scope(grants, selection)
    if resource.scope != current:
        raise authorization_stale("資源所屬範圍已失效")
    if (not isinstance(kind, ResourceKind) or resource.kind != kind
            or not _identifier(resource.resource_id) or resource.location_id not in current.location_ids):
        raise authorization_scope_mismatch("資源範圍不符")
    return resource.resource_id
