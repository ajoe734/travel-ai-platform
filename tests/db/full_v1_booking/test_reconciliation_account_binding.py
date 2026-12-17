"""重啟後只可向原批准帳號查詢訂位。"""
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import pytest

from connectors.mocks.experience_reservation import ExperienceReservationMock
from db.repository import db
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.service import FulfillmentService
from tests.db.full_v1_booking.test_booking_operation_isolation import state
from tests.db.test_fulfillment_workflow import SESSION_ID, _accept_and_approve, connector, fulfillment

SENT = "2026-12-01T00:10:00+00:00"
LATE = "2026-12-02T00:00:00+00:00"


def restart(connector, url):
    return FulfillmentService(connector, worker_connection_factory=lambda: db.connect(url))


def test_restart(fulfillment, connector, conn, app_database_url, tenant_a, case_factory):
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    task = approved["task"]
    key = task["business_key"]
    args = dict(tenant_id=tenant_a, task_id=task["id"], holder="worker")
    scope = (conn, tenant_a, accepted["work"]["id"], accepted["order"]["id"], task["id"])
    fulfillment.dispatch_booking(conn, **args, now=SENT, simulate_timeout=True)
    before = state(*scope)
    assert before[0][0][0] == "UNKNOWN"

    other = ExperienceReservationMock({SESSION_ID: 10}, account=replace(connector.account, account_id=str(uuid4())))
    foreign = other.create_booking(tenant_a, key, SESSION_ID, 2, SENT)
    with patch.object(other, "lookup_booking", wraps=other.lookup_booking) as lookup:
        try:
            with pytest.raises(WorkPhaseMismatchError):
                restart(other, app_database_url).reconcile_booking(conn, **args, now=LATE)
        finally:
            after = state(*scope)
            with db.tenant_transaction(conn, tenant_a):
                ref, = conn.execute("""
                    SELECT supplier_booking_external_ref FROM order_record WHERE tenant_id=%s AND id=%s
                """, (tenant_a, accepted["order"]["id"])).fetchone()
            print("lookup", lookup.call_args_list, "used B", ref == foreign.external_reference,
                  "status/fence/rows", [(rows[0][:2], len(rows)) for rows, _ in (before, after)])
        lookup.assert_not_called()
        assert after == before
