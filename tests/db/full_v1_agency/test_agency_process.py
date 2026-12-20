"""正式 migration、據點登入、來源、批准及 Work 事件，合成外部回讀。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest

from connectors.idempotency import request_hash
from db.repository import approval_repository, full_v1, work_repository
from db.seeds import full_v1 as seed
from services.agency.service import process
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


def test_approval_revocation_and_isolation(conn, itinerary):
    key, issue, access, subject = itinerary
    view = process(conn, **key, issue=dict(issue, expected_revision=0))
    package = view["package"]
    assert view["state"].required_consent
    approval = str(uuid4())
    tenant = key["tenant_id"]
    with full_v1.store_transaction(conn, **access):
        approval_repository.approve_decision(
            conn, tenant_id=tenant, decision_id=view["decision_id"], reviewed_revision=1,
            selected_option_id="approve", approval_id=approval, approved_by=subject,
            verified_actor_ref="verified", approved_payload=package, payload_hash=payload_hash(package),
            scope_manifest=[], approved_at=datetime.now(timezone.utc).isoformat(),
            policy_version=package["policy_ref"])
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


def test_verified_supply_expiry_and_replay(conn, itinerary):
    key, issue, access, _ = itinerary
    view = process(conn, **key, issue=dict(issue, expected_revision=0))
    tenant = key["tenant_id"]

    def record(item, kind, **changes):
        result = view["results"][item]
        event = dict(event_id=str(uuid4()), item=item, kind=kind, operation=result["operation"],
                     revision=result["revision"], evidence_id=str(uuid4()),
                     quote_hash=request_hash(view["package"]), **changes)
        now = datetime.now(timezone.utc).isoformat()
        evidence = {"WEATHER_CANCELLED": "SUPPLY_CANCELLED", "CONTACT_SENT": "CONTACT_SENT",
                    "FLIGHT_CHANGED": "FLIGHT_CHANGED"}.get(kind, "SUPPLY_" + kind)
        with full_v1.store_transaction(conn, **access):
            work_repository.create_completion_evidence(
                conn, tenant_id=tenant, work_id=key["work_id"], evidence_id=event["evidence_id"],
                evidence_type=evidence, environment="MOCK", external_ref=item, observed_at=now,
                verifier_version="v1", source_account=result["supplier"], source_revision="2",
                verified_at=now, payload_hash=request_hash(event))
        return event

    for item in ("room", "pass", "tour"):
        view = process(conn, **key, event=record(item, "CONFIRMED"))
    contact = record("ride", "CONTACT_SENT")
    with pytest.raises(ValueError, match="證據"):
        process(conn, **key, event=contact | {"kind": "CONFIRMED"})
    view = process(conn, **key, event=contact)
    assert view["state"].supply_label == "部分確認"
    assert view["state"].segments["ride"].source.contact_sent
    deadline = datetime.now(timezone.utc) + timedelta(minutes=30)
    view = process(conn, **key, event=record("ride", "HELD", hold_until=deadline.isoformat()))
    assert view["next_wakeup"] == deadline - LEAD
    with full_v1.store_transaction(conn, **access):
        due = full_v1.due_operations(conn, as_of=deadline - LEAD)
        assert [r["operation"] for r in due] == ["agency.hold_followup"]
    view = process(conn, **key, event=record("ride", "CONFIRMED"))
    assert view["state"].supply_label == "全部確認"
    assert len(view["stale"]["cancelled"]) == 2
    for kind in ("FLIGHT_CHANGED", "WEATHER_CANCELLED"):
        event = record("ride", kind, channel="DIRECT")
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
