"""PostgreSQL concurrency tests for technical usage cost finalization.

Task: ``FV1-IMPROVEMENT-COST-DEV-7`` (synthetic data only). Continues
``test_billing_usage_replay.py`` (``FV1-IMPROVEMENT-COST-DEV-2``, formal
usage replay and cross-period observation) and
``test_notification_charge_concurrency.py`` (``FV1-IMPROVEMENT-COST-DEV-6``,
``store_transaction``/actor/lock-wait method) by exercising the formal
``services.billing.results.record_usage_cost`` entry point directly: a
committed, unpriced ``QUERY`` technical usage record finalized by two
independent PostgreSQL connections racing on the same ``INCOMPLETE`` row.

Runs against the real migrated schema (``0001``--``0015``),
``services/organization/install.sql``, ``app_role`` RLS policies, and
``StoreSession`` (for post-commit reconnect verification snapshots).
Concurrent write paths use independent ``repo_db.connect`` connections
inside ``full_v1.store_transaction`` so they contend directly on the
``record_operational_cost`` advisory locks guarding a cost's
``business_key`` and its ``:final`` correction row, rather than serializing
earlier on ``StoreSession``'s tenant-wide ``authorization:`` lock.

Parent task ``FV1-IMPROVEMENT-COST`` retains live channel sources, real
pricing/provider settlement, and final external acceptance; verified PG
evidence from this suite maps back to ``cost_replay`` and
``metric_provenance``.
"""
from __future__ import annotations

import contextlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest

from db.repository import (
    billing_repository,
    case_repository,
    db as repo_db,
    full_v1,
    work_repository,
)
from db.repository.errors import IdempotencyConflict
from services.billing.export import export_json, read_details
from services.billing.results import charge_result, digest, record_usage_cost
from services.insights import build_store_sources
from services.insights.improvement_metrics import calculate_periods
from services.organization.context import StoreSession

_TWD_SCALE = "iso4217-minor-unit-2"
_JPY_SCALE = "iso4217-JPY"
_CONTRACT_ID = "enterprise-plan"
_SOURCE_VERSION = "pg-usage-finalization-concurrency-v1"
_COST_KIND = "QUERY"
_UNIT = "query"


def _uid() -> str:
    return str(uuid4())


@pytest.fixture(scope="module", autouse=True)
def organization_schema(admin_database_url: str) -> None:
    """Install the organization schema once if not already present."""
    install_sql = Path(__file__).resolve().parents[3] / "services/organization/install.sql"
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        if admin.execute("SELECT to_regclass('public.scope_event')").fetchone()[0] is None:
            admin.execute(install_sql.read_text())


@pytest.fixture()
def billing_stores(
    conn, admin_database_url: str, app_database_url: str, organization_schema
) -> dict[str, str]:
    """Create two isolated MANAGER-accessible stores without baseline fixture noise."""
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    org = _uid()
    actor = _uid()
    store_a = _uid()
    store_b = _uid()
    with psycopg.connect(admin_database_url) as admin:
        admin.execute(
            "INSERT INTO operating_organization (id, name) VALUES (%s, %s)",
            (org, "Synthetic Usage Finalization Concurrency Org"),
        )
        for store_id, label in ((store_a, "store-a"), (store_b, "store-b")):
            admin.execute(
                "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                (store_id, f"usage-finalization-concurrency-{label}-{store_id}", org),
            )
            admin.execute(
                """INSERT INTO store_membership (tenant_id, actor_id, login_role, store_role)
                   VALUES (%s, %s, %s, 'MANAGER')""",
                (store_id, actor, login),
            )
    return {
        "org": org,
        "actor": actor,
        "store_a": store_a,
        "store_b": store_b,
        "app_database_url": app_database_url,
    }


def _open_session(stores: dict[str, str]) -> tuple[psycopg.Connection, StoreSession]:
    connection = repo_db.connect(stores["app_database_url"])
    return connection, StoreSession(
        connection,
        organization_id=stores["org"],
        actor_id=stores["actor"],
    )


def _wait_for_advisory_lock(
    conn: psycopg.Connection, other_pid: int, future, *, timeout: float = 5.0
) -> bool:
    """Observe that ``other_pid`` is genuinely blocked on ``conn``'s advisory lock."""
    deadline = monotonic() + timeout
    while monotonic() < deadline and not future.done():
        (blocked,) = conn.execute(
            """SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))
                  AND EXISTS (
                      SELECT 1 FROM pg_locks
                      WHERE pid = %s AND locktype = 'advisory' AND NOT granted
                  )""",
            (other_pid, other_pid),
        ).fetchone()
        if blocked:
            return True
        sleep(0.01)
    return False


class _ForcedRollback(Exception):
    """Sentinel raised inside ``full_v1.store_transaction`` to trigger a real PG ROLLBACK."""


@contextlib.contextmanager
def _store_tx(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    actor_id: str,
    rollback: bool = False,
):
    """Run a real top-level ``full_v1.store_transaction`` on an IDLE connection with optional rollback."""
    try:
        with full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id):
            yield conn
            if rollback:
                raise _ForcedRollback()
    except _ForcedRollback:
        pass


def _db_time_window(conn: psycopg.Connection) -> tuple:
    tx_now = conn.execute("SELECT now()").fetchone()[0]
    day = tx_now.astimezone(timezone.utc).date()
    prev_day = day - timedelta(days=1)
    base_at = datetime.combine(day, time.min, timezone.utc)
    effective_at = datetime.combine(prev_day, time.min, timezone.utc).isoformat()
    return prev_day, day, base_at, effective_at


def _create_case(conn: psycopg.Connection, *, tenant_id: str, case_id: str) -> str:
    case_repository.create_case(
        conn,
        tenant_id=tenant_id,
        case_id=case_id,
        case_type="BOOKING",
        demand_revision=1,
        current_owner={"actor_kind": "AI_AGENT"},
        next_step={"topic": "usage-finalization-concurrency"},
    )
    return case_id


def _create_work(conn: psycopg.Connection, *, tenant_id: str, case_id: str, occurred_at: str) -> str:
    """Create one COMPLETED work -- the only terminal status these tests exercise."""
    work_id = _uid()
    proof_id = _uid()
    work_repository.create_work(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        case_id=case_id,
        work_type="BOOKING",
        objective="synthetic usage finalization concurrency work",
        completion_contract_version="v1",
        completion_conditions=[],
        principal={"actor_kind": "AI_AGENT"},
        status="RUNNING",
    )
    work_repository.create_completion_evidence(
        conn,
        tenant_id=tenant_id,
        evidence_id=proof_id,
        work_id=work_id,
        evidence_type="SUPPLIER_BOOKING_CONFIRMATION",
        environment="MOCK",
        external_ref=f"synthetic:{work_id}",
        observed_at=occurred_at,
        verified_at=occurred_at,
        verifier_version="v1",
    )
    record = {
        "evidence_refs": [{"tenant_id": tenant_id, "id": proof_id}],
        "completed_at": occurred_at,
        "completion_contract_version": "v1",
        "verifier_version": "v1",
    }
    work_repository.update_work_status(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        expected_revision=1,
        new_status="COMPLETED",
        completion_record=record,
    )
    work_repository.append_work_event(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type="work.completed",
        schema_version="1.0",
        payload={"completion_record": record},
        occurred_at=occurred_at,
    )
    return work_id


def _create_order_chain(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    case_id: str,
    currency: str,
    scale: str,
    captured: int,
    created_at: str,
) -> str:
    quote_id = _uid()
    order_id = _uid()
    payment_id = _uid()
    conn.execute(
        """INSERT INTO quote_snapshot
               (tenant_id, id, case_id, content, content_hash,
                total_amount_minor_units, total_currency, total_currency_scale_ref, created_at)
           VALUES (%s, %s, %s, '{"ok":true}', repeat('a', 64), %s, %s, %s, %s)""",
        (tenant_id, quote_id, case_id, str(captured), currency, scale, created_at),
    )
    conn.execute(
        """INSERT INTO order_record
               (tenant_id, id, case_id, quote_id, status,
                total_amount_minor_units, total_currency, total_currency_scale_ref,
                supplier_booking_status, payment_status, created_at)
           VALUES (%s, %s, %s, %s, 'CONFIRMED', %s, %s, %s, 'CONFIRMED', 'CAPTURED', %s)""",
        (tenant_id, order_id, case_id, quote_id, str(captured), currency, scale, created_at),
    )
    conn.execute(
        """INSERT INTO payment
               (tenant_id, id, order_id, collector_account, environment,
                currency, currency_scale_ref, captured_amount_minor_units,
                refunded_amount_minor_units, created_at)
           VALUES (%s, %s, %s, 'psp-main', 'MOCK', %s, %s, %s, 0, %s)""",
        (tenant_id, payment_id, order_id, currency, scale, captured, created_at),
    )
    return order_id


def _create_contract(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    currency: str,
    scale: str,
    effective_at: str,
    work_rate: int = 25,
    contract_id: str = _CONTRACT_ID,
) -> dict:
    terms = {"rates": {"WORK_COMPLETED": {"unit": "work", "minor_units": work_rate, "included": 0}}}
    return billing_repository.create_contract_version(
        conn,
        tenant_id=tenant_id,
        contract_version_id=_uid(),
        contract_id=contract_id,
        version=1,
        terms=terms,
        terms_hash=digest(terms),
        currency=currency,
        currency_scale_ref=scale,
        effective_at=effective_at,
    )


def _create_incomplete(conn: psycopg.Connection, *, work_id: str, usage_id: str, observed_at: datetime) -> dict:
    return record_usage_cost(
        conn,
        work_id=work_id,
        usage_id=usage_id,
        cost_kind=_COST_KIND,
        quantity=1,
        unit=_UNIT,
        observed_at=observed_at,
        manual_remediation=False,
    )


def _finalize(
    conn: psycopg.Connection,
    *,
    work_id: str,
    usage_id: str,
    amount_minor_units: int,
    currency: str,
    currency_scale_ref: str,
    provider_usage_ref: str,
    observed_at: datetime,
) -> dict:
    return record_usage_cost(
        conn,
        work_id=work_id,
        usage_id=usage_id,
        cost_kind=_COST_KIND,
        quantity=1,
        unit=_UNIT,
        observed_at=observed_at,
        manual_remediation=False,
        amount_minor_units=amount_minor_units,
        currency=currency,
        currency_scale_ref=currency_scale_ref,
        provider_usage_ref=provider_usage_ref,
    )


def _run_finalize(other: psycopg.Connection, tenant_id: str, actor_id: str, **kwargs) -> dict:
    with full_v1.store_transaction(other, tenant_id=tenant_id, actor_id=actor_id):
        other.execute("SET LOCAL statement_timeout = '10s'")
        return _finalize(other, **kwargs)


_COST_ROW_COLUMNS = (
    "tenant_id", "id", "case_id", "order_id", "business_key", "cost_kind",
    "outcome", "cost_status", "manual_remediation", "quantity", "unit",
    "amount_minor_units", "currency", "currency_scale_ref", "provider_usage_ref",
    "supersedes_cost_id", "occurred_at",
)


def _raw_cost_rows(session: StoreSession, scope) -> list[dict]:
    # Intentionally omit WHERE tenant_id=... so app_role RLS enforces visibility.
    with session.command(scope) as ctx:
        rows = ctx.conn.execute(
            """SELECT tenant_id::text, id::text, case_id::text, order_id::text, business_key,
                      cost_kind, outcome, cost_status, manual_remediation, quantity, unit,
                      amount_minor_units, currency, currency_scale_ref, provider_usage_ref,
                      supersedes_cost_id::text, occurred_at
               FROM operational_cost_record
               ORDER BY business_key, id"""
        ).fetchall()
    return [dict(zip(_COST_ROW_COLUMNS, row)) for row in rows]


@pytest.mark.parametrize("rollback", [False, True])
def test_concurrent_identical_finalization_waits_on_lock_and_rollback_lets_second_finalize(
    billing_stores, rollback: bool
):
    store_a = billing_stores["store_a"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]

    with repo_db.connect(app_url) as setup_conn, full_v1.store_transaction(
        setup_conn, tenant_id=store_a, actor_id=actor
    ):
        prev_day, day, base_at, effective_at = _db_time_window(setup_conn)
        case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
        work_a = _create_work(setup_conn, tenant_id=store_a, case_id=case_a, occurred_at=base_at.isoformat())
        usage_id = _uid()
        incomplete = _create_incomplete(setup_conn, work_id=work_a, usage_id=usage_id, observed_at=base_at)

    assert incomplete["cost_status"] == "INCOMPLETE"
    assert incomplete["amount_minor_units"] is None

    common = dict(
        work_id=work_a,
        usage_id=usage_id,
        amount_minor_units=9,
        currency="TWD",
        currency_scale_ref=_TWD_SCALE,
        provider_usage_ref="prov:cc:identical:1",
        observed_at=base_at + timedelta(seconds=5),
    )

    with (
        repo_db.connect(app_url) as conn1,
        repo_db.connect(app_url) as conn2,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert conn1.info.backend_pid != conn2.info.backend_pid
        with _store_tx(conn1, tenant_id=store_a, actor_id=actor, rollback=rollback):
            first = _finalize(conn1, **common)
            future = pool.submit(_run_finalize, conn2, store_a, actor, **common)
            blocked = _wait_for_advisory_lock(conn1, conn2.info.backend_pid, future)

        second = future.result(timeout=12)
        assert blocked, "第二條連線未在補正 advisory lock 上等待第一條交易"

    expected = second if rollback else first
    if rollback:
        assert second["id"] != first["id"]
    else:
        assert second == first
    assert expected["cost_status"] == "ACTUAL"
    assert expected["amount_minor_units"] == 9
    assert expected["supersedes_cost_id"] == incomplete["id"]
    assert expected["business_key"] == f"usage:{usage_id}:final"

    conn_check, session_check = _open_session(billing_stores)
    try:
        scope_a = session_check.switch(store_a)
        rows = {r["id"]: r for r in _raw_cost_rows(session_check, scope_a)}
        assert set(rows) == {incomplete["id"], expected["id"]}
        assert rows[incomplete["id"]]["cost_status"] == "INCOMPLETE"
        assert rows[incomplete["id"]]["amount_minor_units"] is None  # 不可變；缺價不補零
        assert rows[expected["id"]]["cost_status"] == "ACTUAL"
        assert rows[expected["id"]]["supersedes_cost_id"] == incomplete["id"]

        # Replaying the identical correction after reconnect stays idempotent.
        with session_check.command(scope_a) as ctx:
            assert _finalize(ctx.conn, **common) == expected
        assert set(r["id"] for r in _raw_cost_rows(session_check, scope_a)) == {incomplete["id"], expected["id"]}
    finally:
        conn_check.close()


@pytest.mark.parametrize("leader_amount", [9, 11])
def test_concurrent_conflicting_finalization_waits_on_lock_then_rejects_the_loser(
    billing_stores, leader_amount: int
):
    store_a = billing_stores["store_a"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]
    follower_amount = 11 if leader_amount == 9 else 9

    with repo_db.connect(app_url) as setup_conn, full_v1.store_transaction(
        setup_conn, tenant_id=store_a, actor_id=actor
    ):
        prev_day, day, base_at, effective_at = _db_time_window(setup_conn)
        case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
        work_a = _create_work(setup_conn, tenant_id=store_a, case_id=case_a, occurred_at=base_at.isoformat())
        usage_id = _uid()
        incomplete = _create_incomplete(setup_conn, work_id=work_a, usage_id=usage_id, observed_at=base_at)

    finalize_at = base_at + timedelta(seconds=5)
    # Both sides submit the SAME provider_usage_ref and differ ONLY in
    # amount_minor_units. ``_same_cost`` (db/repository/billing_repository.py)
    # compares both fields; if it ever stopped comparing amount while still
    # comparing the ref, a ref-driven rejection would mask that regression.
    # Varying the ref alongside the amount (as a prior revision of this test
    # did) cannot distinguish the two -- the loser would be rejected either way.
    shared_ref = f"prov:cc:conflict:{usage_id}"
    leader_args = dict(
        work_id=work_a, usage_id=usage_id, amount_minor_units=leader_amount,
        currency="TWD", currency_scale_ref=_TWD_SCALE,
        provider_usage_ref=shared_ref, observed_at=finalize_at,
    )
    follower_args = dict(
        work_id=work_a, usage_id=usage_id, amount_minor_units=follower_amount,
        currency="TWD", currency_scale_ref=_TWD_SCALE,
        provider_usage_ref=shared_ref, observed_at=finalize_at,
    )

    with (
        repo_db.connect(app_url) as conn1,
        repo_db.connect(app_url) as conn2,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert conn1.info.backend_pid != conn2.info.backend_pid
        with full_v1.store_transaction(conn1, tenant_id=store_a, actor_id=actor):
            leader = _finalize(conn1, **leader_args)
            future = pool.submit(_run_finalize, conn2, store_a, actor, **follower_args)
            blocked = _wait_for_advisory_lock(conn1, conn2.info.backend_pid, future)
            # conn1 commits here, releasing conn2's blocked advisory lock wait.

        with pytest.raises(IdempotencyConflict, match="different cost content"):
            future.result(timeout=12)
    assert blocked, "第二條連線未在補正 advisory lock 上等待第一條交易"

    assert leader["cost_status"] == "ACTUAL"
    assert leader["amount_minor_units"] == leader_amount
    assert leader["supersedes_cost_id"] == incomplete["id"]

    conn_check, session_check = _open_session(billing_stores)
    try:
        scope_a = session_check.switch(store_a)
        rows = {r["id"]: r for r in _raw_cost_rows(session_check, scope_a)}
        # Exactly one effective ACTUAL exists; the rejected loser never persisted a row,
        # and the original INCOMPLETE evidence row is untouched regardless of which
        # amount led. Both sides shared the same provider_usage_ref, so this
        # rejection is attributable only to the amount mismatch.
        assert set(rows) == {incomplete["id"], leader["id"]}
        assert rows[incomplete["id"]]["cost_status"] == "INCOMPLETE"
        assert rows[incomplete["id"]]["amount_minor_units"] is None
        assert rows[leader["id"]]["cost_status"] == "ACTUAL"
        assert rows[leader["id"]]["amount_minor_units"] == leader_amount
        assert rows[leader["id"]]["provider_usage_ref"] == shared_ref
        assert rows[leader["id"]]["supersedes_cost_id"] == incomplete["id"]

        # Replaying the loser's content after reconnect still conflicts; the winner is untouched.
        with pytest.raises(IdempotencyConflict, match="different cost content"):
            with session_check.command(scope_a) as ctx:
                _finalize(ctx.conn, **follower_args)
        assert set(r["id"] for r in _raw_cost_rows(session_check, scope_a)) == {incomplete["id"], leader["id"]}
    finally:
        conn_check.close()


@pytest.mark.parametrize("store_a_rollback", [False, True])
def test_cross_tenant_identical_usage_id_finalization_is_isolated_under_concurrency(
    billing_stores, store_a_rollback: bool
):
    store_a = billing_stores["store_a"]
    store_b = billing_stores["store_b"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]
    shared_usage_id = _uid()

    with repo_db.connect(app_url) as setup_conn:
        with full_v1.store_transaction(setup_conn, tenant_id=store_a, actor_id=actor):
            prev_day_a, day_a, base_a, effective_a = _db_time_window(setup_conn)
            case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
            work_a = _create_work(setup_conn, tenant_id=store_a, case_id=case_a, occurred_at=base_a.isoformat())
            incomplete_a = _create_incomplete(setup_conn, work_id=work_a, usage_id=shared_usage_id, observed_at=base_a)
        with full_v1.store_transaction(setup_conn, tenant_id=store_b, actor_id=actor):
            prev_day_b, day_b, base_b, effective_b = _db_time_window(setup_conn)
            case_b = _create_case(setup_conn, tenant_id=store_b, case_id=_uid())
            work_b = _create_work(setup_conn, tenant_id=store_b, case_id=case_b, occurred_at=base_b.isoformat())
            incomplete_b = _create_incomplete(setup_conn, work_id=work_b, usage_id=shared_usage_id, observed_at=base_b)

    common_a = dict(
        work_id=work_a, usage_id=shared_usage_id, amount_minor_units=9, currency="TWD",
        currency_scale_ref=_TWD_SCALE, provider_usage_ref="prov:cc:xt:a",
        observed_at=base_a + timedelta(seconds=5),
    )
    common_b = dict(
        work_id=work_b, usage_id=shared_usage_id, amount_minor_units=20, currency="JPY",
        currency_scale_ref=_JPY_SCALE, provider_usage_ref="prov:cc:xt:b",
        observed_at=base_b + timedelta(seconds=5),
    )

    with (
        repo_db.connect(app_url) as conn_a1,
        repo_db.connect(app_url) as conn_a2,
        repo_db.connect(app_url) as conn_b,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        assert len({conn_a1.info.backend_pid, conn_a2.info.backend_pid, conn_b.info.backend_pid}) == 3
        with _store_tx(conn_a1, tenant_id=store_a, actor_id=actor, rollback=store_a_rollback):
            fee_a1 = _finalize(conn_a1, **common_a)
            future_a2 = pool.submit(_run_finalize, conn_a2, store_a, actor, **common_a)
            blocked_a2 = _wait_for_advisory_lock(conn_a1, conn_a2.info.backend_pid, future_a2)
            future_b = pool.submit(_run_finalize, conn_b, store_b, actor, **common_b)
            # Store B must complete and commit while Store A holds its advisory locks uncommitted,
            # proving the two tenants' identical usage ids never share a lock key.
            fee_b = future_b.result(timeout=10)

        fee_a2 = future_a2.result(timeout=12)
        assert blocked_a2, "同租戶第二條連線未在 advisory lock 上等待第一條交易"

    expected_a = fee_a2 if store_a_rollback else fee_a1
    if store_a_rollback:
        assert fee_a2["id"] != fee_a1["id"]
    else:
        assert fee_a2 == fee_a1

    assert expected_a["currency"] == "TWD"
    assert expected_a["supersedes_cost_id"] == incomplete_a["id"]
    assert fee_b["currency"] == "JPY"
    assert fee_b["supersedes_cost_id"] == incomplete_b["id"]
    assert fee_b["id"] != expected_a["id"]

    conn_check, session_check = _open_session(billing_stores)
    try:
        scope_b = session_check.switch(store_b)
        rows_b = _raw_cost_rows(session_check, scope_b)
        assert {r["id"] for r in rows_b} == {incomplete_b["id"], fee_b["id"]}
        serialized_b = json.dumps(rows_b, default=str)
        for leaked in (expected_a["id"], incomplete_a["id"], store_a, case_a, work_a):
            assert leaked not in serialized_b
        assert "TWD" not in serialized_b

        scope_a = session_check.switch(store_a)
        rows_a = _raw_cost_rows(session_check, scope_a)
        assert {r["id"] for r in rows_a} == {incomplete_a["id"], expected_a["id"]}
        serialized_a = json.dumps(rows_a, default=str)
        for leaked in (fee_b["id"], incomplete_b["id"], store_b, case_b, work_b):
            assert leaked not in serialized_a
        assert "JPY" not in serialized_a
    finally:
        conn_check.close()


def test_reconnect_preserves_missing_then_finalized_cost_without_double_counting_or_recharging_fee(
    billing_stores,
):
    store_a = billing_stores["store_a"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]

    with repo_db.connect(app_url) as setup_conn, full_v1.store_transaction(
        setup_conn, tenant_id=store_a, actor_id=actor
    ):
        prev_day, day, base_at, effective_at = _db_time_window(setup_conn)
        next_day = day + timedelta(days=1)
        after_next_day = day + timedelta(days=2)
        next_day_utc = datetime.combine(next_day, time.min, timezone.utc)
        after_next_day_utc = datetime.combine(after_next_day, time.min, timezone.utc)

        case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
        work_a = _create_work(setup_conn, tenant_id=store_a, case_id=case_a, occurred_at=base_at.isoformat())
        _create_order_chain(
            setup_conn, tenant_id=store_a, case_id=case_a, currency="TWD", scale=_TWD_SCALE,
            captured=1000, created_at=base_at.isoformat(),
        )
        _create_contract(
            setup_conn, tenant_id=store_a, currency="TWD", scale=_TWD_SCALE,
            effective_at=effective_at, work_rate=25,
        )
        fee_a = charge_result(setup_conn, contract_id=_CONTRACT_ID, kind="WORK_COMPLETED", source_id=work_a)

        usage_id = _uid()
        incomplete = _create_incomplete(setup_conn, work_id=work_a, usage_id=usage_id, observed_at=base_at)

    # Period 1 snapshot BEFORE finalize: the unpriced usage is not zero-filled.
    conn_before, session_before = _open_session(billing_stores)
    try:
        scope_a = session_before.switch(store_a)
        details_before = read_details(session_before, scope_a, before=next_day_utc)
        assert details_before["missing_count"] == 1
        assert details_before["missing_ids"] == [incomplete["id"]]
        exported_before = export_json(session_before, scope_a, before=next_day_utc)
        assert json.loads(exported_before) == details_before

        with session_before.command(scope_a) as ctx:
            sources_before = build_store_sources(
                ctx.conn, tenant_id=store_a, store_id=store_a, timezone="UTC",
                as_of=next_day_utc.isoformat(), version=_SOURCE_VERSION,
            )
        (period1_before,) = calculate_periods(
            sources_before, tenant_id=store_a, store_id=store_a, case_id=case_a,
            boundaries=(day, next_day), minimum_sample=1,
        )
        prof_unknown_before = next(
            r for r in period1_before
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] is None
        )
        assert prof_unknown_before["numerator"]["value"] is None
        assert prof_unknown_before["numerator"]["known_cost"] is None
        assert prof_unknown_before["coverage"]["missing_costs"] == {"query": 1}
        assert prof_unknown_before["coverage"]["unpriced_non_order_cost_source_ids"] == [incomplete["id"]]
        assert prof_unknown_before["coverage"]["complete"] is False

        # The TWD technical-cost axis for the one converted order has no
        # ACTUAL cost yet. known_cost must stay None here -- never the
        # WORK_COMPLETED business fee (25), which is a separate ledger
        # (business_fee_charge) outside operational_cost_record entirely.
        prof_twd_before = next(
            r for r in period1_before
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert prof_twd_before["numerator"]["known_cost"] is None
        assert prof_twd_before["numerator"]["value"] is None
        # "unspecified" is this plain order's own empty cost declaration (no
        # cost_records, no required_cost_kinds); "non_order_currency_unknown"
        # is the still-INCOMPLETE query usage recorded in another currency.
        assert prof_twd_before["coverage"]["missing_costs"] == {
            "non_order_currency_unknown": 1, "unspecified": 1,
        }
        assert prof_twd_before["coverage"]["non_order_cost_source_ids"] == []
        assert prof_twd_before["denominator"] == {"value": 1, "unit": "orders"}

        # The other three improvement axes (Revenue/Operations/Customer) must
        # also be exercised: an assertion suite that only reads
        # known_cost_contribution would still pass if these axes' outputs
        # were silently dropped or miscomputed.
        rev_twd_before = next(
            r for r in period1_before
            if r["metric_key"] == "refund_adjusted_revenue" and r["numerator"]["currency"] == "TWD"
        )
        assert rev_twd_before["numerator"] == {
            "value": 1000, "revenue": 1000, "refund": 0,
            "currency": "TWD", "currency_scale_ref": _TWD_SCALE, "unit": "minor",
        }
        assert rev_twd_before["denominator"] == {"value": 1, "unit": "orders"}

        ops_before = next(r for r in period1_before if r["metric_key"] == "fully_automated_rate")
        assert ops_before["numerator"] == {"value": 1, "released_minutes": None}
        assert ops_before["denominator"] == {"value": 1, "unit": "eligible_work"}

        cust_before = next(r for r in period1_before if r["metric_key"] == "resolution_rate")
        assert cust_before["numerator"] == {"value": None}
        assert cust_before["denominator"] == {"value": 0, "unit": "cases_with_known_resolution"}
        assert cust_before["coverage"]["total_cases"] == 1
    finally:
        conn_before.close()

    # Finalize via two genuinely racing connections, not a single sequential writer.
    finalize_at = next_day_utc + timedelta(hours=1)
    common = dict(
        work_id=work_a, usage_id=usage_id, amount_minor_units=9, currency="TWD",
        currency_scale_ref=_TWD_SCALE, provider_usage_ref="prov:cc:reconnect:1", observed_at=finalize_at,
    )
    with (
        repo_db.connect(app_url) as conn1,
        repo_db.connect(app_url) as conn2,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert conn1.info.backend_pid != conn2.info.backend_pid
        with full_v1.store_transaction(conn1, tenant_id=store_a, actor_id=actor):
            first = _finalize(conn1, **common)
            future = pool.submit(_run_finalize, conn2, store_a, actor, **common)
            blocked = _wait_for_advisory_lock(conn1, conn2.info.backend_pid, future)
        second = future.result(timeout=12)
        assert blocked, "第二條連線未在補正 advisory lock 上等待第一條交易"
    assert second == first
    final = first
    assert final["supersedes_cost_id"] == incomplete["id"]

    # Reconnect once more; verify the original row, cutoff snapshots, export and the
    # four-axis improvement metrics agree without double-counting the technical cost
    # or re-charging the business fee.
    conn_after, session_after = _open_session(billing_stores)
    try:
        scope_a = session_after.switch(store_a)
        rows = {r["id"]: r for r in _raw_cost_rows(session_after, scope_a)}
        assert set(rows) == {incomplete["id"], final["id"]}
        assert rows[incomplete["id"]]["cost_status"] == "INCOMPLETE"
        assert rows[incomplete["id"]]["amount_minor_units"] is None

        # The closed period 1 (cutoff before the correction) still shows the gap, not zero.
        details_closed = read_details(session_after, scope_a, before=next_day_utc)
        assert details_closed["missing_count"] == 1
        assert details_closed["missing_ids"] == [incomplete["id"]]

        # A cutoff after the correction resolves the gap and leaves the business fee alone.
        details_open = read_details(session_after, scope_a, before=after_next_day_utc)
        assert details_open["missing_count"] == 0
        assert len(details_open["fees"]) == 1
        assert details_open["fees"][0]["id"] == fee_a["id"]
        assert details_open["fees"][0]["amount_minor_units"] == "25"
        twd_metrics = details_open["groups"][0]["metrics"]
        assert twd_metrics["QUERY"]["amount_minor_units"] == "9"
        assert twd_metrics["QUERY"]["supersedes"] == {final["id"]: incomplete["id"]}
        exported_open = export_json(session_after, scope_a, before=after_next_day_utc)
        assert json.loads(exported_open) == details_open

        with session_after.command(scope_a) as ctx:
            sources_after = build_store_sources(
                ctx.conn, tenant_id=store_a, store_id=store_a, timezone="UTC",
                as_of=after_next_day_utc.isoformat(), version=_SOURCE_VERSION,
            )
        period1_after, period2_after = calculate_periods(
            sources_after, tenant_id=store_a, store_id=store_a, case_id=case_a,
            boundaries=(day, next_day, after_next_day), minimum_sample=1,
        )

        # The already-closed period 1 is never retroactively filled by a later correction.
        p1_unknown = next(
            r for r in period1_after
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] is None
        )
        assert p1_unknown["numerator"]["value"] is None
        assert p1_unknown["coverage"]["missing_costs"] == {"query": 1}

        # Period 2 carries exactly the one correction; it is not double-counted alongside
        # period 1's immutable incomplete row, and it adds no new order.
        p2_twd = next(
            r for r in period2_after
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert p2_twd["denominator"] == {"value": 0, "unit": "orders"}
        assert p2_twd["numerator"]["known_cost"] == 9
        assert p2_twd["coverage"]["non_order_cost_source_ids"] == [final["id"]]
        assert p2_twd["coverage"]["non_order_cost_corrections"] == [
            {"id": final["id"], "supersedes_cost_id": incomplete["id"]}
        ]
        assert p2_twd["coverage"]["unpriced_non_order_cost_source_ids"] == []
        assert p2_twd["coverage"]["missing_costs"] == {}

        # The closed period 1's TWD technical-cost axis is unchanged by the
        # period-2 correction: known_cost stays None, never the correction's 9
        # nor the WORK_COMPLETED business fee's 25.
        p1_twd = next(
            r for r in period1_after
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert p1_twd["numerator"] == prof_twd_before["numerator"]
        assert p1_twd["coverage"]["missing_costs"] == prof_twd_before["coverage"]["missing_costs"]
        assert p1_twd["coverage"]["non_order_cost_source_ids"] == []

        # The other three axes must agree identically between the pre- and
        # post-finalize snapshots of the already-closed period 1 -- the later
        # correction must not retroactively recompute period 1's order
        # revenue, automated-work count or case-resolution count.
        rev_twd_after_p1 = next(
            r for r in period1_after
            if r["metric_key"] == "refund_adjusted_revenue" and r["numerator"]["currency"] == "TWD"
        )
        assert rev_twd_after_p1["numerator"] == rev_twd_before["numerator"]
        assert rev_twd_after_p1["denominator"] == rev_twd_before["denominator"]

        ops_after_p1 = next(r for r in period1_after if r["metric_key"] == "fully_automated_rate")
        assert ops_after_p1["numerator"] == ops_before["numerator"]
        assert ops_after_p1["denominator"] == ops_before["denominator"]

        cust_after_p1 = next(r for r in period1_after if r["metric_key"] == "resolution_rate")
        assert cust_after_p1["numerator"] == cust_before["numerator"]
        assert cust_after_p1["denominator"] == cust_before["denominator"]

        # Period 2 never re-derives period 1's order revenue, automated work
        # or case resolution counts: its Revenue/Operations/Customer axes stay
        # empty, and known_cost_contribution (checked above) is the only
        # axis carrying this period's one technical-cost correction.
        rev_twd_p2 = next(
            r for r in period2_after
            if r["metric_key"] == "refund_adjusted_revenue" and r["numerator"]["currency"] == "TWD"
        )
        assert rev_twd_p2["numerator"] == {
            "value": None, "revenue": None, "refund": None,
            "currency": "TWD", "currency_scale_ref": _TWD_SCALE, "unit": "minor",
        }
        assert rev_twd_p2["denominator"] == {"value": 0, "unit": "orders"}

        ops_p2 = next(r for r in period2_after if r["metric_key"] == "fully_automated_rate")
        assert ops_p2["numerator"] == {"value": None, "released_minutes": None}
        assert ops_p2["denominator"] == {"value": 0, "unit": "eligible_work"}

        cust_p2 = next(r for r in period2_after if r["metric_key"] == "resolution_rate")
        assert cust_p2["numerator"] == {"value": None}
        assert cust_p2["denominator"] == {"value": 0, "unit": "cases_with_known_resolution"}
        assert cust_p2["coverage"]["total_cases"] == 0

        # The technical-cost correction does not re-charge the WORK_COMPLETED business fee.
        with session_after.command(scope_a) as ctx:
            assert (
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="WORK_COMPLETED", source_id=work_a)
                == fee_a
            )
            fee_row_count = ctx.conn.execute(
                "SELECT count(*) FROM business_fee_charge WHERE tenant_id=%s", (store_a,)
            ).fetchone()[0]
        assert fee_row_count == 1
    finally:
        conn_after.close()
