"""正式 app_role、工作歸屬、原單與旅客會話授權，僅登入與商家資料為合成。"""
from dataclasses import replace

import pytest

from db.repository import db, full_v1, work_repository
from db.repository.full_v1 import thread_scope
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.threads import create_application
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_authorization.test_identity_link_reader import _prepared, ref, scenario, uid


def grant_for_work(conn, link, binding, *, work, resource, purpose):
    """同一位旅客另行授權指定工作、用途及原單。版本取自該次交易。"""
    tenant = binding["tenant_id"]
    current = dict(link, identity_grant=ref(tenant, uid()), purpose=purpose, resource=ref(tenant, resource),
                   challenge=dict(link["challenge"], challenge=ref(tenant, uid())))
    thread_scope.issue_grant(conn, current, session_id=binding["session"]["id"])
    row = work_repository.get_work(conn, tenant_id=tenant, work_id=work)
    assert row["principal"] == {"actor_kind": "CUSTOMER", "actor_id": binding["subject"]["id"]}
    return dict(binding, purpose=purpose, work=ref(tenant, work), work_revision=row["revision"],
                identity_grant=current["identity_grant"], resource=current["resource"])


@pytest.mark.parametrize("has_order", [True, False])
def test_traveler_work_needs_current_grant_for_this_store_and_principal(conn, scenario, app_database_url, has_order):
    actor, north, south = scenario
    tenant = north["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        link, binding = _prepared(conn, north)
        customer = dict(actor_kind="CUSTOMER", actor_id=binding["subject"]["id"])
        work_id = binding["work"]["id"]
        work_repository.create_work(conn, tenant_id=tenant, work_id=work_id, case_id=north["case"],
            work_type="BOOKING", objective="商家內部資料", completion_contract_version="v1",
            completion_conditions=[], principal=customer)
        if has_order:
            work_repository.create_work_context(conn, tenant_id=tenant, context_id=uid(),
                work_id=work_id, ref_kind="ORDER", target_id=north["order"], purpose="原訂單")

    session_id = binding["session"]["id"]
    session = AuthenticatedContext(tenant, customer, "TRAVELER", frozenset({"traveler:work:read"}),
                                   session_id=session_id)
    sessions = StaticSessionResolver(dict(
        guest=session, other=replace(session, actor=dict(customer, actor_id=uid())),
        south=replace(session, tenant_id=south["store"]), switched=replace(session, session_id=uid())))
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    app = create_application(sessions=sessions, repository=repo, threads=None, environment="MOCK",
                             traveler_binding=lambda *_, purpose: binding if purpose == "traveler:work:read" else None, connector=OtaDelayedPublicationMock())
    path = "/v1/traveler/works/" + work_id
    # 原 BOOK 權限不能讀取旅客工作，單改目錄上的用途也不行。
    assert _call(app, path, "guest")[0] == 403
    binding.update(purpose="traveler:work:read", resource=ref(tenant, north["order"] if has_order else work_id))
    assert _call(app, path, "guest")[0] == 403
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        binding = grant_for_work(conn, link, binding, work=work_id, resource=binding["resource"]["id"],
                                 purpose="traveler:work:read")

    assert _call(app, path, "guest") == (200, dict(status="RUNNING", next_step="請依通知接續",
                                                   order_ref=north["order"] if has_order else None))
    assert _call(app, path, "other")[0] == 404
    assert _call(app, path, "south")[0] == 404
    assert _call(app, path, "switched")[0] == 403
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        full_v1.append_identity(conn, dict(link["identity"], status="REVOKED", revision=2,
                                           revocation=ref(tenant, uid())), case_id=north["case"])
    assert _call(app, path, "guest")[0] == 403
