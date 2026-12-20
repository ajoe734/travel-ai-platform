"""Hosted PostgreSQL only: HTTP boundary keeps RLS tenant isolation intact."""
from io import BytesIO
import json
from wsgiref.util import setup_testing_defaults

from db.repository import db
from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.db.full_v1_execution._helpers import setup_store


def _call(app, path, token):
    env = {"REQUEST_METHOD": "GET", "PATH_INFO": path, "QUERY_STRING": "",
           "CONTENT_LENGTH": "0", "wsgi.input": BytesIO()}
    setup_testing_defaults(env)
    env["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    captured = {}
    body = b"".join(app(env, lambda status, headers: captured.update(status=status, headers=dict(headers))))
    return int(captured["status"].split()[0]), json.loads(body)


def test_application_postgres_context_and_rls_work_read(admin_database_url, app_database_url):
    ctx = setup_store(admin_database_url, app_database_url)
    capability = frozenset({"workbench:read"})
    owner = {"actor_kind": "EMPLOYEE", "actor_id": ctx["actor"]}
    north = AuthenticatedContext(ctx["tenant_id"], owner, "MERCHANT_USER", capability)
    south = AuthenticatedContext(ctx["south_tenant_id"], owner, "MERCHANT_USER", capability)
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=ctx["actor"])
    app = Application(sessions=StaticSessionResolver({"north": north, "south": south}),
                      workbench=WorkbenchService(repository=repo))
    assert _call(app, "/v1/context", "north")[1]["tenant_id"] == ctx["tenant_id"]
    assert _call(app, "/v1/works", "north")[1]["view_state"] == "EMPTY"
    # The foreign UUID is a real seeded work reference, but its tenant is not visible to north.
    status, error = _call(app, f"/v1/links/work/{ctx['south']['work']}", "north")
    assert status == 404 and error["code"] == "WORK_NOT_FOUND"
