"""FV1-BILLING-DEV-16：同鍵重播也須符合指定契約的生效時間。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import billing_repository as billing
from db.repository.db import connect, tenant_transaction
from db.repository.errors import IdempotencyConflict, RepositoryError


START = "2026-12-01T00:00:00+08:00"
BEFORE = "2026-11-30T15:59:59.999999Z"
SCALE = "iso4217-minor-unit-2"


def _request(conn, tenant):
    version = str(uuid4())
    with tenant_transaction(conn, tenant):
        billing.create_contract_version(
            conn, tenant_id=tenant, contract_version_id=version, contract_id="replay",
            version=1, terms={"case": 30}, terms_hash=sha256(b'{"case":30}').hexdigest(),
            currency="TWD", currency_scale_ref=SCALE, effective_at=START,
        )
    return dict(
        tenant_id=tenant, fee_id=str(uuid4()), contract_version_id=version,
        business_key="case:effective", request_hash=sha256(b"case:effective").hexdigest(),
        usage_kind="CASE", usage_quantity=1, unit="case", amount_minor_units=30,
        currency="TWD", currency_scale_ref=SCALE, occurred_at=START, evidence={"attempt": 1},
    )


def _record(conn, args, **changes):
    with tenant_transaction(conn, args["tenant_id"]):
        return billing.record_business_fee(conn, **(args | changes))


def _snapshot(conn, tenant):
    with tenant_transaction(conn, tenant):
        rows = conn.execute("SELECT * FROM business_fee_charge").fetchall()
    assert len(rows) == 1
    return rows[0]


def test_only_occurrence_moves_before_contract(conn, tenant_a):
    args = _request(conn, tenant_a)
    first = _record(conn, args)
    assert first["occurred_at"] == datetime.fromisoformat(START)
    original = _snapshot(conn, tenant_a)
    with pytest.raises(RepositoryError, match="contract version unavailable at occurrence time"):
        _record(conn, args, occurred_at=BEFORE)
    assert _snapshot(conn, tenant_a) == original


def test_boundary_and_delayed_replays_preserve_original(conn, tenant_a, tenant_b):
    for tenant in (tenant_a, tenant_b):
        args = _request(conn, tenant)
        first = _record(conn, args)
        assert first["tenant_id"] == tenant
        assert first["id"] == args["fee_id"]
        assert first["evidence"] == {"attempt": 1}
        original = _snapshot(conn, tenant)
        for when in (START, "2026-11-30T16:00:00Z", "2026-11-30T16:00:00.000001Z"):
            assert _record(conn, args, occurred_at=when) == first
        assert _record(conn, args, fee_id=str(uuid4()), occurred_at="2026-12-05T00:00:00Z",
                       evidence={"attempt": 2}) == first
        with pytest.raises(IdempotencyConflict):
            _record(conn, args, amount_minor_units=31, occurred_at=BEFORE)
        assert _snapshot(conn, tenant) == original


def test_early_replay_waits_for_committing_writer(conn, tenant_a, app_database_url):
    args = _request(conn, tenant_a)

    def replay(other):
        with tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL statement_timeout = '10s'")
            return billing.record_business_fee(other, **(args | {"occurred_at": BEFORE}))

    with connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        pid = other.info.backend_pid
        with tenant_transaction(conn, tenant_a):
            first = billing.record_business_fee(conn, **args)
            original = conn.execute("SELECT * FROM business_fee_charge").fetchone()
            future = pool.submit(replay, other)
            deadline = monotonic() + 5
            while monotonic() < deadline and not future.done():
                if conn.execute(
                    """SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))
                       AND EXISTS (SELECT FROM pg_locks WHERE pid=%s
                                   AND locktype='advisory' AND NOT granted)""", (pid, pid),
                ).fetchone()[0]:
                    break
                sleep(0.01)
            else:
                pytest.fail("第二條連線未等待原交易的業務鍵鎖")
        with pytest.raises(RepositoryError, match="contract version unavailable at occurrence time"):
            future.result(timeout=12)
    assert _snapshot(conn, tenant_a) == original
    assert _record(conn, args) == first
