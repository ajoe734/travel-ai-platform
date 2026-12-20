"""FV1-PUBLISH-DEV-4 接回點。模擬渠道與儲存，實跑發布查核及結果記錄。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from connectors.types import Pending, Unknown
from services.publication.service import PublicationService
from tests.full_v1.publication import test_channel_resume as publication

TOKEN = "  查核:Ab/01　"
REFERENCE = "  渠道:Ab/01　"


@pytest.mark.parametrize("reference", [42, False, b"ref", ["ref"], "", " \t\n　"])
@pytest.mark.parametrize("kind", [Pending, Unknown])
def test_invalid_reference_with_valid_token(kind, reference):
    with pytest.raises(ValueError, match="external_reference"):
        if kind is Pending:
            Pending(reference, TOKEN, "REVIEW", ("accepted",), publication.NOW)
        else:
            Unknown(TOKEN, "RESPONSE_LOST", "dispatch", publication.NOW, reference)


def test_only_unknown_can_lack_a_reference():
    with pytest.raises(TypeError, match="external_reference"):
        Pending(reconciliation_token=TOKEN, pending_reason="REVIEW",
                evidence_refs=("accepted",), observed_at=publication.NOW)
    with pytest.raises(ValueError, match="external_reference"):
        Pending(None, TOKEN, "REVIEW", ("accepted",), publication.NOW)
    unknown = Unknown(TOKEN, "RESPONSE_LOST", "dispatch", publication.NOW, None)
    assert unknown.external_reference is None
    assert unknown.reconciliation_token == TOKEN


def test_opaque_identifiers_are_preserved():
    pending = Pending(REFERENCE, TOKEN, "REVIEW", ("accepted",), publication.NOW)
    unknown = Unknown(TOKEN, "RESPONSE_LOST", "dispatch", publication.NOW, REFERENCE)
    assert pending.external_reference == unknown.external_reference == REFERENCE
    assert pending.reconciliation_token == unknown.reconciliation_token == TOKEN
    assert (pending.status, unknown.status) == ("PENDING", "UNKNOWN")


@pytest.mark.parametrize("status", ["PENDING", "UNKNOWN"])
def test_invalid_readback_keeps_original_reference_for_reconciliation(monkeypatch, status):
    repo = publication.make_repo(monkeypatch)
    svc = PublicationService()
    ota = publication.connector_for()
    tenant, now = publication.TENANT, publication.NOW
    key = "publication:tour-v2:ota-1:account-ota-1:MOCK"
    row = dict(id="pub", channel="ota-1", connector_account_id="account-ota-1",
               environment="MOCK", business_key=key, desired_version=2,
               status="DISPATCHING", revision=2)
    submitted = ota.submit_publication(tenant, key, "ota-1", "2", now)
    original = publication.record(repo, svc, row, submitted)
    assert original["status"] == "PENDING"
    repo.observe_publication.reset_mock()

    # 兩種查核都從已有渠道參考的操作開始。另一個讀取端模擬暫時查無資料。
    reader = ota if status == "PENDING" else publication.connector_for()

    def malformed_response(*args):
        result = reader.reconcile(*args)
        assert result.status == status
        return replace(result, external_reference="  ")

    faulty = Mock(wraps=reader)
    faulty.reconcile.side_effect = malformed_response
    with pytest.raises(ValueError, match="external_reference"):
        publication.readback(repo, svc, original, faulty)
    repo.observe_publication.assert_not_called()
    reader.reconcile.assert_called_once_with(tenant, key, submitted.reconciliation_token, now)
    claimed = repo.claim_publication_reconciliation.return_value
    assert claimed["external_reference"] == submitted.external_reference
    assert claimed["reconciliation_token"] == submitted.reconciliation_token
    assert claimed["business_key"] == key

    ota.reconcile.reset_mock()
    ota.advance_review(tenant, key, "LIVE_VERIFIED")
    saved = publication.readback(repo, svc, claimed, ota)
    assert saved["status"] == "LIVE"
    assert saved["external_reference"] == submitted.external_reference
    ota.reconcile.assert_called_once_with(tenant, key, submitted.reconciliation_token, now)
    ota.submit_publication.assert_called_once()
    faulty.submit_publication.assert_not_called()
