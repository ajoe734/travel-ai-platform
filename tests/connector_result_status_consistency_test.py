"""FV1-BOOKING 共用結果契約。渠道查核僅模擬供應商與儲存邊界。"""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from connectors.types import Failed, Pending, SideEffectDisposition, Succeeded, Unknown
from services.publication.service import PublicationService
from tests.full_v1.publication import test_channel_resume as publication

NOW = publication.NOW
RESULTS = {
    "SUCCEEDED": Succeeded("ref", {}, ("receipt",), NOW),
    "PENDING": Pending("ref", "token", "review", (), NOW),
    "UNKNOWN": Unknown("token", "timeout", "dispatch", NOW),
    "FAILED": Failed("declined", "拒絕", False, SideEffectDisposition.NOT_APPLIED, (), NOW),
}


@pytest.mark.parametrize("expected", RESULTS)
@pytest.mark.parametrize("status", [*RESULTS, "", " \t", None, 1, b"FAILED"])
def test_result_status_matches_type(expected, status):
    result = RESULTS[expected]
    assert result.status == expected
    if status == expected:
        assert replace(result, status=status) == result
    else:
        with pytest.raises(ValueError, match="status"):
            replace(result, status=status)


def test_reversed_failure_still_requires_compensation():
    with pytest.raises(ValueError, match="compensation_ref"):
        replace(RESULTS["FAILED"], side_effect_disposition=SideEffectDisposition.REVERSED)
    reversed_failure = replace(
        RESULTS["FAILED"], side_effect_disposition=SideEffectDisposition.REVERSED,
        compensation_ref="reversal",
    )
    assert reversed_failure.status == "FAILED"


def test_conflicting_readback_cannot_record_success_or_resubmit(monkeypatch):
    repo = publication.make_repo(monkeypatch)
    svc = PublicationService()
    ota = publication.connector_for()
    key = "publication:tour-v2:ota-1:account-ota-1:MOCK"
    row = dict(id="pub", channel="ota-1", connector_account_id="account-ota-1",
               environment="MOCK", business_key=key, desired_version=2,
               status="DISPATCHING", revision=2)
    submitted = ota.submit_publication(publication.TENANT, key, "ota-1", "2", NOW)
    pending = publication.record(repo, svc, row, submitted)
    assert pending["status"] == "PENDING"
    repo.observe_publication.reset_mock()

    def malformed_response(*args):
        result = ota.reconcile(*args)
        assert isinstance(result, Pending)
        return replace(result, status="SUCCEEDED")

    faulty = Mock(wraps=ota)
    faulty.reconcile.side_effect = malformed_response
    with pytest.raises(ValueError, match="status"):
        publication.readback(repo, svc, pending, faulty)
    repo.observe_publication.assert_not_called()
    faulty.submit_publication.assert_not_called()
    ota.reconcile.assert_called_once_with(publication.TENANT, key, submitted.reconciliation_token, NOW)

    claimed = repo.claim_publication_reconciliation.return_value
    ota.reconcile.reset_mock()
    ota.advance_review(publication.TENANT, key, "LIVE_VERIFIED")
    saved = publication.readback(repo, svc, claimed, ota)
    assert saved["status"] == "LIVE"
    assert saved["external_reference"] == submitted.external_reference
    ota.submit_publication.assert_called_once()
