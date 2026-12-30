"""FV1-APP-SINGLE-ENTRY CI PG 回歸的快速單元驗證（免 PostgreSQL）。

覆蓋候選 ec18849b 完整 CI `db-repository-tests` 13 項失敗的 5 項根因：
1. `BookingAuthority.__init__` SQL 鎖定 `d.revision=1` 與受管跨旅客回傳 `WorkNotFoundError`（404）。
2. `BookingAuthority.challenge(customer=True)` 不因 `unchanged()` 隱藏 `nonce`，過期仍回 `EXPIRED` 且無 `nonce`。
3. `Booking._authority` 與 `Refunds.__call__` 在 `lock_authority` 後重檢 `decisions.require_member`，避免等鎖期間資格到期誤報 404。
4. `Refunds._Review` 商家 `challenge`/`decide` 對齊 `digest` nonce，旅客維持 `traveler_challenge`，跨角色重放遭拒。
5. `tests/db/full_v1_booking/test_demand_revision.py:Shop.dispatch` 相容歷史 `FIXED` 版本（`functools.partial`）。
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from services.application import booking as booking_mod
from services.application import decisions as decisions_mod
from services.application import refunds as refunds_mod
from services.application.booking import Booking, BookingAuthority
from services.application.http import AuthenticatedContext
from services.application.refunds import RefundRoute, Refunds, _Review
from services.application.runtime import ACTOR, CUSTOMER, TRAVELER
from services.authorization.canonical_json import payload_hash
from services.authorization.policy import target_hash
from services.fulfillment.quote_availability import Source, source_ref
from services.fulfillment.service import _booking_snapshot
from services.workbench.errors import VersionConflictError, WorkNotFoundError

TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
WORK = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CASE = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
ORDER = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
QUOTE = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
DECISION = "ffffffff-ffff-4fff-8fff-ffffffffffff"
PREVIEW = "11111111-1111-4111-8111-111111111111"
PAYMENT = "22222222-2222-4222-8222-222222222222"
OTHER_CUSTOMER = "33333333-3333-4333-8333-333333333333"
SESSION_ID = "44444444-4444-4444-8444-444444444444"
SOURCE_ID = "55555555-5555-4555-8555-555555555555"
ACCOUNT_ID = "66666666-6666-4666-8666-666666666666"
MERCHANT_ACTOR = {"actor_kind": "EMPLOYEE", "actor_id": ACTOR}
OTHER_TRAVELER_ACTOR = {"actor_kind": "CUSTOMER", "actor_id": OTHER_CUSTOMER}


def _merchant_ctx():
    return AuthenticatedContext(
        TENANT,
        MERCHANT_ACTOR,
        "MERCHANT_USER",
        frozenset({"workbench:read", "workbench:write"}),
        session_id=SESSION_ID,
    )


def _traveler_ctx(actor=TRAVELER, *, session_id=SESSION_ID):
    return AuthenticatedContext(
        TENANT,
        actor,
        "TRAVELER",
        frozenset({"traveler:booking:confirm", "traveler:refund:confirm"}),
        session_id=session_id,
    )


def _quote_content(expires_at):
    return {
        "product_id": "experience",
        "kind": "experience",
        "party_size": 2,
        "units": 2,
        "unit_price_minor_units": "500",
        "total_amount_minor_units": "1000",
        "currency": "TWD",
        "currency_scale_ref": "iso4217-TWD",
        "expires_at": expires_at,
        "terms": {"refund": "standard"},
        "inventory_source": source_ref(
            TENANT, Source(SOURCE_ID, ACCOUNT_ID, "inv-1"), "INVENTORY", "2026-12-27T00:00:00+00:00", "1"
        ),
        "inventory_expires_at": expires_at,
        "price_source": source_ref(
            TENANT, Source(SOURCE_ID, ACCOUNT_ID, "price-1"), "PRICE", "2026-12-27T00:00:00+00:00", "1"
        ),
        "price_expires_at": expires_at,
    }


def _booking_display(subject, expires_at):
    quote = _quote_content(expires_at)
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
        "subject": subject,
        "party_size": 2,
        "total_amount_minor_units": "1000",
        "currency": "TWD",
        "expires_at": expires_at,
        "required_consent_refs": [],
        "quote": quote,
    }
    display["confirmation_target_hash"] = target_hash(_booking_snapshot(display, DECISION))
    return display


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        if "FROM decision_request d" in sql:
            return _FakeCursor(self.rows)
        return _FakeCursor([])


class _FakeAuthRepo:
    def __init__(self, decision):
        self._decision = decision
        self.nonces = {}

    def get_decision_latest(self, tenant_id, decision_id):
        assert (tenant_id, decision_id) == (TENANT, self._decision["id"])
        return self._decision

    def get_idempotency(self, tenant_id, actor_id, operation, key):
        return None

    def put_idempotency(self, tenant_id, actor_id, operation, key, request_hash, result_ref):
        return None

    def issue_nonce(self, tenant_id, decision_id, revision, digest):
        nonce = str(uuid4())
        self.nonces[nonce] = {
            "tenant_id": tenant_id,
            "decision_id": decision_id,
            "revision": revision,
            "payload_hash": digest,
            "consumed": False,
        }
        return nonce

    def peek_nonce(self, nonce):
        return self.nonces.get(nonce)

    def consume_nonce(self, nonce):
        rec = self.nonces.get(nonce)
        if not rec or rec["consumed"]:
            return None
        rec["consumed"] = True
        return dict(rec)

    def put_rejection_reason(self, tenant_id, decision_id, revision, description, actor):
        return None


def _make_booking_authority(context, subject, *, store=None, expires_at=None):
    exp = expires_at or (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    display = _booking_display(subject, exp)
    decision = {
        "id": DECISION,
        "tenant_id": TENANT,
        "revision": 1,
        "status": "PENDING",
        "decision_type": "BOOKING_QUOTE_APPROVAL",
        "requested_role": "CUSTOMER",
        "target_revision": display["target_revision"],
        "expires_at": exp,
        "display_payload": display,
        "payload_hash": payload_hash(display),
    }
    row = (DECISION, CASE, subject, 2, ORDER, QUOTE, display["quote"])
    conn = _FakeConn([row])
    booking_obj = SimpleNamespace(store=store, consent="booking-consent")
    repo = _FakeAuthRepo(decision)
    with patch.object(booking_mod, "PostgresAuthorizationRepository", return_value=repo), \
         patch.object(booking_mod, "AuthorizationService", return_value=SimpleNamespace()):
        auth = BookingAuthority(conn, booking_obj, context, WORK)
    return auth, conn, repo


def test_booking_authority_queries_revision_one_and_hides_other_traveler():
    auth, conn, _ = _make_booking_authority(_traveler_ctx(TRAVELER), TRAVELER)
    sql = conn.queries[0][0]
    assert "AND d.revision=1" in sql
    assert "DISTINCT ON" not in sql
    assert "ORDER BY d.created_at DESC LIMIT 2" in sql
    assert auth.target["subject"] == TRAVELER

    # 受管模式：同店另一位旅客應回 WorkNotFoundError (404)，不洩漏存在性。
    with pytest.raises(WorkNotFoundError):
        _make_booking_authority(_traveler_ctx(OTHER_TRAVELER_ACTOR), TRAVELER)

    # 隔離演練模式：維持既有 PermissionError (403)。
    with pytest.raises(PermissionError):
        _make_booking_authority(
            _merchant_ctx(),
            OTHER_TRAVELER_ACTOR,
            store={"store": TENANT, "case": CASE, "work": WORK},
        )


def test_booking_authority_traveler_challenge_issues_nonce_without_unchanged_and_checks_expiry():
    # FV1-UI-TRAVELER (622d7919): traveler challenge now acquires case lock via unchanged() before checking expiry.
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    auth, _, _ = _make_booking_authority(_traveler_ctx(TRAVELER), TRAVELER, expires_at=future)
    with patch.object(auth, "unchanged", return_value=True) as unchanged_mock, \
         patch.object(decisions_mod, "expired", return_value=False):
        card = auth.challenge(True)
    unchanged_mock.assert_called_once()
    assert card["consent_status"] == "PENDING"
    assert isinstance(card["nonce"], str) and card["nonce"]

    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    expired_auth, _, _ = _make_booking_authority(_traveler_ctx(TRAVELER), TRAVELER, expires_at=past)
    with patch.object(expired_auth, "unchanged", return_value=True) as unchanged_mock, \
         patch.object(decisions_mod, "expired", return_value=True):
        expired_card = expired_auth.challenge(True)
    unchanged_mock.assert_called_once()
    assert expired_card["consent_status"] == "EXPIRED"
    assert "nonce" not in expired_card


def test_booking_authority_rechecks_member_after_lock_authority():
    events = []
    repo = SimpleNamespace(_actor_id=ACTOR, _connection_factory=lambda: nullcontext())
    threads = SimpleNamespace(environment="MOCK", authorize=lambda *_: True)
    svc = Booking(repo, threads, lambda *_: None, lambda *_, **__: None)
    conn = _FakeConn([])

    def fake_lock(*_args):
        events.append("lock_authority")

    def fake_require_member(_conn, tenant, actor_id):
        events.append(("require_member", tenant, actor_id))
        raise PermissionError("membership expired while waiting for lock")

    with patch.object(svc, "authorize", side_effect=lambda *_: events.append("authorize")), \
         patch.object(booking_mod.approval_repository, "lock_authority", side_effect=fake_lock), \
         patch.object(decisions_mod, "require_member", side_effect=fake_require_member), \
         patch.object(booking_mod, "BookingAuthority", side_effect=AssertionError("should not query BookingAuthority")):
        with pytest.raises(PermissionError, match="membership expired"):
            svc._authority(conn, _merchant_ctx(), WORK, "challenge")
    assert events == ["authorize", "lock_authority", ("require_member", TENANT, ACTOR)]


def test_refunds_call_rechecks_member_after_lock_authority_and_preserves_cross_store_404():
    events = []
    conn = _FakeConn([])
    repo = SimpleNamespace(_actor_id=ACTOR, short_tx=lambda _tenant: nullcontext(conn))
    threads = SimpleNamespace(environment="MOCK", authorize=lambda *_: True, require_provider=lambda *_: None)
    svc = Refunds(repo, threads, lambda *_: None, lambda *_, **__: None)

    def fake_lock(*_args):
        events.append("lock_authority")

    # 等鎖期間資格到期 -> 403 PermissionError，而不是先查 _PREVIEW 回 404 WorkNotFoundError。
    with patch.object(refunds_mod.approval_repository, "lock_authority", side_effect=fake_lock), \
         patch.object(decisions_mod, "require_member", side_effect=PermissionError("expired")):
        with pytest.raises(PermissionError, match="expired"):
            svc(_merchant_ctx(), PREVIEW, "challenge", {}, None, "")
    assert events == ["lock_authority"]

    # 跨店有效成員：通過 require_member 後查無該店 preview -> 仍回 404 WorkNotFoundError。
    events.clear()
    with patch.object(refunds_mod.approval_repository, "lock_authority", side_effect=fake_lock), \
         patch.object(decisions_mod, "require_member", side_effect=lambda *_: events.append("require_member")):
        with pytest.raises(WorkNotFoundError):
            svc(_merchant_ctx(), PREVIEW, "challenge", {}, None, "")
    assert events == ["lock_authority", "require_member"]

    # 旅客身分不走 require_member。
    with patch.object(refunds_mod.approval_repository, "lock_authority", side_effect=fake_lock), \
         patch.object(decisions_mod, "require_member", side_effect=AssertionError("traveler must skip require_member")):
        with pytest.raises(WorkNotFoundError):
            svc(_traveler_ctx(), PREVIEW, "challenge", {}, None, "")


def _make_refund_review(context, *, link_hash=None, exp=None, repo=None):
    exp = exp or (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    plan = {
        "actor": ACTOR,
        "operation": "REFUND",
        "option": "FULL",
        "order": {
            "order_id": ORDER,
            "case_id": CASE,
            "work_id": WORK,
            "revision": 1,
            "currency": "TWD",
            "scale": "iso4217-TWD",
            "payment": {"id": PAYMENT},
        },
        "source": {
            "subject": TRAVELER,
            "amount": 1800,
            "fee": 0,
            "policy_version": "test-v1",
            "item": "item-1",
            "expires_at": exp,
        },
        "decision": {"options": ["APPROVE_EXCEPTION", "KEEP_ORIGINAL"]},
    }
    digest = payload_hash(plan)
    decision = {
        "id": PREVIEW,
        "tenant_id": TENANT,
        "revision": 2,
        "status": "PENDING",
        "expires_at": exp,
        "options": [
            {"option_id": "APPROVE_EXCEPTION", "description": "同意本次例外"},
            {"option_id": "KEEP_ORIGINAL", "description": "維持原條件"},
        ],
    }
    repo = repo or _FakeAuthRepo(decision)
    service = SimpleNamespace(store=None, consent="refund-consent")
    source = RefundRoute(SimpleNamespace(), SimpleNamespace(), "MOCK", "col", "con")
    review = _Review(service, _FakeConn([]), context, PREVIEW, source, plan, digest, link_hash)
    return review, repo, decision, digest


def test_refund_review_nonce_binding_aligns_merchant_digest_and_blocks_cross_role_replay():
    exp = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    merchant_review, repo, decision, digest = _make_refund_review(_merchant_ctx(), exp=exp)
    traveler_review, _, _, t_digest = _make_refund_review(_traveler_ctx(), link_hash="link-hash", exp=exp, repo=repo)
    assert t_digest == digest

    shown_view = {
        "id": PREVIEW,
        "revision": 2,
        "payload_hash": digest,
        "status": "PENDING",
        "can_decide": True,
    }
    with patch.object(refunds_mod, "PostgresAuthorizationRepository", return_value=repo), \
         patch.object(refunds_mod, "bound", return_value=True), \
         patch.object(refunds_mod, "unchanged", return_value=True), \
         patch.object(refunds_mod, "approved", return_value=True), \
         patch.object(decisions_mod, "view", return_value=dict(shown_view)), \
         patch.object(decisions_mod, "expired", return_value=False), \
         patch.object(refunds_mod.approval_repository, "approve_decision", return_value=None), \
         patch.object(refunds_mod, "clock", return_value=datetime.now(timezone.utc)):
        # 1) 商家 challenge 以 digest 簽發 nonce。
        m_card = merchant_review.merchant("challenge", {}, None, "")
        assert repo.peek_nonce(m_card["nonce"])["payload_hash"] == digest

        # 2) 模擬正式 repository 另外以 digest 簽發的 revision=2 nonce（如 decision_shop.redecide）。
        external_nonce = repo.issue_nonce(TENANT, PREVIEW, 2, digest)
        body = {"id": PREVIEW, "revision": 2, "payload_hash": digest, "option": "APPROVE_EXCEPTION"}
        res = merchant_review.merchant("decide", body, external_nonce, "k-merchant-ext")
        assert res == {"status": "WAITING_CONSENT", "preview_id": PREVIEW}

        # 3) 旅客 challenge 使用與 digest 不同的 traveler_challenge。
        t_card = traveler_review.traveler("challenge", {}, None, "")
        assert traveler_review.traveler_challenge != digest
        assert repo.peek_nonce(t_card["nonce"])["payload_hash"] == traveler_review.traveler_challenge

        # 4) 跨角色重放遭拒：商家 nonce -> 旅客 confirm；旅客 nonce -> 商家 decide。
        t_body = {"id": PREVIEW, "revision": 1, "payload_hash": digest, "option": "accept"}
        with pytest.raises(VersionConflictError):
            traveler_review.traveler("confirm", t_body, m_card["nonce"], "k-cross-t")
        with pytest.raises(VersionConflictError):
            merchant_review.merchant("decide", body, t_card["nonce"], "k-cross-m")

        # 5) 旅客自己的有效 nonce 可完成 confirm（另發一張避免模擬無 rollback 的測試替身殘留已消耗標記）。
        t_card_ok = traveler_review.traveler("challenge", {}, None, "")
        t_ok = traveler_review.traveler("confirm", t_body, t_card_ok["nonce"], "k-traveler-ok")
        assert t_ok == {"preview_id": PREVIEW, "status": "ACCEPTED"}


def test_demand_revision_shop_dispatch_supports_current_and_legacy_fixed_app():
    from tests.db.full_v1_booking import test_demand_revision as td

    calls = []
    store = {"store": TENANT, "case": CASE, "work": WORK}
    shop = td.Shop.__new__(td.Shop)
    shop.tenant, shop.url, shop.store = TENANT, "postgresql://unused", store

    # 現行版：application._booking 具備 dispatch()
    shop.application = SimpleNamespace(_booking=SimpleNamespace(dispatch=lambda t: calls.append(("current", t)) or 1))
    assert shop.dispatch() == 1
    assert calls == [("current", TENANT)]

    # 歷史 FIXED 版：application._booking 為 functools.partial，無 dispatch 屬性
    calls.clear()
    shop.application = SimpleNamespace(_booking=partial(lambda *a, **kw: None))
    with patch.object(td.booking, "dispatch", side_effect=lambda url, st: calls.append(("legacy", url, st)) or 2,
                      create=True):
        assert shop.dispatch() == 2
    assert calls == [("legacy", "postgresql://unused", store)]
