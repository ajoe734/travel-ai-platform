"""FV1-DATA 使用正式遷移及非管理員登入，驗證讀寫與耐久責任。"""
from uuid import uuid4

import psycopg
import pytest
from psycopg import errors

from db.repository import case_repository, db, execution_repository, full_v1 as repo, work_repository
from db.seeds import full_v1 as seed


@pytest.fixture
def stores(admin_database_url, conn):
    namespace, actor = uuid4(), uuid4()
    with conn.transaction():
        login, role = conn.execute("SELECT session_user,current_user").fetchone()
        assert role == "app_role" and login != role
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, login)
    north, south = (seed.ids(namespace, label) for label in ("north", "south"))
    for x in (north, south):
        with repo.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
            seed.itinerary(conn, x)
    return actor, north, south


def test_store_switch_and_revocation(conn, stores, admin_database_url):
    actor, a, b = stores
    for x, currency in ((a, "TWD"), (b, "JPY")):
        with repo.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
            assert conn.execute("SELECT total_currency FROM order_record").fetchall() == [(currency,)]
            assert conn.execute("SELECT count(DISTINCT channel) FROM source_account").fetchone() == (2,)
            assert conn.execute("SELECT count(DISTINCT supplier_id) FROM supply_item").fetchone() == (4,)
    with repo.store_transaction(conn, tenant_id=a["store"], actor_id=actor):
        assert repo.current_source(conn, b["version"], "QUOTE") is None
        assert not conn.execute("UPDATE notification_condition SET status='ACCEPTED' WHERE id=%s",
                                (b["notification"],)).rowcount
        with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
            conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'X')", (b["store"], uuid4(), uuid4()))
        with pytest.raises(errors.ForeignKeyViolation), conn.transaction():
            repo.queue_notification(conn, tenant_id=a["store"], notification_id=uuid4(),
                                    work_id=b["work"], contract_version="v1", condition_id="other",
                                    required=False, business_key="other", channel="OTA", external_ref="e")
        with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
            conn.execute("UPDATE store_membership SET revoked_at=NULL")
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("UPDATE store_membership SET revoked_at=now() WHERE tenant_id=%s", (b["store"],))
    with pytest.raises(PermissionError):
        with repo.store_transaction(conn, tenant_id=b["store"], actor_id=actor):
            pytest.fail("revoked store")
    with db.tenant_transaction(conn, b["store"]):
        assert not case_repository.get_case(conn, tenant_id=b["store"], case_id=b["case"])
        assert not conn.execute("SELECT * FROM source_account").fetchall()
    with repo.store_transaction(conn, tenant_id=a["store"], actor_id=actor):
        assert case_repository.get_case(conn, tenant_id=a["store"], case_id=a["case"])


def test_identity_split_and_takeover(conn, stores):
    actor, a, b = stores

    def ref(value):
        return {"tenant_id": a["store"], "id": str(value)}

    link = dict(schema_version="1.0", tenant_id=a["store"], link=ref(uuid4()), revision=1,
                conversation=ref(a["conversation"]), channel_identity=ref(uuid4()),
                subject=ref(uuid4()), proof=ref(uuid4()), status="VERIFIED")
    owner = dict(actor_kind="EMPLOYEE", actor_id=str(actor))
    with repo.store_transaction(conn, tenant_id=a["store"], actor_id=actor):
        repo.append_identity(conn, link, case_id=a["case"])
        repo.append_identity(conn, dict(link, revision=2, status="REVOKED", revocation=ref(uuid4())),
                             case_id=a["case"])
        assert conn.execute("SELECT status FROM identity_link ORDER BY revision").fetchall() == [
            ("VERIFIED",), ("REVOKED",)]
        with pytest.raises(errors.ForeignKeyViolation), conn.transaction():
            repo.take_over(conn, tenant_id=a["store"], case_id=a["case"], work_id=b["work"], owner=owner)
        assert repo.take_over(conn, tenant_id=a["store"], case_id=a["case"], work_id=a["work"], owner=owner) == 1
        assert conn.execute("SELECT scope,owner_revision FROM ownership ORDER BY scope").fetchall() == [
            ("EXECUTION", 1), ("REPLY", 1)]


def test_recovery_and_withdrawal(conn, stores, app_database_url):
    actor, a, _ = stores
    with repo.store_transaction(conn, tenant_id=a["store"], actor_id=actor):
        assert repo.current_source(conn, a["version"], "QUOTE")["source_revision"] == "etag-1"
        assert not repo.current_source(conn, a["version"], "MARKETING")
        for state in ("SCHEDULED", "UNKNOWN", "PENDING", "SENT", "DONE"):
            task = uuid4()
            execution_repository.create_execution_task(
                conn, tenant_id=a["store"], task_id=str(task), work_id=a["work"], kind="ACTION",
                operation="supplier.request", business_key="supplier:" + state, request_hash="a"*64,
                request_snapshot={}, postcondition_version="v1", postcondition={})
            conn.execute("INSERT INTO operation_schedule VALUES (%s,%s,%s,%s,1,%s,%s)",
                         (a["store"], a["work"], task, a["version"], seed.OBSERVED, state))
        repo.record_source(conn, dict(seed.source(a), usage="HISTORICAL_ONLY"), version_id=a["version"],
                           revision=2, fragment_ref="withdrawal", confirmed=True)
        assert not repo.current_source(conn, a["version"], "QUOTE")
        with pytest.raises(errors.CheckViolation), conn.transaction():
            repo.record_source(conn, seed.source(a), version_id=a["version"], revision=3,
                               fragment_ref="stale", confirmed=True)
        assert conn.execute("SELECT count(*) FROM source_version").fetchone() == (2,)
    with db.connect(app_database_url) as fresh:
        with repo.store_transaction(fresh, tenant_id=a["store"], actor_id=actor):
            due = repo.due_operations(fresh, as_of=seed.OBSERVED)
            assert {r["business_key"]: r["next_action"] for r in due} == {
                "supplier:SCHEDULED": "REASSESS", "supplier:UNKNOWN": "RECONCILE",
                "supplier:PENDING": "RECONCILE", "supplier:SENT": "RECONCILE"}


def test_partial_supply_and_delivery(conn, stores):
    actor, a, _ = stores
    with repo.store_transaction(conn, tenant_id=a["store"], actor_id=actor):
        notice = dict(tenant_id=a["store"], notification_id=a["notification"], work_id=a["work"],
                      contract_version="v1", condition_id="ticket", required=True,
                      business_key="notice:1", channel="DIRECT", external_ref="receipt-1")
        assert repo.queue_notification(conn, **notice) == a["notification"]
        with pytest.raises(ValueError, match="conflict"):
            repo.queue_notification(conn, **dict(notice, channel="OTA"))
        conn.execute("UPDATE notification_condition SET status='ACCEPTED'")

        def complete():
            return work_repository.update_work_status(
                conn, tenant_id=a["store"], work_id=a["work"], expected_revision=1,
                new_status="COMPLETED", completion_record={"summary": "合成行程已確認並送達"})


        with pytest.raises(errors.CheckViolation), conn.transaction():
            complete()
        with pytest.raises(errors.CheckViolation), conn.transaction():
            conn.execute("""UPDATE notification_condition SET status='DELIVERED',
                            evidence_id=(SELECT evidence_id FROM supply_item WHERE revision=1
                                         AND status='CONFIRMED' LIMIT 1)""")
        item, supplier, external = conn.execute(
            "SELECT id,supplier_id,external_ref FROM supply_item WHERE status='PENDING'").fetchone()
        # 用 savepoint 分別隔離兩個獨立的完成條件。
        with conn.transaction(force_rollback=True):
            preview = uuid4()
            work_repository.create_completion_evidence(
                conn, tenant_id=a["store"], evidence_id=str(preview), work_id=a["work"],
                evidence_type="SUPPLY_CONFIRMED", environment="MOCK", external_ref=external,
                source_account=a["account"], source_revision="etag-1", observed_at=seed.OBSERVED,
                verified_at=seed.OBSERVED, payload_hash="f"*64, verifier_version="v1")
            repo.append_supply(conn, tenant_id=a["store"], item_id=item, revision=2,
                               case_id=a["case"], work_id=a["work"], supplier_id=supplier,
                               source_version_id=a["version"], source_version_revision=1,
                               quote_id=a["quote"], quote_revision=1, external_ref=external,
                               evidence_id=preview, status="CONFIRMED")
            with pytest.raises(errors.CheckViolation), conn.transaction():
                complete()  # 四段都已確認，必送通知僅受理
        for kind, ref in (("NOTIFICATION_DELIVERED", "receipt-1"), ("SUPPLY_CONFIRMED", external)):
            evidence = uuid4()
            conn.execute("""INSERT INTO completion_evidence (tenant_id,id,work_id,evidence_type,
                         source_account,environment,external_ref,source_revision,observed_at,
                         verified_at,payload_hash,verifier_version)
                         VALUES (%s,%s,%s,%s,%s,'MOCK',%s,'etag-1',now(),now(),repeat('a',64),'v1')""",
                         (a["store"], evidence, a["work"], kind, a["account"], ref))
            if kind == "SUPPLY_CONFIRMED":
                repo.append_supply(conn, tenant_id=a["store"], item_id=item, revision=2,
                                   case_id=a["case"], work_id=a["work"], supplier_id=supplier,
                                   source_version_id=a["version"], source_version_revision=1,
                                   quote_id=a["quote"], quote_revision=1, external_ref=ref,
                                   evidence_id=evidence, status="CONFIRMED")
            else:
                conn.execute("UPDATE notification_condition SET status='DELIVERED', evidence_id=%s",
                             (evidence,))
                with pytest.raises(errors.CheckViolation), conn.transaction():
                    complete()  # 已送達，仍有一段供應未確認
        assert complete()["status"] == "COMPLETED"


def test_account_capability(conn, stores):
    from dataclasses import replace
    from connectors.mocks.account import MockAccount
    from connectors.mocks.services import SupplierMock
    from connectors.types import AuthorizationState

    actor, a, b = stores
    account = MockAccount(a["store"], a["account"], seed.OBSERVED, environment="test")
    descriptor = SupplierMock(account, {}).describe_capability("quote.read")
    descriptor = replace(descriptor, authorization_state=AuthorizationState.REVOKED)
    with repo.store_transaction(conn, tenant_id=a["store"], actor_id=actor):
        repo.record_capability(conn, tenant_id=a["store"], descriptor=descriptor, contract_version="v1")
        assert conn.execute("""SELECT support,authorization_state,merchant_consent,
                             operational_availability,production_enabled FROM capability_evidence""").fetchone() == (
                                 "SUPPORTED", "REVOKED", "GRANTED", "AVAILABLE", False)
        for change, error in [({"account_id": b["account"]}, errors.ForeignKeyViolation),
                              ({"environment": "production"}, errors.InsufficientPrivilege)]:
            modified = replace(descriptor, verification=replace(descriptor.verification, **change))
            with pytest.raises(error), conn.transaction():
                repo.record_capability(conn, tenant_id=a["store"], descriptor=modified,
                                       contract_version="v1", evidence_ref="fixture")
