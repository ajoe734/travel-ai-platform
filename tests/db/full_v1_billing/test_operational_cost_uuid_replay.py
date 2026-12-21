"""FV1-BILLING-DEV-10：以正式成本寫入路徑驗證 UUID 身分與交易鎖。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import billing_repository as billing
from db.repository.db import connect, tenant_transaction
from db.repository.errors import IdempotencyConflict, RepositoryError


def _cost(tenant, case, order=None):
    return dict(
        tenant_id=tenant, case_id=case, order_id=order, business_key="Cost:A",
        request_hash="a" * 64, cost_kind="MODEL", outcome="SUCCEEDED",
        cost_status="ACTUAL", manual_remediation=False, quantity="2", unit="token",
        amount_minor_units=7, currency="TWD", currency_scale_ref="iso4217-TWD",
        provider_usage_ref="Usage:A", occurred_at="2026-12-01T00:00:00Z",
        evidence={"synthetic": True},
    )


def _record(conn, args, **changes):
    with tenant_transaction(conn, args["tenant_id"]):
        return billing.record_operational_cost(conn, cost_id=str(uuid4()), **(args | changes))


def _pending(conn, args):
    return _record(conn, args, cost_status="INCOMPLETE", quantity="2.00",
                   amount_minor_units=None, currency=None, currency_scale_ref=None)


def _rows(conn, tenant):
    with tenant_transaction(conn, tenant):
        return conn.execute(
            "SELECT * FROM operational_cost_record ORDER BY business_key"
        ).fetchall()


@pytest.mark.parametrize("field", ["case_id", "order_id", "no_order"])
@pytest.mark.parametrize("correct", [False, True])
@pytest.mark.parametrize("compact", [False, True], ids=["upper", "compact"])
def test_uuid_replay(conn, tenant_a, case_factory, payment_chain_factory, field, correct, compact):
    case = case_factory(tenant_a)
    order = None if field == "no_order" else payment_chain_factory(tenant_a, case, 100)["order_id"]
    args = _cost(tenant_a, case, order)
    first = _pending(conn, args) if correct else _record(conn, args)
    key = "case_id" if order is None else field
    alias = dict(args, tenant_id=tenant_a.replace("-", ""))
    alias[key] = args[key].replace("-", "") if compact else args[key].upper()
    row = _record(conn, alias)
    if correct:
        assert row["supersedes_cost_id"] == first["id"]
        assert row["business_key"] == "Cost:A:final"
        assert row["cost_status"] == "ACTUAL"
    else:
        assert row == first
    assert _record(conn, args) == _record(conn, alias) == row
    assert len(_rows(conn, tenant_a)) == (2 if correct else 1)


def test_conflicts_preserve_chain(conn, tenant_a, tenant_b, case_factory, payment_chain_factory):
    case = case_factory(tenant_a)
    order = payment_chain_factory(tenant_a, case, 100)["order_id"]
    other = payment_chain_factory(tenant_a, case, 100)["order_id"]
    args = _cost(tenant_a, case, order)
    foreign = _cost(tenant_b, case_factory(tenant_b))
    _record(conn, foreign)
    pending = _pending(conn, args)
    for finalized in (False, True):
        if finalized:
            assert _record(conn, args)["supersedes_cost_id"] == pending["id"]
        before = _rows(conn, tenant_a)
        assert len(before) == (2 if finalized else 1)
        for change in (dict(order_id=other), dict(order_id=None), dict(quantity="3"),
                       dict(request_hash="b" * 64), dict(provider_usage_ref="usage:A"),
                       dict(business_key="cost:A")):
            with pytest.raises(IdempotencyConflict):
                _record(conn, args, **change)
        with pytest.raises(RepositoryError, match="same case"):
            _record(conn, args, case_id=foreign["case_id"])
        if finalized:
            with pytest.raises(IdempotencyConflict):
                _record(conn, args, amount_minor_units=8)
        assert _rows(conn, tenant_a) == before
    assert len(_rows(conn, tenant_b)) == 1


def test_no_order_case_conflict(conn, tenant_a, case_factory):
    args = _cost(tenant_a, case_factory(tenant_a))
    other = case_factory(tenant_a)
    _pending(conn, args)
    before = _rows(conn, tenant_a)
    with pytest.raises(IdempotencyConflict):
        _record(conn, args, case_id=other)
    assert _rows(conn, tenant_a) == before


@pytest.mark.parametrize("provider_only", [False, True], ids=["business", "provider"])
def test_shared_lock(conn, app_database_url, tenant_a, case_factory, provider_only):
    args = _cost(tenant_a, case_factory(tenant_a))
    if not provider_only:
        args["provider_usage_ref"] = None
    alias = dict(args, tenant_id=tenant_a.upper().replace("-", ""))
    if provider_only:
        alias["business_key"] = "Cost:B"

    def compete(other):
        with tenant_transaction(other, alias["tenant_id"]):
            other.execute("SET LOCAL statement_timeout = '10s'")
            return billing.record_operational_cost(other, cost_id=str(uuid4()), **alias)

    with connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        pid = other.info.backend_pid
        with tenant_transaction(conn, tenant_a):
            first = billing.record_operational_cost(conn, cost_id=str(uuid4()), **args)
            future = pool.submit(compete, other)
            deadline = monotonic() + 5
            waiting = None
            while not future.done() and monotonic() < deadline:
                waiting = conn.execute(
                    """SELECT locktype FROM pg_locks WHERE pid=%s AND NOT granted
                       AND pg_backend_pid() = ANY(pg_blocking_pids(pid))""", (pid,)
                ).fetchone()
                if waiting:
                    break
                sleep(0.01)
        if provider_only:
            with pytest.raises(IdempotencyConflict, match="another business key"):
                future.result(timeout=12)
        else:
            assert future.result(timeout=12) == first
        assert waiting == ("advisory",)
    assert len(_rows(conn, tenant_a)) == 1


def test_evidence_session_uuid_replay_and_conflict(conn, tenant_a, case_factory):
    case = case_factory(tenant_a)
    s1, s2 = str(uuid4()), str(uuid4())
    args = _cost(tenant_a, case)
    pending = _record(
        conn, args, cost_status="INCOMPLETE", quantity="2.00",
        amount_minor_units=None, currency=None, currency_scale_ref=None,
        provider_usage_ref=None, evidence={"session_id": s1.upper(), "actual": False},
    )
    assert pending["evidence"]["session_id"] == s1
    assert _record(
        conn, args, cost_status="INCOMPLETE", quantity="2.00",
        amount_minor_units=None, currency=None, currency_scale_ref=None,
        provider_usage_ref=None, evidence={"session_id": s1.replace("-", ""), "actual": False},
    ) == pending

    for bad_ev in ({"session_id": s2}, {}):
        with pytest.raises(IdempotencyConflict):
            _record(
                conn, args, cost_status="INCOMPLETE", quantity="2.00",
                amount_minor_units=None, currency=None, currency_scale_ref=None,
                provider_usage_ref=None, evidence=bad_ev,
            )
        with pytest.raises(IdempotencyConflict):
            _record(conn, args, evidence=bad_ev)
    assert len(_rows(conn, tenant_a)) == 1

    final = _record(conn, args, evidence={"session_id": s1.replace("-", ""), "actual": True})
    assert final["supersedes_cost_id"] == pending["id"]
    assert final["evidence"]["session_id"] == s1
    assert len(_rows(conn, tenant_a)) == 2
    assert _record(conn, args, evidence={"session_id": s1.upper(), "actual": True}) == final
    with pytest.raises(IdempotencyConflict):
        _record(conn, args, evidence={"session_id": s2, "actual": True})
    assert len(_rows(conn, tenant_a)) == 2
