"""以 0014 連接證據與原發布閘進行同店查核。對外 adapter 為隔離 mock。"""
from datetime import timedelta

from connectors.types import AuthorizationState
from db.repository import full_v1, ops_repository, publication_repository
from services.ops.recovery import OperationPolicy
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_merchant_settings import install, merchant_store, stores
from tests.db.full_v1_execution._helpers import make_mock_connector


__all__ = ("install", "stores")


def test_verified_publication_gate_uses_both_policies_and_retains_revoked_evidence(
        stores, app_database_url, monkeypatch):
    manager, north, south, _ = stores
    tenant, account = north["store"], north["account"]
    path = "/v1/connection"
    write, read = "publication.update", "publication.read"
    binding = dict(tenant_id=tenant, channel="OTA", connector_account_id=account, environment="MOCK")
    with manager.command(manager.switch(tenant)) as ctx:
        when = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0] - timedelta(minutes=2)
        adapter = make_mock_connector(tenant, account, when.isoformat())
        for operation in (write, read):
            full_v1.record_capability(ctx.conn, tenant_id=tenant, descriptor=adapter.describe_capability(operation),
                                      contract_version=adapter.account.contract_version)
        publication_repository.set_channel_access(ctx.conn, **binding, publication_enabled=True, reason=None)
    policies = {(tenant, account, "TEST", write, kind): OperationPolicy(
        operation, timedelta(hours=1), 3, timedelta(minutes=1))
        for kind, operation in (("DISPATCH", write), ("RECONCILE", read))}
    app = merchant_store(stores, app_database_url, connectors={account: adapter}, operation_policies=policies)

    def view():
        status, result = _call(app, path, "north")
        assert status == 200
        current = next(row for row in result["accounts"] if row["account_id"] == account)
        operation = next(item for item in current["operations"] if item["operation"] == write)
        return dict(account_id=account, operation=write, expected_version=current["version"]), operation

    def change(token, action, payload, key):
        return _call(app, path + "/" + action, token, method="POST", body=payload,
                     headers={"HTTP_IDEMPOTENCY_KEY": key})

    before, original = view()
    assert not original["gaps"] and original["actions"] == ["pause"] and original["publication_enabled"]
    other = _call(app, path, "south")[1]
    assert {item["account_id"] for item in other["accounts"]}.isdisjoint({account})
    assert change("south", "pause", before, "stop")[0] == 403
    assert change("north", "pause", before, "stop") == (200, dict(status="PAUSED", revision=2))
    assert change("north", "pause", before, "stop") == (200, dict(status="PAUSED", revision=2))
    paused, stopped = view()
    assert stopped["actions"] == ["renew"] and not stopped["publication_enabled"]
    adapter.configure(read, authorization=AuthorizationState.REVOKED)
    assert change("north", "renew", paused, "resume")[0] == 409
    assert not view()[1]["actions"]
    adapter.configure(read, authorization=AuthorizationState.ACTIVE)
    refreshed, _ = view()
    assert change("north", "renew", refreshed, "resume") == (200, dict(status="RESUMED", revision=3))
    active, _ = view()
    assert active["expected_version"] != before["expected_version"]
    assert change("north", "pause", before, "stale-pause")[0] == 409
    assert change("north", "pause", active, "suspend")[0] == 200
    suspended, _ = view()
    affected = ops_repository.affected_operations

    def revoke_while_checking(conn, **kwargs):
        # 使用另一筆 app_role 交易，在查核原工作期間提交最新的帳號撤權證據。
        result = affected(conn, **kwargs)
        with full_v1.store_transaction(manager.conn, tenant_id=tenant, actor_id=manager.actor) as writer:
            checked = writer.execute("SELECT clock_timestamp()").fetchone()[0]
            revoked = make_mock_connector(tenant, account, checked.isoformat())
            revoked.configure(write, authorization=AuthorizationState.REVOKED)
            full_v1.record_capability(writer, tenant_id=tenant, descriptor=revoked.describe_capability(write),
                                      contract_version=revoked.account.contract_version)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(ops_repository, "affected_operations", revoke_while_checking)
        assert change("north", "renew", suspended, "during-check")[0] == 409
    blocked, result = view()
    assert "REVOKED" in result["gaps"] and not result["actions"]
    assert change("north", "renew", blocked, "blocked")[0] == 409
    with manager.command(manager.switch(tenant)) as ctx:
        access = publication_repository.get_channel_access(ctx.conn, **binding)
        assert access is not None and not access["publication_enabled"] and access["revision"] == 4
        events = ctx.conn.execute("""
            SELECT action,detail->>'revision' FROM scope_event
            WHERE tenant_id=%s AND actor_id=%s AND subject=%s
              AND action IN ('PAUSE_PUBLICATION', 'RESUME_PUBLICATION')
            ORDER BY seq""", (tenant, manager.actor, account)).fetchall()
        assert events == [("PAUSE_PUBLICATION", "2"), ("RESUME_PUBLICATION", "3"), ("PAUSE_PUBLICATION", "4")]
