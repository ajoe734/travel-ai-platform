"""FV1-PUBLISH 與復原流程接回點。模擬儲存與渠道，實跑發布查核與結果記錄。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from connectors.types import Pending, Unknown
from services.publication.service import PublicationService
from tests.full_v1.publication import test_channel_resume as publication


@pytest.mark.parametrize("token", [None, 42, False, b"id", ["id"], "", " \t\n　"])
@pytest.mark.parametrize("kind", [Pending, Unknown])
def test_invalid_reconciliation_token(kind, token):
    with pytest.raises(ValueError, match="reconciliation_token"):
        if kind is Pending:
            Pending("ref", token, "WAITING_CHANNEL_REVIEW", ("accepted",), publication.NOW)
        else:
            Unknown(token, "RESPONSE_LOST", "dispatch", publication.NOW)


def test_opaque_token_is_preserved_for_both_outcomes():
    token = "  查核:Ab/01　"
    pending = Pending("ref", token, "WAITING_CHANNEL_REVIEW", ("accepted",), publication.NOW)
    unknown = Unknown(token, "RESPONSE_LOST", "dispatch", publication.NOW)
    assert pending.reconciliation_token == unknown.reconciliation_token == token
    assert pending.status == "PENDING"
    assert unknown.status == "UNKNOWN"
    assert unknown.external_reference is None


@pytest.mark.parametrize("status", ["PENDING", "UNKNOWN"])
def test_invalid_readback_preserves_original_operation(monkeypatch, status):
    repo = publication.make_repo(monkeypatch)
    svc = PublicationService()
    ota = publication.connector_for()
    tenant, now = publication.TENANT, publication.NOW
    key = "publication:tour-v2:ota-1:account-ota-1:MOCK"
    row = dict(id="pub", channel="ota-1", connector_account_id="account-ota-1",
               environment="MOCK", business_key=key, desired_version=2,
               status="DISPATCHING", revision=2)
    submitted = ota.submit_publication(
        tenant, key, "ota-1", "2", now, simulate_response_lost=status == "UNKNOWN",
    )
    original = publication.record(repo, svc, row, submitted)
    assert original["status"] == status
    assert original["reconciliation_token"] == submitted.reconciliation_token
    repo.observe_publication.reset_mock()

    # 模擬查詢端暫時看不到已送出的操作，讓 OTA mock 回傳真正的 UNKNOWN。
    reader = publication.connector_for() if status == "UNKNOWN" else ota
    reconcile = reader.reconcile

    def malformed_response(*args):
        result = reconcile(*args)
        assert result.status == status
        assert result.reconciliation_token == submitted.reconciliation_token
        return replace(result, reconciliation_token="  ")

    faulty = Mock(wraps=reader)
    faulty.reconcile.side_effect = malformed_response
    with pytest.raises(ValueError, match="reconciliation_token"):
        publication.readback(repo, svc, original, faulty)
    repo.observe_publication.assert_not_called()
    reconcile.assert_called_once_with(tenant, key, submitted.reconciliation_token, now)

    # 領取查核已推進 revision，下一次從該版本繼續。
    claimed = repo.claim_publication_reconciliation.return_value
    assert claimed["reconciliation_token"] == submitted.reconciliation_token
    assert claimed["business_key"] == key
    ota.reconcile.reset_mock()
    ota.advance_review(tenant, key, "LIVE_VERIFIED")
    saved = publication.readback(repo, svc, claimed, ota)
    assert saved["status"] == "LIVE"
    ota.reconcile.assert_called_once_with(tenant, key, submitted.reconciliation_token, now)
    ota.submit_publication.assert_called_once()
