"""以契約重算企業用量，保留無法比對的既有 ENG-12 明細。"""
from datetime import datetime, timezone
from uuid import UUID

from services.billing.results import digest, rate_for


def _utc(value):
    time = datetime.fromisoformat(value)
    if time.utcoffset() is None:
        raise ValueError("缺少時區")
    return time.astimezone(timezone.utc).isoformat()


def audit_usage(rows):
    details, totals = [], {}
    for row in sorted(rows, key=lambda item: item["id"]):
        terms = row["terms"]
        proof = row["evidence"]
        kind = row["usage_kind"]
        quantity = row["usage_quantity"]
        start, at = _utc(row["effective_at"]), _utc(row["occurred_at"])
        end = row["replaced_at"]
        source = rate = expected = included = position = None
        issues = []
        try:
            ends = [_utc(v) for v in (end, terms.get("expires_at")) if v is not None]
            end = min(ends, default=None)
            if at < start or (end and at >= end):
                issues.append("OUTSIDE_CONTRACT")
            unit, rate, included = rate_for(terms, kind)
            position = proof["position"]
            if type(position) is not int or position < 1 or proof["included"] != included:
                raise ValueError("無法核對契約包含量")
            expected = rate * quantity if position > included else 0
            if row["unit"] != unit or row["contract_scale"] != row["currency_scale_ref"]:
                issues.append("UNIT_OR_SCALE")
            if expected != row["amount_minor_units"]:
                issues.append("AMOUNT")
            identity = str(UUID(proof["source_id"]))
            key = f"result:{kind}:{identity}"
            if (quantity != 1 or row["business_key"] != key or digest(terms) != row["terms_hash"]
                    or proof["terms_hash"] != row["terms_hash"] or proof["rate_minor_units"] != rate
                    or digest([key, row["contract_version_id"], at, proof]) != row["request_hash"]):
                issues.append("SOURCE_OR_TERMS")
            else:
                source = identity
        except (AttributeError, TypeError, KeyError, ValueError):
            issues.append("UNVERIFIABLE")
        details.append({
            **{k: row[k] for k in ("id", "contract_version_id", "version", "currency",
                                   "currency_scale_ref", "usage_kind", "unit", "amount_minor_units")},
            "occurred_at": at, "effective_at": start, "expires_at": end, "source_id": source,
            "included": None if included is None else str(included),
            "position": str(position) if type(position) is int else None,
            "usage_quantity": str(quantity), "rate_minor_units": None if rate is None else str(rate),
            "expected_minor_units": None if expected is None else str(expected), "issues": issues,
        })
        key = tuple(row[k] for k in ("contract_version_id", "usage_kind", "unit",
                                     "currency", "currency_scale_ref"))
        group = totals.setdefault(key, {"quantity": 0, "amount_minor_units": 0, "source_ids": []})
        group["quantity"] += quantity
        group["amount_minor_units"] += row["amount_minor_units"]
        group["source_ids"].append(row["id"])
    groups = [
        dict(contract_version_id=version, usage_kind=kind, unit=unit, currency=code,
             currency_scale_ref=scale, **{**group, "quantity": str(group["quantity"])})
        for (version, kind, unit, code, scale), group in sorted(totals.items())
    ]
    return details, groups


def case_counts(costs):
    cases = {r["case_id"] for r in costs}
    manual = {r["case_id"] for r in costs if r["manual_remediation"] or r["cost_kind"] == "HUMAN"}
    success = {r["case_id"] for r in costs if r["outcome"] == "SUCCEEDED"}
    return {"cost_case_count": len(cases), "manual_case_count": len(manual),
            "automatic_success_case_count": len(success - manual),
            "other_case_count": len(cases - manual - success)}
