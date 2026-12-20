"""正式 TX1、商家批准、診斷票與合成 OTA。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from connectors.types import SideEffect, SupportLevel
from db.repository import db, ops_repository as ops
from services.ops.recovery import OperationPolicy, RecoveryWorker, inspect_connection, operation_status, incident_report
from tests.db.full_v1_execution._helpers import (
    create_store_case, make_mock_connector, record_publication_capability, setup_store,
)
from tests.db.full_v1_execution.test_inbox_schedule_and_obligations import _create_approved_publication_work
from tests.db.full_v1_organization.test_lifecycle import install, stores, issue_ticket


def test_one_time_diagnostics(stores, conn):
    manager, a, b, login = stores
    scope = manager.switch(a["store"])
    with manager.command(scope) as ctx:
        report = incident_report(ctx, source_account=str(a["account"]), environment="MOCK",
                                 source_kind="completion_evidence")
        assert all(row["tenant_id"] == ctx.tenant and "business_key" not in row for row in report)
        ticket = issue_ticket(ctx, a, login, str(uuid4()))
    with pytest.raises(PermissionError):
        inspect_connection(conn, **dict(ticket, tenant_id=b["store"]))
    assert inspect_connection(conn, **ticket) == {"channel": "OTA", "checked_at": None}
    with pytest.raises(PermissionError):
        inspect_connection(conn, **ticket)
    with manager.command(scope):
        assert [r[0] for r in conn.execute("SELECT action FROM scope_event WHERE subject=%s ORDER BY seq",
                                          (ticket["approval_id"],))] == ["AUTHORIZE", "ENTER", "INSPECT", "EXIT"]


def test_restart_quota_and_read_only_recovery(admin_database_url, app_database_url):
    store = setup_store(admin_database_url, app_database_url)
    tenant, actor, account = store["tenant_id"], store["actor"], store["account_id"]
    start = datetime.now(timezone.utc)
    now = (start + timedelta(seconds=5)).isoformat()
    observed = (start - timedelta(minutes=5)).isoformat()
    connector = make_mock_connector(tenant, account, observed)
    writes, reads = [], []
    submit, lookup = connector.submit_publication, connector.reconcile
    connector.submit_publication = lambda *a, **kw: (writes.append(a[1]), submit(*a, **kw))[1]
    connector.reconcile = lambda *a, **kw: (reads.append(a[1]), lookup(*a, **kw))[1]
    scope = tenant, account, "TEST", "publication.update"
    policies = {(*scope, kind): OperationPolicy(op, timedelta(hours=1), 1, timedelta(minutes=5))
                for kind, op in (("DISPATCH", "publication.update"), ("RECONCILE", "publication.read"))}

    def restart(task):
        worker = RecoveryWorker(lambda: db.connect(app_database_url), actor_id=actor,
                                connector=connector, policies=policies)
        return worker.dispatch_task(tenant, task["id"], holder="ops", now=now)

    def prepare(channel):
        return _create_approved_publication_work(
            app_database_url=app_database_url, tenant_id=tenant, actor_id=actor,
            case_id=create_store_case(app_database_url, tenant_id=tenant, actor_id=actor),
            connector=connector, now=start.isoformat(), due=(start + timedelta(hours=2)).isoformat(),
            channel=channel)

    repo, _, _, first = prepare("PARTNER")
    _, _, _, second = prepare("WEB")
    with repo.short_tx(tenant) as conn:
        for op in ("publication.update", "publication.read"):
            record_publication_capability(conn, tenant_id=tenant, account_id=account,
                                          checked_at=observed, operation=op)
        record_publication_capability(conn, tenant_id=tenant, account_id=account,
                                      checked_at=(start - timedelta(minutes=2)).isoformat(),
                                      api_product_version="mock-v2")
    assert restart(first)["outcome"] == "INCOMPATIBLE"
    assert repo.get_task(tenant, first["id"])["status"] == "NEW"
    assert not writes
    with repo.short_tx(tenant) as conn:
        record_publication_capability(conn, tenant_id=tenant, account_id=account,
                                      checked_at=start.isoformat())
    assert restart(first)["outcome"] == "PENDING"
    blocked = restart(second)
    assert blocked["outcome"] == "RATE_LIMITED" and blocked["retry_at"] > start
    assert second["business_key"] not in str(blocked)
    assert repo.get_task(tenant, second["id"])["status"] == "NEW"
    with repo.short_tx(tenant) as conn:
        record_publication_capability(conn, tenant_id=tenant, account_id=account,
                                      checked_at=datetime.now(timezone.utc).isoformat(),
                                      support=SupportLevel.UNSUPPORTED)
        assert operation_status(conn, tenant_id=tenant, connector=connector,
                                rule=policies[(*scope, "DISPATCH")], effect=SideEffect.WRITE)["reason"] == "UNSUPPORTED"
        assert operation_status(conn, tenant_id=tenant, connector=connector,
                                rule=policies[(*scope, "RECONCILE")], effect=SideEffect.READ)["reason"] is None
    restart(first)
    assert writes == reads == [first["business_key"]]
    with repo.short_tx(tenant) as conn:
        filters = dict(tenant_id=tenant, source_account=account, environment="TEST",
                       source_kind="approved_manifest", operation="publication.update")
        matched = ops.affected_operations(conn, **filters)
        assert {r["task_id"] for r in matched} == {first["id"], second["id"]}
        assert not ops.affected_operations(conn, **dict(filters, source_account=str(uuid4())))
        rows = ops.recovery_backlog(conn, tenant_id=tenant)
        assert {first["id"], second["id"]} <= {r["task_id"] for r in rows}
        assert all(r["tenant_id"] == tenant and "business_key" not in r for r in rows)
        assert ops.recovery_backlog(conn, tenant_id=store["south_tenant_id"]) == []
