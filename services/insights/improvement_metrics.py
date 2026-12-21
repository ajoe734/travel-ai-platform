"""FV1-IMPROVEMENT 的受控查詢。每筆輸出可交給 record_observation(conn, **item)。

每個來源提供一版快照。訂單日期、工作納入日期、案件建立日期各按來源
當地日切分。verified_order_id 只接受上游已核實的同店訂單關聯，工作與
案件 id 為店內正式識別碼。正式數值衝突須由上游主系統釐清。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timezone
from typing import Iterable, Literal
from zoneinfo import ZoneInfo

from services.authorization.temporal import parse_timestamp


@dataclass(frozen=True)
class CostRecord:
    """One immutable billing cost event attached to a converted order.

    ``Order.costs`` remains the compatible snapshot summary, while these
    records retain the formal ids and correction chain needed to reconstruct
    an earlier reporting period from a later source snapshot.
    """

    id: str
    at: str
    cost_kind: str
    cost_status: Literal["ACTUAL", "ESTIMATED", "INCOMPLETE"]
    amount_minor_units: int | None
    currency: str | None
    currency_scale_ref: str | None
    supersedes_cost_id: str | None = None


@dataclass(frozen=True)
class Order:
    """同幣最小單位。成本須列出所有適用項，未取得填 None，空表表示未取得。"""

    id: str
    at: str
    currency: str
    currency_scale_ref: str = field(kw_only=True)
    revenue: int
    refund: int
    costs: dict[str, int | None]
    verified_order_id: str | None = None
    # Actual costs, estimated costs and missing final usage have distinct
    # accounting meanings.  In particular, an estimate must never make the
    # known-cost contribution look complete.
    estimated_costs: dict[str, int] = field(default_factory=dict, kw_only=True)
    missing_costs: tuple[str, ...] = field(default=(), kw_only=True)
    # A payment-basis snapshot may split one verified order into several
    # captured-payment allocations. This formal payment id lets replicas
    # deduplicate the same slice without inferring a proportion.
    allocation_id: str | None = field(default=None, kw_only=True)
    # A refund belongs to a payment in formal billing data. A legacy/external
    # snapshot lacking that binding must leave adjusted revenue unknown.
    missing_refund_allocation: bool = field(default=False, kw_only=True)
    # Sources sometimes expose a whole-order snapshot alongside formally
    # identified payment allocations.  A non-reconcilable whole-order
    # snapshot must never become a second sale; retain the gap explicitly.
    unreconciled_order_snapshot: bool = field(default=False, kw_only=True)
    # Formal billing events are deliberately separate from the aggregate cost
    # map: a later correction must not rewrite a closed earlier period.
    cost_records: tuple[CostRecord, ...] = field(default=(), kw_only=True)
    # Required kinds are retained separately from a later snapshot summary so
    # a period before the first matching event stays incomplete.
    required_cost_kinds: tuple[str, ...] = field(default=(), kw_only=True)
    # Names which this same formal source derived from ``cost_records``. They
    # are distinct from another source's independent ``missing_costs`` summary.
    formal_summary_missing_costs: tuple[str, ...] = field(default=(), kw_only=True)
    # `_unique_rows` records the subset declared independently by another
    # source.  It is deliberately separate from the compatible formal
    # snapshot summary above: equal cost-kind names do not establish that the
    # two sources describe the same missing usage.
    independent_missing_costs: tuple[str, ...] = field(default=(), kw_only=True)
    # `_unique_rows` records `(status, kind)` summary keys whose amount was
    # formally explained by same-unit `cost_records` on at least one source.
    # `_effective_order_costs` suppresses only those explained summaries (or
    # summaries explained by `order`'s own non-superseded same-unit records)
    # so an independent local-unit summary is never erased by foreign-unit or
    # superseded formal events.
    formal_explained_summaries: tuple[tuple[str, str], ...] = field(default=(), kw_only=True)
    # Internal period rows can carry a later order-scoped cost without
    # manufacturing another sale or order denominator.
    cost_only: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class NonOrderCost:
    """正式成本列；沒有訂單關聯時不虛構收入或訂單分母。"""

    id: str
    case_id: str
    at: str
    cost_kind: str
    cost_status: Literal["ACTUAL", "ESTIMATED", "INCOMPLETE"]
    outcome: str
    manual_remediation: bool
    amount_minor_units: int | None
    currency: str | None
    currency_scale_ref: str | None
    supersedes_cost_id: str | None = None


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
    rows: tuple[Order | NonOrderCost | Work | Case, ...] = ()
    status: Literal["ok", "partial", "failed", "disconnected"] = "ok"
    promotion: bool = False
    # Store builders record the actual timestamp semantics used for a source.
    # ``None`` keeps older/external snapshots compatible; it may only join a
    # group whose explicit sources agree on one basis.
    date_basis: str | None = None


_SOURCE_STATUSES = ("ok", "partial", "failed", "disconnected")


def _require_text(*values):
    if any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("missing identity or source metadata")


def _snapshot_index(entries, ref_key):
    if not isinstance(entries, list) or not entries:
        raise ValueError("expected source snapshots")
    index = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("invalid source snapshot")
        ref, version, status = entry.get(ref_key), entry.get("version"), entry.get("status")
        _require_text(ref, version)
        if ref in index or status not in _SOURCE_STATUSES:
            raise ValueError("duplicate source or invalid status")
        index[ref] = (version, status)
    return index


def validate_source_binding(observed_facts, evidence_refs, coverage):
    """每筆量測只涵蓋一種來源類別。按原始識別比對，不改寫雜湊輸入。"""
    if _snapshot_index(observed_facts, "source_ref") != _snapshot_index(evidence_refs, "ref"):
        raise ValueError("inconsistent source snapshots")
    if any(type(entry.get("promotion")) is not bool for entry in evidence_refs):
        raise ValueError("explicit promotion flag required")
    if not isinstance(coverage, dict) or coverage.get("promotion") is not any(
            entry["promotion"] for entry in evidence_refs):
        raise ValueError("inconsistent promotion coverage")


def _validate(row):
    _require_text(row.id)
    if isinstance(row, Order):
        if row.verified_order_id is not None:
            _require_text(row.verified_order_id)
        if row.allocation_id is not None:
            _require_text(row.allocation_id)
        if type(row.missing_refund_allocation) is not bool:
            raise ValueError("explicit refund allocation state required")
        if type(row.unreconciled_order_snapshot) is not bool:
            raise ValueError("explicit order snapshot reconciliation state required")
        if type(row.cost_only) is not bool:
            raise ValueError("explicit cost-only state required")
        _require_text(row.currency, *row.costs, *row.estimated_costs, *row.missing_costs,
                      *row.required_cost_kinds, *row.formal_summary_missing_costs)
        if not isinstance(row.currency_scale_ref, str) or not row.currency_scale_ref.strip():
            raise ValueError("missing currency_scale_ref: verify source snapshot")
        amounts = [row.revenue, row.refund, *(v for v in row.costs.values() if v is not None),
                   *row.estimated_costs.values()]
        if any(type(v) is not int or v < 0 for v in amounts):
            raise ValueError("expected nonnegative integer minor units")
        for cost in row.cost_records:
            _validate_cost_record(cost)
    elif isinstance(row, NonOrderCost):
        _require_text(row.case_id, row.cost_kind, row.cost_status, row.outcome)
        if type(row.manual_remediation) is not bool:
            raise ValueError("explicit manual remediation state required")
        if row.cost_status == "INCOMPLETE":
            if any(value is not None for value in
                   (row.amount_minor_units, row.currency, row.currency_scale_ref)):
                raise ValueError("incomplete cost must not have an amount or currency")
        elif (type(row.amount_minor_units) is not int or row.amount_minor_units < 0
              or not isinstance(row.currency, str) or not row.currency.strip()
              or not isinstance(row.currency_scale_ref, str) or not row.currency_scale_ref.strip()):
            raise ValueError("final or estimated cost requires nonnegative money")
        if row.supersedes_cost_id is not None:
            _require_text(row.supersedes_cost_id)
    elif isinstance(row, Work):
        if any(type(v) is not bool for v in
               (row.eligible, row.verified, row.automated, row.manual_recovery)):
            raise ValueError("explicit work flags required")
        if row.released_minutes is not None and (
                type(row.released_minutes) is not int or row.released_minutes < 0):
            raise ValueError("invalid released minutes")
    elif row.resolved is not None and type(row.resolved) is not bool:
        raise ValueError("invalid case resolution")


def _validate_cost_record(cost: CostRecord) -> None:
    _require_text(cost.id, cost.cost_kind, cost.cost_status)
    parse_timestamp(cost.at)
    if cost.cost_status == "INCOMPLETE":
        if any(value is not None for value in
               (cost.amount_minor_units, cost.currency, cost.currency_scale_ref)):
            raise ValueError("incomplete cost must not have an amount or currency")
    elif (type(cost.amount_minor_units) is not int or cost.amount_minor_units < 0
          or not isinstance(cost.currency, str) or not cost.currency.strip()
          or not isinstance(cost.currency_scale_ref, str) or not cost.currency_scale_ref.strip()):
        raise ValueError("final or estimated cost requires nonnegative money")
    if cost.supersedes_cost_id is not None:
        _require_text(cost.supersedes_cost_id)


def _formal_summary_explains(order: Order, status: str, name: str,
                             amount: int | None) -> bool:
    """Whether this order's own non-superseded same-unit events explain a summary.

    A formal event from another source, or from a different currency/scale, is
    deliberately insufficient: it may validate an equal summary, but cannot
    turn a different or unlinked local-unit summary into a stale snapshot.
    Corrections follow the same explicit ``supersedes_cost_id`` rule as the
    source builder.
    """
    if amount is None:
        return False
    superseded = {
        cost.supersedes_cost_id for cost in order.cost_records
        if cost.cost_status == "ACTUAL" and cost.supersedes_cost_id is not None
    }
    matching = [
        cost for cost in order.cost_records
        if cost.id not in superseded
        and cost.cost_status == status
        and cost.cost_kind.lower() == name
        and (cost.currency, cost.currency_scale_ref) ==
        (order.currency, order.currency_scale_ref)
    ]
    return bool(matching) and sum(cost.amount_minor_units for cost in matching) == amount


def _unique_rows(sources, start=None, end=None, *, reconciliation_order_ids=(),
                 aggregate_context_order_ids=()):
    """Deduplicate rows in a measurement interval and needed payment context.

    An in-interval aggregate admits its verified allocations as reconciliation
    evidence; an in-interval allocation also admits its whole-order snapshot.
    Context rows are never measurements until the caller applies the interval
    after reconciliation.  This preserves an aggregate's explicit
    refund/snapshot gap on a later payment without admitting an aggregate for
    an order that has no in-interval formal allocation.
    """
    # A final correction is effective only after it is visible before this
    # interval's exclusive upper bound.  This is deliberately evaluated from
    # the complete source snapshot, not just in-interval rows.
    superseded_cost_ids = {
        row.supersedes_cost_id
        for source in sources
        if source.status not in ("failed", "disconnected")
        for row in source.rows
        if isinstance(row, NonOrderCost) and row.cost_status == "ACTUAL"
        and row.supersedes_cost_id is not None
        and (end is None or parse_timestamp(row.at) < end)
    }
    unique = {}
    local_ids = {}
    # Keep every source's compatible-summary assertion while merging a
    # verified Order.  ``unique[key]`` is an aggregate and therefore cannot
    # tell whether a particular amount came from a formal event in *that*
    # source or merely from a PMS summary.  Losing that distinction made an
    # arbitrary formal event exempt a later, unrelated PMS amount depending
    # on source order.
    summary_declarations = defaultdict(lambda: defaultdict(list))

    def declare_summaries(key, order: Order) -> None:
        for status, summary in (("ACTUAL", order.costs),
                                ("ESTIMATED", order.estimated_costs)):
            for name, amount in summary.items():
                declarations = summary_declarations[key][(status, name)]
                explained = _formal_summary_explains(order, status, name, amount)
                for existing, existing_explained in declarations:
                    if (amount is not None and existing not in (None, amount)
                            and not (explained and existing_explained)):
                        error = ("conflicting order costs" if status == "ACTUAL" else
                                 "conflicting estimated order costs")
                        raise ValueError(error)
                declarations.append((amount, explained))

    reconciliation_order_ids = frozenset(reconciliation_order_ids)
    aggregate_context_order_ids = frozenset(aggregate_context_order_ids)
    for source in sources:
        if source.status in ("failed", "disconnected"):
            continue  # 不重用失敗來源的舊快照
        for row in source.rows:
            if not isinstance(row, {"order": (Order, NonOrderCost), "work": Work,
                                    "case": Case}[source.kind]):
                raise ValueError("source kind mismatch")
            instant = parse_timestamp(row.at)
            if start is not None and end is None:
                raise ValueError("expected an upper period bound")
            in_interval = not ((start is not None and instant < start)
                              or (end is not None and instant >= end))
            # Reconciliation context is restricted to a verified order with
            # an in-interval formal row.  It includes both its allocations
            # and aggregate snapshots: the latter can carry a refund or
            # reconciliation gap that must survive when the payment is the
            # only measured row.  Other out-of-window rows remain isolated.
            reconciliation_context = isinstance(row, Order) and (
                (row.allocation_id is not None
                 and row.verified_order_id in reconciliation_order_ids)
                or (row.allocation_id is None
                    and row.verified_order_id in aggregate_context_order_ids)
            )
            if not in_interval and not reconciliation_context:
                continue
            if isinstance(row, NonOrderCost) and row.id in superseded_cost_ids:
                continue
            _validate(row)
            key = (("cost", row.id) if isinstance(row, NonOrderCost) else (row.id,))
            if isinstance(row, Order):
                local = (source.ref, row.id)
                # Keep identity domains disjoint.  A source-local, unlinked
                # row such as ("o", "p1") is evidence of a separate payment,
                # not a replica of the formally linked (verified="o",
                # allocation="p1") payment.
                key = (("allocation", row.verified_order_id, row.allocation_id)
                       if row.verified_order_id and row.allocation_id else
                       (("verified", row.verified_order_id)
                        if row.verified_order_id else ("local", *local)))
                if local_ids.setdefault(local, key) != key:
                    raise ValueError("inconsistent order link")
                # Preserve provenance before replacing this source row with
                # the cross-source aggregate below.
                declare_summaries(key, row)
            if key not in unique:
                unique[key] = row
                continue
            previous = unique[key]
            if isinstance(row, Order):
                if parse_timestamp(previous.at) != instant:
                    raise ValueError("conflicting order timestamp")
                if row.currency_scale_ref != previous.currency_scale_ref:
                    raise ValueError("conflicting order currency_scale_ref: verify source snapshots")
                if (row.currency, row.revenue, row.refund) != (
                        previous.currency, previous.revenue, previous.refund):
                    raise ValueError("conflicting order amounts")
                cost_records = {cost.id: cost for cost in previous.cost_records}
                for cost in row.cost_records:
                    existing = cost_records.get(cost.id)
                    if existing is not None and existing != cost:
                        raise ValueError("conflicting order cost record")
                    cost_records[cost.id] = cost
                # Conflicts have already been checked against the original
                # source declarations above.  Keep the compatible summary
                # value only for legacy/no-event inputs; formal events are
                # recomputed by `_effective_order_costs`.
                def merge_summary(left, right):
                    merged = left.copy()
                    for name, amount in right.items():
                        if merged.get(name) is None:
                            merged[name] = amount
                    return merged

                costs = merge_summary(previous.costs, row.costs)
                # A same-kind ACTUAL amount is not proof that an ESTIMATED
                # usage is the same usage.  The billing boundary removes only
                # a formally superseded INCOMPLETE record, so independent
                # estimates must remain visible as an incompleteness gap.
                estimates = merge_summary(previous.estimated_costs, row.estimated_costs)
                # A distinct INCOMPLETE usage is not made whole by another
                # usage of the same kind; only repository finalization removes it.
                unique[key] = replace(
                    previous,
                    costs=costs,
                    estimated_costs=estimates,
                    missing_costs=tuple(sorted(set(previous.missing_costs) | set(row.missing_costs))),
                    required_cost_kinds=tuple(sorted(
                        set(previous.required_cost_kinds) | set(row.required_cost_kinds))),
                    formal_summary_missing_costs=tuple(sorted(
                        set(previous.formal_summary_missing_costs)
                        | set(row.formal_summary_missing_costs))),
                    independent_missing_costs=tuple(sorted(
                        set(previous.independent_missing_costs)
                        | (set(previous.missing_costs)
                           - set(previous.formal_summary_missing_costs)
                           - set(previous.required_cost_kinds))
                        | set(row.independent_missing_costs)
                        | (set(row.missing_costs)
                           - set(row.formal_summary_missing_costs)
                           - set(row.required_cost_kinds)))),
                    cost_records=tuple(sorted(cost_records.values(),
                                              key=lambda cost: (parse_timestamp(cost.at), cost.id))),
                    missing_refund_allocation=(previous.missing_refund_allocation
                                               or row.missing_refund_allocation),
                    unreconciled_order_snapshot=(previous.unreconciled_order_snapshot
                                                 or row.unreconciled_order_snapshot),
                )
            elif parse_timestamp(previous.at) != instant or replace(previous, at=row.at) != row:
                raise ValueError("conflicting work or case snapshot")
    for key, row in list(unique.items()):
        if not isinstance(row, Order):
            continue
        explained_keys = tuple(sorted(
            pair for pair, declarations in summary_declarations[key].items()
            if any(explained for _, explained in declarations)
        ))
        if explained_keys:
            unique[key] = replace(row, formal_explained_summaries=explained_keys)
    return _reconcile_order_granularity(list(unique.values()))


def _same_order_amounts(left: Order, right: Order) -> bool:
    """Compare quantities that identify an allocation without copying it."""
    return (left.currency, left.currency_scale_ref, left.revenue, left.refund) == (
        right.currency, right.currency_scale_ref, right.revenue, right.refund)


def _reconcile_order_granularity(rows):
    """Remove verified whole-order replicas when payment allocations prove them.

    An allocation id is authoritative for a payment slice, but external PMS
    snapshots can legitimately carry only the verified order id.  If that
    snapshot equals all known slices, or exactly one same-time slice, it is a
    replica rather than another order.  Anything else is excluded from sums
    and leaves a visible reconciliation gap instead of inventing an allocation.
    """
    grouped = defaultdict(list)
    passthrough = []
    for row in rows:
        if isinstance(row, Order) and row.verified_order_id:
            grouped[row.verified_order_id].append(row)
        else:
            passthrough.append(row)

    reconciled = list(passthrough)
    for verified_order_id in sorted(grouped):
        group = grouped[verified_order_id]
        allocations = [row for row in group if row.allocation_id is not None]
        aggregates = [row for row in group if row.allocation_id is None]
        if not allocations or not aggregates:
            reconciled.extend(group)
            continue

        # The formal payment slices are the only rows permitted to contribute
        # when a second source has not proved an alternative whole-order view.
        unresolved = False
        allocation_units = {(row.currency, row.currency_scale_ref) for row in allocations}
        if len(allocation_units) != 1:
            unresolved = True
        else:
            currency, scale = next(iter(allocation_units))
            total_revenue = sum(row.revenue for row in allocations)
            total_refund = sum(row.refund for row in allocations)
            for aggregate in aggregates:
                # Order-scoped costs cannot be assigned to a payment date
                # merely because a source also has payment allocations.  Do
                # not lose those facts, but keep the allocation result
                # partial until an upstream source supplies a formal link.
                carries_unallocated_cost = bool(
                    aggregate.costs or aggregate.estimated_costs
                    or set(aggregate.missing_costs) - {"payment_cost_allocation"}
                )
                is_total_replica = (
                    (aggregate.currency, aggregate.currency_scale_ref) == (currency, scale)
                    and (aggregate.revenue, aggregate.refund) == (total_revenue, total_refund)
                )
                is_slice_replica = any(
                    _same_order_amounts(aggregate, allocation)
                    and parse_timestamp(aggregate.at) == parse_timestamp(allocation.at)
                    for allocation in allocations
                )
                # A source may prove the amount is a replica while also
                # explicitly reporting that its whole-order snapshot has not
                # reconciled.  Retain that gap on the authoritative slices;
                # otherwise amount equality would incorrectly claim complete
                # coverage.
                if (aggregate.unreconciled_order_snapshot or carries_unallocated_cost
                        or not (is_total_replica or is_slice_replica)):
                    unresolved = True

        # A whole-order snapshot can be an amount replica while still saying
        # that its refund has no formal payment allocation.  Do not retain it
        # as a second order, but carry that uncertainty to the authoritative
        # payment slices: no slice may claim a known adjusted-revenue result.
        missing_refund_allocation = any(
            aggregate.missing_refund_allocation for aggregate in aggregates)
        if unresolved:
            reconciled.extend(replace(
                row,
                missing_refund_allocation=(row.missing_refund_allocation
                                           or missing_refund_allocation),
                unreconciled_order_snapshot=True,
            ) for row in allocations)
        else:
            reconciled.extend(replace(
                row,
                missing_refund_allocation=(row.missing_refund_allocation
                                           or missing_refund_allocation),
            ) for row in allocations)
    return reconciled


def _effective_order_costs(order: Order, cutoff: datetime, start: datetime | None = None,
                           *, include_currency_mismatch: bool = True):
    """Return a period-effective cost view while retaining compatible summaries.

    Foreign-currency or different-scale formal records are returned separately
    so callers keep order-unit ``*_currency_mismatch``/partial flags without
    converting money or attaching foreign-unit ids to the order's unit.
    """
    if not order.cost_records or order.allocation_id is not None:
        return (order.costs, order.estimated_costs, order.missing_costs, (), (), ())
    visible = [cost for cost in order.cost_records if parse_timestamp(cost.at) < cutoff]
    superseded = {
        cost.supersedes_cost_id for cost in visible
        if cost.cost_status == "ACTUAL" and cost.supersedes_cost_id is not None
    }
    active = [cost for cost in visible
              if cost.id not in superseded
              and (start is None or parse_timestamp(cost.at) >= start)]
    order_unit = (order.currency, order.currency_scale_ref)
    local_active = [
        cost for cost in active
        if cost.cost_status == "INCOMPLETE"
        or (cost.currency, cost.currency_scale_ref) == order_unit
    ]
    foreign_active = [
        cost for cost in active
        if cost.cost_status in ("ACTUAL", "ESTIMATED")
        and (cost.currency, cost.currency_scale_ref) != order_unit
    ]
    # Aggregate maps can be a compatible summary of a formal CostRecord, but
    # a second source can also report independent estimated usage of the same
    # kind.  A formal ACTUAL never proves that such an estimate is the same
    # usage.  Only suppress a summary where a formal record of the *same
    # status* already accounts for it; INCOMPLETE follows the same rule below.
    formal_names_by_status = defaultdict(set)
    for cost in order.cost_records:
        formal_names_by_status[cost.cost_status].add(cost.cost_kind.lower())
    explained_summaries = set(order.formal_explained_summaries)
    costs = {
        name: amount for name, amount in order.costs.items()
        if ("ACTUAL", name) not in explained_summaries
        and not _formal_summary_explains(order, "ACTUAL", name, amount)
    }
    estimates = {
        name: amount for name, amount in order.estimated_costs.items()
        if ("ESTIMATED", name) not in explained_summaries
        and not _formal_summary_explains(order, "ESTIMATED", name, amount)
    }
    # An independent source can declare a gap after `_unique_rows` combines
    # its summary with billing's correction history.  Retain its provenance
    # before applying the formal-summary de-duplication: equal kind names do
    # not make the two declarations interchangeable.
    formal_names = set().union(*formal_names_by_status.values())
    independent_missing = (
        set(order.independent_missing_costs)
        | (set(order.missing_costs) - set(order.formal_summary_missing_costs)
           - set(order.required_cost_kinds)))
    missing = list(independent_missing)
    missing.extend(name for name in order.formal_summary_missing_costs
                   if not (name in formal_names_by_status["INCOMPLETE"]
                           or any(name == f"{kind}_currency_mismatch"
                                  for kind in formal_names)))
    grouped = defaultdict(list)
    for cost in active:
        grouped[cost.cost_kind.lower()].append(cost)
    for name, events in grouped.items():
        if any(event.cost_status == "INCOMPLETE" for event in events):
            missing.append(name)
        for status, target in (("ACTUAL", costs), ("ESTIMATED", estimates)):
            selected = [event for event in events if event.cost_status == status]
            same_unit = [event for event in selected
                         if (event.currency, event.currency_scale_ref) == order_unit]
            if include_currency_mismatch and len(same_unit) != len(selected):
                missing.append(f"{name}_currency_mismatch")
            if same_unit:
                total = sum(event.amount_minor_units for event in same_unit)
                if name in target and target[name] not in (None, total):
                    error = ("conflicting order costs" if status == "ACTUAL" else
                             "conflicting estimated order costs")
                    raise ValueError(error)
                target[name] = total
    for name in order.required_cost_kinds:
        if (name not in costs and name not in estimates and name not in grouped
                and name not in missing):
            missing.append(name)
    return (costs, estimates, tuple(sorted(missing)),
            tuple(cost.id for cost in local_active),
            tuple({(cost.id, cost.supersedes_cost_id) for cost in local_active
                   if cost.supersedes_cost_id is not None}),
            tuple(foreign_active))


def _order_cost_carriers(sources, start: datetime, end: datetime, measured_cost_ids: set[str]):
    """Carry late formal order costs without reconciling unrelated order snapshots.

    An order identity can legitimately gain a later payment/source snapshot.
    `_unique_rows` therefore reconciles it only in its measurement interval.
    Cost records are immutable event identities, so the later event can be
    deduplicated independently and represented as a zero-denominator carrier.
    """
    carriers: dict[str, tuple[Order, dict[str, CostRecord], set[str]]] = {}
    formal_costs: dict[str, CostRecord] = {}
    for source in sources:
        if source.status in ("failed", "disconnected"):
            continue
        for order in source.rows:
            if not isinstance(order, Order):
                continue
            _validate(order)
            for cost in order.cost_records:
                previous = formal_costs.get(cost.id)
                if previous is not None and previous != cost:
                    raise ValueError("conflicting order cost record")
                formal_costs[cost.id] = cost
                carrier_id = order.verified_order_id or order.id
                template, records, in_period_ids = carriers.get(
                    carrier_id, (order, {}, set()))
                records[cost.id] = cost
                if start <= parse_timestamp(cost.at) < end and cost.id not in measured_cost_ids:
                    in_period_ids.add(cost.id)
                carriers[carrier_id] = (template, records, in_period_ids)
    return tuple(
        replace(
            order, id=f"{carrier_id}:cost:{min(in_period_ids)}",
            revenue=0, refund=0, costs={}, estimated_costs={}, missing_costs=(),
            # This is an event carrier, not another snapshot of the order.
            # In particular, do not inherit required or independently declared
            # gaps from whichever source happened to be selected as the
            # template.  Those belong to that source's own measurement
            # interval.  `_effective_order_costs` reconstructs this carrier's
            # missing state solely from formal events active in this interval.
            allocation_id=None, required_cost_kinds=(),
            formal_summary_missing_costs=(), independent_missing_costs=(),
            formal_explained_summaries=(),
            missing_refund_allocation=False, unreconciled_order_snapshot=False,
            cost_records=tuple(sorted(records.values(), key=lambda cost: (parse_timestamp(cost.at), cost.id))),
            cost_only=True,
        )
        for carrier_id, (order, records, in_period_ids) in sorted(carriers.items())
        if in_period_ids
    )


def _deduplicate_order_cost_representations(rows):
    """Suppress a NonOrderCost only when the same formal CostRecord is present.

    An unpaid source can expose an order-linked cost as ``NonOrderCost`` while
    a later captured-payment source exposes that *same* billing record on its
    ``Order``. These are alternate representations, not two uses. Compare the
    complete common formal identity before suppressing the former so a corrupt
    cross-source record is never silently accepted.
    """
    formal = {}
    for row in rows:
        if not isinstance(row, Order):
            continue
        for cost in row.cost_records:
            previous = formal.get(cost.id)
            if previous is not None and previous != cost:
                raise ValueError("conflicting order cost record")
            formal[cost.id] = cost

    unique = []
    for row in rows:
        if not isinstance(row, NonOrderCost) or row.id not in formal:
            unique.append(row)
            continue
        cost = formal[row.id]
        if (row.at, row.cost_kind, row.cost_status, row.amount_minor_units,
                row.currency, row.currency_scale_ref, row.supersedes_cost_id) != (
                    cost.at, cost.cost_kind, cost.cost_status, cost.amount_minor_units,
                    cost.currency, cost.currency_scale_ref, cost.supersedes_cost_id):
            raise ValueError("conflicting formal cost representation")
    return unique


def _measures(kind, rows, cutoff, start=None):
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
        by_unit = defaultdict(list)
        foreign_order_costs_by_unit: dict[tuple[str, str], dict[str, CostRecord]] = defaultdict(dict)
        seen_foreign_order_costs: dict[str, CostRecord] = {}
        effective_by_order: dict[int, tuple] = {}
        measured_verified_order_ids = {
            row.verified_order_id for row in rows
            if isinstance(row, Order) and not row.cost_only and row.verified_order_id is not None
        }
        unpriced_non_order_costs = [
            row for row in rows
            if isinstance(row, NonOrderCost) and row.currency is None
        ]
        for row in rows:
            if isinstance(row, Order):
                include_mismatch = (
                    not row.cost_only
                    or (row.verified_order_id is not None
                        and row.verified_order_id in measured_verified_order_ids)
                )
                effective = _effective_order_costs(
                    row, cutoff, start=start, include_currency_mismatch=include_mismatch)
                costs, estimated_costs, missing_costs, source_ids, _, foreign_costs = effective
                for cost in foreign_costs:
                    previous = seen_foreign_order_costs.get(cost.id)
                    if previous is not None and previous != cost:
                        raise ValueError("conflicting order cost record")
                    seen_foreign_order_costs[cost.id] = cost
                    foreign_order_costs_by_unit[cost.currency, cost.currency_scale_ref][cost.id] = cost
                if row.cost_only and not (costs or estimated_costs or missing_costs or source_ids):
                    continue
                effective_by_order[id(row)] = effective
                by_unit[row.currency, row.currency_scale_ref].append(row)
            else:
                by_unit[row.currency, row.currency_scale_ref].append(row)
        all_units = set(by_unit) | set(foreign_order_costs_by_unit)
        for currency, scale in sorted(all_units, key=lambda unit: (unit[0] is not None, unit)) or [(None, None)]:
            unit_rows = by_unit[currency, scale]
            all_orders = [row for row in unit_rows if isinstance(row, Order)]
            orders = [row for row in all_orders if not row.cost_only]
            cost_only_orders = [row for row in all_orders if row.cost_only]
            non_order_costs = [row for row in unit_rows if isinstance(row, NonOrderCost)]
            foreign_order_costs = tuple(sorted(
                foreign_order_costs_by_unit[currency, scale].values(),
                key=lambda cost: (parse_timestamp(cost.at), cost.id),
            ))
            # A payment allocation is not another order.  Keep the order
            # denominator stable for same-day split captures and across-period
            # totals, while each allocation still contributes its own amount.
            # Payment allocations carry amounts independently but remain one
            # order for order-level coverage.  An external row with no
            # verified link cannot be collapsed with another such row.
            order_keys = [(("verified", order.verified_order_id)
                           if order.verified_order_id else ("unlinked-row", index))
                          for index, order in enumerate(orders)]
            count = len(set(order_keys))
            links = {"unlinked_orders": sum(o.verified_order_id is None for o in orders)}
            gross = sum(o.revenue for o in orders)
            refunds = sum(o.refund for o in orders)
            missing_refunds = sum(o.missing_refund_allocation for o in orders)
            unreconciled_snapshots = sum(o.unreconciled_order_snapshot for o in orders)
            # Cost-only rows are deliberately not synthetic zero-value sales.
            # Without an order denominator there is no formal revenue from
            # which to claim a net result.
            revenue = gross - refunds if count and not missing_refunds else None
            unit = {"currency": currency, "currency_scale_ref": scale, "unit": "minor"}
            yield ("Revenue", "refund_adjusted_revenue", "orders", count, count,
                   {"value": revenue if count else None, "revenue": gross if count else None,
                    "refund": refunds if count and not missing_refunds else None, **unit},
                   {**links, "missing_refund_allocations": missing_refunds,
                    "unreconciled_order_snapshots": unreconciled_snapshots})
            missing = Counter()
            estimates = Counter()
            known = []
            order_cost_source_ids = set()
            order_cost_corrections = set()
            for order in (*orders, *cost_only_orders):
                costs, estimated_costs, missing_costs, source_ids, corrections, _ = effective_by_order[id(order)]
                order_cost_source_ids.update(source_ids)
                order_cost_corrections.update(corrections)
                for name, amount in costs.items():
                    if amount is None:
                        missing[name] += 1
                    else:
                        known.append(amount)
                missing.update(missing_costs)
                estimates.update(estimated_costs)
                if not costs and not missing_costs and not estimated_costs:
                    missing["unspecified"] += 1
            for cost in foreign_order_costs:
                order_cost_source_ids.add(cost.id)
                if cost.supersedes_cost_id is not None:
                    order_cost_corrections.add((cost.id, cost.supersedes_cost_id))
                if cost.cost_status == "ACTUAL":
                    known.append(cost.amount_minor_units)
                elif cost.cost_status == "ESTIMATED":
                    estimates[cost.cost_kind.lower()] += cost.amount_minor_units
            for cost in non_order_costs:
                if cost.cost_status == "ACTUAL":
                    known.append(cost.amount_minor_units)
                elif cost.cost_status == "ESTIMATED":
                    estimates[cost.cost_kind.lower()] += cost.amount_minor_units
                else:
                    missing[cost.cost_kind.lower()] += 1
            # INCOMPLETE records deliberately have no money unit.  Do not
            # assign them to a currency, but a known-currency contribution
            # must remain partial while such a case-level cost is unresolved.
            if currency is not None and unpriced_non_order_costs:
                missing["non_order_currency_unknown"] += len(unpriced_non_order_costs)
            # Coverage is an order-level claim, not a count of payments.  A
            # split payment order is covered only when every included slice
            # has final actual costs; known slices still contribute to the
            # displayed known-cost contribution while incomplete ones keep
            # the result partial.
            order_costs = defaultdict(list)
            for key, order in zip(order_keys, orders):
                order_costs[key].append(order)
            covered = sum(
                all((lambda costs, estimates, missing_costs, *_: bool(costs)
                    and None not in costs.values()
                    and not missing_costs
                    and not estimates)(*effective_by_order[id(order)])
                    for order in slices)
                for slices in order_costs.values()
            )
            yield ("Profit", "known_cost_contribution", "orders", count, covered,
                   {"value": revenue - sum(known) if revenue is not None and known else None,
                    "known_cost": sum(known) if known else None,
                    "estimated_cost": sum(estimates.values()) if estimates else None, **unit},
                   {**links, "missing_costs": dict(sorted(missing.items())),
                    "estimated_costs": dict(sorted(estimates.items())),
                    "non_order_cost_source_ids": [cost.id for cost in non_order_costs],
                    "order_cost_source_ids": sorted(order_cost_source_ids),
                    "order_cost_corrections": [
                        {"id": cost_id, "supersedes_cost_id": supersedes_cost_id}
                        for cost_id, supersedes_cost_id in sorted(order_cost_corrections)
                    ],
                    "non_order_cost_corrections": [
                        {"id": cost.id, "supersedes_cost_id": cost.supersedes_cost_id}
                        for cost in non_order_costs if cost.supersedes_cost_id is not None
                    ],
                    "unpriced_non_order_cost_source_ids": [
                        cost.id for cost in unpriced_non_order_costs
                    ],
                    "missing_refund_allocations": missing_refunds,
                    "unreconciled_order_snapshots": sum(
                        o.unreconciled_order_snapshot for o in orders)})


_INVALID_PERIOD = "invalid observation period or minimum sample"


def source_zone(key: str, *, error: str = _INVALID_PERIOD) -> ZoneInfo:
    """主機別名即使指向有效 TZif，也無法重現來源的當地日界線。"""
    if type(key) is not str or key.rsplit("/", 1)[-1].lower() in ("localtime", "posixrules"):
        raise ValueError(error)
    return ZoneInfo(key)


def local_cutoffs(days: tuple[date, ...], zone: ZoneInfo) -> tuple[datetime, ...]:
    """保留當地午夜供分期，逐段確認 UTC 時刻可表示且嚴格遞增。"""
    cutoffs = tuple(datetime.combine(day, time.min, zone) for day in days)
    try:
        instants = tuple(cutoff.astimezone(timezone.utc) for cutoff in cutoffs)
    except OverflowError as exc:
        raise ValueError(_INVALID_PERIOD) from exc
    if any(a >= b for a, b in zip(instants, instants[1:])):
        raise ValueError(_INVALID_PERIOD)
    return cutoffs


def calculate_observations(sources: Iterable[Source], *, tenant_id: str, store_id: str,
                           case_id: str, start: date, end: date, minimum_sample: int = 1) -> list[dict]:
    """依指定來源重算 [start, end) 當地日。未提供來源時沒有可歸屬的觀察。

    比例使用精確分子與分母。coverage 的 covered / population 表示已取得
    筆數與可見母體，來源失敗時不能推算未取得的總量。
    """
    return calculate_periods(sources, tenant_id=tenant_id, store_id=store_id, case_id=case_id,
                             boundaries=(start, end), minimum_sample=minimum_sample)[0]


def calculate_periods(sources: Iterable[Source], *, tenant_id: str, store_id: str, case_id: str,
                      boundaries: tuple[date, ...], minimum_sample: int) -> list[list[dict]]:
    """相鄰期間共用訂單身分索引。Work 與 Case 仍各期獨立核對。"""
    _require_text(tenant_id, store_id, case_id)
    if (len(boundaries) < 2 or any(type(day) is not date for day in boundaries)
            or any(a >= b for a, b in zip(boundaries, boundaries[1:]))
            or type(minimum_sample) is not int or minimum_sample < 1):
        raise ValueError(_INVALID_PERIOD)
    groups = defaultdict(list)
    seen = set()
    for source in sources:
        if (source.tenant_id, source.store_id) != (tenant_id, store_id):
            continue
        _require_text(source.ref, source.version, source.timezone)
        parse_timestamp(source.updated_at)
        if source.kind not in ("order", "work", "case") or source.status not in _SOURCE_STATUSES:
            raise ValueError("unknown source kind or status")
        if type(source.promotion) is not bool:
            raise ValueError("explicit promotion flag required")
        identity = (source.kind, source.ref)
        if identity in seen:
            raise ValueError("expected one snapshot per source")
        seen.add(identity)
        groups[source.kind, source.timezone].append(source)

    by_zone = {zone: local_cutoffs(boundaries, source_zone(zone))
               for zone in sorted({zone for _, zone in groups})}
    periods = [[] for _ in boundaries[1:]]
    for (kind, zone), group in sorted(groups.items()):
        group.sort(key=lambda s: s.ref)
        explicit_date_bases = {source.date_basis for source in group if source.date_basis is not None}
        if len(explicit_date_bases) > 1:
            raise ValueError("mixed source date_basis")
        date_basis = next(iter(explicit_date_bases), kind)
        cutoffs = by_zone[zone]
        if kind == "order":
            # Identify every verified order with a formal row in the requested
            # measurement range before measuring it.  Its allocations and
            # whole-order rows can live outside the range, but are evidence in
            # this same effective snapshot; reconcile first, then apply the
            # interval filter so no out-of-range payment is measured.
            lower, upper = cutoffs[0], cutoffs[-1]
            allocation_order_ids = {
                row.verified_order_id
                for source in group
                if source.status not in ("failed", "disconnected")
                for row in source.rows
                if isinstance(row, Order)
                and row.verified_order_id is not None
                and row.allocation_id is not None
                and lower <= parse_timestamp(row.at) < upper
            }
            aggregate_order_ids = {
                row.verified_order_id
                for source in group
                if source.status not in ("failed", "disconnected")
                for row in source.rows
                if isinstance(row, Order)
                and row.verified_order_id is not None
                and row.allocation_id is None
                and lower <= parse_timestamp(row.at) < upper
            }
            orders = _unique_rows(group, lower, upper,
                                  reconciliation_order_ids=(allocation_order_ids
                                                            | aggregate_order_ids),
                                  aggregate_context_order_ids=allocation_order_ids)
        for results, lower, upper in zip(periods, cutoffs, cutoffs[1:]):
            if kind == "order":
                # Order identity reconciliation needs a whole query snapshot,
                # but a NonOrderCost correction is effective per reporting
                # period.  Re-read just those immutable cost events with this
                # period's cutoff so a later finalization cannot erase an
                # earlier missing-cost observation.
                rows = [o for o in orders if isinstance(o, Order)
                        and lower <= parse_timestamp(o.at) < upper]
                measured_cost_ids = {
                    cost.id for order in rows if order.allocation_id is None
                    for cost in order.cost_records
                }
                rows.extend(_order_cost_carriers(group, lower, upper, measured_cost_ids))
                rows.extend(row for row in _unique_rows(group, lower, upper)
                            if isinstance(row, NonOrderCost))
                rows = _deduplicate_order_cost_representations(rows)
            else:
                rows = _unique_rows(group, lower, upper)
            results.extend(_group_metrics(group, rows, lower, upper, tenant_id, store_id,
                                          case_id, minimum_sample, date_basis))
    return periods


def _group_metrics(group, rows, lower, upper, tenant_id, store_id, case_id, minimum_sample,
                   date_basis):
    kind, zone = group[0].kind, group[0].timezone
    cutoff = upper.astimezone(timezone.utc)
    stale = [s.ref for s in group if s.status == "ok" and parse_timestamp(s.updated_at) < cutoff]
    version = "v2" if kind == "order" else "v1"
    for axis, metric, unit, count, covered, numerator, details in _measures(kind, rows, cutoff, lower):
        evidence = [{"ref": s.ref, "version": s.version, "updated_at": s.updated_at,
                     "status": s.status, "promotion": s.promotion} for s in group]
        population = details.get("total_cases", count)
        partial = (bool(stale) or covered < population or details.get("minutes_covered", count) < count
                   or any(s.status == "partial" for s in group))
        partial |= bool(details.get("missing_refund_allocations"))
        partial |= bool(details.get("unreconciled_order_snapshots"))
        partial |= bool(details.get("missing_costs")) or bool(details.get("estimated_costs"))
        failed = any(s.status == "failed" for s in group)
        disconnected = any(s.status == "disconnected" for s in group)
        partial |= bool(rows) and (failed or disconnected)
        coverage = {
            "axis": axis, "store_id": store_id, "timezone": zone, "date_basis": date_basis,
            "population": population, "covered": covered, **details,
            "complete": not (partial or failed or disconnected),
            "partial": partial, "source_failed": failed, "disconnected": disconnected,
            "empty": not rows and not (failed or disconnected or partial),
            "minimum_sample": minimum_sample, "insufficient_sample": count < minimum_sample,
            "promotion": any(s.promotion is True for s in group), "causality": "not_established",
        }
        if stale:
            coverage["stale_sources"] = stale.copy()
        yield {
            "tenant_id": tenant_id, "case_id": case_id, "query_version": f"improvement-{version}",
            "case_dedupe_version": f"store-verified-order-work-case-{version}",
            "metric_key": metric,
            "period_start": lower.isoformat(), "period_end": upper.isoformat(),
            "numerator": numerator, "denominator": {"value": count, "unit": unit},
            "coverage": coverage, "evidence_refs": evidence,
            "observed_facts": [{"source_ref": s.ref, "version": s.version, "status": s.status}
                               for s in group],
            "hypotheses": [],
        }
