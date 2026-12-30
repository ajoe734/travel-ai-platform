"""由同一受管登入讀取角色、交接並查回持久化結果。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest

from connectors.idempotency import request_hash
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import db, full_v1
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.store_selection import StoreSelection
from services.application.threads import create_application
from services.data_governance import access as governance
from services.delivery.policy_events import append_policy_event
from services.onboarding.service import Onboarding
from services.organization.context import StoreSession, change_member
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_organization.test_lifecycle import install, stores


__all__ = ("install", "stores")


def merchant_store(stores, app_database_url, *, connectors=None, member_login=None, operation_policies=None,
                   authority=None, expires_at=None, session_id=None):
    manager, north, south, _ = stores
    merchant = AuthenticatedContext(north["store"], dict(actor_kind="EMPLOYEE", actor_id=manager.actor),
                                    "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}),
                                    expires_at=expires_at, session_id=session_id or str(uuid4()))
    sessions = StaticSessionResolver(dict(north=merchant, south=replace(merchant, tenant_id=south["store"])),
                                     clock=lambda: "2000-01-01T00:00:00Z")
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=manager.actor)
    return create_application(sessions=sessions, repository=repo, threads=None, environment="MOCK",
                              connector=OtaDelayedPublicationMock(), organization_id=manager.org,
                              onboarding=Onboarding(connectors=connectors or {}, authority=authority),
                              member_login=member_login, operation_policies=operation_policies)


@contextmanager
def selected_merchant_store(stores, app_database_url, *, connectors=None, member_login=None,
                            operation_policies=None, authority=None, expires_at=None, session_id=None):
    manager, north, south, _ = stores
    merchant = AuthenticatedContext(north["store"], dict(actor_kind="EMPLOYEE", actor_id=manager.actor),
                                    "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}),
                                    expires_at=expires_at, session_id=session_id or str(uuid4()))
    names = {north["store"]: "北店", south["store"]: "南店"}
    with db.connect(app_database_url) as conn:
        session = StoreSession(conn, organization_id=manager.org, actor_id=manager.actor)
        directory = StoreSelection(merchant, session, session.switch(north["store"]),
                                   directory=lambda _ctx: names, clock=monotonic)
        sessions = StaticSessionResolver({"merchant": merchant}, clock=lambda: "2000-01-01T00:00:00Z")

        def select_store(context, selection_id):
            scope = directory.select_store(context, selection_id)
            sessions._sessions["merchant"] = replace(context, tenant_id=scope.principal.tenant_id)
            return scope

        sessions.selected_store = directory.selected_store
        sessions.store_choices = directory.store_choices
        sessions.select_store = select_store
        repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=manager.actor)
        yield create_application(sessions=sessions, repository=repo, threads=None, environment="MOCK",
                                 connector=OtaDelayedPublicationMock(), organization_id=manager.org,
                                 onboarding=Onboarding(connectors=connectors or {}, authority=authority),
                                 member_login=member_login, operation_policies=operation_policies)


def switch_back(app, token="merchant"):
    status, first = _call(app, "/v1/context", token)
    assert status == 200
    option, = first["store_choices"]
    status, second = _call(app, "/v1/context", token, method="POST",
                           headers={"HTTP_X_STORE_SNAPSHOT": first["store_snapshot"]},
                           body={"selection_id": option["selection_id"]})
    assert status == 200
    option2, = second["store_choices"]
    status, again = _call(app, "/v1/context", token, method="POST",
                          headers={"HTTP_X_STORE_SNAPSHOT": second["store_snapshot"]},
                          body={"selection_id": option2["selection_id"]})
    assert status == 200
    assert again["tenant_id"] == first["tenant_id"] and again["store_snapshot"] != first["store_snapshot"]
    return first, again


def command_lock_key(tenant: str, actor: str, group: str, action: str, key: str) -> str:
    return "journey:" + request_hash((tenant, actor, f"store.{group}.{action}", key))


def wait_until_blocking(conn, *, expected: int = 1, blocker_pid: int | None = None,
                        timeout: float = 10.0) -> list[int]:
    deadline = monotonic() + timeout
    while True:
        if blocker_pid is None:
            rows = conn.execute(
                """SELECT DISTINCT pid FROM pg_locks
                   WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"""
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT DISTINCT pid FROM pg_locks
                   WHERE NOT granted AND %s::integer = ANY(pg_blocking_pids(pid))""",
                (blocker_pid,),
            ).fetchall()
        pids = [row[0] for row in rows]
        if len(pids) >= expected:
            return pids
        assert monotonic() < deadline, "另一連線未等候預期中的交易鎖"
        sleep(0.01)


def run_under_lock_wait(admin_database_url, lock_key, operation, *, mode, tenant_id, actor_id, deadline=None):
    with ThreadPoolExecutor(1) as pool, psycopg.connect(admin_database_url) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))
        waiting = pool.submit(operation)
        wait_until_blocking(holder, expected=1)
        if mode == "revoked":
            assert holder.execute("""UPDATE store_membership SET revoked_at = greatest(clock_timestamp(), granted_at)
                WHERE tenant_id=%s AND actor_id=%s AND revoked_at IS NULL""", (tenant_id, actor_id)).rowcount >= 1
        elif mode == "expiry":
            assert holder.execute("SELECT %s::timestamptz > clock_timestamp()", (deadline,)).fetchone()[0]
            holder.execute("SELECT pg_sleep_until(%s::timestamptz + interval '0.1 second')", (deadline,))
        else:
            raise ValueError(f"unsupported mode: {mode}")
    return waiting.result(timeout=10)


def run_concurrent_same_key(admin_database_url, lock_key, first_op, second_op):
    with ThreadPoolExecutor(2) as pool, psycopg.connect(admin_database_url) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))
        first = pool.submit(first_op)
        (first_pid,) = wait_until_blocking(holder, expected=1)
        second = pool.submit(second_op)
        (second_pid,) = wait_until_blocking(holder, expected=1, blocker_pid=first_pid)
        assert second_pid != first_pid
    return first.result(timeout=10), second.result(timeout=10)


def admin_fetchone(admin_database_url, sql, params=()):
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        return admin.execute(sql, params).fetchone()


def admin_scalar(admin_database_url, sql, params=()):
    row = admin_fetchone(admin_database_url, sql, params)
    return None if row is None else row[0]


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


def _seed_operator(stores, login):
    manager, north, _, _ = stores
    member = str(uuid4())
    with manager.command(manager.switch(north["store"])) as ctx:
        change_member(ctx, member, role="OPERATOR", login=login)
    return member


def test_settings_store_selection_roundtrip_rejects_stale_version_and_records_exact_rows(
        stores, app_database_url, admin_database_url):
    manager, north, _, login = stores
    tenant = north["store"]
    member = _seed_operator(stores, login)
    directory = lambda _conn, t, a: login if (t, a) == (tenant, member) else None
    path = "/v1/settings"
    with selected_merchant_store(stores, app_database_url, member_login=directory) as app:
        first = _call(app, "/v1/context", "merchant")[1]
        snap = lambda view: {"HTTP_X_STORE_SNAPSHOT": view["store_snapshot"]}
        before = _call(app, path, "merchant", headers=snap(first))[1]
        _, again = switch_back(app)
        body = dict(member=member, change="VIEWER", expected_version=before["version"])
        headers = dict(snap(again), HTTP_IDEMPOTENCY_KEY="settings-aba")
        assert _call(app, path + "/permissions", "merchant", method="POST", body=body, headers=headers)[0] == 409
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.settings.permissions' AND idempotency_key='settings-aba'",
            (tenant,)) == 0
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND action='MEMBER' AND subject=%s",
            (tenant, member)) == 1
        refreshed = _call(app, path, "merchant", headers=snap(again))[1]
        assert refreshed["version"] != before["version"]
        body["expected_version"] = refreshed["version"]
        assert _call(app, path + "/permissions", "merchant", method="POST", body=body, headers=headers)[0] == 200
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.settings.permissions' AND idempotency_key='settings-aba'",
            (tenant,)) == 1
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND action='MEMBER' AND subject=%s",
            (tenant, member)) == 2


@pytest.mark.parametrize("mode", ["revoked", "expiry"])
def test_settings_lock_wait_revocation_and_expiry_block_write_and_replay(
        stores, app_database_url, admin_database_url, mode):
    manager, north, _, login = stores
    tenant = north["store"]
    member = _seed_operator(stores, login)
    directory = lambda _conn, t, a: login if (t, a) == (tenant, member) else None
    sid = str(uuid4())
    path = "/v1/settings"
    # 1. 初次寫入在等鎖期間撤權或到期：403，無 scope_event、無 idempotency_key_record。
    deadline = (admin_fetchone(admin_database_url, "SELECT clock_timestamp()")[0] + timedelta(seconds=5)).isoformat()
    app = merchant_store(stores, app_database_url, member_login=directory,
                         expires_at=deadline if mode == "expiry" else None, session_id=sid)
    before = _call(app, path, "north")[1]
    body = dict(member=member, change="VIEWER", expected_version=before["version"])
    key = f"settings-lock-{mode}"
    status, _ = run_under_lock_wait(
        admin_database_url, command_lock_key(tenant, manager.actor, "settings", "permissions", key),
        lambda: _call(app, path + "/permissions", "north", method="POST", body=body,
                      headers={"HTTP_IDEMPOTENCY_KEY": key}),
        mode=mode, tenant_id=tenant, actor_id=manager.actor, deadline=deadline)
    assert status == 403
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.settings.permissions' AND idempotency_key=%s",
        (tenant, key)) == 0
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND action='MEMBER' AND subject=%s",
        (tenant, member)) == 1
    if mode == "revoked":
        with psycopg.connect(admin_database_url, autocommit=True) as admin:
            admin.execute("UPDATE store_membership SET revoked_at=NULL WHERE tenant_id=%s AND actor_id=%s",
                          (tenant, manager.actor))

    # 2. 先成功寫入，再於等鎖期間撤權或到期重播原鍵：403，筆數維持 1/2。
    replay_sid = str(uuid4())
    replay_key = f"settings-replay-{mode}"
    writer_app = merchant_store(stores, app_database_url, member_login=directory, session_id=replay_sid)
    writer_before = _call(writer_app, path, "north")[1]
    replay_body = dict(member=member, change="VIEWER", expected_version=writer_before["version"])
    assert _call(writer_app, path + "/permissions", "north", method="POST", body=replay_body,
                 headers={"HTTP_IDEMPOTENCY_KEY": replay_key})[0] == 200
    replay_deadline = (admin_fetchone(admin_database_url, "SELECT clock_timestamp()")[0] + timedelta(seconds=5)).isoformat()
    replay_app = merchant_store(stores, app_database_url, member_login=directory,
                                expires_at=replay_deadline if mode == "expiry" else None, session_id=replay_sid)
    status, _ = run_under_lock_wait(
        admin_database_url, command_lock_key(tenant, manager.actor, "settings", "permissions", replay_key),
        lambda: _call(replay_app, path + "/permissions", "north", method="POST", body=replay_body,
                      headers={"HTTP_IDEMPOTENCY_KEY": replay_key}),
        mode=mode, tenant_id=tenant, actor_id=manager.actor, deadline=replay_deadline)
    assert status == 403
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.settings.permissions' AND idempotency_key=%s",
        (tenant, replay_key)) == 1
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND action='MEMBER' AND subject=%s",
        (tenant, member)) == 2


def test_settings_concurrent_same_key_replay_and_different_payload_conflict(
        stores, app_database_url, admin_database_url):
    manager, north, _, login = stores
    tenant = north["store"]
    member = _seed_operator(stores, login)
    directory = lambda _conn, t, a: login if (t, a) == (tenant, member) else None
    app = merchant_store(stores, app_database_url, member_login=directory)
    path = "/v1/settings"
    before = _call(app, path, "north")[1]
    body = dict(member=member, change="VIEWER", expected_version=before["version"])
    key = "settings-concurrent"
    call_once = lambda: _call(app, path + "/permissions", "north", method="POST", body=body,
                              headers={"HTTP_IDEMPOTENCY_KEY": key})
    first, second = run_concurrent_same_key(
        admin_database_url, command_lock_key(tenant, manager.actor, "settings", "permissions", key),
        call_once, call_once)
    assert first == second == (200, {"status": "APPLIED", "reassigned_work_ids": []})
    assert _call(app, path + "/permissions", "north", method="POST", body=dict(body, change="MANAGER"),
                 headers={"HTTP_IDEMPOTENCY_KEY": key})[0] == 400
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.settings.permissions' AND idempotency_key=%s",
        (tenant, key)) == 1
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM scope_event WHERE tenant_id=%s AND action='MEMBER' AND subject=%s",
        (tenant, member)) == 2
