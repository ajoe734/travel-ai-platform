"""FV1-CAPABILITY-PROVIDERS-DEV: 離線逐帳號能力收據。"""
from dataclasses import replace
from datetime import datetime

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.providers.capability_receipt import issue_capability_receipt, replay_capability_receipt
from connectors.types import (
    AuthorizationState, MerchantConsentState, OperationalAvailability, SupportLevel,
)
from services.onboarding.progress import Progress, ReadState, Scope, Source
from services.onboarding.readiness import evaluate


AT = "2026-01-01T00:00:00Z"
NOW = datetime.fromisoformat(AT)
ACCOUNT = MockAccount("tenant-a", "shared-pms", AT)


def plan(store="store-a"):
    scope = Scope("tenant-a", store)
    source = Source(scope, "shared-pms", "v1", AT, "OTA", ReadState.READ,
                    operations=("booking",))
    return Progress(scope, ("lodging",), ("booking",), "OTA").add_source(source)


def receipt(progress, connector=None):
    return issue_capability_receipt(progress, "booking", "booking.create",
                                    connector or PmsNightlyMock({}, account=ACCOUNT), NOW)


def test_receipt_is_deidentified_and_offline_replayable():
    progress = plan()
    result = receipt(progress)

    assert result["mode"] == "SIMULATION"
    assert result["contract_version"] == "v1"
    assert result["evidence"]["source"]
    assert result["gaps"] == []
    assert result["capability"] == {
        "capability_key": "booking.create", "support": "SUPPORTED",
        "authorization_state": "ACTIVE", "merchant_consent": "GRANTED",
        "operational_availability": "AVAILABLE",
    }
    assert "tenant-a" not in repr(result) and "store-a" not in repr(result) and "shared-pms" not in repr(result)
    assert replay_capability_receipt(result, progress, "booking", "booking.create",
                                     PmsNightlyMock({}, account=ACCOUNT), NOW) == result


def test_same_account_cannot_replay_at_another_store():
    result = receipt(plan("store-a"))
    with pytest.raises(PermissionError, match="scope binding"):
        replay_capability_receipt(result, plan("store-b"), "booking", "booking.create",
                                    PmsNightlyMock({}, account=ACCOUNT), NOW)


@pytest.mark.parametrize("change, expected_gap, next_step", [
    (dict(support=SupportLevel.UNVERIFIED), "UNVERIFIED", "USE_DESIGNATED_SOURCE"),
    (dict(authorization=AuthorizationState.REVOKED), "AUTHORIZATION_REVOKED", "AUTHORIZE"),
    (dict(consent=MerchantConsentState.WITHDRAWN), "CONSENT_WITHDRAWN", "AUTHORIZE"),
    (dict(health=OperationalAvailability.DEGRADED), "DEGRADED", "USE_DESIGNATED_SOURCE"),
])
def test_each_capability_gate_rejects_without_an_external_call(change, expected_gap, next_step):
    connector = PmsNightlyMock({}, account=ACCOUNT)
    connector.configure("booking.create", **change)
    result = receipt(plan(), connector)
    assert expected_gap in result["gaps"]
    assert result["next_step"] == next_step
    # AccountMock records every simulated write in this ledger.  Inspection
    # must not reach it, even for a rejected capability.
    assert connector._store._records == {}


def test_operation_or_evidence_change_invalidates_replay_without_external_call():
    progress = plan()
    result = receipt(progress)
    connector = PmsNightlyMock({}, account=ACCOUNT)
    connector.configure("booking.create", consent=MerchantConsentState.WITHDRAWN)
    with pytest.raises(ValueError, match="no longer current"):
        replay_capability_receipt(result, progress, "booking", "booking.create", connector, NOW)
    assert connector._store._records == {}
    altered = replace(ACCOUNT, checked_at="2026-01-01T00:00:01Z")
    with pytest.raises(ValueError, match="no longer current"):
        replay_capability_receipt(result, progress, "booking", "booking.create",
                                    PmsNightlyMock({}, account=altered), NOW)


def test_environment_and_operation_cannot_reuse_a_receipt():
    result = receipt(plan())
    with pytest.raises(PermissionError, match="scope binding"):
        replay_capability_receipt(result, plan(), "booking", "booking.create",
                                    PmsNightlyMock({}, account=replace(ACCOUNT, environment="test")), NOW)
    with pytest.raises(PermissionError, match="scope binding"):
        replay_capability_receipt(result, plan(), "booking", "booking.lookup",
                                    PmsNightlyMock({}, account=ACCOUNT), NOW)


def test_simulation_result_cannot_enable_production():
    item = {"gaps": [], "mode": "SIMULATION", "environment": "production"}
    assert evaluate(item, {"version": 1}, {"item": item, "policy": {"version": 1}}) == {
        **item, "policy": {"version": 1}, "gaps": ["SIMULATION_ONLY"], "state": "BLOCKED",
    }
