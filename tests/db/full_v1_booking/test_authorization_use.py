"""用正式訂位入口和第二條 app_role 連線核對旅客批准的授權邊界。"""
from unittest.mock import Mock

from db.repository import db, execution_repository
from services.authorization.policy import Authority
from services.authorization.repository import PostgresAuthorizationRepository
from tests.db.test_fulfillment_workflow import _accept_and_approve, connector, fulfillment


def test_customer_record_is_not_a_verified_merchant_basis(
    conn, tenant_a, case_factory, fulfillment, app_database_url,
):
    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    with db.connect(app_database_url) as reader, db.tenant_transaction(reader, tenant_a):
        root = execution_repository.get_execution_task(
            reader, tenant_id=tenant_a, task_id=approved["task"]["id"],
        )
        assert root["operation"] == "booking.create" and root["parent_task_id"] is None
        approval_id = approved["approval_id"]
        repo = PostgresAuthorizationRepository(reader, tenant_id=tenant_a, authority=Mock(spec=Authority))
        # 在舊案例的有效期間讀取，避免只因固定日期已過期而被拒絕。
        at = "2026-12-01T00:10:00+00:00"
        assert repo.is_approval_effective(tenant_a, approval_id, at)
        assert repo.get_approval(tenant_a, approval_id)["approved_by"]["actor_kind"] == "CUSTOMER"
        assert repo._basis(approval_id, at, grant=False) is None


def test_takeover_rolls_back_booking_claim(conn, tenant_a, case_factory, fulfillment, connector, monkeypatch):
    from uuid import uuid4

    import pytest

    from db.repository import case_repository
    from services.fulfillment.errors import WorkPhaseMismatchError

    case_id = case_factory(tenant_a)
    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_id)
    task_id = approved["task"]["id"]
    with db.tenant_transaction(conn, tenant_a):
        case_repository.take_over_ownership(
            conn, tenant_id=tenant_a, case_id=case_id,
            new_owner={"actor_kind": "EMPLOYEE", "actor_id": str(uuid4())},
        )
    create = Mock(wraps=connector.create_booking)
    monkeypatch.setattr(connector, "create_booking", create)
    with pytest.raises(WorkPhaseMismatchError, match="booking resources"):
        fulfillment.dispatch_booking(
            conn, tenant_id=tenant_a, task_id=task_id, holder="after-takeover", now="2026-12-01T00:10:00+00:00",
        )
    create.assert_not_called()
    with db.tenant_transaction(conn, tenant_a):
        task = execution_repository.get_execution_task(conn, tenant_id=tenant_a, task_id=task_id)
        assert task["status"] == "NEW" and task["lease_holder"] is None
        assert execution_repository.next_attempt_no(conn, tenant_id=tenant_a, task_id=task_id) == 1


def test_other_customer_leaves_decision_pending(conn, tenant_a, case_factory, fulfillment):
    from uuid import uuid4

    import pytest

    from db.repository import approval_repository
    from services.fulfillment.errors import WorkPhaseMismatchError
    from tests.db.test_fulfillment_workflow import SESSION_ID

    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        accepted = fulfillment.accept_order(
            conn, tenant_id=tenant_a, case_id=case_id, product_id=SESSION_ID, party_size=1,
            principal={"actor_kind": "CUSTOMER", "actor_id": str(uuid4())},
            decision_expires_at="2026-12-01T01:00:00+00:00", now="2026-12-01T00:00:00+00:00",
            expected_demand_revision=1,
        )
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(WorkPhaseMismatchError, match="booking subject"):
            fulfillment.approve_consent(
                conn, tenant_id=tenant_a, work_id=accepted["work"]["id"], decision_id=accepted["decision_id"],
                expected_revision=1, selected_option_id="approve",
                approved_by={"actor_kind": "CUSTOMER", "actor_id": str(uuid4())},
                verified_actor_ref="other-customer", scope_manifest=[{"item_id": "booking", "operation": "booking.create"}],
                approved_at="2026-12-01T00:05:00+00:00", now="2026-12-01T00:05:00+00:00",
            )
        decision = approval_repository.get_decision_request(
            conn, tenant_id=tenant_a, decision_id=accepted["decision_id"],
        )
        assert decision["status"] == "PENDING"
        assert execution_repository.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=accepted["work"]["id"]) == []


def test_new_running_work_revision_blocks_dispatch(conn, tenant_a, case_factory, fulfillment, connector, monkeypatch):
    import pytest

    from db.repository import work_repository
    from services.fulfillment.errors import WorkPhaseMismatchError

    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    task = approved["task"]
    with db.tenant_transaction(conn, tenant_a):
        work_repository.update_work_status(
            conn, tenant_id=tenant_a, work_id=task["work_id"],
            expected_revision=task["request_snapshot"]["work_revision"], new_status="RUNNING",
        )
    create = Mock(wraps=connector.create_booking)
    monkeypatch.setattr(connector, "create_booking", create)
    with pytest.raises(WorkPhaseMismatchError, match="booking resources"):
        fulfillment.dispatch_booking(
            conn, tenant_id=tenant_a, task_id=task["id"], holder="stale-work", now="2026-12-01T00:10:00+00:00",
        )
    create.assert_not_called()
    with db.tenant_transaction(conn, tenant_a):
        current = execution_repository.get_execution_task(conn, tenant_id=tenant_a, task_id=task["id"])
        assert current["status"] == "NEW" and current["lease_holder"] is None
        assert execution_repository.next_attempt_no(conn, tenant_id=tenant_a, task_id=task["id"]) == 1


def test_nonzero_owner_revision_persisted_before_first_dispatch(conn, tenant_a, case_factory, fulfillment):
    from uuid import uuid4

    import pytest

    from db.repository import case_repository
    from services.fulfillment.errors import WorkPhaseMismatchError

    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        revision = case_repository.take_over_ownership(
            conn, tenant_id=tenant_a, case_id=case_id,
            new_owner={"actor_kind": "EMPLOYEE", "actor_id": str(uuid4())},
        )
    with pytest.raises(WorkPhaseMismatchError, match="owner revision"):
        _accept_and_approve(fulfillment, conn, tenant_a, case_id, expected_owner_revision=revision - 1)
    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_id, expected_owner_revision=revision)
    with db.tenant_transaction(conn, tenant_a):
        root = execution_repository.get_execution_task(conn, tenant_id=tenant_a, task_id=approved["task"]["id"])
        assert root["owner_revision"] == root["request_snapshot"]["owner_revision"] == revision > 0


def test_same_booking_use_replayed_on_two_connections(conn, tenant_a, case_factory, fulfillment, app_database_url):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from services.authorization.canonical_json import payload_hash
    from services.authorization.repository import ref
    from services.authorization.service import AuthorizationService

    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    task = approved["task"]
    assert task["manifest_item_id"] == "booking"
    assert task["request_hash"] == payload_hash(task["request_snapshot"])
    barrier = Barrier(2)

    def replay(_):
        with db.connect(app_database_url) as other, db.tenant_transaction(other, tenant_a):
            repo = PostgresAuthorizationRepository(
                other, tenant_id=tenant_a, authority=fulfillment._authority_factory(other, tenant_a),
            )
            issue = repo.get_idempotency(tenant_a, str(task["work_id"]), "issue", task["business_key"])
            key = issue["result_ref"]["id"]
            authorization = repo.get_authorization(tenant_a, key)
            assert authorization["consent_refs"] == task["request_snapshot"]["required_consent_refs"]
            assert authorization["grant_refs"] and issue["request_hash"] == task["request_hash"]
            barrier.wait(timeout=10)
            return AuthorizationService(repo).consume_authorization_use(
                tenant_id=tenant_a, authorization_id=key, root_task_id=ref(tenant_a, task["id"]),
                root_business_key=task["business_key"], request_hash=task["request_hash"],
                used_at="", now="",
            )["id"]

    with ThreadPoolExecutor(2) as workers:
        assert list(workers.map(replay, range(2))) == [str(task["authorization_use_id"])] * 2
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("""
            SELECT count(*) FROM authorization_use WHERE tenant_id=%s AND root_task_id=%s
        """, (tenant_a, task["id"])).fetchone() == (1,)


def test_revoked_merchant_grant_rolls_back_claim(conn, tenant_a, case_factory, fulfillment, connector, monkeypatch):
    from uuid import uuid4

    import pytest

    from db.repository import approval_repository
    from services.authorization.errors import AuthorizationError

    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    task = approved["task"]
    source = fulfillment._authority_factory(conn, tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        approval_repository.revoke_approval(
            conn, tenant_id=tenant_a, revocation_id=str(uuid4()), approval_id=source.merchant_approval["id"],
            revoked_by=source.employee, reason="撤回演練政策", effective_at=source.merchant_approval["approved_at"],
        )
    create = Mock(wraps=connector.create_booking)
    monkeypatch.setattr(connector, "create_booking", create)
    with pytest.raises(AuthorizationError):
        fulfillment.dispatch_booking(conn, tenant_id=tenant_a, task_id=task["id"], holder="revoked",
                                     now="2026-12-01T00:10:00+00:00")
    create.assert_not_called()
    with db.tenant_transaction(conn, tenant_a):
        current = execution_repository.get_execution_task(conn, tenant_id=tenant_a, task_id=task["id"])
        assert current["status"] == "NEW" and current["lease_holder"] is None
        assert execution_repository.next_attempt_no(conn, tenant_id=tenant_a, task_id=task["id"]) == 1


def test_competing_customer_confirmations_create_one_root(conn, tenant_a, case_factory, fulfillment, app_database_url):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    from scripts.full_v1_recovery import SyntheticBookingAuthority, synthetic_booking_expiry
    from services.fulfillment.errors import WorkPhaseMismatchError
    from tests.db.test_fulfillment_workflow import SESSION_ID

    case = case_factory(tenant_a)
    now = "2026-12-01T00:05:00+00:00"
    customer = dict(actor_kind="CUSTOMER", actor_id=str(uuid4()))
    with db.tenant_transaction(conn, tenant_a):
        accepted = fulfillment.accept_order(
            conn, tenant_id=tenant_a, case_id=case, product_id=SESSION_ID, party_size=2, principal=customer,
            decision_expires_at=synthetic_booking_expiry(fulfillment.catalog), now=now, expected_demand_revision=1,
        )
        authority = SyntheticBookingAuthority(conn, tenant_a, accepted, "confirmation-race", one_off=True)
    fulfillment._authority_factory = lambda conn, tenant: authority
    work_id = accepted["work"]["id"]
    barrier = Barrier(2)

    def compete(_):
        with db.connect(app_database_url) as other:
            barrier.wait(timeout=10)
            try:
                with db.tenant_transaction(other, tenant_a):
                    return fulfillment.approve_consent(
                        other, tenant_id=tenant_a, work_id=work_id, decision_id=accepted["decision_id"],
                        expected_revision=1, selected_option_id="approve", approved_by=customer,
                        merchant_approval_id=authority.merchant_approval["id"],
                        verified_actor_ref="confirmation-race", approved_at=now, now=now,
                        scope_manifest=[dict(item_id="booking", operation="booking.create")],
                    )["task"]["authorization_use_id"]
            except WorkPhaseMismatchError as exc:
                assert "RUNNING" in str(exc)
                return None

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(compete, range(2)))
    assert results.count(None) == 1
    with db.tenant_transaction(conn, tenant_a):
        task, = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work_id)
        assert task["authorization_use_id"] and task["authorization_use_id"] in results
        assert conn.execute("""
            SELECT count(*) FROM authorization_use WHERE tenant_id=%s AND root_business_key=%s
        """, (tenant_a, task["business_key"])).fetchone() == (1,)
