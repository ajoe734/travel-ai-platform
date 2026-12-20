"""FV1-BILLING-DEV-15：結算原列與退款沖回的整數契約。"""
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from test_business_fee_replay_and_reversal import NEXT_PERIOD, PARTIAL, SALE, SCALE, _ledger, _refund, _reverse

from db.repository import billing_repository as billing
from db.repository.db import tenant_transaction
from db.repository.errors import IdempotencyConflict, RepositoryError


def _prepare(conn, tenant, chain):
    with tenant_transaction(conn, tenant):
        billing.record_order_attribution(
            conn, tenant_id=tenant, order_id=chain["order_id"], attribution_kind="DIRECT_CUSTOMER",
            source_channel=None, source_customer_ref=None, evidence={"synthetic": True}, attributed_at=SALE,
        )
    return dict(
        tenant_id=tenant, order_id=chain["order_id"], contract_version_id=None,
        attribution_kind="DIRECT_CUSTOMER", entry_kind="GMV", business_key="sale:integer",
        currency="TWD", currency_scale_ref=SCALE, basis={"synthetic": True}, occurred_at=SALE,
    )


def _sale(conn, sale, amount):
    with tenant_transaction(conn, sale["tenant_id"]):
        return billing.record_settlement_entry(
            conn, entry_id=str(uuid4()), amount_minor_units=amount, **sale,
        )["id"]


@pytest.mark.parametrize("kind", ["sale", "reversal"])
@pytest.mark.parametrize("replay", [False, True], ids=["new", "replay"])
@pytest.mark.parametrize("invalid", [True, 1.0, False, Decimal("1"), "1"])
def test_integer_boundary(conn, tenant_a, case_factory, payment_chain_factory, kind, replay, invalid):
    chain = payment_chain_factory(tenant_a, case_factory(tenant_a), 1)
    sale = _prepare(conn, tenant_a, chain)
    if kind == "reversal":
        original = _sale(conn, sale, 1)
        refund = _refund(conn, tenant_a, chain, 1)

    def record(amount):
        if kind == "sale":
            return _sale(conn, sale, amount)
        return _reverse(conn, tenant_a, original, refund, amount, PARTIAL)

    first = record(1) if replay else None
    balance = int(replay) if kind == "sale" else 1 - int(replay)
    before = _ledger(conn, tenant_a, balance)
    assert len(before) == int(kind == "reversal") + int(replay)
    for nonpositive in (0, -1):
        with pytest.raises(ValueError, match="positive"):
            record(nonpositive)
        assert _ledger(conn, tenant_a, balance) == before
    with pytest.raises(ValueError, match="amount_minor_units"):
        record(invalid)
    assert _ledger(conn, tenant_a, balance) == before
    if replay:
        assert record(1) == first
        with pytest.raises(IdempotencyConflict):
            record(2)
        assert _ledger(conn, tenant_a, balance) == before


def test_cross_period_partial(conn, tenant_a, tenant_b, case_factory, payment_chain_factory):
    chain = payment_chain_factory(tenant_a, case_factory(tenant_a), 3)
    sale = _prepare(conn, tenant_a, chain)
    original = _sale(conn, sale, 3)
    first = _refund(conn, tenant_a, chain, 1)
    remaining = _refund(conn, tenant_a, chain, 2)
    adjustment = _reverse(conn, tenant_a, original, first, 1, NEXT_PERIOD)
    expected = [
        (original, None, None, datetime.fromisoformat(SALE), 3),
        (adjustment, original, first, datetime.fromisoformat(NEXT_PERIOD), -1),
    ]
    assert _ledger(conn, tenant_a, 2) == expected
    with pytest.raises(RepositoryError, match="exceed"):
        _reverse(conn, tenant_a, original, remaining, 3, "2026-12-03T00:00:00+00:00")
    with pytest.raises(RepositoryError, match="attribution"):
        _sale(conn, {**sale, "tenant_id": tenant_b}, 3)
    with pytest.raises(RepositoryError, match="succeeded refund"):
        _reverse(conn, tenant_b, original, first, 1, NEXT_PERIOD)
    assert _ledger(conn, tenant_b, 0) == []
    assert _ledger(conn, tenant_a, 2) == expected
