"""PostgreSQL replay tests for FV1-IMPROVEMENT-COST-DEV-4.

Verifies notification dispatch usage attribution, same-tenant attempt-swap
rejection, resend cost traceability, INCOMPLETE -> ACTUAL finalization, and
strict separation from ``NOTIFICATION_DELIVERED`` business fees against the
real migrated schema, ``app_role`` RLS policies, and ``StoreSession``.

All data is synthetic.  Parent task ``FV1-IMPROVEMENT-COST`` retains live
channel wiring, real provider settlement, and final external acceptance.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from db.repository import (
    billing_repository,
    case_repository,
    db as repo_db,
    execution_repository,
    outbox_inbox_repository,
    work_repository,
)
from db.repository.errors import IdempotencyConflict, RepositoryError
from services.billing.export import export_json, read_details
from services.billing.results import (
    charge_result,
    digest,
    record_notification_usage_cost,
    record_usage_cost,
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
_SOURCE_VERSION = "pg-notification-usage-v1"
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
def billing_stores(conn, admin_database_url: str, app_database_url: str, organization_schema) -> dict[str, str]:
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
            (org, "Synthetic Notification Usage Org"),
        )
        for store_id, label in ((store_a, "store-a"), (store_b, "store-b")):
            admin.execute(
                "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                (store_id, f"notification-usage-{label}-{store_id}", org),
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


def _create_case(conn: psycopg.Connection, *, tenant_id: str, case_id: str) -> str:
    case_repository.create_case(
        conn,
        tenant_id=tenant_id,
        case_id=case_id,
        case_type="BOOKING",
        demand_revision=1,
        current_owner={"actor_kind": "AI_AGENT"},
        next_step={"topic": "notification"},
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
        objective="synthetic notification work",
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
            "NOTIFICATION_DELIVERED": {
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


def _create_notification(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    work_id: str,
    source: dict,
    started_at: str,
    transaction_id: str = "booking-1",
    voucher_ref: str = "voucher-1@v1",
    required: bool = True,
    dispatch: bool = True,
) -> tuple[str, str, str | None, str]:
    notification_id = _uid()
    task_id = _uid()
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
    attempt_id = None
    if dispatch:
        attempt_id = _uid()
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


def _append_dispatch_attempt(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    notification_id: str,
    task_id: str,
    req_hash: str,
    attempt_no: int,
    source: dict,
    started_at: str,
    attempt_kind: str = "DISPATCH",
    write_outbox: bool = True,
) -> str:
    attempt_id = _uid()
    execution_repository.record_attempt(
        conn,
        tenant_id=tenant_id,
        attempt_id=attempt_id,
        task_id=task_id,
        attempt_no=attempt_no,
        attempt_kind=attempt_kind,
        fence_token=attempt_no,
        request_hash=req_hash,
        started_at=started_at,
    )
    if write_outbox:
        seq = conn.execute(
            """SELECT COALESCE(MAX(sequence), 0) + 1 FROM outbox_event
               WHERE tenant_id=%s AND aggregate_type=%s AND aggregate_id=%s""",
            (tenant_id, OUTBOX_AGGREGATE, notification_id),
        ).fetchone()[0]
        outbox_inbox_repository.append_outbox_event(
            conn,
            tenant_id=tenant_id,
            event_id=_uid(),
            aggregate_type=OUTBOX_AGGREGATE,
            aggregate_id=notification_id,
            sequence=seq,
            event_type="DISPATCH",
            schema_version=OUTBOX_SCHEMA,
            payload={"attempt_id": attempt_id, "task_id": task_id, **source},
            occurred_at=started_at,
        )
    return attempt_id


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
                      usage_kind, usage_quantity, unit, amount_minor_units, currency,
                      currency_scale_ref, occurred_at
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
    return {"fees": fees, "costs": costs}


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


def test_notification_attempt_swap_and_attribution_mismatches_are_rejected_without_writing(billing_stores):
    store_a = billing_stores["store_a"]
    store_b = billing_stores["store_b"]

    conn_a, session_a = _open_session(billing_stores)
    try:
        scope_a = session_a.switch(store_a)
        with session_a.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            day = tx_now.astimezone(timezone.utc).date()
            base_at = datetime.combine(day, time.min, timezone.utc)
            effective_at = datetime.combine(day - timedelta(days=1), time.min, timezone.utc).isoformat()
            _create_contract(ctx.conn, tenant_id=store_a, currency="TWD", scale=_TWD_SCALE, effective_at=effective_at)

            case_a = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid())
            work_1 = _create_work(ctx.conn, tenant_id=store_a, case_id=case_a, status="COMPLETED", occurred_at=base_at.isoformat())
            work_2 = _create_work(ctx.conn, tenant_id=store_a, case_id=case_a, status="COMPLETED", occurred_at=base_at.isoformat())
            work_running = _create_work(ctx.conn, tenant_id=store_a, case_id=case_a, status="RUNNING", occurred_at=base_at.isoformat())

            note_a, task_a, attempt_a, hash_a = _create_notification(
                ctx.conn, tenant_id=store_a, work_id=work_1, source=_SOURCE_A, started_at=base_at.isoformat()
            )
            note_b, _, attempt_b, _ = _create_notification(
                ctx.conn, tenant_id=store_a, work_id=work_2, source=_SOURCE_A, started_at=base_at.isoformat()
            )
            reconcile_a = _append_dispatch_attempt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_a,
                task_id=task_a,
                req_hash=hash_a,
                attempt_no=2,
                source=_SOURCE_A,
                started_at=(base_at + timedelta(seconds=5)).isoformat(),
                attempt_kind="RECONCILE",
                write_outbox=False,
            )
            note_running, _, attempt_running, _ = _create_notification(
                ctx.conn, tenant_id=store_a, work_id=work_running, source=_SOURCE_A, started_at=base_at.isoformat()
            )
            # Tampered outbox: note_tampered DISPATCH references note_a's attempt_a.
            note_tampered = _uid()
            outbox_inbox_repository.append_outbox_event(
                ctx.conn,
                tenant_id=store_a,
                event_id=_uid(),
                aggregate_type=OUTBOX_AGGREGATE,
                aggregate_id=note_tampered,
                sequence=1,
                event_type="RESULT",
                schema_version=OUTBOX_SCHEMA,
                payload={
                    "transaction_id": "booking-tampered",
                    "voucher_ref": "voucher-tampered@v1",
                    "required": True,
                    "route": {"subject_id": "c", "channel_id": "ch", "purpose": "SERVICE", "kind": "NOTICE"},
                },
                occurred_at=base_at.isoformat(),
            )
            outbox_inbox_repository.append_outbox_event(
                ctx.conn,
                tenant_id=store_a,
                event_id=_uid(),
                aggregate_type=OUTBOX_AGGREGATE,
                aggregate_id=note_tampered,
                sequence=2,
                event_type="DISPATCH",
                schema_version=OUTBOX_SCHEMA,
                payload={"attempt_id": attempt_a, "task_id": task_a, **_SOURCE_A},
                occurred_at=base_at.isoformat(),
            )

        observed = base_at + timedelta(seconds=10)
        before_counts = _raw_counts(session_a, scope_a)
        assert before_counts["operational_cost_record"] == 0
        assert before_counts["business_fee_charge"] == 0

        def attempt_call(note, attempt, *, source=None, work_id=None, at=None):
            with session_a.command(scope_a) as ctx:
                return record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note,
                    attempt_id=attempt,
                    usage_id=_uid(),
                    source=_SOURCE_A if source is None else source,
                    quantity=1,
                    unit="message",
                    observed_at=observed if at is None else at,
                    manual_remediation=False,
                    work_id=work_id,
                    amount_minor_units=4,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref=f"prov:{_uid()}",
                )

        # Same-tenant attempt swap.
        with pytest.raises(RepositoryError, match="派送嘗試不屬於此通知"):
            attempt_call(note_a, attempt_b)
        with pytest.raises(RepositoryError, match="派送嘗試不屬於此通知"):
            attempt_call(note_b, attempt_a)
        # Tampered outbox referencing another notification's attempt.
        with pytest.raises(ValueError, match="another or unknown notification"):
            attempt_call(note_tampered, attempt_a)
        # Wrong work_id.
        with pytest.raises(RepositoryError, match="所屬工作不符"):
            attempt_call(note_a, attempt_a, work_id=work_2)
        # Wrong source / spoofed tenant.
        for bad_source in (
            {**_SOURCE_A, "connector_account_id": _ACCOUNT_B},
            {**_SOURCE_A, "environment": "PRODUCTION"},
            {**_SOURCE_A, "producer": "wrong-producer"},
            {**_SOURCE_A, "tenant_id": store_b},
        ):
            with pytest.raises(RepositoryError):
                attempt_call(note_a, attempt_a, source=bad_source)
        # RECONCILE attempt is rejected.
        with pytest.raises(RepositoryError, match="派送嘗試不屬於此通知"):
            attempt_call(note_a, reconcile_a)
        # Direct unverified MESSAGE usage is rejected.
        with pytest.raises(ValueError, match="notification_id"):
            with session_a.command(scope_a) as ctx:
                record_usage_cost(
                    ctx.conn,
                    work_id=work_1,
                    usage_id=_uid(),
                    cost_kind="MESSAGE",
                    quantity=1,
                    unit="message",
                    observed_at=observed,
                    manual_remediation=False,
                )
        # observed_at preceding attempt.started_at is rejected.
        with pytest.raises(RepositoryError, match="早於通知派送開始時間"):
            attempt_call(note_a, attempt_a, at=base_at - timedelta(seconds=1))
        # Non-terminal work is rejected.
        with pytest.raises(RepositoryError, match="尚無工作終態"):
            attempt_call(note_running, attempt_running)

        # UNKNOWN / ACCEPTED / FAILED / unlinked receipt cannot charge delivery fee.
        with pytest.raises(RepositoryError, match="尚未確認送達"):
            with session_a.command(scope_a) as ctx:
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_a)
        with session_a.command(scope_a) as ctx:
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_a, attempt_id=attempt_a, kind="ACCEPTED", source=_SOURCE_A)
        with pytest.raises(RepositoryError, match="尚未確認送達"):
            with session_a.command(scope_a) as ctx:
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_a)
        with session_a.command(scope_a) as ctx:
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_a, attempt_id=attempt_a, kind="FAILED", source=_SOURCE_A)
        with pytest.raises(RepositoryError, match="尚未確認送達"):
            with session_a.command(scope_a) as ctx:
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_a)
        with session_a.command(scope_a) as ctx:
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_a, attempt_id=_uid(), kind="DELIVERED", source=_SOURCE_A)
        with pytest.raises(RepositoryError, match="尚未確認送達"):
            with session_a.command(scope_a) as ctx:
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_a)

        after_counts_a = _raw_counts(session_a, scope_a)
        assert after_counts_a["operational_cost_record"] == 0
        assert after_counts_a["business_fee_charge"] == 0

        # Cross-tenant Store B cannot read or bill Store A's notification.
        scope_b = session_a.switch(store_b)
        with pytest.raises(ValueError, match="missing original result"):
            with session_a.command(scope_b) as ctx:
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_a,
                    attempt_id=attempt_a,
                    usage_id=_uid(),
                    source=_SOURCE_A,
                    quantity=1,
                    unit="message",
                    observed_at=observed,
                    manual_remediation=False,
                    amount_minor_units=4,
                    currency="JPY",
                    currency_scale_ref=_JPY_SCALE,
                    provider_usage_ref="prov:b:cross",
                )
        with pytest.raises(ValueError, match="missing original result"):
            with session_a.command(scope_b) as ctx:
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_a)
        assert _raw_counts(session_a, scope_b)["operational_cost_record"] == 0
        assert _raw_counts(session_a, scope_b)["business_fee_charge"] == 0
    finally:
        conn_a.close()


def test_resend_usage_cost_and_delivery_fee_separation_with_reconnect_replay(billing_stores):
    store_a = billing_stores["store_a"]
    store_b = billing_stores["store_b"]

    conn_write, write_session = _open_session(billing_stores)
    try:
        scope_a = write_session.switch(store_a)
        with write_session.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            day = tx_now.astimezone(timezone.utc).date()
            prev_day = day - timedelta(days=1)
            next_day = day + timedelta(days=1)
            base_at = datetime.combine(day, time.min, timezone.utc)
            next_day_utc = datetime.combine(next_day, time.min, timezone.utc)
            effective_at = datetime.combine(prev_day, time.min, timezone.utc).isoformat()

            case_a = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid())
            work_a = _create_work(ctx.conn, tenant_id=store_a, case_id=case_a, status="COMPLETED", occurred_at=base_at.isoformat())
            work_failed = _create_work(ctx.conn, tenant_id=store_a, case_id=case_a, status="FAILED", occurred_at=base_at.isoformat())
            _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_a,
                currency="TWD",
                scale=_TWD_SCALE,
                captured=1000,
                created_at=base_at.isoformat(),
            )
            _create_contract(ctx.conn, tenant_id=store_a, currency="TWD", scale=_TWD_SCALE, effective_at=effective_at)

            # note_1: attempt 1 ACCEPTED -> FAILED, resend attempt 2 ACCEPTED -> DELIVERED -> duplicate DELIVERED + READ.
            note_1, task_1, attempt_1, hash_1 = _create_notification(
                ctx.conn, tenant_id=store_a, work_id=work_a, source=_SOURCE_A, started_at=base_at.isoformat()
            )
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_1, attempt_id=attempt_1, kind="ACCEPTED", source=_SOURCE_A)
            with pytest.raises(RepositoryError, match="尚未確認送達"):
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1)
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_1, attempt_id=attempt_1, kind="FAILED", source=_SOURCE_A)
            with pytest.raises(RepositoryError, match="尚未確認送達"):
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1)

            attempt_2 = _append_dispatch_attempt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_1,
                task_id=task_1,
                req_hash=hash_1,
                attempt_no=2,
                source=_SOURCE_A,
                started_at=(base_at + timedelta(seconds=10)).isoformat(),
            )
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_1, attempt_id=attempt_2, kind="ACCEPTED", source=_SOURCE_A)
            with pytest.raises(RepositoryError, match="尚未確認送達"):
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1)
            first_delivered_id = "00000000-0000-4000-8000-000000000002"
            dup_delivered_id = "00000000-0000-4000-8000-000000000001"
            first_receipt = _append_receipt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_1,
                attempt_id=attempt_2,
                kind="DELIVERED",
                source=_SOURCE_A,
                event_id=first_delivered_id,
            )
            fee_1 = charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1)
            assert fee_1["amount_minor_units"] == 0
            assert fee_1["evidence"]["position"] == 1
            assert fee_1["evidence"]["receipt_id"] == first_delivered_id
            dup_receipt = _append_receipt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_1,
                attempt_id=attempt_2,
                kind="DELIVERED",
                source=_SOURCE_A,
                event_id=dup_delivered_id,
            )
            assert dup_receipt["received_at"] == first_receipt["received_at"]
            assert str(dup_receipt["id"]) < str(first_receipt["id"])
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_1, attempt_id=attempt_2, kind="READ", source=_SOURCE_A)
            assert charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1) == fee_1

            # note_2: second delivered notification hits overage (amount=3); replaying note_1 keeps amount=0.
            note_2, _, attempt_n2, _ = _create_notification(
                ctx.conn,
                tenant_id=store_a,
                work_id=work_a,
                source=_SOURCE_A,
                started_at=base_at.isoformat(),
                transaction_id="booking-2",
                voucher_ref="voucher-2@v1",
            )
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_2, attempt_id=attempt_n2, kind="DELIVERED", source=_SOURCE_A)
            fee_2 = charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_2)
            assert fee_2["amount_minor_units"] == 3
            assert fee_2["evidence"]["position"] == 2
            assert charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1) == fee_1

            # Two distinct dispatch usages on note_1 are both recorded with full lineage.
            usage_1 = _uid()
            usage_2 = _uid()
            t1 = base_at + timedelta(seconds=5)
            t2 = base_at + timedelta(seconds=15)
            cost_1 = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_1,
                attempt_id=attempt_1,
                usage_id=usage_1,
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=t1,
                manual_remediation=False,
                amount_minor_units=4,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:msg:1",
            )
            cost_2 = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_1,
                attempt_id=attempt_2,
                usage_id=usage_2,
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=t2,
                manual_remediation=False,
                amount_minor_units=5,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:msg:2",
            )
            assert cost_1["evidence"]["attempt_id"] == attempt_1
            assert cost_2["evidence"]["attempt_id"] == attempt_2

            # Failed work notification usage records outcome=FAILED; no delivery fee allowed.
            note_failed, _, attempt_failed, _ = _create_notification(
                ctx.conn,
                tenant_id=store_a,
                work_id=work_failed,
                source=_SOURCE_A,
                started_at=base_at.isoformat(),
                transaction_id="booking-fail",
                voucher_ref="voucher-fail@v1",
            )
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_failed, attempt_id=attempt_failed, kind="FAILED", source=_SOURCE_A)
            with pytest.raises(RepositoryError, match="尚未確認送達"):
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_failed)
            usage_fail = _uid()
            cost_fail = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_failed,
                attempt_id=attempt_failed,
                usage_id=usage_fail,
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=base_at + timedelta(seconds=20),
                manual_remediation=False,
                amount_minor_units=2,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:msg:fail",
            )
            assert cost_fail["outcome"] == "FAILED"

        # Store B (JPY) isolated notification cost and fee.
        scope_b = write_session.switch(store_b)
        with write_session.command(scope_b) as ctx:
            tx_b_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            day_b = tx_b_now.astimezone(timezone.utc).date()
            base_b = datetime.combine(day_b, time.min, timezone.utc)
            next_day_b_utc = datetime.combine(day_b + timedelta(days=1), time.min, timezone.utc)
            effective_b = datetime.combine(day_b - timedelta(days=1), time.min, timezone.utc).isoformat()

            case_b = _create_case(ctx.conn, tenant_id=store_b, case_id=_uid())
            work_b = _create_work(ctx.conn, tenant_id=store_b, case_id=case_b, status="COMPLETED", occurred_at=base_b.isoformat())
            _create_contract(
                ctx.conn,
                tenant_id=store_b,
                currency="JPY",
                scale=_JPY_SCALE,
                effective_at=effective_b,
                notification_rate=10,
                notification_included=0,
            )
            note_b, _, attempt_b, _ = _create_notification(
                ctx.conn, tenant_id=store_b, work_id=work_b, source=_SOURCE_B, started_at=base_b.isoformat()
            )
            _append_receipt(ctx.conn, tenant_id=store_b, notification_id=note_b, attempt_id=attempt_b, kind="DELIVERED", source=_SOURCE_B)
            fee_b = charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_b)
            cost_b = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_b,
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
                provider_usage_ref="prov:b:msg:1",
            )
    finally:
        conn_write.close()

    # Reconnect on a fresh connection + StoreSession and verify replay idempotency & separation.
    conn_replay, replay_session = _open_session(billing_stores)
    try:
        scope_a = replay_session.switch(store_a)
        boundaries_a = (prev_day, day, next_day)
        as_of = max(next_day_utc, next_day_b_utc)
        before_counts = _raw_counts(replay_session, scope_a)
        before_a = _capture_snapshot(
            replay_session, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries_a, as_of=as_of
        )

        with replay_session.command(scope_a) as ctx:
            assert (
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1.upper(),
                    attempt_id=attempt_1.replace("-", ""),
                    usage_id=usage_1.upper(),
                    source={**_SOURCE_A, "connector_account_id": _ACCOUNT_A.upper()},
                    quantity=1,
                    unit="message",
                    observed_at=t1,
                    manual_remediation=False,
                    amount_minor_units=4,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:msg:1",
                )
                == cost_1
            )
            assert (
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1,
                    attempt_id=attempt_2,
                    usage_id=usage_2,
                    source=_SOURCE_A,
                    quantity=1,
                    unit="message",
                    observed_at=t2,
                    manual_remediation=False,
                    amount_minor_units=5,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:msg:2",
                )
                == cost_2
            )
            assert charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1.upper()) == fee_1
            assert charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_2.replace("-", "")) == fee_2
            assert replay_notification(ctx.conn, tenant_id=store_a, notification_id=note_1).state.status == "DELIVERED"

        # Conflicts: reusing usage_1 on attempt_2 or re-keying provider_usage_ref.
        with pytest.raises(IdempotencyConflict):
            with replay_session.command(scope_a) as ctx:
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1,
                    attempt_id=attempt_2,
                    usage_id=usage_1,
                    source=_SOURCE_A,
                    quantity=1,
                    unit="message",
                    observed_at=t2,
                    manual_remediation=False,
                    amount_minor_units=5,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:msg:2:conflict",
                )
        with pytest.raises(IdempotencyConflict, match="another business key"):
            with replay_session.command(scope_a) as ctx:
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1,
                    attempt_id=attempt_1,
                    usage_id=_uid(),
                    source=_SOURCE_A,
                    quantity=1,
                    unit="message",
                    observed_at=t1,
                    manual_remediation=False,
                    amount_minor_units=4,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:msg:1",
                )

        after_counts = _raw_counts(replay_session, scope_a)
        after_a = _capture_snapshot(
            replay_session, scope_a, store_id=store_a, case_id=case_a, boundaries=boundaries_a, as_of=as_of
        )
        assert after_counts == before_counts
        assert after_a == before_a

        # Verify raw counts & fee/cost separation.
        assert len(after_a["raw"]["fees"]) == 2
        assert len(after_a["raw"]["costs"]) == 3
        details_a = after_a["details"]
        assert details_a["missing_count"] == 0
        assert sum(int(f["amount_minor_units"]) for f in details_a["fees"]) == 3
        metrics_a = details_a["groups"][0]["metrics"]
        assert metrics_a["MESSAGE"]["amount_minor_units"] == "11"  # 4 + 5 + 2
        assert set(metrics_a["MESSAGE"]["source_ids"]) == {cost_1["id"], cost_2["id"], cost_fail["id"]}
        assert "NOTIFICATION_DELIVERED" not in metrics_a

        period_a = after_a["periods"][1]
        prof_twd = next(
            r for r in period_a
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert prof_twd["numerator"]["known_cost"] == 11  # business fees (3) excluded
        assert prof_twd["numerator"]["known_cost"] != 11 + 3
        assert set(prof_twd["coverage"]["non_order_cost_source_ids"]) == {
            cost_1["id"],
            cost_2["id"],
            cost_fail["id"],
        }

        # Store B sees only JPY rows and zero Store A IDs or TWD.
        scope_b = replay_session.switch(store_b)
        snap_b = _capture_snapshot(
            replay_session,
            scope_b,
            store_id=store_b,
            case_id=case_b,
            boundaries=(day_b, day_b + timedelta(days=1)),
            as_of=as_of,
        )
        assert [r[1] for r in snap_b["raw"]["fees"]] == [fee_b["id"]]
        assert [r[1] for r in snap_b["raw"]["costs"]] == [cost_b["id"]]
        serialized_b = json.dumps(snap_b["details"]) + repr(snap_b["periods"])
        for a_id in (note_1, note_2, fee_1["id"], fee_2["id"], cost_1["id"], cost_2["id"], cost_fail["id"]):
            assert a_id not in serialized_b
        assert "TWD" not in serialized_b
    finally:
        conn_replay.close()


def test_incomplete_notification_usage_finalization_and_improvement_lineage(billing_stores):
    store_a = billing_stores["store_a"]
    store_b = billing_stores["store_b"]

    conn_p1, session_p1 = _open_session(billing_stores)
    try:
        scope_a = session_p1.switch(store_a)
        with session_p1.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            day = tx_now.astimezone(timezone.utc).date()
            next_day = day + timedelta(days=1)
            after_next_day = day + timedelta(days=2)
            base_at = datetime.combine(day, time.min, timezone.utc)
            next_day_utc = datetime.combine(next_day, time.min, timezone.utc)
            after_next_day_utc = datetime.combine(after_next_day, time.min, timezone.utc)
            effective_at = datetime.combine(day - timedelta(days=1), time.min, timezone.utc).isoformat()

            case_a = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid())
            work_a = _create_work(ctx.conn, tenant_id=store_a, case_id=case_a, status="COMPLETED", occurred_at=base_at.isoformat())
            _create_contract(ctx.conn, tenant_id=store_a, currency="TWD", scale=_TWD_SCALE, effective_at=effective_at)

            note_1, task_1, attempt_1, hash_1 = _create_notification(
                ctx.conn, tenant_id=store_a, work_id=work_a, source=_SOURCE_A, started_at=base_at.isoformat()
            )
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_1, attempt_id=attempt_1, kind="FAILED", source=_SOURCE_A)
            attempt_2 = _append_dispatch_attempt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_1,
                task_id=task_1,
                req_hash=hash_1,
                attempt_no=2,
                source=_SOURCE_A,
                started_at=(base_at + timedelta(seconds=10)).isoformat(),
            )
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_1, attempt_id=attempt_2, kind="DELIVERED", source=_SOURCE_A)
            fee_1 = charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1)

            usage_1 = _uid()
            usage_2 = _uid()
            t1 = base_at + timedelta(seconds=5)
            t2 = base_at + timedelta(seconds=15)
            cost_1 = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_1,
                attempt_id=attempt_1,
                usage_id=usage_1,
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=t1,
                manual_remediation=False,
                amount_minor_units=4,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:lin:1",
            )
            incomplete_2 = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_1,
                attempt_id=attempt_2,
                usage_id=usage_2,
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=t2,
                manual_remediation=False,
            )
            assert incomplete_2["cost_status"] == "INCOMPLETE"
            assert incomplete_2["amount_minor_units"] is None

            # Same-period INCOMPLETE -> ACTUAL finalization on a separate notification.
            note_same, _, attempt_same, _ = _create_notification(
                ctx.conn,
                tenant_id=store_a,
                work_id=work_a,
                source=_SOURCE_A,
                started_at=base_at.isoformat(),
                transaction_id="booking-same-period",
                voucher_ref="voucher-same@v1",
            )
            usage_same = _uid()
            incomplete_same = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_same,
                attempt_id=attempt_same,
                usage_id=usage_same,
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=base_at + timedelta(seconds=20),
                manual_remediation=False,
            )
            final_same = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_same,
                attempt_id=attempt_same,
                usage_id=usage_same,
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=base_at + timedelta(seconds=30),
                manual_remediation=False,
                amount_minor_units=3,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:lin:same:final",
            )
            assert final_same["supersedes_cost_id"] == incomplete_same["id"]
    finally:
        conn_p1.close()

    # Reconnect in period 2: verify incomplete snapshot, then finalize and replay.
    conn_p2, session_p2 = _open_session(billing_stores)
    try:
        scope_a = session_p2.switch(store_a)
        details_p1 = read_details(session_p2, scope_a, before=next_day_utc)
        assert details_p1["missing_count"] == 1
        assert details_p1["missing_ids"] == [incomplete_2["id"]]
        msg_p1 = details_p1["groups"][0]["metrics"]["MESSAGE"]
        assert msg_p1["amount_minor_units"] is None
        assert msg_p1["known_minor_units"] == "7"  # 4 + 3 (superseded incomplete_same excluded)
        assert msg_p1["supersedes"] == {final_same["id"]: incomplete_same["id"]}

        # Wrong attempt_id cannot finalize usage_2; earlier observed_at is rejected.
        with pytest.raises(IdempotencyConflict):
            with session_p2.command(scope_a) as ctx:
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1,
                    attempt_id=attempt_1,
                    usage_id=usage_2,
                    source=_SOURCE_A,
                    quantity=1,
                    unit="message",
                    observed_at=next_day_utc + timedelta(seconds=10),
                    manual_remediation=False,
                    amount_minor_units=6,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:lin:2:wrong",
                )
        with pytest.raises(RepositoryError, match="precedes original incomplete cost"):
            with session_p2.command(scope_a) as ctx:
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1,
                    attempt_id=attempt_2,
                    usage_id=usage_2,
                    source=_SOURCE_A,
                    quantity=1,
                    unit="message",
                    observed_at=t2 - timedelta(seconds=1),
                    manual_remediation=False,
                    amount_minor_units=6,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:lin:2:early",
                )

        final_at = next_day_utc + timedelta(seconds=10)
        with session_p2.command(scope_a) as ctx:
            final_2 = record_notification_usage_cost(
                ctx.conn,
                notification_id=note_1,
                attempt_id=attempt_2,
                usage_id=usage_2,
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=final_at,
                manual_remediation=False,
                amount_minor_units=6,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:lin:2:final",
            )
        assert final_2["business_key"] == f"usage:{usage_2}:final"
        assert final_2["supersedes_cost_id"] == incomplete_2["id"]
        assert final_2["evidence"]["attempt_id"] == attempt_2
        assert final_2["evidence"]["notification_id"] == note_1

        # Replay finalization with uppercase / compact UUID aliases hits the same row.
        with session_p2.command(scope_a) as ctx:
            assert (
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1.upper(),
                    attempt_id=attempt_2.replace("-", ""),
                    usage_id=usage_2.upper(),
                    source={**_SOURCE_A, "connector_account_id": _ACCOUNT_A.upper()},
                    quantity=1,
                    unit="message",
                    observed_at=final_at,
                    manual_remediation=False,
                    amount_minor_units=6,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:lin:2:final",
                )
                == final_2
            )
        with pytest.raises(IdempotencyConflict, match="another business key"):
            with session_p2.command(scope_a) as ctx:
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1,
                    attempt_id=attempt_2,
                    usage_id=_uid(),
                    source=_SOURCE_A,
                    quantity=1,
                    unit="message",
                    observed_at=final_at,
                    manual_remediation=False,
                    amount_minor_units=6,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:lin:2:final",
                )

        snap_p2 = _capture_snapshot(
            session_p2,
            scope_a,
            store_id=store_a,
            case_id=case_a,
            boundaries=(day, next_day, after_next_day),
            as_of=after_next_day_utc,
        )
        details_p2 = snap_p2["details"]
        assert details_p2["missing_count"] == 0
        assert details_p2["missing_ids"] == []
        assert [f["id"] for f in details_p2["fees"]] == [fee_1["id"]]
        msg_p2 = details_p2["groups"][0]["metrics"]["MESSAGE"]
        assert msg_p2["amount_minor_units"] == "13"  # 4 + 3 + 6
        assert msg_p2["source_ids"] == sorted([cost_1["id"], final_same["id"], final_2["id"]])
        assert msg_p2["supersedes"] == {
            final_same["id"]: incomplete_same["id"],
            final_2["id"]: incomplete_2["id"],
        }

        p1_rows, p2_rows = snap_p2["periods"]
        p1_twd = next(
            r for r in p1_rows
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert p1_twd["numerator"]["known_cost"] == 7
        assert set(p1_twd["coverage"]["non_order_cost_source_ids"]) == {cost_1["id"], final_same["id"]}
        assert p1_twd["coverage"]["non_order_cost_corrections"] == [
            {"id": final_same["id"], "supersedes_cost_id": incomplete_same["id"]}
        ]
        assert p1_twd["coverage"]["unpriced_non_order_cost_source_ids"] == [incomplete_2["id"]]
        assert p1_twd["coverage"]["complete"] is False

        p1_unknown = next(
            r for r in p1_rows
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] is None
        )
        assert p1_unknown["coverage"]["missing_costs"] == {"message": 1}

        p2_twd = next(
            r for r in p2_rows
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert p2_twd["numerator"]["known_cost"] == 6
        assert p2_twd["coverage"]["non_order_cost_source_ids"] == [final_2["id"]]
        assert p2_twd["coverage"]["non_order_cost_corrections"] == [
            {"id": final_2["id"], "supersedes_cost_id": incomplete_2["id"]}
        ]
        assert p2_twd["coverage"]["unpriced_non_order_cost_source_ids"] == []
        assert p2_twd["coverage"]["missing_costs"] == {}

        summary_p1, summary_p2 = snap_p2["cost_summaries"]
        assert summary_p1["by_outcome"] == [
            {
                "outcome": "SUCCEEDED",
                "cost_status": "ACTUAL",
                "currency": "TWD",
                "currency_scale_ref": _TWD_SCALE,
                "amount_minor_units": 7,
                "record_count": 2,
            },
            {
                "outcome": "SUCCEEDED",
                "cost_status": "INCOMPLETE",
                "currency": None,
                "currency_scale_ref": None,
                "amount_minor_units": None,
                "record_count": 1,
            },
        ]
        assert summary_p2["by_outcome"] == [
            {
                "outcome": "SUCCEEDED",
                "cost_status": "ACTUAL",
                "currency": "TWD",
                "currency_scale_ref": _TWD_SCALE,
                "amount_minor_units": 6,
                "record_count": 1,
            }
        ]

        # Cross-tenant Store B cannot read or finalize Store A's incomplete notification usage.
        scope_b = session_p2.switch(store_b)
        assert _raw_counts(session_p2, scope_b)["operational_cost_record"] == 0
        with pytest.raises(ValueError, match="missing original result"):
            with session_p2.command(scope_b) as ctx:
                record_notification_usage_cost(
                    ctx.conn,
                    notification_id=note_1,
                    attempt_id=attempt_2,
                    usage_id=usage_2,
                    source=_SOURCE_A,
                    quantity=1,
                    unit="message",
                    observed_at=final_at,
                    manual_remediation=False,
                    amount_minor_units=6,
                    currency="TWD",
                    currency_scale_ref=_TWD_SCALE,
                    provider_usage_ref="prov:lin:2:cross",
                )
    finally:
        conn_p2.close()


def test_same_timestamp_duplicate_delivered_smaller_uuid_keeps_original_fee_and_costs(billing_stores):
    store_a = billing_stores["store_a"]
    first_delivered_id = "00000000-0000-4000-8000-000000000002"
    dup_delivered_id = "00000000-0000-4000-8000-000000000001"

    conn_write, session_write = _open_session(billing_stores)
    try:
        scope_a = session_write.switch(store_a)
        with session_write.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            day = tx_now.astimezone(timezone.utc).date()
            base_at = datetime.combine(day, time.min, timezone.utc)
            next_day_utc = datetime.combine(day + timedelta(days=1), time.min, timezone.utc)
            effective_at = datetime.combine(day - timedelta(days=1), time.min, timezone.utc).isoformat()

            case_a = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid())
            work_a = _create_work(ctx.conn, tenant_id=store_a, case_id=case_a, status="COMPLETED", occurred_at=base_at.isoformat())
            _create_contract(ctx.conn, tenant_id=store_a, currency="TWD", scale=_TWD_SCALE, effective_at=effective_at)
            _create_contract(
                ctx.conn,
                tenant_id=store_a,
                currency="TWD",
                scale=_TWD_SCALE,
                effective_at=effective_at,
                contract_id="other-plan",
                notification_rate=9,
                notification_included=0,
            )

            note_1, task_1, attempt_1, hash_1 = _create_notification(
                ctx.conn, tenant_id=store_a, work_id=work_a, source=_SOURCE_A, started_at=base_at.isoformat()
            )
            _append_receipt(ctx.conn, tenant_id=store_a, notification_id=note_1, attempt_id=attempt_1, kind="FAILED", source=_SOURCE_A)
            attempt_2 = _append_dispatch_attempt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_1,
                task_id=task_1,
                req_hash=hash_1,
                attempt_no=2,
                source=_SOURCE_A,
                started_at=(base_at + timedelta(seconds=10)).isoformat(),
            )
            record_notification_usage_cost(
                ctx.conn,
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
                provider_usage_ref="prov:rev-pg:1",
            )
            record_notification_usage_cost(
                ctx.conn,
                notification_id=note_1,
                attempt_id=attempt_2,
                usage_id=_uid(),
                source=_SOURCE_A,
                quantity=1,
                unit="message",
                observed_at=base_at + timedelta(seconds=15),
                manual_remediation=False,
                amount_minor_units=5,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:rev-pg:2",
            )

            first_receipt = _append_receipt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_1,
                attempt_id=attempt_2,
                kind="DELIVERED",
                source=_SOURCE_A,
                event_id=first_delivered_id,
            )
            fee_1 = charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1)
            assert fee_1["evidence"]["receipt_id"] == first_delivered_id

            dup_receipt = _append_receipt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_1,
                attempt_id=attempt_2,
                kind="DELIVERED",
                source=_SOURCE_A,
                event_id=dup_delivered_id,
            )
            assert dup_receipt["received_at"] == first_receipt["received_at"]
            assert str(dup_receipt["id"]) < str(first_receipt["id"])
            assert charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1) == fee_1
    finally:
        conn_write.close()

    conn_replay, session_replay = _open_session(billing_stores)
    try:
        scope_a = session_replay.switch(store_a)
        before_counts = _raw_counts(session_replay, scope_a)
        with session_replay.command(scope_a) as ctx:
            assert (
                charge_result(
                    ctx.conn,
                    contract_id=_CONTRACT_ID,
                    kind="NOTIFICATION_DELIVERED",
                    source_id=note_1.upper(),
                )
                == fee_1
            )
        after_counts = _raw_counts(session_replay, scope_a)
        assert after_counts == before_counts
        assert after_counts["business_fee_charge"] == 1
        assert after_counts["operational_cost_record"] == 2

        details = read_details(session_replay, scope_a, before=next_day_utc)
        assert [f["id"] for f in details["fees"]] == [fee_1["id"]]
        assert details["fees"][0]["issues"] == []
        assert details["groups"][0]["metrics"]["MESSAGE"]["amount_minor_units"] == "9"

        with pytest.raises(IdempotencyConflict):
            with session_replay.command(scope_a) as ctx:
                charge_result(ctx.conn, contract_id="other-plan", kind="NOTIFICATION_DELIVERED", source_id=note_1)

        with session_replay.command(scope_a) as ctx:
            _append_receipt(
                ctx.conn,
                tenant_id=store_a,
                notification_id=note_1,
                attempt_id=_uid(),
                kind="DELIVERED",
                source=_SOURCE_A,
            )
        with pytest.raises(RepositoryError, match="尚未確認送達或回執待查核"):
            with session_replay.command(scope_a) as ctx:
                charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="NOTIFICATION_DELIVERED", source_id=note_1)
    finally:
        conn_replay.close()
