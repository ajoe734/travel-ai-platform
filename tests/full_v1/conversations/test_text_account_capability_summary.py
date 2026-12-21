"""文字渠道共用契約與帳號能力缺件摘要。"""
from __future__ import annotations

from dataclasses import replace

import pytest

from connectors.messaging import (
    CAPABILITY_DELIVERY_RECEIPT,
    CAPABILITY_INBOUND,
    CAPABILITY_OUTBOUND,
    CAPABILITY_READ_RECEIPT,
    OTA_MISSING_CAPABILITIES,
    default_text_capabilities,
    describe_channel_support,
)
from connectors.types import (
    AuthorizationState,
    MerchantConsentState,
    OperationalAvailability,
    SupportLevel,
)


FORMAL_KEYS = (
    CAPABILITY_INBOUND,
    CAPABILITY_OUTBOUND,
    CAPABILITY_DELIVERY_RECEIPT,
    CAPABILITY_READ_RECEIPT,
)


def _codes(summary) -> tuple[str, ...]:
    return tuple(gap.code for gap in summary.missing_items)


def test_explicit_empty_capability_table_lists_each_formal_text_capability() -> None:
    summary = describe_channel_support("LINE", {})

    assert summary.supported_by_shared_contract is True
    assert summary.capabilities == {}
    assert _codes(summary) == tuple(f"missing_{key.replace('.', '_')}" for key in FORMAL_KEYS)
    assert {gap.area for gap in summary.missing_items} == {"capability"}


def test_synthesized_default_is_distinct_from_explicit_empty_capability_table() -> None:
    capabilities = default_text_capabilities("LINE")
    summary = describe_channel_support("LINE", capabilities)

    assert summary.supported_by_shared_contract is True
    assert summary.capabilities == capabilities
    assert _codes(summary) == ("text_read_receipt_support_unsupported",)
    assert summary.missing_items[0].area == "account_availability"


@pytest.mark.parametrize(
    ("field", "value", "expected_code"),
    (
        ("support", SupportLevel.UNVERIFIED, "text_outbound_support_unverified"),
        ("authorization_state", AuthorizationState.EXPIRED, "text_outbound_authorization_state_expired"),
        ("merchant_consent", MerchantConsentState.WITHDRAWN, "text_outbound_merchant_consent_withdrawn"),
        (
            "operational_availability",
            OperationalAvailability.DEGRADED,
            "text_outbound_operational_availability_degraded",
        ),
    ),
)
def test_each_account_availability_dimension_is_reported(
    field: str, value: object, expected_code: str
) -> None:
    capabilities = default_text_capabilities("WEB")
    capabilities[CAPABILITY_OUTBOUND] = replace(capabilities[CAPABILITY_OUTBOUND], **{field: value})

    summary = describe_channel_support("WEB", capabilities)

    assert summary.supported_by_shared_contract is True
    assert _codes(summary) == (expected_code,)


def test_all_unavailable_dimensions_remain_visible_together() -> None:
    capabilities = default_text_capabilities("WEB")
    capabilities[CAPABILITY_OUTBOUND] = replace(
        capabilities[CAPABILITY_OUTBOUND],
        support=SupportLevel.UNSUPPORTED,
        authorization_state=AuthorizationState.REVOKED,
        merchant_consent=MerchantConsentState.MISSING,
        operational_availability=OperationalAvailability.UNAVAILABLE,
    )

    summary = describe_channel_support("WEB", capabilities)

    assert _codes(summary) == (
        "text_outbound_support_unsupported",
        "text_outbound_authorization_state_revoked",
        "text_outbound_merchant_consent_missing",
        "text_outbound_operational_availability_unavailable",
    )


@pytest.mark.parametrize(
    ("channel_type", "expected_codes"),
    (
        ("LINE", ("text_read_receipt_support_unsupported",)),
        ("WEB", ()),
        ("EMAIL", ("text_read_receipt_support_unsupported",)),
    ),
)
def test_default_account_support_preserves_delivery_and_read_capability_boundaries(
    channel_type: str, expected_codes: tuple[str, ...]
) -> None:
    capabilities = default_text_capabilities(channel_type)
    summary = describe_channel_support(channel_type, capabilities)

    assert capabilities[CAPABILITY_DELIVERY_RECEIPT].is_callable() is True
    assert capabilities[CAPABILITY_READ_RECEIPT].is_callable() is (channel_type == "WEB")
    assert _codes(summary) == expected_codes


def test_ota_contract_rejection_keeps_its_original_five_gaps() -> None:
    summary = describe_channel_support("BOOKING_COM", {})

    assert summary.supported_by_shared_contract is False
    assert summary.capabilities == {}
    assert summary.missing_items == OTA_MISSING_CAPABILITIES
