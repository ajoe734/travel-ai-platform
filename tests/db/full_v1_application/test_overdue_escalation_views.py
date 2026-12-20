"""FV1-APP 工作總覽與詳情須跨 PostgreSQL 重連保留同一筆逾期升級。"""

from datetime import timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository import db, work_repository
from services.workbench.errors import WorkNotFoundError
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.db.full_v1_execution._helpers import make_mock_connector, record_publication_capability, setup_store
from tests.db.full_v1_execution.test_workbench_persistence_and_auth import MERCHANT_TEXT, _fields


def test_overdue_views_after_reconnect(admin_database_url, app_database_url):
    ctx = setup_store(admin_database_url, app_database_url)
    tenant, other = ctx["tenant_id"], ctx["south_tenant_id"]
    owner = {"actor_kind": "EMPLOYEE", "actor_id": ctx["actor"]}

    def connect_repository():
        return PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=ctx["actor"])

    repo = connect_repository()
    with repo.short_tx(tenant) as conn:
        # 正式授權使用資料庫時鐘。取一次基準後固定所有掃描時間。
        start = conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc)
        checked = (start - timedelta(minutes=5)).isoformat()
        record_publication_capability(conn, tenant_id=tenant, account_id=ctx["account_id"], checked_at=checked)

    now = start.isoformat()
    deadline = start + timedelta(minutes=30)
    due = (start + timedelta(hours=1)).isoformat()
    expires = (start + timedelta(hours=2)).isoformat()
    connector = make_mock_connector(tenant, ctx["account_id"], checked)
    submit = connector.submit_publication = Mock(wraps=connector.submit_publication)
    lookup = connector.reconcile = Mock(wraps=connector.reconcile)
    service = WorkbenchService(repository=repo, connector=connector)
    work = service.propose_service_revision(
        tenant, {"tenant_id": tenant, "id": ctx["case_id"]}, owner, now=now, due_at=expires,
        merchant_text=MERCHANT_TEXT, fields=_fields(("WEB",)),
    )
    wid = work["id"]
    service.submit_missing_input(tenant, wid, now=now, asset_ref="demo-tea", rights_confirmed=True)
    _, decision, nonce = service.request_decision_with_nonce(tenant, wid, now=now, expires_at=expires)
    service.submit_decision(
        tenant, decision["id"], now=now, selected_option_id="approve",
        if_match_revision=decision["revision"], if_match_payload_hash=decision["payload_hash"],
        approved_by=owner, verified_actor_ref="employee:verified-1", nonce_id=nonce, idempotency_key=str(uuid4()),
    )
    action, = (t for t in repo.list_tasks_for_work(tenant, wid) if t["kind"] == "ACTION")
    tid = action["id"]
    # 工作台沒有設定 ACTION 查核期限的參數，只補期限，等待狀態由正式 worker 建立。
    with repo.short_tx(tenant) as conn:
        result = conn.execute(
            """UPDATE execution_task SET deadline = %s
               WHERE tenant_id = %s AND work_id = %s AND id = %s AND status = 'NEW'""",
            (deadline, tenant, wid, tid),
        )
        assert result.rowcount == 1
    service.run_worker_tick(tenant, wid, now=(start + timedelta(seconds=5)).isoformat())

    def verify(repository, svc, rows):
        expected = [{"reason": row["reason"], "owner": owner, "status": "OPEN", "due_at": due} for row in rows]
        for _ in range(2):
            home, = (item for item in svc.get_home_view(tenant) if item["work_id"] == wid)
            detail = svc.get_work_status(tenant, wid)
            assert home["work_id"] == detail["work_id"] == wid
            assert home["work_status"] == detail
            assert home["status"] == detail["status"] == "WAITING_EXTERNAL"
            assert detail["waiting_external"]["waiting_reason"] == "KNOWN_PENDING"
            assert detail["channels"] == {"WEB": "pending"}
            assert detail["completion_record"] is None
            assert detail["escalations"] == expected
            assert len(detail["attempts"][tid]) == 1
            assert all(item["work_id"] != wid for item in svc.get_home_view(other))
            with pytest.raises(WorkNotFoundError):
                svc.get_work_status(other, wid)
        with repository.short_tx(tenant) as conn:
            assert work_repository.list_escalations_for_work(conn, tenant_id=tenant, work_id=wid) == rows
        submit.assert_called_once()
        assert submit.call_args.args[:3] == (tenant, f"publication.update:{wid}:web", "WEB")
        lookup.assert_not_called()
        return detail

    verify(repo, service, [])
    assert service.check_overdue_deadlines(
        tenant, now=(deadline - timedelta(seconds=1)).isoformat(), owner=owner, escalation_due_at=due,
    ) == []
    assert service.check_overdue_deadlines(other, now=deadline.isoformat(), owner=owner) == []
    verify(repo, service, [])
    created, = service.check_overdue_deadlines(tenant, now=deadline.isoformat(), owner=owner, escalation_due_at=due)
    assert created["id"] and str(created["tenant_id"]) == tenant
    assert str(created["work_id"]) == wid and str(created["task_id"]) == tid
    snapshot = verify(repo, service, [created])
    assert service.check_overdue_deadlines(tenant, now=deadline.isoformat(), owner=owner) == []
    assert verify(repo, service, [created]) == snapshot

    fresh = connect_repository()
    restarted = WorkbenchService(repository=fresh, connector=connector)
    assert verify(fresh, restarted, [created]) == snapshot
    assert restarted.check_overdue_deadlines(
        tenant, now=(deadline + timedelta(minutes=1)).isoformat(), owner=owner, escalation_due_at=expires,
    ) == []
    assert verify(fresh, restarted, [created]) == snapshot
