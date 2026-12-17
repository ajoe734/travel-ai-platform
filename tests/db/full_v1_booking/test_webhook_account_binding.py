"""訂位回調只採信接收連接器的帳號。"""
from dataclasses import replace
from uuid import uuid4

import pytest

from connectors.mocks.experience_reservation import ExperienceReservationMock
from db.repository import db
from services.fulfillment.errors import WorkPhaseMismatchError
from tests.db.full_v1_booking.test_booking_operation_isolation import state
from tests.db.full_v1_booking.test_reconciliation_account_binding import prepare, restart
from tests.db.test_fulfillment_workflow import connector, fulfillment


def deliver(service, conn, tenant, task, source, outcome="CONFIRMED", ref="A"):
    with db.tenant_transaction(conn, tenant):
        return service.process_booking_webhook(
            conn, tenant_id=tenant, task_id=task, event_id=str(uuid4()), source_event_id=source,
            producer="experience-mock", outcome=outcome, external_ref=ref, now="2026-12-01T00:11:00+00:00",
        )


@pytest.mark.parametrize("outcome", ["CONFIRMED", "REJECTED"])
def test_wrong_account(fulfillment, connector, conn, tenant_a, case_factory, app_database_url, outcome):
    task, _, scope = prepare(fulfillment, conn, tenant_a, case_factory)
    other = ExperienceReservationMock({}, account=replace(connector.account, account_id=str(uuid4())))
    args = conn, tenant_a, task["id"], str(uuid4())
    before = state(*scope)
    try:
        wrong = deliver(restart(other, app_database_url), *args, outcome, "B")
    except WorkPhaseMismatchError:
        wrong = None
    after = state(*scope)
    valid = deliver(fulfillment, *args)
    print("B", wrong and wrong["applied"], "A", valid["inbox_outcome"], valid["applied"],
          "status/fence", before[0][0][:2], after[0][0][:2])
    assert wrong is None and before == after
    assert valid["applied"] and valid["task"]["status"] == "DONE"
    finished = state(*scope)
    assert deliver(fulfillment, *args) == {"inbox_outcome": "duplicate", "applied": False}
    assert state(*scope) == finished
