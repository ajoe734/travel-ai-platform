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
