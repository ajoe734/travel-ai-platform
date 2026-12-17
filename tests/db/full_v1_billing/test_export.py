"""正式 migration、組織授權及 app_role。只寫入合成的已知明細。"""
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from db.repository import billing_repository as billing
from db.seeds import full_v1 as seed
from services.billing.export import export_json, read_details
from services.organization.context import StoreSession, change_member

CUT = datetime(2026, 12, 1, tzinfo=timezone.utc)
END = datetime(2027, 1, 1, tzinfo=timezone.utc)
START = "2026-11-28T00:00:00+00:00"


@pytest.fixture(scope="module")
def organization_schema(admin_database_url):
    directory = Path(__file__).resolve().parents[3] / "services/organization"
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        installed = admin.execute("SELECT to_regclass('public.scope_event')").fetchone()[0]
        if installed is None:
            admin.execute((directory / "install.sql").read_text())
        try:
            yield
        finally:
            if installed is None:
                admin.execute((directory / "uninstall.sql").read_text())


@pytest.fixture
def stores(conn, admin_database_url, organization_schema):
    org, actor = uuid4(), uuid4()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, org)
        seed.enroll(admin, org, actor, login)
        admin.execute("UPDATE store_membership SET store_role='MANAGER' WHERE actor_id=%s", (actor,))
    manager = StoreSession(conn, organization_id=org, actor_id=actor)
    north, south = (seed.ids(org, label) for label in ("north", "south"))
    for store, currency in ((north, "TWD"), (south, "JPY")):
        with manager.command(manager.switch(store["store"])) as ctx:
            billing.record_order_attribution(
                ctx.conn, tenant_id=ctx.tenant, order_id=store["order"], attribution_kind="DIRECT_CUSTOMER",
                source_channel=None, source_customer_ref=None, evidence={}, attributed_at=START)
            billing.record_settlement_entry(
                ctx.conn, tenant_id=ctx.tenant, entry_id=str(uuid4()), order_id=store["order"],
                contract_version_id=None, attribution_kind="DIRECT_CUSTOMER", entry_kind="GMV",
                business_key="secret-sale", amount_minor_units=1800, currency=currency,
                currency_scale_ref="iso4217-" + currency, basis={"secret": True}, occurred_at=START)
    return manager, north, south, login


def test_switch_revoke_and_regrant(stores, conn):
    manager, north, south, login = stores
    a = manager.switch(north["store"])
    first = export_json(manager, a, before=END)
    b = manager.switch(south["store"])
    other = read_details(manager, b, before=END)
    assert other["tenant_id"] == south["store"]
    assert [s["currency"] for s in other["settlements"]] == ["JPY"]
    assert [s["currency"] for s in json.loads(first)["settlements"]] == ["TWD"]
    with pytest.raises(PermissionError):
        export_json(manager, a, before=END)
    peer = StoreSession(conn, organization_id=manager.org, actor_id=uuid4())
    a = manager.switch(north["store"])
    with manager.command(a) as ctx:
        change_member(ctx, peer.actor, role="MANAGER", login=login)
    with pytest.raises(PermissionError):
        peer.switch(south["store"])
    peer_scope = peer.switch(north["store"])
    with pytest.raises(PermissionError):
        read_details(peer, a, before=END)
    assert export_json(peer, peer_scope, before=END) == first
    with manager.command(a) as ctx:
        change_member(ctx, peer.actor)
    for read in (read_details, export_json):
        with pytest.raises(PermissionError):
            read(peer, peer_scope, before=END)
    with manager.command(a) as ctx:
        change_member(ctx, peer.actor, role="MANAGER", login=login)
    with pytest.raises(PermissionError):
        export_json(peer, peer_scope, before=END)
    assert export_json(peer, peer.switch(north["store"]), before=END) == first
    with manager.command(a) as ctx:
        change_member(ctx, peer.actor, role="VIEWER", login=login)
    with pytest.raises(PermissionError):
        export_json(peer, peer.switch(north["store"]), before=END)


def test_cross_period_correction(stores):
    manager, north, _, _ = stores
    scope = manager.switch(north["store"])
    pending, final = str(uuid4()), str(uuid4())
    args = dict(tenant_id=north["store"], case_id=north["case"], order_id=None,
                business_key="secret-usage", request_hash="a"*64, cost_kind="MODEL", outcome="FAILED",
                manual_remediation=False, unit="token", evidence={"secret": True})
    with manager.command(scope) as ctx:
        billing.record_operational_cost(
            ctx.conn, **args, cost_id=pending, cost_status="INCOMPLETE", quantity="2.00",
            amount_minor_units=None, currency=None, currency_scale_ref=None,
            provider_usage_ref=None, occurred_at=START)
    old = read_details(manager, scope, before=CUT)
    assert old["missing_ids"] == [pending]
    assert old["groups"][0]["metrics"]["AI_COST"]["amount_minor_units"] is None
    with manager.command(scope) as ctx:
        billing.record_operational_cost(
            ctx.conn, **args, cost_id=final, cost_status="ACTUAL", quantity="2",
            amount_minor_units=7, currency="TWD", currency_scale_ref="iso4217-TWD",
            provider_usage_ref="secret-provider", occurred_at=CUT.isoformat())
    assert json.loads(export_json(manager, scope, before=CUT)) == old
    encoded = export_json(manager, scope, before=END)
    assert b"secret" not in encoded
    current = read_details(manager, scope, before=END)
    assert json.loads(encoded) == current
    assert current["missing_count"] == 0
    assert {c["id"]: c["supersedes_cost_id"] for c in current["costs"]} == {final: pending, pending: None}
    assert current["groups"][0]["metrics"]["AI_COST"] == {
        "amount_minor_units": "7", "known_minor_units": "7", "source_ids": [final],
        "supersedes": {final: pending}}
