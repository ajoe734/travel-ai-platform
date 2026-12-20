"""Refund reservation against a Payment's refundable balance
(docs/sd/credit-and-refund.md §5). This is the ENG-02 baseline described in
db/migrations/0004_quote_order_refund_baseline.md -- a merged Refund+
RefundReservation row, not the full ENG-07 ledger.

reserve_refund is the function the backlog ENG-02 acceptance criterion
"原子退款額度不因併發超退" is tested against (tests/db/test_refund_concurrency.py):
the balance check and the reservation increment happen in the same UPDATE
statement guarded by its WHERE clause, so the row lock Postgres takes for the
UPDATE is what makes two concurrent reservations against the same payment
serialize correctly. A separate transaction lock serializes first use of
the same tenant's refund business key before any balance is reserved.
"""
from __future__ import annotations

import json
from typing import Any

import psycopg

from .errors import IdempotencyConflict, InsufficientRefundBalance, RefundRouteMismatch
from .rows import row_as_dict

_REFUND_COLUMNS = [
    "tenant_id", "id", "payment_id", "operation", "business_key", "amount_minor_units",
    "currency", "currency_scale_ref", "state", "connector_account_id", "environment",
    "provider_refund_id", "source_revision", "evidence", "remedy_action_id", "created_at", "updated_at",
]


def reserve_refund(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    payment_id: str,
    refund_id: str,
    business_key: str,
    amount_minor_units: int,
    currency: str,
    currency_scale_ref: str,
    remedy_action_id: str | None = None,
) -> dict[str, Any]:
    """RESERVED-state refund row, drawing down Payment.reserved_amount_minor_units.

    A replay must match payment, amount, currency, scale and remedy. The
    proposed refund_id is ignored on replay. Conflicts fail before touching
    payment. A fresh key must pass the guarded balance UPDATE below.
    """
    # Use PostgreSQL's canonical uuid::text representation for lock key and
    # replay identity checks so equivalent UUID spellings match consistently.
    tenant_id, payment_id, remedy_action_id = conn.execute(
        "SELECT %s::uuid::text, %s::uuid::text, %s::uuid::text",
        (tenant_id, payment_id, remedy_action_id),
    ).fetchone()
    # FOR UPDATE cannot lock an absent refund. Wait in a separate statement
    # so READ COMMITTED sees the winner's row (or its rollback) on lookup.
    # Use the unique key's scope even when the two payment IDs differ.
    conn.execute(
        """SELECT pg_advisory_xact_lock(
               hashtextextended('refund:' || %s::text || ':' || %s::text, 0)
           )""",
        (tenant_id, business_key),
    )
    existing = conn.execute(
        """
        SELECT tenant_id, id, payment_id, operation, business_key, amount_minor_units,
               currency, currency_scale_ref, state, connector_account_id, environment,
               provider_refund_id, source_revision, evidence, remedy_action_id, created_at, updated_at
        FROM refund
        WHERE tenant_id = %s AND operation = 'refund' AND business_key = %s
        FOR UPDATE
        """,
        (tenant_id, business_key),
    ).fetchone()
    if existing is not None:
        row = row_as_dict(_REFUND_COLUMNS, existing)
        if (
            row["payment_id"] != payment_id
            or row["amount_minor_units"] != amount_minor_units
            or row["currency"] != currency
            or row["currency_scale_ref"] != currency_scale_ref
            or row["remedy_action_id"] != remedy_action_id
        ):
            raise IdempotencyConflict(
                f"business_key {business_key!r} already reserved against a different payment/amount/currency"
            )
        # A legacy refund can match the request but disagree with its payment.
        # Replays do not need fresh capacity and must never reserve twice.
        payment = conn.execute(
            """SELECT 1 FROM payment
               WHERE tenant_id = %s AND id = %s AND currency = %s AND currency_scale_ref = %s
               FOR SHARE""",
            (tenant_id, payment_id, currency, currency_scale_ref),
        ).fetchone()
        if payment is None:
            raise InsufficientRefundBalance("refund currency or scale does not match the payment")
        return row

    reserved = conn.execute(
        """
        UPDATE payment
        SET reserved_amount_minor_units = reserved_amount_minor_units + %s
        WHERE tenant_id = %s AND id = %s AND currency = %s AND currency_scale_ref = %s
          AND %s > 0
          AND captured_amount_minor_units - refunded_amount_minor_units - reserved_amount_minor_units >= %s
        RETURNING id
        """,
        (amount_minor_units, tenant_id, payment_id, currency, currency_scale_ref,
         amount_minor_units, amount_minor_units),
    ).fetchone()
    if reserved is None:
        raise InsufficientRefundBalance(
            f"payment {payment_id!r} has insufficient refundable balance for {amount_minor_units} {currency}"
        )

    row = conn.execute(
        """
        INSERT INTO refund
            (tenant_id, id, payment_id, operation, business_key, amount_minor_units, currency,
             currency_scale_ref, remedy_action_id, state)
        VALUES (%s, %s, %s, 'refund', %s, %s, %s, %s, %s, 'RESERVED')
        RETURNING tenant_id, id, payment_id, operation, business_key, amount_minor_units,
                  currency, currency_scale_ref, state, connector_account_id, environment,
                  provider_refund_id, source_revision, evidence, remedy_action_id, created_at, updated_at
        """,
        (tenant_id, refund_id, payment_id, business_key, amount_minor_units, currency, currency_scale_ref, remedy_action_id),
    ).fetchone()
    return row_as_dict(_REFUND_COLUMNS, row)


def mark_refund_succeeded(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    refund_id: str,
    provider_refund_id: str,
    source_revision: str,
    evidence: dict[str, Any],
) -> None:
    """RESERVED/SUBMITTED/PENDING/UNKNOWN -> SUCCEEDED: moves the amount from
    reserved to refunded (SD §4 state table), in one statement so the two
    counters never observably disagree.
    """
    # Transition the refund row first, guarded by its current state, and
    # only move the payment's counters if this call actually performed the
    # transition -- otherwise a retry/duplicate call (refund already
    # SUCCEEDED) would move reserved -> refunded a second time with no
    # corresponding reservation left to draw down.
    transitioned = conn.execute(
        """
        UPDATE refund
        SET state = 'SUCCEEDED', provider_refund_id = %s, source_revision = %s, evidence = %s
        WHERE tenant_id = %s AND id = %s
          AND state IN ('RESERVED', 'SUBMITTED', 'PENDING', 'UNKNOWN')
        RETURNING payment_id, amount_minor_units
        """,
        (provider_refund_id, source_revision, json.dumps(evidence), tenant_id, refund_id),
    ).fetchone()
    if transitioned is None:
        return
    payment_id, amount_minor_units = transitioned
    conn.execute(
        """
        UPDATE payment
        SET reserved_amount_minor_units = reserved_amount_minor_units - %s,
            refunded_amount_minor_units = refunded_amount_minor_units + %s
        WHERE tenant_id = %s AND id = %s
        """,
        (amount_minor_units, amount_minor_units, tenant_id, payment_id),
    )


def release_refund_reservation(
    conn: psycopg.Connection, *, tenant_id: str, refund_id: str, terminal_state: str
) -> None:
    """RESERVED/SUBMITTED -> FAILED/CANCELLED with proven no side effect
    (SD §4: only release once there is no unresolved external action).
    UNKNOWN reservations must never be released through this path.
    """
    if terminal_state not in ("FAILED", "CANCELLED"):
        raise ValueError("release_refund_reservation only accepts FAILED or CANCELLED")
    # Same pattern as mark_refund_succeeded: transition refund first, and
    # only touch the payment's reserved counter if this call actually
    # performed the transition.
    transitioned = conn.execute(
        """
        UPDATE refund
        SET state = %s
        WHERE tenant_id = %s AND id = %s AND state IN ('RESERVED', 'SUBMITTED', 'PENDING')
        RETURNING payment_id, amount_minor_units
        """,
        (terminal_state, tenant_id, refund_id),
    ).fetchone()
    if transitioned is None:
        return
    payment_id, amount_minor_units = transitioned
    conn.execute(
        """
        UPDATE payment
        SET reserved_amount_minor_units = reserved_amount_minor_units - %s
        WHERE tenant_id = %s AND id = %s
        """,
        (amount_minor_units, tenant_id, payment_id),
    )


def submit_refund_to_original_collector(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    refund_id: str,
    collector_account: str,
    connector_account_id: str,
    environment: str,
) -> None:
    """Fence a RESERVED refund to its captured payment's original route.

    A caller cannot use a platform/default account to refund an order collected
    by a channel.  The provider adapter is called only after this transaction
    commits; its result must then go through ``mark_refund_succeeded`` or the
    explicit PENDING/UNKNOWN transition below.
    """
    # Match the reserve_refund replay rule: connector_account_id is a UUID
    # identity, not a spelling.  PostgreSQL accepts equivalent UUID input
    # forms, but a later Python string comparison would otherwise reject an
    # uppercase or compact replay after the first submission was canonicalized.
    (connector_account_id,) = conn.execute(
        "SELECT %s::uuid::text", (connector_account_id,)
    ).fetchone()
    row = conn.execute(
        """UPDATE refund AS r
             SET state = 'SUBMITTED', connector_account_id = %s, environment = %s
             FROM payment AS p
             WHERE r.tenant_id = %s AND r.id = %s AND r.state = 'RESERVED'
               AND p.tenant_id = r.tenant_id AND p.id = r.payment_id
               AND p.collector_account = %s AND p.environment = %s AND p.currency = r.currency
               AND p.currency_scale_ref = r.currency_scale_ref
             RETURNING r.id""",
        (connector_account_id, environment, tenant_id, refund_id, collector_account, environment),
    ).fetchone()
    if row is not None:
        return
    existing = conn.execute(
        """SELECT r.state, r.connector_account_id::text, r.environment, p.collector_account, p.environment,
                  p.currency = r.currency AND p.currency_scale_ref = r.currency_scale_ref
             FROM refund AS r JOIN payment AS p ON p.tenant_id = r.tenant_id AND p.id = r.payment_id
             WHERE r.tenant_id = %s AND r.id = %s FOR UPDATE""",
        (tenant_id, refund_id),
    ).fetchone()
    if existing is None:
        raise ValueError("refund does not exist for this tenant")
    state, submitted_connector, submitted_environment, payment_collector, payment_environment, money_matches = existing
    route_matches = (
        collector_account == payment_collector and environment == payment_environment
        and money_matches
    )
    if state == "SUBMITTED":
        if route_matches and submitted_connector == connector_account_id and submitted_environment == environment:
            return
        raise RefundRouteMismatch("refund replay route must match its captured payment and original submitted connector")
    if not route_matches:
        raise RefundRouteMismatch("refund must match the captured payment collector, environment, currency and scale")
    raise ValueError(f"refund in state {state!r} cannot be submitted")


def mark_refund_awaiting_reconciliation(
    conn: psycopg.Connection, *, tenant_id: str, refund_id: str, state: str, evidence: dict[str, Any]
) -> None:
    """Record known PENDING separately from UNKNOWN; neither releases funds."""
    if state not in ("PENDING", "UNKNOWN"):
        raise ValueError("refund reconciliation state must be PENDING or UNKNOWN")
    conn.execute(
        """UPDATE refund SET state = %s, evidence = %s
             WHERE tenant_id = %s AND id = %s AND state IN ('SUBMITTED', 'PENDING', 'UNKNOWN')""",
        (state, json.dumps(evidence), tenant_id, refund_id),
    )



def confirm_refund_without_effect(conn: psycopg.Connection, *, tenant_id: str, refund_id: str,
                                  evidence: dict[str, Any]) -> None:
    """由已驗證的原路查核回執直接解除保留，保留原始失敗證據。"""
    if (not isinstance(evidence.get("key"), str) or not evidence["key"].strip()
            or evidence.get("verified") is not True or evidence.get("no_effect") is not True
            or evidence.get("state") != "FAILED" or not evidence.get("evidence")):
        raise ValueError("requires verified no-effect evidence")
    row = conn.execute("""UPDATE refund SET state='FAILED',evidence=%s
        WHERE tenant_id=%s AND id=%s AND business_key=%s AND state IN ('SUBMITTED','PENDING','UNKNOWN')
        RETURNING payment_id,amount_minor_units""",
        (json.dumps(evidence), tenant_id, refund_id, evidence["key"])).fetchone()
    if not row:
        raise ValueError("refund is not awaiting this result")
    conn.execute("""UPDATE payment SET reserved_amount_minor_units=reserved_amount_minor_units-%s
        WHERE tenant_id=%s AND id=%s""", (row[1], tenant_id, row[0]))
