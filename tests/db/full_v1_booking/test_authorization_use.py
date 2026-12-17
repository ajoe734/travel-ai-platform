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
