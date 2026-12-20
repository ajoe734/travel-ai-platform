"""以登入服務持有的 StoreSession 重新授權每次明細查詢與匯出。"""
import json
from datetime import datetime, timezone

from db.repository.billing_repository import read_billing_snapshot
from services.billing.audit import audit_usage, case_counts
from services.billing.reconciliation import reconcile
from services.organization.context import StoreSession
from services.organization.effective_scope import Scope


def _utc(value: datetime) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("查核時間須包含時區")
    return value.astimezone(timezone.utc).isoformat()


def _details(rows, fields):
    columns = ("id", "currency", "currency_scale_ref", "occurred_at", "amount_minor_units", *fields)
    return [{key: row[key] for key in columns} for row in sorted(rows, key=lambda row: row["id"])]


def _wire(value):
    if isinstance(value, list):
        return [_wire(item) for item in value]
    if isinstance(value, dict):
        return {key: (str(item) if key in ("amount_minor_units", "known_minor_units") and item is not None
                      else _wire(item)) for key, item in value.items()}
    return value


def read_details(session: StoreSession, scope: Scope, *, before: datetime) -> dict:
    """明細及其對帳結果共用一次讀取，截止點不含本身。"""
    cutoff = _utc(before)
    with session.command(scope) as ctx:
        entries, costs, charges = read_billing_snapshot(ctx, before=before)
        for row in entries + costs:
            row["occurred_at"] = _utc(datetime.fromisoformat(row["occurred_at"]))
        report = reconcile(entries, costs).get(ctx.tenant, {
            "groups": {}, "missing_count": 0, "missing_ids": [],
        })
        fees, usage = audit_usage(charges)
        return _wire({
            "tenant_id": ctx.tenant, "before": cutoff,
            "fees": fees, "usage": usage, "automation": case_counts(costs),
            "settlements": _details(entries, ("entry_kind", "reversal_of", "refund_id")),
            "costs": _details(costs, ("cost_kind", "cost_status", "supersedes_cost_id")),
            "missing_count": report["missing_count"], "missing_ids": report["missing_ids"],
            "groups": [
                {"currency": currency, "currency_scale_ref": scale, "metrics": metrics}
                for (currency, scale), metrics in sorted(report["groups"].items())
            ],
        })


def export_json(session: StoreSession, scope: Scope, *, before: datetime) -> bytes:
    return json.dumps(read_details(session, scope, before=before), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")
