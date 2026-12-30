"""正式 AUTHORITY_GRANT 由核准、暫停、恢復至撤回。只模擬部署端身分核對。"""
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest

from db.repository import full_v1
from services.authorization.repository import PostgresAuthorizationRepository
from services.authorization.service import AuthorizationService
from services.authorization.temporal import parse_timestamp
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_merchant_settings import (
    admin_fetchone, admin_scalar, command_lock_key, install, merchant_store,
    run_concurrent_same_key, run_under_lock_wait, selected_merchant_store, stores, switch_back,
)
from tests.full_v1.application.test_merchant_rules import PATH, proposal, propose


__all__ = ("install", "stores")


class _SimpleAuthority:
    def __init__(self, tenant, actor_id):
        self.tenant = tenant
        self.actor = {"actor_kind": "EMPLOYEE", "actor_id": actor_id}

    def permits(self, store, actor, action, verified_ref, resource):
        if store != self.tenant or actor != self.actor:
            return False
        if action == "preview_standing_rule_impact":
            return resource is None and bool(verified_ref)
        return action in {"approve_decision", "retain_approval", "revoke_approval", "reject_decision",
                          "get_standing_rule", "pause_standing_rule", "resume_standing_rule"} and bool(resource)


@pytest.mark.parametrize("revise_order", [False, True])
def test_store_rules_control_one_approval_without_issuing_an_execution(stores, app_database_url, revise_order):
    manager, north, south, _ = stores
    tenant = north["store"]

    class Authority:
        reschedule = False

        def permits(self, store, actor, action, verified_ref, resource):
            if store != tenant or actor != {"actor_kind": "EMPLOYEE", "actor_id": manager.actor}:
                return False
            if action == "preview_standing_rule_impact":
                if self.reschedule:
                    # 模擬同一訂單在第二條連線完成改期，查回權限後不可批准原版。
                    self.reschedule = False
                    with full_v1.store_transaction(manager.conn, tenant_id=tenant, actor_id=manager.actor) as conn:
                        conn.execute("SET LOCAL lock_timeout = '2s'")
                        assert conn.execute("""UPDATE order_record SET revision=revision+1
                            WHERE tenant_id=%s AND id=%s AND revision=1""", (tenant, north["order"])).rowcount == 1
                return resource is None and bool(verified_ref)
            return action in {"approve_decision", "retain_approval", "revoke_approval", "reject_decision",
                              "get_standing_rule", "pause_standing_rule", "resume_standing_rule"} and bool(resource)

    authority = Authority()
    with manager.command(manager.switch(tenant)) as ctx:
        now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
        rule = proposal(tenant, north["work"], north["order"], north["account"], (now + timedelta(hours=1)).isoformat())
        propose(ctx.conn, authority, rule, now)
    app = merchant_store(stores, app_database_url, authority=authority)

    def view():
        status, result = _call(app, PATH, "north")
        assert status == 200
        return result["rules"]

    def command(action, item, key, token="north"):
        headers = {"HTTP_IDEMPOTENCY_KEY": key}
        body = dict(rule=item["rule"], expected_version=item["version"])
        if action == "save":
            body.update(revision=item["revision"], payload_hash=item["payload_hash"])
            headers["HTTP_X_APPROVAL_NONCE"] = item["nonce"]
        return _call(app, PATH + "/" + action, token, method="POST", body=body, headers=headers)

    assert "rules" in _call(app, "/v1/context", "north")[1]["available_views"]
    assert _call(app, PATH, "south") == (200, {"rules": []})
    draft, = view()
    assert command("preview", draft, "p", token="south")[0] == 403
    status, displayed = command("preview", draft, "p")
    assert status == 200 and displayed["coverage"] == "SINGLE_EFFECTIVE_RULE"
    assert draft["conditions"] == displayed["conditions"] == {k: v for k, v in rule.items() if k != "root_business_key"}
    assert rule["root_business_key"] not in str(displayed) and "effective_expires_at" not in displayed
    authority.reschedule = revise_order
    receipt = command("save", displayed, "s")
    if revise_order:
        assert receipt[0] == 409
        changed, = view()
        assert changed["status"] == "CHANGED" and not changed["approval_id"]
        with manager.command(manager.switch(tenant)) as ctx:
            repo = PostgresAuthorizationRepository(ctx.conn, tenant_id=tenant, authority=authority)
            assert repo.get_decision_latest(tenant, draft["rule"])["status"] == "PENDING"
            assert not repo.peek_nonce(displayed["nonce"])["consumed"]
        return
    assert receipt[0] == 200 and command("save", displayed, "s") == receipt
    active, = view()
    assert active["status"] == "ACTIVE" and active["remaining"] == 2
    assert active["conditions"] == displayed["conditions"]
    assert active["effective_expires_at"] == rule["expires_at"]
    original = active["approval_id"]
    paused = command("pause", active, "pause")
    assert paused[0] == 200 and command("pause", active, "pause") == paused
    stopped, = view()
    assert (stopped["status"], stopped["control_sequence"], stopped["approval_id"]) == ("PAUSED", 1, original)
    assert command("save", displayed, "other")[0] == 409
    assert command("resume", stopped, "resume", token="south")[0] == 403
    with manager.command(manager.switch(tenant)) as ctx:
        repo = PostgresAuthorizationRepository(ctx.conn, tenant_id=tenant, authority=authority)
        assert repo.get_grant(tenant, original) is None
        assert repo.get_approval(tenant, original)["approved_payload"] == rule
    resumed = command("resume", stopped, "resume")
    assert resumed[0] == 200 and command("resume", stopped, "resume") == resumed
    current, = view()
    assert (current["status"], current["control_sequence"], current["approval_id"]) == ("ACTIVE", 2, original)
    assert current["rule"] == active["rule"] and current["remaining"] == active["remaining"]
    assert command("pause", active, "stale")[0] == 409
    assert command("withdraw", current, "stop")[0] == 200
    final, = view()
    assert final["status"] == "WITHDRAWN" and final["actions"] == []
    assert command("resume", stopped, "again")[0] == 409
    with manager.command(manager.switch(tenant)) as ctx:
        repo = PostgresAuthorizationRepository(ctx.conn, tenant_id=tenant, authority=authority)
        assert repo.get_grant(tenant, original) is None
        assert [(c["sequence"], c["action"]) for c in repo.list_standing_rule_controls(tenant, original)] == [
            (1, "PAUSE"), (2, "RESUME")]
        assert not repo.find_authorizations_referencing_approval(tenant, original)


def _seed_rule(stores, authority, *, version="availability-v1", hours=2):
    manager, north, _, _ = stores
    tenant = north["store"]
    with manager.command(manager.switch(tenant)) as ctx:
        now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]
        rule = proposal(tenant, north["work"], north["order"], north["account"], (now + timedelta(hours=hours)).isoformat())
        rule["service_or_policy_version"] = version
        propose(ctx.conn, authority, rule, now)
        return rule, now


def test_rules_preview_preserves_overlapping_segments_and_rejects_stale_save_in_postgres(
        stores, app_database_url, admin_database_url):
    manager, north, _, _ = stores
    tenant = north["store"]
    authority = _SimpleAuthority(tenant, manager.actor)
    v1_payload, now = _seed_rule(stores, authority, version="availability-v1", hours=2)
    app = merchant_store(stores, app_database_url, authority=authority)

    def send(action, item, key):
        headers = {"HTTP_IDEMPOTENCY_KEY": key}
        body = dict(rule=item["rule"], expected_version=item["version"])
        if action == "save":
            body.update(revision=item["revision"], payload_hash=item["payload_hash"])
            headers["HTTP_X_APPROVAL_NONCE"] = item["nonce"]
        return _call(app, PATH + "/" + action, "north", method="POST", body=body, headers=headers)

    v1_draft, = _call(app, PATH, "north")[1]["rules"]
    _, v1_preview = send("preview", v1_draft, "v1-p")
    assert send("save", v1_preview, "v1-s")[0] == 200
    v1_active, = _call(app, PATH, "north")[1]["rules"]
    effective = now + timedelta(hours=1)
    with manager.command(manager.switch(tenant)) as ctx:
        svc = AuthorizationService(PostgresAuthorizationRepository(ctx.conn, tenant_id=tenant, authority=authority))
        svc.revoke_approval(tenant_id=tenant, approval_id=v1_active["approval_id"], revoked_by=authority.actor,
                            reason="定時撤回", created_at=now.isoformat(), effective_at=effective.isoformat())
    v2_payload = dict(v1_payload, root_business_key="policy:" + str(uuid4()), service_or_policy_version="availability-v2")
    with manager.command(manager.switch(tenant)) as ctx:
        propose(ctx.conn, authority, v2_payload, now)

    rows = _call(app, PATH, "north")[1]["rules"]
    v2_draft = next(r for r in rows if r["conditions"]["service_or_policy_version"] == "availability-v2")
    status, stale_preview = send("preview", v2_draft, "v2-p-stale")
    assert status == 200 and stale_preview["coverage"] == "SINGLE_EFFECTIVE_RULE"
    segment, = stale_preview["overlapping_rules"]
    assert segment["rule"] == v1_active["rule"] and segment["status"] == "ACTIVE" and segment["effective"] is True
    assert segment["effective_expires_at"] == v1_active["effective_expires_at"]
    assert parse_timestamp(segment["scheduled_revocation_at"]) == effective
    for hidden in (v1_payload["root_business_key"], "定時撤回", v1_active["approval_id"], "authorization_id"):
        assert hidden not in str(stale_preview)

    v1_sched = next(r for r in rows if r["rule"] == v1_active["rule"])
    assert send("pause", v1_sched, "v1-pause")[0] == 200
    assert send("save", stale_preview, "v2-s-stale")[0] == 409
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM approval_record WHERE tenant_id=%s", (tenant,)) == 1
    status, fresh_preview = send("preview", v2_draft, "v2-p-fresh")
    assert status == 200 and fresh_preview["overlapping_rules"][0]["status"] == "PAUSED"
    assert send("save", fresh_preview, "v2-s-fresh")[0] == 200
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM approval_record WHERE tenant_id=%s", (tenant,)) == 2


def test_rules_store_selection_roundtrip_rejects_stale_version(
        stores, app_database_url, admin_database_url):
    manager, north, _, _ = stores
    tenant = north["store"]
    authority = _SimpleAuthority(tenant, manager.actor)
    _seed_rule(stores, authority)
    with selected_merchant_store(stores, app_database_url, authority=authority) as app:
        first = _call(app, "/v1/context", "merchant")[1]
        snap = lambda view: {"HTTP_X_STORE_SNAPSHOT": view["store_snapshot"]}
        draft, = _call(app, PATH, "merchant", headers=snap(first))[1]["rules"]
        _, again = switch_back(app)
        body = {"rule": draft["rule"], "expected_version": draft["version"]}
        headers = dict(snap(again), HTTP_IDEMPOTENCY_KEY="rules-aba")
        assert _call(app, PATH + "/preview", "merchant", method="POST", body=body, headers=headers)[0] == 409
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.rules.preview' AND idempotency_key='rules-aba'",
            (tenant,)) == 0
        refreshed, = _call(app, PATH, "merchant", headers=snap(again))[1]["rules"]
        assert refreshed["version"] != draft["version"]
        body["expected_version"] = refreshed["version"]
        assert _call(app, PATH + "/preview", "merchant", method="POST", body=body, headers=headers)[0] == 200
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM approval_record WHERE tenant_id=%s", (tenant,)) == 0
        assert admin_scalar(admin_database_url,
            "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.rules.preview' AND idempotency_key='rules-aba'",
            (tenant,)) == 1


@pytest.mark.parametrize("mode", ["revoked", "expiry"])
def test_rules_lock_wait_revocation_and_expiry_block_save_and_replay(
        stores, app_database_url, admin_database_url, mode):
    manager, north, _, _ = stores
    tenant = north["store"]
    authority = _SimpleAuthority(tenant, manager.actor)
    _seed_rule(stores, authority)
    sid = str(uuid4())
    writer = merchant_store(stores, app_database_url, authority=authority, session_id=sid)
    draft, = _call(writer, PATH, "north")[1]["rules"]
    status, preview = _call(writer, PATH + "/preview", "north", method="POST",
                            body=dict(rule=draft["rule"], expected_version=draft["version"]),
                            headers={"HTTP_IDEMPOTENCY_KEY": f"rules-p-{mode}"})
    assert status == 200
    save_body = dict(rule=preview["rule"], expected_version=preview["version"],
                     revision=preview["revision"], payload_hash=preview["payload_hash"])
    save_key = f"rules-save-{mode}"
    headers = {"HTTP_IDEMPOTENCY_KEY": save_key, "HTTP_X_APPROVAL_NONCE": preview["nonce"]}

    deadline = (admin_fetchone(admin_database_url, "SELECT clock_timestamp()")[0] + timedelta(seconds=5)).isoformat()
    guarded = merchant_store(stores, app_database_url, authority=authority,
                             expires_at=deadline if mode == "expiry" else None, session_id=sid)
    status, _ = run_under_lock_wait(
        admin_database_url, command_lock_key(tenant, manager.actor, "rules", "save", save_key),
        lambda: _call(guarded, PATH + "/save", "north", method="POST", body=save_body, headers=headers),
        mode=mode, tenant_id=tenant, actor_id=manager.actor, deadline=deadline)
    assert status == 403
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM approval_record WHERE tenant_id=%s", (tenant,)) == 0
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.rules.save' AND idempotency_key=%s",
        (tenant, save_key)) == 0
    if mode == "revoked":
        with psycopg.connect(admin_database_url, autocommit=True) as admin:
            admin.execute("UPDATE store_membership SET revoked_at=NULL WHERE tenant_id=%s AND actor_id=%s",
                          (tenant, manager.actor))

    assert _call(writer, PATH + "/save", "north", method="POST", body=save_body, headers=headers)[0] == 200
    replay_deadline = (admin_fetchone(admin_database_url, "SELECT clock_timestamp()")[0] + timedelta(seconds=5)).isoformat()
    replayer = merchant_store(stores, app_database_url, authority=authority,
                              expires_at=replay_deadline if mode == "expiry" else None, session_id=sid)
    status, _ = run_under_lock_wait(
        admin_database_url, command_lock_key(tenant, manager.actor, "rules", "save", save_key),
        lambda: _call(replayer, PATH + "/save", "north", method="POST", body=save_body, headers=headers),
        mode=mode, tenant_id=tenant, actor_id=manager.actor, deadline=replay_deadline)
    assert status == 403
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM approval_record WHERE tenant_id=%s", (tenant,)) == 1
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.rules.save' AND idempotency_key=%s",
        (tenant, save_key)) == 1


def test_rules_concurrent_same_key_replay_and_different_payload_conflict(
        stores, app_database_url, admin_database_url):
    manager, north, _, _ = stores
    tenant = north["store"]
    authority = _SimpleAuthority(tenant, manager.actor)
    _seed_rule(stores, authority)
    app = merchant_store(stores, app_database_url, authority=authority)
    draft, = _call(app, PATH, "north")[1]["rules"]
    status, preview = _call(app, PATH + "/preview", "north", method="POST",
                            body=dict(rule=draft["rule"], expected_version=draft["version"]),
                            headers={"HTTP_IDEMPOTENCY_KEY": "rules-p-conc"})
    assert status == 200
    save_body = dict(rule=preview["rule"], expected_version=preview["version"],
                     revision=preview["revision"], payload_hash=preview["payload_hash"])
    key = "rules-save-conc"
    headers = {"HTTP_IDEMPOTENCY_KEY": key, "HTTP_X_APPROVAL_NONCE": preview["nonce"]}
    call_once = lambda: _call(app, PATH + "/save", "north", method="POST", body=save_body, headers=headers)
    first, second = run_concurrent_same_key(
        admin_database_url, command_lock_key(tenant, manager.actor, "rules", "save", key),
        call_once, call_once)
    assert first[0] == 200 and first == second
    assert _call(app, PATH + "/save", "north", method="POST",
                 body=dict(save_body, expected_version="different"), headers=headers)[0] == 400
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM approval_record WHERE tenant_id=%s", (tenant,)) == 1
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='store.rules.save' AND idempotency_key=%s",
        (tenant, key)) == 1
    active, = _call(app, PATH, "north")[1]["rules"]
    assert _call(app, PATH + "/pause", "north", method="POST",
                 body=dict(rule=active["rule"], expected_version=active["version"]),
                 headers={"HTTP_IDEMPOTENCY_KEY": "rules-pause-conc"})[0] == 200
    assert admin_scalar(admin_database_url,
        "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='authorization.standing_rule_control'",
        (tenant,)) == 1
