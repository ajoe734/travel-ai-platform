"""Repository for the QuoteSnapshot/Order rows the ENG-05 fulfillment
workflow needs (db/migrations/0004_quote_order_refund_baseline.up.sql;
specs/domain/order.schema.json). Full Quote/Order/Payment domains are ENG-02
scope; this module only adds the read/write paths ENG-02 did not need for
its own refund-concurrency acceptance (ENG-02's fixtures insert these two
tables with raw SQL directly in tests/db/conftest.py; this is the first
production call site).
"""
from __future__ import annotations

import json
from typing import Any

import psycopg
from .rows import row_as_dict

_QUOTE_COLUMNS = [
    "tenant_id", "id", "case_id", "content", "content_hash",
    "total_amount_minor_units", "total_currency", "total_currency_scale_ref",
    "expires_at", "created_at",
]

_ORDER_COLUMNS = [
    "tenant_id", "id", "case_id", "quote_id", "status", "revision",
    "total_amount_minor_units", "total_currency", "total_currency_scale_ref",
    "supplier_booking_status", "supplier_booking_external_ref", "supplier_booking_connector_account_id",
    "supplier_booking_hold_expires_at", "payment_status", "payment_collector_account",
    "payment_external_transaction_id", "payment_captured_amount_minor_units", "payment_captured_currency",
    "created_at", "updated_at",
]


def create_quote_snapshot(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    quote_id: str,
    case_id: str,
    content: dict[str, Any],
    content_hash: str,
    total_amount_minor_units: str,
    total_currency: str,
    total_currency_scale_ref: str,
    expires_at: str | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        f"""
        INSERT INTO quote_snapshot
            (tenant_id, id, case_id, content, content_hash, total_amount_minor_units,
             total_currency, total_currency_scale_ref, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING {", ".join(_QUOTE_COLUMNS)}
        """,
        (
            tenant_id, quote_id, case_id, json.dumps(content, default=str), content_hash,
            total_amount_minor_units, total_currency, total_currency_scale_ref, expires_at,
        ),
    ).fetchone()
    return row_as_dict(_QUOTE_COLUMNS, row)


def get_quote_snapshot(conn: psycopg.Connection, *, tenant_id: str, quote_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        f"SELECT {', '.join(_QUOTE_COLUMNS)} FROM quote_snapshot WHERE tenant_id = %s AND id = %s",
        (tenant_id, quote_id),
    ).fetchone()
    return row_as_dict(_QUOTE_COLUMNS, row) if row is not None else None


def create_order(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    order_id: str,
    case_id: str,
    quote_id: str,
    total_amount_minor_units: str,
    total_currency: str,
    total_currency_scale_ref: str,
) -> dict[str, Any]:
    """Order starts PENDING/NOT_REQUESTED/NOT_REQUESTED: the three domains
    (order/booking/payment) are independent even at creation (SA 04.2)."""
    row = conn.execute(
        f"""
        INSERT INTO order_record
            (tenant_id, id, case_id, quote_id, status, total_amount_minor_units, total_currency,
             total_currency_scale_ref, supplier_booking_status, payment_status)
        VALUES (%s, %s, %s, %s, 'PENDING', %s, %s, %s, 'NOT_REQUESTED', 'NOT_REQUESTED')
        RETURNING {", ".join(_ORDER_COLUMNS)}
        """,
        (tenant_id, order_id, case_id, quote_id, total_amount_minor_units, total_currency, total_currency_scale_ref),
    ).fetchone()
    return row_as_dict(_ORDER_COLUMNS, row)


def get_order(conn: psycopg.Connection, *, tenant_id: str, order_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        f"SELECT {', '.join(_ORDER_COLUMNS)} FROM order_record WHERE tenant_id = %s AND id = %s",
        (tenant_id, order_id),
    ).fetchone()
    return row_as_dict(_ORDER_COLUMNS, row) if row is not None else None


def update_order_supplier_booking(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    order_id: str,
    supplier_booking_status: str,
    external_ref: str | None = None,
    connector_account_id: str | None = None,
) -> dict[str, Any]:
    """Updates only the booking domain column (plus promoting Order.status
    PENDING -> CONFIRMED exactly when the booking is CONFIRMED); payment and
    order status otherwise never move as a side effect of this call (SA 04.2:
    三個來源狀態分開, never merged by one write)."""
    row = conn.execute(
        f"""
        UPDATE order_record
        SET supplier_booking_status = %s,
            supplier_booking_external_ref = COALESCE(%s, supplier_booking_external_ref),
            supplier_booking_connector_account_id = COALESCE(%s, supplier_booking_connector_account_id),
            status = CASE WHEN %s = 'CONFIRMED' AND status = 'PENDING' THEN 'CONFIRMED' ELSE status END
        WHERE tenant_id = %s AND id = %s
        RETURNING {", ".join(_ORDER_COLUMNS)}
        """,
        (
            supplier_booking_status, external_ref, connector_account_id, supplier_booking_status,
            tenant_id, order_id,
        ),
    ).fetchone()
    return row_as_dict(_ORDER_COLUMNS, row)


def lock_payment_order(conn, *, tenant_id, task):
    """依已送根任務鎖定原單。不得用返回頁指定的訂單或金額。"""
    snapshot = task["request_snapshot"]
    row = conn.execute("""
        SELECT o.id FROM execution_task t
        JOIN work w ON (w.tenant_id,w.id)=(t.tenant_id,t.work_id)
        JOIN work_context c ON (c.tenant_id,c.work_id)=(w.tenant_id,w.id) AND c.ref_kind='ORDER'
        JOIN order_record o ON (o.tenant_id,o.case_id,o.id)=(w.tenant_id,w.case_id,c.target_id)
        JOIN quote_snapshot q ON (q.tenant_id,q.case_id,q.id)=(o.tenant_id,o.case_id,o.quote_id)
        WHERE t.tenant_id=%s AND t.id=%s AND t.request_hash=%s AND t.authorization_use_id IS NOT NULL
          AND t.status IN ('EXECUTING','WAITING','UNKNOWN','DONE','FAILED')
          AND w.work_type='BOOKING' AND w.case_id=%s AND o.id=%s AND q.id=%s AND q.content_hash=%s
          AND (o.total_amount_minor_units,o.total_currency,o.total_currency_scale_ref)
            =(q.content->>'total_amount_minor_units',q.content->>'currency',q.content->>'currency_scale_ref')
        FOR UPDATE OF t,o,w
    """, (tenant_id, task["id"], task["request_hash"], snapshot["case_id"], snapshot["order_id"],
          snapshot["quote_id"], snapshot["quote_hash"])).fetchone()
    if not row:
        raise ValueError("payment requires a dispatched booking and original order")
    return get_order(conn, tenant_id=tenant_id, order_id=str(row[0]))


def record_payment_lookup(conn, *, tenant_id, order, account, environment, status, transaction_id=None):
    """呼叫端持有原單鎖。同一收款帳號的外部交易也不能入帳到另一張訂單。"""
    if order["payment_status"] == "CAPTURED":
        return order
    captured = status == "CAPTURED"
    amount = order["total_amount_minor_units"] if captured else None
    currency = order["total_currency"] if captured else None
    if captured:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                     (json.dumps([tenant_id, account, environment, transaction_id]),))
        if conn.execute("""
            SELECT 1 FROM payment WHERE tenant_id=%s AND
              (order_id=%s OR (collector_account=%s AND environment=%s AND external_transaction_id=%s))
        """, (tenant_id, order["id"], account, environment, transaction_id)).fetchone():
            raise ValueError("payment already attributed")
        conn.execute("""
            INSERT INTO payment (tenant_id,id,order_id,collector_account,environment,currency,
                                 currency_scale_ref,captured_amount_minor_units,external_transaction_id)
            VALUES (%s,gen_random_uuid(),%s,%s,%s,%s,%s,%s,%s)
        """, (tenant_id, order["id"], account, environment, currency,
              order["total_currency_scale_ref"], int(amount), transaction_id))
    row = conn.execute(f"""
        UPDATE order_record SET payment_status=%s, payment_collector_account=%s,
            payment_external_transaction_id=%s, payment_captured_amount_minor_units=%s,
            payment_captured_currency=%s, revision=revision+1
        WHERE tenant_id=%s AND id=%s AND payment_status IN ('NOT_REQUESTED','PENDING','UNKNOWN')
          AND (payment_collector_account IS NULL OR payment_collector_account=%s)
          AND payment_external_transaction_id IS NULL
        RETURNING {', '.join(_ORDER_COLUMNS)}
    """, (status, account, transaction_id, amount, currency, tenant_id, order["id"], account)).fetchone()
    if not row:
        raise ValueError("payment route or state changed")
    return row_as_dict(_ORDER_COLUMNS, row)


def mark_supplier_rejected(conn, *, tenant_id, order_id, account):
    row = conn.execute(f"""
        UPDATE order_record SET status='EXCEPTION', supplier_booking_status='CANCELLED',
            supplier_booking_connector_account_id=%s, revision=revision+1
        WHERE tenant_id=%s AND id=%s AND status='PENDING'
        RETURNING {', '.join(_ORDER_COLUMNS)}
    """, (account, tenant_id, order_id)).fetchone()
    if not row:
        raise ValueError("booking no longer pending")
    return row_as_dict(_ORDER_COLUMNS, row)
