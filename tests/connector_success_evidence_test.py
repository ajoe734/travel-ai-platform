"""FV1-BOOKING 接回點。模擬供應商回應與儲存，實跑報價、派送及查核。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from connectors.mocks.services import Offer
from connectors.types import Succeeded
from services.fulfillment import service
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.quote_availability import read_offer
from tests.full_v1.booking.quote_revision_cases import EXPIRES_AT, SENT_AT
from tests.full_v1.booking.test_quote_availability import NOW, PRICE, TENANT
from tests.full_v1.booking.test_quote_revision import approve, make_pending_booking
from tests.full_v1.booking.test_shared_resource_dispatch import completion_storage


def test_quote_rejects_scalar_evidence_and_preserves_whole_refs():
    connector = Mock()
    connector.account.tenant_id = TENANT
    connector.account.account_id = PRICE.account_id
    offer = Offer(100000, "TWD", "v1", EXPIRES_AT)

    def read(refs):
        connector.quote.side_effect = lambda *args: Succeeded("rate", offer, refs, NOW, "v1")
        return read_offer(connector, TENANT, PRICE, NOW)

    with pytest.raises(ValueError, match="evidence"):
        read("price:123")
    assert read(("price:123", "terms:456")).data["evidence_refs"] == ["price:123", "terms:456"]


def test_invalid_booking_response_requires_lookup_without_redispatch(monkeypatch):
    svc, conn, connector, execution, task, _ = approve(make_pending_booking(monkeypatch), monkeypatch)
    completion_storage(execution, task)
    running = dict(task, status="EXECUTING", lease_fence_token=1)
    execution.claim_new_task_for_dispatch.return_value = running
    execution.get_execution_task.side_effect = [task, running]
    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)

    # 模擬供應商已建立訂位，只有本次回應的證據格式錯誤。
    create = connector.create_booking

    def malformed_response(*args):
        result = create(*args)
        return replace(result, evidence_refs=result.evidence_refs[0])

    connector.create_booking = Mock(side_effect=malformed_response)
    with pytest.raises(ValueError, match="evidence"):
        svc.dispatch_booking(conn, **args)
    execution.record_attempt.assert_called_once()
    execution.append_observation.assert_not_called()
    service.work_repository.create_completion_evidence.assert_not_called()

    leased = dict(running, lease_fence_token=2)
    execution.get_execution_task.side_effect = [running, running, leased]
    execution.acquire_lease.return_value = leased
    with pytest.raises(WorkPhaseMismatchError, match="EXECUTING"):
        svc.dispatch_booking(conn, **args)
    args["now"] = "2026-12-02T00:00:00Z"
    outcome = svc.reconcile_booking(conn, **args)
    assert outcome["task"]["status"] == "DONE"
    connector.create_booking.assert_called_once()
    connector.lookup_booking.assert_called_once_with(TENANT, task["business_key"])
    observation = execution.append_observation.call_args.kwargs
    assert observation["evidence_ref"] == "experience-mock:booking:" + observation["external_ref"]
