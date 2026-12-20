"""以已驗證的合成來源覆蓋政策、價差與不可重送的結果判定。"""
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from services.aftercare.decision import authorize, evaluate, observe
from services.authorization.canonical_json import payload_hash

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
START = "2026-12-01T00:00:00Z"
END = "2026-12-21T00:00:00Z"


@pytest.fixture
def trip():
    order = dict(order_id="order", tenant_id="tenant", revision=2, quote_hash="original",
                 currency="TWD", status="CONFIRMED", total="100", scale="v1",
                 payment=dict(transaction="tx", collector="channel", captured=100, refunded=20, reserved=30))
    source = dict(segment="ride", segments=["ride", "hotel"], impacts={"hotel": "入住延後一小時"},
        account="channel", order_id="order", tenant_id="tenant", order_revision=2, quote_hash="original",
        owner="operations", item="item", evidence="ref", policy_version="v1", operation="RESCHEDULE",
        conflict=False, enabled=True, expires_at=END, ticket=dict(state="PARTIAL", allowed=["RESCHEDULE",
        "CANCEL", "REFUND", "RESEND"], issuer_evidence="issuer", refundable=40, issued=True, voucher_ref="voucher"),
        available=True, new_price=110, original_price=80, fee=10, new_slot="slot", amount=40, limit=30,
        connector=str(uuid4()), route=order["payment"], balance_reconciled=True, cap_enforced=True,
        available_balance=50)
    return order, source


def test_difference_and_approval(trip):
    order, source = trip
    plan = evaluate(order, "RESCHEDULE", source, NOW)
    assert plan["difference"] == "40" and plan["decision"]["discretionary"] == "10"
    proof = dict(kind="CUSTOMER", hash=payload_hash(plan), issued_at=START, expires_at=END,
                 accepted=True, revoked=False, ref="proof")
    with pytest.raises(ValueError):
        authorize(plan, proof, None, NOW)
    approval = dict(proof, kind="MERCHANT")
    assert authorize(plan, proof, approval, NOW) == proof["hash"]
    for bad in [dict(approval, revoked=True), dict(approval, expires_at=START), dict(approval, hash="old")]:
        with pytest.raises(ValueError):
            authorize(plan, proof, bad, NOW)
    source["policy_version"] = "v2"
    with pytest.raises(ValueError):
        authorize(plan, proof, approval, NOW)
    conflict = evaluate(order, "CANCEL", dict(source, operation="CANCEL", conflict=True), NOW)
    assert conflict["decision"]["discretionary"] == "40"


@pytest.mark.parametrize("changes", [
    {"tenant_id": "other"}, {"order_revision": 3}, {"expires_at": START}, {"available": False},
    {"amount": True}, {"fee": 10.0}, {"amount": 39}, {"impacts": {}}, {"enabled": False},
])
def test_invalid_change(trip, changes):
    order, source = trip
    with pytest.raises(ValueError):
        evaluate(order, "RESCHEDULE", dict(source, **changes), NOW)


def test_refund_requires_authoritative_remaining_and_issuer(trip):
    order, source = trip
    source.update(operation="REFUND", limit=40)
    assert evaluate(order, "REFUND", source, NOW)["decision"] is None
    for change in [dict(account="platform"), dict(available_balance=39), dict(cap_enforced=False),
                   dict(balance_reconciled=False), dict(ticket=dict(source["ticket"], state="USED", allowed=[])),
                   dict(ticket=dict(source["ticket"], refundable=39)), dict(amount=51,
                   ticket=dict(source["ticket"], refundable=100), available_balance=100)]:
        with pytest.raises(ValueError):
            evaluate(order, "REFUND", dict(source, **change), NOW)


def test_no_reissue_or_marketing(trip):
    order, source = trip
    source.update(operation="RESEND", purpose="SERVICE", content_ref="voucher", channel="channel",
                  due_at=START, amount=0, fee=0)
    assert evaluate(order, "RESEND", source, NOW)["source"]["content_ref"] == "voucher"
    for change in [dict(purpose="MARKETING"), dict(content_ref="other"), dict(due_at=END),
                   dict(ticket=dict(source["ticket"], issued=False))]:
        with pytest.raises(ValueError):
            evaluate(order, "RESEND", dict(source, **change), NOW)


def test_receipt_binding(trip):
    order, source = trip
    cmd = dict(key="original", hash="hash", operation="REFUND", plan=dict(order=order, source=source))
    receipt = dict(key="original", hash="hash", amount="40", currency="TWD", scale="v1",
        payment=order["payment"], connector=source["connector"], state="SUCCEEDED", verified=True,
        provider_id="refund", revision="r2", occurred_at=START, evidence="verified")
    assert observe(cmd, receipt) == "SUCCEEDED"
    assert observe(cmd, dict(receipt, state="ACCEPTED")) == "PENDING"
    for changes in [dict(amount="41"), dict(connector="wrong"), dict(payment={}), dict(hash="old"),
                    dict(verified=False), dict(state="FAILED"), dict(occurred_at="invalid")]:
        assert observe(cmd, dict(receipt, **changes)) == "UNKNOWN"
    assert observe(dict(cmd, operation="RESEND"), receipt) == "PENDING"


def test_multisegment_price_exceeds_order(trip):
    order, source = trip
    for price in (10, 120):
        with pytest.raises(ValueError, match="原成交"):
            evaluate(order, "RESCHEDULE", dict(source, original_price=150, new_price=price,
                     amount=150-price, fee=0), NOW)


def test_missing_no_effect_key():
    from unittest.mock import Mock
    from db.repository.refund_repository import confirm_refund_without_effect

    conn = Mock(spec=["execute"])
    with pytest.raises(ValueError):
        confirm_refund_without_effect(conn, tenant_id="tenant", refund_id="id",
            evidence=dict(verified=True, no_effect=True, state="FAILED", evidence="receipt"))
    conn.execute.assert_not_called()
