"""批准回應遺失後，重連與登入撤銷都須保留原工作及同一組執行任務。"""

from psycopg.rows import dict_row

from db.repository import db
from services.application.http import Application
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.db.full_v1_application.test_application_postgres import _call, pending_decision  # noqa: F401


def _snapshot(repo, tenant_id, work_id):
    # 不依首次回應的任務 ID 過濾，才能看見重播額外建立的整組任務。
    scope = (tenant_id, work_id)
    with repo.short_tx(tenant_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        work = cur.execute("SELECT * FROM work WHERE tenant_id=%s AND id=%s", scope).fetchone()
        approvals = cur.execute(
            """SELECT a.*, r.id AS revocation_id FROM approval_record a
                 JOIN decision_request d ON (d.tenant_id, d.id) = (a.tenant_id, a.decision_id)
                 LEFT JOIN approval_revocation r ON (r.tenant_id, r.approval_id) = (a.tenant_id, a.id)
                WHERE d.tenant_id=%s AND d.work_id=%s ORDER BY a.id, r.id""",
            scope,
        ).fetchall()
        authorizations = cur.execute(
            """SELECT a.*, u.id AS use_id, u.root_task_id, u.root_business_key AS used_key
                 FROM execution_authorization a
                 LEFT JOIN authorization_use u ON (u.tenant_id, u.authorization_id) = (a.tenant_id, a.id)
                WHERE a.tenant_id=%s AND a.work_id=%s ORDER BY a.id""",
            scope,
        ).fetchall()
        tasks = cur.execute(
            "SELECT * FROM execution_task WHERE tenant_id=%s AND work_id=%s ORDER BY kind, id",
            scope,
        ).fetchall()
    return work, approvals, authorizations, tasks


def test_approved_decision_reconnect_and_revoked_replay(pending_decision, app_database_url):
    app, resolver, submit, persisted_state = pending_decision
    session = resolver.resolve(f"Bearer {submit['token']}")
    tenant_id = session.tenant_id

    def connect_repository():
        return PostgresWorkbenchRepository(
            lambda: db.connect(app_database_url), actor_id=session.actor["actor_id"]
        )

    repo = connect_repository()
    decision_id = submit["path"].split("/")[-2]
    decision = repo.get_decision(tenant_id, decision_id)
    work_id = decision["work_id"]["id"]
    status, running = _call(app, **submit)
    assert status == 200 and running["status"] == "RUNNING" and running["id"] == work_id
    assert persisted_state() == ("RUNNING", 1, 1)
    before = _snapshot(repo, tenant_id, work_id)
    work, approvals, authorizations, tasks = before
    assert work["status"] == "RUNNING"
    (approval,) = approvals
    assert str(approval["decision_id"]) == decision_id and approval["revocation_id"] is None
    (authorization,) = authorizations
    assert authorization["approval_refs"] == [{"tenant_id": tenant_id, "id": str(approval["id"])}]
    action, group = tasks
    assert group["kind"] == "GROUP" and group["parent_task_id"] is None
    assert action["kind"] == "ACTION" and action["parent_task_id"] == group["id"]
    assert authorization["use_id"] and authorization["root_task_id"] == group["id"]
    assert authorization["used_key"] == authorization["root_business_key"] == group["business_key"]
    assert action["business_key"] == f"publication.update:{work_id}:web"

    # 模擬用戶端沒收到成功回應，只用原請求重連，保留登入服務的撤權狀態。
    del running, app
    repo = connect_repository()
    reconnected = Application(sessions=resolver, workbench=WorkbenchService(repository=repo))
    status, error = _call(reconnected, **submit)
    assert status == 409 and error["code"] == "DECISION_NOT_PENDING"
    assert _snapshot(repo, tenant_id, work_id) == before

    resolver.revoke(submit["token"])
    status, error = _call(reconnected, **submit)
    assert status == 401 and error["code"] == "SESSION_INVALID"
    assert _snapshot(repo, tenant_id, work_id) == before
