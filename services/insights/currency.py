"""Verified FX conversion and cross-currency comparison for FV1-IMPROVEMENT.

Never sums raw amounts across different currencies or currency scales without
an explicit, unambiguous ``FxRate`` backed by a ``source_ref`` and proven
active at an explicit ``as_of``.  A group whose amounts or orders lack a
currency or scale blocks the converted total instead of being left out of it.
Observations in different source timezones are always presented separately.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import re
from typing import Any, Iterable

from services.authorization.temporal import parse_timestamp

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_MONETARY_METRICS = frozenset({"refund_adjusted_revenue", "known_cost_contribution"})
_AMOUNT_FIELDS = ("value", "revenue", "refund", "known_cost", "estimated_cost")


@dataclass(frozen=True)
class FxRate:
    from_currency: str
    from_scale_ref: str
    to_currency: str
    to_scale_ref: str
    rate: str
    source_ref: str
    effective_at: str
    expires_at: str | None = None


def _validate_currency_target(currency: str, scale_ref: str) -> None:
    if not isinstance(currency, str) or not _CURRENCY_RE.match(currency):
        raise ValueError(f"invalid ISO currency code: {currency!r}")
    if not isinstance(scale_ref, str) or not scale_ref.strip():
        raise ValueError("currency scale_ref must be a non-empty string")


def _validate_fx_rate(fx: FxRate) -> tuple[Decimal, Any, Any]:
    if not isinstance(fx, FxRate):
        raise ValueError("expected FxRate instance")
    _validate_currency_target(fx.from_currency, fx.from_scale_ref)
    _validate_currency_target(fx.to_currency, fx.to_scale_ref)
    if not isinstance(fx.source_ref, str) or not fx.source_ref.strip():
        raise ValueError("fx rate source_ref is required")
    if type(fx.rate) is not str or not fx.rate.strip():
        raise ValueError("fx rate must be a decimal string")
    try:
        multiplier = Decimal(fx.rate)
    except InvalidOperation as exc:
        raise ValueError(f"invalid fx rate decimal: {fx.rate!r}") from exc
    if not multiplier.is_finite() or multiplier <= 0:
        raise ValueError("fx rate must be a finite positive decimal")
    effective = parse_timestamp(fx.effective_at)
    expires = parse_timestamp(fx.expires_at) if fx.expires_at is not None else None
    if expires is not None and expires <= effective:
        raise ValueError("fx rate expires_at must be after effective_at")
    return multiplier, effective, expires


def _select_active_rates(
    fx_rates: Iterable[FxRate],
    *,
    target_currency: str,
    target_scale_ref: str,
    as_of: str | None,
) -> tuple[dict[tuple[str, str], tuple[FxRate, Decimal]], set[tuple[str, str]], set[tuple[str, str]]]:
    """Return usable, ambiguous and undatable pairs; without ``as_of`` no rate is usable."""
    cutoff = parse_timestamp(as_of) if as_of is not None else None
    candidates: dict[tuple[str, str], list[tuple[FxRate, Decimal]]] = defaultdict(list)
    missing_as_of: set[tuple[str, str]] = set()
    for fx in fx_rates:
        multiplier, effective, expires = _validate_fx_rate(fx)
        if (fx.to_currency, fx.to_scale_ref) != (target_currency, target_scale_ref):
            continue
        if cutoff is None:
            missing_as_of.add((fx.from_currency, fx.from_scale_ref))
            continue
        if effective > cutoff:
            continue
        if expires is not None and cutoff >= expires:
            continue
        candidates[(fx.from_currency, fx.from_scale_ref)].append((fx, multiplier))

    selected: dict[tuple[str, str], tuple[FxRate, Decimal]] = {}
    ambiguous: set[tuple[str, str]] = set()
    for pair, items in candidates.items():
        if len(items) == 1:
            selected[pair] = items[0]
        else:
            ambiguous.add(pair)
    return selected, ambiguous, missing_as_of


def _native_entry(item: dict[str, Any]) -> dict[str, Any]:
    num = item["numerator"]
    cov = item["coverage"]
    return {
        "currency": num.get("currency"),
        "currency_scale_ref": num.get("currency_scale_ref"),
        "unit": num.get("unit", "minor"),
        "value": num.get("value"),
        "numerator": dict(num),
        "denominator_orders": item["denominator"]["value"],
        "covered": cov.get("covered"),
        "population": cov.get("population"),
        "partial": bool(cov.get("partial")),
        "source_failed": bool(cov.get("source_failed")),
        "disconnected": bool(cov.get("disconnected")),
        "empty": bool(cov.get("empty")),
        "missing_costs": dict(cov.get("missing_costs") or {}),
    }


def _has_unit(group: dict[str, Any]) -> bool:
    return all(
        isinstance(group[key], str) and group[key].strip()
        for key in ("currency", "currency_scale_ref")
    )


def _has_orders_or_amounts(group: dict[str, Any]) -> bool:
    """Empty periods and unpriced cost gaps have no amount that needs a unit."""
    return bool(group["denominator_orders"] or group["population"]) or any(
        group["numerator"].get(key) is not None for key in _AMOUNT_FIELDS
    )


def summarize_currency_comparison(
    observations: Iterable[dict[str, Any]],
    *,
    target_currency: str | None = None,
    target_scale_ref: str | None = None,
    fx_rates: Iterable[FxRate] = (),
    as_of: str | None = None,
) -> dict[str, Any]:
    """Compare Revenue/Profit observations with verified FX basis or keep separate.

    Never merges observations from different timezones or different currencies
    without an explicit, unique ``FxRate`` active at ``as_of``.  Omitting
    ``as_of`` keeps every pair that needs a rate separate.
    """
    if (target_currency is None) != (target_scale_ref is None):
        raise ValueError("target_currency and target_scale_ref must be provided together")
    if target_currency is not None and target_scale_ref is not None:
        _validate_currency_target(target_currency, target_scale_ref)
    if as_of is not None:
        parse_timestamp(as_of)

    rate_list = tuple(fx_rates)
    # Always validate supplied FX rates even when target_currency is omitted.
    active_rates: dict[tuple[str, str], tuple[FxRate, Decimal]] = {}
    ambiguous_global: set[tuple[str, str]] = set()
    missing_as_of_global: set[tuple[str, str]] = set()
    if target_currency is not None and target_scale_ref is not None:
        active_rates, ambiguous_global, missing_as_of_global = _select_active_rates(
            rate_list,
            target_currency=target_currency,
            target_scale_ref=target_scale_ref,
            as_of=as_of,
        )
    else:
        for fx in rate_list:
            _validate_fx_rate(fx)

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in observations:
        metric_key = item.get("metric_key")
        if metric_key not in _MONETARY_METRICS:
            continue
        tz = item["coverage"]["timezone"]
        grouped[(metric_key, tz)].append(item)

    buckets: list[dict[str, Any]] = []
    for (metric_key, tz), items in sorted(grouped.items()):
        native_groups = [_native_entry(item) for item in items]
        native_groups.sort(key=lambda g: (
            g["currency"] or "", g["currency_scale_ref"] or "",
            json.dumps(g, sort_keys=True, default=str),
        ))
        missing_fx_pairs: list[dict[str, str]] = []
        ambiguous_fx_pairs: list[dict[str, str]] = []
        missing_as_of_fx_pairs: list[dict[str, str]] = []
        fx_basis: list[dict[str, Any]] = []
        converted_total: dict[str, Any] | None = None

        unit_groups = [g for g in native_groups if _has_unit(g)]
        missing_unit_groups = [
            {key: g[key] for key in (
                "currency", "currency_scale_ref", "denominator_orders", "covered", "population")}
            for g in native_groups if not _has_unit(g) and _has_orders_or_amounts(g)
        ]
        if target_currency is not None and target_scale_ref is not None and unit_groups:
            resolved: list[tuple[dict[str, Any], Decimal]] = []
            for group in unit_groups:
                pair = (group["currency"], group["currency_scale_ref"])
                if pair == (target_currency, target_scale_ref):
                    resolved.append((group, Decimal("1")))
                    fx_basis.append({
                        "from_currency": pair[0],
                        "from_scale_ref": pair[1],
                        "to_currency": target_currency,
                        "to_scale_ref": target_scale_ref,
                        "rate": "1",
                        "source_ref": "identity",
                        "effective_at": as_of,
                        "expires_at": None,
                    })
                elif pair in ambiguous_global:
                    ambiguous_fx_pairs.append({"currency": pair[0], "currency_scale_ref": pair[1]})
                elif pair in missing_as_of_global:
                    missing_as_of_fx_pairs.append({"currency": pair[0], "currency_scale_ref": pair[1]})
                elif pair in active_rates:
                    fx, multiplier = active_rates[pair]
                    resolved.append((group, multiplier))
                    fx_basis.append({
                        "from_currency": fx.from_currency,
                        "from_scale_ref": fx.from_scale_ref,
                        "to_currency": fx.to_currency,
                        "to_scale_ref": fx.to_scale_ref,
                        "rate": fx.rate,
                        "source_ref": fx.source_ref,
                        "effective_at": fx.effective_at,
                        "expires_at": fx.expires_at,
                    })
                else:
                    missing_fx_pairs.append({"currency": pair[0], "currency_scale_ref": pair[1]})

            if not (missing_unit_groups or missing_fx_pairs or ambiguous_fx_pairs or missing_as_of_fx_pairs):
                # Groups without a unit that reach here hold no order or amount,
                # but their cost gaps and source failures still qualify the total.
                missing_costs: Counter[str] = Counter()
                for group in native_groups:
                    missing_costs.update(group["missing_costs"])
                has_missing_value = any(group["value"] is None for group, _ in resolved)
                if has_missing_value:
                    unrounded = None
                    rounded_value = None
                else:
                    unrounded_decimal = sum(
                        (Decimal(group["value"]) * multiplier for group, multiplier in resolved),
                        Decimal("0"),
                    )
                    unrounded = str(unrounded_decimal)
                    rounded_value = int(unrounded_decimal.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                converted_total = {
                    "value": rounded_value,
                    "currency": target_currency,
                    "currency_scale_ref": target_scale_ref,
                    "unit": "minor",
                    "rounding_mode": "ROUND_HALF_UP",
                    "unrounded_minor_units": unrounded,
                    "fx_basis": fx_basis,
                    "denominator_orders": sum(group["denominator_orders"] for group, _ in resolved),
                    "partial": any(
                        group["partial"] or group["source_failed"] or group["disconnected"]
                        for group in native_groups
                    ),
                    "missing_costs": dict(sorted(missing_costs.items())),
                    "metric_label": (
                        "known_cost_contribution"
                        if metric_key == "known_cost_contribution"
                        else "refund_adjusted_revenue"
                    ),
                }

        mode = "CONVERTED" if converted_total is not None else "SEPARATE_BY_CURRENCY"
        buckets.append({
            "metric_key": metric_key,
            "timezone": tz,
            "presentation_mode": mode,
            "native_groups": native_groups,
            "converted_total": converted_total,
            "missing_fx_pairs": missing_fx_pairs,
            "ambiguous_fx_pairs": ambiguous_fx_pairs,
            "missing_as_of_fx_pairs": missing_as_of_fx_pairs,
            "missing_unit_groups": missing_unit_groups,
        })

    return {
        "target_currency": target_currency,
        "target_scale_ref": target_scale_ref,
        "as_of": as_of,
        "buckets": buckets,
        "timezone_separation": True,
    }
