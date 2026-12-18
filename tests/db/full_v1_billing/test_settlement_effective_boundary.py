"""以已歸因訂單核對指定契約的原始結算新增及重播。"""
from datetime import datetime
from uuid import uuid4

import pytest
from test_contract_effective_boundary import AFTER, BEFORE, SCALE, START, UTC_START, _contract

from db.repository import billing_repository as billing
from db.repository.db import tenant_transaction
from db.repository.errors import IdempotencyConflict, RepositoryError


@pytest.fixture
def sale(conn, tenant_a, case_factory, payment_chain_factory):
    order = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    with tenant_transaction(conn, tenant_a):
        billing.record_order_attribution(
            conn, tenant_id=tenant_a, order_id=order, attribution_kind="DIRECT_CUSTOMER",
            source_channel=None, source_customer_ref=None, evidence={"synthetic": True}, attributed_at=BEFORE,
        )
    return dict(
        tenant_id=tenant_a, order_id=order, contract_version_id=_contract(conn, tenant_a),
        attribution_kind="DIRECT_CUSTOMER", entry_kind="GMV", business_key="sale",
        amount_minor_units=100, currency="TWD", currency_scale_ref=SCALE, basis={"count": 1},
    )


def _record(conn, sale, when, **changes):
    return billing.record_settlement_entry(
        conn, entry_id=str(uuid4()), occurred_at=when, **(sale | changes),
    )


def _rows(conn, tenant):
    with tenant_transaction(conn, tenant):
        return conn.execute(
            """SELECT id::text, contract_version_id::text, business_key, occurred_at, amount_minor_units, basis
               FROM settlement_entry ORDER BY business_key"""
        ).fetchall()


def test_early_insert_leaves_key_free(conn, tenant_a, sale):
    with tenant_transaction(conn, tenant_a):
        with pytest.raises(RepositoryError, match="not effective"):
            _record(conn, sale, BEFORE)
    assert _rows(conn, tenant_a) == []
    with tenant_transaction(conn, tenant_a):
        row = _record(conn, sale, START)
    assert _rows(conn, tenant_a) == [
        (row["id"], sale["contract_version_id"], "sale", datetime.fromisoformat(START), 100, sale["basis"])
    ]


def test_early_replay_checks_content_first(conn, tenant_a, sale):
    with tenant_transaction(conn, tenant_a):
        original = _record(conn, sale, START)
    with tenant_transaction(conn, tenant_a):
        with pytest.raises(IdempotencyConflict):
            _record(conn, sale, BEFORE, basis={"count": True})
        with pytest.raises(IdempotencyConflict):
            _record(conn, sale, BEFORE, contract_version_id=None)
        with pytest.raises(RepositoryError, match="not effective"):
            _record(conn, sale, BEFORE, basis={"count": 1.0})
    assert _rows(conn, tenant_a) == [
        (original["id"], sale["contract_version_id"], "sale", datetime.fromisoformat(START), 100, sale["basis"])
    ]


@pytest.mark.parametrize("when", [START, AFTER])
def test_historical_version_and_replay(conn, tenant_a, sale, when):
    _contract(conn, tenant_a, version=2, start=AFTER)
    with tenant_transaction(conn, tenant_a):
        original = _record(conn, sale, when)
    with tenant_transaction(conn, tenant_a):
        assert _record(conn, sale, UTC_START) == original
        assert _record(conn, sale, AFTER) == original
    assert _rows(conn, tenant_a) == [
        (original["id"], sale["contract_version_id"], "sale", datetime.fromisoformat(when), 100, sale["basis"])
    ]


def test_foreign_and_missing_versions(conn, tenant_a, tenant_b, sale):
    foreign = _contract(conn, tenant_b)
    with tenant_transaction(conn, tenant_a):
        for version in (foreign, str(uuid4())):
            with pytest.raises(RepositoryError, match="not effective"):
                _record(conn, sale, START, contract_version_id=version)
    assert _rows(conn, tenant_a) == _rows(conn, tenant_b) == []
