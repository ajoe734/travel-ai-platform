"""Controlled source snapshot builders for FV1-IMPROVEMENT.

Reads formal persisted rows from billing/order, work and case/complaint tables
within the caller's tenant-scoped transaction and converts them into immutable
``Source`` snapshots accepted by ``calculate_observations`` /
``calculate_periods``.  Missing costs stay ``None``, silent cases stay
``None``, and released time is never inferred from elapsed wait time.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone as dt_timezone
from typing import Any

from db.repository import insight_repository as repo
from services.authorization.temporal import parse_timestamp
from .improvement_metrics import CostRecord, Case, NonOrderCost, Order, Source, Work, source_zone

_VALID_DATE_BASES = ("order", "payment")
_VALID_KINDS = ("order", "work", "case")
_RESOLVED_COMPLAINT_STATUSES = frozenset({"RESOLVED", "CLOSED"})


def _require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("timestamp is missing a timezone offset")
        return value.astimezone(dt_timezone.utc).isoformat()
    if isinstance(value, str) and value.strip():
        parse_timestamp(value)
        return value
    raise ValueError("invalid timestamp")


def _nonneg_int(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def _build_order_rows(data: dict[str, list[dict[str, Any]]], *,
                      date_basis: str,
                      required_cost_kinds: tuple[str, ...]) -> tuple[Order | NonOrderCost, ...]:
    payments_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for payment in data["payments"]:
        payments_by_order[payment["order_id"]].append(payment)

    refunds_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for refund in data["refunds"]:
        refunds_by_order[refund["order_id"]].append(refund)

    attribution_by_order: dict[str, dict[str, Any]] = {
        row["order_id"]: row for row in data["attributions"]
    }

    settlements_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in data["settlements"]:
        settlements_by_order[entry["order_id"]].append(entry)

    costs_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    summary_costs_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    # Reconciliation is the authority for a correction: final ACTUAL cost
    # records name exactly the INCOMPLETE record they replace.  Never infer a
    # replacement merely because cost_kind happens to match.
    for cost in data["costs"]:
        # Keep both sides of a correction.  The reporting-period cutoff, not
        # this later source snapshot, determines when the original disappears.
        if cost.get("order_id") is not None:
            costs_by_order[cost["order_id"]].append(cost)
    # The compatible snapshot summary reflects the latest source cutoff, but
    # ``costs_by_order`` above remains complete for period reconstruction.
    superseded_cost_ids = {
        cost["supersedes_cost_id"] for cost in data["costs"]
        if cost.get("supersedes_cost_id") is not None
    }
    for order_id, events in costs_by_order.items():
        summary_costs_by_order[order_id] = [
            cost for cost in events if cost["id"] not in superseded_cost_ids
        ]

    result: list[Order | NonOrderCost] = []
    # A formal order does not become a measured sale until a positive capture
    # is visible.  Retain its operational costs separately meanwhile: billing
    # may record human remediation before payment, or after cancellation.
    # The cost must not disappear merely because it has an ``order_id``.
    converted_order_ids: set[str] = set()
    for order in data["orders"]:
        order_id = order["id"]
        order_payments = payments_by_order.get(order_id, ())
        if not order_payments:
            continue
        converted_order_ids.add(order_id)
        units = {(p["currency"], p["currency_scale_ref"]) for p in order_payments}
        if len(units) != 1:
            raise ValueError(f"conflicting payment currency/scale on order {order_id}")
        currency, scale_ref = next(iter(units))
        _require_text(currency, "currency")
        _require_text(scale_ref, "currency_scale_ref")

        captured = 0
        for p in order_payments:
            amt = p["captured_amount_minor_units"]
            if type(amt) is not int or amt < 0:
                raise ValueError(f"invalid captured amount on order {order_id}")
            captured += amt

        refunded = 0
        for r in refunds_by_order.get(order_id, ()):
            if (r["currency"], r["currency_scale_ref"]) != (currency, scale_ref):
                raise ValueError(f"conflicting refund currency/scale on order {order_id}")
            amt = r["amount_minor_units"]
            if type(amt) is not int or amt < 0:
                raise ValueError(f"invalid refund amount on order {order_id}")
            refunded += amt

        costs: dict[str, int | None] = {}
        estimated_costs: dict[str, int] = {}
        missing_costs: list[str] = []
        attribution = attribution_by_order.get(order_id)
        commissions = [
            e for e in settlements_by_order.get(order_id, ())
            if e["entry_kind"] == "CHANNEL_COMMISSION"
            and (e["currency"], e["currency_scale_ref"]) == (currency, scale_ref)
        ]
        if commissions:
            net_commission = 0
            for e in commissions:
                amt = e["amount_minor_units"]
                if type(amt) is not int:
                    raise ValueError(f"invalid settlement commission on order {order_id}")
                net_commission += amt
            if net_commission < 0:
                raise ValueError(f"negative net commission on order {order_id}")
            costs["commission"] = net_commission
        elif attribution and attribution["attribution_kind"] == "CHANNEL_CUSTOMER":
            costs["commission"] = None

        grouped_costs: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for cost in summary_costs_by_order.get(order_id, ()):
            grouped_costs[cost["cost_kind"].lower()].append(cost)
        for kind_name, items in sorted(grouped_costs.items()):
            statuses = {item["cost_status"] for item in items}
            if not statuses <= {"ACTUAL", "ESTIMATED", "INCOMPLETE"}:
                raise ValueError(f"invalid operational cost status on order {order_id}")
            if "INCOMPLETE" in statuses:
                # Keep an independent ACTUAL usage usable, but do not hide the
                # separate final-usage gap of the same cost kind.
                missing_costs.append(kind_name)
            actual_items = [item for item in items if item["cost_status"] == "ACTUAL"]
            estimated_items = [item for item in items if item["cost_status"] == "ESTIMATED"]

            def total_for(status_items: list[dict[str, Any]], *, target: dict[str, int]) -> None:
                for item in status_items:
                    amt = item["amount_minor_units"]
                    if type(amt) is not int or amt < 0:
                        raise ValueError(f"invalid operational cost on order {order_id}")
                    _require_text(item.get("currency"), "cost currency")
                    _require_text(item.get("currency_scale_ref"), "cost currency_scale_ref")
                same_unit = [item for item in status_items
                             if (item["currency"], item["currency_scale_ref"]) == (currency, scale_ref)]
                if len(same_unit) != len(status_items):
                    # Never add a foreign-currency/scale amount to this order's
                    # unit.  The formal CostRecord stays attached below so
                    # improvement_metrics measures it once in its own unit at
                    # occurred_at while keeping this order's mismatch/partial.
                    missing_costs.append(f"{kind_name}_currency_mismatch")
                if not same_unit:
                    return
                target[kind_name] = sum(item["amount_minor_units"] for item in same_unit)

            total_for(actual_items, target=costs)
            total_for(estimated_items, target=estimated_costs)

        formal_summary_missing_costs = tuple(sorted(set(missing_costs)))
        # Required kinds are a reporting rule, not an independent declaration
        # from this source.  Keep that provenance separate so a later snapshot
        # can re-evaluate the requirement against its formal events.
        independent_missing_costs = tuple(sorted(
            set(missing_costs) - set(formal_summary_missing_costs)))
        for required_name in required_cost_kinds:
            _require_text(required_name, "required_cost_kind")
            if required_name not in costs and required_name not in estimated_costs:
                missing_costs.append(required_name)

        # Retain all formal CostRecords (including foreign-unit ones) on the
        # converted order so improvement_metrics preserves order-unit
        # ``*_currency_mismatch``/partial while measuring foreign-unit costs
        # once in their own ``(currency, currency_scale_ref)`` unit at
        # ``occurred_at``.
        cost_records = tuple(
            CostRecord(
                id=cost["id"], at=_iso(cost["occurred_at"]), cost_kind=cost["cost_kind"],
                cost_status=cost["cost_status"], amount_minor_units=cost["amount_minor_units"],
                currency=cost["currency"], currency_scale_ref=cost["currency_scale_ref"],
                supersedes_cost_id=cost.get("supersedes_cost_id"),
            )
            for cost in costs_by_order.get(order_id, ())
            if cost.get("occurred_at") is not None
        )

        if date_basis == "order" or len(order_payments) == 1:
            at_value = order_payments[0]["created_at"] if date_basis == "payment" else order["created_at"]
            result.append(Order(
                id=order_id, at=_iso(at_value), currency=currency, currency_scale_ref=scale_ref,
                revenue=captured, refund=refunded, costs=costs, verified_order_id=order_id,
                estimated_costs=estimated_costs, missing_costs=tuple(sorted(missing_costs)),
                cost_records=cost_records, required_cost_kinds=tuple(sorted(required_cost_kinds)),
                formal_summary_missing_costs=formal_summary_missing_costs,
                independent_missing_costs=independent_missing_costs,
            ))
            continue

        # A payment-basis period recognizes each capture when it happened.
        # Refunds are safely allocable only when their formal payment_id is
        # present; costs and settlements remain order-scoped, so do not divide
        # or repeat them across captures.
        refunds_by_payment: dict[str, list[dict[str, Any]]] = defaultdict(list)
        unallocated_refunds = False
        for refund in refunds_by_order.get(order_id, ()):
            payment_id = refund.get("payment_id")
            if payment_id is None or payment_id not in {payment["id"] for payment in order_payments}:
                unallocated_refunds = True
            else:
                refunds_by_payment[payment_id].append(refund)
        for payment in order_payments:
            allocated_refunds = 0
            for refund in refunds_by_payment[payment["id"]]:
                if (refund["currency"], refund["currency_scale_ref"]) != (currency, scale_ref):
                    raise ValueError(f"conflicting refund currency/scale on order {order_id}")
                allocated_refunds += refund["amount_minor_units"]
            result.append(Order(
                id=payment["id"], at=_iso(payment["created_at"]), currency=currency,
                currency_scale_ref=scale_ref, revenue=payment["captured_amount_minor_units"],
                refund=allocated_refunds, costs={}, verified_order_id=order_id,
                estimated_costs={}, missing_costs=("payment_cost_allocation",),
                allocation_id=payment["id"], missing_refund_allocation=unallocated_refunds,
                cost_records=cost_records, required_cost_kinds=tuple(sorted(required_cost_kinds)),
                formal_summary_missing_costs=formal_summary_missing_costs,
                independent_missing_costs=independent_missing_costs,
            ))
    # Costs for unconverted, failed, cancelled, or manually remediated cases
    # can have no ``order_id`` or can point at an order which has not yet got a
    # positive capture.  Keep their formal source identity and correction link
    # in this source; do not manufacture a zero-value order.
    for cost in data["costs"]:
        if cost.get("order_id") in converted_order_ids:
            continue
        result.append(NonOrderCost(
            id=cost["id"], case_id=cost["case_id"], at=_iso(cost["occurred_at"]),
            cost_kind=cost["cost_kind"], cost_status=cost["cost_status"],
            outcome=cost["outcome"], manual_remediation=cost["manual_remediation"],
            amount_minor_units=cost["amount_minor_units"], currency=cost["currency"],
            currency_scale_ref=cost["currency_scale_ref"],
            supersedes_cost_id=cost.get("supersedes_cost_id"),
        ))
    return tuple(result)


def _is_manual_recovery(row: dict[str, Any]) -> bool:
    return bool(
        row.get("has_human_ownership")
        or row.get("has_escalation")
        or row.get("has_human_cost")
        or row.get("has_manual_publication")
        or row.get("has_thread_handoff")
        or row.get("has_human_reply")
        or row.get("has_voice_transfer")
    )


def _build_work_rows(work_rows: list[dict[str, Any]]) -> tuple[Work, ...]:
    result: list[Work] = []
    for row in work_rows:
        principal = row.get("principal") or {}
        principal_kind = principal.get("actor_kind") if isinstance(principal, dict) else None
        automated = (
            principal_kind in ("AI", "AI_AGENT", "SYSTEM")
            and not bool(row.get("has_human_ownership"))
        )
        verified = (
            row["status"] == "COMPLETED"
            and row.get("completion_record") is not None
            and bool(row.get("has_verified_evidence"))
        )
        timing = row.get("timing_payload")
        released = _nonneg_int(timing.get("released_minutes")) if isinstance(timing, dict) else None
        result.append(Work(
            id=row["id"],
            at=_iso(row["created_at"]),
            eligible=row["status"] != "DRAFT",
            verified=verified,
            automated=automated,
            manual_recovery=_is_manual_recovery(row),
            released_minutes=released,
        ))
    return tuple(result)


def _case_resolution(row: dict[str, Any]) -> bool | None:
    complaints = row.get("complaints") or []
    if complaints:
        all_resolved = all(
            isinstance(c, dict)
            and c.get("status") in _RESOLVED_COMPLAINT_STATUSES
            and c.get("resolution") is not None
            for c in complaints
        )
        return True if all_resolved else False
    next_step = row.get("next_step")
    if isinstance(next_step, dict):
        state = next_step.get("resolution_state")
        if state == "RESOLVED":
            return True
        if state == "UNRESOLVED":
            return False
        if state == "UNKNOWN":
            return None
    if row.get("status") == "ARCHIVED" and row.get("has_verified_completed_work"):
        return True
    return None


def _build_case_rows(case_rows: list[dict[str, Any]]) -> tuple[Case, ...]:
    return tuple(
        Case(
            id=row["id"],
            at=_iso(row["created_at"]),
            resolved=_case_resolution(row),
        )
        for row in case_rows
    )


def build_store_sources(
    conn: Any,
    *,
    tenant_id: str,
    store_id: str,
    timezone: str,
    as_of: str,
    version: str,
    promotion: bool = False,
    required_cost_kinds: tuple[str, ...] = (),
    date_basis: str = "order",
    include_kinds: tuple[str, ...] = _VALID_KINDS,
) -> tuple[Source, ...]:
    """Assemble controlled ``Source`` snapshots from formal tenant-scoped DB tables."""
    _require_text(tenant_id, "tenant_id")
    _require_text(store_id, "store_id")
    _require_text(version, "version")
    source_zone(timezone)
    parse_timestamp(as_of)
    if type(promotion) is not bool:
        raise ValueError("explicit promotion flag required")
    if date_basis not in _VALID_DATE_BASES:
        raise ValueError(f"unsupported date_basis: {date_basis!r}")
    if not include_kinds or any(kind not in _VALID_KINDS for kind in include_kinds):
        raise ValueError("include_kinds must be a non-empty subset of ('order', 'work', 'case')")
    if len(set(include_kinds)) != len(include_kinds):
        raise ValueError("duplicate kind in include_kinds")

    sources: list[Source] = []
    for kind in include_kinds:
        if kind == "order":
            order_data = repo.read_improvement_order_rows(conn, tenant_id=tenant_id, as_of=as_of)
            rows: tuple[Order | Work | Case, ...] = _build_order_rows(
                order_data, date_basis=date_basis, required_cost_kinds=required_cost_kinds,
            )
            ref = "platform:billing"
        elif kind == "work":
            work_data = repo.read_improvement_work_rows(conn, tenant_id=tenant_id, as_of=as_of)
            rows = _build_work_rows(work_data)
            ref = "platform:work"
        else:
            case_data = repo.read_improvement_case_rows(conn, tenant_id=tenant_id, as_of=as_of)
            rows = _build_case_rows(case_data)
            ref = "platform:case"
        sources.append(Source(
            tenant_id=tenant_id,
            store_id=store_id,
            ref=ref,
            version=version,
            updated_at=as_of,
            timezone=timezone,
            kind=kind,
            rows=rows,
            status="ok",
            promotion=promotion,
            date_basis=date_basis if kind == "order" else f"{kind}_created",
        ))
    return tuple(sources)


def build_store_sources_for_context(
    ctx: Any,
    *,
    timezone: str,
    as_of: str,
    version: str,
    promotion: bool = False,
    required_cost_kinds: tuple[str, ...] = (),
    date_basis: str = "order",
    include_kinds: tuple[str, ...] = _VALID_KINDS,
) -> tuple[Source, ...]:
    """Read controlled ``Source`` snapshots inside a validated ``StoreSession`` command."""
    ctx.require("MANAGER", "OPERATOR")
    return build_store_sources(
        ctx.conn,
        tenant_id=ctx.tenant,
        store_id=ctx.tenant,
        timezone=timezone,
        as_of=as_of,
        version=version,
        promotion=promotion,
        required_cost_kinds=required_cost_kinds,
        date_basis=date_basis,
        include_kinds=include_kinds,
    )


def summarize_operations_breakdown(work_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Separate denominators, manual-recovery reasons and timing categories."""
    by_status: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    eligible_count = 0
    excluded_draft_count = 0
    automated_verified_count = 0
    manual_recovery_excluded_count = 0

    timing_sums: dict[str, int] = {
        "ai_processing_minutes": 0,
        "external_wait_minutes": 0,
        "human_handling_minutes": 0,
        "released_capacity_minutes": 0,
    }
    timing_counts: dict[str, int] = {key: 0 for key in timing_sums}
    timing_keys = {
        "ai_processing_minutes": "ai_processing_minutes",
        "external_wait_minutes": "external_wait_minutes",
        "human_handling_minutes": "human_handling_minutes",
        "released_capacity_minutes": "released_minutes",
    }

    for row in work_rows:
        status = row["status"]
        by_status[status] += 1
        if status == "DRAFT":
            excluded_draft_count += 1
            continue
        eligible_count += 1
        principal = row.get("principal") or {}
        principal_kind = principal.get("actor_kind") if isinstance(principal, dict) else None
        manual_flags = (
            ("human_ownership", bool(row.get("has_human_ownership"))),
            ("escalation", bool(row.get("has_escalation"))),
            ("human_cost_or_remediation", bool(row.get("has_human_cost"))),
            ("manual_publication_report", bool(row.get("has_manual_publication"))),
            ("thread_handoff", bool(row.get("has_thread_handoff"))),
            ("human_reply", bool(row.get("has_human_reply"))),
            ("voice_transfer", bool(row.get("has_voice_transfer"))),
        )
        has_manual = any(flag for _, flag in manual_flags)
        for label, flag in manual_flags:
            if flag:
                reasons[label] += 1
        verified = (
            status == "COMPLETED"
            and row.get("completion_record") is not None
            and bool(row.get("has_verified_evidence"))
        )
        automated = principal_kind in ("AI", "AI_AGENT", "SYSTEM") and not bool(row.get("has_human_ownership"))
        if verified and automated and not has_manual:
            automated_verified_count += 1
        elif has_manual:
            manual_recovery_excluded_count += 1

        payload = row.get("timing_payload")
        if isinstance(payload, dict):
            for out_key, src_key in timing_keys.items():
                value = _nonneg_int(payload.get(src_key))
                if value is not None:
                    timing_sums[out_key] += value
                    timing_counts[out_key] += 1

    return {
        "eligible_count": eligible_count,
        "excluded_draft_count": excluded_draft_count,
        "automated_verified_count": automated_verified_count,
        "manual_recovery_excluded_count": manual_recovery_excluded_count,
        "by_status": dict(sorted(by_status.items())),
        "manual_recovery_reasons": dict(sorted(reasons.items())),
        "timings": {
            key: (timing_sums[key] if timing_counts[key] else None)
            for key in timing_sums
        },
        "timings_covered": timing_counts,
        "capacity_note": "released_capacity_minutes_is_not_cash_savings",
    }


def summarize_customer_breakdown(case_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize case resolution outcomes without treating silence as satisfaction."""
    topic_counts: Counter[str] = Counter()
    channel_counts: Counter[str] = Counter()
    resolved_count = 0
    unresolved_count = 0
    unknown_outcome_count = 0
    complaint_case_count = 0

    for row in case_rows:
        if row.get("complaints"):
            complaint_case_count += 1
        for ch in row.get("channels") or ():
            if isinstance(ch, str) and ch.strip():
                channel_counts[ch.strip()] += 1
        next_step = row.get("next_step")
        topic = next_step.get("topic") if isinstance(next_step, dict) else None
        if isinstance(topic, str) and topic.strip():
            topic_counts[topic.strip()] += 1
        elif isinstance(row.get("case_type"), str) and row["case_type"].strip():
            topic_counts[row["case_type"].strip()] += 1
        outcome = _case_resolution(row)
        if outcome is True:
            resolved_count += 1
        elif outcome is False:
            unresolved_count += 1
        else:
            unknown_outcome_count += 1

    return {
        "case_denominator": len(case_rows),
        "known_resolution_denominator": resolved_count + unresolved_count,
        "resolved_count": resolved_count,
        "unresolved_count": unresolved_count,
        "unknown_outcome_count": unknown_outcome_count,
        "complaint_case_count": complaint_case_count,
        "topic_counts": dict(sorted(topic_counts.items())),
        "channel_counts": dict(sorted(channel_counts.items())),
        "not_counted_as_satisfied": True,
    }


def _in_window(value: Any, start_dt: datetime | None, end_dt: datetime | None) -> bool:
    if start_dt is None and end_dt is None:
        return True
    instant = value if isinstance(value, datetime) else parse_timestamp(str(value))
    if instant.tzinfo is None:
        raise ValueError("timestamp is missing a timezone offset")
    instant_utc = instant.astimezone(dt_timezone.utc)
    if start_dt is not None and instant_utc < start_dt:
        return False
    if end_dt is not None and instant_utc >= end_dt:
        return False
    return True


def summarize_cost_provenance(
    order_data: dict[str, list[dict[str, Any]]],
    *,
    period_start: str | None = None,
    period_end: str | None = None,
) -> dict[str, Any]:
    """Auditable breakdown of settlement entries and technical/human costs by kind and channel.

    Never treats GMV as revenue, never fills INCOMPLETE costs with zero, and
    respects ``period_end`` cutoffs for ``supersedes_cost_id`` corrections.
    """
    start_dt = parse_timestamp(period_start).astimezone(dt_timezone.utc) if period_start is not None else None
    end_dt = parse_timestamp(period_end).astimezone(dt_timezone.utc) if period_end is not None else None
    if start_dt is not None and end_dt is not None and start_dt >= end_dt:
        raise ValueError("period_start must precede period_end")

    settlement_by_unit: dict[str, dict[str, int]] = {}
    for entry in order_data.get("settlements") or ():
        if not _in_window(entry["occurred_at"], start_dt, end_dt):
            continue
        unit_key = f"{entry['currency']}:{entry['currency_scale_ref']}"
        bucket = settlement_by_unit.setdefault(unit_key, {})
        kind = entry["entry_kind"]
        amt = entry["amount_minor_units"]
        if type(amt) is not int:
            raise ValueError("invalid settlement entry amount")
        bucket[kind] = bucket.get(kind, 0) + amt

    all_costs = list(order_data.get("costs") or ())
    superseded_ids = {
        c["supersedes_cost_id"]
        for c in all_costs
        if c.get("supersedes_cost_id") is not None
        and c.get("cost_status") == "ACTUAL"
        and (end_dt is None or _in_window(c["occurred_at"], None, end_dt))
    }

    costs_by_kind: dict[str, dict[str, Any]] = {}
    costs_by_channel: dict[str, dict[str, Any]] = {}
    unconverted_cost_ids: list[str] = []
    failed_cost_ids: list[str] = []
    cancelled_cost_ids: list[str] = []
    unlinked_order_cost_ids: list[str] = []
    cost_ids_by_outcome: dict[str, list[str]] = {}
    missing_cost_ids: list[str] = []

    for cost in sorted(all_costs, key=lambda c: (str(c["occurred_at"]), str(c["id"]))):
        if cost["id"] in superseded_ids:
            continue
        if not _in_window(cost["occurred_at"], start_dt, end_dt):
            continue
        cost_id = str(cost["id"])
        kind = str(cost["cost_kind"])
        status = str(cost["cost_status"])
        outcome = str(cost["outcome"])
        ev = cost.get("evidence") if isinstance(cost.get("evidence"), dict) else {}
        channel = str(ev.get("channel")).strip() if isinstance(ev.get("channel"), str) and str(ev.get("channel")).strip() else "UNSPECIFIED"
        thread_id = ev.get("thread_id") if isinstance(ev.get("thread_id"), str) and ev.get("thread_id").strip() else None

        kind_bucket = costs_by_kind.setdefault(kind, {
            "actual_by_unit": {},
            "estimated_by_unit": {},
            "incomplete_count": 0,
            "incomplete_cost_ids": [],
            "manual_remediation_count": 0,
            "by_outcome": {},
            "by_channel": {},
            "source_ids": [],
            "corrections": [],
        })
        channel_bucket = costs_by_channel.setdefault(channel, {
            "actual_by_unit": {},
            "estimated_by_unit": {},
            "incomplete_cost_ids": [],
            "source_ids": [],
            "thread_ids": [],
        })

        kind_bucket["source_ids"].append(cost_id)
        channel_bucket["source_ids"].append(cost_id)
        if thread_id is not None and thread_id not in channel_bucket["thread_ids"]:
            channel_bucket["thread_ids"].append(thread_id)
        kind_bucket["by_outcome"][outcome] = kind_bucket["by_outcome"].get(outcome, 0) + 1
        kind_bucket["by_channel"][channel] = kind_bucket["by_channel"].get(channel, 0) + 1
        if cost.get("manual_remediation") or kind == "HUMAN":
            kind_bucket["manual_remediation_count"] += 1
        if cost.get("supersedes_cost_id") is not None:
            kind_bucket["corrections"].append({
                "id": cost_id,
                "supersedes_cost_id": str(cost["supersedes_cost_id"]),
            })
        cost_ids_by_outcome.setdefault(outcome, []).append(cost_id)
        if outcome == "UNCONVERTED":
            unconverted_cost_ids.append(cost_id)
        elif outcome == "FAILED":
            failed_cost_ids.append(cost_id)
        elif outcome == "CANCELLED":
            cancelled_cost_ids.append(cost_id)
        order_ref = cost.get("order_id")
        if order_ref is None or (isinstance(order_ref, str) and not order_ref.strip()):
            unlinked_order_cost_ids.append(cost_id)

        if status == "INCOMPLETE":
            kind_bucket["incomplete_count"] += 1
            kind_bucket["incomplete_cost_ids"].append(cost_id)
            channel_bucket["incomplete_cost_ids"].append(cost_id)
            missing_cost_ids.append(cost_id)
        elif status == "ACTUAL":
            unit_key = f"{cost['currency']}:{cost['currency_scale_ref']}"
            amt = cost["amount_minor_units"]
            if type(amt) is not int or amt < 0:
                raise ValueError("invalid actual cost amount")
            kind_bucket["actual_by_unit"][unit_key] = kind_bucket["actual_by_unit"].get(unit_key, 0) + amt
            channel_bucket["actual_by_unit"][unit_key] = channel_bucket["actual_by_unit"].get(unit_key, 0) + amt
        elif status == "ESTIMATED":
            unit_key = f"{cost['currency']}:{cost['currency_scale_ref']}"
            amt = cost["amount_minor_units"]
            if type(amt) is not int or amt < 0:
                raise ValueError("invalid estimated cost amount")
            kind_bucket["estimated_by_unit"][unit_key] = kind_bucket["estimated_by_unit"].get(unit_key, 0) + amt
            channel_bucket["estimated_by_unit"][unit_key] = channel_bucket["estimated_by_unit"].get(unit_key, 0) + amt
        else:
            raise ValueError(f"unsupported cost_status: {status!r}")

    for bucket in costs_by_channel.values():
        bucket["thread_ids"].sort()

    return {
        "period_start": period_start,
        "period_end": period_end,
        "settlement_by_unit": {k: dict(sorted(v.items())) for k, v in sorted(settlement_by_unit.items())},
        "costs_by_kind": {
            k: {
                **v,
                "actual_by_unit": dict(sorted(v["actual_by_unit"].items())),
                "estimated_by_unit": dict(sorted(v["estimated_by_unit"].items())),
                "by_outcome": dict(sorted(v["by_outcome"].items())),
                "by_channel": dict(sorted(v["by_channel"].items())),
            }
            for k, v in sorted(costs_by_kind.items())
        },
        "costs_by_channel": {
            k: {
                **v,
                "actual_by_unit": dict(sorted(v["actual_by_unit"].items())),
                "estimated_by_unit": dict(sorted(v["estimated_by_unit"].items())),
            }
            for k, v in sorted(costs_by_channel.items())
        },
        "unconverted_cost_ids": unconverted_cost_ids,
        "failed_cost_ids": failed_cost_ids,
        "cancelled_cost_ids": cancelled_cost_ids,
        "unlinked_order_cost_ids": unlinked_order_cost_ids,
        "cost_ids_by_outcome": dict(sorted(cost_ids_by_outcome.items())),
        "missing_cost_ids": missing_cost_ids,
        "gmv_is_not_revenue": True,
        "missing_cost_is_not_zero": True,
    }
