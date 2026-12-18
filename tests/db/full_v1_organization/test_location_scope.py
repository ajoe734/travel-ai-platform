"""合成據點綁定搭配正式 case_record RLS，重用同一 app_role 連線。"""
from db.repository import case_repository, db
from services.organization.effective_scope import (
    Principal, Resource, ResourceKind, Scope, resolve_resource,
)


def test_location_query_cannot_cross_tenant(conn, tenant_a, tenant_b, case_factory):
    cases = {tenant: case_factory(tenant) for tenant in (tenant_a, tenant_b)}
    for tenant, other in ((tenant_a, tenant_b), (tenant_b, tenant_a)):
        scope = Scope(Principal(tenant, "org", "owner"), 1, frozenset({"A"}))
        query = Resource(ResourceKind.QUERY, scope, "A", cases[tenant])
        case_id = resolve_resource(scope, scope, ResourceKind.QUERY, query)
        with db.tenant_transaction(conn, scope.principal.tenant_id):
            own = case_repository.get_case(conn, tenant_id=tenant, case_id=case_id)
            assert str(own["tenant_id"]) == tenant
            assert case_repository.get_case(conn, tenant_id=other, case_id=cases[other]) is None
