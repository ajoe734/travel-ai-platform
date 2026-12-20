"""使用正式 migration、事件 repository 與 app_role，資料皆為合成。"""
import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from test_export import organization_schema, stores  # noqa: F401

from db.repository import billing_repository as repo, refund_repository, work_repository
from db.repository.db import tenant_transaction
from db.repository.errors import RepositoryError
from services.billing.export import export_json
from services.billing.results import charge_result, digest, record_usage_cost
from services.billing.settlement import settle_capture, settle_refund
from tests.db.full_v1_delivery.test_receipt_replay import _notification, _receipt

AT = "2026-12-01T00:00:00+00:00"
SCALE = "iso4217-minor-unit-2"


def contract(conn, store, version=1):
    terms = {
        "rates": {"WORK_COMPLETED": {"unit": "work", "minor_units": version * 10},
                  "NOTIFICATION_DELIVERED": {"unit": "notification", "minor_units": 3, "included": 1}},
        "settlement_bps": {"CHANNEL_CUSTOMER": {"PLATFORM_REVENUE": 1200, "CHANNEL_COMMISSION": 700}},
    }
    return repo.create_contract_version(
        conn, tenant_id=store, contract_version_id=str(uuid4()), contract_id="plan", version=version,
        terms=terms, terms_hash=digest(terms), currency="TWD", currency_scale_ref=SCALE,
        effective_at=AT if version == 2 else "2000-01-01T00:00:00Z")


def test_work_fee_and_cost_export(conn, stores):
    manager, north, south, _ = stores
    store = north["store"]
    work = north["work"]
    scope = manager.switch(store)
    args = dict(contract_id="plan", kind="WORK_COMPLETED", source_id=work)
    with manager.command(scope) as ctx:
        conn = ctx.conn
        contract(conn, store)
        version = contract(conn, store, 2)
        with pytest.raises(RepositoryError):
            charge_result(conn, **args)
        proof = str(uuid4())
        work_repository.create_completion_evidence(
            conn, tenant_id=store, work_id=work, evidence_id=proof, environment="MOCK",
            evidence_type="SUPPLIER_BOOKING_CONFIRMATION", observed_at=AT, verified_at=AT,
            external_ref="synthetic", verifier_version="v1")
        record = {"evidence_refs": [{"tenant_id": store, "id": proof}], "completed_at": AT,
                  "completion_contract_version": "v1", "verifier_version": "v1"}
        work_repository.update_work_status(conn, tenant_id=store, work_id=work, expected_revision=1,
                                           new_status="COMPLETED", completion_record=record)
        work_repository.append_work_event(
            conn, tenant_id=store, work_id=work, event_type="work.completed", schema_version="1.0",
            payload={"completion_record": record}, occurred_at=AT)
        fee = charge_result(conn, **args)
        assert fee["contract_version_id"] == version["id"]
        cost = dict(work_id=work, usage_id=str(uuid4()), cost_kind="MODEL", quantity=4, unit="token",
                    observed_at=datetime.fromisoformat(AT), manual_remediation=True)
        pending = record_usage_cost(conn, **cost)
    with tenant_transaction(conn, store), pytest.raises(RepositoryError, match="尚無已完成工作"):
        charge_result(conn, **args)
    with manager.command(scope) as ctx:
        conn = ctx.conn
        assert charge_result(conn, **dict(args, source_id=work.upper())) == fee
        final = record_usage_cost(conn, **cost, amount_minor_units=6, currency="USD",
                                  currency_scale_ref="usd-2", provider_usage_ref="secret-provider")
        assert final["supersedes_cost_id"] == pending["id"]
    # baseline 兩店各有一筆 now() 的舊費用，不能依 UUID 排序或固定日期排除它。
    cutoff = datetime.max.replace(tzinfo=timezone.utc)
    data = json.loads(export_json(manager, scope, before=cutoff))
    assert sorted(row["id"] for row in data["fees"]) == sorted([north["fee"], fee["id"]])
    detail = next(row for row in data["fees"] if row["id"] == fee["id"])
    assert detail["issues"] == []
    assert detail["source_id"] == work
    usage, = (row for row in data["usage"] if row["contract_version_id"] == version["id"])
    assert usage["source_ids"] == [fee["id"]]
    assert usage["amount_minor_units"] == "20"
    assert data["automation"]["automatic_success_case_count"] == 0
    usd, = (row for row in data["groups"] if row["currency"] == "USD")
    assert usd["metrics"]["AI_COST"]["amount_minor_units"] == "6"
    other = json.loads(export_json(manager, manager.switch(south["store"]), before=cutoff))
    assert [row["id"] for row in other["fees"]] == [south["fee"]]
    assert not other["costs"]


def test_delivery_requires_confirmed_receipt(conn, tenant_a, tenant_b, case_factory, work_factory):
    work = work_factory(tenant_a, case_factory(tenant_a))
    notification, (attempt,) = _notification(conn, tenant_a, work)
    args = dict(contract_id="plan", kind="NOTIFICATION_DELIVERED", source_id=notification)
    _receipt(conn, tenant_a, notification, attempt, "ACCEPTED")
    with tenant_transaction(conn, tenant_a):
        contract(conn, tenant_a)
        with pytest.raises(RepositoryError):
            charge_result(conn, **args)
    _receipt(conn, tenant_a, notification, attempt, "DELIVERED")
    with tenant_transaction(conn, tenant_a):
        first = charge_result(conn, **args)
        assert first["amount_minor_units"] == 0
    second, (other,) = _notification(conn, tenant_a, work)
    _receipt(conn, tenant_a, second, other, "DELIVERED")
    with tenant_transaction(conn, tenant_a):
        assert charge_result(conn, **dict(args, source_id=second))["amount_minor_units"] == 3
    _receipt(conn, tenant_a, notification, attempt, "DELIVERED")
    with tenant_transaction(conn, tenant_a):
        assert charge_result(conn, **args) == first
    with tenant_transaction(conn, tenant_b), pytest.raises(ValueError, match="missing original result"):
        charge_result(conn, **args)


def test_capture_and_partial_refunds(conn, tenant_a, payment_chain_factory, case_factory):
    chain = payment_chain_factory(tenant_a, case_factory(tenant_a), 101)
    payment = chain["payment_id"]
    with tenant_transaction(conn, tenant_a):
        contract(conn, tenant_a)
        repo.record_order_attribution(
            conn, tenant_id=tenant_a, order_id=chain["order_id"], attribution_kind="CHANNEL_CUSTOMER",
            source_channel="partner", source_customer_ref=None, evidence={"source": "booking"}, attributed_at=AT)
        entries = settle_capture(conn, payment_id=payment, contract_id="plan")
        assert settle_capture(conn, payment_id=payment, contract_id="plan") == entries
        assert {r["entry_kind"]: r["amount_minor_units"] for r in entries} == {
            "GMV": 101, "PLATFORM_REVENUE": 12, "CHANNEL_COMMISSION": 7, "SUPPLIER_PAYABLE": 82}
    adjustments = {}
    for amount in (19, 82):
        refund = str(uuid4())
        with tenant_transaction(conn, tenant_a):
            refund_repository.reserve_refund(
                conn, tenant_id=tenant_a, payment_id=payment, refund_id=refund, business_key=refund,
                amount_minor_units=amount, currency="TWD", currency_scale_ref=SCALE)
            with pytest.raises(RepositoryError):
                settle_refund(conn, refund_id=refund)
            refund_repository.mark_refund_succeeded(
                conn, tenant_id=tenant_a, refund_id=refund, provider_refund_id=refund,
                source_revision="v1", evidence={"formal_status": "SUCCEEDED"})
            adjustments[refund] = settle_refund(conn, refund_id=refund)
            assert sum(r["amount_minor_units"] for r in adjustments[refund]) == -2 * amount
    with tenant_transaction(conn, tenant_a):
        for refund, original in adjustments.items():
            assert settle_refund(conn, refund_id=refund) == original
    for row in entries:
        assert row["amount_minor_units"] == -sum(
            r["amount_minor_units"] for rows in adjustments.values() for r in rows if r["reversal_of"] == row["id"])
