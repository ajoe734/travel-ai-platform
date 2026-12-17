"""僅替代登入命令與 SQL 回傳，走正式 repository 的範圍檢查與對帳。"""
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from services.billing.export import export_json, read_details
from services.organization.context import ExecutionContext
from services.organization.effective_scope import Principal, Scope

BEFORE = datetime(2027, 1, 1, tzinfo=timezone.utc)
SCOPE = Scope(Principal("a", "org", "manager"), 1, frozenset({"a"}))
SALE = dict(tenant_id="a", id="sale", order_id="secret-order", contract_version_id=None,
            attribution_kind="DIRECT_CUSTOMER", entry_kind="GMV", business_key="secret-sale",
            amount_minor_units=100, currency="TWD", currency_scale_ref="v1",
            occurred_at="2026-11-28T00:00:00+00:00", reversal_of=None, refund_id=None,
            basis={"secret": 1})
PENDING = dict(tenant_id="a", id="pending", business_key="secret-cost", case_id="secret-case",
               order_id=None, request_hash="secret-hash", cost_kind="MODEL", outcome="FAILED",
               manual_remediation=False, quantity="2.00", unit="token", provider_usage_ref=None,
               cost_status="INCOMPLETE", amount_minor_units=None, currency=None,
               currency_scale_ref=None, supersedes_cost_id=None, occurred_at=SALE["occurred_at"],
               evidence={"secret": 2})


class Session:
    def __init__(self, rows, role="MANAGER"):
        self.rows, self.role = rows, role

    @contextmanager
    def command(self, scope):
        conn = Mock()
        conn.execute.side_effect = [Mock(), [(kind, row.copy()) for kind, row in self.rows]]
        yield ExecutionContext(conn, scope, self.role)


def test_export_recomputable_and_redacted():
    adjustment = dict(SALE, id="adjust", business_key="secret-adjust", reversal_of="sale",
                      refund_id="r", amount_minor_units=-40, occurred_at="2026-12-02T00:00:00+00:00")
    rows = [("settlement", row) for row in (
        SALE, adjustment, dict(SALE, id="usd", business_key="usd", currency="USD"),
        dict(SALE, id="scale", business_key="scale", currency_scale_ref="v2"),
    )] + [("cost", PENDING)]
    data = read_details(Session(rows), SCOPE, before=BEFORE)
    encoded = export_json(Session(rows[::-1]), SCOPE, before=BEFORE)
    assert json.loads(encoded) == data
    assert b"secret" not in encoded
    assert data["missing_ids"] == ["pending"]
    assert data["costs"][0]["amount_minor_units"] is None
    assert [(g["currency"], g["currency_scale_ref"]) for g in data["groups"]] == [
        ("TWD", "v1"), ("TWD", "v2"), ("USD", "v1")]
    for group in data["groups"]:
        metric = group["metrics"]["GMV"]
        assert group["metrics"]["AI_COST"]["amount_minor_units"] is None
        assert sum(int(row["amount_minor_units"]) for row in data["settlements"]
                   if row["id"] in metric["source_ids"]) == int(metric["amount_minor_units"])
    gmv = data["groups"][0]["metrics"]["GMV"]
    assert gmv["amount_minor_units"] == "60"
    assert gmv["reversals"] == [dict(id="adjust", reversal_of="sale", refund_id="r",
                                     amount_minor_units="-40", occurred_at=adjustment["occurred_at"],
                                     original_occurred_at=SALE["occurred_at"])]


@pytest.mark.parametrize("read", [read_details, export_json])
def test_fail_closed(read):
    for kind, row in (("cost", PENDING), ("settlement", SALE)):
        with pytest.raises(PermissionError):
            read(Session([(kind, dict(row, tenant_id="b"))]), SCOPE, before=BEFORE)
    for role in ("VIEWER", "OPERATOR"):
        with pytest.raises(PermissionError):
            read(Session([], role), SCOPE, before=BEFORE)
    with pytest.raises(ValueError):
        read(Session([]), SCOPE, before=BEFORE.replace(tzinfo=None))
    with pytest.raises(ValueError):
        read(Session([("settlement", dict(SALE, reversal_of="lost", refund_id="r",
                                          amount_minor_units=-1))]), SCOPE, before=BEFORE)
