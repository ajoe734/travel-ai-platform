"""正式 AUTHORITY_GRANT 由核准、暫停、恢復至撤回。只模擬部署端身分核對。"""
from datetime import timedelta

import pytest

from db.repository import full_v1
from services.authorization.repository import PostgresAuthorizationRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_application.test_merchant_settings import install, merchant_store, stores
from tests.full_v1.application.test_merchant_rules import PATH, proposal, propose


__all__ = ("install", "stores")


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
