"""正式據點授權下，沖回不能先於原入帳出現在排他截止快照。"""
import json
from datetime import datetime, timedelta

import pytest
from test_business_fee_replay_and_reversal import NEXT_PERIOD, SALE, SCALE, _refund, _reverse, _sale
from test_export import organization_schema, stores  # noqa: F401

from db.repository.errors import RepositoryError
from services.billing.export import export_json, read_details

AT = datetime.fromisoformat(SALE)
TICK = timedelta(microseconds=1)
NEXT = datetime.fromisoformat(NEXT_PERIOD)


@pytest.fixture
def sales(stores, case_factory, payment_chain_factory):
    manager, north, south, _ = stores
    result = []
    for store in (north, south):
        tenant = store["store"]
        with manager.command(manager.switch(tenant)) as ctx:
            chain = payment_chain_factory(tenant, case_factory(tenant), 100)
            original = _sale(ctx.conn, tenant, chain)
            refund = _refund(ctx.conn, tenant, chain, 40)
            result.append((tenant, original, refund, chain))
    return manager, *result


def _snapshot(manager, tenant, before, expected):
    scope = manager.switch(tenant)
    details = read_details(manager, scope, before=before)
    assert json.loads(export_json(manager, scope, before=before)) == details
    assert details["tenant_id"] == tenant
    # stores 每店另有一筆不同 scale 的既有 GMV。
    rows = details["settlements"]
    assert len(rows) == len(expected) + int(before > AT)
    assert {r["id"]: (r["reversal_of"], r["refund_id"], r["occurred_at"], r["amount_minor_units"])
            for r in rows if r["currency_scale_ref"] == SCALE} == expected
    if expected:
        group, = [g for g in details["groups"] if g["currency_scale_ref"] == SCALE]
        metric = group["metrics"]["GMV"]
        assert metric["source_ids"] == sorted(expected)
        assert metric["amount_minor_units"] == str(sum(int(row[-1]) for row in expected.values()))


@pytest.mark.parametrize("reader", [read_details, export_json])
def test_before_sale_rejected(sales, reader):
    manager, (tenant, original, refund, _), _other = sales
    scope = manager.switch(tenant)
    rejected = False
    try:
        with manager.command(scope) as ctx:
            _reverse(ctx.conn, tenant, original, refund, 40, (AT - TICK).isoformat())
    except RepositoryError as error:
        assert "precedes original settlement" in str(error)
        rejected = True
    # 即使舊版接受寫入，也要實際走到兩個讀取入口。
    result = reader(manager, scope, before=AT)
    assert (json.loads(result) if reader is export_json else result)["settlements"] == []
    assert rejected
    _snapshot(manager, tenant, NEXT, {original: (None, None, SALE, "100")})


@pytest.mark.parametrize("when", [SALE, "2026-11-27T19:00:00-05:00", (AT + TICK).isoformat()])
def test_reversal_chain_at_cutoffs(sales, when):
    manager, (tenant, original, refund, chain), (other, other_sale, other_refund, _) = sales
    scope = manager.switch(tenant)
    with manager.command(scope) as ctx:
        first = _reverse(ctx.conn, tenant, original, refund, 40, when)
        remaining = _refund(ctx.conn, tenant, chain, 60)
    with manager.command(scope) as ctx:
        assert _reverse(ctx.conn, tenant, original, refund, 40, when) == first
        with pytest.raises(RepositoryError, match="exceed the original entry amount"):
            _reverse(ctx.conn, tenant, original, remaining, 61, NEXT_PERIOD)
        final = _reverse(ctx.conn, tenant, original, remaining, 60, NEXT_PERIOD)

    with manager.command(manager.switch(other)) as ctx:
        with pytest.raises(RepositoryError, match="original settlement entry not found"):
            _reverse(ctx.conn, other, original, other_refund, 40, when)
        second = _reverse(ctx.conn, other, other_sale, other_refund, 40, when)

    instant = datetime.fromisoformat(when).astimezone(AT.tzinfo)
    sale = {original: (None, None, SALE, "100")}
    partial = {**sale, first: (original, refund, instant.isoformat(), "-40")}
    _snapshot(manager, tenant, AT, {})
    _snapshot(manager, tenant, instant, sale if instant > AT else {})
    _snapshot(manager, tenant, instant + TICK, partial)
    _snapshot(manager, tenant, NEXT, partial)
    _snapshot(manager, tenant, NEXT + TICK, {
        **partial, final: (original, remaining, NEXT_PERIOD, "-60"),
    })
    _snapshot(manager, other, NEXT + TICK, {
        other_sale: (None, None, SALE, "100"),
        second: (other_sale, other_refund, instant.isoformat(), "-40"),
    })
