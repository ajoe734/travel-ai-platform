"""FV1-BILLING 的合成入帳、跨交易重播及跨期沖回回歸。"""
from datetime import datetime
from hashlib import sha256
from uuid import uuid4

import pytest

from db.repository import billing_repository as billing, refund_repository
from db.repository.db import tenant_transaction
from db.repository.errors import RepositoryError


SALE = "2026-11-28T00:00:00+00:00"
PARTIAL = "2026-11-29T00:00:00+00:00"
NEXT_PERIOD = "2026-12-02T00:00:00+00:00"
SCALE = "iso4217-minor-unit-2"


def test_committed_fee_replay_with_shared_business_key(conn, tenant_a, tenant_b):
    key = "usage:case:1"
    charges = {}
    for tenant, amount in ((tenant_a, 30), (tenant_b, 45)):
        version = str(uuid4())
        with tenant_transaction(conn, tenant):
            billing.create_contract_version(
                conn, tenant_id=tenant, contract_version_id=version, contract_id="synthetic",
                version=1, terms={"case": amount}, terms_hash=sha256(f"case:{amount}".encode()).hexdigest(),
                currency="TWD", currency_scale_ref=SCALE, effective_at=SALE,
            )
            args = dict(
                tenant_id=tenant, contract_version_id=version, business_key=key,
                request_hash=sha256(key.encode()).hexdigest(), usage_kind="CASE",
                usage_quantity=1, unit="case", amount_minor_units=amount, currency="TWD",
                currency_scale_ref=SCALE, occurred_at=SALE, evidence={"event": key},
            )
            first = billing.record_business_fee(conn, fee_id=str(uuid4()), **args)
            charges[tenant] = (args, first)

    for tenant, (args, first) in charges.items():
        with tenant_transaction(conn, tenant):
            assert billing.record_business_fee(conn, fee_id=str(uuid4()), **args) == first
        with tenant_transaction(conn, tenant):
            # 刻意只按共用業務鍵查詢，讓 app_role 的 RLS 決定可見範圍。
            rows = conn.execute(
                "SELECT tenant_id::text, id::text, contract_version_id::text, amount_minor_units "
                "FROM business_fee_charge WHERE business_key=%s", (key,),
            ).fetchall()
            assert rows == [(tenant, first["id"], args["contract_version_id"], args["amount_minor_units"])]


def _sale(conn, tenant, chain):
    with tenant_transaction(conn, tenant):
        billing.record_order_attribution(
            conn, tenant_id=tenant, order_id=chain["order_id"], attribution_kind="DIRECT_CUSTOMER",
            source_channel=None, source_customer_ref=None, evidence={"synthetic": True}, attributed_at=SALE,
        )
        return billing.record_settlement_entry(
            conn, tenant_id=tenant, entry_id=str(uuid4()), order_id=chain["order_id"],
            contract_version_id=None, attribution_kind="DIRECT_CUSTOMER", entry_kind="GMV",
            business_key="sale:1", amount_minor_units=100, currency="TWD",
            currency_scale_ref=SCALE, basis={"order": chain["order_id"]}, occurred_at=SALE,
        )["id"]


def _refund(conn, tenant, chain, amount):
    refund_id = str(uuid4())
    with tenant_transaction(conn, tenant):
        refund_repository.reserve_refund(
            conn, tenant_id=tenant, payment_id=chain["payment_id"], refund_id=refund_id,
            business_key=f"refund:{amount}", amount_minor_units=amount, currency="TWD",
            currency_scale_ref=SCALE,
        )
        refund_repository.mark_refund_succeeded(
            conn, tenant_id=tenant, refund_id=refund_id, provider_refund_id=f"synthetic-{refund_id}",
            source_revision="v1", evidence={"formal_status": "SUCCEEDED"},
        )
    return refund_id


def _reverse(conn, tenant, original, refund, amount, when):
    with tenant_transaction(conn, tenant):
        return billing.record_settlement_reversal(
            conn, tenant_id=tenant, reversal_id=str(uuid4()), refund_id=refund,
            original_entry_id=original, business_key=f"adjust:{when}", amount_minor_units=amount,
            basis={"refund": refund}, occurred_at=when,
        )["id"]


def _ledger(conn, tenant, balance):
    with tenant_transaction(conn, tenant):
        rows = conn.execute(
            "SELECT id::text, reversal_of::text, refund_id::text, occurred_at, amount_minor_units "
            "FROM settlement_entry ORDER BY occurred_at"
        ).fetchall()
    assert sum(row[-1] for row in rows) == balance
    return rows


def test_partial_replay_limit_and_next_period_chain(conn, tenant_a, tenant_b, case_factory, payment_chain_factory):
    a = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)
    b = payment_chain_factory(tenant_b, case_factory(tenant_b), 100)
    sale_a = _sale(conn, tenant_a, a)
    sale_b = _sale(conn, tenant_b, b)
    refund_a = _refund(conn, tenant_a, a, 40)
    refund_b = _refund(conn, tenant_b, b, 40)

    first = _reverse(conn, tenant_a, sale_a, refund_a, 40, PARTIAL)
    partial = [
        (sale_a, None, None, datetime.fromisoformat(SALE), 100),
        (first, sale_a, refund_a, datetime.fromisoformat(PARTIAL), -40),
    ]
    assert _ledger(conn, tenant_a, 60) == partial
    assert _reverse(conn, tenant_a, sale_a, refund_a, 40, PARTIAL) == first
    assert _ledger(conn, tenant_a, 60) == partial

    with pytest.raises(RepositoryError, match="original settlement entry not found"):
        _reverse(conn, tenant_b, sale_a, refund_b, 40, PARTIAL)
    assert _ledger(conn, tenant_b, 100) == [(sale_b, None, None, datetime.fromisoformat(SALE), 100)]
    other = _reverse(conn, tenant_b, sale_b, refund_b, 40, PARTIAL)

    # 已成功退款 60，只讓結算沖回請求超額，避免先被付款餘額檢查攔截。
    remaining = _refund(conn, tenant_a, a, 60)
    with pytest.raises(RepositoryError, match="exceed the original entry amount"):
        _reverse(conn, tenant_a, sale_a, remaining, 61, NEXT_PERIOD)
    assert _ledger(conn, tenant_a, 60) == partial
    final = _reverse(conn, tenant_a, sale_a, remaining, 60, NEXT_PERIOD)
    assert _ledger(conn, tenant_a, 0) == [
        *partial, (final, sale_a, remaining, datetime.fromisoformat(NEXT_PERIOD), -60),
    ]
    assert _ledger(conn, tenant_b, 60) == [
        (sale_b, None, None, datetime.fromisoformat(SALE), 100),
        (other, sale_b, refund_b, datetime.fromisoformat(PARTIAL), -40),
    ]
