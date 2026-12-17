"""首次預留的兩個交易必須在首筆尚未提交時交錯。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db, refund_repository
from db.repository.errors import IdempotencyConflict


def _request(tenant, payment, amount):
    return dict(tenant_id=tenant, payment_id=payment, refund_id=str(uuid4()),
                business_key="same-key", amount_minor_units=amount, currency="TWD",
                currency_scale_ref="iso4217-minor-unit-2")


def _check(conn, request, reserved):
    tenant, payment = request["tenant_id"], request["payment_id"]
    with db.tenant_transaction(conn, tenant):
        totals = conn.execute(
            """SELECT captured_amount_minor_units, refunded_amount_minor_units,
                      reserved_amount_minor_units FROM payment
               WHERE tenant_id = %s AND id = %s""", (tenant, payment),
        ).fetchone()
        rows = conn.execute(
            """SELECT id::text, business_key, amount_minor_units, currency,
                      currency_scale_ref, remedy_action_id, state FROM refund
               WHERE tenant_id = %s AND payment_id = %s""", (tenant, payment),
        ).fetchall()
    assert totals == (100, 0, reserved)
    assert rows == ([(request["refund_id"], "same-key", reserved, "TWD",
                      "iso4217-minor-unit-2", None, "RESERVED")] if reserved else [])


def _race(conn, url, first, second, *, rollback=False, conflict=False):
    def reserve(other):
        with db.tenant_transaction(other, second["tenant_id"]):
            other.execute("SET LOCAL statement_timeout = '15s'")
            if conflict:
                # 在交易內捕捉，確認即使呼叫端提交也沒有殘留扣額。
                with pytest.raises(IdempotencyConflict):
                    refund_repository.reserve_refund(other, **second)
                return None
            return refund_repository.reserve_refund(other, **second)

    with db.connect(url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        pid = other.info.backend_pid
        assert pid != conn.info.backend_pid
        with conn.transaction(force_rollback=rollback):
            with db.tenant_transaction(conn, first["tenant_id"]):
                original = refund_repository.reserve_refund(conn, **first)
                pending = pool.submit(reserve, other)
                deadline = monotonic() + 8
                while not conn.execute(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,),
                ).fetchone()[0]:
                    if pending.done():
                        pytest.fail(f"second request finished before release: {pending.result()}")
                    assert monotonic() < deadline, "second request did not wait for first"
                    sleep(0.01)
        return original, pending.result(timeout=20)


@pytest.mark.parametrize("amount", [70, 30])
def test_first_same_key_replays_once(
    app_database_url, conn, tenant_a, case_factory, payment_chain_factory, amount,
):
    payment = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    first = _request(tenant_a, payment, amount)
    second = _request(tenant_a, payment, amount)
    original, replay = _race(conn, app_database_url, first, second)
    assert replay == original
    _check(conn, first, amount)


@pytest.mark.parametrize("field", [
    "payment_id", "amount_minor_units", "currency", "currency_scale_ref", "remedy_action_id",
])
def test_first_same_key_conflict_does_not_reserve_again(
    app_database_url, conn, tenant_a, case_factory, payment_chain_factory, field,
):
    payment = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    other = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    first = _request(tenant_a, payment, 70)
    second = _request(tenant_a, payment, 70)
    second[field] = {
        "payment_id": other, "amount_minor_units": 30, "currency": "USD",
        "currency_scale_ref": "iso4217-minor-unit-0", "remedy_action_id": str(uuid4()),
    }[field]
    _race(conn, app_database_url, first, second, conflict=True)
    _check(conn, first, 70)
    _check(conn, _request(tenant_a, other, 70), 0)


def test_waiter_reserves_after_first_rollback(
    app_database_url, conn, tenant_a, case_factory, payment_chain_factory,
):
    payment = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    first = _request(tenant_a, payment, 70)
    second = _request(tenant_a, payment, 30)
    _, winner = _race(conn, app_database_url, first, second, rollback=True)
    with db.tenant_transaction(conn, tenant_a):
        replay = refund_repository.reserve_refund(conn, **_request(tenant_a, payment, 30))
    assert winner == replay
    _check(conn, second, 30)


def test_same_key_other_tenant_commits_before_first(
    app_database_url, conn, tenant_a, tenant_b, case_factory, payment_chain_factory,
):
    payment_a = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    payment_b = payment_chain_factory(tenant_b, case_factory(tenant_b), 100)["payment_id"]
    first = _request(tenant_a, payment_a, 70)
    second = _request(tenant_b, payment_b, 30)
    with db.tenant_transaction(conn, tenant_a):
        refund_repository.reserve_refund(conn, **first)
        with db.connect(app_database_url) as other, db.tenant_transaction(other, tenant_b):
            other.execute("SET LOCAL lock_timeout = '3s'")
            refund_repository.reserve_refund(other, **second)
    _check(conn, first, 70)
    _check(conn, second, 30)
