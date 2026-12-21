"""PostgreSQL concurrency tests for notification delivery fee charging.

Task: ``FV1-IMPROVEMENT-COST-DEV-6`` (synthetic data only).
Runs against the real migrated schema (``0001``--``0015``),
``services/organization/install.sql``, ``app_role`` RLS policies, and
``StoreSession`` (for post-commit reconnect verification snapshots).

Concurrent write paths intentionally use independent ``repo_db.connect``
connections inside ``full_v1.store_transaction`` (with ``tenant_id`` and
``actor_id``) rather than ``StoreSession.command`` so they satisfy ``0014``
``fv1_store_guard`` / ``own_membership`` RLS while contending directly on the
billing advisory locks inside ``usage_position`` and ``record_business_fee``
instead of serializing earlier on ``StoreSession``'s tenant-wide
``authorization:`` lock.

Parent task ``FV1-IMPROVEMENT-COST`` retains live channel sources, real
pricing/provider settlement, and final external acceptance; verified PG
evidence from this suite maps back to notification delivery billing
concurrency consistency and replay verification.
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
    execution_repository,
    full_v1,
    outbox_inbox_repository,
    work_repository,
)
from db.repository.errors import IdempotencyConflict, RepositoryError
from services.billing.export import export_json, read_details
from services.billing.results import (
    charge_result,
    digest,
    record_notification_usage_cost,
)
from services.delivery.receipt_replay import (
    NOTIFICATION_OPERATION,
    OUTBOX_AGGREGATE,
    OUTBOX_SCHEMA,
    RECEIPT_SCHEMA,
    replay_notification,
)
from services.insights import (
    build_four_axis_overview,
    build_store_sources,
    build_store_sources_for_context,
)
from services.insights.improvement_metrics import calculate_periods
from services.organization.context import StoreSession

_TWD_SCALE = "iso4217-minor-unit-2"
_JPY_SCALE = "iso4217-JPY"
_CONTRACT_ID = "enterprise-plan"
_SOURCE_VERSION = "pg-notification-charge-concurrency-v1"
_ACCOUNT_A = "00000000-0000-4000-8000-0000000000a1"
_ACCOUNT_B = "00000000-0000-4000-8000-0000000000b2"
_SOURCE_A = {
    "connector_account_id": _ACCOUNT_A,
    "environment": "MOCK",
    "producer": "notify-channel",
}
_SOURCE_B = {
    "connector_account_id": _ACCOUNT_B,
    "environment": "MOCK",
    "producer": "notify-channel-b",
}
_NOTIFICATION_KIND = "NOTIFICATION_DELIVERED"


def _uid() -> str:
    return str(uuid4())


def _uuid_variant(value: str, style: str) -> str:
    if style == "upper":
        return value.upper()
    if style == "compact":
        return value.replace("-", "")
    if style == "braces":
        return f"{{{value.upper()}}}"
    raise ValueError(f"unsupported uuid style: {style}")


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
            (org, "Synthetic Notification Concurrency Org"),
        )
        for store_id, label in ((store_a, "store-a"), (store_b, "store-b")):
            admin.execute(
                "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                (store_id, f"notification-concurrency-{label}-{store_id}", org),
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


def _run_charge(
    other: psycopg.Connection,
    tenant_id: str,
    actor_id: str,
    source_id: str,
    *,
    contract_id: str = _CONTRACT_ID,
    kind: str = _NOTIFICATION_KIND,
) -> dict:
    with full_v1.store_transaction(other, tenant_id=tenant_id, actor_id=actor_id):
        other.execute("SET LOCAL statement_timeout = '10s'")
        return charge_result(other, contract_id=contract_id, kind=kind, source_id=source_id)


def _create_case(conn: psycopg.Connection, *, tenant_id: str, case_id: str) -> str:
    case_repository.create_case(
        conn,
        tenant_id=tenant_id,
        case_id=case_id,
        case_type="BOOKING",
        demand_revision=1,
        current_owner={"actor_kind": "AI_AGENT"},
        next_step={"topic": "notification-charge-concurrency"},
    )
    return case_id


def _create_work(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    case_id: str,
    status: str,
    occurred_at: str,
) -> str:
    work_id = _uid()
    work_repository.create_work(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        case_id=case_id,
        work_type="BOOKING",
        objective="synthetic notification concurrency work",
        completion_contract_version="v1",
        completion_conditions=[],
        principal={"actor_kind": "AI_AGENT"},
        status="RUNNING",
    )
    if status == "COMPLETED":
        proof_id = _uid()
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
    elif status == "FAILED":
        work_repository.update_work_status(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            expected_revision=1,
            new_status="FAILED",
            failure={"reason": "synthetic_delivery_failure", "irreversible_effects_resolved": True},
        )
    return work_id


def _create_contract(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    currency: str,
    scale: str,
    effective_at: str,
    contract_id: str = _CONTRACT_ID,
    notification_rate: int = 3,
    notification_included: int = 1,
) -> dict:
    terms = {
        "rates": {
            "WORK_COMPLETED": {"unit": "work", "minor_units": 25, "included": 0},
            _NOTIFICATION_KIND: {
                "unit": "notification",
                "minor_units": notification_rate,
                "included": notification_included,
            },
        }
    }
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


def _create_notification(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    work_id: str,
    source: dict,
    started_at: str,
    notification_id: str | None = None,
    transaction_id: str = "booking-1",
    voucher_ref: str = "voucher-1@v1",
    required: bool = True,
) -> tuple[str, str, str, str]:
    notification_id = notification_id or _uid()
    task_id = _uid()
    attempt_id = _uid()
    result = {
        "transaction_id": transaction_id,
        "voucher_ref": voucher_ref,
        "required": required,
        "route": {
            "subject_id": "cust-1",
            "channel_id": "chan-1",
            "purpose": "SERVICE",
            "kind": "NOTICE",
        },
    }
    snapshot = {"notification_id": notification_id, **result, **source}
    req_hash = digest(snapshot)
    execution_repository.create_execution_task(
        conn,
        tenant_id=tenant_id,
        task_id=task_id,
        work_id=work_id,
        kind="ACTION",
        operation=NOTIFICATION_OPERATION,
        business_key=f"{NOTIFICATION_OPERATION}:{notification_id}",
        request_hash=req_hash,
        request_snapshot=snapshot,
        postcondition_version="notification-v1",
        postcondition={},
    )
    outbox_inbox_repository.append_outbox_event(
        conn,
        tenant_id=tenant_id,
        event_id=_uid(),
        aggregate_type=OUTBOX_AGGREGATE,
        aggregate_id=notification_id,
        sequence=1,
        event_type="RESULT",
        schema_version=OUTBOX_SCHEMA,
        payload=result,
        occurred_at=started_at,
    )
    execution_repository.record_attempt(
        conn,
        tenant_id=tenant_id,
        attempt_id=attempt_id,
        task_id=task_id,
        attempt_no=1,
        attempt_kind="DISPATCH",
        fence_token=1,
        request_hash=req_hash,
        started_at=started_at,
    )
    outbox_inbox_repository.append_outbox_event(
        conn,
        tenant_id=tenant_id,
        event_id=_uid(),
        aggregate_type=OUTBOX_AGGREGATE,
        aggregate_id=notification_id,
        sequence=2,
        event_type="DISPATCH",
        schema_version=OUTBOX_SCHEMA,
        payload={"attempt_id": attempt_id, "task_id": task_id, **source},
        occurred_at=started_at,
    )
    return notification_id, task_id, attempt_id, req_hash


def _append_receipt(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    notification_id: str,
    attempt_id: str,
    kind: str,
    source: dict,
    source_event_id: str | None = None,
    event_id: str | None = None,
) -> dict:
    payload = {
        "schema": RECEIPT_SCHEMA,
        "notification_id": notification_id,
        "attempt_id": attempt_id,
        "receipt_kind": kind,
    }
    return outbox_inbox_repository.record_inbound_event(
        conn,
        tenant_id=tenant_id,
        event_id=event_id or _uid(),
        connector_account_id=source["connector_account_id"],
        environment=source["environment"],
        producer=source["producer"],
        source_event_id=source_event_id or _uid(),
        raw_hash=digest(payload),
        raw_payload=payload,
    ).row


def _db_time_window(conn: psycopg.Connection) -> tuple:
    tx_now = conn.execute("SELECT now()").fetchone()[0]
    day = tx_now.astimezone(timezone.utc).date()
    prev_day = day - timedelta(days=1)
    base_at = datetime.combine(day, time.min, timezone.utc)
    effective_at = datetime.combine(prev_day, time.min, timezone.utc).isoformat()
    return prev_day, day, base_at, effective_at


def _snapshot_window(session: StoreSession, scope, *, prev_day, start_day) -> tuple[tuple, datetime]:
    with session.command(scope) as ctx:
        now_after = ctx.conn.execute("SELECT now()").fetchone()[0]
    end_day = max(start_day, now_after.astimezone(timezone.utc).date()) + timedelta(days=1)
    as_of = datetime.combine(end_day, time.min, timezone.utc)
    return (prev_day, start_day, end_day), as_of


def _raw_counts(session: StoreSession, scope) -> dict[str, int]:
    # Intentionally omit WHERE tenant_id=... so app_role RLS enforces visibility.
    tables = (
        "business_fee_charge",
        "operational_cost_record",
        "execution_task",
        "execution_attempt",
        "outbox_event",
        "inbox_event",
    )
    with session.command(scope) as ctx:
        return {
            table: ctx.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in tables
        }


def _raw_billing_rows(session: StoreSession, scope) -> dict[str, list[tuple]]:
    with session.command(scope) as ctx:
        fees = ctx.conn.execute(
            """SELECT tenant_id::text, id::text, contract_version_id::text, business_key,
                      request_hash, usage_kind, usage_quantity, unit, amount_minor_units,
                      currency, currency_scale_ref, occurred_at, evidence
               FROM business_fee_charge
               ORDER BY business_key, id"""
        ).fetchall()
        costs = ctx.conn.execute(
            """SELECT tenant_id::text, id::text, case_id::text, order_id::text, business_key,
                      cost_kind, outcome, cost_status, manual_remediation, quantity, unit,
                      amount_minor_units, currency, currency_scale_ref, provider_usage_ref,
                      supersedes_cost_id::text, occurred_at, evidence
               FROM operational_cost_record
               ORDER BY business_key, id"""
        ).fetchall()
        receipts = ctx.conn.execute(
            """SELECT tenant_id::text, id::text, connector_account_id::text, environment,
                      producer, source_event_id, processing_status, received_at, raw_payload
               FROM inbox_event
               ORDER BY received_at, id"""
        ).fetchall()
    return {"fees": fees, "costs": costs, "receipts": receipts}


def _capture_snapshot(
    session: StoreSession,
    scope,
    *,
    store_id: str,
    case_id: str,
    boundaries: tuple,
    as_of: datetime,
) -> dict:
    details = read_details(session, scope, before=as_of)
    exported = export_json(session, scope, before=as_of)
    assert json.loads(exported) == details

    as_of_iso = as_of.isoformat()
    with session.command(scope) as ctx:
        sources = build_store_sources(
            ctx.conn,
            tenant_id=store_id,
            store_id=store_id,
            timezone="UTC",
            as_of=as_of_iso,
            version=_SOURCE_VERSION,
        )
        assert (
            build_store_sources_for_context(
                ctx,
                timezone="UTC",
                as_of=as_of_iso,
                version=_SOURCE_VERSION,
            )
            == sources
        )
        cost_summaries = [
            billing_repository.cost_summary_by_outcome(
                ctx.conn,
                tenant_id=store_id,
                period_start=datetime.combine(start, time.min, timezone.utc).isoformat(),
                period_end=datetime.combine(end, time.min, timezone.utc).isoformat(),
            )
            for start, end in zip(boundaries, boundaries[1:])
        ]
    periods = calculate_periods(
        sources,
        tenant_id=store_id,
        store_id=store_id,
        case_id=case_id,
        boundaries=boundaries,
        minimum_sample=1,
    )
    overviews = [build_four_axis_overview(period) for period in periods]
    return {
        "raw": _raw_billing_rows(session, scope),
        "details": details,
        "sources": sources,
        "cost_summaries": cost_summaries,
        "periods": periods,
        "overviews": overviews,
    }


def _fee_key(notification_id: str) -> str:
    return f"result:{_NOTIFICATION_KIND}:{notification_id}"


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("uuid_style", ["upper", "compact", "braces"])
def test_concurrent_same_notification_replay_with_equivalent_uuids(
    billing_stores, rollback: bool, uuid_style: str
):
    store_a = billing_stores["store_a"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]

    with repo_db.connect(app_url) as setup_conn, full_v1.store_transaction(
        setup_conn, tenant_id=store_a, actor_id=actor
    ):
        prev_day, day, base_at, effective_at = _db_time_window(setup_conn)
        contract = _create_contract(
            setup_conn,
            tenant_id=store_a,
            currency="TWD",
            scale=_TWD_SCALE,
            effective_at=effective_at,
            notification_rate=3,
            notification_included=1,
        )
        case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
        work_a = _create_work(
            setup_conn,
            tenant_id=store_a,
            case_id=case_a,
            status="COMPLETED",
            occurred_at=base_at.isoformat(),
        )
        note_1, _, attempt_1, _ = _create_notification(
            setup_conn, tenant_id=store_a, work_id=work_a, source=_SOURCE_A, started_at=base_at.isoformat()
        )
        receipt_1 = _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_1,
            attempt_id=attempt_1,
            kind="DELIVERED",
            source=_SOURCE_A,
        )
        cost_1 = record_notification_usage_cost(
            setup_conn,
            notification_id=note_1,
            attempt_id=attempt_1,
            usage_id=_uid(),
            source=_SOURCE_A,
            quantity=1,
            unit="message",
            observed_at=base_at + timedelta(seconds=5),
            manual_remediation=False,
            amount_minor_units=4,
            currency="TWD",
            currency_scale_ref=_TWD_SCALE,
            provider_usage_ref="prov:cc:replay:1",
        )

    alias_store = _uuid_variant(store_a, uuid_style)
    alias_note = _uuid_variant(note_1, uuid_style)
    with (
        repo_db.connect(app_url) as conn1,
        repo_db.connect(app_url) as conn2,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert conn1.info.backend_pid != conn2.info.backend_pid
        with _store_tx(conn1, tenant_id=store_a, actor_id=actor, rollback=rollback):
            first = charge_result(
                conn1, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=note_1
            )
            future = pool.submit(_run_charge, conn2, alias_store, actor, alias_note)
            blocked = _wait_for_advisory_lock(conn1, conn2.info.backend_pid, future)

        second = future.result(timeout=12)
        assert blocked, "第二條連線未在 advisory lock 上等待第一條交易"

    expected = second if rollback else first
    if rollback:
        assert second["id"] != first["id"]
    else:
        assert second == first
    assert expected["evidence"]["position"] == 1
    assert expected["evidence"]["receipt_id"] == receipt_1["id"]
    assert expected["evidence"]["source_id"] == note_1
    assert expected["amount_minor_units"] == 0

    conn_check, session_check = _open_session(billing_stores)
    try:
        scope_a = session_check.switch(store_a)
        boundaries, as_of = _snapshot_window(session_check, scope_a, prev_day=prev_day, start_day=day)
        before_counts = _raw_counts(session_check, scope_a)
        assert before_counts == {
            "business_fee_charge": 1,
            "operational_cost_record": 1,
            "execution_task": 1,
            "execution_attempt": 1,
            "outbox_event": 2,
            "inbox_event": 1,
        }
        before_snap = _capture_snapshot(
            session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
        )
        assert len(before_snap["raw"]["fees"]) == 1
        assert before_snap["raw"]["fees"][0][1] == expected["id"]
        assert before_snap["raw"]["fees"][0][12]["receipt_id"] == receipt_1["id"]
        assert before_snap["raw"]["fees"][0][12]["position"] == 1
        assert before_snap["raw"]["costs"][0][1] == cost_1["id"]
        assert before_snap["raw"]["receipts"][0][1] == receipt_1["id"]

        details = before_snap["details"]
        assert len(details["fees"]) == 1
        assert details["fees"][0]["id"] == expected["id"]
        assert details["fees"][0]["issues"] == []
        assert details["fees"][0]["position"] == "1"
        assert details["fees"][0]["amount_minor_units"] == "0"
        assert len(details["usage"]) == 1
        assert details["usage"][0]["quantity"] == "1"
        assert details["usage"][0]["amount_minor_units"] == "0"
        metrics = details["groups"][0]["metrics"]
        assert metrics["MESSAGE"]["amount_minor_units"] == "4"
        assert _NOTIFICATION_KIND not in metrics

        with session_check.command(scope_a) as ctx:
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(note_1),
                )
                == 1
            )
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(_uid()),
                )
                == 2
            )
            assert (
                billing_repository.record_business_fee(
                    ctx.conn,
                    tenant_id=alias_store,
                    fee_id=_uid(),
                    contract_version_id=_uuid_variant(expected["contract_version_id"], uuid_style),
                    business_key=expected["business_key"],
                    request_hash=expected["request_hash"],
                    usage_kind=expected["usage_kind"],
                    usage_quantity=expected["usage_quantity"],
                    unit=expected["unit"],
                    amount_minor_units=expected["amount_minor_units"],
                    currency=expected["currency"],
                    currency_scale_ref=expected["currency_scale_ref"],
                    occurred_at=expected["occurred_at"].isoformat(),
                    evidence=expected["evidence"],
                )
                == expected
            )
            assert (
                charge_result(
                    ctx.conn,
                    contract_id=_CONTRACT_ID,
                    kind=_NOTIFICATION_KIND,
                    source_id=_uuid_variant(note_1, "upper" if uuid_style != "upper" else "compact"),
                )
                == expected
            )
            assert (
                replay_notification(ctx.conn, tenant_id=store_a, notification_id=note_1).state.status
                == "DELIVERED"
            )

        with pytest.raises(IdempotencyConflict):
            with session_check.command(scope_a) as ctx:
                billing_repository.record_business_fee(
                    ctx.conn,
                    tenant_id=store_a,
                    fee_id=_uid(),
                    contract_version_id=expected["contract_version_id"],
                    business_key=expected["business_key"],
                    request_hash=expected["request_hash"],
                    usage_kind=expected["usage_kind"],
                    usage_quantity=expected["usage_quantity"],
                    unit=expected["unit"],
                    amount_minor_units=3,
                    currency=expected["currency"],
                    currency_scale_ref=expected["currency_scale_ref"],
                    occurred_at=expected["occurred_at"].isoformat(),
                    evidence=expected["evidence"],
                )

        assert _raw_counts(session_check, scope_a) == before_counts
        assert (
            _capture_snapshot(
                session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
            )
            == before_snap
        )
    finally:
        conn_check.close()


@pytest.mark.parametrize("first_index", [0, 1])
def test_concurrent_included_allowance_race_and_order_swap(billing_stores, first_index: int):
    store_a = billing_stores["store_a"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]

    with repo_db.connect(app_url) as setup_conn, full_v1.store_transaction(
        setup_conn, tenant_id=store_a, actor_id=actor
    ):
        prev_day, day, base_at, effective_at = _db_time_window(setup_conn)
        contract = _create_contract(
            setup_conn,
            tenant_id=store_a,
            currency="TWD",
            scale=_TWD_SCALE,
            effective_at=effective_at,
            notification_rate=3,
            notification_included=1,
        )
        case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
        work_a = _create_work(
            setup_conn,
            tenant_id=store_a,
            case_id=case_a,
            status="COMPLETED",
            occurred_at=base_at.isoformat(),
        )
        note_1, _, attempt_1, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-race-1",
            voucher_ref="voucher-race-1@v1",
        )
        note_2, _, attempt_2, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-race-2",
            voucher_ref="voucher-race-2@v1",
        )
        receipt_1 = _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_1,
            attempt_id=attempt_1,
            kind="DELIVERED",
            source=_SOURCE_A,
        )
        receipt_2 = _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_2,
            attempt_id=attempt_2,
            kind="DELIVERED",
            source=_SOURCE_A,
        )
        cost_1 = record_notification_usage_cost(
            setup_conn,
            notification_id=note_1,
            attempt_id=attempt_1,
            usage_id=_uid(),
            source=_SOURCE_A,
            quantity=1,
            unit="message",
            observed_at=base_at + timedelta(seconds=5),
            manual_remediation=False,
            amount_minor_units=4,
            currency="TWD",
            currency_scale_ref=_TWD_SCALE,
            provider_usage_ref="prov:cc:allowance:1",
        )
        cost_2 = record_notification_usage_cost(
            setup_conn,
            notification_id=note_2,
            attempt_id=attempt_2,
            usage_id=_uid(),
            source=_SOURCE_A,
            quantity=1,
            unit="message",
            observed_at=base_at + timedelta(seconds=6),
            manual_remediation=False,
            amount_minor_units=5,
            currency="TWD",
            currency_scale_ref=_TWD_SCALE,
            provider_usage_ref="prov:cc:allowance:2",
        )

    notes = (note_1, note_2)
    receipts = (receipt_1, receipt_2)
    leader = notes[first_index]
    follower = notes[1 - first_index]
    leader_receipt = receipts[first_index]
    follower_receipt = receipts[1 - first_index]

    with (
        repo_db.connect(app_url) as conn1,
        repo_db.connect(app_url) as conn2,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert conn1.info.backend_pid != conn2.info.backend_pid
        with full_v1.store_transaction(conn1, tenant_id=store_a, actor_id=actor):
            leader_fee = charge_result(
                conn1, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=leader
            )
            future = pool.submit(_run_charge, conn2, store_a, actor, follower)
            blocked = _wait_for_advisory_lock(conn1, conn2.info.backend_pid, future)

        follower_fee = future.result(timeout=12)
        assert blocked, "第二筆通知未在契約用量鎖上等待首筆交易"

    assert leader_fee["evidence"]["position"] == 1
    assert leader_fee["amount_minor_units"] == 0
    assert leader_fee["evidence"]["receipt_id"] == leader_receipt["id"]
    assert follower_fee["evidence"]["position"] == 2
    assert follower_fee["amount_minor_units"] == 3
    assert follower_fee["evidence"]["receipt_id"] == follower_receipt["id"]
    assert {leader_fee["evidence"]["position"], follower_fee["evidence"]["position"]} == {1, 2}
    assert {leader_fee["amount_minor_units"], follower_fee["amount_minor_units"]} == {0, 3}
    assert sum(1 for fee in (leader_fee, follower_fee) if fee["amount_minor_units"] > 0) == 1

    conn_check, session_check = _open_session(billing_stores)
    try:
        scope_a = session_check.switch(store_a)
        boundaries, as_of = _snapshot_window(session_check, scope_a, prev_day=prev_day, start_day=day)
        before_counts = _raw_counts(session_check, scope_a)
        assert before_counts == {
            "business_fee_charge": 2,
            "operational_cost_record": 2,
            "execution_task": 2,
            "execution_attempt": 2,
            "outbox_event": 4,
            "inbox_event": 2,
        }
        before_snap = _capture_snapshot(
            session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
        )
        assert {r[1] for r in before_snap["raw"]["fees"]} == {leader_fee["id"], follower_fee["id"]}
        assert {r[1] for r in before_snap["raw"]["costs"]} == {cost_1["id"], cost_2["id"]}
        assert {r[1] for r in before_snap["raw"]["receipts"]} == {receipt_1["id"], receipt_2["id"]}

        details = before_snap["details"]
        assert all(f["issues"] == [] for f in details["fees"])
        assert len(details["usage"]) == 1
        assert details["usage"][0]["quantity"] == "2"
        assert details["usage"][0]["amount_minor_units"] == "3"
        metrics = details["groups"][0]["metrics"]
        assert metrics["MESSAGE"]["amount_minor_units"] == "9"
        assert _NOTIFICATION_KIND not in metrics
        prof_twd = next(
            r for r in before_snap["periods"][1]
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert prof_twd["numerator"]["known_cost"] == 9
        assert set(prof_twd["coverage"]["non_order_cost_source_ids"]) == {cost_1["id"], cost_2["id"]}

        # Replay both in reverse order with equivalent UUID forms.
        with session_check.command(scope_a) as ctx:
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(leader),
                )
                == 1
            )
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(follower),
                )
                == 2
            )
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(_uid()),
                )
                == 3
            )
            assert (
                charge_result(
                    ctx.conn,
                    contract_id=_CONTRACT_ID,
                    kind=_NOTIFICATION_KIND,
                    source_id=_uuid_variant(follower, "upper"),
                )
                == follower_fee
            )
            assert (
                charge_result(
                    ctx.conn,
                    contract_id=_CONTRACT_ID,
                    kind=_NOTIFICATION_KIND,
                    source_id=_uuid_variant(leader, "compact"),
                )
                == leader_fee
            )

        assert _raw_counts(session_check, scope_a) == before_counts
        assert (
            _capture_snapshot(
                session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
            )
            == before_snap
        )
    finally:
        conn_check.close()


@pytest.mark.parametrize("first_index", [0, 1])
def test_concurrent_included_allowance_first_rollback_avoids_phantom_position(
    billing_stores, first_index: int
):
    store_a = billing_stores["store_a"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]

    with repo_db.connect(app_url) as setup_conn, full_v1.store_transaction(
        setup_conn, tenant_id=store_a, actor_id=actor
    ):
        prev_day, day, base_at, effective_at = _db_time_window(setup_conn)
        contract = _create_contract(
            setup_conn,
            tenant_id=store_a,
            currency="TWD",
            scale=_TWD_SCALE,
            effective_at=effective_at,
            notification_rate=3,
            notification_included=1,
        )
        case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
        work_a = _create_work(
            setup_conn,
            tenant_id=store_a,
            case_id=case_a,
            status="COMPLETED",
            occurred_at=base_at.isoformat(),
        )
        note_1, _, attempt_1, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-rb-1",
            voucher_ref="voucher-rb-1@v1",
        )
        note_2, _, attempt_2, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-rb-2",
            voucher_ref="voucher-rb-2@v1",
        )
        receipt_1 = _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_1,
            attempt_id=attempt_1,
            kind="DELIVERED",
            source=_SOURCE_A,
        )
        receipt_2 = _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_2,
            attempt_id=attempt_2,
            kind="DELIVERED",
            source=_SOURCE_A,
        )
        record_notification_usage_cost(
            setup_conn,
            notification_id=note_1,
            attempt_id=attempt_1,
            usage_id=_uid(),
            source=_SOURCE_A,
            quantity=1,
            unit="message",
            observed_at=base_at + timedelta(seconds=5),
            manual_remediation=False,
            amount_minor_units=4,
            currency="TWD",
            currency_scale_ref=_TWD_SCALE,
            provider_usage_ref="prov:cc:rb:1",
        )
        record_notification_usage_cost(
            setup_conn,
            notification_id=note_2,
            attempt_id=attempt_2,
            usage_id=_uid(),
            source=_SOURCE_A,
            quantity=1,
            unit="message",
            observed_at=base_at + timedelta(seconds=6),
            manual_remediation=False,
            amount_minor_units=5,
            currency="TWD",
            currency_scale_ref=_TWD_SCALE,
            provider_usage_ref="prov:cc:rb:2",
        )

    notes = (note_1, note_2)
    receipts = (receipt_1, receipt_2)
    leader = notes[first_index]
    follower = notes[1 - first_index]
    leader_receipt = receipts[first_index]
    follower_receipt = receipts[1 - first_index]

    with (
        repo_db.connect(app_url) as conn1,
        repo_db.connect(app_url) as conn2,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert conn1.info.backend_pid != conn2.info.backend_pid
        with _store_tx(conn1, tenant_id=store_a, actor_id=actor, rollback=True):
            rolled_back_leader = charge_result(
                conn1, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=leader
            )
            assert rolled_back_leader["evidence"]["position"] == 1
            future = pool.submit(_run_charge, conn2, store_a, actor, follower)
            blocked = _wait_for_advisory_lock(conn1, conn2.info.backend_pid, future)

        follower_fee = future.result(timeout=12)
        assert blocked, "等待者未在 advisory lock 上等待首筆回滾交易"

    assert follower_fee["evidence"]["position"] == 1
    assert follower_fee["amount_minor_units"] == 0
    assert follower_fee["evidence"]["receipt_id"] == follower_receipt["id"]

    conn_check, session_check = _open_session(billing_stores)
    try:
        scope_a = session_check.switch(store_a)
        boundaries, as_of = _snapshot_window(session_check, scope_a, prev_day=prev_day, start_day=day)
        mid_snap = _capture_snapshot(
            session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
        )
        assert [r[1] for r in mid_snap["raw"]["fees"]] == [follower_fee["id"]]
        assert rolled_back_leader["id"] not in {r[1] for r in mid_snap["raw"]["fees"]}
        assert mid_snap["details"]["fees"][0]["position"] == "1"
        assert mid_snap["details"]["fees"][0]["amount_minor_units"] == "0"
        assert mid_snap["details"]["usage"][0]["quantity"] == "1"
        assert mid_snap["details"]["usage"][0]["amount_minor_units"] == "0"

        with session_check.command(scope_a) as ctx:
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(follower),
                )
                == 1
            )
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(leader),
                )
                == 2
            )
            leader_retry = charge_result(
                ctx.conn, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=leader
            )

        assert leader_retry["id"] != rolled_back_leader["id"]
        assert leader_retry["evidence"]["position"] == 2
        assert leader_retry["amount_minor_units"] == 3
        assert leader_retry["evidence"]["receipt_id"] == leader_receipt["id"]

        before_counts = _raw_counts(session_check, scope_a)
        assert before_counts["business_fee_charge"] == 2
        final_snap = _capture_snapshot(
            session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
        )
        assert {r[1] for r in final_snap["raw"]["fees"]} == {follower_fee["id"], leader_retry["id"]}
        assert all(f["issues"] == [] for f in final_snap["details"]["fees"])
        assert final_snap["details"]["usage"][0]["quantity"] == "2"
        assert final_snap["details"]["usage"][0]["amount_minor_units"] == "3"

        with session_check.command(scope_a) as ctx:
            assert (
                charge_result(
                    ctx.conn,
                    contract_id=_CONTRACT_ID,
                    kind=_NOTIFICATION_KIND,
                    source_id=_uuid_variant(follower, "braces"),
                )
                == follower_fee
            )
            assert (
                charge_result(
                    ctx.conn,
                    contract_id=_CONTRACT_ID,
                    kind=_NOTIFICATION_KIND,
                    source_id=_uuid_variant(leader, "upper"),
                )
                == leader_retry
            )

        assert _raw_counts(session_check, scope_a) == before_counts
        assert (
            _capture_snapshot(
                session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
            )
            == final_snap
        )
    finally:
        conn_check.close()


@pytest.mark.parametrize("store_a_rollback", [False, True])
def test_cross_tenant_same_notification_id_is_isolated_under_concurrency_and_rollback(
    billing_stores, store_a_rollback: bool
):
    store_a = billing_stores["store_a"]
    store_b = billing_stores["store_b"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]
    shared_note_id = _uid()
    shared_source_event_id = f"shared-evt-{shared_note_id}"

    with repo_db.connect(app_url) as setup_conn:
        with full_v1.store_transaction(setup_conn, tenant_id=store_a, actor_id=actor):
            prev_day_a, day_a, base_a, effective_a = _db_time_window(setup_conn)
            contract_a = _create_contract(
                setup_conn,
                tenant_id=store_a,
                currency="TWD",
                scale=_TWD_SCALE,
                effective_at=effective_a,
                notification_rate=3,
                notification_included=1,
            )
            case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
            work_a = _create_work(
                setup_conn,
                tenant_id=store_a,
                case_id=case_a,
                status="COMPLETED",
                occurred_at=base_a.isoformat(),
            )
            _, _, attempt_a, _ = _create_notification(
                setup_conn,
                tenant_id=store_a,
                work_id=work_a,
                source=_SOURCE_A,
                started_at=base_a.isoformat(),
                notification_id=shared_note_id,
            )
            receipt_a = _append_receipt(
                setup_conn,
                tenant_id=store_a,
                notification_id=shared_note_id,
                attempt_id=attempt_a,
                kind="DELIVERED",
                source=_SOURCE_A,
                source_event_id=shared_source_event_id,
            )
            cost_a = record_notification_usage_cost(
                setup_conn,
                notification_id=shared_note_id,
                attempt_id=attempt_a,
                usage_id=_uid(),
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=base_a + timedelta(seconds=5),
                manual_remediation=False,
                amount_minor_units=4,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:cc:xt:a",
            )
            only_a_note, _, only_a_attempt, _ = _create_notification(
                setup_conn,
                tenant_id=store_a,
                work_id=work_a,
                source=_SOURCE_A,
                started_at=base_a.isoformat(),
                transaction_id="booking-only-a",
                voucher_ref="voucher-only-a@v1",
            )
            _append_receipt(
                setup_conn,
                tenant_id=store_a,
                notification_id=only_a_note,
                attempt_id=only_a_attempt,
                kind="DELIVERED",
                source=_SOURCE_A,
            )

        with full_v1.store_transaction(setup_conn, tenant_id=store_b, actor_id=actor):
            prev_day_b, day_b, base_b, effective_b = _db_time_window(setup_conn)
            contract_b = _create_contract(
                setup_conn,
                tenant_id=store_b,
                currency="JPY",
                scale=_JPY_SCALE,
                effective_at=effective_b,
                notification_rate=10,
                notification_included=1,
            )
            case_b = _create_case(setup_conn, tenant_id=store_b, case_id=_uid())
            work_b = _create_work(
                setup_conn,
                tenant_id=store_b,
                case_id=case_b,
                status="COMPLETED",
                occurred_at=base_b.isoformat(),
            )
            _, _, attempt_b, _ = _create_notification(
                setup_conn,
                tenant_id=store_b,
                work_id=work_b,
                source=_SOURCE_B,
                started_at=base_b.isoformat(),
                notification_id=shared_note_id,
            )
            receipt_b = _append_receipt(
                setup_conn,
                tenant_id=store_b,
                notification_id=shared_note_id,
                attempt_id=attempt_b,
                kind="DELIVERED",
                source=_SOURCE_B,
                source_event_id=shared_source_event_id,
            )
            cost_b = record_notification_usage_cost(
                setup_conn,
                notification_id=shared_note_id,
                attempt_id=attempt_b,
                usage_id=_uid(),
                source=_SOURCE_B,
                quantity=1,
                unit="message",
                observed_at=base_b + timedelta(seconds=5),
                manual_remediation=False,
                amount_minor_units=20,
                currency="JPY",
                currency_scale_ref=_JPY_SCALE,
                provider_usage_ref="prov:cc:xt:b",
            )

    with (
        repo_db.connect(app_url) as conn_a1,
        repo_db.connect(app_url) as conn_a2,
        repo_db.connect(app_url) as conn_b,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        assert len({conn_a1.info.backend_pid, conn_a2.info.backend_pid, conn_b.info.backend_pid}) == 3
        with _store_tx(conn_a1, tenant_id=store_a, actor_id=actor, rollback=store_a_rollback):
            fee_a1 = charge_result(
                conn_a1, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=shared_note_id
            )
            future_a2 = pool.submit(
                _run_charge,
                conn_a2,
                _uuid_variant(store_a, "upper"),
                actor,
                _uuid_variant(shared_note_id, "upper"),
            )
            blocked_a2 = _wait_for_advisory_lock(conn_a1, conn_a2.info.backend_pid, future_a2)
            future_b = pool.submit(
                _run_charge,
                conn_b,
                _uuid_variant(store_b, "compact"),
                actor,
                _uuid_variant(shared_note_id, "compact"),
            )
            # Store B must complete and commit while Store A holds its advisory locks uncommitted.
            fee_b = future_b.result(timeout=10)

        fee_a2 = future_a2.result(timeout=12)
        assert blocked_a2, "同租戶第二條連線未在 advisory lock 上等待第一條交易"

    expected_a = fee_a2 if store_a_rollback else fee_a1
    if store_a_rollback:
        assert fee_a2["id"] != fee_a1["id"]
    else:
        assert fee_a2 == fee_a1

    assert expected_a["tenant_id"] == store_a
    assert expected_a["currency"] == "TWD"
    assert expected_a["evidence"]["position"] == 1
    assert expected_a["evidence"]["receipt_id"] == receipt_a["id"]
    assert expected_a["amount_minor_units"] == 0

    assert fee_b["tenant_id"] == store_b
    assert fee_b["currency"] == "JPY"
    assert fee_b["evidence"]["position"] == 1
    assert fee_b["evidence"]["receipt_id"] == receipt_b["id"]
    assert fee_b["amount_minor_units"] == 0
    assert fee_b["id"] != expected_a["id"]

    conn_check, session_check = _open_session(billing_stores)
    try:
        scope_b = session_check.switch(store_b)
        with pytest.raises(ValueError, match="missing original result"):
            with session_check.command(scope_b) as ctx:
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=only_a_note)

        boundaries_b, as_of_b = _snapshot_window(session_check, scope_b, prev_day=prev_day_b, start_day=day_b)
        with session_check.command(scope_b) as ctx:
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_b,
                    version_id=contract_b["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(shared_note_id),
                )
                == 1
            )
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_b,
                    version_id=contract_b["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(_uid()),
                )
                == 2
            )
            assert (
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=shared_note_id)
                == fee_b
            )
        snap_b = _capture_snapshot(
            session_check, scope_b, store_id=store_b, case_id=case_b, boundaries=boundaries_b, as_of=as_of_b
        )
        assert [r[1] for r in snap_b["raw"]["fees"]] == [fee_b["id"]]
        assert [r[1] for r in snap_b["raw"]["costs"]] == [cost_b["id"]]
        assert [r[1] for r in snap_b["raw"]["receipts"]] == [receipt_b["id"]]
        serialized_b = json.dumps(snap_b["details"]) + repr(snap_b["periods"])
        for a_id in (expected_a["id"], cost_a["id"], receipt_a["id"], only_a_note):
            assert a_id not in serialized_b
        assert "TWD" not in serialized_b

        scope_a = session_check.switch(store_a)
        boundaries_a, as_of_a = _snapshot_window(session_check, scope_a, prev_day=prev_day_a, start_day=day_a)
        with session_check.command(scope_a) as ctx:
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract_a["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(shared_note_id),
                )
                == 1
            )
            assert (
                billing_repository.usage_position(
                    ctx.conn,
                    tenant_id=store_a,
                    version_id=contract_a["id"],
                    kind=_NOTIFICATION_KIND,
                    key=_fee_key(only_a_note),
                )
                == 2
            )
            assert (
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=shared_note_id)
                == expected_a
            )
        snap_a = _capture_snapshot(
            session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries_a, as_of=as_of_a
        )
        assert [r[1] for r in snap_a["raw"]["fees"]] == [expected_a["id"]]
        assert [r[1] for r in snap_a["raw"]["costs"]] == [cost_a["id"]]
        serialized_a = json.dumps(snap_a["details"]) + repr(snap_a["periods"])
        for b_id in (fee_b["id"], cost_b["id"], receipt_b["id"]):
            assert b_id not in serialized_a
        assert "JPY" not in serialized_a
    finally:
        conn_check.close()


def test_missing_or_unverified_delivery_evidence_never_charges_or_consumes_allowance(billing_stores):
    store_a = billing_stores["store_a"]
    actor = billing_stores["actor"]
    app_url = billing_stores["app_database_url"]

    with repo_db.connect(app_url) as setup_conn, full_v1.store_transaction(
        setup_conn, tenant_id=store_a, actor_id=actor
    ):
        prev_day, day, base_at, effective_at = _db_time_window(setup_conn)
        contract = _create_contract(
            setup_conn,
            tenant_id=store_a,
            currency="TWD",
            scale=_TWD_SCALE,
            effective_at=effective_at,
            notification_rate=3,
            notification_included=1,
        )
        case_a = _create_case(setup_conn, tenant_id=store_a, case_id=_uid())
        work_a = _create_work(
            setup_conn,
            tenant_id=store_a,
            case_id=case_a,
            status="COMPLETED",
            occurred_at=base_at.isoformat(),
        )

        # 1. No receipt
        note_no_receipt, _, _, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-ev-none",
            voucher_ref="voucher-ev-none@v1",
        )
        # 2. ACCEPTED only
        note_accepted, _, attempt_accepted, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-ev-acc",
            voucher_ref="voucher-ev-acc@v1",
        )
        _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_accepted,
            attempt_id=attempt_accepted,
            kind="ACCEPTED",
            source=_SOURCE_A,
        )
        # 3. FAILED
        note_failed, _, attempt_failed, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-ev-fail",
            voucher_ref="voucher-ev-fail@v1",
        )
        _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_failed,
            attempt_id=attempt_failed,
            kind="FAILED",
            source=_SOURCE_A,
        )
        # 4. Unlinked DELIVERED (unknown attempt_id)
        note_unlinked, _, _, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-ev-unlinked",
            voucher_ref="voucher-ev-unlinked@v1",
        )
        _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_unlinked,
            attempt_id=_uid(),
            kind="DELIVERED",
            source=_SOURCE_A,
        )
        # 5. QUARANTINED receipt via conflicting payload on same source_event_id
        note_quarantined, _, attempt_quarantined, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-ev-quarantined",
            voucher_ref="voucher-ev-quarantined@v1",
        )
        conflict_src_evt = f"quarantine-evt-{note_quarantined}"
        orig_receipt = _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_quarantined,
            attempt_id=attempt_quarantined,
            kind="DELIVERED",
            source=_SOURCE_A,
            source_event_id=conflict_src_evt,
        )
        conflicting_payload = {
            "schema": RECEIPT_SCHEMA,
            "notification_id": note_quarantined,
            "attempt_id": attempt_quarantined,
            "receipt_kind": "FAILED",
        }
        conflict = outbox_inbox_repository.record_inbound_event(
            setup_conn,
            tenant_id=store_a,
            event_id=_uid(),
            connector_account_id=_SOURCE_A["connector_account_id"],
            environment=_SOURCE_A["environment"],
            producer=_SOURCE_A["producer"],
            source_event_id=conflict_src_evt,
            raw_hash=digest(conflicting_payload),
            raw_payload=conflicting_payload,
        )
        assert conflict.outcome == outbox_inbox_repository.InboxOutcome.CONFLICT
        status = setup_conn.execute(
            "SELECT processing_status FROM inbox_event WHERE id=%s",
            (orig_receipt["id"],),
        ).fetchone()[0]
        assert status == "QUARANTINED"

        # 6. Valid DELIVERED notification with MESSAGE cost
        note_valid, _, attempt_valid, _ = _create_notification(
            setup_conn,
            tenant_id=store_a,
            work_id=work_a,
            source=_SOURCE_A,
            started_at=base_at.isoformat(),
            transaction_id="booking-ev-valid",
            voucher_ref="voucher-ev-valid@v1",
        )
        receipt_valid = _append_receipt(
            setup_conn,
            tenant_id=store_a,
            notification_id=note_valid,
            attempt_id=attempt_valid,
            kind="DELIVERED",
            source=_SOURCE_A,
        )
        cost_valid = record_notification_usage_cost(
            setup_conn,
            notification_id=note_valid,
            attempt_id=attempt_valid,
            usage_id=_uid(),
            source=_SOURCE_A,
            quantity=1,
            unit="message",
            observed_at=base_at + timedelta(seconds=5),
            manual_remediation=False,
            amount_minor_units=4,
            currency="TWD",
            currency_scale_ref=_TWD_SCALE,
            provider_usage_ref="prov:cc:ev:valid",
        )

    for bad_note in (note_no_receipt, note_accepted, note_failed, note_unlinked, note_quarantined):
        with pytest.raises(RepositoryError, match=r"尚未確認送達|待查核"):
            with repo_db.connect(app_url) as bad_conn, full_v1.store_transaction(
                bad_conn, tenant_id=store_a, actor_id=actor
            ):
                charge_result(bad_conn, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=bad_note)

    with repo_db.connect(app_url) as check_conn, full_v1.store_transaction(
        check_conn, tenant_id=store_a, actor_id=actor
    ):
        assert check_conn.execute("SELECT count(*) FROM business_fee_charge").fetchone()[0] == 0
        assert (
            billing_repository.usage_position(
                check_conn,
                tenant_id=store_a,
                version_id=contract["id"],
                kind=_NOTIFICATION_KIND,
                key=_fee_key(note_valid),
            )
            == 1
        )

    # Valid notification still claims included position 1 under concurrent replay.
    with (
        repo_db.connect(app_url) as conn1,
        repo_db.connect(app_url) as conn2,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert conn1.info.backend_pid != conn2.info.backend_pid
        with full_v1.store_transaction(conn1, tenant_id=store_a, actor_id=actor):
            fee_1 = charge_result(
                conn1, contract_id=_CONTRACT_ID, kind=_NOTIFICATION_KIND, source_id=note_valid
            )
            future = pool.submit(
                _run_charge, conn2, store_a.upper(), actor, _uuid_variant(note_valid, "braces")
            )
            blocked = _wait_for_advisory_lock(conn1, conn2.info.backend_pid, future)

        fee_2 = future.result(timeout=12)
        assert blocked, "第二條連線未在 advisory lock 上等待第一條交易"

    assert fee_2 == fee_1
    assert fee_1["evidence"]["position"] == 1
    assert fee_1["evidence"]["receipt_id"] == receipt_valid["id"]
    assert fee_1["amount_minor_units"] == 0

    conn_check, session_check = _open_session(billing_stores)
    try:
        scope_a = session_check.switch(store_a)
        boundaries, as_of = _snapshot_window(session_check, scope_a, prev_day=prev_day, start_day=day)
        before_counts = _raw_counts(session_check, scope_a)
        assert before_counts == {
            "business_fee_charge": 1,
            "operational_cost_record": 1,
            "execution_task": 6,
            "execution_attempt": 6,
            "outbox_event": 12,
            "inbox_event": 5,
        }
        before_snap = _capture_snapshot(
            session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
        )
        assert [r[1] for r in before_snap["raw"]["fees"]] == [fee_1["id"]]
        assert [r[1] for r in before_snap["raw"]["costs"]] == [cost_valid["id"]]
        assert before_snap["details"]["fees"][0]["issues"] == []
        assert before_snap["details"]["fees"][0]["position"] == "1"
        assert before_snap["details"]["fees"][0]["amount_minor_units"] == "0"
        assert before_snap["details"]["groups"][0]["metrics"]["MESSAGE"]["amount_minor_units"] == "4"

        with session_check.command(scope_a) as ctx:
            assert (
                charge_result(
                    ctx.conn,
                    contract_id=_CONTRACT_ID,
                    kind=_NOTIFICATION_KIND,
                    source_id=_uuid_variant(note_valid, "compact"),
                )
                == fee_1
            )
            assert (
                replay_notification(ctx.conn, tenant_id=store_a, notification_id=note_valid).state.status
                == "DELIVERED"
            )

        assert _raw_counts(session_check, scope_a) == before_counts
        assert (
            _capture_snapshot(
                session_check, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries, as_of=as_of
            )
            == before_snap
        )
    finally:
        conn_check.close()
