"""對照同一批合成成本的期間彙總與據點匯出。"""
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from test_export import CUT, END, START, organization_schema, stores  # noqa: F401

from db.repository import billing_repository as billing
from services.billing.export import export_json


def _record(manager, scope, store, pending, *, correction=None):
    actual = correction is not None
    cost_id = str(uuid4()) if actual else pending
    with manager.command(scope) as ctx:
        billing.record_operational_cost(
            ctx.conn, tenant_id=ctx.tenant, case_id=store["case"], order_id=None,
            business_key="secret-usage", request_hash="a" * 64, cost_kind="MODEL",
            outcome="SUCCEEDED", manual_remediation=False, unit="token", evidence={},
            cost_id=cost_id, cost_status="ACTUAL" if actual else "INCOMPLETE",
            quantity="2" if actual else "2.00", amount_minor_units=7 if actual else None,
            currency="TWD" if actual else None, currency_scale_ref="iso4217-TWD" if actual else None,
            provider_usage_ref="secret-provider" if actual else None,
            occurred_at=correction.isoformat() if actual else START)
    return cost_id


def _snapshot(manager, scope, before):
    with manager.command(scope) as ctx:
        summary = billing.cost_summary_by_outcome(
            ctx.conn, tenant_id=ctx.tenant, period_start=START, period_end=before.isoformat())
    return summary, json.loads(export_json(manager, scope, before=before))


def _check(snapshot, pending, final=None):
    summary, report = snapshot
    group = next(group for group in report["groups"]
                 if (group["currency"], group["currency_scale_ref"]) == ("TWD", "iso4217-TWD"))
    metric = group["metrics"]["AI_COST"]
    assert report["missing_ids"] == ([] if final else [pending])
    assert report["missing_count"] == (0 if final else 1)
    assert metric["amount_minor_units"] == ("7" if final else None)
    assert metric["source_ids"] == ([final] if final else [])
    assert metric["supersedes"] == ({final: pending} if final else {})
    assert summary["by_outcome"] == [{
        "outcome": "SUCCEEDED", "cost_status": "ACTUAL" if final else "INCOMPLETE",
        "currency": "TWD" if final else None, "amount_minor_units": 7 if final else None,
        "currency_scale_ref": "iso4217-TWD" if final else None, "record_count": 1,
    }]
    assert summary["automatic_success_case_count"] == 1


@pytest.mark.parametrize("offset", [-1, 0, 1], ids=["before", "at", "after"])
def test_correction_cutoff(stores, offset):
    manager, north, _, _ = stores
    scope = manager.switch(north["store"])
    pending = _record(manager, scope, north, str(uuid4()))
    old = _snapshot(manager, scope, CUT)
    _check(old, pending)
    final = _record(manager, scope, north, pending, correction=CUT + timedelta(microseconds=offset))
    current = _snapshot(manager, scope, CUT)
    if offset >= 0:
        assert current == old
    _check(current, pending, final if offset < 0 else None)
    _check(_snapshot(manager, scope, END), pending, final)


def test_other_tenant_correction_with_same_cost_id(stores):
    manager, north, south, _ = stores
    scope = manager.switch(north["store"])
    pending = _record(manager, scope, north, str(uuid4()))
    old = _snapshot(manager, scope, CUT)
    _check(old, pending)
    other = manager.switch(south["store"])
    _record(manager, other, south, pending)
    final = _record(manager, other, south, pending, correction=CUT - timedelta(seconds=1))
    _check(_snapshot(manager, other, CUT), pending, final)
    assert _snapshot(manager, manager.switch(north["store"]), CUT) == old
