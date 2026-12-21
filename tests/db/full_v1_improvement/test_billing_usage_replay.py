"""Cross-module PostgreSQL replay tests for FV1-IMPROVEMENT-COST-DEV-2.

Continues #295 using synthetic data only, running against the real migrated
schema, ``app_role`` RLS policies, and ``StoreSession``.  Parent task
``FV1-IMPROVEMENT-COST`` retains its own delivery and external acceptance
boundary; these tests do not replace live channel wiring, real providers, or
parent-card acceptance.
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
    insight_repository,
    work_repository,
)
from db.repository.errors import IdempotencyConflict, RepositoryError
from services.billing.export import export_json, read_details
from services.billing.results import charge_result, digest
from services.insights import (
    build_four_axis_overview,
    build_store_sources,
    build_store_sources_for_context,
    summarize_customer_breakdown,
    summarize_operations_breakdown,
)
from services.insights.improvement_metrics import calculate_periods
from services.organization.context import StoreSession

_TWD_SCALE = "iso4217-minor-unit-2"
_JPY_SCALE = "iso4217-JPY"
_CONTRACT_ID = "enterprise-plan"
_SOURCE_VERSION = "pg-billing-replay-v1"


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
            (org, "Synthetic Travel Org"),
        )
        for store_id, label in ((store_a, "store-a"), (store_b, "store-b")):
            admin.execute(
                "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                (store_id, f"billing-replay-{label}-{store_id}", org),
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


def _create_case(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    case_id: str,
    case_type: str = "BOOKING",
    next_step: dict | None = None,
    archive: bool = False,
) -> str:
    case_repository.create_case(
        conn,
        tenant_id=tenant_id,
        case_id=case_id,
        case_type=case_type,
        demand_revision=1,
        current_owner={"actor_kind": "AI_AGENT"},
        next_step=next_step or {},
    )
    if archive:
        conn.execute(
            "UPDATE case_record SET status = 'ARCHIVED' WHERE tenant_id = %s AND id = %s",
            (tenant_id, case_id),
        )
    return case_id


def _create_completed_work(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    case_id: str,
    occurred_at: str,
    released_minutes: int | None = None,
) -> str:
    work_id = _uid()
    proof_id = _uid()
    work_repository.create_work(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        case_id=case_id,
        work_type="BOOKING",
        objective="synthetic booking work",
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
    if released_minutes is not None:
        work_repository.append_work_event(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type="work.timing_measured",
            schema_version="1.0",
            payload={
                "ai_processing_minutes": 2,
                "external_wait_minutes": 15,
                "released_minutes": released_minutes,
            },
            occurred_at=occurred_at,
        )
    return work_id


def _create_contract(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    currency: str,
    scale: str,
    effective_at: str,
    work_rate: int,
    contract_id: str = _CONTRACT_ID,
) -> dict:
    terms = {
        "rates": {
            "WORK_COMPLETED": {"unit": "work", "minor_units": work_rate, "included": 0},
            "NOTIFICATION_DELIVERED": {"unit": "notification", "minor_units": 3, "included": 1},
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


def _record_commission(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    order_id: str,
    contract_version_id: str,
    amount: int,
    currency: str,
    scale: str,
    occurred_at: str,
) -> dict:
    billing_repository.record_order_attribution(
        conn,
        tenant_id=tenant_id,
        order_id=order_id,
        attribution_kind="CHANNEL_CUSTOMER",
        source_channel="OTA",
        source_customer_ref=None,
        evidence={"synthetic": True},
        attributed_at=occurred_at,
    )
    return billing_repository.record_settlement_entry(
        conn,
        tenant_id=tenant_id,
        entry_id=_uid(),
        order_id=order_id,
        contract_version_id=contract_version_id,
        attribution_kind="CHANNEL_CUSTOMER",
        entry_kind="CHANNEL_COMMISSION",
        business_key=f"comm:{order_id}",
        amount_minor_units=amount,
        currency=currency,
        currency_scale_ref=scale,
        basis={"order": order_id},
        occurred_at=occurred_at,
    )


def _raw_billing_rows(session: StoreSession, scope) -> dict[str, list[tuple]]:
    # Intentionally omit WHERE tenant_id=... so app_role RLS enforces visibility.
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
                      supersedes_cost_id::text, occurred_at
               FROM operational_cost_record
               ORDER BY business_key, id"""
        ).fetchall()
        settlements = ctx.conn.execute(
            """SELECT tenant_id::text, id::text, order_id::text, entry_kind, business_key,
                      amount_minor_units, currency, currency_scale_ref, occurred_at
               FROM settlement_entry
               ORDER BY business_key, id"""
        ).fetchall()
    return {"fees": fees, "costs": costs, "settlements": settlements}


def _capture_snapshot(
    session: StoreSession,
    scope,
    *,
    store_id: str,
    case_id: str,
    boundaries: tuple,
    as_of: datetime,
) -> dict:
    # read_details/export_json open their own StoreSession transaction and need an IDLE connection.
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
        ops_breakdown = summarize_operations_breakdown(
            insight_repository.read_improvement_work_rows(ctx.conn, tenant_id=store_id, as_of=as_of_iso)
        )
        cust_breakdown = summarize_customer_breakdown(
            insight_repository.read_improvement_case_rows(ctx.conn, tenant_id=store_id, as_of=as_of_iso)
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
    raw = _raw_billing_rows(session, scope)
    return {
        "raw": raw,
        "details": details,
        "sources": sources,
        "periods": periods,
        "overviews": overviews,
        "ops_breakdown": ops_breakdown,
        "cust_breakdown": cust_breakdown,
        "cost_summaries": cost_summaries,
    }


def test_committed_business_fee_and_usage_replay_match_billing_and_four_axis_metrics(billing_stores):
    store_a = billing_stores["store_a"]
    store_b = billing_stores["store_b"]

    conn_write, write_session = _open_session(billing_stores)
    try:
        # Tx 1 (Store A): cases, works, order, contract, business fee, and first technical usage.
        scope_a = write_session.switch(store_a)
        with write_session.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            occurred_at = tx_now.astimezone(timezone.utc).isoformat()
            day = tx_now.astimezone(timezone.utc).date()
            prev_day = day - timedelta(days=1)
            next_day = day + timedelta(days=1)
            next_day_utc = datetime.combine(next_day, time.min, timezone.utc)
            effective_at = datetime.combine(prev_day, time.min, timezone.utc).isoformat()

            case_converted = _create_case(
                ctx.conn,
                tenant_id=store_a,
                case_id=_uid(),
                case_type="BOOKING",
                next_step={"topic": "booking"},
                archive=True,
            )
            case_rescued = _create_case(
                ctx.conn,
                tenant_id=store_a,
                case_id=_uid(),
                case_type="BOOKING",
                next_step={"topic": "manual_rescue", "resolution_state": "UNRESOLVED"},
            )
            case_unconverted = _create_case(
                ctx.conn,
                tenant_id=store_a,
                case_id=_uid(),
                case_type="INQUIRY",
                next_step={"topic": "quote_inquiry"},
            )
            work_auto = _create_completed_work(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_converted,
                occurred_at=occurred_at,
                released_minutes=10,
            )
            _create_completed_work(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_rescued,
                occurred_at=occurred_at,
                released_minutes=None,
            )
            order_a = _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_converted,
                currency="TWD",
                scale=_TWD_SCALE,
                captured=1000,
                created_at=occurred_at,
            )
            contract_a = _create_contract(
                ctx.conn,
                tenant_id=store_a,
                currency="TWD",
                scale=_TWD_SCALE,
                effective_at=effective_at,
                work_rate=25,
            )
            _record_commission(
                ctx.conn,
                tenant_id=store_a,
                order_id=order_a,
                contract_version_id=contract_a["id"],
                amount=100,
                currency="TWD",
                scale=_TWD_SCALE,
                occurred_at=occurred_at,
            )
            fee_a = charge_result(
                ctx.conn,
                contract_id=_CONTRACT_ID,
                kind="WORK_COMPLETED",
                source_id=work_auto,
            )
            model_args = dict(
                tenant_id=store_a,
                case_id=case_converted,
                order_id=order_a,
                business_key="cost:shared:model",
                request_hash="1" * 64,
                cost_kind="MODEL",
                outcome="SUCCEEDED",
                cost_status="ACTUAL",
                manual_remediation=False,
                quantity="100",
                unit="token",
                amount_minor_units=12,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:shared:model:1",
                occurred_at=occurred_at,
                evidence={"synthetic": True, "kind": "model"},
            )
            model_cost = billing_repository.record_operational_cost(
                ctx.conn, cost_id=_uid(), **model_args
            )

        # Tx 2 (Store A): separate committed transaction writes distinct usages & non-order costs.
        with write_session.command(scope_a) as ctx:
            voice_args = dict(
                tenant_id=store_a,
                case_id=case_converted,
                order_id=order_a,
                business_key="cost:a:voice",
                request_hash="2" * 64,
                cost_kind="VOICE",
                outcome="SUCCEEDED",
                cost_status="ACTUAL",
                manual_remediation=False,
                quantity="3",
                unit="minute",
                amount_minor_units=18,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:a:voice:1",
                occurred_at=occurred_at,
                evidence={"synthetic": True, "kind": "voice"},
            )
            voice_cost = billing_repository.record_operational_cost(
                ctx.conn, cost_id=_uid(), **voice_args
            )
            human_cost = billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_a,
                cost_id=_uid(),
                case_id=case_rescued,
                order_id=None,
                business_key="cost:a:human",
                request_hash="3" * 64,
                cost_kind="HUMAN",
                outcome="UNCONVERTED",
                cost_status="ACTUAL",
                manual_remediation=True,
                quantity="15",
                unit="minute",
                amount_minor_units=50,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:a:human:1",
                occurred_at=occurred_at,
                evidence={"synthetic": True, "kind": "human"},
            )
            message_cost = billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_a,
                cost_id=_uid(),
                case_id=case_unconverted,
                order_id=None,
                business_key="cost:a:message",
                request_hash="4" * 64,
                cost_kind="MESSAGE",
                outcome="UNCONVERTED",
                cost_status="ACTUAL",
                manual_remediation=False,
                quantity="2",
                unit="message",
                amount_minor_units=7,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:a:message:1",
                occurred_at=occurred_at,
                evidence={"synthetic": True, "kind": "message"},
            )
            query_cost = billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_a,
                cost_id=_uid(),
                case_id=case_unconverted,
                order_id=None,
                business_key="cost:a:query",
                request_hash="5" * 64,
                cost_kind="QUERY",
                outcome="UNCONVERTED",
                cost_status="INCOMPLETE",
                manual_remediation=False,
                quantity="1",
                unit="query",
                amount_minor_units=None,
                currency=None,
                currency_scale_ref=None,
                provider_usage_ref="prov:a:query:1",
                occurred_at=occurred_at,
                evidence={"synthetic": True, "kind": "query"},
            )

        # Tx 3 (Store B, JPY): shares business_key and provider_usage_ref with Store A.
        scope_b = write_session.switch(store_b)
        with write_session.command(scope_b) as ctx:
            tx_b_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            occurred_b = tx_b_now.astimezone(timezone.utc).isoformat()
            day_b = tx_b_now.astimezone(timezone.utc).date()
            next_day_b = day_b + timedelta(days=1)
            next_day_b_utc = datetime.combine(next_day_b, time.min, timezone.utc)
            effective_b = datetime.combine(day_b - timedelta(days=1), time.min, timezone.utc).isoformat()

            case_b = _create_case(
                ctx.conn,
                tenant_id=store_b,
                case_id=_uid(),
                case_type="BOOKING",
                next_step={"topic": "booking"},
                archive=True,
            )
            work_b = _create_completed_work(
                ctx.conn,
                tenant_id=store_b,
                case_id=case_b,
                occurred_at=occurred_b,
                released_minutes=5,
            )
            order_b = _create_order_chain(
                ctx.conn,
                tenant_id=store_b,
                case_id=case_b,
                currency="JPY",
                scale=_JPY_SCALE,
                captured=5000,
                created_at=occurred_b,
            )
            contract_b = _create_contract(
                ctx.conn,
                tenant_id=store_b,
                currency="JPY",
                scale=_JPY_SCALE,
                effective_at=effective_b,
                work_rate=40,
            )
            _record_commission(
                ctx.conn,
                tenant_id=store_b,
                order_id=order_b,
                contract_version_id=contract_b["id"],
                amount=500,
                currency="JPY",
                scale=_JPY_SCALE,
                occurred_at=occurred_b,
            )
            fee_b = charge_result(
                ctx.conn,
                contract_id=_CONTRACT_ID,
                kind="WORK_COMPLETED",
                source_id=work_b,
            )
            cost_b = billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_b,
                cost_id=_uid(),
                case_id=case_b,
                order_id=order_b,
                business_key="cost:shared:model",
                request_hash="9" * 64,
                cost_kind="MODEL",
                outcome="SUCCEEDED",
                cost_status="ACTUAL",
                manual_remediation=False,
                quantity="50",
                unit="token",
                amount_minor_units=30,
                currency="JPY",
                currency_scale_ref=_JPY_SCALE,
                provider_usage_ref="prov:shared:model:1",
                occurred_at=occurred_b,
                evidence={"synthetic": True, "store": "b"},
            )
    finally:
        conn_write.close()

    # Rebuild connection and replay business fee and technical usages in a fresh StoreSession.
    conn_replay, replay_session = _open_session(billing_stores)
    try:
        scope_a = replay_session.switch(store_a)
        boundaries_a = (prev_day, day, next_day)
        before_a = _capture_snapshot(
            replay_session,
            scope_a,
            store_id=store_a,
            case_id=case_converted,
            boundaries=boundaries_a,
            as_of=next_day_utc,
        )

        # Tx 4 (Store A replay): uppercase/compact UUID aliases must hit the same rows.
        with replay_session.command(scope_a) as ctx:
            assert (
                charge_result(
                    ctx.conn,
                    contract_id=_CONTRACT_ID,
                    kind="WORK_COMPLETED",
                    source_id=work_auto.upper(),
                )
                == fee_a
            )
            assert (
                billing_repository.record_business_fee(
                    ctx.conn,
                    tenant_id=store_a.upper(),
                    fee_id=_uid(),
                    contract_version_id=fee_a["contract_version_id"].replace("-", ""),
                    business_key=fee_a["business_key"],
                    request_hash=fee_a["request_hash"],
                    usage_kind=fee_a["usage_kind"],
                    usage_quantity=fee_a["usage_quantity"],
                    unit=fee_a["unit"],
                    amount_minor_units=fee_a["amount_minor_units"],
                    currency=fee_a["currency"],
                    currency_scale_ref=fee_a["currency_scale_ref"],
                    occurred_at=fee_a["occurred_at"].isoformat(),
                    evidence=fee_a["evidence"],
                )
                == fee_a
            )
            assert (
                billing_repository.record_operational_cost(
                    ctx.conn,
                    cost_id=_uid(),
                    **(
                        model_args
                        | {
                            "tenant_id": store_a.replace("-", ""),
                            "case_id": case_converted.upper(),
                            "order_id": order_a.replace("-", ""),
                        }
                    ),
                )
                == model_cost
            )
            assert (
                billing_repository.record_operational_cost(
                    ctx.conn,
                    cost_id=_uid(),
                    **(voice_args | {"tenant_id": store_a.upper()}),
                )
                == voice_cost
            )

        after_a = _capture_snapshot(
            replay_session,
            scope_a,
            store_id=store_a,
            case_id=case_converted,
            boundaries=boundaries_a,
            as_of=next_day_utc,
        )
        assert after_a == before_a

        # Raw persisted rows: 1 business fee, 5 distinct technical/operational costs, 1 commission.
        raw_a = after_a["raw"]
        assert len(raw_a["fees"]) == 1
        assert raw_a["fees"][0][0] == store_a
        assert raw_a["fees"][0][1] == fee_a["id"]
        assert raw_a["fees"][0][4] == "WORK_COMPLETED"
        assert raw_a["fees"][0][7] == 25
        assert raw_a["fees"][0][8] == "TWD"
        assert len(raw_a["costs"]) == 5
        assert {row[0] for row in raw_a["costs"]} == {store_a}
        assert len({row[1] for row in raw_a["costs"]}) == 5
        assert {row[4] for row in raw_a["costs"]} == {
            "cost:shared:model",
            "cost:a:voice",
            "cost:a:human",
            "cost:a:message",
            "cost:a:query",
        }
        assert {row[14] for row in raw_a["costs"]} == {
            "prov:shared:model:1",
            "prov:a:voice:1",
            "prov:a:human:1",
            "prov:a:message:1",
            "prov:a:query:1",
        }
        assert len(raw_a["settlements"]) == 1
        assert raw_a["settlements"][0][5] == 100

        # Formal billing export (read_details) keeps business fees separate from operational costs.
        details_a = after_a["details"]
        assert len(details_a["fees"]) == 1
        fee_detail = details_a["fees"][0]
        assert fee_detail["id"] == fee_a["id"]
        assert fee_detail["amount_minor_units"] == "25"
        assert fee_detail["expected_minor_units"] == "25"
        assert fee_detail["source_id"] == work_auto
        assert fee_detail["issues"] == []
        assert len(details_a["usage"]) == 1
        assert details_a["usage"][0]["usage_kind"] == "WORK_COMPLETED"
        assert details_a["usage"][0]["quantity"] == "1"
        assert details_a["usage"][0]["amount_minor_units"] == "25"
        assert details_a["usage"][0]["source_ids"] == [fee_a["id"]]

        assert len(details_a["costs"]) == 5
        assert details_a["missing_count"] == 1
        assert details_a["missing_ids"] == [query_cost["id"]]
        assert len(details_a["groups"]) == 1
        twd_group = details_a["groups"][0]
        assert (twd_group["currency"], twd_group["currency_scale_ref"]) == ("TWD", _TWD_SCALE)
        metrics_a = twd_group["metrics"]
        assert metrics_a["CHANNEL_COMMISSION"]["amount_minor_units"] == "100"
        assert metrics_a["AI_COST"]["amount_minor_units"] == "12"
        assert metrics_a["AI_COST"]["source_ids"] == [model_cost["id"]]
        assert metrics_a["VOICE"]["amount_minor_units"] == "18"
        assert metrics_a["VOICE"]["source_ids"] == [voice_cost["id"]]
        assert metrics_a["HUMAN"]["amount_minor_units"] == "50"
        assert metrics_a["HUMAN"]["source_ids"] == [human_cost["id"]]
        assert metrics_a["MESSAGE"]["amount_minor_units"] == "7"
        assert metrics_a["MESSAGE"]["source_ids"] == [message_cost["id"]]
        assert "WORK_COMPLETED" not in metrics_a
        assert "ENTERPRISE_USAGE_FEE" not in metrics_a
        assert details_a["automation"] == {
            "cost_case_count": 3,
            "manual_case_count": 1,
            "automatic_success_case_count": 1,
            "other_case_count": 1,
        }

        # cost_summary_by_outcome agrees with persisted operational costs.
        summary_a = after_a["cost_summaries"][1]
        assert summary_a["by_outcome"] == [
            {
                "outcome": "SUCCEEDED",
                "cost_status": "ACTUAL",
                "currency": "TWD",
                "currency_scale_ref": _TWD_SCALE,
                "amount_minor_units": 30,
                "record_count": 2,
            },
            {
                "outcome": "UNCONVERTED",
                "cost_status": "ACTUAL",
                "currency": "TWD",
                "currency_scale_ref": _TWD_SCALE,
                "amount_minor_units": 57,
                "record_count": 2,
            },
            {
                "outcome": "UNCONVERTED",
                "cost_status": "INCOMPLETE",
                "currency": None,
                "currency_scale_ref": None,
                "amount_minor_units": None,
                "record_count": 1,
            },
        ]
        assert summary_a["automatic_success_case_count"] == 1

        # Four-axis metrics on [day, next_day): business fee (25) is NOT mixed into known_cost (187).
        period_a = after_a["periods"][1]
        rev_twd = next(
            r for r in period_a
            if r["metric_key"] == "refund_adjusted_revenue" and r["numerator"]["currency"] == "TWD"
        )
        assert rev_twd["numerator"]["value"] == 1000
        assert rev_twd["denominator"] == {"value": 1, "unit": "orders"}

        prof_twd = next(
            r for r in period_a
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert prof_twd["denominator"] == {"value": 1, "unit": "orders"}
        assert prof_twd["numerator"]["known_cost"] == 187  # 100 comm + 12 model + 18 voice + 50 human + 7 msg
        assert prof_twd["numerator"]["known_cost"] != 187 + 25
        assert prof_twd["numerator"]["value"] == 813
        assert prof_twd["coverage"]["order_cost_source_ids"] == sorted([model_cost["id"], voice_cost["id"]])
        assert len(prof_twd["coverage"]["non_order_cost_source_ids"]) == 2
        assert set(prof_twd["coverage"]["non_order_cost_source_ids"]) == {
            human_cost["id"],
            message_cost["id"],
        }
        assert prof_twd["coverage"]["unpriced_non_order_cost_source_ids"] == [query_cost["id"]]
        assert prof_twd["coverage"]["missing_costs"] == {"non_order_currency_unknown": 1}
        assert prof_twd["coverage"]["complete"] is False
        assert prof_twd["coverage"]["partial"] is True

        prof_unknown = next(
            r for r in period_a
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] is None
        )
        assert prof_unknown["denominator"] == {"value": 0, "unit": "orders"}
        assert prof_unknown["numerator"]["value"] is None
        assert prof_unknown["numerator"]["known_cost"] is None
        assert prof_unknown["coverage"]["missing_costs"] == {"query": 1}
        assert prof_unknown["coverage"]["unpriced_non_order_cost_source_ids"] == [query_cost["id"]]
        assert prof_unknown["coverage"]["complete"] is False
        assert prof_unknown["coverage"]["partial"] is True

        ops_row = next(r for r in period_a if r["metric_key"] == "fully_automated_rate")
        assert ops_row["numerator"]["value"] == 1
        assert ops_row["numerator"]["released_minutes"] == 10
        assert ops_row["denominator"] == {"value": 2, "unit": "eligible_work"}
        assert after_a["ops_breakdown"]["automated_verified_count"] == 1
        assert after_a["ops_breakdown"]["manual_recovery_excluded_count"] == 1
        assert after_a["ops_breakdown"]["manual_recovery_reasons"] == {
            "human_cost_or_remediation": 1
        }

        cust_row = next(r for r in period_a if r["metric_key"] == "resolution_rate")
        assert cust_row["numerator"]["value"] == 1
        assert cust_row["denominator"] == {"value": 2, "unit": "cases_with_known_resolution"}
        assert cust_row["coverage"]["total_cases"] == 3
        assert after_a["cust_breakdown"]["resolved_count"] == 1
        assert after_a["cust_breakdown"]["unresolved_count"] == 1
        assert after_a["cust_breakdown"]["unknown_outcome_count"] == 1

        overview_a = after_a["overviews"][1]
        assert overview_a["denominator_separation"] == {
            "orders": 1,
            "eligible_work": 2,
            "cases_with_known_resolution": 2,
            "mixed_allowed": False,
        }
        assert overview_a["axes"]["Profit"]["state"] == "PARTIAL"
        assert overview_a["axes"]["Operations"]["state"] == "PARTIAL"
        assert overview_a["axes"]["Customer"]["state"] == "PARTIAL"
        assert any(g["code"] == "MISSING_COSTS" for g in overview_a["axes"]["Profit"]["gaps"])

        # Cross-tenant isolation: Store B sees only its JPY data and zero Store A records.
        scope_b = replay_session.switch(store_b)
        snap_b = _capture_snapshot(
            replay_session,
            scope_b,
            store_id=store_b,
            case_id=case_b,
            boundaries=(day_b, next_day_b),
            as_of=max(next_day_utc, next_day_b_utc),
        )
        assert [row[1] for row in snap_b["raw"]["fees"]] == [fee_b["id"]]
        assert [row[1] for row in snap_b["raw"]["costs"]] == [cost_b["id"]]
        assert len(snap_b["raw"]["settlements"]) == 1
        assert snap_b["details"]["missing_count"] == 0
        assert len(snap_b["details"]["fees"]) == 1
        assert snap_b["details"]["fees"][0]["amount_minor_units"] == "40"
        assert len(snap_b["details"]["groups"]) == 1
        jpy_group = snap_b["details"]["groups"][0]
        assert (jpy_group["currency"], jpy_group["currency_scale_ref"]) == ("JPY", _JPY_SCALE)
        assert jpy_group["metrics"]["CHANNEL_COMMISSION"]["amount_minor_units"] == "500"
        assert jpy_group["metrics"]["AI_COST"]["amount_minor_units"] == "30"
        assert snap_b["cost_summaries"][0]["automatic_success_case_count"] == 1
        prof_b = next(
            r for r in snap_b["periods"][0]
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "JPY"
        )
        assert prof_b["denominator"] == {"value": 1, "unit": "orders"}
        assert prof_b["numerator"]["known_cost"] == 530
        assert prof_b["numerator"]["value"] == 4470
        store_a_ids = {
            fee_a["id"],
            model_cost["id"],
            voice_cost["id"],
            human_cost["id"],
            message_cost["id"],
            query_cost["id"],
            order_a,
            case_converted,
            case_rescued,
            case_unconverted,
        }
        serialized_b = json.dumps(snap_b["details"]) + repr(snap_b["periods"])
        assert all(identifier not in serialized_b for identifier in store_a_ids)
        assert "TWD" not in serialized_b
    finally:
        conn_replay.close()


def test_provider_usage_ref_rekey_and_fee_conflict_preserve_billing_and_improvement_snapshots(billing_stores):
    store_a = billing_stores["store_a"]
    store_b = billing_stores["store_b"]

    conn_write, write_session = _open_session(billing_stores)
    try:
        scope_a = write_session.switch(store_a)
        with write_session.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            occurred_at = tx_now.astimezone(timezone.utc).isoformat()
            day = tx_now.astimezone(timezone.utc).date()
            next_day = day + timedelta(days=1)
            next_day_utc = datetime.combine(next_day, time.min, timezone.utc)
            effective_at = datetime.combine(day - timedelta(days=1), time.min, timezone.utc).isoformat()

            case_a = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), archive=True)
            case_unconverted = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), case_type="INQUIRY")
            work_a = _create_completed_work(ctx.conn, tenant_id=store_a, case_id=case_a, occurred_at=occurred_at)
            order_a = _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_a,
                currency="TWD",
                scale=_TWD_SCALE,
                captured=1000,
                created_at=occurred_at,
            )
            _create_contract(
                ctx.conn,
                tenant_id=store_a,
                currency="TWD",
                scale=_TWD_SCALE,
                effective_at=effective_at,
                work_rate=25,
            )
            fee_a = charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="WORK_COMPLETED", source_id=work_a)
            model_args = dict(
                tenant_id=store_a,
                case_id=case_a,
                order_id=order_a,
                business_key="cost:a:model-locked",
                request_hash="a" * 64,
                cost_kind="MODEL",
                outcome="SUCCEEDED",
                cost_status="ACTUAL",
                manual_remediation=False,
                quantity="10",
                unit="token",
                amount_minor_units=12,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:a:model:locked",
                occurred_at=occurred_at,
                evidence={"synthetic": True},
            )
            human_args = dict(
                tenant_id=store_a,
                case_id=case_unconverted,
                order_id=None,
                business_key="cost:a:human-locked",
                request_hash="b" * 64,
                cost_kind="HUMAN",
                outcome="UNCONVERTED",
                cost_status="ACTUAL",
                manual_remediation=True,
                quantity="5",
                unit="minute",
                amount_minor_units=50,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:a:human:locked",
                occurred_at=occurred_at,
                evidence={"synthetic": True},
            )
            query_args = dict(
                tenant_id=store_a,
                case_id=case_unconverted,
                order_id=None,
                business_key="cost:a:query-locked",
                request_hash="c" * 64,
                cost_kind="QUERY",
                outcome="UNCONVERTED",
                cost_status="INCOMPLETE",
                manual_remediation=False,
                quantity="1",
                unit="query",
                amount_minor_units=None,
                currency=None,
                currency_scale_ref=None,
                provider_usage_ref="prov:a:query:locked",
                occurred_at=occurred_at,
                evidence={"synthetic": True},
            )
            billing_repository.record_operational_cost(ctx.conn, cost_id=_uid(), **model_args)
            billing_repository.record_operational_cost(ctx.conn, cost_id=_uid(), **human_args)
            billing_repository.record_operational_cost(ctx.conn, cost_id=_uid(), **query_args)

        scope_b = write_session.switch(store_b)
        with write_session.command(scope_b) as ctx:
            tx_b_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            day_b = tx_b_now.astimezone(timezone.utc).date()
            next_day_b = day_b + timedelta(days=1)
            case_b = _create_case(ctx.conn, tenant_id=store_b, case_id=_uid(), archive=True)
            billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_b,
                cost_id=_uid(),
                case_id=case_b,
                order_id=None,
                business_key="cost:b:control",
                request_hash="d" * 64,
                cost_kind="MESSAGE",
                outcome="UNCONVERTED",
                cost_status="ACTUAL",
                manual_remediation=False,
                quantity="1",
                unit="message",
                amount_minor_units=20,
                currency="JPY",
                currency_scale_ref=_JPY_SCALE,
                provider_usage_ref="prov:b:control",
                occurred_at=tx_b_now.astimezone(timezone.utc).isoformat(),
                evidence={"synthetic": True},
            )
    finally:
        conn_write.close()

    conn_check, check_session = _open_session(billing_stores)
    try:
        as_of = max(next_day_utc, datetime.combine(next_day_b, time.min, timezone.utc))
        scope_a = check_session.switch(store_a)
        before_a = _capture_snapshot(
            check_session,
            scope_a,
            store_id=store_a,
            case_id=case_a,
            boundaries=(day, next_day),
            as_of=as_of,
        )
        scope_b = check_session.switch(store_b)
        before_b = _capture_snapshot(
            check_session,
            scope_b,
            store_id=store_b,
            case_id=case_b,
            boundaries=(day_b, next_day_b),
            as_of=as_of,
        )

        # Rekeying any provider_usage_ref (ACTUAL order-linked, ACTUAL non-order, INCOMPLETE non-order) must fail.
        scope_a = check_session.switch(store_a)
        for base_args, new_key in (
            (model_args, "cost:a:model-rekeyed"),
            (human_args, "cost:a:human-rekeyed"),
            (query_args, "cost:a:query-rekeyed"),
        ):
            with pytest.raises(IdempotencyConflict, match="another business key"):
                with check_session.command(scope_a) as ctx:
                    billing_repository.record_operational_cost(
                        ctx.conn,
                        cost_id=_uid(),
                        **(base_args | {"business_key": new_key}),
                    )

        # Replaying a business fee key with altered charge amount must fail.
        with pytest.raises(IdempotencyConflict):
            with check_session.command(scope_a) as ctx:
                billing_repository.record_business_fee(
                    ctx.conn,
                    tenant_id=store_a,
                    fee_id=_uid(),
                    contract_version_id=fee_a["contract_version_id"],
                    business_key=fee_a["business_key"],
                    request_hash=fee_a["request_hash"],
                    usage_kind=fee_a["usage_kind"],
                    usage_quantity=fee_a["usage_quantity"],
                    unit=fee_a["unit"],
                    amount_minor_units=26,
                    currency=fee_a["currency"],
                    currency_scale_ref=fee_a["currency_scale_ref"],
                    occurred_at=fee_a["occurred_at"].isoformat(),
                    evidence=fee_a["evidence"],
                )

        # Cross-tenant references must be rejected by repository check (with order_id) and FK (without order_id).
        scope_b = check_session.switch(store_b)
        with pytest.raises(RepositoryError, match="same case"):
            with check_session.command(scope_b) as ctx:
                billing_repository.record_operational_cost(
                    ctx.conn,
                    tenant_id=store_b,
                    cost_id=_uid(),
                    case_id=case_a,
                    order_id=order_a,
                    business_key="cost:b:cross-order",
                    request_hash="e" * 64,
                    cost_kind="MODEL",
                    outcome="FAILED",
                    cost_status="ACTUAL",
                    manual_remediation=False,
                    quantity="1",
                    unit="token",
                    amount_minor_units=5,
                    currency="JPY",
                    currency_scale_ref=_JPY_SCALE,
                    provider_usage_ref="prov:b:cross-order",
                    occurred_at=occurred_at,
                    evidence={"synthetic": True},
                )
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            with check_session.command(scope_b) as ctx:
                billing_repository.record_operational_cost(
                    ctx.conn,
                    tenant_id=store_b,
                    cost_id=_uid(),
                    case_id=case_a,
                    order_id=None,
                    business_key="cost:b:cross-case",
                    request_hash="f" * 64,
                    cost_kind="HUMAN",
                    outcome="FAILED",
                    cost_status="ACTUAL",
                    manual_remediation=True,
                    quantity="1",
                    unit="minute",
                    amount_minor_units=5,
                    currency="JPY",
                    currency_scale_ref=_JPY_SCALE,
                    provider_usage_ref="prov:b:cross-case",
                    occurred_at=occurred_at,
                    evidence={"synthetic": True},
                )

        # All persisted billing rows, read_details, and improvement snapshots remain unchanged.
        after_b = _capture_snapshot(
            check_session,
            scope_b,
            store_id=store_b,
            case_id=case_b,
            boundaries=(day_b, next_day_b),
            as_of=as_of,
        )
        scope_a = check_session.switch(store_a)
        after_a = _capture_snapshot(
            check_session,
            scope_a,
            store_id=store_a,
            case_id=case_a,
            boundaries=(day, next_day),
            as_of=as_of,
        )
        assert after_a == before_a
        assert after_b == before_b
    finally:
        conn_check.close()


def test_cross_period_unpriced_finalization_and_non_order_costs_without_adding_orders(billing_stores):
    store_a = billing_stores["store_a"]

    conn_p1, session_p1 = _open_session(billing_stores)
    try:
        scope_p1 = session_p1.switch(store_a)
        with session_p1.command(scope_p1) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            occurred_at = tx_now.astimezone(timezone.utc).isoformat()
            day = tx_now.astimezone(timezone.utc).date()
            next_day = day + timedelta(days=1)
            after_next_day = day + timedelta(days=2)
            next_day_utc = datetime.combine(next_day, time.min, timezone.utc)
            after_next_day_utc = datetime.combine(after_next_day, time.min, timezone.utc)
            effective_at = datetime.combine(day - timedelta(days=1), time.min, timezone.utc).isoformat()

            case_converted = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), archive=True)
            case_unconverted = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), case_type="INQUIRY")
            work_auto = _create_completed_work(
                ctx.conn, tenant_id=store_a, case_id=case_converted, occurred_at=occurred_at
            )
            order_a = _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_converted,
                currency="TWD",
                scale=_TWD_SCALE,
                captured=1000,
                created_at=occurred_at,
            )
            _create_contract(
                ctx.conn,
                tenant_id=store_a,
                currency="TWD",
                scale=_TWD_SCALE,
                effective_at=effective_at,
                work_rate=25,
            )
            fee_a = charge_result(
                ctx.conn,
                contract_id=_CONTRACT_ID,
                kind="WORK_COMPLETED",
                source_id=work_auto,
            )
            billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_a,
                cost_id=_uid(),
                case_id=case_converted,
                order_id=order_a,
                business_key="cost:a:p1-model",
                request_hash="1" * 64,
                cost_kind="MODEL",
                outcome="SUCCEEDED",
                cost_status="ACTUAL",
                manual_remediation=False,
                quantity="5",
                unit="token",
                amount_minor_units=12,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:a:p1-model",
                occurred_at=occurred_at,
                evidence={"synthetic": True},
            )
            billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_a,
                cost_id=_uid(),
                case_id=case_unconverted,
                order_id=None,
                business_key="cost:a:p1-human",
                request_hash="2" * 64,
                cost_kind="HUMAN",
                outcome="UNCONVERTED",
                cost_status="ACTUAL",
                manual_remediation=True,
                quantity="10",
                unit="minute",
                amount_minor_units=50,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:a:p1-human",
                occurred_at=occurred_at,
                evidence={"synthetic": True},
            )
            late_query_base = dict(
                tenant_id=store_a,
                case_id=case_unconverted,
                order_id=None,
                business_key="cost:a:late-query",
                request_hash="3" * 64,
                cost_kind="QUERY",
                outcome="UNCONVERTED",
                manual_remediation=False,
                quantity="1",
                unit="query",
                provider_usage_ref="prov:a:late-query:1",
                evidence={"synthetic": True},
            )
            incomplete = billing_repository.record_operational_cost(
                ctx.conn,
                cost_id=_uid(),
                cost_status="INCOMPLETE",
                amount_minor_units=None,
                currency=None,
                currency_scale_ref=None,
                occurred_at=occurred_at,
                **late_query_base,
            )
    finally:
        conn_p1.close()

    # Reconnect for period 2: finalize the unpriced row, replay it, and test rekey conflict.
    conn_p2, session_p2 = _open_session(billing_stores)
    try:
        scope_p2 = session_p2.switch(store_a)
        final_args = dict(
            late_query_base,
            cost_status="ACTUAL",
            amount_minor_units=9,
            currency="TWD",
            currency_scale_ref=_TWD_SCALE,
            occurred_at=next_day_utc.isoformat(),
        )
        with session_p2.command(scope_p2) as ctx:
            final = billing_repository.record_operational_cost(
                ctx.conn, cost_id=_uid(), **final_args
            )
        assert final["business_key"] == "cost:a:late-query:final"
        assert final["supersedes_cost_id"] == incomplete["id"]

        with session_p2.command(scope_p2) as ctx:
            assert (
                billing_repository.record_operational_cost(
                    ctx.conn, cost_id=_uid(), **final_args
                )
                == final
            )

        with pytest.raises(IdempotencyConflict, match="another business key"):
            with session_p2.command(scope_p2) as ctx:
                billing_repository.record_operational_cost(
                    ctx.conn,
                    cost_id=_uid(),
                    **(final_args | {"business_key": "cost:a:late-query-rekeyed"}),
                )

        details_p1 = read_details(session_p2, scope_p2, before=next_day_utc)
        assert details_p1["missing_count"] == 1
        assert details_p1["missing_ids"] == [incomplete["id"]]
        assert len(details_p1["fees"]) == 1
        assert details_p1["fees"][0]["id"] == fee_a["id"]
        assert details_p1["fees"][0]["amount_minor_units"] == "25"

        details_p2 = read_details(session_p2, scope_p2, before=after_next_day_utc)
        assert details_p2["missing_count"] == 0
        assert details_p2["missing_ids"] == []
        assert len(details_p2["fees"]) == 1
        assert details_p2["fees"][0]["id"] == fee_a["id"]
        assert details_p2["fees"][0]["amount_minor_units"] == "25"
        twd_metrics = details_p2["groups"][0]["metrics"]
        assert twd_metrics["QUERY"]["amount_minor_units"] == "9"
        assert twd_metrics["QUERY"]["supersedes"] == {final["id"]: incomplete["id"]}

        snap_p2 = _capture_snapshot(
            session_p2,
            scope_p2,
            store_id=store_a,
            case_id=case_converted,
            boundaries=(day, next_day, after_next_day),
            as_of=after_next_day_utc,
        )
        p1_rows, p2_rows = snap_p2["periods"]

        p1_twd = next(
            r for r in p1_rows
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert p1_twd["denominator"] == {"value": 1, "unit": "orders"}
        assert p1_twd["numerator"]["known_cost"] == 62  # 12 model + 50 human; business fee 25 excluded
        assert p1_twd["numerator"]["value"] == 938
        assert p1_twd["coverage"]["missing_costs"] == {"non_order_currency_unknown": 1}
        assert p1_twd["coverage"]["unpriced_non_order_cost_source_ids"] == [incomplete["id"]]
        assert p1_twd["coverage"]["complete"] is False

        p1_unknown = next(
            r for r in p1_rows
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] is None
        )
        assert p1_unknown["denominator"] == {"value": 0, "unit": "orders"}
        assert p1_unknown["numerator"]["value"] is None
        assert p1_unknown["coverage"]["missing_costs"] == {"query": 1}

        p2_twd = next(
            r for r in p2_rows
            if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
        )
        assert p2_twd["denominator"] == {"value": 0, "unit": "orders"}
        assert p2_twd["numerator"]["known_cost"] == 9
        assert p2_twd["numerator"]["value"] is None
        assert p2_twd["coverage"]["non_order_cost_source_ids"] == [final["id"]]
        assert p2_twd["coverage"]["non_order_cost_corrections"] == [
            {"id": final["id"], "supersedes_cost_id": incomplete["id"]}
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
                "amount_minor_units": 12,
                "record_count": 1,
            },
            {
                "outcome": "UNCONVERTED",
                "cost_status": "ACTUAL",
                "currency": "TWD",
                "currency_scale_ref": _TWD_SCALE,
                "amount_minor_units": 50,
                "record_count": 1,
            },
            {
                "outcome": "UNCONVERTED",
                "cost_status": "INCOMPLETE",
                "currency": None,
                "currency_scale_ref": None,
                "amount_minor_units": None,
                "record_count": 1,
            },
        ]
        assert summary_p2["by_outcome"] == [
            {
                "outcome": "UNCONVERTED",
                "cost_status": "ACTUAL",
                "currency": "TWD",
                "currency_scale_ref": _TWD_SCALE,
                "amount_minor_units": 9,
                "record_count": 1,
            }
        ]
    finally:
        conn_p2.close()
