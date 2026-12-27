"""只替代資料庫讀取和登入來源，走 WSGI、旅客投影及既有授權判定。"""
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from db.repository import work_repository
from services.application.http import AuthenticatedContext
from services.application.threads import ThreadRuntime, create_application
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.workbench.repository import PostgresWorkbenchRepository
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.authorization.test_identity_link import (
    Authority, END, NOW, OTHER_TENANT, TENANT, binding, identity_link, ref,
)


@pytest.fixture
def read(monkeypatch):
    purpose = "traveler:work:read"
    grant = Authority(dict(identity_link(), purpose=purpose))
    current = dict(binding(), purpose=purpose, environment="PRODUCTION")
    actor = dict(actor_kind="CUSTOMER", actor_id=current["subject"]["id"])
    FUTURE = "2099-12-20T00:00:00+00:00"
    session = AuthenticatedContext(TENANT, actor, "TRAVELER", frozenset({purpose}), FUTURE, current["session"]["id"])
    work = dict(tenant_id=TENANT, id=current["work"]["id"], case_id=current["case"]["id"],
                principal=actor, status="WAITING_EXTERNAL", revision=3, objective="內部資料")
    conn = Mock()
    orders = [(current["resource"]["id"],)]
    revisions = (2, 1, 1, 3)

    def sql(query, *params):
        result = Mock()
        if "FROM work_context" in query:
            result.fetchall.return_value = orders
        elif "FROM tenant" in query:
            result.fetchone.return_value = TENANT, "PRODUCTION"
        elif "FROM case_record" in query:
            result.fetchone.return_value = revisions
        else:
            pytest.fail(query)
        return result

    conn.execute.side_effect = sql
    monkeypatch.setattr(work_repository, "get_work", Mock(return_value=work))
    monkeypatch.setattr(PostgresIdentityLinkReader, "read", lambda self: grant.read())
    monkeypatch.setattr("services.conversations.identity_link.authorize_current_link",
                        lambda link, *, tenant_id, read_current: SimpleNamespace(now=NOW))
    repo = PostgresWorkbenchRepository(lambda: nullcontext(conn), actor_id="merchant-actor")
    monkeypatch.setattr(repo, "short_tx", lambda tenant: nullcontext(conn))
    sessions = SimpleNamespace(resolve=lambda auth: session if auth == "Bearer guest" else None)
    threads = ThreadRuntime(lambda: nullcontext(conn), lambda *a: True, "PRODUCTION", provider_allowed=lambda *a: True)
    connector = SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION"))
    seen = {}

    def traveler_binding(c, ctx, wid, *, purpose):
        seen.update(work=wid, purpose=purpose)
        return dict(current)

    target = create_application(
        sessions=sessions, repository=repo, connector=connector, threads=threads,
        traveler_binding=traveler_binding,
    )
    return SimpleNamespace(app=target, work=work, current=current, session=session, seen=seen,
                           grant=grant, orders=orders, set_session=lambda s: setattr(sessions, "resolve", lambda auth: s if auth == "Bearer guest" else None),
                           set_revisions=lambda r: None, sql_state={"revisions": revisions}, conn=conn)


def test_managed_traveler_projection_uses_binding_and_hides_internal_fields(read):
    status, view, _ = call(read.app, "GET", f"/v1/traveler/works/{read.work['id']}", token="guest")
    assert status == 200
    assert view == {"status": "WAITING_EXTERNAL", "order_ref": read.current["resource"]["id"], "next_step": "請依通知接續"}
    assert read.seen == {"work": read.work["id"], "purpose": "traveler:work:read"}


def test_managed_traveler_rejects_cross_tenant_wrong_principal_and_missing_session(read):
    read.set_session(replace(read.session, tenant_id=OTHER_TENANT))
    assert call(read.app, "GET", f"/v1/traveler/works/{read.work['id']}", token="guest")[0] == 404

    read.set_session(replace(read.session, actor={"actor_kind": "CUSTOMER", "actor_id": "someone-else"}))
    assert call(read.app, "GET", f"/v1/traveler/works/{read.work['id']}", token="guest")[0] == 404

    read.set_session(replace(read.session, session_id=None))
    assert call(read.app, "GET", f"/v1/traveler/works/{read.work['id']}", token="guest")[0] == 403


def test_managed_traveler_rejects_expired_revoked_and_elevated_capabilities(read):
    read.set_session(replace(read.session, expires_at="2020-01-01T00:00:00+00:00"))
    assert call(read.app, "GET", f"/v1/traveler/works/{read.work['id']}", token="guest")[0] == 401

    read.set_session(replace(read.session, capabilities=frozenset({"traveler:work:read", "workbench:read"})))
    assert call(read.app, "GET", f"/v1/traveler/works/{read.work['id']}", token="guest")[0] == 403

    read.set_session(read.session)
    assert call(read.app, "GET", f"/v1/traveler/works/{read.work['id']}?extra=1", token="guest")[0] == 400


def test_managed_traveler_rejects_ambiguous_or_missing_order_binding(read):
    read.orders.append((ref(99)["id"],))
    assert call(read.app, "GET", f"/v1/traveler/works/{read.work['id']}", token="guest")[0] == 403
