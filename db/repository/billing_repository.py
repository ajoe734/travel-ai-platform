"""Append-only ENG-12 billing, settlement, attribution and cost records.

The caller supplies an amount only after applying the referenced commercial
contract.  This repository deliberately does not invent rates from a usage
type or a prototype example.  Every public function is invoked inside
``tenant_transaction`` so RLS and the composite tenant references remain the
authoritative isolation boundary.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg

from .errors import IdempotencyConflict, RepositoryError
from .rows import row_as_dict


_CONTRACT_COLUMNS = [
    "tenant_id", "id", "contract_id", "version", "terms", "terms_hash",
    "currency", "currency_scale_ref", "effective_at", "created_at",
]
_FEE_COLUMNS = [
    "tenant_id", "id", "contract_version_id", "operation", "business_key",
    "request_hash", "usage_kind", "usage_quantity", "unit", "amount_minor_units",
    "currency", "currency_scale_ref", "occurred_at", "evidence", "created_at",
]
_ATTRIBUTION_COLUMNS = [
    "tenant_id", "order_id", "attribution_kind", "source_channel",
    "source_customer_ref", "evidence", "attributed_at",
]
_SETTLEMENT_COLUMNS = [
    "tenant_id", "id", "order_id", "refund_id", "contract_version_id",
    "attribution_kind", "entry_kind", "business_key", "amount_minor_units",
    "currency", "currency_scale_ref", "basis", "reversal_of", "occurred_at", "created_at",
]
# 直接比較儲存的 JSONB，避免 Python 將巢狀布林值與 0、1 視為相同。
_SETTLEMENT_REPLAY_SELECT = (
    f"SELECT basis = %s::jsonb, {', '.join(_SETTLEMENT_COLUMNS)} FROM settlement_entry "
)
_COST_COLUMNS = [
    "tenant_id", "id", "case_id", "order_id", "business_key", "request_hash",
    "cost_kind", "outcome", "cost_status", "manual_remediation", "quantity", "unit",
    "amount_minor_units", "currency", "currency_scale_ref", "provider_usage_ref",
    "occurred_at", "evidence", "supersedes_cost_id", "created_at",
]


def _row(columns: list[str], value: Any) -> dict[str, Any]:
    return row_as_dict(columns, value)


def _lock_keys(conn: psycopg.Connection, *keys: str) -> None:
    """Serialize immutable keys without asking app_role for UPDATE privilege."""
    for key in sorted(set(keys)):
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


def _evidence_session_key(evidence: Any) -> tuple[type, Any] | None:
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return None
    if not isinstance(evidence, dict):
        return None
    raw = evidence.get("session_id")
    if raw is None:
        return None
    if isinstance(raw, UUID):
        return (str, str(raw))
    if isinstance(raw, str):
        try:
            return (str, str(UUID(raw)))
        except ValueError:
            return (str, raw)
    return (type(raw), raw)


def _normalize_evidence_session(evidence: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(evidence, dict) or "session_id" not in evidence:
        return evidence
    raw = evidence["session_id"]
    if isinstance(raw, UUID):
        return {**evidence, "session_id": str(raw)}
    if isinstance(raw, str):
        try:
            canonical = str(UUID(raw))
        except ValueError:
            return evidence
        if canonical != raw:
            return {**evidence, "session_id": canonical}
    return evidence


def _same_cost(result: dict[str, Any], expected: tuple[Any, ...]) -> bool:
    actual = (result["case_id"], result["order_id"],
              result["request_hash"], result["cost_kind"], result["outcome"], result["cost_status"],
              result["manual_remediation"], Decimal(str(result["quantity"])), result["unit"],
              result["amount_minor_units"], result["currency"], result["currency_scale_ref"],
              result["provider_usage_ref"], _evidence_session_key(result["evidence"]))
    return actual == (*expected[:7], Decimal(str(expected[7])), *expected[8:])


def create_contract_version(
    conn: psycopg.Connection, *, tenant_id: str, contract_version_id: str,
    contract_id: str, version: int, terms: dict[str, Any], terms_hash: str,
    currency: str, currency_scale_ref: str, effective_at: str,
) -> dict[str, Any]:
    row = conn.execute(
        f"""INSERT INTO billing_contract_version
            (tenant_id,id,contract_id,version,terms,terms_hash,currency,currency_scale_ref,effective_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING {', '.join(_CONTRACT_COLUMNS)}""",
        (tenant_id, contract_version_id, contract_id, version, json.dumps(terms), terms_hash,
         currency, currency_scale_ref, effective_at),
    ).fetchone()
    return _row(_CONTRACT_COLUMNS, row)


def _require_integer(field: str, value: object) -> None:
    # Validate before replay comparisons or negation, since True == 1 == 1.0.
    if type(value) is not int:
        raise ValueError(f"{field} must be an integer")


def record_business_fee(
    conn: psycopg.Connection, *, tenant_id: str, fee_id: str, contract_version_id: str,
    business_key: str, request_hash: str, usage_kind: str, usage_quantity: int,
    unit: str, amount_minor_units: int, currency: str, currency_scale_ref: str,
    occurred_at: str, evidence: dict[str, Any],
) -> dict[str, Any]:
    """Record a contract-versioned fee once per stable business operation."""
    _require_integer("usage_quantity", usage_quantity)
    _require_integer("amount_minor_units", amount_minor_units)

    # Use PostgreSQL's UUID identity for both advisory locks and replay comparisons.
    tenant_id, contract_version_id = conn.execute(
        "SELECT %s::uuid::text, %s::uuid::text",
        (tenant_id, contract_version_id),
    ).fetchone()
    _lock_keys(conn, f"{tenant_id}:business-fee:{business_key}")
    existing = conn.execute(
        f"SELECT {', '.join(_FEE_COLUMNS)} FROM business_fee_charge "
        "WHERE tenant_id=%s AND operation='ENTERPRISE_USAGE_FEE' AND business_key=%s",
        (tenant_id, business_key),
    ).fetchone()
    if existing is not None:
        result = _row(_FEE_COLUMNS, existing)
        expected = (contract_version_id, request_hash, usage_kind, usage_quantity, unit,
                    amount_minor_units, currency, currency_scale_ref)
        actual = (result["contract_version_id"], result["request_hash"], result["usage_kind"], result["usage_quantity"], result["unit"],
                  result["amount_minor_units"], result["currency"], result["currency_scale_ref"])
        if actual != expected:
            raise IdempotencyConflict("business fee key was replayed with different contract or charge content")

    # Preserve conflict precedence, then validate both paths against the immutable version.
    occurrence = conn.execute(
        """SELECT usage.occurred_at
           FROM billing_contract_version AS c
           CROSS JOIN (VALUES (%s::timestamptz)) AS usage(occurred_at)
           WHERE c.tenant_id=%s AND c.id=%s AND c.effective_at <= usage.occurred_at""",
        (occurred_at, tenant_id, contract_version_id),
    ).fetchone()
    if occurrence is None:
        raise RepositoryError("business fee contract version unavailable at occurrence time")
    if existing is not None:
        return result

    row = conn.execute(
        f"""INSERT INTO business_fee_charge
            (tenant_id,id,contract_version_id,operation,business_key,request_hash,usage_kind,usage_quantity,
             unit,amount_minor_units,currency,currency_scale_ref,occurred_at,evidence)
            VALUES (%s,%s,%s,'ENTERPRISE_USAGE_FEE',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING {', '.join(_FEE_COLUMNS)}""",
        (tenant_id, fee_id, contract_version_id, business_key, request_hash, usage_kind,
         usage_quantity, unit, amount_minor_units, currency, currency_scale_ref,
         occurrence[0], json.dumps(evidence)),
    ).fetchone()
    return _row(_FEE_COLUMNS, row)


def record_order_attribution(
    conn: psycopg.Connection, *, tenant_id: str, order_id: str, attribution_kind: str,
    source_channel: str | None, source_customer_ref: str | None, evidence: dict[str, Any],
    attributed_at: str,
) -> dict[str, Any]:
    # Match the UUID identity of the composite primary key before locking.
    tenant_id, order_id = conn.execute(
        "SELECT %s::uuid::text, %s::uuid::text", (tenant_id, order_id),
    ).fetchone()
    _lock_keys(conn, f"{tenant_id}:attribution:{order_id}")
    existing = conn.execute(
        f"SELECT {', '.join(_ATTRIBUTION_COLUMNS)} FROM order_attribution "
        "WHERE tenant_id=%s AND order_id=%s", (tenant_id, order_id),
    ).fetchone()
    if existing is not None:
        result = _row(_ATTRIBUTION_COLUMNS, existing)
        if tuple(result[k] for k in ("attribution_kind", "source_channel", "source_customer_ref")) != (
            attribution_kind, source_channel, source_customer_ref
        ):
            raise IdempotencyConflict("order attribution is immutable; a different source needs an auditable correction")
        return result
    row = conn.execute(
        f"""INSERT INTO order_attribution
            (tenant_id,order_id,attribution_kind,source_channel,source_customer_ref,evidence,attributed_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING {', '.join(_ATTRIBUTION_COLUMNS)}""",
        (tenant_id, order_id, attribution_kind, source_channel, source_customer_ref,
         json.dumps(evidence), attributed_at),
    ).fetchone()
    return _row(_ATTRIBUTION_COLUMNS, row)


def record_settlement_entry(
    conn: psycopg.Connection, *, tenant_id: str, entry_id: str, order_id: str,
    contract_version_id: str | None, attribution_kind: str, entry_kind: str,
    business_key: str, amount_minor_units: int, currency: str, currency_scale_ref: str,
    basis: dict[str, Any], occurred_at: str,
) -> dict[str, Any]:
    """Append original GMV/revenue/commission/payable rows, never a reversal."""
    _require_integer("amount_minor_units", amount_minor_units)
    if amount_minor_units <= 0:
        raise ValueError("original settlement entries must be positive; use record_settlement_reversal")
    tenant_id, order_id, contract_version_id = conn.execute(
        "SELECT %s::uuid::text, %s::uuid::text, %s::uuid::text",
        (tenant_id, order_id, contract_version_id),
    ).fetchone()
    _lock_keys(conn, f"{tenant_id}:settlement:{business_key}")
    attribution = conn.execute(
        "SELECT attribution_kind FROM order_attribution WHERE tenant_id=%s AND order_id=%s",
        (tenant_id, order_id),
    ).fetchone()
    if attribution is None or attribution[0] != attribution_kind:
        raise RepositoryError("settlement entry must use the persisted order attribution")
    basis_json = json.dumps(basis)
    existing = conn.execute(
        _SETTLEMENT_REPLAY_SELECT + "WHERE tenant_id=%s AND business_key=%s",
        (basis_json, tenant_id, business_key),
    ).fetchone()
    if existing is not None:
        basis_matches, *values = existing
        result = _row(_SETTLEMENT_COLUMNS, values)
        actual = (str(result["order_id"]), str(result["contract_version_id"]) if result["contract_version_id"] else None,
                  result["attribution_kind"], result["entry_kind"], result["amount_minor_units"], result["currency"], result["currency_scale_ref"])
        expected = (order_id, contract_version_id, attribution_kind, entry_kind, amount_minor_units, currency, currency_scale_ref)
        if not basis_matches or actual != expected:
            raise IdempotencyConflict("settlement business key was replayed with different content")

    # Check both paths after replay conflicts, using the immutable contract snapshot.
    if contract_version_id is not None:
        occurrence = conn.execute(
            """SELECT entry.occurred_at
               FROM billing_contract_version AS c
               CROSS JOIN (VALUES (%s::timestamptz)) AS entry(occurred_at)
               WHERE c.tenant_id=%s AND c.id=%s AND c.effective_at <= entry.occurred_at""",
            (occurred_at, tenant_id, contract_version_id),
        ).fetchone()
        if occurrence is None:
            raise RepositoryError("settlement contract version not effective at occurrence time")
        occurred_at = occurrence[0]
    if existing is not None:
        return result
    row = conn.execute(
        f"""INSERT INTO settlement_entry
            (tenant_id,id,order_id,contract_version_id,attribution_kind,entry_kind,business_key,
             amount_minor_units,currency,currency_scale_ref,basis,occurred_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING {', '.join(_SETTLEMENT_COLUMNS)}""",
        (tenant_id, entry_id, order_id, contract_version_id, attribution_kind, entry_kind,
         business_key, amount_minor_units, currency, currency_scale_ref, basis_json, occurred_at),
    ).fetchone()
    return _row(_SETTLEMENT_COLUMNS, row)


def record_settlement_reversal(
    conn: psycopg.Connection, *, tenant_id: str, reversal_id: str, refund_id: str,
    original_entry_id: str, business_key: str, amount_minor_units: int, basis: dict[str, Any],
    occurred_at: str,
) -> dict[str, Any]:
    """Append a negative adjustment against a succeeded refund and original entry.

    The source entry is locked and the sum of prior reversals is checked, so
    duplicate refund delivery cannot over-reverse a commission or revenue row.
    """
    _require_integer("amount_minor_units", amount_minor_units)
    if amount_minor_units <= 0:
        raise ValueError("reversal amount must be positive before its ledger sign is applied")
    # Use PostgreSQL's UUID identity for both advisory locks and replay comparisons.
    tenant_id, original_entry_id, refund_id = conn.execute(
        "SELECT %s::uuid::text, %s::uuid::text, %s::uuid::text",
        (tenant_id, original_entry_id, refund_id),
    ).fetchone()
    _lock_keys(conn, f"{tenant_id}:settlement:{business_key}", f"{tenant_id}:settlement-source:{original_entry_id}")
    basis_json = json.dumps(basis)
    existing = conn.execute(
        _SETTLEMENT_REPLAY_SELECT + "WHERE tenant_id=%s AND business_key=%s",
        (basis_json, tenant_id, business_key),
    ).fetchone()
    if existing is not None:
        basis_matches, *values = existing
        result = _row(_SETTLEMENT_COLUMNS, values)
        if (result["refund_id"] != refund_id or result["reversal_of"] != original_entry_id
                or result["amount_minor_units"] != -amount_minor_units or not basis_matches):
            raise IdempotencyConflict("settlement reversal key was replayed with different content")
        return result
    refund = conn.execute(
        "SELECT p.order_id,p.currency,r.state FROM refund r JOIN payment p ON (p.tenant_id=r.tenant_id AND p.id=r.payment_id) "
        "WHERE r.tenant_id=%s AND r.id=%s",
        (tenant_id, refund_id),
    ).fetchone()
    if refund is None or refund[2] != "SUCCEEDED":
        raise RepositoryError("settlement reversal requires a succeeded refund with formal evidence")
    original = conn.execute(
        f"SELECT {', '.join(_SETTLEMENT_COLUMNS)} FROM settlement_entry "
        "WHERE tenant_id=%s AND id=%s", (tenant_id, original_entry_id),
    ).fetchone()
    if original is None:
        raise RepositoryError("original settlement entry not found")
    source = _row(_SETTLEMENT_COLUMNS, original)
    if str(source["order_id"]) != str(refund[0]) or source["currency"] != refund[1] or source["amount_minor_units"] <= 0:
        raise RepositoryError("refund and original settlement entry do not form a valid reversal pair")
    # The refund provider can redeliver the same formal refund under a new
    # business key.  The database's tuple uniqueness is the final concurrency
    # guard, but inspect it first so the public repository contract never
    # leaks a raw UniqueViolation.

    def read_refund_reversal() -> dict[str, Any] | None:
        prior = conn.execute(
            _SETTLEMENT_REPLAY_SELECT + "WHERE tenant_id=%s AND reversal_of=%s AND refund_id=%s",
            (basis_json, tenant_id, original_entry_id, refund_id),
        ).fetchone()
        if prior is None:
            return None
        basis_matches, *values = prior
        result = _row(_SETTLEMENT_COLUMNS, values)
        if (not basis_matches or result["business_key"] != business_key
                or result["amount_minor_units"] != -amount_minor_units):
            raise IdempotencyConflict("refund reversal is already bound to different settlement content")
        return result

    prior_refund_reversal = read_refund_reversal()
    if prior_refund_reversal is not None:
        return prior_refund_reversal
    # 排他截止快照只要看得到沖回，就必須也看得到不可變的原列。
    precedes_original, reversed_so_far = conn.execute(
        "SELECT %s::timestamptz < %s::timestamptz, COALESCE(-SUM(amount_minor_units), 0) "
        "FROM settlement_entry WHERE tenant_id=%s AND reversal_of=%s",
        (occurred_at, source["occurred_at"], tenant_id, original_entry_id),
    ).fetchone()
    if precedes_original:
        raise RepositoryError("settlement reversal precedes original settlement entry")
    if reversed_so_far + amount_minor_units > source["amount_minor_units"]:
        raise RepositoryError("settlement reversal would exceed the original entry amount")
    row = conn.execute(
        f"""INSERT INTO settlement_entry
            (tenant_id,id,order_id,refund_id,contract_version_id,attribution_kind,entry_kind,business_key,
             amount_minor_units,currency,currency_scale_ref,basis,reversal_of,occurred_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT DO NOTHING
            RETURNING {', '.join(_SETTLEMENT_COLUMNS)}""",
        (tenant_id, reversal_id, source["order_id"], refund_id, source["contract_version_id"],
         source["attribution_kind"], source["entry_kind"], business_key, -amount_minor_units,
         source["currency"], source["currency_scale_ref"], basis_json, original_entry_id, occurred_at),
    ).fetchone()
    if row is not None:
        return _row(_SETTLEMENT_COLUMNS, row)
    raced = read_refund_reversal()
    if raced is not None:
        return raced
    raise IdempotencyConflict("refund reversal is already bound to different settlement content")


def record_operational_cost(
    conn: psycopg.Connection, *, tenant_id: str, cost_id: str, case_id: str, order_id: str | None,
    business_key: str, request_hash: str, cost_kind: str, outcome: str, cost_status: str,
    manual_remediation: bool, quantity: str, unit: str, amount_minor_units: int | None,
    currency: str | None, currency_scale_ref: str | None, provider_usage_ref: str | None,
    occurred_at: str, evidence: dict[str, Any],
) -> dict[str, Any]:
    # Match PostgreSQL UUID identity for all locks, replays and corrections.
    tenant_id, case_id, order_id = conn.execute(
        "SELECT %s::uuid::text, %s::uuid::text, %s::uuid::text",
        (tenant_id, case_id, order_id),
    ).fetchone()
    incoming_evidence = _normalize_evidence_session(evidence)
    incoming_session = _evidence_session_key(incoming_evidence)
    final_key = f"{business_key}:final"
    _lock_keys(
        conn,
        f"{tenant_id}:cost:{business_key}",
        f"{tenant_id}:cost:{final_key}",
        *(() if provider_usage_ref is None else (f"{tenant_id}:provider-usage:{provider_usage_ref}",)),
    )
    if order_id is not None:
        belongs = conn.execute(
            "SELECT 1 FROM order_record WHERE tenant_id=%s AND id=%s AND case_id=%s",
            (tenant_id, order_id, case_id),
        ).fetchone()
        if belongs is None:
            raise RepositoryError("operational cost order must belong to the same case")
    existing = conn.execute(
        f"SELECT {', '.join(_COST_COLUMNS)} FROM operational_cost_record "
        "WHERE tenant_id=%s AND business_key=%s", (tenant_id, business_key),
    ).fetchone()
    if existing is not None:
        result = _row(_COST_COLUMNS, existing)
        expected = (case_id, order_id, request_hash, cost_kind, outcome, cost_status, manual_remediation,
                    quantity, unit, amount_minor_units, currency, currency_scale_ref, provider_usage_ref,
                    incoming_session)
        if not _same_cost(result, expected):
            # Provider final usage corrects an immutable INCOMPLETE evidence row
            # by appending one linked ACTUAL row; it never rewrites or re-bills it.
            if result["cost_status"] == "INCOMPLETE" and cost_status == "ACTUAL":
                correction_identity = (
                    result["case_id"], result["order_id"],
                    result["request_hash"], result["cost_kind"], result["outcome"],
                    result["manual_remediation"], Decimal(str(result["quantity"])), result["unit"],
                    _evidence_session_key(result["evidence"]),
                )
                incoming_identity = (
                    case_id, order_id, request_hash, cost_kind,
                    outcome, manual_remediation, Decimal(str(quantity)), unit,
                    incoming_session,
                )
                if (correction_identity != incoming_identity
                        or (result["provider_usage_ref"] is not None
                            and result["provider_usage_ref"] != provider_usage_ref)):
                    raise IdempotencyConflict("final provider usage must retain its incomplete cost identity")
                final = conn.execute(
                    f"SELECT {', '.join(_COST_COLUMNS)} FROM operational_cost_record "
                    "WHERE tenant_id=%s AND business_key=%s", (tenant_id, final_key),
                ).fetchone()
                if final is not None:
                    final_result = _row(_COST_COLUMNS, final)
                    if final_result["supersedes_cost_id"] == result["id"] and _same_cost(final_result, expected):
                        return final_result
                    raise IdempotencyConflict("final provider usage is already bound to different cost content")
                # 排他截止快照若包含補正，也必須包含不可變的原始成本。
                precedes_original = conn.execute(
                    "SELECT %s::timestamptz < %s::timestamptz",
                    (occurred_at, result["occurred_at"]),
                ).fetchone()[0]
                if precedes_original:
                    raise RepositoryError("cost correction precedes original incomplete cost")
                row = conn.execute(
                    f"""INSERT INTO operational_cost_record
                        (tenant_id,id,case_id,order_id,business_key,request_hash,cost_kind,outcome,cost_status,
                         manual_remediation,quantity,unit,amount_minor_units,currency,currency_scale_ref,
                         provider_usage_ref,occurred_at,evidence,supersedes_cost_id)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING RETURNING {', '.join(_COST_COLUMNS)}""",
                    (tenant_id, cost_id, case_id, order_id, final_key, request_hash, cost_kind, outcome,
                     cost_status, manual_remediation, quantity, unit, amount_minor_units, currency,
                     currency_scale_ref, provider_usage_ref, occurred_at, json.dumps(incoming_evidence), result["id"]),
                ).fetchone()
                if row is not None:
                    return _row(_COST_COLUMNS, row)
                raise IdempotencyConflict("final provider usage is already bound to another cost event")
            raise IdempotencyConflict("cost business key was replayed with different content")
        return result
    if provider_usage_ref is not None:
        provider_existing = conn.execute(
            f"SELECT {', '.join(_COST_COLUMNS)} FROM operational_cost_record "
            "WHERE tenant_id=%s AND provider_usage_ref=%s", (tenant_id, provider_usage_ref),
        ).fetchone()
        if provider_existing is not None:
            raise IdempotencyConflict("provider usage was already recorded under another business key")
    row = conn.execute(
        f"""INSERT INTO operational_cost_record
            (tenant_id,id,case_id,order_id,business_key,request_hash,cost_kind,outcome,cost_status,
             manual_remediation,quantity,unit,amount_minor_units,currency,currency_scale_ref,
             provider_usage_ref,occurred_at,evidence,supersedes_cost_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL)
            RETURNING {', '.join(_COST_COLUMNS)}""",
        (tenant_id, cost_id, case_id, order_id, business_key, request_hash, cost_kind, outcome,
         cost_status, manual_remediation, quantity, unit, amount_minor_units, currency,
         currency_scale_ref, provider_usage_ref, occurred_at, json.dumps(incoming_evidence)),
    ).fetchone()
    return _row(_COST_COLUMNS, row)


def cost_summary_by_outcome(
    conn: psycopg.Connection, *, tenant_id: str, period_start: str, period_end: str,
) -> dict[str, Any]:
    """Return one period's cost evidence without treating incomplete usage as zero.

    Only corrections occurring before ``period_end`` replace incomplete rows.
    ``automatic_success_case_count`` excludes every case that had a HUMAN or
    manual-remediation record before ``period_end``.  Earlier remediation
    therefore disqualifies this period, while later evidence cannot rewrite a
    closed reporting period.
    """
    # READ COMMITTED 每個 statement 取得新快照，兩項聚合必須一起讀取。
    rows = conn.execute(
        """WITH period_costs AS (
               SELECT c.tenant_id, c.case_id, c.outcome, c.cost_status,
                      c.currency, c.currency_scale_ref, c.amount_minor_units
               FROM operational_cost_record c
               WHERE c.tenant_id=%s AND c.occurred_at >= %s AND c.occurred_at < %s
                 AND NOT EXISTS (
                     SELECT 1 FROM operational_cost_record final
                     WHERE final.tenant_id=c.tenant_id AND final.supersedes_cost_id=c.id
                       AND final.occurred_at < %s
                 )
           )
           SELECT outcome, cost_status, currency, currency_scale_ref,
                  SUM(amount_minor_units), COUNT(*),
                  (SELECT COUNT(DISTINCT p.case_id)
                   FROM period_costs p
                   WHERE p.outcome='SUCCEEDED'
                     AND NOT EXISTS (
                         SELECT 1 FROM operational_cost_record human
                         WHERE human.tenant_id=p.tenant_id AND human.case_id=p.case_id
                           AND human.occurred_at < %s
                           AND (human.manual_remediation OR human.cost_kind='HUMAN')
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM outbox_event oe
                         WHERE oe.tenant_id=p.tenant_id AND oe.aggregate_type='Case'
                           AND oe.aggregate_id=p.case_id AND oe.event_type='Conversation.TAKEOVER'
                           AND oe.occurred_at < %s
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM thread_case tc
                         JOIN outbox_event oe ON oe.tenant_id=tc.tenant_id
                           AND oe.aggregate_type='Thread' AND oe.aggregate_id=tc.thread_id
                           AND oe.event_type='Thread.LeaseEvent'
                         WHERE tc.tenant_id=p.tenant_id AND tc.case_id=p.case_id
                           AND oe.occurred_at < %s
                           AND oe.payload->>'state' IN ('HUMAN_REQUESTED', 'HUMAN_QUEUED', 'HUMAN_ACTIVE', 'AI_RESUME_PENDING')
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM thread_case tc
                         JOIN conversation_event ce ON ce.tenant_id=tc.tenant_id AND ce.thread_id=tc.thread_id
                         JOIN case_conversation cc
                           ON (cc.tenant_id, cc.case_id, cc.conversation_id)
                            = (tc.tenant_id, tc.case_id, ce.conversation_id)
                         WHERE tc.tenant_id=p.tenant_id AND tc.case_id=p.case_id
                           AND ce.event_type='HUMAN_RESPONSE'
                           AND (ce.case_id IS NULL OR ce.case_id=p.case_id)
                           AND (ce.envelope->>'occurred_at')::timestamptz < %s
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM voice_session vs
                         JOIN voice_transfer vt ON vt.tenant_id=vs.tenant_id AND vt.session_id=vs.id
                         WHERE vs.tenant_id=p.tenant_id AND vs.case_id=p.case_id
                           AND vt.status='CONNECTED'
                           AND vt.updated_at < %s
                     )) AS automatic_success_case_count
           FROM period_costs
           GROUP BY outcome, cost_status, currency, currency_scale_ref
           ORDER BY outcome, cost_status, currency, currency_scale_ref""",
        (tenant_id, period_start, period_end, period_end, period_end, period_end, period_end, period_end, period_end),
    ).fetchall()
    return {
        "period_start": period_start,
        "period_end": period_end,
        "by_outcome": [
            {"outcome": row[0], "cost_status": row[1], "currency": row[2],
             "currency_scale_ref": row[3], "amount_minor_units": row[4], "record_count": row[5]}
            for row in rows
        ],
        "automatic_success_case_count": rows[0][6] if rows else 0,
    }


def read_billing_snapshot(ctx, *, before):
    """在 StoreSession.command 內以同一 SQL 快照讀取結算、成本及契約用量。"""
    ctx.require("MANAGER")
    rows = ctx.conn.execute(
        """SELECT 'settlement', to_jsonb(s) FROM (
               SELECT tenant_id, id, order_id, refund_id, contract_version_id, attribution_kind,
                      entry_kind, business_key, amount_minor_units, currency, currency_scale_ref,
                      reversal_of, occurred_at
               FROM settlement_entry WHERE tenant_id=%s AND occurred_at < %s
           ) s
           UNION ALL
           SELECT 'cost', to_jsonb(c) FROM (
               SELECT tenant_id, id, case_id, order_id, business_key, request_hash, cost_kind,
                      outcome, cost_status, manual_remediation, quantity::text AS quantity, unit,
                      amount_minor_units, currency, currency_scale_ref, provider_usage_ref,
                      occurred_at, supersedes_cost_id
               FROM operational_cost_record WHERE tenant_id=%s AND occurred_at < %s
            ) c
           UNION ALL
           SELECT 'fee', to_jsonb(f) FROM (
               SELECT b.tenant_id,b.id,b.contract_version_id,b.usage_kind,b.usage_quantity,b.unit,
                      b.amount_minor_units,b.currency,b.currency_scale_ref,b.occurred_at,b.business_key,
                      b.evidence,b.request_hash,v.version,v.effective_at,v.terms,v.terms_hash,
                      v.currency_scale_ref AS contract_scale,
                      (SELECT min(n.effective_at) FROM billing_contract_version n
                       WHERE n.tenant_id=v.tenant_id AND n.contract_id=v.contract_id
                         AND (n.effective_at,n.version) > (v.effective_at,v.version)) AS replaced_at
               FROM business_fee_charge b JOIN billing_contract_version v
                 ON b.tenant_id=v.tenant_id AND b.contract_version_id=v.id
               WHERE b.tenant_id=%s AND b.occurred_at < %s
           ) f""",
        (ctx.tenant, before, ctx.tenant, before, ctx.tenant, before),
    )
    settlements, costs, fees = [], [], []
    for kind, row in rows:
        if row["tenant_id"] != ctx.tenant:
            raise PermissionError("帳務明細超出據點範圍")
        if kind == "cost":
            # JSON 浮點數會失去 numeric 精度，補正比對仍需保留 Decimal 語意。
            row["quantity"] = Decimal(row["quantity"])
            costs.append(row)
        elif kind == "fee":
            fees.append(row)
        else:
            settlements.append(row)
    return settlements, costs, fees


def read_reconciliation_rows(ctx, *, before):
    settlements, costs, _ = read_billing_snapshot(ctx, before=before)
    return settlements, costs


def usage_position(conn, *, tenant_id, version_id, kind, key):
    """契約內按入帳順序消耗包含量，重播維持原順位。呼叫端須在同一交易寫費用。"""
    _lock_keys(conn, f"{tenant_id}:usage:{version_id}:{kind}")
    total, previous = conn.execute(
        """SELECT COALESCE(sum(usage_quantity),0),
                  max(evidence->>'position') FILTER (WHERE business_key=%s)
           FROM business_fee_charge
           WHERE tenant_id=%s AND contract_version_id=%s AND usage_kind=%s""",
        (key, tenant_id, version_id, kind)
    ).fetchone()
    return int(previous) if previous is not None else int(total) + 1
