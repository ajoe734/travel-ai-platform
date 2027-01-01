"""商家設定經正式 WSGI 工廠及組織服務。僅替換底層連線、登入及受管目錄。"""
import json
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from psycopg.pq import TransactionStatus

from services.application.threads import create_application
from services.delivery.dispatch_policy import _stream_id, dispatch_denial
from services.delivery.policy_events import CHANNEL, CONSENT, append_policy_event
from tests.full_v1.application.test_http_entrypoint import ACTOR, TENANT, call, managed_store
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult


__all__ = ("managed_store", "merchant")


MEMBER = "10000000-0000-4000-8000-000000000001"
PATH = "/v1/settings"
KEY = {"HTTP_IDEMPOTENCY_KEY": "member-change"}


@pytest.fixture
def merchant(managed_store, monkeypatch):
    config, db, users = managed_store
    users["Bearer merchant"] = replace(users["Bearer merchant"], session_id=str(uuid4()))
    db.environment = "PRODUCTION"
    member_until = db.today + timedelta(days=1)
    db.members = [(ACTOR["actor_id"], "MANAGER", None, True), (MEMBER, "OPERATOR", member_until, True)]
    db.events, db.keys = [], {}
    db.consent, db.billing, db.notifications = [], [], []
    execute = db.execute

    def query(sql, params=()):
        if "FROM source_consent c" in sql:
            assert params == (TENANT,) and "evidence_ref" not in sql
            return _FakeResult(rows=db.consent)
        if "FROM notification_condition" in sql:
            columns, join = sql.split("FROM notification_condition")
            assert params == (TENANT,) and "channel" not in columns and "external_ref" not in columns
            assert "e.payload->'route'->>'channel_id'=n.channel" in join and "e.sequence=1" in join
            return _FakeResult(rows=db.notifications)
        if "FROM outbox_event e JOIN source_account" in sql:
            return _FakeResult(rows=[])
        if "SELECT 'settlement', to_jsonb" in sql:
            assert params == (TENANT, db.today) * 3
            return _FakeResult(rows=db.billing)
        if "SELECT * FROM (SELECT * FROM source_version" in sql:
            assert params == (db.case, "QUOTE")
            return _FakeResult(dict(tenant_id=TENANT, id=db.case, revision=3, purpose="QUOTE",
                                    source_revision="v3", fragment_ref="approved:reference"))
        if "SELECT source_allowed(" in sql:
            assert params == (db.case, 3, "QUOTE", "EXPORT")
            return _FakeResult((db.consent[0][-1],))
        if "INSERT INTO scope_event" in sql:
            db.events.insert(0, (len(db.events) + 1, params[1], params[2], params[3], db.today))
            return _FakeResult()
        if "SELECT id::text,CASE environment" in sql:
            return _FakeResult((TENANT, db.environment))
        if "FROM store_membership" in sql and "ANY(" in sql:
            assert params[:2] == (TENANT, ACTOR["actor_id"])
            return _FakeResult((1,) if db.role in params[2] else None)
        if "SELECT * FROM store_roster()" in sql:
            return _FakeResult(rows=[(actor, role, expiry, active and (expiry is None or expiry > db.today))
                                     for actor, role, expiry, active in db.members])
        if "FROM scope_event" in sql:
            assert params[0] == TENANT and "detail" not in sql
            return _FakeResult(rows=db.events)
        if "FROM idempotency_key_record" in sql:
            return _FakeResult(db.keys.get(params))
        if "INSERT INTO idempotency_key_record" in sql:
            assert params[:4] not in db.keys
            db.keys[params[:4]] = params[4], json.loads(params[5])
            return _FakeResult()
        if "SELECT change_member(" in sql:
            actor, login, role, expiry = params
            assert actor == MEMBER
            assert (login, expiry) == (("trusted-login", member_until) if role else (None, None))
            db.members = [(m, r, e, a and m != actor) for m, r, e, a in db.members]
            if role:
                db.members.insert(0, (actor, role, expiry, True))
            db.events.insert(0, (len(db.events) + 1, ACTOR["actor_id"], "MEMBER", actor, db.today))
            return _FakeResult()
        if "SELECT w.case_id,w.id" in sql or "UPDATE case_record SET owner_revision" in sql:
            assert params[-1] == MEMBER
            return _FakeResult(rows=[])
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    monkeypatch.setattr(db, "cursor", lambda **_: nullcontext(db), raising=False)
    return config, db, users


def login(conn, tenant, member):
    assert (tenant, member) == (TENANT, MEMBER)
    return "trusted-login"


def test_manager_changes_existing_member_and_replays_only_original_receipt(merchant):
    config, db, users = merchant
    target = create_application(**config, member_login=login)
    status, before, _ = call(target, "GET", PATH)
    assert status == 200 and "trusted-login" not in json.dumps(before)
    members = {m["member"]: m for m in before["members"]}
    assert not members[ACTOR["actor_id"]]["changes"]
    assert members[MEMBER]["changes"] == ["MANAGER", "VIEWER", "REVOKE"]
    body = {"expected_version": before["version"], "member": MEMBER, "change": "VIEWER"}
    endpoint = PATH + "/permissions"
    assert call(target, "POST", endpoint, body=body)[0] == 400
    status, receipt, _ = call(target, "POST", endpoint, headers=KEY, body=body)
    assert status == 200 and receipt == {"status": "APPLIED", "reassigned_work_ids": []}
    target = create_application(**config, member_login=login)
    assert call(target, "POST", endpoint, headers=KEY, body=body)[:2] == (200, receipt)
    assert call(target, "POST", endpoint, headers=KEY, body=dict(body, change="MANAGER"))[0] == 400
    other = {"HTTP_IDEMPOTENCY_KEY": "different"}
    assert call(target, "POST", endpoint, headers=other, body=body)[0] == 409
    after = call(target, "GET", PATH)[1]
    assert after["version"] != before["version"] and len(db.events) == 1
    assert after["audit"][0]["action"] == "MEMBER" and "trusted-login" not in json.dumps(after)
    assert [m["role"] for m in after["members"] if m["member"] == MEMBER] == ["VIEWER"]
    users["Bearer merchant"] = replace(users["Bearer merchant"], session_id=str(uuid4()))
    assert call(target, "POST", endpoint, headers=KEY, body=body)[0] == 400
    db.role = "OPERATOR"
    assert call(target, "GET", PATH)[0] == call(target, "POST", endpoint, headers=KEY, body=body)[0] == 403


@pytest.mark.parametrize("expired, expected", [("session", 403), ("member", 409)])
def test_directory_lookup_cannot_extend_session_or_member_deadline(merchant, expired, expected):
    config, db, users = merchant
    manager = users["Bearer merchant"]
    if expired == "session":
        deadline = db.today + timedelta(seconds=1)
        users["Bearer merchant"] = replace(manager, expires_at=deadline.isoformat())
    else:
        deadline = next(until for actor, _, until, _ in db.members if actor == MEMBER)

    def delayed_login(conn, tenant, member):
        db.today = deadline
        return login(conn, tenant, member)

    target = create_application(**config, member_login=login)
    status, before, _ = call(target, "GET", PATH)
    assert status == 200
    body = dict(expected_version=before["version"], member=MEMBER, change="MANAGER")
    writer = create_application(**config, member_login=delayed_login)
    assert call(writer, "POST", PATH + "/permissions", headers=KEY, body=body)[0] == expected
    assert not db.events and not db.keys

    users["Bearer merchant"] = manager
    status, after, _ = call(target, "GET", PATH)
    assert status == 200
    member, = (m for m in after["members"] if m["member"] == MEMBER)
    assert member["role"] == "OPERATOR" and member["active"] == (expired != "member")


def test_revoke_and_recover_need_no_directory_and_cannot_edit_self_or_unknown_member(merchant):
    config, db, users = merchant
    target = create_application(**config)
    before = call(target, "GET", PATH)[1]
    assert [m["changes"] for m in before["members"] if m["member"] == MEMBER] == [["REVOKE"]]
    body = {"expected_version": before["version"], "member": MEMBER, "change": "REVOKE"}

    def write(**values):
        return call(target, "POST", PATH + "/permissions", headers=KEY, body=dict(body, **values))[0]

    assert write(member=str(uuid4())) == write(member=ACTOR["actor_id"]) == 403
    assert write(login="other") == write(change=["OPERATOR"]) == write(tenant_id=TENANT) == 400
    assert write(change="VIEWER") == 422
    assert write() == 200
    after = call(target, "GET", PATH)[1]
    assert not next(m for m in after["members"] if m["member"] == MEMBER)["active"]
    recovery = {"expected_version": after["version"]}
    assert call(target, "POST", PATH + "/recover", headers=KEY, body=recovery)[0] == 200
    assert len(db.events) == 1
    db.environment = "MOCK"
    assert call(target, "GET", PATH)[0] == write() == 403
    db.environment = "PRODUCTION"
    users["Bearer merchant"] = replace(users["Bearer merchant"], capabilities=frozenset({"workbench:read"}))
    view = call(target, "GET", PATH)[1]
    assert all(not m["changes"] for m in view["members"]) and not view["can_recover"]
    assert write() == 403
    users["Bearer merchant"] = replace(users["Bearer merchant"], session_id=None)
    assert call(target, "GET", PATH)[0] == 403


def test_context_only_lists_current_store_views_and_commands_still_recheck(merchant):
    from services.application.store import ReportingScope

    config, db, users = merchant
    target = create_application(**dict(config, reporting=None))

    def views():
        status, result, _ = call(target, "GET", "/v1/context")
        assert status == 200
        return set(result["available_views"])

    assert views() == {"settings", "connection", "support", "onboarding"}
    target = create_application(**dict(config, reporting={TENANT: ReportingScope(db.case, "Asia/Taipei")}))
    available = views()
    assert "metrics" in available and not ({"plan", "outcomes"} & available)
    db.case = str(uuid4())
    assert "metrics" not in views()
    db.role = "OPERATOR"
    assert views() == {"connection", "support"}
    assert call(target, "GET", "/v1/settings")[0] == 403
    db.role = "VIEWER"
    assert not views()
    db.role = "MANAGER"
    merchant_context = users["Bearer merchant"]
    users["Bearer merchant"] = replace(merchant_context, session_id=None)
    assert views() == {"support", "onboarding"}
    users["Bearer merchant"] = replace(merchant_context, capabilities=frozenset({"workbench:write"}))
    assert not views()
    users["Bearer merchant"] = replace(merchant_context, tenant_id=str(uuid4()))
    assert not views()
    users["Bearer merchant"] = merchant_context
    db.role = None
    assert not views()


def configured_exports(merchant):
    config, db, _ = merchant
    target = create_application(**config)
    db.consent = [(db.case, 3, "v3", "QUOTE", db.today + timedelta(hours=1),
                   db.today + timedelta(days=1), "BUSINESS", True)]
    db.notifications = [("QUEUED", True, "SERVICE", 1), ("QUEUED", False, "MARKETING", 1),
                        ("UNKNOWN", False, "UNVERIFIED", 1)]
    original = dict(tenant_id=TENANT, order_id=str(uuid4()), contract_version_id=str(uuid4()),
                    attribution_kind="CHANNEL_CUSTOMER", entry_kind="GMV", currency="TWD",
                    currency_scale_ref="twd-2", occurred_at=(db.today - timedelta(seconds=1)).isoformat())
    db.billing = [
        ("settlement", dict(original, business_key="capture", id="s1", reversal_of=None,
                            refund_id=None, amount_minor_units=300)),
        ("settlement", dict(original, business_key="reverse", id="s2", reversal_of="s1",
                            refund_id="r1", amount_minor_units=-80))]
    return target, db


def test_export_revalidates_consent_on_replay_and_billing_preserves_reversal(merchant):
    target, db = configured_exports(merchant)
    status, settings, _ = call(target, "GET", PATH)
    assert status == 200 and "approved:reference" not in str(settings)
    assert settings["notifications"] == [{"status": "QUEUED", "count": 2}, {"status": "UNKNOWN", "count": 1}]
    assert settings["notification_purposes"] == [
        dict(purpose="MARKETING", required=False, count=1), dict(purpose="SERVICE", required=True, count=1),
        dict(purpose="UNVERIFIED", required=False, count=1)]
    assert settings["notification_preferences"] == []
    reversal = settings["billing"]["settlements"][1]
    assert reversal["reversal_of"] == "s1" and reversal["amount_minor_units"] == "-80"
    source, = settings["sources"]
    assert source["can_export"] and source["retention_basis"] == "BUSINESS"

    def export(**changes):
        data = dict(range=db.case, purpose="QUOTE", expected_version=source["version"])
        return call(target, "POST", PATH + "/export", headers=KEY, body=dict(data, **changes))[:2]

    assert export(range=str(uuid4()))[0] == export(purpose="OTHER")[0] == 403
    assert export(expected_version=settings["version"])[0] == 409
    assert export(fragment_ref="injected")[0] == 400
    status, receipt = export()
    assert status == 200 and receipt["status"] == "EXPORTED_REFERENCE"
    assert receipt["fragment_ref"] == "approved:reference"
    assert "approved:reference" not in str(db.keys)
    assert export() == (status, receipt)
    assert [event[2] for event in db.events] == ["EXPORT", "EXPORT"] and len(db.keys) == 1
    db.consent[0] = (*db.consent[0][:-1], False)
    assert export()[0] == 403
    after = call(target, "GET", PATH)[1]
    assert not after["sources"][0]["can_export"] and after["version"] == settings["version"]
    assert after["audit"][0]["action"] == "EXPORT"
    db.billing[1][1]["amount_minor_units"] = -400
    assert call(target, "GET", PATH)[1]["billing"] is None


def test_export_replay_stops_if_the_login_expires_while_reading_source_consent(merchant, monkeypatch):
    app, db = configured_exports(merchant)
    users = merchant[-1]
    expires = db.today + timedelta(seconds=1)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expires.isoformat())
    source, = call(app, "GET", PATH)[1]["sources"]
    body = dict(range=db.case, purpose=source["purpose"], expected_version=source["version"])
    assert call(app, "POST", PATH + "/export", headers=KEY, body=body)[0] == 200
    execute = db.execute

    def delayed_consent(sql, params=()):
        result = execute(sql, params)
        if "FROM source_consent c" in sql:
            db.today = expires
        return result

    monkeypatch.setattr(db, "execute", delayed_consent)
    status, data, _ = call(app, "POST", PATH + "/export", headers=KEY, body=body)
    assert status == 403 and "approved:reference" not in str(data)
    assert len(db.events) == len(db.keys) == 1


def test_billing_shows_the_confirmed_rate_and_one_charge_per_delivered_notification(merchant, monkeypatch):
    from services.billing import results
    from tests.full_v1.billing.test_notification_usage import _FakeBillingRepo, _SyntheticNotificationDB

    app, db = configured_exports(merchant)
    ledger = _SyntheticNotificationDB(TENANT)
    monkeypatch.setattr(results, "repo", _FakeBillingRepo())
    work = ledger.add_work(TENANT, db.case)
    contract = ledger.add_contract(TENANT, included=1, rate=37)
    for _ in range(2):
        notice, _, (attempt,) = ledger.add_notification(TENANT, work, include_snapshot_source=True)
        for _ in range(2):
            ledger.add_receipt(TENANT, notice, attempt, "DELIVERED")
            results.charge_result(ledger, contract_id=contract["contract_id"], kind="NOTIFICATION_DELIVERED",
                                  source_id=notice)
    # 對帳查詢將每筆費用接回原合約版次，其餘欄位來自實際計價結果。
    db.billing.extend(("fee", dict(fee, version=contract["version"], terms=contract["terms"],
                                   terms_hash=contract["terms_hash"], effective_at=contract["effective_at"].isoformat(),
                                   contract_scale=contract["currency_scale_ref"], replaced_at=None))
                      for fee in ledger.fees)
    status, data, _ = call(app, "GET", PATH)
    assert status == 200
    billing = data["billing"]
    usage, = billing["usage"]
    assert usage["quantity"] == "2" and usage["amount_minor_units"] == "37"
    assert sorted((fee["position"], fee["included"], fee["rate_minor_units"], fee["amount_minor_units"], fee["issues"])
                  for fee in billing["fees"]) == [("1", "1", "37", "0", []), ("2", "1", "37", "37", [])]
    assert billing["settlements"][1]["reversal_of"] == billing["settlements"][0]["id"]
    assert all(fee["business_key"] not in str(data) and fee["request_hash"] not in str(data) for fee in ledger.fees)


def verified_preferences(merchant, monkeypatch):
    """沿用正式通知政策事件寫入及讀取，資料庫替身只存事件與稽核。"""
    target, db = configured_exports(merchant)
    binding = dict(subject_id=ACTOR["actor_id"], channel_id="private:subscriber", connector_account_id=str(uuid4()),
                   producer="internal.channel", environment=db.environment)
    db.policy, db.proofs, db.before_lock = {}, {}, None
    db.contacts = [(TENANT, binding["subject_id"], binding["environment"], "LINE", str(uuid4()),
                    binding["channel_id"], binding["connector_account_id"], binding["producer"])]
    execute = db.execute

    @contextmanager
    def transaction():
        assert db.info.transaction_status == TransactionStatus.IDLE
        db.info.transaction_status = TransactionStatus.INTRANS
        try:
            yield
        finally:
            db.info.transaction_status = TransactionStatus.IDLE

    def query(statement, params=()):
        sql = " ".join(statement.split())
        if "FROM outbox_event e JOIN source_account" in sql:
            assert params == (TENANT, ACTOR["actor_id"], db.environment)
            assert "a.tenant_id=e.tenant_id" in sql and "e.payload->>'subject_id'=%s" in sql
            return _FakeResult(rows=[row[3:] for row in db.contacts if row[:3] == params])
        if sql.startswith("SELECT current_setting("):
            return _FakeResult((TENANT, "read committed"))
        if sql.startswith("SELECT pg_advisory_xact_lock") and db.before_lock and params[0].startswith(CHANNEL):
            callback, db.before_lock = db.before_lock, None
            callback()
        if sql.startswith("SELECT id, sequence, schema_version, event_type, resource_revision, payload"):
            return _FakeResult(rows=db.policy.get(params, []))
        if sql.startswith("SELECT id FROM outbox_event"):
            assert params[:3] == (TENANT, CONSENT, params[3].obj["channel_id"])
            assert any(contact[5] == params[2] for contact in db.contacts)
            return _FakeResult()
        if sql.startswith("INSERT INTO outbox_event"):
            tenant, event, stream, key, seq, kind, schema, _, _, revision, body, _ = params
            history = db.policy.setdefault((tenant, stream, key), [])
            assert seq == len(history) + 1
            history.append((event, seq, schema, kind, revision, json.loads(body)))
            return _FakeResult()
        if sql.startswith("INSERT INTO scope_event"):
            db.proofs[params[3]] = params[4].obj
        if sql.startswith("SELECT 1 FROM scope_event"):
            assert params[:2] == (TENANT, ACTOR["actor_id"])
            expected = dict(channel_version=params[3], purpose=params[4])
            return _FakeResult((1,) if db.proofs.get(params[2]) == expected else None)
        return execute(statement, params)

    monkeypatch.setattr(db, "transaction", transaction)
    monkeypatch.setattr(db, "execute", query)
    with db.transaction():
        for purpose, kind, days in ((None, "ACTIVE", 30), ("SERVICE", "GRANTED", 40), ("MARKETING", "GRANTED", 3)):
            append_policy_event(db, tenant_id=TENANT, event_type=kind, purpose=purpose, resource_revision=1,
                                expires_at=(db.today + timedelta(days=days)).isoformat(), **binding)
    return target, db, binding


def preferences(app):
    status, data, _ = call(app, "GET", PATH)
    assert status == 200
    assert "private:subscriber" not in str(data) and "internal.channel" not in str(data)
    return {row["purpose"]: row for row in data["notification_preferences"]}


def update_notification(app, row, key, **overrides):
    body = dict(expected_version=row["version"], change=row["change"])
    return call(app, "POST", PATH + "/notifications",
                headers={"HTTP_IDEMPOTENCY_KEY": key}, body=dict(body, **overrides))[:2]


@pytest.mark.parametrize("retired", ["INVALID", "EXPIRED"])
def test_only_the_current_private_channel_is_editable_after_replacement(merchant, monkeypatch, retired):
    app, db, original = verified_preferences(merchant, monkeypatch)
    previous = preferences(app)["MARKETING"]
    current = dict(original, channel_id="private:replacement")
    tenant, actor, environment, label, source, _, account, producer = db.contacts[0]
    db.contacts.append((tenant, actor, environment, label, source, current["channel_id"], account, producer))
    until = (db.today + timedelta(days=2)).isoformat()
    with db.transaction():
        append_policy_event(db, tenant_id=TENANT, **current, event_type="ACTIVE",
                            resource_revision=1, expires_at=until)
        append_policy_event(db, tenant_id=TENANT, **current, event_type="GRANTED", purpose="MARKETING",
                            resource_revision=1, expires_at=until)
    assert not preferences(app)  # 兩條同名且有效的私人渠道仍無法區分。
    with db.transaction():
        append_policy_event(db, tenant_id=TENANT, **original, resource_revision=2,
                            event_type="INVALID" if retired == "INVALID" else "ACTIVE",
                            expires_at=None if retired == "INVALID" else db.today.isoformat())
    latest = preferences(app)
    assert set(latest) == {"MARKETING"}
    promo = latest["MARKETING"]
    assert promo["version"] != previous["version"] and promo["expires_at"] == until
    assert update_notification(app, previous, "old")[0] == 409
    receipt = update_notification(app, promo, "stop")
    assert receipt[0] == 200 and update_notification(app, promo, "stop") == receipt
    assert preferences(app)["MARKETING"]["state"] == "WITHDRAWN"
    assert len(db.events) == 1
    stream = _stream_id(actor, original["channel_id"], "MARKETING")
    assert len(db.policy[TENANT, CONSENT, stream]) == 1


@pytest.mark.parametrize("deadline", ["consent", "channel", "session"])
def test_preference_lookup_rechecks_deadlines_after_reading_consent(merchant, monkeypatch, deadline):
    app, db, contact = verified_preferences(merchant, monkeypatch)
    users = merchant[-1]
    promo = preferences(app)["MARKETING"]
    expires = db.today + timedelta(days={"session": 0, "consent": 3, "channel": 30}[deadline])
    if deadline == "session":
        expires += timedelta(seconds=1)
        users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=expires.isoformat())
    stream = _stream_id(contact["subject_id"], contact["channel_id"], "MARKETING")
    execute = db.execute

    def delayed_lookup(sql, params=()):
        result = execute(sql, params)
        if params == (TENANT, CONSENT, stream):
            if deadline == "session":
                db.transaction_time = expires
            else:
                db.today = expires
        return result

    monkeypatch.setattr(db, "execute", delayed_lookup)
    if deadline == "session":
        assert call(app, "GET", PATH)[0] == 403
    elif deadline == "channel":
        assert not preferences(app)
    else:
        current = preferences(app)["MARKETING"]
        assert current["state"] == "EXPIRED" and current["change"] is None
    assert update_notification(app, promo, "old")[0] == (403 if deadline == "session" else 409)
    assert not db.events and not db.keys


def test_settings_and_notification_receipt_require_current_store_access(merchant, monkeypatch):
    app, db, _ = verified_preferences(merchant, monkeypatch)
    config, _, users = merchant
    manager = users["Bearer merchant"]
    promo = preferences(app)["MARKETING"]
    saved = update_notification(app, promo, "stop")
    assert saved[0] == 200

    app = create_application(**config)
    status, current, _ = call(app, "GET", PATH)
    assert status == 200 and update_notification(app, promo, "stop") == saved
    marketing, = (row for row in current["notification_preferences"] if row["purpose"] == "MARKETING")
    assert marketing["state"] == "WITHDRAWN" and marketing["version"] == saved[1]["version"]
    original, reversal = current["billing"]["settlements"]
    assert reversal["reversal_of"] == original["id"] and reversal["refund_id"] == "r1"
    assert reversal["amount_minor_units"] == "-80"

    for tenant, role in ((str(uuid4()), "MANAGER"), (TENANT, None)):
        db.role = role
        users["Bearer merchant"] = replace(manager, tenant_id=tenant)
        assert call(app, "GET", PATH)[0] == 403
        assert update_notification(app, promo, "stop")[0] == 403
    assert [row[2] for row in db.events] == ["NOTIFICATION_WITHDRAWN"]
    assert len(db.keys) == 1


def test_only_own_current_notification_purpose_changes_and_dispatch_reads_original_stream(merchant, monkeypatch):
    app, db, contact = verified_preferences(merchant, monkeypatch)
    original = preferences(app)
    assert set(original) == {"SERVICE", "MARKETING"}
    assert original["SERVICE"]["expires_at"] == (db.today + timedelta(days=30)).isoformat()
    promo = original["MARKETING"]
    assert promo["change"] == "WITHDRAWN" and promo["expires_at"] == (db.today + timedelta(days=3)).isoformat()

    def check(purpose):
        source = (contact["connector_account_id"], contact["environment"], contact["producer"])
        route = dict(subject_id=contact["subject_id"], channel_id=contact["channel_id"], purpose=purpose, kind="NOTICE")
        return dispatch_denial(db, tenant=TENANT, notification_id="notice", transaction_id="order",
                               route=route, source=source, evidence=[])

    assert check("MARKETING") is None
    for name in ("purpose", "channel_id", "subject_id", "expires_at", "environment", "connector_account_id"):
        assert update_notification(app, promo, "invalid", **{name: "OTHER"})[0] == 400
    assert update_notification(app, promo, "reset", change="GRANTED")[0] == 403
    saved = update_notification(app, promo, "stop")
    assert saved[0] == 200 and saved[1]["status"] == "WITHDRAWN"
    assert update_notification(app, promo, "stop") == saved
    assert update_notification(app, promo, "different")[0] == 409
    assert check("MARKETING") == "CONSENT_NOT_CURRENT" and check("SERVICE") is None
    after = preferences(app)
    assert after["SERVICE"] == original["SERVICE"]
    stopped = after["MARKETING"]
    assert stopped["version"] == saved[1]["version"] and stopped["change"] == "GRANTED"
    restored = update_notification(app, stopped, "confirm-again")
    assert restored[0] == 200 and restored[1]["status"] == "GRANTED"
    current = preferences(app)["MARKETING"]
    assert current["expires_at"] == promo["expires_at"] and current["revision"] == 3
    assert check("MARKETING") is None
    assert update_notification(app, promo, "stop")[0] == 409
    assert [e[2] for e in db.events] == ["NOTIFICATION_GRANTED", "NOTIFICATION_WITHDRAWN"]
    assert len(db.policy[TENANT, CHANNEL, _stream_id(contact["channel_id"])]) == 1


@pytest.mark.parametrize("changed", ["tenant", "actor", "environment", "channel", "authority", "late", "missing",
                                     "session", "readonly", "changed_channel", "ambiguous", "before_lock"])
def test_changed_notification_scope_cannot_reuse_grant_or_renew(merchant, monkeypatch, changed):
    app, db, contact = verified_preferences(merchant, monkeypatch)
    users = merchant[-1]
    item = preferences(app)["MARKETING"]
    if changed == "before_lock":
        db.before_lock = lambda: setattr(db, "today", db.today + timedelta(days=4))
    elif changed in ("tenant", "actor", "environment"):
        i = ["tenant", "actor", "environment"].index(changed)
        row = list(db.contacts[0])
        row[i] = "MOCK" if changed == "environment" else str(uuid4())
        db.contacts.append(tuple(row))
        assert preferences(app)["MARKETING"] == item
        db.contacts.pop(0)
        assert not preferences(app)
    elif changed == "ambiguous":
        db.contacts.append((*db.contacts[0][:5], "other", *db.contacts[0][6:]))
        assert not preferences(app)
    elif changed == "authority":
        with db.transaction():
            append_policy_event(db, tenant_id=TENANT, **contact, event_type="WITHDRAWN", purpose="MARKETING",
                                resource_revision=2)
        current = preferences(app)["MARKETING"]
        assert current["state"] == "WITHDRAWN" and not current["change"]
        assert update_notification(app, current, "restart", change="GRANTED")[0] == 403
    elif changed in ("channel", "changed_channel"):
        with db.transaction():
            append_policy_event(db, tenant_id=TENANT, **contact, event_type="INVALID", resource_revision=2)
            if changed == "changed_channel":
                append_policy_event(db, tenant_id=TENANT, **contact, event_type="ACTIVE", resource_revision=3,
                                    expires_at=item["expires_at"])
        if changed == "channel":
            assert not preferences(app)
    elif changed == "late":
        db.today += timedelta(days=3)
        assert preferences(app)["MARKETING"]["state"] == "EXPIRED"
    elif changed == "missing":
        del db.policy[TENANT, CONSENT, _stream_id(contact["subject_id"], contact["channel_id"], "MARKETING")]
        assert set(preferences(app)) == {"SERVICE"}
    else:
        user = users["Bearer merchant"]
        users["Bearer merchant"] = replace(user, session_id=str(uuid4())) if changed == "session" else replace(
            user, capabilities=frozenset({"workbench:read"}))
    assert update_notification(app, item, "attempt")[0] in (403, 409)
    assert db.events == []


@pytest.mark.parametrize("reason", ["channel", "authority", "expired", "proof"])
def test_own_withdrawal_does_not_authorize_later_opt_in_after_binding_changes(merchant, monkeypatch, reason):
    app, db, contact = verified_preferences(merchant, monkeypatch)
    assert update_notification(app, preferences(app)["MARKETING"], "withdraw")[0] == 200
    withdrawn = preferences(app)["MARKETING"]
    if reason == "channel":
        with db.transaction():
            append_policy_event(db, tenant_id=TENANT, **contact, event_type="ACTIVE", resource_revision=2,
                                expires_at=withdrawn["expires_at"])
    if reason == "authority":
        with db.transaction():
            append_policy_event(db, tenant_id=TENANT, **contact, event_type="WITHDRAWN", purpose="MARKETING",
                                resource_revision=3)
    if reason == "expired":
        db.today += timedelta(days=3)
    if reason == "proof":
        db.proofs.clear()
    assert update_notification(app, withdrawn, "confirm-again")[0] == 409
    current = preferences(app)["MARKETING"]
    assert current["state"] == "WITHDRAWN" and current["change"] is None
    assert update_notification(app, current, "new", change="GRANTED")[0] == 403
    assert [row[2] for row in db.events] == ["NOTIFICATION_WITHDRAWN"]


def _attach_store_selection(config, db, users, monkeypatch):
    from services.application.store_selection import StoreSelection
    from services.organization.context import StoreSession
    from tests.full_v1.application.test_http_entrypoint import NOW

    other = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    roles = {TENANT: "MANAGER", other: "OPERATOR"}
    names = {TENANT: "海行旅行社", other: "山海旅宿"}
    session = StoreSession(db, organization_id=config["organization_id"], actor_id=ACTOR["actor_id"])
    staff = users["Bearer merchant"]
    execute = db.execute

    def query(sql, params=()):
        if "SELECT organization_id FROM tenant" in sql:
            db.tenant, = params
            return _FakeResult((session.org,) if db.tenant in roles else None)
        if "SELECT m.store_role" in sql:
            allowed = params == (session.org, db.tenant, session.actor) and db.tenant in roles
            return _FakeResult((roles[db.tenant], NOW, "login") if allowed else None)
        if "SELECT 1 FROM store_membership" in sql:
            tenant, actor, role = params
            assert (tenant, actor) == (db.tenant, session.actor)
            effective = db.role if tenant == TENANT else roles.get(tenant)
            return _FakeResult((1,) if effective and effective in role else None)
        if "SELECT id::text,CASE environment" in sql:
            return _FakeResult((db.tenant, db.environment))
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    directory = StoreSelection(staff, session, session.switch(TENANT),
                               directory=lambda _ctx: names, clock=lambda: 0)

    def select_store(context, selection_id):
        scope = directory.select_store(context, selection_id)
        caps = {"workbench:read"} if scope.principal.tenant_id == other else staff.capabilities
        users["Bearer merchant"] = replace(context, tenant_id=scope.principal.tenant_id, capabilities=frozenset(caps))
        return scope

    config["sessions"].selected_store = directory.selected_store
    config["sessions"].store_choices = directory.store_choices
    config["sessions"].select_store = select_store

    def ctx(target):
        status, view, _ = call(target, "GET", "/v1/context")
        assert status == 200
        return view

    def switch(target, view):
        option, = view["store_choices"]
        status, result, _ = call(target, "POST", "/v1/context",
                                 headers={"HTTP_X_STORE_SNAPSHOT": view["store_snapshot"]},
                                 body={"selection_id": option["selection_id"]})
        assert status == 200
        return result

    return ctx, switch


def test_return_to_same_store_requires_fresh_roster_even_with_latest_header(merchant, monkeypatch):
    config, db, users = merchant
    _attach_store_selection(config, db, users, monkeypatch)
    target = create_application(**config, member_login=login)
    status, first, _ = call(target, "GET", "/v1/context")
    assert status == 200
    snap = lambda view: {"HTTP_X_STORE_SNAPSHOT": view["store_snapshot"]}
    roster = call(target, "GET", PATH, headers=snap(first))[1]
    change = dict(expected_version=roster["version"], member=MEMBER, change="VIEWER")
    option, = first["store_choices"]
    status, second, _ = call(target, "POST", "/v1/context", headers=snap(first),
                             body={"selection_id": option["selection_id"]})
    assert status == 200
    option2, = second["store_choices"]
    status, again, _ = call(target, "POST", "/v1/context", headers=snap(second),
                            body={"selection_id": option2["selection_id"]})
    assert status == 200 and again["store_snapshot"] != first["store_snapshot"]
    headers = dict(snap(again), HTTP_IDEMPOTENCY_KEY="staff-roster")
    assert call(target, "POST", PATH + "/permissions", headers=headers, body=change)[0] == 409
    assert not db.events and not db.keys
    current = call(target, "GET", PATH, headers=snap(again))[1]
    assert current["version"] != roster["version"]
    change["expected_version"] = current["version"]
    assert call(target, "POST", PATH + "/permissions", headers=headers, body=change)[0] == 200
    assert len(db.events) == 1


def test_switch_back_between_header_check_and_store_command_requires_new_request(merchant, monkeypatch):
    config, db, users = merchant
    _, switch = _attach_store_selection(config, db, users, monkeypatch)
    target = create_application(**config, member_login=login)
    first = call(target, "GET", "/v1/context")[1]
    before = call(target, "GET", PATH, headers={"HTTP_X_STORE_SNAPSHOT": first["store_snapshot"]})[1]
    change = dict(expected_version=before["version"], member=MEMBER, change="VIEWER")
    read = target._body

    def switch_during_read(environ):
        result = read(environ)
        if "change" in result:
            switch(target, switch(target, first))
        return result

    monkeypatch.setattr(target, "_body", switch_during_read)
    headers = {"HTTP_X_STORE_SNAPSHOT": first["store_snapshot"], "HTTP_IDEMPOTENCY_KEY": "stale-selection"}
    assert call(target, "POST", PATH + "/permissions", headers=headers, body=change)[0] == 403
    assert not db.events and not db.keys


@pytest.mark.parametrize("reason", ["expiry", "revoked"])
def test_lock_wait_expiry_or_revocation_prevents_settings_replay(merchant, monkeypatch, reason):
    config, db, users = merchant
    deadline = db.today + timedelta(seconds=5)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=deadline.isoformat())
    target = create_application(**config, member_login=login)
    before = call(target, "GET", PATH)[1]
    body = dict(expected_version=before["version"], member=MEMBER, change="VIEWER")
    assert call(target, "POST", PATH + "/permissions", headers=KEY, body=body)[0] == 200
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
    assert call(target, "POST", PATH + "/permissions", headers=KEY, body=body)[0] == 403
    assert len(db.events) == len(db.keys) == 1


def test_settings_rejects_same_key_different_payload_and_unconfigured_store(merchant):
    config, db, _ = merchant
    target = create_application(**config, member_login=login)
    before = call(target, "GET", PATH)[1]
    body = dict(expected_version=before["version"], member=MEMBER, change="VIEWER")
    assert call(target, "POST", PATH + "/permissions", headers=KEY, body=body)[0] == 200
    assert call(target, "POST", PATH + "/permissions", headers=KEY, body=dict(body, change="MANAGER"))[0] == 400
    assert len(db.events) == len(db.keys) == 1

    bare = create_application(**{k: v for k, v in config.items() if k not in ("organization_id", "onboarding", "reporting")})
    assert call(bare, "GET", PATH)[:2][0] == 422
    for action in ("permissions", "recover", "export", "notifications"):
        status, problem, _ = call(bare, "POST", f"{PATH}/{action}", headers=KEY, body={})
        assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")


def test_managed_login_expires_at_database_deadline(merchant):
    config, db, users = merchant
    deadline = db.today + timedelta(seconds=1)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=deadline.isoformat())
    target = create_application(**config)
    assert call(target, "GET", PATH)[0] == 200
    db.today = deadline
    status, body, _ = call(target, "GET", PATH)
    assert status == 401 and body["code"] == "SESSION_INVALID"
