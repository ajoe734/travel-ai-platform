"""以兩條 app_role 連線驗證訂單歸因鎖與重播。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest

from db.repository import billing_repository as billing
from db.repository.db import connect, tenant_transaction
from db.repository.errors import IdempotencyConflict


def _record(conn, tenant, order, **changes):
    args = dict(
        attribution_kind="CHANNEL_CUSTOMER", source_channel="Partner-A",
        source_customer_ref="Ref-01", evidence={"event": "first"},
        attributed_at="2026-11-28T00:00:00+00:00",
    )
    return billing.record_order_attribution(
        conn, tenant_id=tenant, order_id=order, **(args | changes)
    )


def _waiting_lock(conn, pid, future):
    # 唯一索引也會讓 INSERT 等待，須辨別實際鎖種類及阻擋者。
    deadline = monotonic() + 5
    while not future.done() and monotonic() < deadline:
        row = conn.execute(
            """SELECT locktype FROM pg_locks WHERE pid=%s AND NOT granted
               AND pg_backend_pid() = ANY(pg_blocking_pids(pid))""", (pid,),
        ).fetchone()
        if row:
            return row[0]
        sleep(0.01)
    return None


@pytest.mark.parametrize("alias", ["tenant", "order", "both"])
@pytest.mark.parametrize("outcome", ["replay", "conflict", "rollback"])
def test_concurrent_attribution(conn, app_database_url, tenant_a, case_factory,
                                payment_chain_factory, alias, outcome):
    order = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    tenant2 = tenant_a if alias == "order" else tenant_a.replace("-", "").upper()
    order2 = order if alias == "tenant" else order.replace("-", "").upper()
    changes = {} if outcome == "replay" else {"source_customer_ref": "ref-01"}

    def compete(other):
        with tenant_transaction(other, tenant2):
            other.execute("SET LOCAL statement_timeout = '10s'")
            return _record(other, tenant2, order2, **changes)

    with connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        pid = other.info.backend_pid
        with conn.transaction(force_rollback=outcome == "rollback"), tenant_transaction(conn, tenant_a):
            first = _record(conn, tenant_a, order)
            future = pool.submit(compete, other)
            lock = _waiting_lock(conn, pid, future)

        expected = first
        if outcome == "conflict":
            with pytest.raises(IdempotencyConflict):
                future.result(timeout=12)
        else:
            second = future.result(timeout=12)
            if outcome == "rollback":
                expected = first | changes
            assert second == expected
        assert lock == "advisory"

    with tenant_transaction(conn, tenant_a):
        assert conn.execute(
            "SELECT tenant_id::text, order_id::text, attribution_kind, source_channel, "
            "source_customer_ref, evidence, attributed_at FROM order_attribution"
        ).fetchall() == [(tenant_a, order, "CHANNEL_CUSTOMER", "Partner-A",
                          expected["source_customer_ref"], {"event": "first"}, first["attributed_at"])]


def test_tenant_isolation_and_settlement_replay(conn, tenant_a, tenant_b, case_factory,
                                               payment_chain_factory):
    order = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    with tenant_transaction(conn, tenant_a):
        first = _record(conn, tenant_a, order)
    with tenant_transaction(conn, tenant_b):
        assert conn.execute("SELECT * FROM order_attribution").fetchall() == []
    with pytest.raises(psycopg.errors.ForeignKeyViolation), tenant_transaction(conn, tenant_b):
        _record(conn, tenant_b.upper(), order.replace("-", ""))

    entries = []
    for tenant, key in [(tenant_a, order), (tenant_a.upper(), order.replace("-", ""))]:
        with tenant_transaction(conn, tenant):
            assert _record(conn, tenant, key, evidence={"event": "retry"}) == first
            entries.append(billing.record_settlement_entry(
                conn, tenant_id=tenant, order_id=key, entry_id=str(uuid4()),
                contract_version_id=None, attribution_kind=first["attribution_kind"],
                entry_kind="GMV", business_key="sale:1", amount_minor_units=100,
                currency="TWD", currency_scale_ref="iso4217-minor-unit-2",
                basis={"order": order}, occurred_at="2026-11-28T00:00:00+00:00",
            ))
            assert conn.execute("SELECT count(*) FROM settlement_entry").fetchone() == (1,)
    assert entries[0] == entries[1]
