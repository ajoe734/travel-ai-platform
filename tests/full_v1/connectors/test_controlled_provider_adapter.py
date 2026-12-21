"""Synthetic contract tests for the configurable official-adapter boundary."""
from dataclasses import replace
from datetime import datetime

import pytest

from connectors.errors import BusinessKeyConflictError, ProviderNotConfiguredError
from connectors.idempotency import IdempotencyStore
from connectors.providers.capability_receipt import issue_capability_receipt
from connectors.providers.controlled import ControlledProviderAdapter, ProviderAccount, ProviderAdapterConfig
from connectors.types import (
    AuthorizationState, CapabilityDescriptor, CapabilityVerification, ConnectorMode, Failed,
    IdempotencySupport, LookupSupport, MerchantConsentState, OperationalAvailability, Pending, SideEffect,
    SideEffectDisposition, Succeeded, SupportLevel, Unknown,
)
from services.onboarding.progress import Progress, ReadState, Scope, Source
from services.onboarding.readiness import inspect_operation


NOW = "2026-12-21T00:00:00Z"
ACCOUNT = ProviderAccount("tenant-a", "store-a", "account-a", "sandbox", "contract-1", "api-2026-12", NOW)


def descriptor(key, side_effect):
    lookup_method = key.rsplit(".", 1)[0] + ".lookup" if side_effect is SideEffect.WRITE else key
    return CapabilityDescriptor(
        capability_key=key, support=SupportLevel.SUPPORTED,
        authorization_state=AuthorizationState.ACTIVE, merchant_consent=MerchantConsentState.GRANTED,
        operational_availability=OperationalAvailability.AVAILABLE, mode=ConnectorMode.SYNC,
        inventory_model="SUPPLIER_CONFIRMATION", side_effect=side_effect,
        idempotency=IdempotencySupport(True, "tenant+account+environment+business_key"),
        lookup=LookupSupport(lookup_method, "business_key"),
        verification=CapabilityVerification("account-a", "sandbox", "api-2026-12", NOW, "synthetic-proof"),
    )


class Transport:
    def __init__(self, result):
        self.result, self.dispatches, self.lookups = result, [], []

    def dispatch(self, operation, business_key, payload, now):
        self.dispatches.append((operation, business_key, payload, now))
        return self.result

    def lookup(self, operation, business_key, external_reference, now):
        self.lookups.append((operation, business_key, external_reference, now))
        return Succeeded(external_reference, {"reconciled": True}, ("synthetic:lookup",), now)

    def query(self, operation, payload, now):
        return Succeeded(f"read:{operation}", payload, ("synthetic:query",), now)


def adapter(transport=None, *, selected=True, capabilities=None, account=ACCOUNT, ledger=None):
    return ControlledProviderAdapter(
        ProviderAdapterConfig("unselected-or-injected-provider", account, selected,
                              "https://official.example.test/api" if selected else None,
                              "UPSTREAM_PROVIDER_SELECTION_REQUIRED"),
        capabilities or {"booking.create": descriptor("booking.create", SideEffect.WRITE),
                         "booking.lookup": descriptor("booking.lookup", SideEffect.READ)},
        transport,
        ledger,
    )


def test_unselected_provider_is_inventory_only_and_cannot_call_transport():
    transport = Transport(Succeeded("external-1", {}, ("synthetic:dispatch",), NOW))
    subject = adapter(transport, selected=False)

    assert subject.provider_status("tenant-a", "store-a")["disabled_reason"] == "UPSTREAM_PROVIDER_SELECTION_REQUIRED"
    with pytest.raises(ProviderNotConfiguredError, match="UPSTREAM_PROVIDER_SELECTION_REQUIRED"):
        subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {"room": "r"}, NOW)
    assert transport.dispatches == []


def test_selected_adapter_reuses_key_and_unknown_reconciles_by_original_key():
    unknown = Unknown("lookup-token", "TIMEOUT", "synthetic:accepted", NOW, "external-1")
    transport = Transport(unknown)
    subject = adapter(transport)

    first = subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {"room": "r"}, NOW)
    retry = subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {"room": "r"}, NOW)
    reconciled = subject.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW)

    assert first is retry is unknown
    assert len(transport.dispatches) == 1
    assert reconciled.status == "SUCCEEDED"
    assert transport.lookups == [("booking.create", "book-1", "external-1", NOW)]
    assert subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {"room": "r"}, NOW) == reconciled
    assert len(transport.dispatches) == 1


def test_rate_limit_is_pre_dispatch_failure_and_same_key_can_be_retried():
    limited = Failed("RATE_LIMITED", "retry later", True, SideEffectDisposition.NOT_APPLIED,
                     ("synthetic:limited",), NOW)
    transport = Transport(limited)
    subject = adapter(transport)

    assert subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW) == limited
    transport.result = Succeeded("external-1", {}, ("synthetic:dispatch",), NOW)
    assert subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW).status == "SUCCEEDED"
    assert len(transport.dispatches) == 2


def test_revoked_lookup_stops_pending_reconciliation_without_an_external_call():
    pending = Pending("external-1", "token", "UPSTREAM_REVIEW", ("synthetic:accepted",), NOW)
    transport = Transport(pending)
    subject = adapter(transport)
    subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW)
    subject._capabilities["booking.lookup"] = replace(
        subject.describe_capability("booking.lookup"), authorization_state=AuthorizationState.REVOKED
    )

    with pytest.raises(Exception, match="capability 'booking.lookup' unavailable"):
        subject.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW)
    assert transport.lookups == []


def test_tenant_and_payload_conflicts_never_reach_provider():
    transport = Transport(Succeeded("external-1", {}, ("synthetic:dispatch",), NOW))
    subject = adapter(transport)
    subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {"room": "a"}, NOW)

    with pytest.raises(PermissionError):
        subject.dispatch("tenant-b", "store-a", "booking.create", "book-2", {}, NOW)
    with pytest.raises(Exception, match="different request payload"):
        subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {"room": "b"}, NOW)
    assert len(transport.dispatches) == 1


def test_provider_adapter_is_inspectable_by_existing_account_capability_ledger():
    transport = Transport(Succeeded("external-1", {}, ("synthetic:dispatch",), NOW))
    progress = Progress(
        Scope("tenant-a", "store-a"), ("lodging",), ("booking",), "OTA"
    ).add_source(Source(Scope("tenant-a", "store-a"), "account-a", "source-v1", NOW,
                        "OTA", ReadState.READ, operations=("booking",)))

    item = inspect_operation(progress, "booking", "booking.create", adapter(transport), datetime.fromisoformat(NOW))

    assert item["gaps"] == []
    assert item["environment"] == "sandbox"


def test_unselected_or_uninjected_provider_is_blocked_in_capability_inspection():
    progress = Progress(Scope("tenant-a", "store-a"), ("lodging",), ("booking",), "OTA").add_source(
        Source(Scope("tenant-a", "store-a"), "account-a", "source-v1", NOW, "OTA", ReadState.READ,
               operations=("booking",))
    )
    unselected = inspect_operation(progress, "booking", "booking.create", adapter(selected=False), datetime.fromisoformat(NOW))
    uninjected = inspect_operation(progress, "booking", "booking.create", adapter(), datetime.fromisoformat(NOW))

    assert unselected["gaps"] == ["UPSTREAM_PROVIDER_SELECTION_REQUIRED"]
    assert unselected["next_step"] == "SELECT_PROVIDER"
    assert uninjected["gaps"] == ["OFFICIAL_ADAPTER_NOT_INJECTED"]
    assert uninjected["next_step"] == "INJECT_OFFICIAL_ADAPTER"
    receipt = issue_capability_receipt(progress, "booking", "booking.create", adapter(selected=False), datetime.fromisoformat(NOW))
    assert receipt["gaps"] == ["UPSTREAM_PROVIDER_SELECTION_REQUIRED"]
    assert receipt["next_step"] == "SELECT_PROVIDER"


def test_timeout_keeps_original_unknown_intent_for_reconcile_without_second_dispatch():
    class TimeoutTransport(Transport):
        def dispatch(self, operation, business_key, payload, now):
            self.dispatches.append((operation, business_key, payload, now))
            raise TimeoutError("network lost after send")

    transport = TimeoutTransport(None)
    subject = adapter(transport)
    with pytest.raises(TimeoutError):
        subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {"room": "r"}, NOW)

    reconciled = subject.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW)
    assert reconciled.status == "SUCCEEDED"
    assert len(transport.dispatches) == 1
    assert transport.lookups == [("booking.create", "book-1", "correlation:book-1", NOW)]


def test_nonretryable_or_reversed_result_is_pinned_and_payload_cannot_change():
    reversed_result = Failed("REVERSED", "compensated", False, SideEffectDisposition.REVERSED,
                             ("synthetic:reversed",), NOW, "synthetic:compensation")
    transport = Transport(reversed_result)
    subject = adapter(transport, capabilities={
        "refund.create": descriptor("refund.create", SideEffect.WRITE),
        "refund.lookup": descriptor("refund.lookup", SideEffect.READ),
    })
    assert subject.dispatch("tenant-a", "store-a", "refund.create", "refund-1", {"amount": 10}, NOW) == reversed_result
    assert subject.dispatch("tenant-a", "store-a", "refund.create", "refund-1", {"amount": 10}, NOW) == reversed_result
    with pytest.raises(BusinessKeyConflictError):
        subject.dispatch("tenant-a", "store-a", "refund.create", "refund-1", {"amount": 11}, NOW)
    assert len(transport.dispatches) == 1


def test_restart_with_shared_ledger_reconciles_pending_without_double_booking():
    pending = Pending("external-1", "token", "UPSTREAM_REVIEW", ("synthetic:accepted",), NOW)
    transport = Transport(pending)
    ledger = IdempotencyStore()
    first = adapter(transport, ledger=ledger)
    first.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW)
    restarted = adapter(transport, ledger=ledger)
    assert restarted.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW).status == "SUCCEEDED"
    assert restarted.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW).status == "SUCCEEDED"
    assert len(transport.dispatches) == 1


def test_provider_partial_success_payload_is_preserved_without_implicit_retry():
    partial = Succeeded("external-batch-1", {"accepted": ["room-a"], "rejected": ["room-b"]},
                        ("synthetic:partial",), NOW)
    transport = Transport(partial)
    subject = adapter(transport)
    assert subject.dispatch("tenant-a", "store-a", "booking.create", "batch-1", {}, NOW).data == partial.data
    assert subject.dispatch("tenant-a", "store-a", "booking.create", "batch-1", {}, NOW).data == partial.data
    assert len(transport.dispatches) == 1


def test_reconcile_uses_declared_lookup_and_updates_correlation_reference():
    class LookupFindsExternal(Transport):
        def lookup(self, operation, business_key, external_reference, now):
            self.lookups.append((operation, business_key, external_reference, now))
            return Succeeded("external-1", {"reconciled": True}, ("synthetic:lookup",), now)

    transport = LookupFindsExternal(Unknown("token", "TIMEOUT", "synthetic:accepted", NOW))
    subject = adapter(transport)
    subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW)
    with pytest.raises(ProviderNotConfiguredError, match="LOOKUP_CAPABILITY_MISMATCH"):
        subject.reconcile("tenant-a", "store-a", "booking.create", "availability.read", "book-1", NOW)
    assert transport.lookups == []
    subject.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW)
    assert subject._ledger.get("tenant-a", "account-a", "sandbox", "booking.create", "book-1", "store-a").external_reference == "external-1"


def test_write_requires_declared_callable_lookup_and_store_scope_before_transport():
    transport = Transport(Succeeded("external-1", {}, ("synthetic:dispatch",), NOW))
    capabilities = {"booking.create": replace(descriptor("booking.create", SideEffect.WRITE), lookup=None)}
    subject = adapter(transport, capabilities=capabilities)
    with pytest.raises(ProviderNotConfiguredError, match="LOOKUP_CAPABILITY_REQUIRED"):
        subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW)
    with pytest.raises(PermissionError, match="store mismatch"):
        subject.provider_status("tenant-a", "store-b")
    assert transport.dispatches == []


def test_read_query_and_production_verification_are_fail_closed():
    transport = Transport(Succeeded("external-1", {}, ("synthetic:dispatch",), NOW))
    query_capabilities = {"availability.read": descriptor("availability.read", SideEffect.READ)}
    subject = adapter(transport, capabilities=query_capabilities)
    assert subject.query("tenant-a", "store-a", "availability.read", {"date": "2026-12-22"}, NOW).status == "SUCCEEDED"
    production = ProviderAccount("tenant-a", "store-a", "account-a", "production", "contract-1", "api-2026-12", NOW)
    scope_mismatch = {
        "booking.create": replace(descriptor("booking.create", SideEffect.WRITE), verification=CapabilityVerification(
            "account-a", "sandbox", "api-2026-12", NOW, "synthetic-proof")),
        "booking.lookup": replace(descriptor("booking.lookup", SideEffect.READ), verification=CapabilityVerification(
            "account-a", "sandbox", "api-2026-12", NOW, "synthetic-proof")),
    }
    blocked = adapter(transport, account=production, capabilities=scope_mismatch)
    with pytest.raises(ProviderNotConfiguredError, match="CAPABILITY_VERIFICATION_SCOPE_MISMATCH"):
        blocked.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW)
    unverified = {
        "booking.create": replace(descriptor("booking.create", SideEffect.WRITE), verification=None),
        "booking.lookup": replace(descriptor("booking.lookup", SideEffect.READ), verification=None),
    }
    with pytest.raises(ProviderNotConfiguredError, match="CAPABILITY_VERIFICATION_REQUIRED"):
        adapter(transport, capabilities=unverified).dispatch(
            "tenant-a", "store-a", "booking.create", "book-none", {}, NOW)
    production_disabled = {
        "booking.create": replace(descriptor("booking.create", SideEffect.WRITE), verification=CapabilityVerification(
            "account-a", "production", "api-2026-12", NOW, "synthetic-proof", False)),
        "booking.lookup": replace(descriptor("booking.lookup", SideEffect.READ), verification=CapabilityVerification(
            "account-a", "production", "api-2026-12", NOW, "synthetic-proof", False)),
    }
    with pytest.raises(ProviderNotConfiguredError, match="PRODUCTION_CAPABILITY_NOT_ENABLED"):
        adapter(transport, account=production, capabilities=production_disabled).dispatch(
            "tenant-a", "store-a", "booking.create", "book-2", {}, NOW)
    assert transport.dispatches == []


@pytest.mark.parametrize("environment", ("PRODUCTION", "prod", "staging"))
def test_provider_account_rejects_noncanonical_or_non_sandbox_environment(environment):
    with pytest.raises(ValueError, match="environment must be sandbox, test, or production"):
        ProviderAccount("tenant-a", "store-a", "account-a", environment, "contract-1", "api-2026-12", NOW)


def test_production_verification_requires_literal_true_not_a_truthy_value():
    transport = Transport(Succeeded("external-1", {}, ("synthetic:dispatch",), NOW))
    production = ProviderAccount("tenant-a", "store-a", "account-a", "production", "contract-1", "api-2026-12", NOW)
    truthy_but_not_boolean = {
        "booking.create": replace(descriptor("booking.create", SideEffect.WRITE), verification=CapabilityVerification(
            "account-a", "production", "api-2026-12", NOW, "synthetic-proof", "yes")),
        "booking.lookup": replace(descriptor("booking.lookup", SideEffect.READ), verification=CapabilityVerification(
            "account-a", "production", "api-2026-12", NOW, "synthetic-proof", "yes")),
    }
    with pytest.raises(ProviderNotConfiguredError, match="PRODUCTION_CAPABILITY_NOT_ENABLED"):
        adapter(transport, account=production, capabilities=truthy_but_not_boolean).dispatch(
            "tenant-a", "store-a", "booking.create", "book-1", {}, NOW)
    assert transport.dispatches == []


def test_shared_account_ledger_keeps_store_dispatch_and_reconcile_records_isolated():
    class StoreTransport(Transport):
        def lookup(self, operation, business_key, external_reference, now):
            self.lookups.append((operation, business_key, external_reference, now))
            return Succeeded(f"resolved:{external_reference}", {"store_reference": external_reference},
                             ("synthetic:lookup",), now)

    ledger = IdempotencyStore()
    first_transport = StoreTransport(Pending("external-store-a", "token-a", "UPSTREAM_REVIEW", ("synthetic:accepted",), NOW))
    second_transport = StoreTransport(Pending("external-store-b", "token-b", "UPSTREAM_REVIEW", ("synthetic:accepted",), NOW))
    second_account = ProviderAccount("tenant-a", "store-b", "account-a", "sandbox", "contract-1", "api-2026-12", NOW)
    first = adapter(first_transport, ledger=ledger)
    second = adapter(second_transport, account=second_account, ledger=ledger)

    assert first.dispatch("tenant-a", "store-a", "booking.create", "book-1", {"room": "101"}, NOW).external_reference == "external-store-a"
    assert second.dispatch("tenant-a", "store-b", "booking.create", "book-1", {"room": "101"}, NOW).external_reference == "external-store-b"
    assert first.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW).external_reference == "resolved:external-store-a"
    assert second.reconcile("tenant-a", "store-b", "booking.create", "booking.lookup", "book-1", NOW).external_reference == "resolved:external-store-b"
    assert len(first_transport.dispatches) == len(second_transport.dispatches) == 1
    assert ledger.get("tenant-a", "account-a", "sandbox", "booking.create", "book-1", "store-a").external_reference == "resolved:external-store-a"
    assert ledger.get("tenant-a", "account-a", "sandbox", "booking.create", "book-1", "store-b").external_reference == "resolved:external-store-b"


@pytest.mark.parametrize(
    "field,value",
    (("authorization_state", AuthorizationState.REVOKED),
     ("merchant_consent", MerchantConsentState.WITHDRAWN),
     ("operational_availability", OperationalAvailability.UNAVAILABLE)),
)
def test_reconcile_uses_active_lookup_after_write_capability_is_paused(field, value):
    transport = Transport(Pending("external-1", "token", "UPSTREAM_REVIEW", ("synthetic:accepted",), NOW))
    subject = adapter(transport)
    subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW)
    subject._capabilities["booking.create"] = replace(subject.describe_capability("booking.create"), **{field: value})

    assert subject.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW).status == "SUCCEEDED"
    with pytest.raises(Exception, match="capability 'booking.create' unavailable"):
        subject.dispatch("tenant-a", "store-a", "booking.create", "book-2", {}, NOW)
    assert len(transport.dispatches) == 1


def test_auth_revocation_recovers_by_reconcile_before_any_new_dispatch():
    transport = Transport(Pending("external-1", "token", "UPSTREAM_REVIEW", ("synthetic:accepted",), NOW))
    subject = adapter(transport)
    subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW)
    subject._capabilities["booking.lookup"] = replace(
        subject.describe_capability("booking.lookup"), authorization_state=AuthorizationState.REVOKED
    )
    with pytest.raises(Exception, match="capability 'booking.lookup' unavailable"):
        subject.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW)
    subject._capabilities["booking.lookup"] = replace(
        subject.describe_capability("booking.lookup"), authorization_state=AuthorizationState.ACTIVE
    )
    assert subject.reconcile("tenant-a", "store-a", "booking.create", "booking.lookup", "book-1", NOW).status == "SUCCEEDED"
    assert subject.dispatch("tenant-a", "store-a", "booking.create", "book-1", {}, NOW).status == "SUCCEEDED"
    assert len(transport.dispatches) == 1
