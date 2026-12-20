"""正式結算與退款沖回的 JSONB 重播，包括唯一鍵衝突後讀回。"""
from uuid import uuid4

import pytest
from test_business_fee_replay_and_reversal import PARTIAL, SALE, SCALE, _refund

from db.repository import billing_repository as billing
from db.repository.db import tenant_transaction
from db.repository.errors import IdempotencyConflict


def _basis(flags, rate=1):
    return {"rules": [{"flags": flags}], "rate": rate}


def _snapshot(conn):
    rows = conn.execute(
        "SELECT id::text, business_key, basis::text, reversal_of, refund_id, amount_minor_units "
        "FROM settlement_entry ORDER BY business_key"
    ).fetchall()
    return rows, sum(row[-1] for row in rows)


@pytest.mark.parametrize("path", ["sale", "reversal", "prior", "conflict"])
@pytest.mark.parametrize("incoming,equivalent", [
    pytest.param(_basis([1, False]), False, id="true-to-one"),
    pytest.param(_basis([True, 0]), False, id="false-to-zero"),
    pytest.param(_basis([False, True]), False, id="reordered-array"),
    pytest.param(_basis([True, False, None]), False, id="extended-array"),
    pytest.param({"rate": 1.0, "rules": [{"flags": [True, False]}]}, True, id="equivalent"),
])
def test_basis_replay(conn, tenant_a, case_factory, payment_chain_factory, monkeypatch,
                      path, incoming, equivalent):
    chain = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)
    refund = _refund(conn, tenant_a, chain, 40)
    basis = _basis([True, False])
    with tenant_transaction(conn, tenant_a):
        billing.record_order_attribution(
            conn, tenant_id=tenant_a, order_id=chain["order_id"], attribution_kind="DIRECT_CUSTOMER",
            source_channel=None, source_customer_ref=None, evidence={"synthetic": True}, attributed_at=SALE,
        )
        sale = dict(
            tenant_id=tenant_a, order_id=chain["order_id"], contract_version_id=None,
            attribution_kind="DIRECT_CUSTOMER", entry_kind="GMV", business_key="sale",
            amount_minor_units=100, currency="TWD", currency_scale_ref=SCALE, occurred_at=SALE,
        )
        original = billing.record_settlement_entry(conn, entry_id=str(uuid4()), basis=basis, **sale)

    def reverse(value):
        return billing.record_settlement_reversal(
            conn, tenant_id=tenant_a, reversal_id=str(uuid4()), refund_id=refund,
            original_entry_id=original["id"], business_key="adjust", amount_minor_units=40,
            basis=value, occurred_at=PARTIAL,
        )

    def replay():
        if path == "sale":
            return billing.record_settlement_entry(conn, entry_id=str(uuid4()), basis=incoming, **sale)
        return reverse(incoming)

    with tenant_transaction(conn, tenant_a):
        winner = original if path == "sale" else reverse(basis) if path == "reversal" else None
        before = _snapshot(conn)
    with tenant_transaction(conn, tenant_a):
        if winner is None:
            # 同一交易可重入 advisory lock。在指定 SQL 前讓正式入口先寫入，
            # 所有查詢、唯一索引與 ON CONFLICT 均由 PostgreSQL 實際執行。
            marker = "AND reversal_of=%s AND refund_id=%s" if path == "prior" else "INSERT INTO settlement_entry"
            execute = conn.execute

            def interleave(query, *args, **kwargs):
                nonlocal winner, before
                if marker in query:
                    monkeypatch.setattr(conn, "execute", execute)
                    winner = reverse(basis)
                    before = _snapshot(conn)
                return execute(query, *args, **kwargs)

            monkeypatch.setattr(conn, "execute", interleave)

        if equivalent:
            result = replay()
            assert result == winner
        else:
            with pytest.raises(IdempotencyConflict):
                replay()
        assert winner is not None
        assert _snapshot(conn) == before
        rows, balance = before
        assert (len(rows), balance) == ((1, 100) if path == "sale" else (2, 60))
