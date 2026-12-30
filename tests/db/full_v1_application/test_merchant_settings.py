"""由同一受管登入讀取角色、交接並查回持久化結果。"""
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import db, full_v1
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.threads import create_application
from services.data_governance import access as governance
from services.delivery.policy_events import append_policy_event
from services.onboarding.service import Onboarding
from services.organization.context import change_member
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_organization.test_lifecycle import install, stores


__all__ = ("install", "stores")


def merchant_store(stores, app_database_url, *, connectors=None, member_login=None, operation_policies=None,
                   authority=None):
    manager, north, south, _ = stores
    merchant = AuthenticatedContext(north["store"], dict(actor_kind="EMPLOYEE", actor_id=manager.actor),
                                    "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}),
                                    session_id=str(uuid4()))
    sessions = StaticSessionResolver(dict(north=merchant, south=replace(merchant, tenant_id=south["store"])))
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=manager.actor)
    return create_application(sessions=sessions, repository=repo, threads=None, environment="MOCK",
                              connector=OtaDelayedPublicationMock(), organization_id=manager.org,
                              onboarding=Onboarding(connectors=connectors or {}, authority=authority), member_login=member_login,
                              operation_policies=operation_policies)


def test_downgrade_hands_off_open_case_and_work_without_exposing_or_changing_other_store(
        stores, app_database_url):
    manager, north, south, login = stores
    member = str(uuid4())
    with manager.command(manager.switch(north["store"])) as ctx:
        change_member(ctx, member, role="OPERATOR", login=login)
        full_v1.take_over(ctx.conn, tenant_id=ctx.tenant, case_id=north["case"], work_id=north["work"],
                          owner=dict(actor_kind="EMPLOYEE", actor_id=member))

    def directory(conn, tenant, actor):
        assert (tenant, actor) == (north["store"], member)
        return login

    app = merchant_store(stores, app_database_url, member_login=directory)
    path = "/v1/settings"
    status, before = _call(app, path, "north")
    assert status == 200
    other = _call(app, path, "south")[1]
    assert [m["member"] for m in other["members"]] == [manager.actor]
    payload = dict(member=member, change="VIEWER", expected_version=before["version"])

    def change(store, body, key="role"):
        return _call(app, path + "/permissions", store, method="POST", body=body,
                     headers={"HTTP_IDEMPOTENCY_KEY": key})

    assert change("south", payload)[0] == 409
    assert change("south", dict(payload, expected_version=other["version"]))[0] == 403
    receipt = change("north", payload)
    assert receipt == (200, {"status": "APPLIED", "reassigned_work_ids": [north["work"]]})
    assert change("north", payload) == receipt
    assert change("north", payload, "stale")[0] == 409
    view = _call(app, path, "north")[1]
    assert [m["role"] for m in view["members"] if m["member"] == member] == ["VIEWER"]
    assert [e["action"] for e in view["audit"]] == ["REASSIGN_REPLY", "REASSIGN", "MEMBER", "MEMBER"]
    assert all("detail" not in event for event in view["audit"])
    with manager.command(manager.switch(north["store"])) as ctx:
        owners = ctx.conn.execute("""SELECT DISTINCT ON (scope) scope,actor_id::text FROM ownership
            WHERE tenant_id=%s AND case_id=%s ORDER BY scope,owner_revision DESC""",
            (ctx.tenant, north["case"])).fetchall()
        assert dict(owners) == {"REPLY": manager.actor, "EXECUTION": manager.actor}
    status, latest = _call(app, path, "south")
    assert status == 200
    assert latest["billing"]["before"] >= other["billing"]["before"]
    assert latest == dict(other, billing=dict(other["billing"], before=latest["billing"]["before"]))


def test_own_channel_preference_uses_existing_delivery_events_and_store(stores, app_database_url):
    manager, north, _, _ = stores
    contact, former, account = str(uuid4()), str(uuid4()), str(uuid4())
    with manager.command(manager.switch(north["store"])) as ctx:
        ctx.conn.execute("INSERT INTO source_account (tenant_id,id,source_id,channel) VALUES (%s,%s,%s,'LINE')",
                         (ctx.tenant, account, north["source"]))
        until = (ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0] + timedelta(days=7)).isoformat()
        for revision, kind in enumerate(("ACTIVE", "INVALID"), 1):
            append_policy_event(ctx.conn, tenant_id=ctx.tenant, subject_id=manager.actor, channel_id=former,
                                connector_account_id=account, producer="verified:channel", environment="MOCK",
                                event_type=kind, resource_revision=revision, expires_at=until if revision == 1 else None)
        for kind, purpose in (("ACTIVE", None), ("GRANTED", "SERVICE"), ("GRANTED", "MARKETING")):
            append_policy_event(ctx.conn, tenant_id=ctx.tenant, subject_id=manager.actor, channel_id=contact,
                                connector_account_id=account, producer="verified:channel", environment="MOCK",
                                event_type=kind, purpose=purpose, resource_revision=1, expires_at=until)
    app = merchant_store(stores, app_database_url)
    route = "/v1/settings"

    def read():
        status, data = _call(app, route, "north")
        assert status == 200 and all(value not in str(data) for value in (contact, former, account))
        return data["notification_preferences"]

    service, marketing = read()
    assert not _call(app, route, "south")[1]["notification_preferences"]
    assert service["purpose"] == "SERVICE" and marketing["purpose"] == "MARKETING"
    payload = dict(expected_version=marketing["version"], change="WITHDRAWN")
    options = dict(method="POST", body=payload, headers={"HTTP_IDEMPOTENCY_KEY": str(uuid4())})
    path = route + "/notifications"
    assert _call(app, path, "south", **options)[0] == 409
    receipt = _call(app, path, "north", **options)
    assert receipt[0] == 200 and receipt[1]["status"] == "WITHDRAWN"
    assert _call(app, path, "north", **options) == receipt
    latest, withdrawn = read()
    assert latest == service and withdrawn["version"] == receipt[1]["version"]
    status, restored = _call(app, path, "north", method="POST", headers={"HTTP_IDEMPOTENCY_KEY": str(uuid4())},
                             body=dict(expected_version=withdrawn["version"], change="GRANTED"))
    assert status == 200 and restored["revision"] == 3
    assert read()[1]["expires_at"] == marketing["expires_at"]
    assert _call(app, path, "north", **options)[0] == 409
    with manager.command(manager.switch(north["store"])) as ctx:
        events = ctx.conn.execute("""
            SELECT payload->>'purpose',resource_revision,event_type FROM outbox_event
            WHERE tenant_id=%s AND aggregate_type='notification.consent'
              AND payload->>'subject_id'=%s AND payload->>'channel_id'=%s
              AND payload->>'connector_account_id'=%s
            ORDER BY 1,2""", (ctx.tenant, manager.actor, contact, account)).fetchall()
        assert events == [("MARKETING", 1, "GRANTED"), ("MARKETING", 2, "WITHDRAWN"),
                          ("MARKETING", 3, "GRANTED"), ("SERVICE", 1, "GRANTED")]


def test_authorized_reference_export_stops_even_same_key_on_withdrawal(stores, app_database_url):
    manager, north, south, _ = stores
    tenant, source = north["store"], north["version"]
    with manager.command(manager.switch(tenant)) as ctx:
        now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
        governance.consent(ctx, source, "QUOTE", revision=1, evidence_ref="private:proof",
                           allowed_until=now + timedelta(hours=2), retain_until=now + timedelta(days=7),
                           retention_basis="BUSINESS", allow_export=True)
    app = merchant_store(stores, app_database_url)
    path = "/v1/settings"
    status, settings = _call(app, path, "north")
    assert status == 200
    assert [fee["id"] for fee in settings["billing"]["fees"]] == [north["fee"]]
    # 既有合約沒有可核對的費率。保留已入帳紀錄，不拿金額代替單價。
    fee, = settings["billing"]["fees"]
    assert fee["issues"] == ["UNVERIFIABLE"] and fee["rate_minor_units"] is None
    assert settings["notifications"] == [{"status": "QUEUED", "count": 1}]
    assert not any(secret in str(settings) for secret in ("private:proof", "fixture:terms", "receipt-1", south["fee"]))
    allowed, = settings["sources"]
    assert allowed["can_export"] and allowed["source_id"] == source
    args = dict(method="POST", headers={"HTTP_IDEMPOTENCY_KEY": "export"},
                body=dict(range=source, purpose="QUOTE", expected_version=allowed["version"]))
    assert _call(app, path + "/export", "south", **args)[0] == 403
    status, receipt = _call(app, path + "/export", "north", **args)
    assert status == 200 and receipt["fragment_ref"] == "fixture:terms"
    assert _call(app, path + "/export", "north", **args) == (status, receipt)
    with manager.command(manager.switch(tenant)) as ctx:
        governance.withdraw(ctx, source, "QUOTE", revision=1, reason="撤回用途")
    assert _call(app, path + "/export", "north", **args)[0] == 403
    after = _call(app, path, "north")[1]
    assert after["version"] == settings["version"] and after["billing"]["fees"] == settings["billing"]["fees"]
    assert after["billing"]["usage"] == settings["billing"]["usage"]
    retained, = after["sources"]
    assert retained["retain_until"] == allowed["retain_until"] and not retained["can_export"]
    assert [event["action"] for event in after["audit"]] == ["WITHDRAW", "EXPORT", "EXPORT", "CONSENT"]
