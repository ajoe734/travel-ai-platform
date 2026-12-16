"""FV1-IMPROVEMENT 的受控查詢。每筆輸出可交給 record_observation(conn, **item)。

每個來源提供一版快照。訂單日期、工作納入日期、案件建立日期各按來源
當地日切分。verified_order_id 只接受上游已核實的同店訂單關聯，工作與
案件 id 為店內正式識別碼。正式數值衝突須由上游主系統釐清。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Iterable, Literal
from zoneinfo import ZoneInfo

from services.authorization.temporal import parse_timestamp


@dataclass(frozen=True)
class Order:
    """同幣最小單位。成本須列出所有適用項，未取得填 None，空表表示未取得。"""

    id: str
    at: str
    currency: str
    revenue: int
    refund: int
    costs: dict[str, int | None]
    verified_order_id: str | None = None


@dataclass(frozen=True)
class Work:
    id: str
    at: str
    eligible: bool
    verified: bool
    automated: bool
    manual_recovery: bool
    released_minutes: int | None = None


@dataclass(frozen=True)
class Case:
    id: str
    at: str
    resolved: bool | None


@dataclass(frozen=True)
class Source:
    tenant_id: str
    store_id: str
    ref: str
    version: str
    updated_at: str
    timezone: str
    kind: Literal["order", "work", "case"]
    rows: tuple[Order | Work | Case, ...] = ()
    status: Literal["ok", "partial", "failed", "disconnected"] = "ok"
    promotion: bool = False


def _require_text(*values):
    if any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("missing identity or source metadata")


def _validate(row):
    _require_text(row.id)
    if isinstance(row, Order):
        if row.verified_order_id is not None:
            _require_text(row.verified_order_id)
        _require_text(row.currency, *row.costs)
        amounts = [row.revenue, row.refund, *(v for v in row.costs.values() if v is not None)]
        if any(type(v) is not int or v < 0 for v in amounts):
            raise ValueError("expected nonnegative integer minor units")
    elif isinstance(row, Work):
        if any(type(v) is not bool for v in
               (row.eligible, row.verified, row.automated, row.manual_recovery)):
            raise ValueError("explicit work flags required")
        if row.released_minutes is not None and (
                type(row.released_minutes) is not int or row.released_minutes < 0):
            raise ValueError("invalid released minutes")
    elif row.resolved is not None and type(row.resolved) is not bool:
        raise ValueError("invalid case resolution")


def _unique_rows(sources, start, end):
    unique = {}
    local_ids = {}
    for source in sources:
        if source.status in ("failed", "disconnected"):
            continue  # 不重用失敗來源的舊快照
        for row in source.rows:
            if not isinstance(row, {"order": Order, "work": Work, "case": Case}[source.kind]):
                raise ValueError("source kind mismatch")
            instant = parse_timestamp(row.at)
            if not start <= instant < end:
                continue
            _validate(row)
            key = (row.id,)
            if isinstance(row, Order):
                local = (source.ref, row.id)
                key = (row.verified_order_id,) if row.verified_order_id else local
                if local_ids.setdefault(local, key) != key:
                    raise ValueError("inconsistent order link")
            if key not in unique:
                unique[key] = row
                continue
            previous = unique[key]
            if isinstance(row, Order):
                if (row.currency, row.revenue, row.refund) != (
                        previous.currency, previous.revenue, previous.refund):
                    raise ValueError("conflicting order amounts")
                costs = previous.costs.copy()
                for name, amount in row.costs.items():
                    if amount is not None and costs.get(name) not in (None, amount):
                        raise ValueError("conflicting order costs")
                    if costs.get(name) is None:
                        costs[name] = amount
                unique[key] = replace(previous, costs=costs)
            elif previous != row:
                raise ValueError("conflicting work or case snapshot")
    return list(unique.values())


def _measures(kind, rows):
    """各指標自行定義母體，無樣本時保留空值。"""
    if kind == "work":
        eligible = [w for w in rows if w.eligible]
        count = len(eligible)
        automatic = sum(w.verified and w.automated and not w.manual_recovery for w in eligible)
        minutes = [w.released_minutes for w in eligible if w.released_minutes is not None]
        yield ("Operations", "fully_automated_rate", "eligible_work", count, count,
               {"value": automatic if count else None,
                "released_minutes": sum(minutes) if minutes else None},
               {"minutes_covered": len(minutes)})
    elif kind == "case":
        known = [c.resolved for c in rows if c.resolved is not None]
        yield ("Customer", "resolution_rate", "cases_with_known_resolution", len(known),
               len(known), {"value": sum(known) if known else None}, {"total_cases": len(rows)})
    else:
        by_currency = defaultdict(list)
        for order in rows:
            by_currency[order.currency].append(order)
        for currency in sorted(by_currency) or [None]:
            orders = by_currency[currency]
            count = len(orders)
            links = {"unlinked_orders": sum(o.verified_order_id is None for o in orders)}
            revenue = sum(o.revenue - o.refund for o in orders)
            unit = {"currency": currency, "unit": "minor"}
            yield ("Revenue", "refund_adjusted_revenue", "orders", count, count,
                   {"value": revenue if count else None, **unit}, links)
            missing = Counter()
            known = []
            for order in orders:
                for name, amount in (order.costs or {"unspecified": None}).items():
                    if amount is None:
                        missing[name] += 1
                    else:
                        known.append(amount)
            covered = sum(bool(o.costs) and None not in o.costs.values() for o in orders)
            yield ("Profit", "known_cost_contribution", "orders", count, covered,
                   {"value": revenue - sum(known) if known else None,
                    "known_cost": sum(known) if known else None, **unit},
                   {**links, "missing_costs": dict(sorted(missing.items()))})


def calculate_observations(sources: Iterable[Source], *, tenant_id: str, store_id: str,
                           case_id: str, start: date, end: date, minimum_sample: int = 1) -> list[dict]:
    """依指定來源重算 [start, end) 當地日。未提供來源時沒有可歸屬的觀察。

    比例使用精確分子與分母。coverage 的 covered / population 表示已取得
    筆數與可見母體，來源失敗時不能推算未取得的總量。
    """
    _require_text(tenant_id, store_id, case_id)
    if start >= end or type(minimum_sample) is not int or minimum_sample < 1:
        raise ValueError("invalid observation period or minimum sample")
    groups = defaultdict(list)
    seen = set()
    for source in sources:
        if (source.tenant_id, source.store_id) != (tenant_id, store_id):
            continue
        _require_text(source.ref, source.version, source.timezone)
        parse_timestamp(source.updated_at)
        if source.kind not in ("order", "work", "case") or source.status not in (
                "ok", "partial", "failed", "disconnected"):
            raise ValueError("unknown source kind or status")
        identity = (source.kind, source.ref)
        if identity in seen:
            raise ValueError("expected one snapshot per source")
        seen.add(identity)
        groups[source.kind, source.timezone].append(source)

    results = []
    for (kind, zone), group in sorted(groups.items()):
        group.sort(key=lambda s: s.ref)
        tz = ZoneInfo(zone)
        lower, upper = (datetime.combine(day, datetime.min.time(), tz) for day in (start, end))
        rows = _unique_rows(group, lower, upper)
        evidence = [{"ref": s.ref, "version": s.version, "updated_at": s.updated_at,
                     "status": s.status, "promotion": s.promotion} for s in group]
        for axis, metric, unit, count, covered, numerator, details in _measures(kind, rows):
            population = details.get("total_cases", count)
            partial = (covered < population or details.get("minutes_covered", count) < count
                       or any(s.status == "partial" for s in group))
            failed = any(s.status == "failed" for s in group)
            disconnected = any(s.status == "disconnected" for s in group)
            partial |= bool(rows) and (failed or disconnected)
            coverage = {
                "axis": axis, "store_id": store_id, "timezone": zone, "date_basis": kind,
                "population": population, "covered": covered, **details,
                "complete": not (partial or failed or disconnected),
                "partial": partial, "source_failed": failed, "disconnected": disconnected,
                "empty": not rows and not (failed or disconnected or partial),
                "minimum_sample": minimum_sample, "insufficient_sample": count < minimum_sample,
                "promotion": any(s.promotion for s in group), "causality": "not_established",
            }
            results.append({
                "tenant_id": tenant_id, "case_id": case_id, "query_version": "improvement-v1",
                "case_dedupe_version": "store-verified-order-work-case-v1", "metric_key": metric,
                "period_start": lower.isoformat(), "period_end": upper.isoformat(),
                "numerator": numerator, "denominator": {"value": count, "unit": unit},
                "coverage": coverage, "evidence_refs": evidence,
                "observed_facts": [{"source_ref": s.ref, "version": s.version, "status": s.status}
                                   for s in group],
                "hypotheses": [],
            })
    return results
