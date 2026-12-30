"""以 0014 連接證據與原發布閘進行同店查核。對外 adapter 為隔離 mock。"""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest

from connectors.providers.controlled import (
    ControlledProviderAdapter, ProviderAccount, ProviderAdapterConfig, ProviderTransport,
)
from connectors.types import AuthorizationState
from db.repository import full_v1, ops_repository, publication_repository
from services.application.connection import provider_binding_evidence_ref
from services.ops.recovery import OperationPolicy
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_merchant_settings import (
    admin_fetchone, admin_scalar, command_lock_key, install, merchant_store,
    run_concurrent_same_key, run_under_lock_wait, selected_merchant_store, stores, switch_back,
)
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


def _seed_connection_base(stores, *, expires_at=None, session_id=None, app_database_url):
    manager, north, _, _ = stores
    tenant, account = north["store"], north["account"]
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
    app = merchant_store(stores, app_database_url, connectors={account: adapter}, operation_policies=policies,
                         expires_at=expires_at, session_id=session_id)
    return app, adapter, policies, binding


def _make_bound_adapter(tenant, account, provider, document, checked_at, *, transport):
    write, read = "publication.update", "publication.read"
    ts = checked_at.isoformat()
    base = make_mock_connector(tenant, account, ts)
    acct = ProviderAccount(tenant, tenant, account, "test", base.account.contract_version,
                           base.account.api_product_version, ts)
    proof_ref = provider_binding_evidence_ref(provider, document, proof_ref=f"pg-{ts}")
    caps = {}
    for op in (write, read):
        desc = base.describe_capability(op)
        caps[op] = replace(desc, verification=replace(desc.verification, checked_at=ts, sandbox_evidence=proof_ref))
    caps[write] = replace(caps[write], lookup=replace(caps[write].lookup, method=read))
    cfg = ProviderAdapterConfig(provider, acct, selected=True, official_api_document_ref=document)
    return ControlledProviderAdapter(cfg, caps, transport=transport)


@pytest.mark.parametrize("change", ["provider", "document"])
@pytest.mark.parametrize("order", ["pause_then_rebind", "rebind_then_pause"])
def test_connection_rebinding_requires_fresh_binding_evidence_in_postgres(
        stores, app_database_url, admin_database_url, change, order):
    manager, north, _, _ = stores
    tenant, account = north["store"], north["account"]
    write, read = "publication.update", "publication.read"
    path = "/v1/connection"
    binding = dict(tenant_id=tenant, channel="OTA", connector_account_id=account, environment="MOCK")
    transport = Mock(spec=ProviderTransport)
    with manager.command(manager.switch(tenant)) as ctx:
        now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
        t0, t1, t2 = now - timedelta(minutes=5), now - timedelta(minutes=3), now - timedelta(minutes=1)
        initial = _make_bound_adapter(tenant, account, "provider-a", "doc-a", t0, transport=transport)
        for op in (write, read):
            full_v1.record_capability(ctx.conn, tenant_id=tenant, descriptor=initial.describe_capability(op),
                                      contract_version=initial.account.contract_version)
        publication_repository.set_channel_access(ctx.conn, **binding, publication_enabled=True, reason=None)
    connectors = {account: initial}
    policies = {(tenant, account, "TEST", write, kind): OperationPolicy(
        operation, timedelta(hours=1), 3, timedelta(minutes=1))
        for kind, operation in (("DISPATCH", write), ("RECONCILE", read))}
    app = merchant_store(stores, app_database_url, connectors=connectors, operation_policies=policies)

    def view():
        status, result = _call(app, path, "north")
        assert status == 200
        row = next(r for r in result["accounts"] if r["account_id"] == account)
        return row, {o["operation"]: o for o in row["operations"]}

    def send(action, row, key):
        return _call(app, path + "/" + action, "north", method="POST",
                     body=dict(account_id=account, operation=write, expected_version=row["version"]),
                     headers={"HTTP_IDEMPOTENCY_KEY": key})

    new_provider = "provider-b" if change == "provider" else "provider-a"
    new_document = "doc-b" if change == "document" else "doc-a"
    rebound = _make_bound_adapter(tenant, account, new_provider, new_document, t0, transport=transport)
    if order == "pause_then_rebind":
        assert send("pause", view()[0], "p")[0] == 200
        connectors[account] = rebound
    else:
        connectors[account] = rebound
        assert send("pause", view()[0], "p")[0] == 200

    blocked, ops = view()
    assert "UNVERIFIED" in ops[read]["gaps"] and "UNVERIFIED" in ops[write]["gaps"]
    assert not ops[write]["actions"]
    assert new_provider not in str(blocked) and new_document not in str(blocked)
    assert send("renew", blocked, "old-proof")[0] == 409
    assert admin_fetchone(admin_database_url,
        "SELECT publication_enabled,reason,revision FROM channel_publication_access WHERE tenant_id=%s AND channel='OTA' AND connector_account_id=%s AND environment='MOCK'",
        (tenant, account)) == (False, "MERCHANT_PAUSED", 2)
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND subject=%s AND action='RESUME_PUBLICATION'",
        (tenant, account)) == 0

    # 只補寫入證據仍 409。
    checked_write = _make_bound_adapter(tenant, account, new_provider, new_document, t1, transport=transport)
    with manager.command(manager.switch(tenant)) as ctx:
        full_v1.record_capability(ctx.conn, tenant_id=tenant, descriptor=checked_write.describe_capability(write),
                                  contract_version=checked_write.account.contract_version)
    connectors[account] = checked_write
    partial, ops = view()
    assert "UNVERIFIED" in ops[read]["gaps"] and not ops[write]["actions"]
    assert send("renew", partial, "write-only")[0] == 409

    # 讀寫兩項都補齊新綁定證據後才可恢復。
    checked_both = _make_bound_adapter(tenant, account, new_provider, new_document, t2, transport=transport)
    with manager.command(manager.switch(tenant)) as ctx:
        for op in (write, read):
            full_v1.record_capability(ctx.conn, tenant_id=tenant, descriptor=checked_both.describe_capability(op),
                                      contract_version=checked_both.account.contract_version)
    connectors[account] = checked_both
    verified, ops = view()
    assert not ops[read]["gaps"] and not ops[write]["gaps"] and ops[write]["actions"] == ["renew"]
    assert send("renew", verified, "both-verified") == (200, {"status": "RESUMED", "revision": 3})
    assert admin_fetchone(admin_database_url,
        "SELECT publication_enabled,reason,revision FROM channel_publication_access WHERE tenant_id=%s AND channel='OTA' AND connector_account_id=%s AND environment='MOCK'",
        (tenant, account)) == (True, None, 3)
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND subject=%s AND action='RESUME_PUBLICATION'",
        (tenant, account)) == 1
    assert not transport.mock_calls


def test_connection_store_selection_roundtrip_rejects_stale_version(
        stores, app_database_url, admin_database_url):
    _, north, _, _ = stores
    tenant, account = north["store"], north["account"]
    write = "publication.update"
    _, adapter, policies, _ = _seed_connection_base(stores, app_database_url=app_database_url)
    path = "/v1/connection"
    with selected_merchant_store(stores, app_database_url, connectors={account: adapter},
                                 operation_policies=policies) as app:
        first = _call(app, "/v1/context", "merchant")[1]
        snap = lambda view: {"HTTP_X_STORE_SNAPSHOT": view["store_snapshot"]}
        before = next(r for r in _call(app, path, "merchant", headers=snap(first))[1]["accounts"]
                      if r["account_id"] == account)
        _, again = switch_back(app)
        body = dict(account_id=account, operation=write, expected_version=before["version"])
        headers = dict(snap(again), HTTP_IDEMPOTENCY_KEY="conn-aba")
        assert _call(app, path + "/pause", "merchant", method="POST", body=body, headers=headers)[0] == 409
        assert admin_fetchone(admin_database_url,
            "SELECT publication_enabled,revision FROM channel_publication_access WHERE tenant_id=%s AND channel='OTA' AND connector_account_id=%s AND environment='MOCK'",
            (tenant, account)) == (True, 1)
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.connection.pause' AND idempotency_key='conn-aba'",
            (tenant,)) == 0
        refreshed = next(r for r in _call(app, path, "merchant", headers=snap(again))[1]["accounts"]
                         if r["account_id"] == account)
        assert refreshed["version"] != before["version"]
        body["expected_version"] = refreshed["version"]
        assert _call(app, path + "/pause", "merchant", method="POST", body=body, headers=headers) == (
            200, {"status": "PAUSED", "revision": 2})
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND subject=%s AND action='PAUSE_PUBLICATION'",
            (tenant, account)) == 1


@pytest.mark.parametrize("mode", ["revoked", "expiry"])
def test_connection_lock_wait_revocation_and_expiry_block_write_and_replay(
        stores, app_database_url, admin_database_url, mode):
    manager, north, _, _ = stores
    tenant, account = north["store"], north["account"]
    write = "publication.update"
    path = "/v1/connection"
    _, adapter, policies, _ = _seed_connection_base(stores, app_database_url=app_database_url)
    deadline = (admin_fetchone(admin_database_url, "SELECT clock_timestamp()")[0] + timedelta(seconds=5)).isoformat()
    app = merchant_store(stores, app_database_url, connectors={account: adapter}, operation_policies=policies,
                         expires_at=deadline if mode == "expiry" else None)
    before = next(r for r in _call(app, path, "north")[1]["accounts"] if r["account_id"] == account)
    body = dict(account_id=account, operation=write, expected_version=before["version"])
    key = f"conn-lock-{mode}"
    status, _ = run_under_lock_wait(
        admin_database_url, command_lock_key(tenant, manager.actor, "connection", "pause", key),
        lambda: _call(app, path + "/pause", "north", method="POST", body=body,
                      headers={"HTTP_IDEMPOTENCY_KEY": key}),
        mode=mode, tenant_id=tenant, actor_id=manager.actor, deadline=deadline)
    assert status == 403
    assert admin_fetchone(admin_database_url,
        "SELECT publication_enabled,revision FROM channel_publication_access WHERE tenant_id=%s AND channel='OTA' AND connector_account_id=%s AND environment='MOCK'",
        (tenant, account)) == (True, 1)
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.connection.pause' AND idempotency_key=%s",
        (tenant, key)) == 0
    if mode == "revoked":
        with psycopg.connect(admin_database_url, autocommit=True) as admin:
            admin.execute("UPDATE store_membership SET revoked_at=NULL WHERE tenant_id=%s AND actor_id=%s",
                          (tenant, manager.actor))

    replay_sid = str(uuid4())
    replay_key = f"conn-replay-{mode}"
    writer = merchant_store(stores, app_database_url, connectors={account: adapter}, operation_policies=policies,
                            session_id=replay_sid)
    writer_before = next(r for r in _call(writer, path, "north")[1]["accounts"] if r["account_id"] == account)
    replay_body = dict(account_id=account, operation=write, expected_version=writer_before["version"])
    assert _call(writer, path + "/pause", "north", method="POST", body=replay_body,
                 headers={"HTTP_IDEMPOTENCY_KEY": replay_key}) == (200, {"status": "PAUSED", "revision": 2})
    replay_deadline = (admin_fetchone(admin_database_url, "SELECT clock_timestamp()")[0] + timedelta(seconds=5)).isoformat()
    replayer = merchant_store(stores, app_database_url, connectors={account: adapter}, operation_policies=policies,
                              expires_at=replay_deadline if mode == "expiry" else None, session_id=replay_sid)
    status, _ = run_under_lock_wait(
        admin_database_url, command_lock_key(tenant, manager.actor, "connection", "pause", replay_key),
        lambda: _call(replayer, path + "/pause", "north", method="POST", body=replay_body,
                      headers={"HTTP_IDEMPOTENCY_KEY": replay_key}),
        mode=mode, tenant_id=tenant, actor_id=manager.actor, deadline=replay_deadline)
    assert status == 403
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.connection.pause' AND idempotency_key=%s",
        (tenant, replay_key)) == 1
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND subject=%s AND action='PAUSE_PUBLICATION'",
        (tenant, account)) == 1


def test_connection_concurrent_same_key_replay_and_different_payload_conflict(
        stores, app_database_url, admin_database_url):
    manager, north, _, _ = stores
    tenant, account = north["store"], north["account"]
    write = "publication.update"
    path = "/v1/connection"
    app, _, _, _ = _seed_connection_base(stores, app_database_url=app_database_url)
    before = next(r for r in _call(app, path, "north")[1]["accounts"] if r["account_id"] == account)
    body = dict(account_id=account, operation=write, expected_version=before["version"])
    key = "conn-concurrent"
    call_once = lambda: _call(app, path + "/pause", "north", method="POST", body=body,
                              headers={"HTTP_IDEMPOTENCY_KEY": key})
    first, second = run_concurrent_same_key(
        admin_database_url, command_lock_key(tenant, manager.actor, "connection", "pause", key),
        call_once, call_once)
    assert first == second == (200, {"status": "PAUSED", "revision": 2})
    assert _call(app, path + "/pause", "north", method="POST",
                 body=dict(body, expected_version="different"), headers={"HTTP_IDEMPOTENCY_KEY": key})[0] == 400
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.connection.pause' AND idempotency_key=%s",
        (tenant, key)) == 1
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND subject=%s AND action='PAUSE_PUBLICATION'",
        (tenant, account)) == 1
