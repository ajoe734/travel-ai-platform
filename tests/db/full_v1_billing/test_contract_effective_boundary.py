"""以正式契約快照及已提交的業務費核對生效邊界。"""
from datetime import datetime
from hashlib import sha256
from uuid import uuid4

import pytest

from db.repository import billing_repository as billing
from db.repository.db import tenant_transaction
from db.repository.errors import IdempotencyConflict, RepositoryError


START = "2026-12-01T00:00:00+08:00"
UTC_START = "2026-11-30T16:00:00Z"
BEFORE = "2026-11-30T15:59:59.999999Z"
AFTER = "2026-11-30T16:00:00.000001Z"
SCALE = "iso4217-minor-unit-2"


def _contract(conn, tenant, version=1, start=START):
    version_id = str(uuid4())
    with tenant_transaction(conn, tenant):
        billing.create_contract_version(
            conn, tenant_id=tenant, contract_version_id=version_id, contract_id="boundary",
            version=version, terms={"case": 30}, terms_hash=sha256(b'{"case":30}').hexdigest(),
            currency="TWD", currency_scale_ref=SCALE, effective_at=start,
        )
    return version_id


def _charge(conn, tenant, version_id, key, when, amount=30):
    return billing.record_business_fee(
        conn, tenant_id=tenant, fee_id=str(uuid4()), contract_version_id=version_id,
        business_key=key, request_hash=sha256(key.encode()).hexdigest(), usage_kind="CASE",
        usage_quantity=1, unit="case", amount_minor_units=amount, currency="TWD",
        currency_scale_ref=SCALE, occurred_at=when, evidence={"synthetic": True},
    )


def _fees(conn, tenant):
    with tenant_transaction(conn, tenant):
        return conn.execute(
            """SELECT tenant_id::text, business_key, id::text, contract_version_id::text,
                      occurred_at, amount_minor_units
               FROM business_fee_charge ORDER BY business_key"""
        ).fetchall()


def test_before_effective_at_does_not_reserve_key(conn, tenant_a):
    version = _contract(conn, tenant_a)
    with tenant_transaction(conn, tenant_a):
        with pytest.raises(RepositoryError):
            _charge(conn, tenant_a, version, "early", BEFORE)
    assert _fees(conn, tenant_a) == []
    with tenant_transaction(conn, tenant_a):
        fee = _charge(conn, tenant_a, version, "early", START)
    assert _fees(conn, tenant_a) == [
        (tenant_a, "early", fee["id"], version, datetime.fromisoformat(START), 30)
    ]


@pytest.mark.parametrize("when", [START, UTC_START, AFTER])
def test_effective_instant_inclusive(conn, tenant_a, when):
    version = _contract(conn, tenant_a)
    with tenant_transaction(conn, tenant_a):
        fee = _charge(conn, tenant_a, version, "valid", when)
    assert _fees(conn, tenant_a) == [
        (tenant_a, "valid", fee["id"], version, datetime.fromisoformat(when), 30)
    ]


def test_history_and_conflicts_after_next_version(conn, tenant_a):
    original = _contract(conn, tenant_a)
    with tenant_transaction(conn, tenant_a):
        fee = _charge(conn, tenant_a, original, "history", START)
    later = _contract(conn, tenant_a, 2, AFTER)
    with tenant_transaction(conn, tenant_a):
        assert _charge(conn, tenant_a, original, "history", UTC_START) == fee
        with pytest.raises(IdempotencyConflict):
            _charge(conn, tenant_a, later, "history", START)
        with pytest.raises(IdempotencyConflict):
            _charge(conn, tenant_a, original, "history", START, amount=31)
        with pytest.raises(RepositoryError):
            _charge(conn, tenant_a, later, "premature", START)
        next_fee = _charge(conn, tenant_a, later, "next", AFTER)
    assert _fees(conn, tenant_a) == [
        (tenant_a, "history", fee["id"], original, datetime.fromisoformat(START), 30),
        (tenant_a, "next", next_fee["id"], later, datetime.fromisoformat(AFTER), 30),
    ]


def test_foreign_or_unknown_version_has_no_effect(conn, tenant_a, tenant_b):
    foreign = _contract(conn, tenant_b)
    with tenant_transaction(conn, tenant_a):
        for version in (foreign, str(uuid4())):
            with pytest.raises(RepositoryError):
                _charge(conn, tenant_a, version, "invalid", START)
    assert _fees(conn, tenant_a) == []
    assert _fees(conn, tenant_b) == []
