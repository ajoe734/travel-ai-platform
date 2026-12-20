"""訂位回調只採信接收連接器的帳號。"""
from dataclasses import replace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from services.authorization.canonical_json import payload_hash

from connectors.mocks.experience_reservation import ExperienceReservationMock
from db.repository import db, execution_repository
from services.fulfillment.errors import WorkPhaseMismatchError
from tests.db.full_v1_booking.test_booking_operation_isolation import state
from tests.db.full_v1_booking.test_reconciliation_account_binding import prepare, restart
from tests.db.test_fulfillment_workflow import SESSION_ID, connector, fulfillment
from tests.full_v1.booking import test_quote_availability as quotes
from tests.db.full_v1_booking.test_notification_order_uuid_replay import counts


def deliver(service, conn, tenant, task, source, outcome="CONFIRMED", ref="A", now="2026-12-01T00:11:00+00:00"):
    with db.tenant_transaction(conn, tenant):
        return service.process_booking_webhook(
            conn, tenant_id=tenant, task_id=task, event_id=str(uuid4()), source_event_id=source,
            producer="experience-mock", outcome=outcome, external_ref=ref, now=now,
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

def test_independent_inbox(fulfillment, connector, conn, tenant_a, case_factory, app_database_url):
    source = str(uuid4())
    other = ExperienceReservationMock({SESSION_ID: 10}, account=replace(connector.account, account_id=str(uuid4())))
    service_b = restart(other, app_database_url)
    stock_b = replace(quotes.STOCK, account_id=other.account.account_id)
    with patch.object(quotes, "STOCK", stock_b):
        service_b.catalog = quotes.catalog_for(tenant_a, other, SESSION_ID)

    for service, ref, result in ((fulfillment, "A", "CONFIRMED"), (service_b, "B", "REJECTED")):
        task, _, scope = prepare(service, conn, tenant_a, case_factory, "WAITING")
        args = service, conn, tenant_a, task["id"], source, result
        first = deliver(*args, ref)
        assert first["inbox_outcome"] == "created" and first["applied"]
        assert first["task"]["status"] == ("DONE" if result == "CONFIRMED" else "FAILED")
        finished = state(*scope)
        assert deliver(*args, ref) == {"inbox_outcome": "duplicate", "applied": False}
        if service is service_b:
            assert deliver(*args, "changed") == {"inbox_outcome": "conflict", "applied": False}
        assert state(*scope) == finished

    with db.tenant_transaction(conn, tenant_a):
        assert set(conn.execute("""
            SELECT connector_account_id::text, processing_status FROM inbox_event
            WHERE tenant_id = %s AND source_event_id = %s
        """, (tenant_a, source)).fetchall()) == {
            (connector.account.account_id, "PROCESSED"), (other.account.account_id, "QUARANTINED"),
        }


@pytest.mark.parametrize("during_claim", [False, True])
def test_snapshot_substitution(fulfillment, connector, conn, tenant_a, case_factory, app_database_url, during_claim):
    task, _, scope = prepare(fulfillment, conn, tenant_a, case_factory)
    snapshot = task["request_snapshot"]
    other = replace(connector.account, account_id=str(uuid4()))
    snapshot["quote"]["inventory_source"]["account"]["id"] = other.account_id
    snapshot["manifest_items"][0]["account"] = other.account_id

    def substitute(worker):
        worker.execute("""
            UPDATE execution_task SET request_snapshot=%s, request_hash=%s WHERE tenant_id=%s AND id=%s
        """, (Jsonb(snapshot), payload_hash(snapshot), tenant_a, task["id"]))

    acquire = execution_repository.acquire_lease

    def claim(worker, **kwargs):
        substitute(worker)
        return acquire(worker, **kwargs)

    if not during_claim:
        with db.tenant_transaction(conn, tenant_a):
            substitute(conn)
        fulfillment = restart(ExperienceReservationMock({}, account=other), app_database_url)
    before = state(*scope)
    with patch.object(execution_repository, "acquire_lease", side_effect=claim) as lease:
        with pytest.raises(WorkPhaseMismatchError):
            deliver(fulfillment, conn, tenant_a, task["id"], str(uuid4()))
        assert lease.call_count == int(during_claim)
    assert state(*scope) == before


def test_received_replay(fulfillment, connector, conn, tenant_a, case_factory, app_database_url):
    task, _, scope = prepare(fulfillment, conn, tenant_a, case_factory)
    _, _, work, order, task_id = scope
    source = str(uuid4())
    args = conn, tenant_a, task_id, source
    with db.tenant_transaction(conn, tenant_a):
        execution_repository.acquire_lease(
            conn, tenant_id=tenant_a, task_id=task_id, holder="other", now="2026-12-01T00:10:01+00:00",
            lease_until="2026-12-01T00:11:30+00:00", allowed_statuses=("UNKNOWN",),
        )
        assert counts(conn, tenant_a) == (0, 0)
    before = state(*scope)
    assert not deliver(fulfillment, *args)["applied"]
    other = ExperienceReservationMock({}, account=replace(connector.account, account_id=str(uuid4())))
    for wrong in (other, ExperienceReservationMock({})):
        with pytest.raises(WorkPhaseMismatchError):
            deliver(restart(wrong, app_database_url), *args, ref="B")
    assert before == state(*scope)
    with db.tenant_transaction(conn, tenant_a):
        [(event,)] = conn.execute("""
            SELECT id::text FROM inbox_event WHERE tenant_id=%s AND source_event_id=%s AND processing_status='RECEIVED'
        """, (tenant_a, source)).fetchall()
    later = "2026-12-01T00:12:00+00:00"
    replay = deliver(fulfillment, *args, now=later)
    assert replay["inbox_outcome"] == "duplicate" and replay["applied"]
    notify = Mock(return_value=True)
    for _ in range(2):
        with db.tenant_transaction(conn, tenant_a):
            fulfillment.send_notification(conn, tenant_id=tenant_a, work_id=work, order_id=order,
                                          channel="SMS", now=later, notifier=notify)
            assert counts(conn, tenant_a) == (1, 1)
            assert conn.execute("""
                SELECT attempt_kind, request_ref FROM execution_attempt WHERE tenant_id=%s AND task_id=%s
                ORDER BY attempt_no
            """, (tenant_a, task_id)).fetchall()[1:] == [("VERIFY", event)]
            assert conn.execute("""
                SELECT external_ref, payload_ref FROM completion_evidence WHERE tenant_id=%s AND task_id=%s
            """, (tenant_a, task_id)).fetchall() == [("A", "webhook:" + event)]
        finished = state(*scope)
        assert deliver(fulfillment, *args, now=later) == {"inbox_outcome": "duplicate", "applied": False}
        assert state(*scope) == finished
    notify.assert_called_once()
