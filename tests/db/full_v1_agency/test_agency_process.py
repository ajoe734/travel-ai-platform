"""正式 migration、據點登入、來源、批准及 Work 事件，合成外部回讀。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest

from connectors.idempotency import request_hash
from db.repository import approval_repository, case_repository, full_v1, work_repository
from db.seeds import full_v1 as seed
from services.agency.service import StaleDemandError, process, read_itinerary
from services.authorization.canonical_json import payload_hash
from tests.full_v1.agency.test_package import inputs, LEAD


@pytest.fixture
def itinerary(conn, admin_database_url):
    namespace, actor = uuid4(), uuid4()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
    store = seed.ids(namespace, "north")
    tenant, work = store["store"], str(uuid4())
    access = dict(tenant_id=tenant, actor_id=str(actor))
    now = datetime.now(timezone.utc) - timedelta(seconds=2)
    subject = dict(actor_kind="CUSTOMER", actor_id=str(uuid4()))
    issue = inputs(tenant, now.isoformat(), (now + timedelta(hours=3)).isoformat(),
                   (now + timedelta(days=5)).isoformat())
    with full_v1.store_transaction(conn, **access):
        work_repository.create_work(
            conn, tenant_id=tenant, work_id=work, case_id=store["case"], work_type="BOOKING",
            objective="組合", principal=subject, completion_contract_version="v1", completion_conditions=[])
        for product in issue["catalog"].products.values():
            account = product.inventory
            conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'DIRECT')",
                         (tenant, account.account_id, account.source_id))
        for reading in issue["catalog"].readings.values():
            full_v1.record_source(conn, reading.ref, version_id=str(uuid4()), revision=1,
                                  fragment_ref="fixture", confirmed=True, valid_until=reading.expires_at)
    key = dict(**access, work_id=work, case_id=store["case"], lead=LEAD)
    return key, issue, access, subject


def approve(conn, itinerary, view):
    key, _, access, subject = itinerary
    package = view["package"]
    approval = str(uuid4())
    tenant = key["tenant_id"]
    with full_v1.store_transaction(conn, **access):
        approval_repository.approve_decision(
            conn, tenant_id=tenant, decision_id=view["decision_id"], reviewed_revision=1,
            selected_option_id="approve", approval_id=approval, approved_by=subject,
            verified_actor_ref="verified", approved_payload=package, payload_hash=payload_hash(package),
            scope_manifest=[], approved_at=datetime.now(timezone.utc).isoformat(),
            policy_version=package["policy_ref"])
    return approval


def test_approval_revocation_and_isolation(conn, itinerary):
    key, issue, access, subject = itinerary
    view = process(conn, **key, issue=dict(issue, expected_revision=0))
    assert view["state"].required_consent
    tenant = key["tenant_id"]
    approval = approve(conn, itinerary, view)
    assert process(conn, **key)["state"].required_consent is None
    with full_v1.store_transaction(conn, **access):
        approval_repository.revoke_approval(
            conn, tenant_id=tenant, revocation_id=str(uuid4()), approval_id=approval,
            revoked_by=subject, reason="撤回", effective_at=datetime.now(timezone.utc).isoformat())
    assert process(conn, **key)["state"].required_consent
    for field in ("actor_id", "case_id", "tenant_id", "work_id"):
        with pytest.raises(PermissionError):
            process(conn, **(key | {field: str(uuid4())}))
    with pytest.raises(ValueError, match="版本"):
        process(conn, **key, issue=dict(issue, expected_revision=0))


def test_missing_work_after_lock_is_rejected(conn, itinerary, monkeypatch):
    key, issue, _, _ = itinerary
    monkeypatch.setattr(work_repository, "get_work", lambda *args, **kwargs: None)
    with pytest.raises(PermissionError, match="無此案件工作"):
        process(conn, **key, issue=dict(issue, expected_revision=0))


def record(conn, itinerary, view, item, kind, **changes):
    key, _, access, _ = itinerary
    tenant = key["tenant_id"]
    result = view["results"][item]
    event = dict(event_id=str(uuid4()), item=item, kind=kind, operation=result["operation"],
                 revision=result["revision"], evidence_id=str(uuid4()),
                 quote_hash=request_hash(view["package"]), **changes)
    now = datetime.now(timezone.utc).isoformat()
    evidence = {"WEATHER_CANCELLED": "SUPPLY_CANCELLED", "CONTACT_SENT": "CONTACT_SENT",
                "FLIGHT_CHANGED": "FLIGHT_CHANGED", "PROMISED": "PROMISED",
                "IMPACT_VERIFIED": "IMPACT_VERIFIED"}.get(kind, "SUPPLY_" + kind)
    with full_v1.store_transaction(conn, **access):
        work_repository.create_completion_evidence(
            conn, tenant_id=tenant, work_id=key["work_id"], evidence_id=event["evidence_id"],
            evidence_type=evidence, environment="MOCK", external_ref=item, observed_at=now,
            verifier_version="v1", source_account=result["supplier"], source_revision="2",
            verified_at=now, payload_hash=request_hash(event))
    return event


def test_verified_supply_expiry_and_replay(conn, itinerary):
    key, issue, access, _ = itinerary
    view = process(conn, **key, issue=dict(issue, expected_revision=0))
    for item in ("room", "pass", "tour"):
        view = process(conn, **key, event=record(conn, itinerary, view, item, "CONFIRMED"))
    contact = record(conn, itinerary, view, "ride", "CONTACT_SENT")
    with pytest.raises(ValueError, match="證據"):
        process(conn, **key, event=contact | {"kind": "CONFIRMED"})
    view = process(conn, **key, event=contact)
    assert view["state"].supply_label == "部分確認"
    assert view["state"].segments["ride"].source.contact_sent
    deadline = datetime.now(timezone.utc) + timedelta(minutes=30)
    view = process(conn, **key, event=record(conn, itinerary, view, "ride", "HELD", hold_until=deadline.isoformat()))
    assert view["next_wakeup"] == deadline - LEAD
    with full_v1.store_transaction(conn, **access):
        due = full_v1.due_operations(conn, as_of=deadline - LEAD)
        assert [r["operation"] for r in due] == ["agency.hold_followup"]
    view = process(conn, **key, event=record(conn, itinerary, view, "ride", "CONFIRMED"))
    assert view["state"].supply_label == "全部確認"
    assert len(view["stale"]["cancelled"]) == 2
    with full_v1.store_transaction(conn, **access):
        assert conn.execute("SELECT state FROM operation_schedule WHERE work_id=%s",
                            (key["work_id"],)).fetchall() == [("CANCELLED",)] * 2
    for kind in ("FLIGHT_CHANGED", "WEATHER_CANCELLED"):
        event = record(conn, itinerary, view, "ride", kind, channel="DIRECT")
        view = process(conn, **key, event=event)
        history = view["history"]
        assert history[event["event_id"]]["impacts"].keys() == {"ride", "tour"}
        assert process(conn, **key, event=event)["history"] == history
        with pytest.raises(ValueError, match="衝突"):
            process(conn, **key, event=event | {"channel": "OTHER"})
    assert view["state"].supply_label == "部分確認"
    with full_v1.store_transaction(conn, **access):
        assert conn.execute("SELECT count(*) FROM notification_condition WHERE work_id=%s",
                            (key["work_id"],)).fetchone() == (2,)


def revise_source(conn, access, reading):
    with full_v1.store_transaction(conn, **access):
        version_id, = conn.execute(
            "SELECT id FROM source_version WHERE tenant_id=%s AND account_id=%s AND purpose=%s AND revision=1",
            (access["tenant_id"], reading.ref["account"]["id"], reading.ref["purpose"])).fetchone()
        full_v1.record_source(conn, reading.ref, version_id=version_id, revision=2, fragment_ref="revision",
                              confirmed=True, valid_until=reading.expires_at)


def test_reprice_and_promise_gates(conn, itinerary):
    key, issue, access, _ = itinerary
    tenant = key["tenant_id"]
    view = process(conn, **key, issue=dict(issue, expected_revision=0))
    approve(conn, itinerary, view)
    for item in ("room", "pass", "tour"):
        view = process(conn, **key, event=record(conn, itinerary, view, item, "CONFIRMED"))
    assert view["state"].required_consent is None
    old = view["results"]
    price = issue["catalog"].readings[tenant, "ride", "PRICE"]
    price.data.update(amount_minor=3900, revision="2")
    price.ref.update(source_revision="2")
    revise_source(conn, access, price)
    view = process(conn, **key, issue=dict(issue, expected_revision=1))
    assert view["state"].required_consent and view["state"].delta_minor == {"TWD": 300}
    assert view["results"]["room"] == old["room"]
    ride = view["results"]["ride"]
    assert ride["operation"] == old["ride"]["operation"] and ride["snapshot"] != old["ride"]["snapshot"]
    view = process(conn, **key, event=record(conn, itinerary, view, "ride", "CONFIRMED"))
    with full_v1.store_transaction(conn, **access):
        assert conn.execute("""SELECT quote_id::text,quote_revision FROM supply_item
                               WHERE tenant_id=%s AND id=%s AND status='CONFIRMED'""",
                            (tenant, ride["id"])).fetchone() == (ride["snapshot"], 2)
    # 已確認的分項仍對應首次快照，改價後的交通查核則屬第二版。
    with full_v1.store_transaction(conn, **access):
        conn.execute("SET TRANSACTION READ ONLY")
        scope = dict(tenant_id=tenant, work_id=key["work_id"])
        replay = read_itinerary(conn, **scope)
        assert replay == tuple(view[k] for k in ("package", "previous", "decision_id", "results", "history"))
        assert {k: row["quote_revision"] for k, row in replay[3].items()} == {
            "room": 1, "pass": 1, "tour": 1, "ride": 2}
        for field in scope:
            assert read_itinerary(conn, **(scope | {field: str(uuid4())})) == (None, None, None, {}, {})
    promise = record(conn, itinerary, view, "ride", "PROMISED")
    with pytest.raises(ValueError, match="旅客同意"):
        process(conn, **key, event=promise)
    approve(conn, itinerary, view)
    change = record(conn, itinerary, view, "room", "FLIGHT_CHANGED", channel="DIRECT")
    view = process(conn, **key, event=change)
    with pytest.raises(ValueError, match="完整供應"):
        process(conn, **key, event=promise)
    verified = record(conn, itinerary, view, "room", "IMPACT_VERIFIED", change_ref=change["evidence_id"])
    view = process(conn, **key, event=verified)
    view = process(conn, **key, event=promise)
    assert view["results"]["ride"]["PROMISED"] == promise["evidence_id"]
    inventory = issue["catalog"].readings[tenant, "tour", "INVENTORY"]
    inventory.ref.update(usage="HISTORICAL_ONLY")
    revise_source(conn, access, inventory)
    with pytest.raises(ValueError, match="來源已失效"):
        process(conn, **key, event=record(conn, itinerary, view, "room", "PROMISED"))
    view = process(conn, **key, event=record(conn, itinerary, view, "room", "CANCELLED", channel="DIRECT"))
    with full_v1.store_transaction(conn, **access):
        assert conn.execute("""SELECT quote_id::text,quote_revision FROM supply_item
                               WHERE tenant_id=%s AND id=%s AND status='CANCELLED'""",
                            (tenant, old["room"]["id"])).fetchone() == (old["room"]["snapshot"], 1)


def test_demand_revision_requires_requote_and_new_consent(conn, itinerary):
    key, issue, access, _ = itinerary
    tenant = key["tenant_id"]
    view = process(conn, **key, issue=dict(issue, expected_revision=0))
    approve(conn, itinerary, view)
    for item in view["results"]:
        view = process(conn, **key, event=record(conn, itinerary, view, item, "CONFIRMED"))
    assert view["state"].required_consent is None
    promise = record(conn, itinerary, view, "ride", "PROMISED")

    def saved():
        with full_v1.store_transaction(conn, **access):
            return [conn.execute(f"SELECT count(*) FROM {name} WHERE tenant_id=%s", (tenant,)).fetchone()[0]
                    for name in ("quote_snapshot", "decision_request", "work_event", "supply_item")]

    with full_v1.store_transaction(conn, **access):
        assert case_repository.revise_demand(conn, tenant_id=tenant, case_id=key["case_id"]) == 2
    before = saved()
    assert process(conn, **key)["state"].required_consent
    with pytest.raises(ValueError, match="旅客同意"):
        process(conn, **key, event=promise)
    for value in (1, 3, None, "2", True):
        with pytest.raises(StaleDemandError):
            process(conn, **key, issue=dict(issue, expected_revision=1, demand_revision=value))
    with pytest.raises(TypeError, match="demand_revision"):
        process(conn, **key, issue={k: v for k, v in dict(issue, expected_revision=1).items()
                                    if k != "demand_revision"})
    assert saved() == before
    view = process(conn, **key, issue=dict(issue, expected_revision=1, demand_revision=2))
    assert view["package"]["demand_revision"] == 2 and view["state"].required_consent
    approve(conn, itinerary, view)
    view = process(conn, **key, event=record(conn, itinerary, view, "ride", "PROMISED"))
    assert view["results"]["ride"]["PROMISED"]


@pytest.mark.parametrize("status", ["DECLINED", "EXPIRED"])
def test_replace_supplier_after_verified_closure(conn, itinerary, status):
    key, issue, access, _ = itinerary
    tenant = key["tenant_id"]
    view = process(conn, **key, issue=dict(issue, expected_revision=0))
    approve(conn, itinerary, view)
    for item in ("room", "pass", "tour"):
        view = process(conn, **key, event=record(conn, itinerary, view, item, "CONFIRMED"))
    if status == "EXPIRED":
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        view = process(conn, **key, event=record(conn, itinerary, view, "ride", "HELD", hold_until=past))
        assert view["state"].required_consent
    view = process(conn, **key, event=record(conn, itinerary, view, "ride", status))
    if status == "EXPIRED":
        assert view["state"].required_consent
    old = view["results"]["ride"]
    alternate = inputs(tenant, service_at=issue["requirements"]["ride"].service_at,
                       now=issue["catalog"].readings[tenant, "ride", "PRICE"].ref["observed_at"],
                       end=issue["deadline"])["catalog"]
    product = alternate.products[tenant, "ride"]
    issue["catalog"].products[tenant, "ride"] = product
    with full_v1.store_transaction(conn, **access):
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'DIRECT')",
                     (tenant, product.inventory.account_id, product.inventory.source_id))
        for purpose in ("PRICE", "INVENTORY"):
            reading = alternate.readings[tenant, "ride", purpose]
            issue["catalog"].readings[tenant, "ride", purpose] = reading
            full_v1.record_source(conn, reading.ref, version_id=str(uuid4()), revision=1,
                                  fragment_ref="alternate", confirmed=True, valid_until=reading.expires_at)
    issue["requirements"]["ride"] = replace(issue["requirements"]["ride"], fulfiller="另一車行")
    with pytest.raises(ValueError, match="跨供應商"):
        process(conn, **key, issue=dict(issue, expected_revision=1))
    close = record(conn, itinerary, view, "ride", "CANCELLED")
    with pytest.raises(ValueError, match="證據"):
        process(conn, **key, event=close | {"evidence_id": old["evidence_id"]})
    view = process(conn, **key, event=close)
    assert not view["notifications"] and "notification" not in view["history"][close["event_id"]]
    view = process(conn, **key, issue=dict(issue, expected_revision=1))
    new = view["results"]["ride"]
    assert new["supplier"] == product.inventory.account_id and new["operation"] != old["operation"]
    assert view["state"].required_consent and view["state"].supply_label == "部分確認"
    view = process(conn, **key, event=record(conn, itinerary, view, "ride", "CONFIRMED"))
    assert view["state"].supply_label == "全部確認"
    with full_v1.store_transaction(conn, **access):
        assert conn.execute("""SELECT status,evidence_id::text FROM supply_item
                               WHERE tenant_id=%s AND id=%s ORDER BY revision DESC LIMIT 1""",
                            (tenant, old["id"])).fetchone() == ("CANCELLED", close["evidence_id"])
