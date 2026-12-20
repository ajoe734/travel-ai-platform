"""從正式寫入與據點對帳入口核對補正的時間邊界。"""
from datetime import timedelta, timezone
from uuid import uuid4

import pytest
from test_export import CUT, END, organization_schema, stores  # noqa: F401

from db.repository import billing_repository as billing
from services.billing.export import read_details

SECOND = timedelta(seconds=1)
TAIPEI = timezone(timedelta(hours=8))


def _record(manager, scope, store, when, *, actual=False):
    with manager.command(scope) as ctx:
        return billing.record_operational_cost(
            ctx.conn, tenant_id=ctx.tenant, case_id=store["case"], order_id=None,
            business_key="usage", request_hash="a" * 64, cost_kind="MODEL",
            outcome="SUCCEEDED", manual_remediation=False, quantity="2", unit="token",
            cost_id=str(uuid4()), cost_status="ACTUAL" if actual else "INCOMPLETE",
            amount_minor_units=7 if actual else None, currency="TWD" if actual else None,
            currency_scale_ref="iso4217-TWD" if actual else None,
            provider_usage_ref="provider" if actual else None,
            occurred_at=when.isoformat(), evidence={"actual": actual})


def _rows(manager, scope):
    with manager.command(scope) as ctx:
        return dict(ctx.conn.execute(
            "SELECT business_key, to_jsonb(c) FROM operational_cost_record c WHERE tenant_id=%s",
            (ctx.tenant,),
        ).fetchall())


def _check(manager, scope, before, pending=None, final=None):
    report = read_details(manager, scope, before=before)
    assert {row["id"] for row in report["costs"]} == {i for i in (pending, final) if i}
    missing = [pending] if pending and not final else []
    assert report["missing_ids"] == missing
    assert report["missing_count"] == len(missing)
    group = next(g for g in report["groups"] if g["currency"] == "TWD")
    metric = group["metrics"]["AI_COST"]
    assert metric["known_minor_units"] == metric["amount_minor_units"] == ("7" if final else None)
    assert metric["source_ids"] == ([final] if final else [])
    assert metric["supersedes"] == ({final: pending} if final else {})


def test_early_correction_preserves_cutoff_and_other_tenant(stores):
    manager, north, south, _ = stores
    scope = manager.switch(north["store"])
    pending = _record(manager, scope, north, CUT)["id"]
    original = _rows(manager, scope)
    assert set(original) == {"usage"}
    middle = CUT - SECOND / 2
    try:
        _record(manager, scope, north, CUT - SECOND, actual=True)
    except billing.RepositoryError as exc:
        assert "precedes" in str(exc)
    else:
        # 舊版會在此讀到只有補正、沒有原列的快照。
        read_details(manager, scope, before=middle)
        pytest.fail("accepted an early correction")
    assert _rows(manager, scope) == original
    _check(manager, scope, middle)
    _check(manager, scope, CUT)
    _check(manager, scope, END, pending)

    other = manager.switch(south["store"])
    other_id = _record(manager, other, south, CUT - 2 * SECOND)["id"]
    final = _record(manager, other, south, CUT - SECOND, actual=True)
    _check(manager, other, middle, other_id, final["id"])
    scope = manager.switch(north["store"])
    assert _rows(manager, scope) == original
    _check(manager, scope, END, pending)
    fixed = _record(manager, scope, north, CUT, actual=True)
    _check(manager, scope, END, pending, fixed["id"])


@pytest.mark.parametrize("offset", [0, 1])
def test_correction_boundary_and_replay(stores, offset):
    manager, north, _, _ = stores
    scope = manager.switch(north["store"])
    pending = _record(manager, scope, north, CUT.astimezone(TAIPEI))["id"]
    original = _rows(manager, scope)
    _check(manager, scope, END, pending)
    when = CUT + offset * SECOND
    final = _record(manager, scope, north, when, actual=True)
    assert final["supersedes_cost_id"] == pending
    assert _record(manager, scope, north, when.astimezone(TAIPEI), actual=True) == final
    rows = _rows(manager, scope)
    assert set(rows) == {"usage", "usage:final"}
    assert rows["usage"] == original["usage"]
    assert rows["usage:final"]["id"] == final["id"]
    _check(manager, scope, CUT)
    _check(manager, scope, when, pending if offset else None)
    _check(manager, scope, when + timedelta(microseconds=1), pending, final["id"])
