"""還原演練使用正式接單、批准、派送邏輯，只替換儲存與交易 I/O。"""
from contextlib import nullcontext
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.idempotency import request_hash
from scripts import full_v1_recovery as recovery
from services.authorization import canonical_json
from services.fulfillment import service
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.quote_availability import Unavailable


@pytest.fixture
def booking(monkeypatch):
    for name in ("work_repository", "fulfillment_repository", "approval_repository", "execution_repository"):
        monkeypatch.setattr(service, name, Mock())
    monkeypatch.setattr(service.repository_db, "tenant_transaction", lambda conn, tenant: nullcontext())
    from tests.full_v1.booking.test_quote_revision import authorization_storage
    authorization_storage(monkeypatch, service.execution_repository)
    service.work_repository.create_work.return_value = {"revision": 1}
    tenant = str(uuid4())
    calls = recovery.ProviderCallRecorder()
    connector = recovery._make_recording_booking_mock(calls, tenant)
    catalog = recovery._booking_catalog(tenant, connector)
    fulfillment = service.FulfillmentService(connector, catalog=catalog, worker_connection_factory=Mock(return_value=Mock()))
    return tenant, fulfillment, calls


@pytest.mark.parametrize("fault", [None, "approve", "dispatch"])
def test_booking_quote_at_each_boundary(booking, fault):
    tenant, fulfillment, calls = booking
    approvals = service.approval_repository
    tasks = service.execution_repository
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (1,)  # 案件的現行需求版本
    recovery._accept_booking(fulfillment, conn, tenant, str(uuid4()), expected_demand_revision=1)
    decision = approvals.create_decision_request.call_args.kwargs
    payload = decision["display_payload"]
    quote = payload["quote"]
    assert quote == service.fulfillment_repository.create_quote_snapshot.call_args.kwargs["content"]
    assert quote["product_id"] == recovery.PRODUCT_ID
    assert quote["inventory_source"]["external_ref"] == recovery.SESSION_ID
    assert quote["availability"][recovery.SESSION_ID]["capacity"] == 10
    assert quote["total_amount_minor_units"] == "2000" and quote["currency"] == "TWD"
    for purpose in ("price_source", "inventory_source"):
        assert quote[purpose]["account"]["tenant_id"] == tenant
        assert quote[purpose]["observed_at"] == recovery.T0

    service.work_repository.get_work.return_value = {
        "status": "WAITING_DECISION", "revision": 2,
        "principal": payload["subject"], "case_id": payload["case_id"],
    }
    approvals.get_decision_request.return_value = dict(decision, status="PENDING")
    tasks.create_execution_task.side_effect = lambda conn, **row: dict(row, id=row["task_id"], status="NEW")

    def approve():
        return fulfillment.approve_consent(
            conn, tenant_id=tenant, work_id=payload["work_id"], decision_id=decision["decision_id"],
            expected_revision=1, selected_option_id="approve",
            approved_by=payload["subject"],
            verified_actor_ref="rehearsal-customer", scope_manifest=[{"item_id": "booking", "operation": "booking.create"}],
            approved_at=recovery.T_APPROVE, now=recovery.T_APPROVE,
        )

    if fault == "approve":
        del fulfillment.catalog.readings[tenant, recovery.PRODUCT_ID, "PRICE"]
        with pytest.raises(WorkPhaseMismatchError, match="quote unavailable"):
            approve()
        approvals.approve_decision.assert_not_called()
        tasks.create_execution_task.assert_not_called()
        return

    task = approve()["task"]
    task["owner_revision"] = 0
    worker = fulfillment._worker_connection_factory.return_value.execute.return_value
    worker.fetchone.return_value = (1,)
    worker.fetchall.return_value = [(0, quote, request_hash(quote), payload["subject"], payload["case_id"])]
    snapshot = task["request_snapshot"]
    use = tasks.auth_repo.get_authorization_use.return_value
    assert task["authorization_use_id"] == use["id"]
    assert task["request_hash"] == use["request_hash"] == canonical_json.payload_hash(snapshot)
    assert snapshot["quote_hash"] == request_hash(quote)
    assert (snapshot["session_id"], snapshot["party_size"]) == (recovery.SESSION_ID, 2)
    assert task["business_key"] == "booking.create:" + payload["quote_id"]
    approvals.get_approval_record.return_value = approvals.approve_decision.call_args.kwargs
    approvals.approval_is_effective.return_value = True
    claimed = dict(task, status="EXECUTING", lease_fence_token=1, revision=2)
    tasks.get_execution_task.side_effect = [task, claimed]
    tasks.claim_new_task_for_dispatch.return_value = claimed
    tasks.update_task_status.return_value = dict(claimed, status="UNKNOWN")

    def dispatch():
        return fulfillment.dispatch_booking(
            conn, tenant_id=tenant, task_id=task["id"], holder="booking-worker-pre",
            now=recovery.T_DISPATCH, simulate_timeout=True,
        )

    if fault == "dispatch":
        del fulfillment.catalog.readings[tenant, recovery.PRODUCT_ID, "INVENTORY"]
        with pytest.raises(WorkPhaseMismatchError, match="quote unavailable"):
            dispatch()
        tasks.claim_new_task_for_dispatch.assert_not_called()
        assert not calls.calls
        return

    assert dispatch()["outcome"] == "UNKNOWN"
    assert calls.count(domain="booking", kind="WRITE", business_key=task["business_key"]) == 1


@pytest.mark.parametrize("purpose", ["PRICE", "INVENTORY"])
@pytest.mark.parametrize("fault", ["missing", "foreign"])
def test_invalid_source_prevents_acceptance(booking, purpose, fault):
    tenant, fulfillment, calls = booking
    readings = fulfillment.catalog.readings
    key = tenant, recovery.PRODUCT_ID, purpose
    if fault == "missing":
        del readings[key]
    else:
        readings[key].ref["account"]["tenant_id"] = str(uuid4())
    with pytest.raises(Unavailable):
        recovery._accept_booking(fulfillment, Mock(), tenant, str(uuid4()), expected_demand_revision=1)
    service.work_repository.create_work.assert_not_called()
    service.fulfillment_repository.create_quote_snapshot.assert_not_called()
    assert not calls.calls
