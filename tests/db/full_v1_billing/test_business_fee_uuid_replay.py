"""FV1-BILLING-DEV-9：驗證 record_business_fee 的 UUID 正規化重播、雙連線競爭與租戶隔離。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import billing_repository as billing
from db.repository.db import connect, tenant_transaction
from db.repository.errors import IdempotencyConflict, RepositoryError


START = "2026-12-01T00:00:00+08:00"
OCCURRED = "2026-12-01T08:00:00+08:00"
SCALE = "iso4217-minor-unit-2"


def _contract(conn, tenant: str, *, version: int = 1) -> str:
    version_id = str(uuid4())
    with tenant_transaction(conn, tenant):
        billing.create_contract_version(
            conn,
            tenant_id=tenant,
            contract_version_id=version_id,
            contract_id="enterprise-usage",
            version=version,
            terms={"case": 30 * version},
            terms_hash=sha256(f'{{"case":{30 * version}}}'.encode()).hexdigest(),
            currency="TWD",
            currency_scale_ref=SCALE,
            effective_at=START,
        )
    return version_id


def _fee_args(
    tenant: str,
    contract_version_id: str,
    business_key: str,
    *,
    amount_minor_units: int = 30,
    usage_kind: str = "CASE",
    usage_quantity: int = 1,
    unit: str = "case",
    currency_scale_ref: str = SCALE,
    request_hash: str | None = None,
) -> dict:
    return dict(
        tenant_id=tenant,
        contract_version_id=contract_version_id,
        business_key=business_key,
        request_hash=request_hash or sha256(business_key.encode()).hexdigest(),
        usage_kind=usage_kind,
        usage_quantity=usage_quantity,
        unit=unit,
        amount_minor_units=amount_minor_units,
        currency="TWD",
        currency_scale_ref=currency_scale_ref,
        occurred_at=OCCURRED,
        evidence={"synthetic": True},
    )


def _fees(conn, tenant: str) -> list[tuple]:
    with tenant_transaction(conn, tenant):
        return conn.execute(
            """SELECT tenant_id::text, business_key, id::text,
                      contract_version_id::text, amount_minor_units
               FROM business_fee_charge
               ORDER BY business_key"""
        ).fetchall()


def _wait_for_advisory_lock(conn, other_pid: int, future, *, timeout: float = 5.0) -> bool:
    deadline = monotonic() + timeout
    while monotonic() < deadline and not future.done():
        (blocked,) = conn.execute(
            """SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))
                  AND EXISTS (
                      SELECT 1 FROM pg_locks
                      WHERE pid = %s AND locktype = 'advisory' AND NOT granted
                  )""",
            (other_pid, other_pid),
        ).fetchone()
        if blocked:
            return True
        sleep(0.01)
    return False


def test_replay_with_equivalent_uuid_representations(conn, tenant_a):
    v1 = _contract(conn, tenant_a)
    key = "fee:uuid-replay"
    with tenant_transaction(conn, tenant_a):
        first = billing.record_business_fee(
            conn, fee_id=str(uuid4()), **_fee_args(tenant_a, v1, key, amount_minor_units=30)
        )

    variants = [
        (tenant_a, v1.upper()),
        (tenant_a, v1.replace("-", "")),
        (tenant_a, f"{{{v1}}}"),
        (tenant_a.replace("-", ""), v1.upper()),
        (tenant_a.upper(), v1.replace("-", "")),
        (f"{{{tenant_a}}}", f"{{{v1.upper()}}}"),
    ]
    for alias_tenant, alias_version in variants:
        with tenant_transaction(conn, alias_tenant):
            replay = billing.record_business_fee(
                conn,
                fee_id=str(uuid4()),
                **_fee_args(alias_tenant, alias_version, key, amount_minor_units=30),
            )
            assert replay == first

    assert _fees(conn, tenant_a) == [(tenant_a, key, first["id"], v1, 30)]


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("tenant_form", ["compact", "upper"])
def test_concurrent_same_key_with_equivalent_tenant_uuid(
    conn, app_database_url, tenant_a, rollback, tenant_form
):
    v1 = _contract(conn, tenant_a)
    key = f"fee:race:{tenant_form}:{rollback}"
    alias_tenant = tenant_a.replace("-", "") if tenant_form == "compact" else tenant_a.upper()

    def compete(other):
        with tenant_transaction(other, alias_tenant):
            other.execute("SET LOCAL statement_timeout = '10s'")
            return billing.record_business_fee(
                other,
                fee_id=str(uuid4()),
                **_fee_args(alias_tenant, v1.upper(), key, amount_minor_units=30),
            )

    with connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        other_pid = other.info.backend_pid
        with conn.transaction(force_rollback=rollback), tenant_transaction(conn, tenant_a):
            first = billing.record_business_fee(
                conn, fee_id=str(uuid4()), **_fee_args(tenant_a, v1, key, amount_minor_units=30)
            )
            future = pool.submit(compete, other)
            blocked = _wait_for_advisory_lock(conn, other_pid, future)

        second = future.result(timeout=12)
        assert blocked, "第二條連線未在 advisory lock 上等待第一條交易"

    expected_id = second["id"] if rollback else first["id"]
    if rollback:
        assert second["id"] != first["id"]
    else:
        assert second == first
    assert _fees(conn, tenant_a) == [(tenant_a, key, expected_id, v1, 30)]


def test_concurrent_conflict_raises_idempotency_conflict(conn, app_database_url, tenant_a):
    v1 = _contract(conn, tenant_a)
    key = "fee:race-conflict"
    alias_tenant = tenant_a.replace("-", "")

    def compete(other):
        with tenant_transaction(other, alias_tenant):
            other.execute("SET LOCAL statement_timeout = '10s'")
            return billing.record_business_fee(
                other,
                fee_id=str(uuid4()),
                **_fee_args(alias_tenant, v1, key, amount_minor_units=31),
            )

    with connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        other_pid = other.info.backend_pid
        with conn.transaction(force_rollback=False), tenant_transaction(conn, tenant_a):
            first = billing.record_business_fee(
                conn, fee_id=str(uuid4()), **_fee_args(tenant_a, v1, key, amount_minor_units=30)
            )
            future = pool.submit(compete, other)
            blocked = _wait_for_advisory_lock(conn, other_pid, future)

        with pytest.raises(IdempotencyConflict):
            future.result(timeout=12)
        assert blocked, "第二條連線未在 advisory lock 上等待第一條交易"

    assert _fees(conn, tenant_a) == [(tenant_a, key, first["id"], v1, 30)]


def test_genuine_conflicts_and_tenant_isolation(conn, tenant_a, tenant_b):
    v1 = _contract(conn, tenant_a, version=1)
    v2 = _contract(conn, tenant_a, version=2)
    vb = _contract(conn, tenant_b, version=1)
    shared_key = "shared:key"

    with tenant_transaction(conn, tenant_a):
        fee_a = billing.record_business_fee(
            conn, fee_id=str(uuid4()), **_fee_args(tenant_a, v1, shared_key, amount_minor_units=30)
        )

    conflict_payloads = [
        _fee_args(tenant_a, v2, shared_key, amount_minor_units=30),
        _fee_args(tenant_a, v2.replace("-", ""), shared_key, amount_minor_units=30),
        _fee_args(
            tenant_a,
            v1,
            shared_key,
            amount_minor_units=30,
            request_hash=sha256(b"different-request").hexdigest(),
        ),
        _fee_args(tenant_a, v1, shared_key, amount_minor_units=30, usage_kind="BOOKING"),
        _fee_args(tenant_a, v1, shared_key, amount_minor_units=30, usage_quantity=2),
        _fee_args(tenant_a, v1, shared_key, amount_minor_units=30, unit="order"),
        _fee_args(tenant_a, v1, shared_key, amount_minor_units=31),
        _fee_args(
            tenant_a, v1, shared_key, amount_minor_units=30, currency_scale_ref="iso4217-minor-unit-0"
        ),
    ]
    for payload in conflict_payloads:
        with pytest.raises(IdempotencyConflict), tenant_transaction(conn, tenant_a):
            billing.record_business_fee(conn, fee_id=str(uuid4()), **payload)

    with tenant_transaction(conn, tenant_b):
        fee_b = billing.record_business_fee(
            conn,
            fee_id=str(uuid4()),
            **_fee_args(tenant_b.replace("-", ""), vb.upper(), shared_key, amount_minor_units=45),
        )
    assert fee_b["id"] != fee_a["id"]

    for foreign_version in (vb, vb.replace("-", "")):
        with pytest.raises(IdempotencyConflict), tenant_transaction(conn, tenant_a):
            billing.record_business_fee(
                conn,
                fee_id=str(uuid4()),
                **_fee_args(tenant_a, foreign_version, shared_key, amount_minor_units=30),
            )
        with pytest.raises(RepositoryError), tenant_transaction(conn, tenant_a):
            billing.record_business_fee(
                conn,
                fee_id=str(uuid4()),
                **_fee_args(tenant_a, foreign_version, "cross-tenant:key", amount_minor_units=30),
            )

    assert _fees(conn, tenant_a) == [(tenant_a, shared_key, fee_a["id"], v1, 30)]
    assert _fees(conn, tenant_b) == [(tenant_b, shared_key, fee_b["id"], vb, 45)]
