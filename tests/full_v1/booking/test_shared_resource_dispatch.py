"""正式報價、批准及派送入口。替換儲存 I/O，使用既有體驗模擬器。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.types import Succeeded
from services.fulfillment import service
from services.fulfillment.errors import WorkPhaseMismatchError
from tests.full_v1.booking import test_quote_revision as fixtures
from tests.full_v1.booking.quote_revision_cases import ORIGINAL, SENT_AT
from tests.full_v1.booking.test_quote_availability import TENANT, account, catalog_for


@pytest.fixture
def source():
    return ExperienceReservationMock({"morning": 1, "evening": 1, "gear": 1}, account=account(TENANT))


def pending(monkeypatch, source, session):
    monkeypatch.setattr(fixtures, "ORIGINAL", replace(ORIGINAL, session_id=session, party_size=1))
    monkeypatch.setattr(fixtures, "ExperienceReservationMock", lambda *args, **kwargs: source)
    monkeypatch.setattr(fixtures, "catalog_for", lambda tenant, provider, key: catalog_for(
        tenant, provider, key, terms={"shared": ["gear"]},
    ))
    return fixtures.make_pending_booking(monkeypatch)


def test_single_session_writer_cannot_reserve_shared_capacity(source):
    for session in ("morning", "evening"):
        result = source.create_booking(TENANT, "booking.create:" + session, session, 1, SENT_AT)
        assert isinstance(result, Succeeded)
        assert source.query_availability(session)["booked"] == 1
    assert source.query_availability("gear")["booked"] == 0


def test_both_quotes_stay_pending(monkeypatch, source):
    for session in ("morning", "evening"):
        booking = pending(monkeypatch, source, session)
        _, _, connector, execution, decision = booking
        assert decision["display_payload"]["quote"]["terms"]["shared"] == ["gear"]
        with pytest.raises(WorkPhaseMismatchError, match="atomic shared resource"):
            fixtures.approve(booking, monkeypatch)
        assert service.approval_repository.get_decision_request.return_value["status"] == "PENDING"
        service.approval_repository.approve_decision.assert_not_called()
        execution.create_execution_task.assert_not_called()
        connector.create_booking.assert_not_called()


def legacy_booking(monkeypatch, source, session):
    booking = pending(monkeypatch, source, session)
    # 僅在準備舊批准時還原基線允許的行為，進入 worker 前恢復現行判定。
    with monkeypatch.context() as old:
        old.setattr(service, "_require_single_session_write", lambda quote: None, raising=False)
        return fixtures.approve(booking, monkeypatch)


def test_previously_approved_quotes_cannot_dispatch(monkeypatch, source):
    outcomes = []
    for session in ("morning", "evening"):
        svc, conn, connector, execution, task, _ = legacy_booking(monkeypatch, source, session)
        execution.claim_new_task_for_dispatch.return_value = dict(task, status="EXECUTING", lease_fence_token=1)
        try:
            svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker",
                                 now=SENT_AT, simulate_crash_after_external=True)
        except WorkPhaseMismatchError as exc:
            assert "atomic shared resource" in str(exc)
            execution.claim_new_task_for_dispatch.assert_not_called()
            execution.record_attempt.assert_not_called()
        except RuntimeError as exc:
            assert "simulated process crash after connector success" in str(exc)
        else:
            pytest.fail("首次派送必須明確拒絕共同資源")
        outcomes.append(connector.create_booking.call_count)
    booked = [source.query_availability(key)["booked"] for key in ("morning", "evening", "gear")]
    assert (outcomes, booked) == ([0, 0], [0, 0, 0])


def completion_storage(execution, task):
    work = service.work_repository
    work.get_work.return_value.update(
        completion_conditions=[{"condition_id": "booking_confirmed"}], completion_contract_version="v1",
    )
    work.create_completion_evidence.return_value = {"id": "confirmation"}
    work.update_work_status.side_effect = lambda conn, **kw: dict(
        work.get_work.return_value, status=kw["new_status"], revision=kw["expected_revision"] + 1,
    )
    execution.update_task_status.side_effect = lambda conn, **kw: dict(task, status=kw["new_status"])


def test_single_session_completes_once(monkeypatch):
    svc, conn, connector, execution, task, _ = fixtures.approve(
        fixtures.make_pending_booking(monkeypatch), monkeypatch,
    )
    completion_storage(execution, task)
    running = dict(task, status="EXECUTING", lease_fence_token=1)
    execution.claim_new_task_for_dispatch.return_value = running
    execution.get_execution_task.side_effect = [task, running]
    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)
    result = svc.dispatch_booking(conn, **args)
    assert result["outcome"] == "SUCCEEDED"
    assert result["work"]["status"] == "COMPLETED"
    assert result["task"]["status"] == "DONE"
    execution.get_execution_task.side_effect = None
    execution.get_execution_task.return_value = result["task"]
    with pytest.raises(WorkPhaseMismatchError, match="DONE"):
        svc.dispatch_booking(conn, **args)
    connector.create_booking.assert_called_once_with(
        TENANT, task["business_key"], ORIGINAL.session_id, ORIGINAL.party_size, SENT_AT,
    )
    service.work_repository.create_completion_evidence.assert_called_once()


@pytest.mark.parametrize("route", ["lookup", "webhook"])
def test_historical_unknown_requires_original_account(monkeypatch, source, route):
    _, conn, connector, execution, task, _ = legacy_booking(monkeypatch, source, "morning")
    sent = source.create_booking(TENANT, task["business_key"], "morning", 1, SENT_AT)
    unknown = dict(task, status="UNKNOWN", revision=3, lease_fence_token=1)
    leased = dict(unknown, lease_fence_token=2)
    execution.get_execution_task.return_value = unknown
    execution.acquire_lease.return_value = leased
    completion_storage(execution, unknown)
    inbox = service.outbox_inbox_repository
    receive = Mock(return_value=inbox.InboxOutcome(inbox.InboxOutcome.CREATED, None))
    monkeypatch.setattr(inbox, "record_inbound_event", receive)
    monkeypatch.setattr(inbox, "mark_inbox_processed", Mock())
    worker = service.FulfillmentService(connector, worker_connection_factory=lambda: conn)
    args = dict(tenant_id=TENANT, task_id=task["id"], now="2026-12-02T00:00:00Z")

    def recover():
        if route == "lookup":
            return worker.reconcile_booking(conn, **args, holder="worker")
        return worker.process_booking_webhook(
            conn, **args, event_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaae", producer="supplier",
            source_event_id="event-1", outcome="CONFIRMED", external_ref=sent.external_reference,
        )

    connector.account = replace(source.account, account_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaf")
    with pytest.raises(WorkPhaseMismatchError, match="account mismatch"):
        recover()
    connector.lookup_booking.assert_not_called()
    receive.assert_not_called()
    execution.acquire_lease.assert_not_called()
    connector.account = source.account
    execution.get_execution_task.side_effect = [unknown, leased]
    result = recover()
    assert result["outcome"] == "SUCCEEDED"
    assert result["task"]["status"] == "DONE"
    assert service.work_repository.create_completion_evidence.call_args.kwargs["external_ref"] == sent.external_reference
    if route == "lookup":
        connector.lookup_booking.assert_called_once_with(TENANT, task["business_key"])
    else:
        assert result["applied"]
        assert receive.call_args.kwargs["connector_account_id"] == source.account.account_id
    connector.create_booking.assert_not_called()
