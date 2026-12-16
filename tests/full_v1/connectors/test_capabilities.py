from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

from connectors.errors import BusinessKeyConflictError, CapabilityUnavailableError
from connectors.mocks.account import MockAccount
from connectors.mocks.channels import MessagingMock, PaymentMock
from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.mocks.services import Offer, SupplierMock, TicketMock, TransportMock
from connectors.types import (
    AuthorizationState,
    MerchantConsentState,
    OperationalAvailability,
    SupportLevel,
    Failed,
    Pending,
    Succeeded,
    Unknown,
)

NOW = "2026-12-01T00:00:00Z"
END = "2026-12-01T08:30:00+08:00"
A = MockAccount("t", "a", NOW)


def test_nights_and_sessions_unknown_are_not_zero():
    d1, d2, d3 = [date(2026, 12, day) for day in (1, 2, 3)]
    pms = PmsNightlyMock({("r", d1): 1}, account=A)
    assert pms.create_booking("t", "k", "r", d1, d3, NOW).code == "CAPACITY_UNKNOWN"
    assert pms.query_availability("r", d1, d3) == {d1: 1, d2: None}
    assert pms.create_booking("t", "k2", "r", d1, d2, NOW).status == "SUCCEEDED"
    assert pms.create_booking("t", "k3", "r", d1, d2, NOW).code == "ROOM_NIGHT_SOLD_OUT"
    exp = ExperienceReservationMock({"full": 0, "open": 2}, account=A)
    assert exp.query_availability("missing")["capacity"] is None
    assert exp.query_availability("full")["capacity"] == 0
    assert exp.create_booking("t", "k", "missing", 1, NOW).code == "CAPACITY_UNKNOWN"
    assert exp.create_booking("t", "k2", "open", 2, NOW).status == "SUCCEEDED"
    assert exp.create_booking("t", "k3", "open", 1, NOW).code == "SESSION_CAPACITY_EXCEEDED"
    for mock in (pms, exp):
        with pytest.raises(PermissionError):
            mock.lookup_booking("other", "k")


def test_account_evidence_and_ota_reconciliation_isolation():
    with pytest.raises(ValueError):
        MockAccount("t", "a", NOW, environment="production")
    mocks = [
        OtaDelayedPublicationMock(account=a)
        for a in (A, MockAccount("t", "b", NOW), MockAccount("t", "a", NOW, environment="test"))
    ]
    results = [m.submit_publication("t", "k", "channel", "2", NOW, True) for m in mocks]
    assert len({r.reconciliation_token for r in results}) == 3
    with pytest.raises(ValueError):
        mocks[1].reconcile("t", "k", results[0].reconciliation_token, NOW)
    with pytest.raises(PermissionError):
        mocks[0].advance_review("other", "k", "REJECTED")
    mocks[0].advance_review("t", "k", "LIVE_VERIFIED")
    with pytest.raises(ValueError):
        mocks[0].advance_review("t", "k", "REJECTED")
    assert mocks[0].reconcile("t", "k", results[0].reconciliation_token, NOW).source_revision == "2"
    assert mocks[1].reconcile("t", "k", results[1].reconciliation_token, NOW).status == "PENDING"


@pytest.mark.parametrize(
    "dimension",
    [
        {"support": SupportLevel.UNSUPPORTED},
        {"authorization": AuthorizationState.EXPIRED},
        {"consent": MerchantConsentState.WITHDRAWN},
        {"health": OperationalAvailability.DEGRADED},
    ],
)
def test_independent_gates_allow_read_only(dimension):
    m = TransportMock(A, {"d": 3}, {})
    m.configure("transport.reserve", **dimension)
    with pytest.raises(CapabilityUnavailableError):
        m.reserve("t", "k", "d", "seats", 2, NOW)
    assert m.availability("t", "d") == {"seats": 3, "vehicles": None}
    with pytest.raises(KeyError):
        m.lookup("t", "transport.reserve", "k")
    with pytest.raises(PermissionError):
        m.availability("other", "d")


def test_seats_vehicles_throttling_and_concurrent_retry():
    m = TransportMock(A, {"d": 4}, {"d": 1})
    op = "transport.reserve"
    m.set_rate_limit(op, True)
    args = ("t", "k", "d", "seats", 2, NOW)
    limited = m.reserve(*args)
    assert limited.code == "RATE_LIMITED" and limited.retryable
    assert m.availability("t", "d")["seats"] == 4
    m.set_rate_limit(op, False)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: m.reserve(*args), range(10)))
    assert all(r == results[0] for r in results)
    with pytest.raises(BusinessKeyConflictError):
        m.reserve("t", "k", "d", "vehicles", 1, NOW)
    assert m.reserve("t", "v", "d", "vehicles", 1, NOW).status == "SUCCEEDED"
    assert m.reserve("t", "v2", "d", "vehicles", 1, NOW).code == "INSUFFICIENT_CAPACITY"
    assert m.reserve("t", "v3", "x", "vehicles", 1, NOW).code == "CAPACITY_UNKNOWN"
    assert m.availability("t", "d") == {"seats": 2, "vehicles": 0}


def test_ticket_partial_use_expiry_and_lost_response():
    m = TicketMock(A)
    issued = m.issue("t", "i", "museum", 2, END, NOW)
    ticket = issued.external_reference
    assert m.issue("t", "i", "museum", 2, END, NOW) == issued
    assert m.redeem("t", "bad", ticket, "park", 1, NOW).code == "INVALID_TICKET"
    args = ("t", "r", ticket, "museum", 1, NOW)
    unknown = m.redeem(*args, lost=True)
    assert isinstance(unknown, Unknown) and m.redeem(*args) == unknown
    assert m.read("t", ticket)["remaining"] == 1
    confirmed = m.lookup("t", "ticket.redeem", "r")
    assert confirmed.evidence_refs and confirmed == m.redeem(*args)
    assert m.redeem("t", "over", ticket, "museum", 2, NOW).code == "USES_EXCEEDED"
    assert m.redeem("t", "late", ticket, "museum", 1, END).code == "EXPIRED"
    assert m.read("t", ticket)["remaining"] == 1


def test_supplier_requires_current_price_and_explicit_confirmation():
    m = SupplierMock(A, {"tour": Offer(1200, "TWD", "1", END)})
    old = m.quote("t", "tour", NOW)
    m.change_offer("tour", Offer(1500, "TWD", "2", END))
    assert m.request("t", "old", "tour", old.source_revision, NOW).code == "VERSION_CONFLICT"
    with pytest.raises(ValueError):
        m.change_offer("tour", Offer(1800, "TWD", "1", END))
    quote = m.quote("t", "tour", NOW)
    assert quote.data.amount_minor == 1500 and quote.data.expires_at == END
    assert m.quote("t", "tour", END).code == "REQUOTE_REQUIRED"
    assert m.request("t", "expired", "tour", "2", END).code == "REQUOTE_REQUIRED"
    for key, accepted, time, expected in [
        ("ok", True, NOW, "SUCCEEDED"),
        ("no", False, NOW, "SUPPLIER_DECLINED"),
        ("late", True, END, "REQUOTE_REQUIRED"),
    ]:
        pending = m.request("t", key, "tour", "2", NOW)
        assert isinstance(pending, Pending) and pending.next_check_at == END
        assert m.lookup("t", "supplier.request", key) == pending
        m.respond("t", key, accepted, time)
        result = m.lookup("t", "supplier.request", key)
        assert (result.code if isinstance(result, Failed) else result.status) == expected
        assert result.evidence_refs != pending.evidence_refs
        assert m.request("t", key, "tour", "2", NOW) == result


def test_payment_restore_lookup_original_route_and_refund_limit():
    m = PaymentMock(A)
    args = ("t", "k", "order", 500, "TWD", "route-1", NOW)
    unknown = m.capture(*args, lost=True)
    assert isinstance(unknown, Unknown)
    op = "payment.capture"
    m.configure(op + ".lookup", authorization=AuthorizationState.REVOKED)
    with pytest.raises(CapabilityUnavailableError):
        m.lookup("t", op, "k")
    with pytest.raises(CapabilityUnavailableError):
        m.capture(*args)
    m.configure(op + ".lookup", authorization=AuthorizationState.ACTIVE)
    assert m.capture(*args) == unknown
    assert m.lookup("t", op, "k", visibility_delayed=True) == unknown
    result = m.lookup("t", op, "k")
    assert isinstance(result, Succeeded) and m.capture(*args) == result
    pid = result.external_reference
    assert m.refund("t", "wrong", "other", pid, 500, NOW).code == "PAYMENT_MISMATCH"
    refund = m.refund("t", "r", "order", pid, 300, NOW)
    assert refund.data["route"] == "route-1" and refund.data["currency"] == "TWD"
    assert m.refund("t", "r", "order", pid, 300, NOW) == refund
    assert m.refund("t", "r2", "order", pid, 201, NOW).code == "REFUND_EXCEEDED"
    assert m.refund("t", "r3", "order", pid, 200, NOW).status == "SUCCEEDED"


def test_voice_capabilities_and_receipts():
    m = MessagingMock(A, {("audio_message", "id"): "clip"})
    evidence = set()
    for channel in ("telephone", "web_voice", "audio_message"):
        for action in ("read", "send", "send.lookup"):
            descriptor = m.describe_capability(channel + "." + action)
            verification = descriptor.verification
            assert verification.account_id == "a" and verification.environment == "sandbox"
            assert verification.sandbox_evidence and not verification.production_enabled
            evidence.add(verification.sandbox_evidence)
    assert len(evidence) == 9
    transfer = m.describe_capability("audio_message.transfer")
    assert transfer.support is SupportLevel.UNSUPPORTED
    assert transfer.verification.sandbox_evidence and not transfer.verification.production_enabled
    with pytest.raises(ValueError):
        m.configure("audio_message.transfer", support=SupportLevel.SUPPORTED)
    assert m.read("t", "audio_message", "id", NOW).data == "clip"
    m.configure("telephone.transfer", consent=MerchantConsentState.WITHDRAWN)
    for channel in ("telephone", "audio_message"):
        with pytest.raises(CapabilityUnavailableError):
            m.transfer("t", "x", channel, "call", "desk", NOW)
    assert isinstance(m.transfer("t", "x", "web_voice", "call", "desk", NOW), Pending)
    m.receipt("t", "web_voice.transfer", "x", True, NOW)
    assert m.lookup("t", "web_voice.transfer", "x").data == "TRANSFERRED"
    args = ("t", "x", "audio_message", "recipient", "clip", NOW)
    assert isinstance(m.send(*args), Pending)
    m.receipt("t", "audio_message.send", "x", False, NOW)
    assert m.lookup("t", "audio_message.send", "x").code == "NOT_DELIVERED"
    assert isinstance(m.send(*args), Failed)


def test_bound_booking_requires_lookup_and_protects_historical_evidence():
    exp = ExperienceReservationMock({"s": 2}, account=A)
    exp.configure("booking.lookup", authorization=AuthorizationState.EXPIRED)
    args = ("t", "k", "s", 1, NOW)
    with pytest.raises(CapabilityUnavailableError):
        exp.create_booking(*args)
    assert exp.query_availability("s")["booked"] == 0
    exp.configure("booking.lookup", authorization=AuthorizationState.ACTIVE)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: exp.create_booking(*args), range(10)))
    assert exp.query_availability("s")["booked"] == 1
    results[0].data["party_size"] = 100
    assert exp.lookup_booking("t", "k").data["party_size"] == 1
    assert exp.describe_capability("booking.create").verification.production_enabled is False


def test_same_key_scoped_by_tenant_account_environment_and_operation():
    mocks = [
        TicketMock(a)
        for a in (
            A,
            MockAccount("t", "b", NOW),
            MockAccount("t", "a", NOW, environment="test"),
            MockAccount("other", "a", NOW),
        )
    ]
    issued = [m.issue(m.account.tenant_id, "k", "museum", 1, END, NOW) for m in mocks]
    assert len({r.external_reference for r in issued}) == len(mocks)
    for m in mocks[1:]:
        result = m.redeem(m.account.tenant_id, "k", issued[0].external_reference, "museum", 1, NOW)
        assert result.code == "INVALID_TICKET"
    with pytest.raises(PermissionError):
        mocks[0].lookup("other", "ticket.issue", "k")
    assert mocks[0].redeem("t", "k", issued[0].external_reference, "museum", 1, NOW).status == "SUCCEEDED"
