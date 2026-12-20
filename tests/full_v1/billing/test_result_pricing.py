from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository.errors import RepositoryError
from services.billing.audit import audit_usage, case_counts
from services.billing.results import contract_at, digest, rate_for
from services.billing.settlement import allocate_refund, split_capture

KIND = "WORK_COMPLETED"
TERMS = {"rates": {KIND: {"unit": "work", "minor_units": 27}}}


@pytest.mark.parametrize("value", [True, 1.0, -1, "0", 2**63, None])
def test_invalid_rate(value):
    with pytest.raises(ValueError):
        rate_for({"rates": {KIND: {"unit": "work", "minor_units": value}}}, KIND)


def test_exclusive_expiry_and_hash():
    conn = Mock()
    at = datetime(2027, 1, 1, tzinfo=timezone.utc)
    terms = dict(TERMS, expires_at=at.isoformat())
    for fingerprint in (digest(terms), "a" * 64):
        conn.execute.return_value.fetchone.return_value = ("v", terms, fingerprint, "TWD", "scale")
        with pytest.raises(RepositoryError):
            contract_at(conn, "t", "c", at)
        if fingerprint == digest(terms):
            assert contract_at(conn, "t", "c", at.replace(year=2026))[0] == "v"
        else:
            with pytest.raises(RepositoryError):
                contract_at(conn, "t", "c", at.replace(year=2026))


def test_audit_rate_quantity_period_and_case_denominator():
    source = str(uuid4())
    key = f"result:{KIND}:{source}"
    at = "2026-12-01T00:00:00+00:00"
    proof = dict(position=1, included=0, terms_hash=digest(TERMS), rate_minor_units=27, source_id=source)
    row = dict(id="a", contract_version_id="v", version=1, terms=TERMS, terms_hash=digest(TERMS),
               evidence=proof, business_key=key, usage_quantity=1, usage_kind=KIND,
               occurred_at=at, effective_at=at, replaced_at=None, currency="TWD",
               currency_scale_ref="s", contract_scale="s", unit="work", amount_minor_units=27,
               request_hash=digest([key, "v", at, proof]))
    details, groups = audit_usage([row, dict(row, id="b", amount_minor_units=28, replaced_at=at)])
    assert details[0]["issues"] == [] and details[0]["source_id"] == source
    assert details[1]["issues"] == ["OUTSIDE_CONTRACT", "AMOUNT"]
    assert groups[0]["quantity"] == "2" and groups[0]["amount_minor_units"] == 55
    cost = dict(case_id="c", cost_kind="MODEL", manual_remediation=False, outcome="SUCCEEDED")
    assert case_counts([cost, cost, dict(cost, cost_kind="HUMAN"), dict(cost, case_id="d")]) == {
        "automatic_success_case_count": 1, "manual_case_count": 1, "other_case_count": 0,
        "cost_case_count": 2}


def test_integer_allocation_balanced_through_full_refund():
    rates = {"PLATFORM_REVENUE": 1137, "CHANNEL_COMMISSION": 791}
    for amount in range(1, 100):
        parts = split_capture(amount, "CHANNEL_CUSTOMER", {"settlement_bps": {"CHANNEL_CUSTOMER": rates}})
        deltas = [allocate_refund(parts, p, 1) for p in range(amount)]
        assert all(sum(d.values()) == 2 and d["GMV"] == 1 for d in deltas)
        assert all(sum(d.get(k, 0) for d in deltas) == v for k, v in parts.items())
        with pytest.raises(RepositoryError):
            allocate_refund(parts, amount, 1)
    with pytest.raises(ValueError):
        split_capture(100, "DIRECT_CUSTOMER", {"settlement_bps": {"DIRECT_CUSTOMER": rates}})
