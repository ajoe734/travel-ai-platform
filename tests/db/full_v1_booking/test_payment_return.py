"""正式 migration、服務及儲存層，供應與金流僅用合成帳號。"""
from dataclasses import replace
from uuid import uuid4

import pytest

from connectors.mocks.channels import PaymentMock
from db.repository import db, fulfillment_repository, work_repository
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.service import FulfillmentService
from tests.db.test_fulfillment_workflow import SESSION_ID, _accept_and_approve, connector, fulfillment
from tests.full_v1.booking.test_original_system import route
from tests.full_v1.booking.quote_revision_cases import SENT_AT, CHECK_AT


@pytest.mark.parametrize("first", ["booking", "payment", "rejected"])
def test_payment_replay_and_supply(fulfillment, connector, conn, tenant_a, case_factory, app_database_url, first):
    provider = PaymentMock(replace(connector.account, account_id=str(uuid4())))
    fulfillment._payment_provider = provider
    product = fulfillment.catalog.products[tenant_a, SESSION_ID]
    product.terms["payment"] = route(provider.account.account_id)
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    task = approved["task"]
    scope = dict(tenant_id=tenant_a, task_id=task["id"])
    work_scope = dict(tenant_id=tenant_a, work_id=task["work_id"])
    with db.tenant_transaction(conn, tenant_a), pytest.raises(ValueError, match="dispatched"):
        fulfillment.payment_handoff(conn, **scope)
    result = fulfillment.dispatch_booking(conn, **scope, holder="worker", now=SENT_AT,
                                          simulate_timeout=first != "booking")
    assert result["work"]["status"] == ("VERIFYING" if first == "booking" else "WAITING_EXTERNAL")
    if first == "booking":
        with db.tenant_transaction(conn, tenant_a):
            request = fulfillment.payment_handoff(conn, **scope)
            assert request["link_ref"] == product.terms["payment"]["link_ref"]
    # 模擬原金流完成後返回，回應遺失時旅客端不能自報成功。
    worker = FulfillmentService(connector, payment_provider=provider, worker_connection_factory=lambda: db.connect(app_database_url))
    assert worker.process_payment_return(**scope, now=SENT_AT)["payment_status"] == "UNKNOWN"
    with db.tenant_transaction(conn, tenant_a):
        assert work_repository.get_open_escalation_for_task(conn, **scope)
        assert conn.execute("SELECT count(*) FROM payment WHERE tenant_id=%s", (tenant_a,)).fetchone() == (0,)
    order_id = accepted["order"]["id"]
    provider.capture(tenant_a, "payment.capture:" + order_id, order_id, 200000, "TWD", "original", SENT_AT, lost=True)
    order = worker.process_payment_return(**scope, now=CHECK_AT)
    assert order["payment_status"] == "CAPTURED"
    assert worker.process_payment_return(**scope, now=CHECK_AT) == order
    if first != "booking":
        with db.tenant_transaction(conn, tenant_a):
            assert work_repository.get_open_escalation_for_task(conn, **scope)
            assert work_repository.get_work(conn, **work_scope)["status"] == "WAITING_EXTERNAL"
        if first == "rejected":
            with db.tenant_transaction(conn, tenant_a):
                worker.process_booking_webhook(conn, **scope, event_id=str(uuid4()), source_event_id="rejected",
                    producer="original", outcome="REJECTED", external_ref="declined", now=CHECK_AT)
        else:
            worker.reconcile_booking(conn, **scope, holder="check", now=CHECK_AT)
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("SELECT external_transaction_id FROM payment WHERE tenant_id=%s AND order_id=%s",
                            (tenant_a, order_id)).fetchall() == [(order["payment_external_transaction_id"],)]
        assert bool(work_repository.get_open_escalation_for_task(conn, **scope)) == (first == "rejected")
        work = work_repository.get_work(conn, **work_scope)
        assert work["status"] == ("PARTIAL" if first == "rejected" else "COMPLETED")
        assert fulfillment_repository.get_quote_snapshot(conn, tenant_id=tenant_a,
            quote_id=accepted["quote"]["id"]) == accepted["quote"]
        with pytest.raises(WorkPhaseMismatchError):
            worker.payment_handoff(conn, **scope)


def test_repricing_invalidates_unsent_even_after_price_restored(
        fulfillment, connector, conn, tenant_a, case_factory):
    from db.repository import approval_repository
    from tests.full_v1.booking.test_quote_availability import catalog_for

    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    args = dict(tenant_id=tenant_a, task_id=approved["task"]["id"], holder="worker", now=SENT_AT)
    original = fulfillment.catalog
    fulfillment.catalog = catalog_for(tenant_a, connector, SESSION_ID, amount=120000, revision="v2")
    with pytest.raises(WorkPhaseMismatchError, match="quote changed"):
        fulfillment.dispatch_booking(conn, **args)
    fulfillment.catalog = original
    assert fulfillment.dispatch_booking(conn, **args)["outcome"] == "CANCELLED_BEFORE_DISPATCH"
    assert connector.query_availability(SESSION_ID)["booked"] == 0
    with db.tenant_transaction(conn, tenant_a):
        assert not approval_repository.approval_is_effective(
            conn, tenant_id=tenant_a, approval_id=approved["approval_id"], now=CHECK_AT)
        assert fulfillment_repository.get_quote_snapshot(
            conn, tenant_id=tenant_a, quote_id=accepted["quote"]["id"]) == accepted["quote"]
