"""用獨立 app_role 交易觀測同一原列的沖回鎖。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import billing_repository as billing, refund_repository
from db.repository.db import connect, tenant_transaction
from db.repository.errors import IdempotencyConflict, RepositoryError
from test_business_fee_replay_and_reversal import PARTIAL, SALE, SCALE, _ledger, _refund, _sale


def _adjust(conn, tenant, original, refund, key, amount=60):
    return billing.record_settlement_reversal(
        conn, tenant_id=tenant, reversal_id=str(uuid4()), refund_id=refund,
        original_entry_id=original, business_key=key, amount_minor_units=amount,
        basis={"synthetic": True}, occurred_at=PARTIAL,
    )["id"]


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("compact", ["original", "tenant"])
def test_source_lock(conn, app_database_url, tenant_a, case_factory, payment_chain_factory,
                     rollback, compact):
    chain = payment_chain_factory(tenant_a, case_factory(tenant_a), 120)
    original = _sale(conn, tenant_a, chain)
    first = _refund(conn, tenant_a, chain, 60)
    second = str(uuid4())
    # _refund 的業務鍵只含金額，第二筆同額退款須另給鍵。
    with tenant_transaction(conn, tenant_a):
        refund_repository.reserve_refund(
            conn, tenant_id=tenant_a, payment_id=chain["payment_id"], refund_id=second,
            business_key="refund:second", amount_minor_units=60, currency="TWD",
            currency_scale_ref=SCALE,
        )
        refund_repository.mark_refund_succeeded(
            conn, tenant_id=tenant_a, refund_id=second, provider_refund_id=f"synthetic-{second}",
            source_revision="v1", evidence={"formal_status": "SUCCEEDED"},
        )

    def compete(other):
        with tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL statement_timeout = '10s'")
            tenant = tenant_a.replace("-", "") if compact == "tenant" else tenant_a
            source = original.replace("-", "") if compact == "original" else original
            return _adjust(other, tenant, source, second, "adjust:second")

    with connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        other_pid = other.info.backend_pid
        with conn.transaction(force_rollback=rollback), tenant_transaction(conn, tenant_a):
            winner = _adjust(conn, tenant_a, original, first, "adjust:first")
            future = pool.submit(compete, other)
            deadline = monotonic() + 5
            blocked = False
            while monotonic() < deadline and not future.done():
                blocked, = conn.execute(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                    (other_pid,),
                ).fetchone()
                if blocked:
                    break
                sleep(0.01)

        if rollback:
            winner = future.result(timeout=12)
        else:
            with pytest.raises(RepositoryError, match="exceed the original entry amount"):
                future.result(timeout=12)
        assert blocked, "第二筆未等待第一筆交易"

    rows = _ledger(conn, tenant_a, 40)
    assert len(rows) == 2
    assert rows[1][:3] == (winner, original, second if rollback else first)
    assert rows[1][-1] == -60


def test_replay_alias(conn, tenant_a, case_factory, payment_chain_factory):
    chain = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)
    original = _sale(conn, tenant_a, chain)
    refund = _refund(conn, tenant_a, chain, 60)
    with tenant_transaction(conn, tenant_a):
        first = _adjust(conn, tenant_a, original, refund, "adjust:1")
    with tenant_transaction(conn, tenant_a):
        assert _adjust(conn, tenant_a, original.replace("-", ""), refund.upper(), "adjust:1") == first
    with pytest.raises(IdempotencyConflict), tenant_transaction(conn, tenant_a):
        _adjust(conn, tenant_a, original, refund, "adjust:1", 59)
    assert len(_ledger(conn, tenant_a, 40)) == 2


def test_sale_replay_alias(conn, tenant_a, case_factory, payment_chain_factory):
    chain = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)
    original = _sale(conn, tenant_a, chain)
    with tenant_transaction(conn, tenant_a):
        replay = billing.record_settlement_entry(
            conn, tenant_id=tenant_a.replace("-", ""), entry_id=str(uuid4()),
            order_id=chain["order_id"].replace("-", ""), contract_version_id=None,
            attribution_kind="DIRECT_CUSTOMER", entry_kind="GMV", business_key="sale:1",
            amount_minor_units=100, currency="TWD", currency_scale_ref=SCALE,
            basis={"order": chain["order_id"]}, occurred_at=SALE,
        )
    assert replay["id"] == original
    assert len(_ledger(conn, tenant_a, 100)) == 1
