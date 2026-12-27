"""補救通知首次同鍵寫入必須由正式唯一鍵仲裁。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
import psycopg

from db.repository import db, execution_repository, remedy_repository
from db.repository.errors import IdempotencyConflict, VersionConflict
from services.aftercare.service import delivery_receipt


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


def _complaint_action_with_notice(
    conn, tenant_id, case_factory, work_factory, payment_chain_factory, *, state="PENDING", evidence=None,
):
    case_id = case_factory(tenant_id)
    work_id = work_factory(tenant_id, case_id)
    order_id = payment_chain_factory(tenant_id, case_id, 100)["order_id"]
    complaint_id, preview_id, action_id, notice_id = (str(uuid4()) for _ in range(4))
    with db.tenant_transaction(conn, tenant_id):
        conn.execute(
            """INSERT INTO complaint
                    (tenant_id, id, case_id, order_id, status, verification_state, requested_outcome)
                VALUES (%s, %s, %s, %s, 'RESOLVING', 'VERIFIED', '{}'::jsonb)""",
            (tenant_id, complaint_id, case_id, order_id),
        )
        conn.execute(
            """INSERT INTO remedy_preview
                    (tenant_id, id, case_id, complaint_id, order_id, work_id, order_revision,
                     policy_version, payload_hash, preview_payload, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, 1, 'v1', repeat('a', 64), '{}'::jsonb, %s)""",
            (tenant_id, preview_id, case_id, complaint_id, order_id, work_id,
             datetime.now(timezone.utc) + timedelta(days=1)),
        )
        execution_repository.create_execution_task(
            conn, tenant_id=tenant_id, task_id=action_id, work_id=work_id,
            kind="ACTION", operation="aftercare.credit_grant", business_key="notice-lock:" + action_id,
            request_hash="a" * 64, request_snapshot={}, postcondition_version="1",
            postcondition={"verified": True},
        )
        conn.execute(
            """INSERT INTO remedy_action
                    (tenant_id, id, preview_id, complaint_id, work_id, root_task_id,
                     selected_item_id, action_type, business_key, authorization_ref, state)
                VALUES (%s, %s, %s, %s, %s, %s, 'notification', 'CREDIT_GRANT', %s, '{}'::jsonb, 'SUCCEEDED')""",
            (tenant_id, action_id, preview_id, complaint_id, work_id, action_id, "notice-lock:" + action_id),
        )
        conn.execute(
            """INSERT INTO remedy_notification
                    (tenant_id, id, remedy_action_id, business_key, state, evidence)
                VALUES (%s, %s, %s, %s, %s, %s)""",
            (tenant_id, notice_id, action_id, "result:" + action_id, state,
             json.dumps(evidence) if evidence is not None else None),
        )
    return complaint_id, action_id


@pytest.mark.parametrize("initial_state,initial_evidence", [
    ("PENDING", {"attempt": "PENDING"}),
    ("DELIVERED", None),
])
@pytest.mark.parametrize("commit", [True, False])
def test_uncommitted_delivery_receipt_blocks_resolution_until_commit_or_rollback(
    app_database_url, conn, tenant_a, tenant_b, case_factory, work_factory, payment_chain_factory,
    initial_state, initial_evidence, commit,
):
    complaint_id, action_id = _complaint_action_with_notice(
        conn, tenant_a, case_factory, work_factory, payment_chain_factory,
        state=initial_state, evidence=initial_evidence,
    )
    key = "result:" + action_id

    def resolve_on_other(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL statement_timeout = '15s'")
            return remedy_repository.resolve_complaint(
                other, tenant_id=tenant_a, complaint_id=complaint_id, expected_revision=1,
                resolution_reason="已送達結案", unresolved_items=[], customer_responded=True,
            )

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        assert other.info.backend_pid != conn.info.backend_pid
        with conn.transaction(force_rollback=not commit):
            with db.tenant_transaction(conn, tenant_a):
                delivery_receipt(conn, action_id, dict(
                    key=key, tenant_id=tenant_a, evidence="channel-verified",
                    verified=True, state="DELIVERED",
                ))
                pending = pool.submit(resolve_on_other, other)
                _wait_for_block(conn, pending, other)
                assert not pending.done()
        if commit:
            assert pending.result(timeout=20) == 2
        else:
            with pytest.raises(ValueError, match="active remedies"):
                pending.result(timeout=20)

    with db.tenant_transaction(conn, tenant_a):
        complaint_row = conn.execute(
            "SELECT status, revision, resolution FROM complaint WHERE tenant_id=%s AND id=%s",
            (tenant_a, complaint_id),
        ).fetchone()
        notice_row = conn.execute(
            "SELECT state, evidence FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, key),
        ).fetchone()
        if commit:
            assert complaint_row[0] == "RESOLVED" and complaint_row[1] == 2 and complaint_row[2] is not None
            assert notice_row[0] == "DELIVERED" and notice_row[1]["evidence"] == "channel-verified"
            with pytest.raises(VersionConflict):
                remedy_repository.resolve_complaint(
                    conn, tenant_id=tenant_a, complaint_id=complaint_id, expected_revision=1,
                    resolution_reason="舊版重複結案", unresolved_items=[], customer_responded=True,
                )
        else:
            assert complaint_row == ("RESOLVING", 1, None)
            assert notice_row == (initial_state, initial_evidence)

    with db.tenant_transaction(conn, tenant_b), pytest.raises(VersionConflict):
        remedy_repository.resolve_complaint(
            conn, tenant_id=tenant_b, complaint_id=complaint_id, expected_revision=1,
            resolution_reason="跨店結案", unresolved_items=[], customer_responded=True,
        )

    with db.tenant_transaction(conn, tenant_a):
        final_complaint = conn.execute(
            "SELECT status, revision FROM complaint WHERE tenant_id=%s AND id=%s",
            (tenant_a, complaint_id),
        ).fetchone()
        complaint_events = conn.execute(
            """SELECT count(*) FROM outbox_event
                WHERE tenant_id=%s AND aggregate_type='Complaint' AND aggregate_id=%s""",
            (tenant_a, complaint_id),
        ).fetchone()[0]
        ledger_counts = conn.execute(
            """SELECT
                (SELECT count(*) FROM refund WHERE tenant_id=%(store)s),
                (SELECT count(*) FROM credit_ledger_entry WHERE tenant_id=%(store)s)""",
            dict(store=tenant_a),
        ).fetchone()
        if commit:
            assert final_complaint == ("RESOLVED", 2)
            assert complaint_events == 1
        else:
            assert final_complaint == ("RESOLVING", 1)
            assert complaint_events == 0
        assert ledger_counts == (0, 0)


def test_legacy_delivered_without_evidence_repairs_once_and_ignores_late_non_delivery(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory,
):
    action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    key = "result:" + action_id
    with db.tenant_transaction(conn, tenant_a):
        conn.execute(
            """INSERT INTO remedy_notification
                    (tenant_id, id, remedy_action_id, business_key, state, evidence)
                VALUES (%s, %s, %s, %s, 'DELIVERED', NULL)""",
            (tenant_a, str(uuid4()), action_id, key),
        )
        for late_state in ("PENDING", "FAILED"):
            remedy_repository.record_remedy_notification(
                conn, tenant_id=tenant_a, notification_id=str(uuid4()),
                remedy_action_id=action_id, business_key=key,
                state=late_state, evidence={"attempt": late_state},
            )
        assert conn.execute(
            "SELECT state, evidence FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, key),
        ).fetchone() == ("DELIVERED", None)
        remedy_repository.record_remedy_notification(
            conn, tenant_id=tenant_a, notification_id=str(uuid4()),
            remedy_action_id=action_id, business_key=key,
            state="DELIVERED", evidence={"receipt": "first-valid"},
        )
        for state, proof in (
            ("DELIVERED", {"receipt": "second-valid"}),
            ("FAILED", {"attempt": "late-failed"}),
            ("PENDING", {"attempt": "late-pending"}),
        ):
            remedy_repository.record_remedy_notification(
                conn, tenant_id=tenant_a, notification_id=str(uuid4()),
                remedy_action_id=action_id, business_key=key, state=state, evidence=proof,
            )
        assert conn.execute(
            "SELECT state, evidence FROM remedy_notification WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, key),
        ).fetchone() == ("DELIVERED", {"receipt": "first-valid"})
