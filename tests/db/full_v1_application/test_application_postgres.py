"""Hosted PostgreSQL only: HTTP boundary keeps RLS tenant isolation intact."""
from io import BytesIO
import json
import uuid

import psycopg
import pytest
from wsgiref.util import setup_testing_defaults

from db.repository import db
from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.db.full_v1_execution._helpers import create_store_case, setup_store


def _call(app, path, token, *, method="GET", body=None, headers=None):
    raw = b"" if body is None else json.dumps(body).encode()
    pathname, _, query = path.partition("?")
    env = {"REQUEST_METHOD": method, "PATH_INFO": pathname, "QUERY_STRING": query,
           "CONTENT_LENGTH": str(len(raw)), "wsgi.input": BytesIO(raw)}
    setup_testing_defaults(env)
    env["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    env.update(headers or {})
    captured = {}
    body = b"".join(app(env, lambda status, headers: captured.update(status=status, headers=dict(headers))))
    return int(captured["status"].split()[0]), json.loads(body)


def _proposal(case_id):
    text = "資料庫應用入口的茶席改版。"
    return {
        "case_id": case_id, "due_at": "2099-12-21T01:00:00Z", "merchant_text": text,
        "fields": {
            "name": "資料庫茶席", "content": text,
            "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
            "duration_minutes": 60, "capacity": 4, "available_times": "平日 14:00",
            "onsite_note": "中文導覽", "channels": ["WEB"],
        },
    }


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
    status, home = _call(app, "/v1/works", "north")
    assert status == 200 and home["view_state"] == "READY"
    assert ctx["work_id"] in {row["work_id"] for row in home["items"]}
    assert ctx["south"]["work"] not in {row["work_id"] for row in home["items"]}
    empty_tenant = str(uuid.uuid4())
    with db.connect(app_database_url) as app_connection:
        login_role = app_connection.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute("INSERT INTO tenant (id,name,environment,organization_id) VALUES (%s,%s,'TEST',%s)",
                      (empty_tenant, "empty-application-store", str(ctx["namespace"])))
        admin.execute("INSERT INTO store_membership (tenant_id,actor_id,login_role) VALUES (%s,%s,%s)",
                      (empty_tenant, ctx["actor"], login_role))
    empty = AuthenticatedContext(empty_tenant, owner, "MERCHANT_USER", capability)
    app._sessions = StaticSessionResolver({"north": north, "south": south, "empty": empty})
    status, empty_home = _call(app, "/v1/works", "empty")
    assert status == 200 and empty_home["view_state"] == "EMPTY"
    # The foreign UUID is a real seeded work reference, but its tenant is not visible to north.
    status, error = _call(app, f"/v1/links/work/{ctx['south']['work']}", "north")
    assert status == 404 and error["code"] == "WORK_NOT_FOUND"


def test_proposal_rechecks_store_role_case_and_database_time(admin_database_url, app_database_url):
    ctx = setup_store(admin_database_url, app_database_url, proposal_operator=True)
    tenant, actor = ctx["tenant_id"], ctx["actor"]
    owner = {"actor_kind": "EMPLOYEE", "actor_id": actor}
    caps = frozenset({"workbench:read", "workbench:write"})
    sessions = StaticSessionResolver({
        "writer": AuthenticatedContext(tenant, owner, "MERCHANT_USER", caps),
        "reader": AuthenticatedContext(tenant, owner, "MERCHANT_USER", frozenset({"workbench:read"})),
        "other": AuthenticatedContext(tenant, dict(owner, actor_id=str(uuid.uuid4())), "MERCHANT_USER", caps),
    })
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    # 固定應用時鐘落後資料庫。已經過期的期限即使通過應用時計，仍不得落庫。
    app = Application(sessions=sessions, workbench=WorkbenchService(repo), clock=lambda: "2020-01-01T00:00:00Z")
    case = create_store_case(app_database_url, tenant_id=tenant, actor_id=actor)
    home, works = "/v1/workbench/home", "/v1/workbench/works"
    status, page = _call(app, home, "writer")
    assert status == 200 and {row["case_id"] for row in page["available_cases"]} == {case, ctx["case_id"]}
    assert {"case_id": case, "label": "test fixture"} in page["available_cases"]
    assert _call(app, home, "other")[0] == 403
    assert _call(app, works, "other", method="POST", body=_proposal(case))[0] == 403
    assert _call(app, works, "writer", method="POST", body=_proposal(ctx["south"]["case"]))[0] == 403
    expired = dict(_proposal(case), due_at="2020-01-02T00:00:00Z")
    assert _call(app, works, "writer", method="POST", body=expired)[0] == 422
    with repo.short_tx(tenant) as conn:
        conn.execute("UPDATE case_record SET status='ARCHIVED' WHERE tenant_id=%s AND id=%s", (tenant, case))
    assert _call(app, works, "writer", method="POST", body=_proposal(case))[0] == 403
    assert [item["case_id"] for item in _call(app, home, "writer")[1]["available_cases"]] == [ctx["case_id"]]
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("UPDATE store_membership SET store_role='VIEWER' WHERE tenant_id=%s AND actor_id=%s",
                      (tenant, actor))
    assert _call(app, home, "writer")[0] == 403
    assert _call(app, works, "writer", method="POST", body=_proposal(ctx["case_id"]))[0] == 403
    status, page = _call(app, home, "reader")
    assert status == 200 and "available_cases" not in page
    assert [row["work_id"] for row in page["items"]] == [ctx["work_id"]]


@pytest.fixture
def pending_decision(admin_database_url, app_database_url):
    ctx = setup_store(admin_database_url, app_database_url)
    owner = {"actor_kind": "EMPLOYEE", "actor_id": ctx["actor"]}
    capabilities = frozenset({"workbench:read", "workbench:write"})
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=ctx["actor"])
    session = AuthenticatedContext(ctx["tenant_id"], owner, "MERCHANT_USER", capabilities)
    resolver = StaticSessionResolver({"north": session})
    app = Application(sessions=resolver, workbench=WorkbenchService(repository=repo))

    status, work = _call(app, "/v1/workbench/works", "north", method="POST", body=_proposal(ctx["case_id"]))
    assert status == 201
    status, work = _call(app, f"/v1/workbench/works/{work['id']}/input", "north", method="POST",
                         body={"asset_ref": "asset-db-1", "rights_confirmed": True})
    assert status == 200 and work["status"] == "WAITING_INPUT"
    status, card = _call(app, f"/v1/workbench/works/{work['id']}/request-decision", "north", method="POST",
                         body={"expires_at": "2099-12-21T02:00:00Z"})
    assert status == 200 and card["work"]["status"] == "WAITING_DECISION"
    decision = card["decision"]
    assert card["work"]["id"] == work["id"] and card["approval_nonce_id"]
    submit = {
        "path": f"/v1/workbench/decisions/{decision['id']}/submit",
        "token": "north",
        "method": "POST",
        "body": {
            "selected_option_id": "approve",
            "if_match_revision": decision["revision"],
            "if_match_payload_hash": decision["payload_hash"],
        },
        "headers": {"HTTP_X_APPROVAL_NONCE": card["approval_nonce_id"], "HTTP_IDEMPOTENCY_KEY": "db-approval-1"},
    }

    def persisted_state():
        with repo.short_tx(ctx["tenant_id"]) as conn:
            return conn.execute(
                """SELECT w.status,
                          (SELECT count(*) FROM approval_record WHERE tenant_id=w.tenant_id AND decision_id=%s),
                          (SELECT count(*) FROM execution_authorization WHERE tenant_id=w.tenant_id AND work_id=w.id)
                     FROM work w WHERE w.tenant_id=%s AND w.id=%s""",
                (decision["id"], ctx["tenant_id"], work["id"]),
            ).fetchone()

    assert persisted_state() == ("WAITING_DECISION", 0, 0)
    return app, resolver, submit, persisted_state


def test_application_postgres_revoked_session_rejects_decision_and_replay(pending_decision):
    app, resolver, submit, persisted_state = pending_decision
    resolver.revoke(submit["token"])
    for _ in range(2):
        status, error = _call(app, **submit)
        assert status == 401 and error["code"] == "SESSION_INVALID"
        assert persisted_state() == ("WAITING_DECISION", 0, 0)


def test_application_postgres_decision_uses_nonce_and_persists_fv1_auth_records(pending_decision):
    app, _, submit, persisted_state = pending_decision
    forged = {**submit["headers"], "HTTP_X_APPROVAL_NONCE": "forged-nonce"}
    status, error = _call(app, **{**submit, "headers": forged})
    assert status == 403 and error["code"] == "UNVERIFIED_APPROVAL_REJECTED"
    assert persisted_state() == ("WAITING_DECISION", 0, 0)
    status, running = _call(app, **submit)
    assert status == 200 and running["status"] == "RUNNING"
    assert persisted_state() == ("RUNNING", 1, 1)
