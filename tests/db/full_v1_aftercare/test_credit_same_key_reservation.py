"""以兩條 app_role 連線驗證 Credit 預留的首次競爭。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import credit_repository, db
from db.repository.errors import IdempotencyConflict, InsufficientCreditBalance
from tests.db.test_credit_remedy import _account, _grant


@pytest.fixture
def request_for(conn, case_factory, payment_chain_factory):
    def make(tenant, amount):
        account = _account(conn, tenant)
        grant = _grant(conn, tenant, account, amount=100, key=str(uuid4()))
        order = payment_chain_factory(tenant, case_factory(tenant), 100)["order_id"]
        return dict(tenant_id=tenant, reservation_id=str(uuid4()), account_id=account,
                    grant_id=grant["id"], order_id=order, operation_key="same-key",
                    amount_minor_units=amount, currency="TWD")
    return make


def _race(conn, url, first, second, *, rollback=False, error=None):
    def reserve(other):
        with db.tenant_transaction(other, second["tenant_id"]):
            other.execute("SET LOCAL statement_timeout = '15s'")
            if error is None:
                return credit_repository.reserve_credit_usage(other, **second)
            with pytest.raises(error):
                credit_repository.reserve_credit_usage(other, **second)
            # 在同一外層交易中繼續查詢並正常提交。
            assert other.execute("SELECT 1").fetchone() == (1,)

    with db.connect(url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        pid = other.info.backend_pid
        assert pid != conn.info.backend_pid
        with conn.transaction(force_rollback=rollback):
            with db.tenant_transaction(conn, first["tenant_id"]):
                original = credit_repository.reserve_credit_usage(conn, **first)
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


def _check(conn, winner):
    tenant = winner["tenant_id"]
    with db.tenant_transaction(conn, tenant):
        rows = conn.execute(
            """SELECT id::text, account_id::text, grant_id::text, order_id::text,
                      redeem_operation_key, amount_minor_units, currency, state
                 FROM credit_usage_reservation WHERE tenant_id = %s""", (tenant,),
        ).fetchall()
        assert rows == [(winner["reservation_id"], winner["account_id"], str(winner["grant_id"]),
                         str(winner["order_id"]), winner["operation_key"],
                         winner["amount_minor_units"], "TWD", "HELD")]
        # 以正式預留路徑探測餘額上下界，測完回滾探測列。
        remaining = 100 - winner["amount_minor_units"]
        probe = dict(winner, operation_key="probe", reservation_id=str(uuid4()))
        with conn.transaction(force_rollback=True):
            with pytest.raises(InsufficientCreditBalance):
                credit_repository.reserve_credit_usage(conn, **dict(probe, amount_minor_units=remaining + 1))
            if remaining:
                credit_repository.reserve_credit_usage(conn, **dict(probe, amount_minor_units=remaining))


@pytest.mark.parametrize("amount", [100, 30])
def test_same_key_replays_once(conn, app_database_url, tenant_a, request_for, amount):
    first = request_for(tenant_a, amount)
    second = dict(first, reservation_id=str(uuid4()))
    original, replay = _race(conn, app_database_url, first, second)
    assert str(original["id"]) == first["reservation_id"]
    assert replay == original
    _check(conn, first)


@pytest.mark.parametrize("field", ["account_id", "grant_id", "order_id", "amount_minor_units", "currency"])
def test_same_key_conflict(conn, app_database_url, tenant_a, request_for, field):
    first = request_for(tenant_a, 70)
    alternate = request_for(tenant_a, 30)
    second = dict(first, reservation_id=str(uuid4()))
    second[field] = "USD" if field == "currency" else alternate[field]
    _race(conn, app_database_url, first, second, error=IdempotencyConflict)
    _check(conn, first)


def test_first_rollback(conn, app_database_url, tenant_a, request_for):
    first = request_for(tenant_a, 100)
    second = dict(first, reservation_id=str(uuid4()), amount_minor_units=30)
    _, winner = _race(conn, app_database_url, first, second, rollback=True)
    assert str(winner["id"]) == second["reservation_id"]
    with db.tenant_transaction(conn, tenant_a):
        assert credit_repository.reserve_credit_usage(
            conn, **dict(second, reservation_id=str(uuid4()))
        ) == winner
    _check(conn, second)


def test_different_keys_cannot_overspend(conn, app_database_url, tenant_a, request_for):
    first = request_for(tenant_a, 60)
    second = dict(first, reservation_id=str(uuid4()), operation_key="other-key")
    _race(conn, app_database_url, first, second, error=InsufficientCreditBalance)
    _check(conn, first)


def test_same_key_other_tenant_commits_first(conn, app_database_url, tenant_a, tenant_b, request_for):
    first = request_for(tenant_a, 100)
    second = request_for(tenant_b, 30)
    with db.tenant_transaction(conn, tenant_a):
        credit_repository.reserve_credit_usage(conn, **first)
        with db.connect(app_database_url) as other, db.tenant_transaction(other, tenant_b):
            other.execute("SET LOCAL lock_timeout = '3s'")
            credit_repository.reserve_credit_usage(other, **second)
    _check(conn, first)
    _check(conn, second)
