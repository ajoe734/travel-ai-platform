"""退款保留重播的付款與補救 UUID 等價表示與雙連線驗證。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest

from db.repository import db, refund_repository
from db.repository.errors import IdempotencyConflict


def _alpha_uuid() -> str:
    """Return a canonical lowercase UUID containing at least one hex letter."""
    while True:
        value = str(uuid4())
        if any(ch in "abcdef" for ch in value):
            assert value != value.upper()
            assert "-" in value
            return value


def _format_uuid(value: str | None, style: str) -> str | None:
    if value is None:
        return None
    if style == "canonical":
        return value
    if style == "upper":
        return value.upper()
    if style == "compact":
        return value.replace("-", "")
    if style == "upper_compact":
        return value.replace("-", "").upper()
    raise ValueError(f"unsupported uuid style: {style}")


@pytest.fixture()
def alpha_tenant(admin_database_url: str) -> str:
    tenant_id = _alpha_uuid()
    with psycopg.connect(admin_database_url, autocommit=True) as admin_conn:
        admin_conn.execute(
            "INSERT INTO tenant (id, name, environment) VALUES (%s, %s, 'TEST')",
            (tenant_id, f"eng02-test-{tenant_id}"),
        )
    return tenant_id


def _create_payment(
    conn: psycopg.Connection,
    tenant_id: str,
    case_id: str,
    *,
    captured_amount: int = 100,
    currency: str = "TWD",
    currency_scale_ref: str = "iso4217-minor-unit-2",
) -> dict[str, str]:
    quote_id = _alpha_uuid()
    order_id = _alpha_uuid()
    payment_id = _alpha_uuid()
    content_hash = hashlib.sha256(quote_id.encode("utf-8")).hexdigest()
    with db.tenant_transaction(conn, tenant_id):
        conn.execute(
            """
            INSERT INTO quote_snapshot
                (tenant_id, id, case_id, content, content_hash, total_amount_minor_units,
                 total_currency, total_currency_scale_ref)
            VALUES (%s, %s, %s, '{}'::jsonb, %s, %s, %s, %s)
            """,
            (tenant_id, quote_id, case_id, content_hash, str(captured_amount), currency, currency_scale_ref),
        )
        conn.execute(
            """
            INSERT INTO order_record
                (tenant_id, id, case_id, quote_id, status, total_amount_minor_units, total_currency,
                 total_currency_scale_ref, supplier_booking_status, payment_status)
            VALUES (%s, %s, %s, %s, 'CONFIRMED', %s, %s, %s, 'CONFIRMED', 'CAPTURED')
            """,
            (tenant_id, order_id, case_id, quote_id, str(captured_amount), currency, currency_scale_ref),
        )
        conn.execute(
            """
            INSERT INTO payment
                (tenant_id, id, order_id, collector_account, environment, currency, currency_scale_ref,
                 captured_amount_minor_units)
            VALUES (%s, %s, %s, 'mock-collector', 'MOCK', %s, %s, %s)
            """,
            (tenant_id, payment_id, order_id, currency, currency_scale_ref, captured_amount),
        )
    return {"quote_id": quote_id, "order_id": order_id, "payment_id": payment_id}


def _create_remedy_action(
    conn: psycopg.Connection,
    tenant_id: str,
    case_id: str,
    order_id: str,
    work_id: str,
) -> str:
    preview_id = _alpha_uuid()
    action_id = _alpha_uuid()
    expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    with db.tenant_transaction(conn, tenant_id):
        conn.execute(
            """
            INSERT INTO remedy_preview
                (tenant_id, id, case_id, order_id, work_id, order_revision,
                 policy_version, payload_hash, preview_payload, expires_at)
            VALUES (%s, %s, %s, %s, %s, 1, 'v1', repeat('a', 64), '{}'::jsonb, %s)
            """,
            (tenant_id, preview_id, case_id, order_id, work_id, expires_at),
        )
        conn.execute(
            """
            INSERT INTO remedy_action
                (tenant_id, id, preview_id, work_id, selected_item_id,
                 action_type, business_key, authorization_ref, state)
            VALUES (%s, %s, %s, %s, 'refund', 'REFUND', %s, '{}'::jsonb, 'RESERVED')
            """,
            (tenant_id, action_id, preview_id, work_id, action_id),
        )
    return action_id


def _snapshot(conn: psycopg.Connection, tenant_id: str, payment_id: str):
    with db.tenant_transaction(conn, tenant_id):
        totals = conn.execute(
            """
            SELECT captured_amount_minor_units, refunded_amount_minor_units, reserved_amount_minor_units
            FROM payment
            WHERE tenant_id = %s AND id = %s
            """,
            (tenant_id, payment_id),
        ).fetchone()
        rows = conn.execute(
            """
            SELECT id::text, payment_id::text, business_key, amount_minor_units,
                   currency, currency_scale_ref, remedy_action_id::text, state
            FROM refund
            WHERE tenant_id = %s AND payment_id = %s
            ORDER BY business_key COLLATE "C", id
            """,
            (tenant_id, payment_id),
        ).fetchall()
    return totals, rows


@pytest.mark.parametrize("has_remedy", [False, True])
@pytest.mark.parametrize("style", ["upper", "compact", "upper_compact"])
def test_equivalent_uuid_replays_reserve_once(
    conn, alpha_tenant, case_factory, work_factory, has_remedy, style,
):
    case_id = case_factory(alpha_tenant)
    work_id = work_factory(alpha_tenant, case_id)
    chain = _create_payment(conn, alpha_tenant, case_id, captured_amount=100)
    payment_id = chain["payment_id"]
    remedy_id = (
        _create_remedy_action(conn, alpha_tenant, case_id, chain["order_id"], work_id)
        if has_remedy
        else None
    )

    with db.tenant_transaction(conn, alpha_tenant):
        original = refund_repository.reserve_refund(
            conn,
            tenant_id=alpha_tenant,
            payment_id=payment_id,
            refund_id=_alpha_uuid(),
            business_key="uuid-replay-key",
            amount_minor_units=30,
            currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2",
            remedy_action_id=remedy_id,
        )

    # First replay formats payment_id and remedy_action_id; second also formats tenant_id.
    with db.tenant_transaction(conn, alpha_tenant):
        replay_payload_ids = refund_repository.reserve_refund(
            conn,
            tenant_id=alpha_tenant,
            payment_id=_format_uuid(payment_id, style),
            refund_id=_alpha_uuid(),
            business_key="uuid-replay-key",
            amount_minor_units=30,
            currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2",
            remedy_action_id=_format_uuid(remedy_id, style),
        )
    formatted_tenant = _format_uuid(alpha_tenant, style)
    with db.tenant_transaction(conn, formatted_tenant):
        replay_all_ids = refund_repository.reserve_refund(
            conn,
            tenant_id=formatted_tenant,
            payment_id=_format_uuid(payment_id, style),
            refund_id=_alpha_uuid(),
            business_key="uuid-replay-key",
            amount_minor_units=30,
            currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2",
            remedy_action_id=_format_uuid(remedy_id, style),
        )

    assert replay_payload_ids == original
    assert replay_all_ids == original
    assert original["payment_id"] == payment_id
    assert original["remedy_action_id"] == remedy_id
    assert _snapshot(conn, alpha_tenant, payment_id) == (
        (100, 0, 30),
        [(original["id"], payment_id, "uuid-replay-key", 30, "TWD", "iso4217-minor-unit-2", remedy_id, "RESERVED")],
    )


@pytest.mark.parametrize("has_remedy", [False, True])
def test_different_payment_or_remedy_rejected_without_mutation(
    conn, alpha_tenant, case_factory, work_factory, has_remedy,
):
    case_id = case_factory(alpha_tenant)
    work_id = work_factory(alpha_tenant, case_id)
    chain_1 = _create_payment(conn, alpha_tenant, case_id, captured_amount=100)
    chain_2 = _create_payment(conn, alpha_tenant, case_id, captured_amount=100)
    payment_1 = chain_1["payment_id"]
    payment_2 = chain_2["payment_id"]
    action_1 = _create_remedy_action(conn, alpha_tenant, case_id, chain_1["order_id"], work_id)
    action_2 = _create_remedy_action(conn, alpha_tenant, case_id, chain_1["order_id"], work_id)
    initial_remedy = action_1 if has_remedy else None

    with db.tenant_transaction(conn, alpha_tenant):
        original = refund_repository.reserve_refund(
            conn,
            tenant_id=alpha_tenant,
            payment_id=payment_1,
            refund_id=_alpha_uuid(),
            business_key="uuid-key",
            amount_minor_units=30,
            currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2",
            remedy_action_id=initial_remedy,
        )

    conflicts = []
    for style in ("canonical", "upper", "compact"):
        conflicts.append((_format_uuid(payment_2, style), _format_uuid(initial_remedy, style)))
    if has_remedy:
        conflicts.append((_format_uuid(payment_1, "upper"), None))
        for style in ("canonical", "upper", "compact"):
            conflicts.append((_format_uuid(payment_1, "compact"), _format_uuid(action_2, style)))
        conflicts.append((_format_uuid(payment_2, "canonical"), _format_uuid(action_1, "upper")))
    else:
        for style in ("canonical", "upper", "compact"):
            conflicts.append((_format_uuid(payment_1, style), _format_uuid(action_1, style)))

    # Catch inside transaction and commit so rollback never hides accidental mutation.
    for bad_payment, bad_remedy in conflicts:
        with db.tenant_transaction(conn, alpha_tenant):
            with pytest.raises(IdempotencyConflict):
                refund_repository.reserve_refund(
                    conn,
                    tenant_id=alpha_tenant,
                    payment_id=bad_payment,
                    refund_id=_alpha_uuid(),
                    business_key="uuid-key",
                    amount_minor_units=30,
                    currency="TWD",
                    currency_scale_ref="iso4217-minor-unit-2",
                    remedy_action_id=bad_remedy,
                )

    # Non-UUID payload mismatches with equivalent uppercase payment_id still conflict.
    for extra in (
        {"amount_minor_units": 29},
        {"currency": "USD"},
        {"currency_scale_ref": "iso4217-minor-unit-0"},
    ):
        req = dict(
            tenant_id=alpha_tenant,
            payment_id=_format_uuid(payment_1, "upper"),
            refund_id=_alpha_uuid(),
            business_key="uuid-key",
            amount_minor_units=30,
            currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2",
            remedy_action_id=_format_uuid(initial_remedy, "upper"),
        )
        req.update(extra)
        with db.tenant_transaction(conn, alpha_tenant):
            with pytest.raises(IdempotencyConflict):
                refund_repository.reserve_refund(conn, **req)

    assert _snapshot(conn, alpha_tenant, payment_1) == (
        (100, 0, 30),
        [(original["id"], payment_1, "uuid-key", 30, "TWD", "iso4217-minor-unit-2", initial_remedy, "RESERVED")],
    )
    assert _snapshot(conn, alpha_tenant, payment_2) == ((100, 0, 0), [])

    # business_key remains exact/case-sensitive rather than normalized.
    with db.tenant_transaction(conn, alpha_tenant):
        separate = refund_repository.reserve_refund(
            conn,
            tenant_id=alpha_tenant,
            payment_id=_format_uuid(payment_1, "upper"),
            refund_id=_alpha_uuid(),
            business_key="UUID-KEY",
            amount_minor_units=20,
            currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2",
            remedy_action_id=_format_uuid(initial_remedy, "compact"),
        )
    assert separate["id"] != original["id"]
    assert _snapshot(conn, alpha_tenant, payment_1) == (
        (100, 0, 50),
        [
            (separate["id"], payment_1, "UUID-KEY", 20, "TWD", "iso4217-minor-unit-2", initial_remedy, "RESERVED"),
            (original["id"], payment_1, "uuid-key", 30, "TWD", "iso4217-minor-unit-2", initial_remedy, "RESERVED"),
        ],
    )


@pytest.mark.parametrize("has_remedy", [False, True])
@pytest.mark.parametrize("style", ["upper", "compact"])
def test_concurrent_dual_connection_uuid_alias_reserves_once(
    app_database_url, conn, alpha_tenant, case_factory, work_factory, has_remedy, style,
):
    case_id = case_factory(alpha_tenant)
    work_id = work_factory(alpha_tenant, case_id)
    chain = _create_payment(conn, alpha_tenant, case_id, captured_amount=100)
    payment_id = chain["payment_id"]
    remedy_id = (
        _create_remedy_action(conn, alpha_tenant, case_id, chain["order_id"], work_id)
        if has_remedy
        else None
    )

    formatted_tenant = _format_uuid(alpha_tenant, style)
    second_req = dict(
        tenant_id=formatted_tenant,
        payment_id=_format_uuid(payment_id, style),
        refund_id=_alpha_uuid(),
        business_key="concurrent-uuid-alias",
        amount_minor_units=70,
        currency="TWD",
        currency_scale_ref="iso4217-minor-unit-2",
        remedy_action_id=_format_uuid(remedy_id, style),
    )

    def reserve_other(other: psycopg.Connection):
        with db.tenant_transaction(other, formatted_tenant):
            other.execute("SET LOCAL statement_timeout = '15s'")
            return refund_repository.reserve_refund(other, **second_req)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        other_pid = other.info.backend_pid
        assert other_pid != conn.info.backend_pid
        with db.tenant_transaction(conn, alpha_tenant):
            original = refund_repository.reserve_refund(
                conn,
                tenant_id=alpha_tenant,
                payment_id=payment_id,
                refund_id=_alpha_uuid(),
                business_key="concurrent-uuid-alias",
                amount_minor_units=70,
                currency="TWD",
                currency_scale_ref="iso4217-minor-unit-2",
                remedy_action_id=remedy_id,
            )
            pending = pool.submit(reserve_other, other)
            deadline = monotonic() + 8
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                (other_pid,),
            ).fetchone()[0]:
                if pending.done():
                    pytest.fail(f"second request finished before first committed: {pending.result()}")
                assert monotonic() < deadline, "second request did not wait for first"
                sleep(0.01)
        replay = pending.result(timeout=20)

    assert replay == original
    assert _snapshot(conn, alpha_tenant, payment_id) == (
        (100, 0, 70),
        [(original["id"], payment_id, "concurrent-uuid-alias", 70, "TWD", "iso4217-minor-unit-2", remedy_id, "RESERVED")],
    )


@pytest.mark.parametrize("conflict_target", ["payment_id", "remedy_action_id"])
def test_concurrent_dual_connection_different_uuid_conflicts_without_mutation(
    app_database_url, conn, alpha_tenant, case_factory, work_factory, conflict_target,
):
    case_id = case_factory(alpha_tenant)
    work_id = work_factory(alpha_tenant, case_id)
    chain_1 = _create_payment(conn, alpha_tenant, case_id, captured_amount=100)
    chain_2 = _create_payment(conn, alpha_tenant, case_id, captured_amount=100)
    payment_1 = chain_1["payment_id"]
    payment_2 = chain_2["payment_id"]
    action_1 = _create_remedy_action(conn, alpha_tenant, case_id, chain_1["order_id"], work_id)
    action_2 = _create_remedy_action(conn, alpha_tenant, case_id, chain_1["order_id"], work_id)

    second_req = dict(
        tenant_id=_format_uuid(alpha_tenant, "upper"),
        payment_id=_format_uuid(payment_2 if conflict_target == "payment_id" else payment_1, "upper"),
        refund_id=_alpha_uuid(),
        business_key="concurrent-uuid-conflict",
        amount_minor_units=70,
        currency="TWD",
        currency_scale_ref="iso4217-minor-unit-2",
        remedy_action_id=_format_uuid(action_2 if conflict_target == "remedy_action_id" else action_1, "compact"),
    )

    def reserve_conflict(other: psycopg.Connection):
        with db.tenant_transaction(other, second_req["tenant_id"]):
            other.execute("SET LOCAL statement_timeout = '15s'")
            with pytest.raises(IdempotencyConflict):
                refund_repository.reserve_refund(other, **second_req)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        other_pid = other.info.backend_pid
        assert other_pid != conn.info.backend_pid
        with db.tenant_transaction(conn, alpha_tenant):
            original = refund_repository.reserve_refund(
                conn,
                tenant_id=alpha_tenant,
                payment_id=payment_1,
                refund_id=_alpha_uuid(),
                business_key="concurrent-uuid-conflict",
                amount_minor_units=70,
                currency="TWD",
                currency_scale_ref="iso4217-minor-unit-2",
                remedy_action_id=action_1,
            )
            pending = pool.submit(reserve_conflict, other)
            deadline = monotonic() + 8
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                (other_pid,),
            ).fetchone()[0]:
                if pending.done():
                    pytest.fail(f"second request finished before first committed: {pending.result()}")
                assert monotonic() < deadline, "second request did not wait for first"
                sleep(0.01)
        pending.result(timeout=20)

    assert _snapshot(conn, alpha_tenant, payment_1) == (
        (100, 0, 70),
        [(original["id"], payment_1, "concurrent-uuid-conflict", 70, "TWD", "iso4217-minor-unit-2", action_1, "RESERVED")],
    )
    assert _snapshot(conn, alpha_tenant, payment_2) == ((100, 0, 0), [])
