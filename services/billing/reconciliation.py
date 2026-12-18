"""依 ENG-12 已入帳列重算，不讀寫資料庫或推定金額。"""
from collections.abc import Iterable, Mapping
from typing import Any
import re

Row = Mapping[str, Any]
SETTLEMENT_KINDS = {"GMV", "PLATFORM_REVENUE", "CHANNEL_COMMISSION", "SUPPLIER_PAYABLE"}
COST_KINDS = {"MODEL", "VOICE", "MESSAGE", "QUERY", "HUMAN"}
SETTLEMENT_IDENTITY = ("order_id", "contract_version_id", "attribution_kind",
                       "entry_kind", "currency", "currency_scale_ref")
COST_IDENTITY = ("case_id", "order_id", "request_hash", "cost_kind", "outcome",
                 "manual_remediation", "quantity", "unit")


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected nonempty identifier")
    return value


def _index(rows: Iterable[Row]) -> dict[tuple[str, str], Row]:
    index = {}
    operations = {}
    for row in rows:
        tenant = _text(row["tenant_id"])
        key = tenant, _text(row["id"])
        operation = tenant, _text(row["business_key"])
        amount = row["amount_minor_units"]
        if amount is not None:
            if type(amount) is not int or not re.fullmatch("[A-Z]{3}", _text(row["currency"])):
                raise ValueError("invalid minor units or currency")
            _text(row["currency_scale_ref"])
        if index.setdefault(key, row) != row or operations.setdefault(operation, key) != key:
            raise ValueError("conflicting record or business key")
    return index


def _tenant(report, tenant):
    return report.setdefault(tenant, {"groups": {}, "missing_ids": [], "missing_count": 0})


def _group(report, row):
    bucket = _tenant(report, row["tenant_id"])
    return bucket["groups"].setdefault((row["currency"], row["currency_scale_ref"]), {})


def _settlements(report, entries):
    refunds = set()
    reversed_amounts = {}
    for (tenant, source_id), row in sorted(entries.items()):
        kind = row["entry_kind"]
        amount = row["amount_minor_units"]
        if kind not in SETTLEMENT_KINDS or not amount:
            raise ValueError("invalid settlement")
        if kind == "CHANNEL_COMMISSION" and row["attribution_kind"] != "CHANNEL_CUSTOMER":
            raise ValueError("commission requires channel attribution")
        metric = _group(report, row).setdefault(kind, {
            "amount_minor_units": 0, "source_ids": [], "reversals": [],
        })
        original_id = row["reversal_of"]
        if original_id is None:
            if amount < 0 or row["refund_id"] is not None:
                raise ValueError("invalid original entry")
        else:
            key = tenant, _text(original_id)
            refund = _text(row["refund_id"])
            original = entries.get(key)
            if (amount > 0 or not original or original["reversal_of"] is not None
                    or not original["amount_minor_units"] or original["amount_minor_units"] < 0
                    or any(row[k] != original[k] for k in SETTLEMENT_IDENTITY)):
                raise ValueError("invalid reversal pair")
            reversed_amounts[key] = reversed_amounts.get(key, 0) - amount
            if (key, refund) in refunds or reversed_amounts[key] > original["amount_minor_units"]:
                raise ValueError("duplicate or excessive reversal")
            refunds.add((key, refund))
            metric["reversals"].append({
                "id": source_id, "reversal_of": original_id, "refund_id": refund,
                "occurred_at": row["occurred_at"], "original_occurred_at": original["occurred_at"],
                "amount_minor_units": amount,
            })
        metric["amount_minor_units"] += amount
        metric["source_ids"].append(source_id)


def _costs(report, costs):
    replaced = set()
    usages = set()
    for (tenant, _), row in costs.items():
        status = row["cost_status"]
        if row["cost_kind"] not in COST_KINDS or status not in {"ACTUAL", "ESTIMATED", "INCOMPLETE"}:
            raise ValueError("invalid cost kind or status")
        usage = row["provider_usage_ref"]
        amount = row["amount_minor_units"]
        if status == "INCOMPLETE":
            if any(v is not None for v in (amount, row["currency"], row["currency_scale_ref"])):
                raise ValueError("incomplete usage cannot carry money")
        elif amount is None or amount < 0:
            raise ValueError("invalid cost amount")
        elif usage is not None:
            if (tenant, usage) in usages:
                raise ValueError("duplicate provider usage")
            usages.add((tenant, usage))
        if row["supersedes_cost_id"] is not None:
            key = tenant, _text(row["supersedes_cost_id"])
            prior = costs.get(key)
            if (status != "ACTUAL" or not prior or prior["cost_status"] != "INCOMPLETE"
                    or key in replaced or row["business_key"] != prior["business_key"] + ":final"
                    or any(row[k] != prior[k] for k in COST_IDENTITY)
                    or prior["provider_usage_ref"] not in (None, usage)):
                raise ValueError("invalid cost correction")
            replaced.add(key)

    missing = set()
    for key, row in sorted(costs.items()):
        if key in replaced:
            continue
        tenant, source_id = key
        kind = row["cost_kind"]
        name = "AI_COST" if kind == "MODEL" else kind
        if row["cost_status"] == "INCOMPLETE":
            bucket = _tenant(report, tenant)
            bucket["missing_ids"].append(source_id)
            bucket["missing_count"] += 1
            missing.add((tenant, name))
            continue
        if row["cost_status"] == "ESTIMATED":
            name += "_ESTIMATED"
        metric = _group(report, row).setdefault(name, {
            "amount_minor_units": 0, "known_minor_units": 0, "source_ids": [], "supersedes": {},
        })
        metric["known_minor_units"] += row["amount_minor_units"]
        metric["amount_minor_units"] = metric["known_minor_units"]
        metric["source_ids"].append(source_id)
        if row["supersedes_cost_id"] is not None:
            metric["supersedes"][source_id] = row["supersedes_cost_id"]

    for tenant, bucket in report.items():
        for group in bucket["groups"].values():
            group.setdefault("AI_COST", {
                "amount_minor_units": None, "known_minor_units": None, "source_ids": [], "supersedes": {},
            })
            for name, metric in group.items():
                if (tenant, name) in missing:
                    metric["amount_minor_units"] = None


def reconcile(settlement_entries: Iterable[Row], operational_cost_records: Iterable[Row]) -> dict:
    """重算完整快照。每個租戶獨立列示缺件及按 (currency, currency_scale_ref) 分組的金額。"""
    report = {}
    try:
        _settlements(report, _index(settlement_entries))
        _costs(report, _index(operational_cost_records))
    except KeyError as exc:
        raise ValueError(f"missing field: {exc}") from exc
    return report
