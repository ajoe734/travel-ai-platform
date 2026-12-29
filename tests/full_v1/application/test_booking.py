"""旅客報價、組合快照、等鎖期限與付款步驟模擬測試（FV1-UI-TRAVELER）。

僅替換 PG 讀寫與外部來源，實際呼叫 BookingQuote、BookingAuthority、PackageConsent 與 public_quote。
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.application import booking, decisions, offers
from services.authorization.canonical_json import payload_hash
from services.authorization.policy import target_hash
from services.fulfillment.quote_availability import Source, source_ref
from services.fulfillment.service import _booking_snapshot
from services.workbench.errors import VersionConflictError
from tests.full_v1.application.test_ci_pg_regressions_unit import (
    ACCOUNT_ID,
    CASE,
    DECISION,
    ORDER,
    QUOTE,
    SOURCE_ID,
    TENANT,
    TRAVELER,
    WORK,
    _FakeAuthRepo,
    _FakeConn,
    _traveler_ctx,
)


def _quote_payload(expires_at):
    return {
        "product_id": "room-1",
        "kind": "lodging",
        "party_size": 2,
        "units": 1,
        "unit_price_minor_units": "5200",
        "total_amount_minor_units": "10400",
        "currency": "TWD",
        "currency_scale_ref": "iso4217-TWD",
        "expires_at": expires_at,
        "terms": {
            "check_in": "2027-01-10",
            "check_out": "2027-01-12",
            "rooms": 1,
            "guests_per_room": 2,
            "payment": {"route": "original", "internal_link": "https://private.example/pay"},
            "cost_minor_units": 7000,
        },
        "inventory_source": source_ref(
            TENANT, Source(SOURCE_ID, ACCOUNT_ID, "inv-1"), "INVENTORY", "2026-12-27T00:00:00+00:00", "1"
        ),
        "inventory_expires_at": expires_at,
        "price_source": source_ref(
            TENANT, Source(SOURCE_ID, ACCOUNT_ID, "price-1"), "PRICE", "2026-12-27T00:00:00+00:00", "1"
        ),
        "price_expires_at": expires_at,
    }


def _make_auth(expires_at, *, consent_rows=()):
    quote = _quote_payload(expires_at)
    display = {
        "tenant_id": TENANT,
        "work_id": WORK,
        "case_id": CASE,
        "order_id": ORDER,
        "quote_id": QUOTE,
        "operation": "booking.create",
        "purpose": "BOOK",
        "target_type": "QuoteSnapshot",
        "target_revision": 1,
        "work_revision": 3,
        "demand_revision": 1,
        "owner_revision": 1,
        "subject": TRAVELER,
        "party_size": 2,
        "total_amount_minor_units": "10400",
        "currency": "TWD",
        "expires_at": expires_at,
        "required_consent_refs": [],
        "quote": quote,
    }
    display["confirmation_target_hash"] = target_hash(_booking_snapshot(display, DECISION))
    decision = {
        "id": DECISION,
        "tenant_id": TENANT,
        "revision": 1,
        "status": "PENDING",
        "decision_type": "BOOKING_QUOTE_APPROVAL",
        "requested_role": "CUSTOMER",
        "target_revision": 1,
        "expires_at": expires_at,
        "display_payload": display,
        "payload_hash": payload_hash(display),
    }

    class _Conn(_FakeConn):
        def execute(self, sql, params=()):
            self.queries.append((sql, params))
            if "FROM decision_request d" in sql:
                return SimpleNamespace(fetchall=lambda: [(DECISION, CASE, TRAVELER, 2, ORDER, QUOTE, quote)],
                                       fetchone=lambda: None)
            if "FROM customer_consent" in sql:
                return SimpleNamespace(fetchall=lambda: list(consent_rows), fetchone=lambda: None)
            if "FROM work WHERE tenant_id=%s" in sql:
                return SimpleNamespace(fetchone=lambda: (1,), fetchall=lambda: [(1,)])
            return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    conn = _Conn([])
    repo = _FakeAuthRepo(decision)
    booking_obj = SimpleNamespace(store=None, consent="booking-consent",
                                  payment_actions=Mock(return_value=["payment-handoff"]))
    orig_repo = booking.PostgresAuthorizationRepository
    orig_svc = booking.AuthorizationService
    booking.PostgresAuthorizationRepository = lambda *a, **kw: repo
    booking.AuthorizationService = lambda *a, **kw: SimpleNamespace()
    try:
        auth = booking.BookingAuthority(conn, booking_obj, _traveler_ctx(TRAVELER), WORK)
    finally:
        booking.PostgresAuthorizationRepository = orig_repo
        booking.AuthorizationService = orig_svc
    return auth, conn, repo, booking_obj


def test_public_quote_strips_merchant_cost_and_verifies_sources():
    exp = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    quote = _quote_payload(exp)
    public = offers.public_quote(TENANT, quote)
    assert public["total_amount_minor_units"] == "10400"
    assert public["payment_route"] == "original"
    assert set(public["sources"]) == {"price", "inventory"}
    assert "cost_minor_units" not in str(public)
    assert "internal_link" not in str(public)
    assert "account" not in str(public)
    assert "external_ref" not in str(public)

    tampered = dict(quote, price_source=dict(quote["price_source"], purpose="INVENTORY"))
    with pytest.raises(PermissionError):
        offers.public_quote(TENANT, tampered)


def test_traveler_challenge_expires_while_waiting_for_case_lock(monkeypatch):
    """622d7919：旅客開啟訂位確認時先等案件鎖，鎖內剛好到期也回 EXPIRED 且不核發 nonce。"""
    now = datetime(2028, 1, 1, tzinfo=timezone.utc)
    deadline = (now + timedelta(seconds=1)).isoformat()
    auth, _, repo, _ = _make_auth(deadline)
    clock = SimpleNamespace(now=now)

    def wait_for_case(*args):
        clock.now = datetime.fromisoformat(deadline)

    monkeypatch.setattr(booking, "lock_booking_owner", wait_for_case)
    monkeypatch.setattr(decisions, "expired", lambda _conn, d: clock.now >= datetime.fromisoformat(d["expires_at"]))

    shown = auth.challenge(True)
    assert shown["consent_status"] == "EXPIRED" and "nonce" not in shown
    assert shown["expires_at"] == deadline
    assert repo.nonces == {}


def test_traveler_summary_does_not_take_case_lock_and_accepted_lists_payment_actions(monkeypatch):
    now = datetime(2028, 1, 1, tzinfo=timezone.utc)
    deadline = (now + timedelta(hours=1)).isoformat()
    lock = Mock()
    monkeypatch.setattr(booking, "lock_booking_owner", lock)
    monkeypatch.setattr(decisions, "expired", lambda _conn, d: False)

    auth, _, repo, booking_obj = _make_auth(deadline)
    summary = auth.summary()
    assert summary["consent_status"] == "PENDING"
    lock.assert_not_called()
    assert repo.nonces == {}

    card = auth.challenge(True)
    assert card["consent_status"] == "PENDING" and card["nonce"]
    lock.assert_called_once()

    nonce = card["nonce"]
    repo.consume_nonce(nonce)
    auth_accepted, _, repo2, booking_obj2 = _make_auth(
        deadline, consent_rows=[("consent-1", nonce, "ev-1")]
    )
    repo2.nonces[nonce] = dict(repo.nonces[nonce])
    auth_accepted.confirmed = {"evidence": {"confirmation_nonce_id": nonce, "evidence_ref": "ev-1"}}
    shown = auth_accepted.challenge(True)
    assert shown["consent_status"] == "ACCEPTED" and "nonce" not in shown
    assert shown["available_actions"] == ["payment-handoff"]
    booking_obj2.payment_actions.assert_called_once_with(auth_accepted)


def test_traveler_summary_rejects_mismatched_consent_evidence(monkeypatch):
    deadline = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    monkeypatch.setattr(decisions, "expired", lambda _conn, d: False)
    auth, _, repo, _ = _make_auth(deadline, consent_rows=[("consent-1", "nonce-1", "ev-wrong")])
    repo.nonces["nonce-1"] = {
        "tenant_id": TENANT,
        "decision_id": DECISION,
        "revision": 1,
        "payload_hash": auth.decision["payload_hash"],
        "consumed": True,
    }
    auth.confirmed = {"evidence": {"confirmation_nonce_id": "nonce-1", "evidence_ref": "ev-expected"}}
    with pytest.raises(VersionConflictError, match="旅客確認證據不符"):
        auth.consent_record()
