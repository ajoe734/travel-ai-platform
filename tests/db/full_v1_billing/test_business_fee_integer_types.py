"""FV1-BILLING-DEV-14：業務費新增與重播須套用相同的整數契約。"""
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest

from db.repository import billing_repository as billing
from db.repository.db import tenant_transaction


@pytest.fixture
def fee(conn, tenant_a):
    version = str(uuid4())
    when = "2026-12-01T00:00:00+08:00"
    scale = "iso4217-minor-unit-2"
    with tenant_transaction(conn, tenant_a):
        billing.create_contract_version(
            conn, tenant_id=tenant_a, contract_version_id=version,
            contract_id="integer-fee", version=1, terms={"case": 1},
            terms_hash=sha256(b'{"case":1}').hexdigest(), currency="TWD",
            currency_scale_ref=scale, effective_at=when,
        )
    return dict(
        tenant_id=tenant_a, contract_version_id=version, business_key="fee:integer",
        request_hash=sha256(b"fee:integer").hexdigest(), usage_kind="CASE",
        usage_quantity=1, unit="case", amount_minor_units=1, currency="TWD",
        currency_scale_ref=scale, occurred_at=when, evidence={"synthetic": True},
    )


def _record(conn, fee):
    return billing.record_business_fee(conn, fee_id=str(uuid4()), **fee)


def _charges(conn, tenant):
    return conn.execute(
        "SELECT * FROM business_fee_charge WHERE tenant_id=%s ORDER BY id", (tenant,)
    ).fetchall()


@pytest.mark.parametrize("field", ["usage_quantity", "amount_minor_units"])
@pytest.mark.parametrize("invalid", [True, False, 1.0, Decimal("1"), "1"])
@pytest.mark.parametrize("replay", [False, True], ids=["new", "replay"])
def test_reject_non_integer_without_changing_charges(conn, tenant_a, fee, field, invalid, replay):
    if field == "amount_minor_units" and invalid is False:
        fee[field] = 0
    with tenant_transaction(conn, tenant_a):
        first = _record(conn, fee) if replay else None
        before = _charges(conn, tenant_a)
        assert len(before) == int(replay)
        with pytest.raises(ValueError, match=field):
            _record(conn, {**fee, field: invalid})
        assert _charges(conn, tenant_a) == before
        if replay:
            assert _record(conn, fee) == first
