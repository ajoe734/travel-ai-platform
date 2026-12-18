"""以兩條 app_role 連線驗證首次同鍵發放和可用餘額。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import credit_repository, db
from db.repository.errors import IdempotencyConflict, InsufficientCreditBalance
from tests.db.test_credit_remedy import _account


def _request(conn, tenant):
    return dict(tenant_id=tenant, account_id=_account(conn, tenant), remedy_action_id=None,
                grant_id=str(uuid4()), ledger_entry_id=str(uuid4()), operation_key="issue:同鍵",
                amount_minor_units=100, currency="TWD", terms_version="v1", scope={"channel": "DIRECT"},
                valid_from="2000-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z",
                evidence={"environment": "MOCK"})


def _retry(first, **changes):
    return dict(first, tenant_id=first["tenant_id"].upper(), grant_id=str(uuid4()),
                ledger_entry_id=str(uuid4()), **changes)


def _race(conn, url, first, second, *, rollback=False, conflict=False):
    def issue(other):
        with db.tenant_transaction(other, second["tenant_id"]):
            other.execute("SET LOCAL statement_timeout = '15s'")
            if not conflict:
                return credit_repository.issue_credit_grant(other, **second)
            with pytest.raises(IdempotencyConflict):
                credit_repository.issue_credit_grant(other, **second)
            assert other.execute("SELECT 1").fetchone() == (1,)

    with db.connect(url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        pid = other.info.backend_pid
        assert pid != conn.info.backend_pid
        with conn.transaction(force_rollback=rollback):
            with db.tenant_transaction(conn, first["tenant_id"]):
                original = credit_repository.issue_credit_grant(conn, **first)
                pending = pool.submit(issue, other)
                deadline = monotonic() + 8
                while not conn.execute(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,),
                ).fetchone()[0]:
                    if pending.done():
                        pytest.fail(f"second request finished before release: {pending.result()}")
                    assert monotonic() < deadline, "second request did not wait for first"
                    sleep(0.01)
        return original, pending.result(timeout=20)


@pytest.fixture
def check_issue(conn, case_factory, payment_chain_factory):
    def check(winner):
        tenant = winner["tenant_id"].lower()
        amount = winner["amount_minor_units"]
        account, grant, key = winner["account_id"], winner["grant_id"], winner["operation_key"]
        order = payment_chain_factory(tenant, case_factory(tenant), amount)["order_id"]
        with db.tenant_transaction(conn, tenant):
            assert conn.execute(
                """SELECT id::text, account_id::text, grant_operation_key, issued_amount_minor_units,
                          currency, terms_version, scope, state FROM credit_grant WHERE tenant_id = %s""",
                (tenant,),
            ).fetchall() == [(grant, account, key, amount, "TWD", winner["terms_version"], winner["scope"], "ACTIVE")]
            assert conn.execute(
                """SELECT id::text, account_id::text, grant_id::text, entry_type, amount_minor_units,
                          currency, business_key FROM credit_ledger_entry WHERE tenant_id = %s""",
                (tenant,),
            ).fetchall() == [(winner["ledger_entry_id"], account, grant, "ISSUE", amount, "TWD", f"issue:{key}")]
            probe = dict(tenant_id=tenant, account_id=account, grant_id=grant, order_id=order,
                         reservation_id=str(uuid4()), operation_key="probe", currency="TWD")
            with conn.transaction(force_rollback=True):
                with pytest.raises(InsufficientCreditBalance):
                    credit_repository.reserve_credit_usage(conn, **probe, amount_minor_units=amount + 1)
                credit_repository.reserve_credit_usage(conn, **probe, amount_minor_units=amount)
    return check


def test_same_key_replays_once(conn, app_database_url, tenant_a, check_issue):
    first = _request(conn, tenant_a)
    original, replay = _race(conn, app_database_url, first, _retry(first))
    assert str(original["id"]) == first["grant_id"]
    assert replay == original
    check_issue(first)


@pytest.mark.parametrize("field,value", [
    ("account_id", None), ("amount_minor_units", 30), ("currency", "USD"),
    ("terms_version", "v2"), ("scope", {"channel": "OTA"}),
    ("valid_from", "2001-01-01T00:00:00Z"), ("expires_at", "2099-01-01T00:00:00Z"),
    ("remedy_action_id", str(uuid4())),
])
def test_same_key_conflict(conn, app_database_url, tenant_a, check_issue, field, value):
    first = _request(conn, tenant_a)
    second = _retry(first, **{field: _account(conn, tenant_a) if field == "account_id" else value})
    _race(conn, app_database_url, first, second, conflict=True)
    check_issue(first)


def test_first_rollback(conn, app_database_url, tenant_a, check_issue):
    first = _request(conn, tenant_a)
    second = _retry(first, amount_minor_units=30)
    _, winner = _race(conn, app_database_url, first, second, rollback=True)
    assert str(winner["id"]) == second["grant_id"]
    check_issue(second)


def test_same_key_other_tenant_commits_first(conn, app_database_url, tenant_a, tenant_b, check_issue):
    first = _request(conn, tenant_a)
    second = dict(_request(conn, tenant_b), amount_minor_units=30)
    with db.tenant_transaction(conn, tenant_a):
        credit_repository.issue_credit_grant(conn, **first)
        with db.connect(app_database_url) as other, db.tenant_transaction(other, tenant_b):
            other.execute("SET LOCAL lock_timeout = '3s'")
            credit_repository.issue_credit_grant(other, **second)
    check_issue(first)
    check_issue(second)
