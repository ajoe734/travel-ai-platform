"""旅客報價、組合快照、等鎖期限與付款步驟模擬測試（FV1-UI-TRAVELER）。

僅替換 PG 讀寫、身分連結與外部來源，實際呼叫 Application WSGI、Booking、
BookingQuote、BookingAuthority、PackageConsent、Refunds._check 與 public_quote。
"""
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.idempotency import request_hash
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import conversation_repository
from services.agency import service as agency_service
from services.application import booking, decisions, http as http_mod, offers, package_consent, refunds, runtime, traveler
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.threads import ThreadRuntime, create_application
from services.authorization.canonical_json import payload_hash
from services.authorization.policy import target_hash
from services.authorization.repository import ref
from services.conversations import text as text_mod
from services.fulfillment.quote_availability import Source, source_ref
from services.fulfillment.service import _booking_snapshot
from services.workbench.errors import VersionConflictError
from services.workbench.repository import PostgresWorkbenchRepository
from tests.full_v1.application.test_ci_pg_regressions_unit import (
    ACCOUNT_ID,
    CASE,
    DECISION,
    ORDER,
    QUOTE,
    SESSION_ID,
    SOURCE_ID,
    TENANT,
    TRAVELER,
    WORK,
    _FakeAuthRepo,
    _FakeConn,
    _merchant_ctx,
    _traveler_ctx,
)
from tests.full_v1.application.test_http_entrypoint import call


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


THREAD_ID = "77777777-7777-4777-8777-777777777777"
CONVERSATION_ID = "88888888-8888-4888-8888-888888888888"
DECISION_V2 = "99999999-9999-4999-8999-999999999999"
OTHER_TRAVELER = {"actor_kind": "CUSTOMER", "actor_id": "33333333-3333-4333-8333-333333333333"}
PACKAGE_NOW = datetime(2028, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
PACKAGE_EXPIRES = "2028-01-02T00:00:00+00:00"
PACKAGE_ITEMS = (
    ("room", "lodging", "EUR", "8402", "4201"),
    ("tour", "experience", "EUR", "1200", "600"),
    ("ride", "transport", "TWD", "3600", "1800"),
    ("pass", "ticket", "EUR", "500", "250"),
)


def _package_line(item, kind, currency, total, unit, expires_at=PACKAGE_EXPIRES):
    obs = "2028-01-01T00:00:00+00:00"
    offer = {
        "product_id": f"{item}-1",
        "kind": kind,
        "party_size": 2,
        "units": 2 if kind != "lodging" else 1,
        "unit_price_minor_units": unit,
        "total_amount_minor_units": total,
        "currency": currency,
        "currency_scale_ref": f"iso4217-{currency}",
        "expires_at": expires_at,
        "terms": {
            "payment": {"route": "original", "internal_link": "https://private.example/pay"},
            "cost_minor_units": 100,
        },
        "inventory_source": source_ref(TENANT, Source(SOURCE_ID, ACCOUNT_ID, f"inv-{item}"), "INVENTORY", obs, "1"),
        "inventory_expires_at": expires_at,
        "price_source": source_ref(TENANT, Source(SOURCE_ID, ACCOUNT_ID, f"price-{item}"), "PRICE", obs, "1"),
        "price_expires_at": expires_at,
    }
    detail = {
        "seller": "溪谷旅行",
        "fulfiller": f"{item}業者",
        "collector": "原收款端",
        "notifier": "原通知端",
        "owner": "internal-owner",
        "due_at": expires_at,
        "service_at": "2028-02-01T10:00:00+00:00",
        "timezone": "UTC",
        "includes": f"{item}內容",
        "excludes": "個人消費",
        "cancellation": "入住前三天免費取消",
        "connection_impact": "銜接順延",
        "cancellation_impact": "須另行安排",
        "depends_on": ["room"] if item == "ride" else [],
    }
    return {"detail": detail, "offer": offer}


def _make_package_version(*, policy_ref, revision=1, previous=None, ride_amount="3600", expires_at=PACKAGE_EXPIRES):
    lines = {}
    totals = {}
    for item, kind, currency, total, unit in PACKAGE_ITEMS:
        amount = ride_amount if item == "ride" else total
        unit_price = str(int(amount) // 2) if item == "ride" else unit
        lines[item] = _package_line(item, kind, currency, amount, unit_price, expires_at=expires_at)
        totals[currency] = totals.get(currency, 0) + int(amount)
    return {
        "binding": {
            "tenant_id": TENANT,
            "case_id": CASE,
            "work_id": WORK,
            "quote_id": QUOTE,
        },
        "demand_revision": 1,
        "revision": revision,
        "previous_hash": request_hash(previous) if previous else None,
        "lines": lines,
        "totals_minor": dict(totals),
        "policy_ref": policy_ref,
        "reason": "initial" if revision == 1 else "ride_price_revised",
        "expires_at": expires_at,
    }


def _make_package_results(*, confirmed=(), status_override=None):
    results = {}
    for item, _kind, _currency, _total, _unit in PACKAGE_ITEMS:
        status = "CONFIRMED" if item in confirmed else "HELD"
        if status_override and item in status_override:
            status = status_override[item]
        results[item] = {
            "revision": 1,
            "status": status,
            "operation": f"book.{item}",
            "hold_until": PACKAGE_EXPIRES if status == "HELD" else None,
            "evidence_id": f"ev-{item}",
            "contact_at_hold": True,
        }
    return results


def _make_package_decision(decision_id, package):
    return {
        "id": decision_id,
        "tenant_id": TENANT,
        "work_id": ref(TENANT, WORK),
        "revision": 1,
        "status": "PENDING",
        "decision_type": "AGENCY_QUOTE_APPROVAL",
        "requested_role": "CUSTOMER",
        "target_revision": package["revision"],
        "options": [{"option_id": "approve", "description": "同意組合報價"}],
        "expires_at": package["expires_at"],
        "display_payload": package,
        "payload_hash": payload_hash(package),
    }


class _PackageAuthRepo(_FakeAuthRepo):
    def __init__(self, state):
        self.state = state
        self.tenant = TENANT
        self.authority = None
        self.nonces = state.nonces

    def get_decision_latest(self, tenant_id, decision_id):
        assert tenant_id == TENANT
        return self.state.decisions.get(decision_id)

    def get_idempotency(self, tenant_id, actor_id, operation, key):
        return self.state.idempotency.get((tenant_id, actor_id, operation, key))

    def put_idempotency(self, tenant_id, actor_id, operation, key, request_hash_val, result_ref):
        self.state.idempotency[(tenant_id, actor_id, operation, key)] = {
            "request_hash": request_hash_val,
            "result_ref": deepcopy(result_ref),
        }

    def command(self, *_args):
        return nullcontext()

    def record_consent(self, evidence_ref, now):
        proof = self.authority.confirmation(TENANT, evidence_ref)
        if not proof:
            raise PermissionError("missing consent confirmation")
        consent = dict(proof, id=str(uuid4()))
        self.state.consents.append(consent)
        return consent


def build_package_harness(monkeypatch, *, offline=False, policy_ref=None):
    """建立共用正式 WSGI／Booking／PackageConsent 的非 DB 測試環境。"""
    policy = policy_ref or ("offline-v1" if offline else "managed-v1")
    v1 = _make_package_version(policy_ref=policy, revision=1)
    d1 = _make_package_decision(DECISION, v1)
    work = {
        "tenant_id": TENANT,
        "id": WORK,
        "case_id": CASE,
        "work_type": "BOOKING",
        "status": "RUNNING",
        "revision": 1,
        "principal": dict(TRAVELER),
    }
    state = SimpleNamespace(
        work=work,
        package=v1,
        previous=None,
        decision_id=DECISION,
        decisions={DECISION: d1},
        results=_make_package_results(),
        approvals={},
        consents=[],
        nonces={},
        idempotency={},
        now=PACKAGE_NOW,
        has_order=False,
        is_package=True,
        member_valid=True,
        source_valid=True,
        channel_type="WEB",
        session_status="ACTIVE",
        link_calls=[],
        require_member_calls=[],
    )

    class _Conn(_FakeConn):
        def execute(self, sql, params=()):
            self.queries.append((sql, params))
            if "SELECT w.case_id::text,EXISTS" in sql:
                rows = [(CASE, state.has_order)] if state.is_package else []
                return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)
            if "SELECT e.payload->>'decision' FROM work_event" in sql:
                # 模擬 1ae20616 舊版 self.store 查詢，讓舊版重現 TypeError。
                rows = [(state.decision_id,)] if state.is_package else []
                return SimpleNamespace(fetchone=lambda: rows[0] if rows else None, fetchall=lambda: rows)
            if "SELECT clock_timestamp()" in sql:
                return SimpleNamespace(fetchone=lambda: (state.now,), fetchall=lambda: [(state.now,)])
            if "SELECT channel,voice_id FROM channel_session" in sql:
                # channel_session 不可變：即使外部已關單，原始列仍維持 ACTIVE。
                row = (state.channel_type, "voice-1" if state.channel_type == "VOICE" else None)
                return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [row])
            if "FROM store_membership" in sql:
                row = (1,) if state.member_valid else None
                return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [row] if row else [])
            if "FROM work_context x" in sql:
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)
            if "FROM decision_request d" in sql:
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)
            return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

    conn = _Conn([])

    def fake_repo(_conn, *, tenant_id, authority):
        r = _PackageAuthRepo(state)
        r.tenant = tenant_id
        r.authority = authority
        return r

    def fake_approve_decision(_conn, *, tenant_id, decision_id, reviewed_revision, selected_option_id,
                              approval_id, approved_by, verified_actor_ref, approved_payload,
                              payload_hash, scope_manifest, approved_at, policy_version, expires_at,
                              confirmation_evidence):
        d = state.decisions[decision_id]
        d.update(status="APPROVED", selected_option_id=selected_option_id)
        state.approvals[decision_id] = {
            "id": approval_id,
            "decision_id": decision_id,
            "reviewed_revision": reviewed_revision,
            "approved_by": deepcopy(approved_by),
            "verified_actor_ref": verified_actor_ref,
            "approved_payload": deepcopy(approved_payload),
            "payload_hash": payload_hash,
            "policy_version": policy_version,
            "expires_at": expires_at,
            "confirmation_evidence": confirmation_evidence,
        }

    def fake_consent(_conn, w, pkg, dec_id, now):
        approval = state.approvals.get(dec_id)
        if not approval:
            return None
        if (approval["policy_version"] == pkg["policy_ref"]
                and approval["payload_hash"] == payload_hash(pkg)
                and datetime.fromisoformat(now) < datetime.fromisoformat(pkg["expires_at"])):
            return request_hash(pkg)
        return None

    def fake_source(_conn, _ref):
        if not state.source_valid:
            raise ValueError("source withdrawn")
        return ("src-1", 1)

    def fake_require_member(_conn, tenant, actor_id):
        state.require_member_calls.append((tenant, actor_id))
        if not state.member_valid:
            raise PermissionError("membership expired")

    def fake_thread_state(_conn, *, thread_id):
        assert thread_id == THREAD_ID
        return {
            "thread": ref(TENANT, THREAD_ID),
            "cases": [ref(TENANT, CASE)],
            "revision": 1,
            "conversations": [{
                "conversation": ref(TENANT, CONVERSATION_ID),
                "channel_type": state.channel_type,
            }],
            "sessions": [{
                "session": ref(TENANT, SESSION_ID),
                "conversation": ref(TENANT, CONVERSATION_ID),
                "status": state.session_status,
            }],
        }

    def fake_check_binding(_conn, context, binding, environment, *, work, case, principal, resource, purposes):
        state.link_calls.append((work, resource, tuple(sorted(purposes))))
        if (binding.get("work", {}).get("id") != work or binding.get("case", {}).get("id") != case
                or principal != binding.get("subject_actor", principal)
                or resource != binding.get("resource", {}).get("id")
                or binding.get("purpose") not in purposes
                or (context.subject_kind == "TRAVELER" and (
                    context.session_id != SESSION_ID or dict(context.actor) != dict(TRAVELER)))):
            raise PermissionError("binding mismatch")
        return THREAD_ID, SESSION_ID

    def make_binding(resource_id, purpose):
        return {
            "tenant_id": TENANT,
            "environment": "MOCK",
            "thread": ref(TENANT, THREAD_ID),
            "session": ref(TENANT, SESSION_ID),
            "conversation": ref(TENANT, CONVERSATION_ID),
            "work": ref(TENANT, WORK),
            "work_revision": state.work["revision"],
            "case": ref(TENANT, CASE),
            "resource": ref(TENANT, resource_id),
            "purpose": purpose,
        }

    monkeypatch.setattr(package_consent, "PostgresAuthorizationRepository", fake_repo)
    monkeypatch.setattr(package_consent.work_repository, "get_work", lambda _c, *, tenant_id, work_id:
                        dict(state.work) if (tenant_id, work_id) == (TENANT, WORK) else None)
    monkeypatch.setattr(package_consent, "demand_is_current", lambda _c, _p: True)
    monkeypatch.setattr(package_consent.approval_repository, "approve_decision", fake_approve_decision)
    monkeypatch.setattr(package_consent.approval_repository, "lock_authority", lambda *_: None)
    monkeypatch.setattr(booking.approval_repository, "lock_authority", lambda *_: None)
    monkeypatch.setattr(agency_service, "lock_work", lambda *_: None)
    monkeypatch.setattr(agency_service, "read_itinerary", lambda _c, *, tenant_id, work_id: (
        (deepcopy(state.package), deepcopy(state.previous), state.decision_id, deepcopy(state.results), {})
        if (tenant_id, work_id) == (TENANT, WORK) and state.is_package else (None, None, None, {}, {})
    ))
    monkeypatch.setattr(agency_service, "_source", fake_source)
    monkeypatch.setattr(agency_service, "_consent", fake_consent)
    monkeypatch.setattr(decisions, "require_member", fake_require_member)
    monkeypatch.setattr(decisions, "expired", lambda _c, d: state.now >= datetime.fromisoformat(d["expires_at"]))
    monkeypatch.setattr(conversation_repository, "scope", lambda _c: (TENANT, "MOCK"))
    monkeypatch.setattr(text_mod, "load_text_thread_state", fake_thread_state)
    monkeypatch.setattr(booking, "check_traveler_binding", fake_check_binding)
    monkeypatch.setattr(traveler, "check_traveler_binding", fake_check_binding)
    monkeypatch.setattr(traveler.work_repository, "get_work", lambda _c, *, tenant_id, work_id:
                        dict(state.work) if (tenant_id, work_id) == (TENANT, WORK) else None)
    monkeypatch.setattr(runtime, "TRAVELER", dict(TRAVELER))
    monkeypatch.setattr(runtime, "require_traveler", lambda *_a: None)
    monkeypatch.setattr(runtime, "identity", lambda _s: SimpleNamespace(proof_id="offline-proof-1"))

    def revise_v2():
        v2 = _make_package_version(policy_ref=policy, revision=2, previous=state.package, ride_amount="3900")
        d2 = _make_package_decision(DECISION_V2, v2)
        state.previous = state.package
        state.package = v2
        state.decision_id = DECISION_V2
        state.decisions[DECISION_V2] = d2
        state.results = _make_package_results(confirmed=("room", "tour", "pass"))
        return v2, d2

    state.revise_v2 = revise_v2
    state.make_binding = make_binding
    state.conn = conn

    merchant = _merchant_ctx()
    guest = AuthenticatedContext(
        TENANT,
        dict(TRAVELER),
        "TRAVELER",
        frozenset({"traveler:work:read", "traveler:booking:confirm"}),
        session_id=SESSION_ID,
    )
    other = AuthenticatedContext(
        TENANT,
        dict(OTHER_TRAVELER),
        "TRAVELER",
        frozenset({"traveler:work:read", "traveler:booking:confirm"}),
        session_id=SESSION_ID,
    )

    repo = PostgresWorkbenchRepository(lambda: nullcontext(conn), actor_id=merchant.actor["actor_id"])
    monkeypatch.setattr(repo, "short_tx", lambda _t: nullcontext(conn))

    if offline:
        store = {"store": TENANT, "case": CASE, "work": WORK}
        offline_merchant = replace(merchant, capabilities=merchant.capabilities | {"journeys:offline"},
                                   session_id=None)
        offline_guest = replace(guest, capabilities=guest.capabilities | {"journeys:offline"}, session_id=None)
        sessions = StaticSessionResolver({"merchant": offline_merchant, "guest": offline_guest, "other": other})
        booking_svc = booking.Booking.development(repo, "http://127.0.0.1:0", store, "TWD")
        app = http_mod.Application(
            sessions=sessions,
            workbench=SimpleNamespace(),
            booking=booking_svc,
            traveler_work=lambda ctx, wid: traveler.project_work(
                repo, lambda *_a: True, ctx, wid
            ),
        )
    else:
        sessions = StaticSessionResolver({"merchant": merchant, "guest": guest, "other": other})
        threads = ThreadRuntime(lambda: nullcontext(conn), lambda *_a: True, "MOCK")
        app = create_application(
            sessions=sessions,
            repository=repo,
            threads=threads,
            environment="MOCK",
            connector=OtaDelayedPublicationMock(),
            booking_source=lambda *_a: pytest.fail("既有組合不可借用單項來源重新報價"),
            traveler_binding=lambda _c, _ctx, wid, *, purpose: make_binding(wid, purpose),
        )
        booking_svc = app._booking

    state.app = app
    state.booking = booking_svc
    state.guest_ctx = guest
    state.merchant_ctx = merchant
    return state


def _confirm_body(card, option="accept"):
    return {
        "id": card["id"],
        "revision": card["revision"],
        "payload_hash": card["payload_hash"],
        "option": option,
    }


def _confirm_headers(card, key):
    return {"HTTP_X_APPROVAL_NONCE": card["nonce"], "HTTP_IDEMPOTENCY_KEY": key}


def test_managed_package_consent_full_lifecycle_via_wsgi(monkeypatch):
    """F1/F2：正式 WSGI → Booking._authority → PackageConsent.for_action 完整組合生命週期。"""
    state = build_package_harness(monkeypatch, offline=False)
    app = state.app
    base = f"/v1/bookings/{WORK}/"
    read_path = f"/v1/traveler/works/{WORK}"

    # 唯讀檢視：回四分項、無 nonce、無內部欄位。
    status, proj, _ = call(app, "GET", read_path, token="guest")
    assert status == 200 and proj["order_ref"] is None and "order" not in proj
    assert proj["booking"]["consent_status"] == "PENDING"
    assert set(proj["booking"]["quote"]["lines"]) == {"room", "tour", "ride", "pass"}
    assert "nonce" not in proj["booking"]
    for hidden in ("owner", "evidence", "account", "external_ref", "cost_minor_units", "internal_link"):
        assert hidden not in str(proj)

    # 商家、過期成員、已有原單、其他旅客與政策不符皆拒絕。
    assert call(app, "POST", base + "challenge", token="merchant", body={})[0] == 403
    assert state.require_member_calls == [(TENANT, state.merchant_ctx.actor["actor_id"])]
    state.member_valid = False
    assert call(app, "POST", base + "challenge", token="merchant", body={})[0] == 403
    state.member_valid = True
    state.has_order = True
    assert call(app, "POST", base + "challenge", token="guest", body={})[0] == 403
    state.has_order = False
    assert call(app, "POST", base + "challenge", token="other", body={})[0] == 404
    orig_policy = state.package["policy_ref"]
    state.package["policy_ref"] = "offline-v1"
    state.decisions[DECISION]["display_payload"] = state.package
    state.decisions[DECISION]["payload_hash"] = payload_hash(state.package)
    assert call(app, "POST", base + "challenge", token="guest", body={})[0] == 403
    state.package["policy_ref"] = orig_policy
    state.decisions[DECISION]["display_payload"] = state.package
    state.decisions[DECISION]["payload_hash"] = payload_hash(state.package)

    # 旅客首次 challenge：須含完整決策識別欄位與 nonce。
    status, first, _ = call(app, "POST", base + "challenge", token="guest", body={})
    assert status == 200
    assert first["work_id"] == WORK and first["id"] == DECISION and first["revision"] == 1
    assert first["payload_hash"] == state.decisions[DECISION]["payload_hash"]
    assert first["consent_status"] == "PENDING" and isinstance(first.get("nonce"), str) and first["nonce"]
    assert set(first["quote"]["lines"]) == {"room", "tour", "ride", "pass"}

    # 確認、同鍵重播、異鍵重複與確認後 challenge 不發 nonce。
    body_v1 = _confirm_body(first)
    hdr_v1 = _confirm_headers(first, "v1")
    status, accepted, _ = call(app, "POST", base + "confirm", token="guest", body=body_v1, headers=hdr_v1)
    assert status == 200 and accepted == {"status": "WAITING_SUPPLY", "work_id": WORK, "consent_status": "ACCEPTED"}
    assert len(state.consents) == 1 and len(state.approvals) == 1
    # 同鍵重播直接回傳原結果，不重複批准。
    assert call(app, "POST", base + "confirm", token="guest", body=body_v1, headers=hdr_v1)[:2] == (200, accepted)
    assert len(state.consents) == 1 and len(state.approvals) == 1
    # 不同鍵重複確認遭拒。
    assert call(app, "POST", base + "confirm", token="guest", body=body_v1,
                headers=_confirm_headers(first, "again"))[0] == 409
    status, shown, _ = call(app, "POST", base + "challenge", token="guest", body={})
    assert status == 200 and shown["consent_status"] == "ACCEPTED" and "nonce" not in shown

    # 改版 v2（ride +300 TWD，其餘三項 CONFIRMED -> 部分確認）須重新同意。
    v2, d2 = state.revise_v2()
    status, second, _ = call(app, "POST", base + "challenge", token="guest", body={})
    assert status == 200 and second["consent_status"] == "PENDING"
    assert second["id"] == DECISION_V2 and second["work_id"] == WORK and second["payload_hash"] == d2["payload_hash"]
    assert second["quote"]["revision"] == 2 and second["quote"]["delta_minor"] == {"TWD": "300"}
    assert second["quote"]["lines"]["ride"]["previous"]["amount"] == "3600"
    assert second["quote"]["supply_label"] == "部分確認"
    assert second["nonce"] and second["nonce"] != first["nonce"]

    body_v2 = _confirm_body(second)
    # 沿用舊 key 或舊 nonce 皆拒絕。
    assert call(app, "POST", base + "confirm", token="guest", body=body_v2,
                headers=_confirm_headers(second, "v1"))[0] == 409
    assert call(app, "POST", base + "confirm", token="guest", body=body_v2,
                headers={"HTTP_X_APPROVAL_NONCE": first["nonce"], "HTTP_IDEMPOTENCY_KEY": "old-nonce"})[0] == 409
    # 以 v2 nonce 與新 key 確認成功。
    status, accepted_v2, _ = call(app, "POST", base + "confirm", token="guest", body=body_v2,
                                  headers=_confirm_headers(second, "v2"))
    assert status == 200 and accepted_v2 == {"status": "WAITING_SUPPLY", "work_id": WORK, "consent_status": "ACCEPTED"}
    assert len(state.approvals) == 2 and len(state.consents) == 2
    assert [c["target_revision"] for c in state.consents] == [1, 2]
    assert v2["revision"] == 2


def test_package_challenge_omits_nonce_when_expired_or_unavailable(monkeypatch):
    """F1：EXPIRED / UNAVAILABLE 不核發 nonce，但仍帶識別欄位。"""
    state = build_package_harness(monkeypatch, offline=False)
    base = f"/v1/bookings/{WORK}/"

    # EXPIRED
    state.now = datetime.fromisoformat(PACKAGE_EXPIRES)
    status, expired, _ = call(state.app, "POST", base + "challenge", token="guest", body={})
    assert status == 200 and expired["consent_status"] == "EXPIRED" and "nonce" not in expired
    assert expired["id"] == DECISION and expired["revision"] == 1 and expired["work_id"] == WORK
    assert expired["payload_hash"] == state.decisions[DECISION]["payload_hash"]
    assert state.nonces == {}

    # UNAVAILABLE（分項 CANCELLED）
    state.now = PACKAGE_NOW
    state.results = _make_package_results(status_override={"tour": "CANCELLED"})
    status, cancelled, _ = call(state.app, "POST", base + "challenge", token="guest", body={})
    assert status == 200 and cancelled["consent_status"] == "UNAVAILABLE" and "nonce" not in cancelled
    assert state.nonces == {}

    # UNAVAILABLE（來源撤回）
    state.results = _make_package_results()
    state.source_valid = False
    status, withdrawn, _ = call(state.app, "POST", base + "challenge", token="guest", body={})
    assert status == 200 and withdrawn["consent_status"] == "UNAVAILABLE" and "nonce" not in withdrawn
    assert state.nonces == {}


def test_offline_package_consent_via_wsgi_booking_development(monkeypatch):
    """F1/F2：離線模式經 Booking.development → Booking._authority → PackageConsent.for_action。"""
    state = build_package_harness(monkeypatch, offline=True)
    app = state.app
    base = f"/v1/bookings/{WORK}/"

    assert call(app, "POST", base + "challenge", token="merchant", body={})[0] == 403
    # 離線模式遇到非 offline-v1 政策應拒絕。
    state.package["policy_ref"] = "managed-v1"
    state.decisions[DECISION]["display_payload"] = state.package
    state.decisions[DECISION]["payload_hash"] = payload_hash(state.package)
    assert call(app, "POST", base + "challenge", token="guest", body={})[0] == 403
    state.package["policy_ref"] = "offline-v1"
    state.decisions[DECISION]["display_payload"] = state.package
    state.decisions[DECISION]["payload_hash"] = payload_hash(state.package)

    status, card, _ = call(app, "POST", base + "challenge", token="guest", body={})
    assert status == 200 and card["consent_status"] == "PENDING"
    assert card["id"] == DECISION and card["revision"] == 1 and card["work_id"] == WORK
    assert isinstance(card.get("nonce"), str) and card["nonce"]

    body, headers = _confirm_body(card), _confirm_headers(card, "offline-v1")
    status, accepted, _ = call(app, "POST", base + "confirm", token="guest", body=body, headers=headers)
    assert status == 200 and accepted == {"status": "WAITING_SUPPLY", "work_id": WORK, "consent_status": "ACCEPTED"}
    assert call(app, "POST", base + "confirm", token="guest", body=body, headers=headers)[:2] == (200, accepted)
    assert len(state.approvals) == 1
    status, shown, _ = call(app, "POST", base + "challenge", token="guest", body={})
    assert status == 200 and shown["consent_status"] == "ACCEPTED" and "nonce" not in shown


def test_booking_link_and_refund_share_external_close_text_session_check(monkeypatch):
    """F3：channel_session 不可變仍為 ACTIVE 時，外部關單後訂位與退款非 lookup 動作一律拒絕。"""
    state = build_package_harness(monkeypatch, offline=False)
    binding = state.make_binding(WORK, "BOOK")
    all_actions = ("challenge", "confirm", "payment-handoff", "payment-return", "approve", "dispatch",
                   "inquire", "book")

    # 有效 WEB 會話：全部動作放行。
    for action in all_actions:
        ctx = state.merchant_ctx if action in {"approve", "dispatch", "inquire", "book"} else state.guest_ctx
        use_binding = state.make_binding(WORK, "QUOTE" if action == "inquire" else "BOOK")
        assert state.booking.link(state.conn, ctx, use_binding, action, WORK, CASE, TRAVELER, WORK) == "WEB"

    # 外部關單（load_text_thread_state 投影 CLOSED，但 channel_session 仍 ACTIVE）：全部拒絕。
    state.session_status = "CLOSED"
    for action in all_actions:
        ctx = state.merchant_ctx if action in {"approve", "dispatch", "inquire", "book"} else state.guest_ctx
        use_binding = state.make_binding(WORK, "QUOTE" if action == "inquire" else "BOOK")
        with pytest.raises(PermissionError):
            state.booking.link(state.conn, ctx, use_binding, action, WORK, CASE, TRAVELER, WORK)
    state.session_status = "ACTIVE"
    assert call(state.app, "POST", f"/v1/bookings/{WORK}/challenge", token="guest", body={})[0] == 200
    state.session_status = "CLOSED"
    assert call(state.app, "POST", f"/v1/bookings/{WORK}/challenge", token="guest", body={})[0] == 403
    assert call(state.app, "POST", f"/v1/bookings/{WORK}/confirm", token="guest",
                body={"id": DECISION, "revision": 1, "payload_hash": state.decisions[DECISION]["payload_hash"],
                      "option": "accept"},
                headers={"HTTP_X_APPROVAL_NONCE": "n", "HTTP_IDEMPOTENCY_KEY": "closed"})[0] == 403

    # Refunds._check 同步拒絕外部關單；lookup=True 不受影響。
    payment = {"id": ORDER, "environment": "MOCK", "collector": "original", "transaction": "tx-1", "captured": 1800}
    plan = {
        "operation": "REFUND",
        "option": "FULL",
        "order": {
            "tenant_id": TENANT, "case_id": CASE, "work_id": WORK, "order_id": ORDER,
            "revision": 1, "payment": payment, "currency": "EUR", "scale": "iso4217-EUR",
        },
        "source": {
            "tenant_id": TENANT, "order_id": ORDER, "operation": "REFUND", "route": payment,
            "account": "original", "connector": "con-1", "amount": 1800, "subject": TRAVELER,
        },
    }
    route = refunds.RefundRoute(Mock(), Mock(), "MOCK", "original", "con-1")
    refund_svc = refunds.Refunds(
        state.booking.repository,
        state.booking.threads,
        lambda *_: route,
        lambda *_a: state.make_binding(ORDER, "REFUND"),
    )
    monkeypatch.setattr(refunds, "check_traveler_binding", booking.check_traveler_binding)
    state.conn.execute = lambda sql, params=(): (
        SimpleNamespace(fetchone=lambda: (1,), fetchall=lambda: [(1,)])
        if "FROM order_record" in sql else SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
    )
    with pytest.raises(PermissionError):
        refund_svc._check(state.conn, state.guest_ctx, route, plan)
    assert refund_svc._check(state.conn, state.guest_ctx, route, plan, lookup=True) is None

    # VOICE：ACTIVE 允許 inquire/book，拒絕 challenge/confirm/payment/approve/dispatch；DISCONNECTED 全拒。
    state.channel_type = "VOICE"
    state.session_status = "ACTIVE"
    for action in ("inquire", "book"):
        use_binding = state.make_binding(WORK, "QUOTE" if action == "inquire" else "BOOK")
        assert state.booking.link(state.conn, state.merchant_ctx, use_binding, action, WORK, CASE, TRAVELER, WORK) == "VOICE"
    for action in ("challenge", "confirm", "payment-handoff", "payment-return", "approve", "dispatch"):
        ctx = state.merchant_ctx if action in {"approve", "dispatch"} else state.guest_ctx
        with pytest.raises(PermissionError):
            state.booking.link(state.conn, ctx, binding, action, WORK, CASE, TRAVELER, WORK)
    state.session_status = "DISCONNECTED"
    for action in ("inquire", "book"):
        use_binding = state.make_binding(WORK, "QUOTE" if action == "inquire" else "BOOK")
        with pytest.raises(PermissionError):
            state.booking.link(state.conn, state.merchant_ctx, use_binding, action, WORK, CASE, TRAVELER, WORK)

    # 已送出的 lookup（status != 'NEW'）不經 Booking.link，不受關單影響。
    reconcile_mock = Mock()
    link_spy = Mock(side_effect=AssertionError("lookup must not call Booking.link"))
    monkeypatch.setattr(state.booking, "link", link_spy)
    monkeypatch.setattr(state.booking, "authorize", lambda *_: None)
    monkeypatch.setattr(state.booking, "route", lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr(state.booking, "_service", lambda *_a: SimpleNamespace(reconcile_booking=reconcile_mock))
    state.conn.execute = lambda sql, params=(): SimpleNamespace(fetchone=lambda: (state.now,), fetchall=lambda: [])
    state.booking._dispatch_task(state.merchant_ctx, "task-1", WORK, "UNKNOWN",
                                 {"quote": {"product_id": "p"}, "party_size": 1})
    link_spy.assert_not_called()
    reconcile_mock.assert_called_once()
