"""補救通知首次同鍵寫入必須由正式唯一鍵仲裁。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
import psycopg

from db.repository import db, remedy_repository
from db.repository.errors import IdempotencyConflict


def _variant(value: str, style: str) -> str:
    parsed = UUID(str(value))
    return str(parsed).upper() if style == "upper" else parsed.hex


def _remedy_action(conn, tenant_id, case_factory, work_factory, payment_chain_factory):
    """Create the actual FK target; tests must exercise production schema."""
    case_id = case_factory(tenant_id)
    work_id = work_factory(tenant_id, case_id)
    order_id = payment_chain_factory(tenant_id, case_id, 100)["order_id"]
    preview_id, action_id = str(uuid4()), str(uuid4())
    with db.tenant_transaction(conn, tenant_id):
        conn.execute(
            """INSERT INTO remedy_preview
                    (tenant_id, id, case_id, order_id, work_id, order_revision,
                     policy_version, payload_hash, preview_payload, expires_at)
                VALUES (%s, %s, %s, %s, %s, 1, 'v1', repeat('a', 64), '{}'::jsonb, %s)""",
            (tenant_id, preview_id, case_id, order_id, work_id,
             datetime.now(timezone.utc) + timedelta(days=1)),
        )
        conn.execute(
            """INSERT INTO remedy_action
                    (tenant_id, id, preview_id, work_id, selected_item_id,
                     action_type, business_key, authorization_ref, state)
                VALUES (%s, %s, %s, %s, 'notification', 'CREDIT_GRANT', %s, '{}'::jsonb, 'RESERVED')""",
            (tenant_id, action_id, preview_id, work_id, action_id),
        )
    return action_id


def _request(tenant_id, action_id, *, key="notification-race", state="PENDING"):
    return dict(
        tenant_id=tenant_id, notification_id=str(uuid4()), remedy_action_id=action_id,
        business_key=key, state=state, evidence={"attempt": state},
    )


def _wait_for_block(conn, pending, other):
    deadline = monotonic() + 8
    while not conn.execute(
        "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (other.info.backend_pid,),
    ).fetchone()[0]:
        if pending.done():
            pytest.fail("second notification write finished before first transaction released")
        assert monotonic() < deadline, "second notification write did not wait for the unique-key winner"
        sleep(0.01)


@pytest.mark.parametrize("first_state,second_state", [("PENDING", "FAILED"), ("FAILED", "PENDING")])
def test_first_same_key_insert_keeps_one_row_and_both_connections_continue(
    app_database_url, conn, tenant_a, case_factory, work_factory, payment_chain_factory,
    first_state, second_state,
):
    action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    first = _request(tenant_a, action_id, state=first_state)
    second = _request(tenant_a, action_id, state=second_state)

    def record_on_other(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL statement_timeout = '15s'")
            remedy_repository.record_remedy_notification(other, **second)
            assert other.execute("SELECT 1").fetchone() == (1,)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        assert other.info.backend_pid != conn.info.backend_pid
        with db.tenant_transaction(conn, tenant_a):
            remedy_repository.record_remedy_notification(conn, **first)
            pending = pool.submit(record_on_other, other)
            _wait_for_block(conn, pending, other)
            assert conn.execute("SELECT 1").fetchone() == (1,)
        pending.result(timeout=20)

    with db.tenant_transaction(conn, tenant_a):
        rows = conn.execute(
            """SELECT id::text, remedy_action_id::text, state
                 FROM remedy_notification WHERE tenant_id=%s AND business_key=%s""",
            (tenant_a, first["business_key"]),
        ).fetchall()
    assert len(rows) == 1
    assert UUID(rows[0][1]) == UUID(action_id)
    assert rows[0][2] == second_state


def test_waiting_same_key_insert_wins_after_first_transaction_rolls_back(
    app_database_url, conn, tenant_a, case_factory, work_factory, payment_chain_factory,
):
    action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    first = _request(tenant_a, action_id, key="notification-rollback")
    second = _request(tenant_a, action_id, key=first["business_key"], state="FAILED")

    def record_on_other(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL statement_timeout = '15s'")
            remedy_repository.record_remedy_notification(other, **second)
            assert other.execute("SELECT 1").fetchone() == (1,)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with conn.transaction(force_rollback=True):
            with db.tenant_transaction(conn, tenant_a):
                remedy_repository.record_remedy_notification(conn, **first)
                pending = pool.submit(record_on_other, other)
                _wait_for_block(conn, pending, other)
        pending.result(timeout=20)

    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            "SELECT id::text, state FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, first["business_key"]),
        ).fetchone() == (second["notification_id"], "FAILED")


@pytest.mark.parametrize("style", ["upper", "compact"])
def test_notification_replay_compares_remedy_action_uuid_values(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory, style,
):
    action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    first = _request(tenant_a, action_id, key="notification-uuid-replay")
    with db.tenant_transaction(conn, tenant_a):
        remedy_repository.record_remedy_notification(conn, **first)
    with db.tenant_transaction(conn, _variant(tenant_a, style)):
        remedy_repository.record_remedy_notification(
            conn, **dict(first, tenant_id=_variant(tenant_a, style), notification_id=str(uuid4()),
                         remedy_action_id=_variant(action_id, style)),
        )
        assert conn.execute("SELECT 1").fetchone() == (1,)
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            "SELECT count(*) FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, first["business_key"]),
        ).fetchone()[0] == 1


def test_notification_conflicting_action_is_rejected_without_changing_original(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory,
):
    action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    other_action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    first = _request(tenant_a, action_id, key="notification-action-conflict", state="DELIVERED")
    with db.tenant_transaction(conn, tenant_a):
        remedy_repository.record_remedy_notification(conn, **first)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(IdempotencyConflict):
            remedy_repository.record_remedy_notification(
                conn, **_request(tenant_a, other_action_id, key=first["business_key"], state="FAILED"),
            )
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            """SELECT remedy_action_id::text, state, evidence
                 FROM remedy_notification WHERE tenant_id=%s AND business_key=%s""",
            (tenant_a, first["business_key"]),
        ).fetchone() == (action_id, "DELIVERED", {"attempt": "DELIVERED"})


def test_notification_primary_key_conflict_is_not_treated_as_business_key_replay(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory,
):
    action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    first = _request(tenant_a, action_id, key="notification-primary-key-one")
    with db.tenant_transaction(conn, tenant_a):
        remedy_repository.record_remedy_notification(conn, **first)
        # Let the transaction context observe the expected database error so
        # it rolls back its savepoint before pytest catches it.  Catching it
        # inside the context would make RELEASE run in an aborted transaction.
        with pytest.raises(psycopg.errors.UniqueViolation):
            with conn.transaction():
                remedy_repository.record_remedy_notification(
                    conn,
                    **dict(first, business_key="notification-primary-key-two", state="FAILED"),
                )
        assert conn.execute(
            "SELECT business_key, state FROM remedy_notification WHERE tenant_id=%s AND id=%s",
            (tenant_a, first["notification_id"]),
        ).fetchone() == ("notification-primary-key-one", "PENDING")


def test_delivered_keeps_first_evidence_after_late_pending_and_failed(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory,
):
    action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    delivered = _request(tenant_a, action_id, key="notification-delivered", state="DELIVERED")
    with db.tenant_transaction(conn, tenant_a):
        remedy_repository.record_remedy_notification(conn, **delivered)
        for late_state in ("PENDING", "FAILED"):
            remedy_repository.record_remedy_notification(
                conn, **_request(tenant_a, action_id, key=delivered["business_key"], state=late_state),
            )
        assert conn.execute(
            "SELECT state, evidence FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, delivered["business_key"]),
        ).fetchone() == ("DELIVERED", {"attempt": "DELIVERED"})


def test_same_business_key_is_isolated_by_tenant(
    conn, tenant_a, tenant_b, case_factory, work_factory, payment_chain_factory,
):
    action_a = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    action_b = _remedy_action(conn, tenant_b, case_factory, work_factory, payment_chain_factory)
    with db.tenant_transaction(conn, tenant_a):
        remedy_repository.record_remedy_notification(conn, **_request(tenant_a, action_a, key="tenant-isolation"))
    with db.tenant_transaction(conn, tenant_b):
        remedy_repository.record_remedy_notification(conn, **_request(tenant_b, action_b, key="tenant-isolation"))
        assert conn.execute(
            "SELECT count(*) FROM remedy_notification WHERE business_key='tenant-isolation'",
        ).fetchone()[0] == 1
