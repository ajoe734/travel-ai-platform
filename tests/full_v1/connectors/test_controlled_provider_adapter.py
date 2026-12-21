"""Synthetic contract tests for the configurable official-adapter boundary."""
from dataclasses import replace
from datetime import datetime

import pytest

from connectors.errors import ProviderNotConfiguredError
from connectors.providers.controlled import ControlledProviderAdapter, ProviderAccount, ProviderAdapterConfig
from connectors.types import (
    AuthorizationState, CapabilityDescriptor, CapabilityVerification, ConnectorMode, Failed,
    IdempotencySupport, MerchantConsentState, OperationalAvailability, Pending, SideEffect,
    SideEffectDisposition, Succeeded, SupportLevel, Unknown,
)
from services.onboarding.progress import Progress, ReadState, Scope, Source
from services.onboarding.readiness import inspect_operation


NOW = "2026-12-21T00:00:00Z"
ACCOUNT = ProviderAccount("tenant-a", "store-a", "account-a", "sandbox", "contract-1", "api-2026-12", NOW)


def descriptor(key, side_effect):
    return CapabilityDescriptor(
        capability_key=key, support=SupportLevel.SUPPORTED,
        authorization_state=AuthorizationState.ACTIVE, merchant_consent=MerchantConsentState.GRANTED,
        operational_availability=OperationalAvailability.AVAILABLE, mode=ConnectorMode.SYNC,
        inventory_model="SUPPLIER_CONFIRMATION", side_effect=side_effect,
        idempotency=IdempotencySupport(True, "tenant+account+environment+business_key"),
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


def adapter(transport=None, *, selected=True, capabilities=None):
    return ControlledProviderAdapter(
        ProviderAdapterConfig("unselected-or-injected-provider", ACCOUNT, selected,
                              "https://official.example.test/api" if selected else None,
                              "UPSTREAM_PROVIDER_SELECTION_REQUIRED"),
        capabilities or {"booking.create": descriptor("booking.create", SideEffect.WRITE),
                         "booking.lookup": descriptor("booking.lookup", SideEffect.READ)},
        transport,
    )


def test_unselected_provider_is_inventory_only_and_cannot_call_transport():
    transport = Transport(Succeeded("external-1", {}, ("synthetic:dispatch",), NOW))
    subject = adapter(transport, selected=False)

    assert subject.provider_status()["disabled_reason"] == "UPSTREAM_PROVIDER_SELECTION_REQUIRED"
    with pytest.raises(ProviderNotConfiguredError, match="UPSTREAM_PROVIDER_SELECTION_REQUIRED"):
        subject.dispatch("tenant-a", "booking.create", "book-1", {"room": "r"}, NOW)
    assert transport.dispatches == []


def test_selected_adapter_reuses_key_and_unknown_reconciles_by_original_key():
    unknown = Unknown("lookup-token", "TIMEOUT", "synthetic:accepted", NOW, "external-1")
    transport = Transport(unknown)
    subject = adapter(transport)

    first = subject.dispatch("tenant-a", "booking.create", "book-1", {"room": "r"}, NOW)
    retry = subject.dispatch("tenant-a", "booking.create", "book-1", {"room": "r"}, NOW)
    reconciled = subject.reconcile("tenant-a", "booking.create", "booking.lookup", "book-1", NOW)

    assert first is retry is unknown
    assert len(transport.dispatches) == 1
    assert reconciled.status == "SUCCEEDED"
    assert transport.lookups == [("booking.create", "book-1", "external-1", NOW)]
    assert subject.dispatch("tenant-a", "booking.create", "book-1", {"room": "r"}, NOW) == reconciled
    assert len(transport.dispatches) == 1


def test_rate_limit_is_pre_dispatch_failure_and_same_key_can_be_retried():
    limited = Failed("RATE_LIMITED", "retry later", True, SideEffectDisposition.NOT_APPLIED,
                     ("synthetic:limited",), NOW)
    transport = Transport(limited)
    subject = adapter(transport)

    assert subject.dispatch("tenant-a", "booking.create", "book-1", {}, NOW) == limited
    transport.result = Succeeded("external-1", {}, ("synthetic:dispatch",), NOW)
    assert subject.dispatch("tenant-a", "booking.create", "book-1", {}, NOW).status == "SUCCEEDED"
    assert len(transport.dispatches) == 2


def test_revoked_lookup_stops_pending_reconciliation_without_an_external_call():
    pending = Pending("external-1", "token", "UPSTREAM_REVIEW", ("synthetic:accepted",), NOW)
    transport = Transport(pending)
    subject = adapter(transport)
    subject.dispatch("tenant-a", "booking.create", "book-1", {}, NOW)
    subject._capabilities["booking.lookup"] = replace(
        subject.describe_capability("booking.lookup"), authorization_state=AuthorizationState.REVOKED
    )

    with pytest.raises(Exception, match="capability 'booking.lookup' unavailable"):
        subject.reconcile("tenant-a", "booking.create", "booking.lookup", "book-1", NOW)
    assert transport.lookups == []


def test_tenant_and_payload_conflicts_never_reach_provider():
    transport = Transport(Succeeded("external-1", {}, ("synthetic:dispatch",), NOW))
    subject = adapter(transport)
    subject.dispatch("tenant-a", "booking.create", "book-1", {"room": "a"}, NOW)

    with pytest.raises(PermissionError):
        subject.dispatch("tenant-b", "booking.create", "book-2", {}, NOW)
    with pytest.raises(Exception, match="different request payload"):
        subject.dispatch("tenant-a", "booking.create", "book-1", {"room": "b"}, NOW)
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
