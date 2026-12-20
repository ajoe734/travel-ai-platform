"""FV1-BOOKING／FV1-INTEGRATE 接回點。模擬儲存與供應商，實跑派送及查核。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from connectors.types import Succeeded
from services.fulfillment import service
from services.fulfillment.errors import WorkPhaseMismatchError
from services.publication.service import PublicationError, PublicationService
from tests.full_v1.booking.quote_revision_cases import SENT_AT
from tests.full_v1.booking.test_quote_availability import TENANT
from tests.full_v1.booking.test_quote_revision import approve, make_pending_booking
from tests.full_v1.booking.test_shared_resource_dispatch import completion_storage
from tests.full_v1.publication import test_channel_resume as publication


@pytest.mark.parametrize("reference", [None, 42, False, b"ref", ["ref"], "", " \t\n　"])
def test_success_rejects_invalid_reference_with_valid_evidence(reference):
    with pytest.raises(ValueError, match="external_reference"):
        Succeeded(reference, {}, ("proof:1",), SENT_AT)


def test_success_preserves_reference_verbatim():
    reference = "  供應商:Ab/01　"
    assert Succeeded(reference, {}, ("proof:1",), SENT_AT).external_reference == reference

def test_invalid_booking_reference_requires_lookup_without_redispatch(monkeypatch):
    svc, conn, connector, execution, task, _ = approve(make_pending_booking(monkeypatch), monkeypatch)
    completion_storage(execution, task)
    running = dict(task, status="EXECUTING", lease_fence_token=1)
    execution.claim_new_task_for_dispatch.return_value = running
    execution.get_execution_task.side_effect = [task, running]
    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)

    # 模擬供應商已建立訂位，只有本次回應的外部參考空白。
    create = connector.create_booking

    def malformed_response(*args):
        result = create(*args)
        return replace(result, external_reference="  ")

    connector.create_booking = Mock(side_effect=malformed_response)
    with pytest.raises(ValueError, match="external_reference"):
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


def test_invalid_publication_reference_keeps_unknown_until_valid_readback(monkeypatch):
    repo = publication.make_repo(monkeypatch)
    svc = PublicationService()
    ota = publication.connector_for()
    tenant, now = publication.TENANT, publication.NOW
    key = "publication:tour-v2:ota-1:account-ota-1:MOCK"
    row = dict(id="pub", channel="ota-1", connector_account_id="account-ota-1",
               environment="MOCK", business_key=key, desired_version=2,
               status="DISPATCHING", revision=2)
    lost = ota.submit_publication(tenant, key, "ota-1", "2", now, simulate_response_lost=True)
    unknown = publication.record(repo, svc, row, lost)
    assert unknown["status"] == "UNKNOWN"
    ota.advance_review(tenant, key, "LIVE_VERIFIED")
    repo.observe_publication.reset_mock()

    # 查核已遞增版本，錯誤回應不能消耗原查核責任。
    claimed = dict(unknown, revision=unknown["revision"] + 1)
    repo.get_publication.return_value = unknown
    repo.claim_publication_reconciliation.return_value = claimed
    intent = svc.claim_reconciliation(
        None, tenant_id=tenant, publication_id=row["id"], expected_revision=unknown["revision"],
    )
    reconcile = ota.reconcile
    ota.reconcile = Mock(side_effect=lambda *args: replace(reconcile(*args), external_reference=" "))
    with pytest.raises(ValueError, match="external_reference"):
        result = svc.reconcile_publication(
            tenant_id=tenant, intent=intent, reconciliation_token=lost.reconciliation_token,
            connector=ota, now=now,
        )
        publication.record(repo, svc, claimed, result)
    repo.observe_publication.assert_not_called()
    repo.get_publication_service_version.return_value = claimed
    with pytest.raises(PublicationError, match="PUBLICATION_VERSION_CONFLICT"):
        svc.claim_dispatch(None, tenant_id=tenant, intent=intent, connector=ota, now=now)
    repo.claim_publication_dispatch.assert_not_called()

    ota.reconcile.assert_called_once_with(tenant, key, lost.reconciliation_token, now)
    ota.reconcile = reconcile
    reconcile.reset_mock()
    saved = publication.readback(repo, svc, claimed, ota)
    assert saved["status"] == "LIVE"
    assert saved["external_reference"].strip()
    ota.submit_publication.assert_called_once()
