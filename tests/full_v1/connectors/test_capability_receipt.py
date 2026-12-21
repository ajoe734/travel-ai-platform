"""FV1-CAPABILITY-PROVIDERS-DEV: 離線逐帳號能力收據。"""
from dataclasses import dataclass, replace
from datetime import datetime

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.providers.capability_receipt import issue_capability_receipt, replay_capability_receipt
from connectors.types import (
    AuthorizationState, MerchantConsentState, OperationalAvailability, SupportLevel,
)
from services.onboarding.progress import Progress, ReadState, Scope, Source
from services.onboarding.readiness import evaluate, inspect_operation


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
                                    connector or StoreBoundPms(progress.scope.merchant_id), NOW)


@dataclass(frozen=True)
class StoreBoundAccount:
    """合成的連接器帳號紀錄；store_id 代表帳號連接流程已核對的店點。"""
    account: MockAccount
    store_id: str | None

    def __getattr__(self, name):
        return getattr(self.account, name)


class StoreBoundPms(PmsNightlyMock):
    def __init__(self, store_id, account=ACCOUNT):
        super().__init__({}, account=account)
        self._bound_account = StoreBoundAccount(account, store_id)

    @property
    def account(self):
        return self._bound_account


def test_receipt_is_deidentified_and_offline_replayable():
    progress = plan()
    result = receipt(progress)

    assert result["mode"] == "SIMULATION"
    assert result["contract_version"] == "v1"
    assert result["binding"]["source_version"] == "v1"
    assert result["evidence"]["source"]
    assert result["gaps"] == []
    assert result["capability"] == {
        "capability_key": "booking.create", "support": "SUPPORTED",
        "authorization_state": "ACTIVE", "merchant_consent": "GRANTED",
        "operational_availability": "AVAILABLE",
    }
    assert "tenant-a" not in repr(result) and "store-a" not in repr(result) and "shared-pms" not in repr(result)
    assert replay_capability_receipt(result, progress, "booking", "booking.create",
                                     StoreBoundPms("store-a"), NOW) == result


def test_same_account_cannot_replay_at_another_store():
    result = receipt(plan("store-a"))
    with pytest.raises(PermissionError, match="scope binding"):
        replay_capability_receipt(result, plan("store-b"), "booking", "booking.create",
                                    StoreBoundPms("store-a"), NOW)


@pytest.mark.parametrize("store_binding", [None, "", "  ", 42])
def test_explicit_invalid_store_binding_rejects_old_receipt_without_external_call(store_binding):
    """F1/e792f7c regression: supplied-but-invalid is not a legacy account.

    This uses the tenant-as-store spelling deliberately.  A valid independent
    binding can become missing after a reconnect, and must both block a fresh
    decision and invalidate the previously active simulation receipt.
    """
    progress = plan("tenant-a")
    policy = {"version": 1}
    valid_connector = StoreBoundPms("tenant-a")
    valid_item = inspect_operation(progress, "booking", "booking.create", valid_connector, NOW)
    accepted = receipt(progress, valid_connector)
    activation = {"item": valid_item, "policy": policy}
    connector = StoreBoundPms(store_binding)
    item = inspect_operation(progress, "booking", "booking.create", connector, NOW)

    assert valid_item["gaps"] == []
    assert evaluate(valid_item, policy, activation)["state"] == "ACTIVE_SIMULATION"
    assert replay_capability_receipt(accepted, progress, "booking", "booking.create",
                                     valid_connector, NOW) == accepted
    assert item["gaps"] == ["MISSING_STORE_BINDING"]
    assert item["next_step"] == "VERIFY_STORE"
    assert evaluate(item, policy, None)["state"] == "BLOCKED"
    assert evaluate(item, policy, activation)["state"] == "BLOCKED"
    with pytest.raises(ValueError, match="no longer current"):
        replay_capability_receipt(accepted, progress, "booking", "booking.create", connector, NOW)
    assert connector._store._records == {}


def test_explicit_store_binding_overrides_tenant_as_store_compatibility_without_external_call():
    """F1/c7c1fea regression: first inspection must not reuse a bound account.

    The previous candidate checked a store binding only when ``merchant_id``
    differed from ``tenant_id``.  These are three independent first
    inspections, not receipt replays: a connector bound to store-a may serve
    store-a, but must reject store-b and tenant-a even though the latter uses
    the legacy tenant-as-store spelling.
    """
    connector = StoreBoundPms("store-a")
    policy = {"version": 1}
    rows = []
    for store, expected_gaps, expected_state in (
        ("store-a", [], "READY"),
        ("store-b", ["WRONG_STORE_BINDING"], "BLOCKED"),
        ("tenant-a", ["WRONG_STORE_BINDING"], "BLOCKED"),
    ):
        progress = plan(store)
        item = inspect_operation(progress, "booking", "booking.create", connector, NOW)
        decision = evaluate(item, policy, None)
        rows.append((item, decision, receipt(progress, connector)))
        assert item["gaps"] == expected_gaps
        assert item["next_step"] == ("ENABLE" if not expected_gaps else "VERIFY_STORE")
        assert decision["state"] == expected_state

    # All observations can share deidentified sandbox proof, but that proof is
    # never a substitute for the account's independently verified store.
    assert rows[0][2]["evidence"] == rows[1][2]["evidence"] == rows[2][2]["evidence"]
    assert connector._store._records == {}


def test_legacy_tenant_as_store_without_a_store_field_remains_compatible():
    connector = PmsNightlyMock({}, account=ACCOUNT)
    item = inspect_operation(plan("tenant-a"), "booking", "booking.create", connector, NOW)

    assert item["gaps"] == []
    assert evaluate(item, {"version": 1}, None)["state"] == "READY"
    assert connector._store._records == {}


@pytest.mark.parametrize("change, expected_gap, next_step", [
    (dict(support=SupportLevel.UNVERIFIED), "UNVERIFIED", "USE_DESIGNATED_SOURCE"),
    (dict(authorization=AuthorizationState.REVOKED), "AUTHORIZATION_REVOKED", "AUTHORIZE"),
    (dict(consent=MerchantConsentState.WITHDRAWN), "CONSENT_WITHDRAWN", "AUTHORIZE"),
    (dict(health=OperationalAvailability.DEGRADED), "DEGRADED", "USE_DESIGNATED_SOURCE"),
])
def test_each_capability_gate_rejects_without_an_external_call(change, expected_gap, next_step):
    connector = StoreBoundPms("store-a")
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
    connector = StoreBoundPms("store-a")
    connector.configure("booking.create", consent=MerchantConsentState.WITHDRAWN)
    with pytest.raises(ValueError, match="no longer current"):
        replay_capability_receipt(result, progress, "booking", "booking.create", connector, NOW)
    assert connector._store._records == {}
    altered = replace(ACCOUNT, checked_at="2026-01-01T00:00:01Z")
    with pytest.raises(ValueError, match="no longer current"):
        replay_capability_receipt(result, progress, "booking", "booking.create",
                                    StoreBoundPms("store-a", altered), NOW)


def test_environment_and_operation_cannot_reuse_a_receipt():
    result = receipt(plan())
    with pytest.raises(PermissionError, match="scope binding"):
        replay_capability_receipt(result, plan(), "booking", "booking.create",
                                    StoreBoundPms("store-a", replace(ACCOUNT, environment="test")), NOW)
    with pytest.raises(PermissionError, match="scope binding"):
        replay_capability_receipt(result, plan(), "booking", "booking.lookup",
                                    StoreBoundPms("store-a"), NOW)


def test_source_version_change_invalidates_replay_without_external_call():
    progress = plan()
    result = receipt(progress)
    changed_source = replace(progress, sources=(replace(progress.sources[0], version="v2"),))
    connector = StoreBoundPms("store-a")

    with pytest.raises(PermissionError, match="scope binding"):
        replay_capability_receipt(result, changed_source, "booking", "booking.create", connector, NOW)
    assert connector._store._records == {}


def test_simulation_result_cannot_enable_production():
    item = {"gaps": [], "mode": "SIMULATION", "environment": "production"}
    assert evaluate(item, {"version": 1}, {"item": item, "policy": {"version": 1}}) == {
        **item, "policy": {"version": 1}, "gaps": ["SIMULATION_ONLY"], "state": "BLOCKED",
    }
