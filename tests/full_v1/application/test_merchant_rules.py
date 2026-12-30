"""只替代 PostgreSQL 和部署身分目錄。HTTP 走原授權、批准與撤回服務。"""
import json
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from services.application.threads import create_application
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.authorization.temporal import parse_timestamp
from tests.full_v1.application.test_http_entrypoint import ACTOR, TENANT, call, managed_store
from tests.full_v1.application.test_merchant_settings import merchant
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult


__all__ = ("managed_store", "merchant", "rules")


PATH = "/v1/rules"
ACCOUNT = "10000000-0000-4000-8000-000000000020"


class Authority:
    allowed = True
    denied = None

    def permits(self, tenant, actor, action, verified_ref, resource):
        if not self.allowed or tenant != TENANT or actor != ACTOR or action == self.denied:
            return False
        if action == "preview_standing_rule_impact":
            return resource is None and bool(verified_ref)
        return bool(resource)


def proposal(tenant, work, order, account, expiry):
    item = dict(item_id="availability", operation="availability.read", purpose="AVAILABILITY",
                account=account, channel="OTA", resource_ref=ref(tenant, order),
                resource_revision=1, expires_at=expiry)
    return dict(schema_version="1.0", canonicalization_version="travel-canonical-json-v1",
                tenant_id=tenant, work_id=ref(tenant, work), work_revision=1, owner_revision=0,
                target_type="ORDER", target_id=item["resource_ref"], target_revision=1,
                root_business_key="policy:" + str(uuid4()), service_or_policy_version="availability-v1",
                operation=item["operation"], purpose=item["purpose"], expires_at=expiry,
                data_purpose="查房", customer_impact="唯讀", required_consent_refs=[],
                approval_option_id="approve", manifest_items=[item], max_uses=2, principal_kind="AI_AGENT",
                resource_scope="TENANT_TARGET_TYPE")


def propose(conn, authority, payload, now):
    tenant = payload["tenant_id"]
    svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=authority))
    return svc.create_decision(tenant_id=tenant, work_id=payload["work_id"], decision_type="AUTHORITY_GRANT",
        options=[dict(option_id="approve", description="批准"), dict(option_id="withdraw", description="撤回")],
        display_payload=payload, target_revision=1, expires_at=payload["expires_at"],
        requested_role="EMPLOYEE", created_at=now.isoformat())[0]


@pytest.fixture
def rules(merchant, monkeypatch):
    config, db, users = merchant
    db.approvals, db.decisions, db.revoked = {}, {}, {}
    db.controls = defaultdict(list)
    db.consumed, db.owner, db.target_current = 0, 0, True
    authority = config["onboarding"].authority = Authority()
    execute = db.execute

    def query(sql, params=()):
        text = " ".join(sql.split())
        if "INSERT INTO idempotency_key_record" in text and hasattr(params[-1], "obj"):
            if params[2] == "authorization.standing_rule_control":
                assert params[0] == TENANT
                db.controls[params[1]].append(params[5].obj)
            assert params[:4] not in db.keys
            db.keys[params[:4]] = params[4], params[5].obj
            return _FakeResult()
        if "SELECT response_snapshot FROM idempotency_key_record" in text:
            assert params[0] == TENANT and "authorization.standing_rule_control" in text
            return _FakeResult(rows=[(control,) for control in db.controls[params[1]]])
        if "SELECT a.id FROM approval_record a" in text:
            assert params[0] == TENANT
            if len(params) == 1:
                return _FakeResult(rows=[(aid,) for aid in db.approvals])
            return _FakeResult((params[1],) if params[1] in db.approvals else None)
        if "INSERT INTO decision_request" in text:
            tenant, rule, rev, work, kind, options, digest, target, expiry, role, content = params
            db.decisions[rule] = [tenant, rule, rev, work, kind, "PENDING", [], json.loads(options), None, None,
                                  json.loads(content), digest, "travel-canonical-json-v1", target, expiry, role, db.today]
            return _FakeResult()
        if "UPDATE decision_request SET context_refs" in text:
            db.decisions[params[2]][6] = params[0].obj
            return _FakeResult()
        if "UPDATE decision_request SET status" in text:
            decision = db.decisions[params[2]]
            assert decision[5] == "PENDING"
            decision[5] = "APPROVED" if "'APPROVED'" in text else "REJECTED"
            decision[8] = params[0]
            return _FakeResult((decision[1],))
        if "FROM decision_request d JOIN work" in text:
            rows = []
            for rule, decision in db.decisions.items():
                approval = next((row for row in db.approvals.values() if row[2] == rule), None)
                aid = approval and approval[1]
                revocation = db.revoked.get(aid)
                reason = revocation["reason"] if revocation and revocation["effective_at"] <= params[0] else None
                rows.append((rule, aid, approval and approval[4], approval and approval[11],
                             approval and approval[12], reason, 1, db.owner, ACCOUNT, "OPEN", "RUNNING",
                             db.target_current))
            return _FakeResult(rows=rows)
        if "FROM order_record o JOIN work w" in text:
            assert params in {(TENANT, d[3], d[10]["target_id"]["id"], d[13]) for d in db.decisions.values()}
            return _FakeResult((1,) if db.target_current else None)
        if "FROM decision_request WHERE" in text:
            return _FakeResult(db.decisions.get(params[1]))
        if "INSERT INTO approval_record" in text:
            row = list(params)
            for n in (4, 6, 9):
                row[n] = json.loads(row[n])
            row.insert(8, "travel-canonical-json-v1")
            db.approvals[row[1]] = [*row, db.today]
            return _FakeResult()
        if "FROM approval_record WHERE" in text:
            return _FakeResult(db.approvals.get(params[1]))
        if "INSERT INTO approval_revocation" in text:
            tenant, rid, aid, _, reason, effective = params
            assert aid not in db.revoked
            db.revoked[aid] = dict(tenant_id=tenant, id=rid, approval_id=aid, reason=reason,
                                   effective_at=parse_timestamp(effective))
            return _FakeResult()
        if "FROM approval_revocation" in text:
            row = db.revoked.get(params[1])
            if row is None:
                return _FakeResult()
            if len(params) == 3:
                scheduled = row["effective_at"] > parse_timestamp(params[2])
                if scheduled != ("effective_at >" in text):
                    return _FakeResult()
            return _FakeResult((row,) if "to_jsonb(r)" in text else (1,))
        if "FROM execution_authorization ea" in text:
            assert params[0] == TENANT
            return _FakeResult(rows=[(f"auth-{idx}", "work", db.case, f"operation-{idx}", db.today, None)
                                     for idx in range(db.consumed)])
        if "SELECT id FROM execution_authorization" in text:
            return _FakeResult(rows=[(f"auth-{idx}",) for idx in range(db.consumed)])
        if "FROM execution_authorization" in text:
            return _FakeResult((db.consumed,) if "count(*)" in text else None)
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    payload = proposal(TENANT, str(uuid4()), str(uuid4()), ACCOUNT, (db.today + timedelta(hours=2)).isoformat())
    propose(db, authority, payload, db.today)
    return create_application(**config), db, users, authority


def listing(app):
    status, result, _ = call(app, "GET", PATH)
    assert status == 200
    return result["rules"]


def send(app, action, row, key, **changes):
    body = {"rule": row["rule"], "expected_version": row["version"]}
    headers = {"HTTP_IDEMPOTENCY_KEY": key}
    if action == "save":
        headers["HTTP_X_APPROVAL_NONCE"] = row["nonce"]
        body.update(revision=row["revision"], payload_hash=row["payload_hash"])
    return call(app, "POST", PATH + "/" + action, body=dict(body, **changes), headers=headers)[:2]


def test_rule_approval_consumes_the_preview_once_and_pause_keeps_only_remaining_uses(rules):
    app, db, users, authority = rules
    draft, = listing(app)
    assert draft["status"] == "PENDING" and "preview" in draft["actions"]
    status, preview = send(app, "preview", draft, "p")
    assert status == 200 and not db.approvals
    assert preview["conditions"] == draft["conditions"] and preview["coverage"] == "SINGLE_EFFECTIVE_RULE"
    assert preview["overlapping_rules"] == []
    assert preview["nonce"] not in str(db.keys)
    assert send(app, "save", preview, "s", payload_hash="f" * 64)[0] == 409
    assert send(app, "save", dict(preview, nonce="unknown"), "s")[0] == 403
    receipt = send(app, "save", preview, "s")
    assert receipt[0] == 200 and send(app, "save", preview, "s") == receipt and len(db.approvals) == 1
    db.consumed = 1
    active, = listing(app)
    assert active["remaining"] == 1 and active["status"] == "ACTIVE"
    aid = active["approval_id"]
    paused = send(app, "pause", active, "pause")
    assert paused[0] == 200 and send(app, "pause", active, "pause") == paused
    assert paused[1]["affected"] == [{"authorization_id": "auth-0", "outcome": "NOT_YET_DISPATCHED_BLOCKED"}]
    assert not db.revoked and len(db.decisions) == len(db.approvals) == 1
    stopped, = listing(app)
    assert (stopped["approval_id"], stopped["status"], stopped["control_sequence"]) == (aid, "PAUSED", 1)
    assert stopped["remaining"] == 1 and stopped["actions"] == ["resume", "withdraw"]
    assert send(app, "resume", active, "stale")[0] == 409
    db.owner += 1
    assert send(app, "resume", stopped, "stale-owner")[0] == 409
    db.owner -= 1
    resumed = send(app, "resume", stopped, "resume")
    assert resumed[0] == 200 and send(app, "resume", stopped, "resume") == resumed
    current, = listing(app)
    assert (current["approval_id"], current["status"], current["control_sequence"]) == (aid, "ACTIVE", 2)
    assert current["remaining"] == 1 and current["conditions"] == active["conditions"]
    assert [r["action"] for r in db.controls[aid]] == ["PAUSE", "RESUME"]
    assert send(app, "pause", active, "old-active")[0] == 409
    assert send(app, "withdraw", current, "w")[0] == 200
    final, = listing(app)
    assert final["status"] == "WITHDRAWN" and final["actions"] == []
    assert send(app, "resume", stopped, "new-attempt")[0] == 409
    assert len(db.revoked) == len(db.decisions) == len(db.approvals) == 1


def schedule_withdrawal(db, authority, aid):
    effective = db.today + timedelta(hours=1)
    service = AuthorizationService(PostgresAuthorizationRepository(db, tenant_id=TENANT, authority=authority))
    service.revoke_approval(tenant_id=TENANT, approval_id=aid, revoked_by=ACTOR, reason="定時撤回",
                            created_at=db.today.isoformat(), effective_at=effective.isoformat())
    return effective


def test_scheduled_withdrawal_invalidates_old_controls_and_takes_effect_once(rules):
    app, db, _, authority = rules
    draft, = listing(app)
    _, preview = send(app, "preview", draft, "p")
    assert send(app, "save", preview, "s")[0] == 200
    active, = listing(app)
    aid = active["approval_id"]
    authority.denied = "revoke_approval"
    pause_only, = listing(app)
    assert pause_only["actions"] == ["pause"]
    authority.denied = None
    effective = schedule_withdrawal(db, authority, aid)

    scheduled, = listing(app)
    assert scheduled["status"] == "ACTIVE" and scheduled["actions"] == ["pause"]
    assert parse_timestamp(scheduled["scheduled_revocation_at"]) == effective
    assert "定時撤回" not in str(scheduled)
    assert send(app, "withdraw", active, "withdraw")[0] == 409
    authority.denied = "revoke_approval"
    assert send(app, "pause", pause_only, "old")[0] == 409
    assert not db.controls[aid]
    authority.denied = None
    assert send(app, "pause", scheduled, "pause")[0] == 200
    paused, = listing(app)
    assert paused["actions"] == ["resume"]
    db.today = effective
    final, = listing(app)
    assert final["status"] == "WITHDRAWN" and not final["actions"]
    assert "scheduled_revocation_at" not in final
    assert send(app, "resume", paused, "resume")[0] == 409
    assert [r["action"] for r in db.controls[aid]] == ["PAUSE"]
    assert db.revoked[aid]["effective_at"] == effective


def test_rule_needs_live_authority_same_session_scope_version_and_unique_grant(rules):
    app, db, users, authority = rules
    draft, = listing(app)
    assert send(app, "preview", draft, "p", max_uses=100)[0] == 400
    assert send(app, "preview", draft, "p", rule=str(uuid4()))[0] == 403
    _, preview = send(app, "preview", draft, "p")
    original = users["Bearer merchant"]
    users["Bearer merchant"] = replace(original, session_id=str(uuid4()))
    assert send(app, "save", preview, "s")[0] == 409
    users["Bearer merchant"] = original
    db.owner += 1
    assert send(app, "save", preview, "s")[0] == 409
    db.owner -= 1
    db.target_current = False
    assert send(app, "save", preview, "s")[0] == 409
    db.target_current = True
    authority.allowed = False
    assert not listing(app)[0]["actions"] and send(app, "save", preview, "s")[0] in (403, 409)
    authority.allowed = True
    assert send(app, "save", preview, "s")[0] == 200
    propose(db, authority, dict(preview["conditions"], root_business_key="policy:" + str(uuid4())), db.today)
    active = next(r for r in listing(app) if r["status"] == "ACTIVE")
    conflict = next(r for r in listing(app) if r["status"] == "CONFLICT")
    assert "preview" not in conflict["actions"] and send(app, "preview", conflict, "blocked")[0] == 409
    assert send(app, "withdraw", active, "withdraw")[0] == 200
    pending = next(r for r in listing(app) if r["status"] == "PENDING")
    db.today += timedelta(hours=3)
    assert send(app, "preview", pending, "expired")[0] == 409
    assert len(db.approvals) == 1
    db.role = "OPERATOR"
    assert call(app, "GET", PATH)[0] == 403


@pytest.mark.parametrize("change", [
    lambda p: p.update(access_token="not-for-display"),
    lambda p: p.update(customer_impact={"note": "unexpected"}),
    lambda p: p["target_id"].update(tenant_id=str(uuid4())),
    lambda p: p["manifest_items"][0].update(credential_ref="private"),
    lambda p: p["manifest_items"][0]["resource_ref"].update(tenant_id=str(uuid4())),
    lambda p: p["manifest_items"][0].update(amount={"amount_minor_units": 90}),
    lambda p: p.update(vertical_scope={"lodging": "v1", "tenant_id": str(uuid4())}),
])
def test_rule_never_displays_or_approves_partial_or_foreign_conditions(rules, change):
    app, db, _, _ = rules
    draft, = listing(app)
    _, preview = send(app, "preview", draft, "preview")
    decision = db.decisions[draft["rule"]]
    change(decision[10])
    decision[11] = payload_hash(decision[10])
    assert not listing(app)
    assert send(app, "preview", draft, "again")[0] == 403
    assert send(app, "save", preview, "save")[0] == 403
    assert not db.approvals and not db.revoked


def test_rule_preserves_money_and_vertical_and_blocks_conflict_with_unreadable_grant(rules):
    app, db, _, authority = rules
    draft, = listing(app)
    decision = db.decisions[draft["rule"]]
    payload = decision[10]
    payload.update(vertical="lodging", vertical_version="v1")
    payload["manifest_items"][0]["amount"] = dict(amount_minor_units="900", currency="TWD", currency_scale_ref="v1")
    decision[11] = payload_hash(payload)
    row, = listing(app)
    assert row["conditions"] == {k: v for k, v in payload.items() if k != "root_business_key"}
    assert payload["root_business_key"] not in str(row)
    _, preview = send(app, "preview", row, "preview")
    assert send(app, "save", preview, "save")[0] == 200
    assert preview["conditions"] == row["conditions"] and payload["root_business_key"] not in str(preview)
    assert next(iter(db.approvals.values()))[6] == payload
    propose(db, authority, dict(payload, root_business_key="policy:" + str(uuid4())), db.today)
    next(iter(db.approvals.values()))[4]["secret"] = "private"
    pending, = listing(app)
    assert pending["status"] == "CONFLICT" and "preview" not in pending["actions"]
    assert send(app, "preview", pending, "again")[0] == 409


def test_rule_rechecks_live_preview_and_resume_rights_and_original_approver(rules):
    app, db, _, authority = rules
    draft, = listing(app)
    _, preview = send(app, "preview", draft, "p")
    authority.denied = "preview_standing_rule_impact"
    assert "preview" not in listing(app)[0]["actions"]
    assert send(app, "save", preview, "s")[0] == 403 and not db.approvals
    authority.denied = None
    assert send(app, "save", preview, "s")[0] == 200
    active, = listing(app)
    assert send(app, "pause", active, "pause")[0] == 200
    paused, = listing(app)
    authority.denied = "resume_standing_rule"
    assert "resume" not in listing(app)[0]["actions"]
    assert send(app, "resume", paused, "resume")[0] == 403
    authority.denied = "retain_approval"
    assert "resume" not in listing(app)[0]["actions"]
    assert send(app, "resume", paused, "resume")[0] == 409
    assert [r["action"] for r in db.controls[active["approval_id"]]] == ["PAUSE"]
    assert not db.revoked and len(db.approvals) == 1


def test_paused_rule_cannot_resume_into_a_new_conflicting_grant(rules):
    app, db, _, authority = rules
    item, = listing(app)
    _, preview = send(app, "preview", item, "p")
    assert send(app, "save", preview, "s")[0] == 200
    active, = listing(app)
    assert send(app, "pause", active, "pause")[0] == 200
    paused, = listing(app)
    propose(db, authority, dict(item["conditions"], root_business_key="policy:" + str(uuid4())), db.today)
    pending = next(row for row in listing(app) if row["status"] == "PENDING")
    _, replacement = send(app, "preview", pending, "new-p")
    assert send(app, "save", replacement, "new-s")[0] == 200
    rows = listing(app)
    assert next(row for row in rows if row["status"] == "PAUSED")["actions"] == ["withdraw"]
    assert send(app, "resume", paused, "conflict")[0] == 409
    assert [c["action"] for c in db.controls[paused["approval_id"]]] == ["PAUSE"]
    assert len(db.approvals) == 2 and not db.revoked


def test_dispatch_changes_invalidate_the_reviewed_rule_impact_without_revealing_operation_keys(rules):
    app, db, _, authority = rules
    draft, = listing(app)
    _, preview = send(app, "preview", draft, "preview")
    assert draft["referenced_cases"] == preview["referenced_cases"] == []
    assert send(app, "save", preview, "save")[0] == 200
    assert listing(app)[0]["referenced_cases"] == []
    db.consumed = 1
    previous, = listing(app)
    case = dict(case_id=db.case, work_id="work", issued_at=db.today.isoformat(), dispatched=False)
    assert previous["referenced_cases"] == [case]
    repo = PostgresAuthorizationRepository(db, tenant_id=TENANT, authority=authority)
    repo.mark_dispatched(TENANT, "auth-0", db.today.isoformat())
    current, = listing(app)
    assert current["referenced_cases"] == [dict(case, dispatched=True)]
    assert current["remaining"] == previous["remaining"] == 1
    assert send(app, "pause", previous, "pause")[0] == 409
    assert not db.controls[current["approval_id"]]
    status, paused = send(app, "pause", current, "pause")
    assert status == 200
    assert paused["affected"] == [{"authorization_id": "auth-0", "outcome": "DISPATCHED_PROCEEDS_TO_RECONCILIATION"}]
    authority.denied = "get_standing_rule"
    assert not listing(app)
    assert send(app, "pause", current, "pause")[0] == 403


def test_shorter_approval_keeps_original_terms_and_can_be_controlled_until_its_own_deadline(rules):
    app, db, _, authority = rules
    draft, = listing(app)
    assert "effective_expires_at" not in draft
    repo = PostgresAuthorizationRepository(db, tenant_id=TENANT, authority=authority)
    deadline = db.today + timedelta(minutes=30)
    approval = AuthorizationService(repo).approve_decision(
        tenant_id=TENANT, decision_id=draft["rule"], expected_revision=draft["revision"],
        selected_option_id="approve", approved_by=ACTOR, verified_actor_ref="trusted-confirmation",
        nonce_id=repo.issue_nonce(TENANT, draft["rule"], draft["revision"], draft["payload_hash"]),
        scope_manifest=draft["conditions"]["manifest_items"], approved_at=db.today.isoformat(),
        expires_at=deadline.isoformat(), idempotency_key="shorter")
    active, = listing(app)
    assert active["status"] == "ACTIVE" and active["actions"] == ["pause", "withdraw"]
    assert active["approval_id"] == approval["id"]
    assert active["conditions"] == draft["conditions"]
    assert parse_timestamp(active["effective_expires_at"]) == deadline < parse_timestamp(active["conditions"]["expires_at"])
    assert send(app, "pause", active, "pause")[0] == 200
    paused, = listing(app)
    assert paused["actions"] == ["resume", "withdraw"]
    assert send(app, "resume", paused, "resume")[0] == 200
    resumed, = listing(app)
    assert resumed["effective_expires_at"] == active["effective_expires_at"]
    assert resumed["approval_id"] == approval["id"] and resumed["control_sequence"] == 2
    db.today = deadline
    assert send(app, "pause", resumed, "late")[0] == 409
    expired, = listing(app)
    assert expired["status"] == "EXPIRED" and not expired["actions"]
    assert expired["control_sequence"] == 2 and expired["conditions"] == active["conditions"]


@pytest.mark.parametrize("action", ["list", "preview", "save", "pause", "resume", "withdraw", "retry"])
def test_session_expiry_during_authority_lookup_blocks_rule_access_and_receipts(rules, monkeypatch, action):
    app, db, users, authority = rules
    draft, = listing(app)
    _, preview = send(app, "preview", draft, "p")
    if action in ("pause", "resume", "withdraw", "retry"):
        assert send(app, "save", preview, "save")[0] == 200
    if action == "resume":
        assert send(app, "pause", listing(app)[0], "pause")[0] == 200
    current, = listing(app)
    receipts = db.keys.copy()
    manager = users["Bearer merchant"]
    deadline = db.today + timedelta(seconds=1)
    users["Bearer merchant"] = replace(manager, expires_at=deadline.isoformat())
    permits = authority.permits

    def delayed_lookup(*args):
        db.today = deadline
        return permits(*args)

    monkeypatch.setattr(authority, "permits", delayed_lookup)
    if action == "list":
        status = call(app, "GET", PATH)[0]
    elif action in ("save", "retry"):
        status = send(app, "save", preview, "save")[0]
    else:
        status = send(app, action, current, action)[0]
    assert status == 403
    assert db.keys == receipts
    users["Bearer merchant"] = manager
    assert listing(app) == [current]


def test_expiry_during_rule_lookup_cannot_turn_expired_draft_into_withdrawal(rules, monkeypatch):
    app, db, _, authority = rules
    draft, = listing(app)
    permits = authority.permits

    def delayed_lookup(*args):
        db.today = parse_timestamp(draft["conditions"]["expires_at"])
        return permits(*args)

    monkeypatch.setattr(authority, "permits", delayed_lookup)
    assert send(app, "withdraw", draft, "late")[0] == 409
    expired, = listing(app)
    assert expired["status"] == "EXPIRED" and not expired["actions"]
    assert db.decisions[draft["rule"]][5] == "PENDING"


@pytest.mark.parametrize("action", ["preview", "save", "resume"])
def test_order_revision_change_during_authority_lookup_blocks_new_rule_use(rules, monkeypatch, action):
    app, db, _, authority = rules
    row, = listing(app)
    if action != "preview":
        _, row = send(app, "preview", row, "p")
    if action == "resume":
        assert send(app, "save", row, "s")[0] == 200
        assert send(app, "pause", listing(app)[0], "pause")[0] == 200
        row, = listing(app)
    receipts = db.keys.copy()
    permits = authority.permits

    def revise_order(*args):
        db.target_current = False
        return permits(*args)

    monkeypatch.setattr(authority, "permits", revise_order)
    assert send(app, action, row, "superseded")[0] == 409
    assert db.keys == receipts
    current, = listing(app)
    assert current["status"] == ("PAUSED" if action == "resume" else "CHANGED")
    assert not {"preview", "resume"}.intersection(current["actions"])


def test_return_to_same_store_requires_fresh_rule_version(merchant, rules, monkeypatch):
    from tests.full_v1.application.test_merchant_settings import _attach_store_selection

    config, db, users = merchant
    get_ctx, switch = _attach_store_selection(config, db, users, monkeypatch)
    target = create_application(**config)
    first = get_ctx(target)
    snap = lambda view: {"HTTP_X_STORE_SNAPSHOT": view["store_snapshot"]}
    draft, = call(target, "GET", PATH, headers=snap(first))[1]["rules"]
    initial_keys = dict(db.keys)
    again = switch(target, switch(target, first))
    headers = dict(snap(again), HTTP_IDEMPOTENCY_KEY="rule-preview")
    body = {"rule": draft["rule"], "expected_version": draft["version"]}
    assert call(target, "POST", PATH + "/preview", headers=headers, body=body)[0] == 409
    assert not db.approvals and db.keys == initial_keys
    refreshed, = call(target, "GET", PATH, headers=snap(again))[1]["rules"]
    assert refreshed["version"] != draft["version"]
    body["expected_version"] = refreshed["version"]
    assert call(target, "POST", PATH + "/preview", headers=headers, body=body)[0] == 200
    assert not db.approvals and any(k[2] == "store.rules.preview" for k in db.keys)


@pytest.mark.parametrize("reason", ["expiry", "revoked"])
def test_lock_wait_expiry_or_revocation_prevents_rules_replay(rules, monkeypatch, reason):
    app, db, users, _ = rules
    deadline = db.today + timedelta(seconds=5)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=deadline.isoformat())
    draft, = listing(app)
    assert send(app, "preview", draft, "rule-lock")[0] == 200
    saved_keys = dict(db.keys)
    execute = db.execute

    def wait(sql, params=()):
        result = execute(sql, params)
        if "pg_advisory_xact_lock" in sql and str(params[0]).startswith("journey:"):
            if reason == "expiry":
                db.today = deadline
            else:
                db.role = None
        return result

    monkeypatch.setattr(db, "execute", wait)
    assert send(app, "preview", draft, "rule-lock")[0] == 403
    assert not db.approvals and db.keys == saved_keys


def test_rules_rejects_same_key_different_payload_and_unconfigured_store(merchant, rules):
    app, db, _, _ = rules
    draft, = listing(app)
    assert send(app, "preview", draft, "rule-idem")[0] == 200
    saved_keys = dict(db.keys)
    assert send(app, "preview", draft, "rule-idem", expected_version="different")[0] == 400
    assert not db.approvals and db.keys == saved_keys

    config, _, _ = merchant
    config["onboarding"].authority = None
    no_auth = create_application(**config)
    status, problem, _ = call(no_auth, "GET", PATH)
    assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")

    bare = create_application(**{k: v for k, v in config.items() if k not in ("organization_id", "onboarding", "reporting")})
    assert call(bare, "GET", PATH)[0] == 422
    for action in ("preview", "save", "pause", "resume", "withdraw"):
        status, problem, _ = call(bare, "POST", f"{PATH}/{action}", headers={"HTTP_IDEMPOTENCY_KEY": "k"}, body={})
        assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")


def test_preview_preserves_overlapping_cross_version_segments_without_internal_fields(rules):
    app, db, _, authority = rules
    v1_draft, = listing(app)
    v1_secret = db.decisions[v1_draft["rule"]][10]["root_business_key"]
    _, v1_preview = send(app, "preview", v1_draft, "v1-preview")
    assert send(app, "save", v1_preview, "v1-save")[0] == 200
    v1_active, = listing(app)

    # 提案較長期限的 availability-v2，與 v1 同操作、同帳號、同範圍。
    v2_expiry = (db.today + timedelta(hours=4)).isoformat()
    v2_payload = dict(
        v1_active["conditions"],
        root_business_key="policy:" + str(uuid4()),
        service_or_policy_version="availability-v2",
        expires_at=v2_expiry,
        manifest_items=[dict(v1_active["conditions"]["manifest_items"][0], expires_at=v2_expiry)],
    )
    propose(db, authority, v2_payload, db.today)
    v2_draft = next(r for r in listing(app) if r["conditions"]["service_or_policy_version"] == "availability-v2")

    # 1. v1 ACTIVE（無排定撤回）
    status, preview = send(app, "preview", v2_draft, "v2-no-sched")
    assert status == 200 and preview["coverage"] == "SINGLE_EFFECTIVE_RULE"
    segment, = preview["overlapping_rules"]
    assert segment["rule"] == v1_active["rule"] and segment["policy_version"] == "availability-v1"
    assert segment["status"] == "ACTIVE" and segment["effective"] is True
    assert segment["effective_expires_at"] == v1_active["effective_expires_at"]
    assert "scheduled_revocation_at" not in segment
    for hidden in (v1_secret, v1_active["approval_id"], "authorization_id"):
        assert hidden not in str(preview)

    # 2. v1 ACTIVE（已排定 1 小時後撤回）
    effective = schedule_withdrawal(db, authority, v1_active["approval_id"])
    status, preview_sched = send(app, "preview", v2_draft, "v2-sched")
    assert status == 200 and preview_sched["coverage"] == "SINGLE_EFFECTIVE_RULE"
    segment, = preview_sched["overlapping_rules"]
    assert segment["rule"] == v1_active["rule"] and segment["status"] == "ACTIVE" and segment["effective"] is True
    assert parse_timestamp(segment["scheduled_revocation_at"]) == effective
    for hidden in (v1_secret, "定時撤回", v1_active["approval_id"], "authorization_id"):
        assert hidden not in str(preview_sched)

    # 3. v1 PAUSED
    v1_sched = next(r for r in listing(app) if r["rule"] == v1_active["rule"])
    assert send(app, "pause", v1_sched, "v1-pause")[0] == 200
    status, preview_paused = send(app, "preview", v2_draft, "v2-paused")
    assert status == 200
    segment, = preview_paused["overlapping_rules"]
    assert segment["rule"] == v1_active["rule"] and segment["status"] == "PAUSED" and segment["effective"] is False
    assert parse_timestamp(segment["scheduled_revocation_at"]) == effective

    # 4. v1 WITHDRAWN（排定時間到達）
    db.today = effective
    status, preview_withdrawn = send(app, "preview", v2_draft, "v2-withdrawn")
    assert status == 200 and preview_withdrawn["overlapping_rules"] == []


def test_preview_omits_expired_overlapping_rule(rules):
    app, db, _, authority = rules
    v1_draft, = listing(app)
    v1_expiry = db.today + timedelta(minutes=30)
    decision = db.decisions[v1_draft["rule"]]
    decision[10]["expires_at"] = v1_expiry.isoformat()
    decision[10]["manifest_items"][0]["expires_at"] = v1_expiry.isoformat()
    decision[11] = payload_hash(decision[10])
    decision[14] = v1_expiry.isoformat()
    v1_draft, = listing(app)
    _, v1_preview = send(app, "preview", v1_draft, "v1-p")
    assert send(app, "save", v1_preview, "v1-s")[0] == 200
    v2_expiry = (db.today + timedelta(hours=3)).isoformat()
    v2_payload = dict(
        v1_draft["conditions"],
        root_business_key="policy:" + str(uuid4()),
        service_or_policy_version="availability-v2",
        expires_at=v2_expiry,
        manifest_items=[dict(v1_draft["conditions"]["manifest_items"][0], expires_at=v2_expiry)],
    )
    propose(db, authority, v2_payload, db.today)
    db.today = v1_expiry + timedelta(seconds=1)
    v2_draft = next(r for r in listing(app) if r["conditions"]["service_or_policy_version"] == "availability-v2")
    status, preview = send(app, "preview", v2_draft, "v2-p")
    assert status == 200 and preview["overlapping_rules"] == []


@pytest.mark.parametrize("mutation", ["schedule_withdraw", "pause", "withdraw", "expire", "consume"])
def test_save_rejects_when_overlapping_rule_changes_after_preview(rules, mutation):
    app, db, _, authority = rules
    v1_draft, = listing(app)
    if mutation == "expire":
        short_expiry = db.today + timedelta(minutes=30)
        decision = db.decisions[v1_draft["rule"]]
        decision[10]["expires_at"] = short_expiry.isoformat()
        decision[10]["manifest_items"][0]["expires_at"] = short_expiry.isoformat()
        decision[11] = payload_hash(decision[10])
        decision[14] = short_expiry.isoformat()
        v1_draft, = listing(app)
    _, v1_preview = send(app, "preview", v1_draft, "v1-p")
    assert send(app, "save", v1_preview, "v1-s")[0] == 200
    v1_active, = listing(app)
    v2_expiry = (db.today + timedelta(hours=4)).isoformat()
    v2_payload = dict(
        v1_active["conditions"],
        root_business_key="policy:" + str(uuid4()),
        service_or_policy_version="availability-v2",
        expires_at=v2_expiry,
        manifest_items=[dict(v1_active["conditions"]["manifest_items"][0], expires_at=v2_expiry)],
    )
    propose(db, authority, v2_payload, db.today)
    v2_draft = next(r for r in listing(app) if r["conditions"]["service_or_policy_version"] == "availability-v2")
    status, stale_preview = send(app, "preview", v2_draft, "v2-p-old")
    assert status == 200 and len(stale_preview["overlapping_rules"]) == 1

    if mutation == "schedule_withdraw":
        schedule_withdrawal(db, authority, v1_active["approval_id"])
    elif mutation == "pause":
        assert send(app, "pause", v1_active, "v1-pause")[0] == 200
    elif mutation == "withdraw":
        assert send(app, "withdraw", v1_active, "v1-withdraw")[0] == 200
    elif mutation == "expire":
        db.today = db.today + timedelta(minutes=31)
    else:
        db.consumed = 1

    assert send(app, "save", stale_preview, "v2-save-stale")[0] == 409
    assert len(db.approvals) == 1
    status, fresh_preview = send(app, "preview", v2_draft, "v2-p-fresh")
    assert status == 200
    assert send(app, "save", fresh_preview, "v2-save-fresh")[0] == 200
    assert len(db.approvals) == 2
