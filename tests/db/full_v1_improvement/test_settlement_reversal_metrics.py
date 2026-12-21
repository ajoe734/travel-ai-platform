"""PostgreSQL settlement reversal replay and cross-period commission tests.

Task: ``FV1-IMPROVEMENT-COST-DEV-5`` (synthetic data only).
Runs against the real migrated schema (``0001``--``0015``),
``services/organization/install.sql``, ``app_role`` RLS policies, and
``StoreSession``.  Parent task ``FV1-IMPROVEMENT-COST`` retains live
text/voice channel integration, real providers, and external acceptance; the
verified PostgreSQL run receipt from this suite maps back to
``cost_replay`` and ``metric_provenance``.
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
    refund_repository,
)
from db.repository.errors import IdempotencyConflict, RepositoryError
from services.billing.export import export_json, read_details
from services.billing.results import digest
from services.insights import (
    build_four_axis_overview,
    build_store_sources,
    build_store_sources_for_context,
)
from services.insights.improvement_metrics import calculate_periods
from services.organization.context import StoreSession

_TWD_SCALE = "iso4217-minor-unit-2"
_JPY_SCALE = "iso4217-JPY"
_USD_SCALE = "iso4217-minor-unit-2"
_CONTRACT_ID = "channel-settlement-plan"
_SOURCE_VERSION = "pg-settlement-reversal-v1"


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
def settlement_stores(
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
            (org, "Synthetic Settlement Reversal Org"),
        )
        for store_id, label in ((store_a, "store-a"), (store_b, "store-b")):
            admin.execute(
                "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                (store_id, f"settlement-reversal-{label}-{store_id}", org),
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


def _create_order_chain(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    case_id: str,
    currency: str,
    scale: str,
    captured: int,
    created_at: str,
) -> dict[str, str]:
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
                refunded_amount_minor_units, reserved_amount_minor_units, created_at)
           VALUES (%s, %s, %s, 'psp-main', 'MOCK', %s, %s, %s, 0, 0, %s)""",
        (tenant_id, payment_id, order_id, currency, scale, captured, created_at),
    )
    return {"quote_id": quote_id, "order_id": order_id, "payment_id": payment_id}


def _create_contract(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    currency: str,
    scale: str,
    effective_at: str,
    contract_id: str = _CONTRACT_ID,
) -> dict:
    terms = {
        "settlement_bps": {
            "CHANNEL_CUSTOMER": {
                "PLATFORM_REVENUE": 1200,
                "CHANNEL_COMMISSION": 1000,
            }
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


def _record_channel_commission(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    order_id: str,
    contract_version_id: str,
    amount: int,
    currency: str,
    scale: str,
    occurred_at: str,
    business_key: str | None = None,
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
        business_key=business_key or f"comm:{order_id}",
        amount_minor_units=amount,
        currency=currency,
        currency_scale_ref=scale,
        basis={"order": order_id},
        occurred_at=occurred_at,
    )


def _succeed_refund(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    payment_id: str,
    amount: int,
    currency: str,
    scale: str,
    business_key: str,
) -> dict:
    refund_id = _uid()
    refund_repository.reserve_refund(
        conn,
        tenant_id=tenant_id,
        payment_id=payment_id,
        refund_id=refund_id,
        business_key=business_key,
        amount_minor_units=amount,
        currency=currency,
        currency_scale_ref=scale,
    )
    refund_repository.mark_refund_succeeded(
        conn,
        tenant_id=tenant_id,
        refund_id=refund_id,
        provider_refund_id=f"synthetic-refund-{refund_id}",
        source_revision="v1",
        evidence={"formal_status": "SUCCEEDED"},
    )
    row = conn.execute(
        """SELECT id::text, state, amount_minor_units, provider_refund_id, updated_at
           FROM refund
           WHERE tenant_id = %s AND id = %s""",
        (tenant_id, refund_id),
    ).fetchone()
    assert row is not None and row[1] == "SUCCEEDED"
    return {
        "id": row[0],
        "state": row[1],
        "amount_minor_units": row[2],
        "provider_refund_id": row[3],
        "updated_at": row[4].astimezone(timezone.utc),
    }


def _raw_ledger_state(session: StoreSession, scope) -> dict[str, list[tuple]]:
    # Intentionally omit WHERE tenant_id=... so app_role RLS enforces visibility.
    with session.command(scope) as ctx:
        settlements = ctx.conn.execute(
            """SELECT tenant_id::text, id::text, order_id::text, refund_id::text,
                      reversal_of::text, entry_kind, business_key, amount_minor_units,
                      currency, currency_scale_ref, occurred_at
               FROM settlement_entry
               ORDER BY occurred_at, id"""
        ).fetchall()
        refunds = ctx.conn.execute(
            """SELECT tenant_id::text, id::text, payment_id::text, business_key,
                      state, amount_minor_units, currency, currency_scale_ref
               FROM refund
               ORDER BY business_key, id"""
        ).fetchall()
        payments = ctx.conn.execute(
            """SELECT tenant_id::text, id::text, order_id::text,
                      captured_amount_minor_units, refunded_amount_minor_units,
                      reserved_amount_minor_units
               FROM payment
               ORDER BY order_id, id"""
        ).fetchall()
    return {"settlements": settlements, "refunds": refunds, "payments": payments}


def _capture_snapshot(
    session: StoreSession,
    scope,
    *,
    store_id: str,
    case_id: str,
    boundaries: tuple,
    as_of: datetime,
) -> dict:
    # read_details/export_json open their own StoreSession transaction and require an IDLE connection.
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
            include_kinds=("order",),
        )
        sources_ctx = build_store_sources_for_context(
            ctx,
            timezone="UTC",
            as_of=as_of_iso,
            version=_SOURCE_VERSION,
            include_kinds=("order",),
        )
        assert sources_ctx == sources

    periods = calculate_periods(
        sources,
        tenant_id=store_id,
        store_id=store_id,
        case_id=case_id,
        boundaries=boundaries,
        minimum_sample=1,
    )
    overviews = [build_four_axis_overview(period) for period in periods]
    raw = _raw_ledger_state(session, scope)
    return {
        "raw": raw,
        "details": details,
        "sources": sources,
        "periods": periods,
        "overviews": overviews,
    }


def _find_metric(period_rows: list[dict], metric_key: str, currency: str | None) -> dict:
    return next(
        row
        for row in period_rows
        if row["metric_key"] == metric_key and row["numerator"]["currency"] == currency
    )


def test_partial_settlement_reversal_committed_replay_and_metrics_consistency(settlement_stores):
    store_a = settlement_stores["store_a"]
    store_b = settlement_stores["store_b"]

    conn_write, write_session = _open_session(settlement_stores)
    try:
        scope_a = write_session.switch(store_a)
        with write_session.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            partial_at = tx_now.astimezone(timezone.utc)
            day = partial_at.date()
            prev_day = day - timedelta(days=1)
            next_day = day + timedelta(days=1)
            p1_cutoff = datetime.combine(next_day, time.min, timezone.utc)
            effective_at = datetime.combine(prev_day, time.min, timezone.utc).isoformat()
            sale_at = datetime.combine(day, time.min, timezone.utc).isoformat()

            case_a = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), archive=True)
            chain_a = _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_a,
                currency="TWD",
                scale=_TWD_SCALE,
                captured=1000,
                created_at=sale_at,
            )
            contract_a = _create_contract(
                ctx.conn,
                tenant_id=store_a,
                currency="TWD",
                scale=_TWD_SCALE,
                effective_at=effective_at,
            )
            comm_a = _record_channel_commission(
                ctx.conn,
                tenant_id=store_a,
                order_id=chain_a["order_id"],
                contract_version_id=contract_a["id"],
                amount=100,
                currency="TWD",
                scale=_TWD_SCALE,
                occurred_at=sale_at,
            )
            refund_a1 = _uid()
            refund_repository.reserve_refund(
                ctx.conn,
                tenant_id=store_a,
                payment_id=chain_a["payment_id"],
                refund_id=refund_a1,
                business_key="refund:shared:partial",
                amount_minor_units=400,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
            )

        # A RESERVED refund without formal succeeded evidence must be rejected before reversal.
        with pytest.raises(RepositoryError, match="requires a succeeded refund"):
            with write_session.command(scope_a) as ctx:
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    tenant_id=store_a,
                    reversal_id=_uid(),
                    refund_id=refund_a1,
                    original_entry_id=comm_a["id"],
                    business_key="adjust:shared:partial",
                    amount_minor_units=40,
                    basis={"refund": refund_a1, "stage": "partial"},
                    occurred_at=partial_at.isoformat(),
                )

        with write_session.command(scope_a) as ctx:
            refund_repository.mark_refund_succeeded(
                ctx.conn,
                tenant_id=store_a,
                refund_id=refund_a1,
                provider_refund_id=f"synthetic-refund-{refund_a1}",
                source_revision="v1",
                evidence={"formal_status": "SUCCEEDED"},
            )
            rev_args_a1 = dict(
                tenant_id=store_a,
                refund_id=refund_a1,
                original_entry_id=comm_a["id"],
                business_key="adjust:shared:partial",
                amount_minor_units=40,
                basis={"refund": refund_a1, "stage": "partial"},
                occurred_at=partial_at.isoformat(),
            )
            rev_a1 = billing_repository.record_settlement_reversal(
                ctx.conn,
                reversal_id=_uid(),
                **rev_args_a1,
            )

        # Store B (JPY) shares identical business keys with Store A in its own committed transaction.
        scope_b = write_session.switch(store_b)
        with write_session.command(scope_b) as ctx:
            tx_b_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            partial_b_at = tx_b_now.astimezone(timezone.utc)
            day_b = partial_b_at.date()
            next_day_b = day_b + timedelta(days=1)
            p1_cutoff_b = datetime.combine(next_day_b, time.min, timezone.utc)
            effective_b = datetime.combine(day_b - timedelta(days=1), time.min, timezone.utc).isoformat()
            sale_b_at = datetime.combine(day_b, time.min, timezone.utc).isoformat()

            case_b = _create_case(ctx.conn, tenant_id=store_b, case_id=_uid(), archive=True)
            chain_b = _create_order_chain(
                ctx.conn,
                tenant_id=store_b,
                case_id=case_b,
                currency="JPY",
                scale=_JPY_SCALE,
                captured=5000,
                created_at=sale_b_at,
            )
            contract_b = _create_contract(
                ctx.conn,
                tenant_id=store_b,
                currency="JPY",
                scale=_JPY_SCALE,
                effective_at=effective_b,
            )
            comm_b = _record_channel_commission(
                ctx.conn,
                tenant_id=store_b,
                order_id=chain_b["order_id"],
                contract_version_id=contract_b["id"],
                amount=500,
                currency="JPY",
                scale=_JPY_SCALE,
                occurred_at=sale_b_at,
            )
            refund_b1 = _succeed_refund(
                ctx.conn,
                tenant_id=store_b,
                payment_id=chain_b["payment_id"],
                amount=1500,
                currency="JPY",
                scale=_JPY_SCALE,
                business_key="refund:shared:partial",
            )
            rev_b1 = billing_repository.record_settlement_reversal(
                ctx.conn,
                tenant_id=store_b,
                reversal_id=_uid(),
                refund_id=refund_b1["id"],
                original_entry_id=comm_b["id"],
                business_key="adjust:shared:partial",
                amount_minor_units=150,
                basis={"refund": refund_b1["id"], "stage": "partial"},
                occurred_at=partial_b_at.isoformat(),
            )
    finally:
        conn_write.close()

    # Reconnect in a fresh StoreSession, verify baseline snapshot, replay, and compare.
    conn_replay, replay_session = _open_session(settlement_stores)
    try:
        scope_a = replay_session.switch(store_a)
        boundaries_a = (prev_day, day, next_day)
        before_a = _capture_snapshot(
            replay_session,
            scope_a,
            store_id=store_a,
            case_id=case_a,
            boundaries=boundaries_a,
            as_of=p1_cutoff,
        )

        # Verify raw ledger, payment counters, formal billing export, source builder, and metrics.
        raw_settlements = before_a["raw"]["settlements"]
        assert len(raw_settlements) == 2
        assert sum(row[7] for row in raw_settlements) == 60
        assert [(row[1], row[3], row[4], row[7]) for row in raw_settlements] == [
            (comm_a["id"], None, None, 100),
            (rev_a1["id"], refund_a1, comm_a["id"], -40),
        ]
        assert before_a["raw"]["payments"] == [
            (store_a, chain_a["payment_id"], chain_a["order_id"], 1000, 400, 0)
        ]

        twd_group, = before_a["details"]["groups"]
        assert (twd_group["currency"], twd_group["currency_scale_ref"]) == ("TWD", _TWD_SCALE)
        comm_metric = twd_group["metrics"]["CHANNEL_COMMISSION"]
        assert comm_metric["amount_minor_units"] == "60"
        assert comm_metric["source_ids"] == sorted([comm_a["id"], rev_a1["id"]])
        assert comm_metric["reversals"] == [
            {
                "id": rev_a1["id"],
                "reversal_of": comm_a["id"],
                "refund_id": refund_a1,
                "occurred_at": partial_at.isoformat(),
                "original_occurred_at": sale_at,
                "amount_minor_units": "-40",
            }
        ]

        order_row, = before_a["sources"][0].rows
        assert order_row.verified_order_id == chain_a["order_id"]
        assert order_row.revenue == 1000
        assert order_row.refund == 400
        assert order_row.costs == {"commission": 60}
        assert order_row.missing_costs == ()

        p0_rows, p1_rows = before_a["periods"]
        p0_rev = _find_metric(p0_rows, "refund_adjusted_revenue", None)
        assert p0_rev["denominator"] == {"value": 0, "unit": "orders"}
        assert p0_rev["numerator"]["value"] is None

        p1_rev = _find_metric(p1_rows, "refund_adjusted_revenue", "TWD")
        assert p1_rev["numerator"]["revenue"] == 1000
        assert p1_rev["numerator"]["refund"] == 400
        assert p1_rev["numerator"]["value"] == 600
        assert p1_rev["denominator"] == {"value": 1, "unit": "orders"}
        assert p1_rev["coverage"]["complete"] is True

        p1_prof = _find_metric(p1_rows, "known_cost_contribution", "TWD")
        assert p1_prof["numerator"]["known_cost"] == 60
        assert p1_prof["numerator"]["value"] == 540
        assert p1_prof["denominator"] == {"value": 1, "unit": "orders"}
        assert p1_prof["coverage"]["covered"] == 1
        assert p1_prof["coverage"]["missing_costs"] == {}
        assert p1_prof["coverage"]["complete"] is True
        assert p1_prof["coverage"]["partial"] is False

        p1_overview = before_a["overviews"][1]
        assert p1_overview["axes"]["Revenue"]["state"] == "READY"
        assert p1_overview["axes"]["Profit"]["state"] == "READY"
        assert p1_overview["axes"]["Revenue"]["gaps"] == []
        assert p1_overview["axes"]["Profit"]["gaps"] == []

        # Tx A: Replay refund reservation, mark_refund_succeeded, and exact settlement reversal.
        with replay_session.command(scope_a) as ctx:
            replayed_refund = refund_repository.reserve_refund(
                ctx.conn,
                tenant_id=store_a.upper(),
                payment_id=chain_a["payment_id"].replace("-", ""),
                refund_id=_uid(),
                business_key="refund:shared:partial",
                amount_minor_units=400,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
            )
            assert replayed_refund["id"] == refund_a1
            assert replayed_refund["state"] == "SUCCEEDED"
            refund_repository.mark_refund_succeeded(
                ctx.conn,
                tenant_id=store_a,
                refund_id=refund_a1,
                provider_refund_id=f"synthetic-refund-{refund_a1}",
                source_revision="v1",
                evidence={"formal_status": "SUCCEEDED"},
            )
            assert (
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    reversal_id=_uid(),
                    **rev_args_a1,
                )
                == rev_a1
            )

        # Tx B: Replay with uppercase/compact UUID aliases must return the original reversal row.
        with replay_session.command(scope_a) as ctx:
            assert (
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    reversal_id=_uid(),
                    **(
                        rev_args_a1
                        | {
                            "tenant_id": store_a.upper(),
                            "original_entry_id": comm_a["id"].replace("-", ""),
                            "refund_id": refund_a1.upper(),
                        }
                    ),
                )
                == rev_a1
            )

        # Tx C: Conflicting replay under same key or same (original_entry_id, refund_id) must fail.
        with pytest.raises(IdempotencyConflict):
            with replay_session.command(scope_a) as ctx:
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    reversal_id=_uid(),
                    **(rev_args_a1 | {"amount_minor_units": 41}),
                )
        with pytest.raises(IdempotencyConflict, match="already bound to different settlement content"):
            with replay_session.command(scope_a) as ctx:
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    reversal_id=_uid(),
                    **(rev_args_a1 | {"business_key": "adjust:a:alt-key"}),
                )

        # Post-replay snapshot must be byte-for-byte identical: no duplicate deductions or ledger rows.
        after_a = _capture_snapshot(
            replay_session,
            scope_a,
            store_id=store_a,
            case_id=case_a,
            boundaries=boundaries_a,
            as_of=p1_cutoff,
        )
        assert after_a == before_a

        # Store B remains strictly isolated with its own JPY partial reversal metrics.
        scope_b = replay_session.switch(store_b)
        snap_b = _capture_snapshot(
            replay_session,
            scope_b,
            store_id=store_b,
            case_id=case_b,
            boundaries=(day_b, next_day_b),
            as_of=max(p1_cutoff, p1_cutoff_b),
        )
        assert len(snap_b["raw"]["settlements"]) == 2
        assert [(row[1], row[7]) for row in snap_b["raw"]["settlements"]] == [
            (comm_b["id"], 500),
            (rev_b1["id"], -150),
        ]
        rev_b = _find_metric(snap_b["periods"][0], "refund_adjusted_revenue", "JPY")
        assert rev_b["numerator"]["revenue"] == 5000
        assert rev_b["numerator"]["refund"] == 1500
        assert rev_b["numerator"]["value"] == 3500
        prof_b = _find_metric(snap_b["periods"][0], "known_cost_contribution", "JPY")
        assert prof_b["numerator"]["known_cost"] == 350
        assert prof_b["numerator"]["value"] == 3150
        assert prof_b["coverage"]["complete"] is True

        store_a_ids = {case_a, chain_a["order_id"], chain_a["payment_id"], comm_a["id"], refund_a1, rev_a1["id"]}
        serialized_b = json.dumps(snap_b["details"]) + repr(snap_b["periods"])
        assert all(identifier not in serialized_b for identifier in store_a_ids)
        assert "TWD" not in serialized_b
    finally:
        conn_replay.close()


def test_cross_period_remaining_reversal_cutoffs_provenance_and_missing_cost_distinction(settlement_stores):
    store_a = settlement_stores["store_a"]

    conn_p1, session_p1 = _open_session(settlement_stores)
    try:
        scope_p1 = session_p1.switch(store_a)
        with session_p1.command(scope_p1) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            partial_at = tx_now.astimezone(timezone.utc)
            day = partial_at.date()
            next_day = day + timedelta(days=1)
            after_next_day = day + timedelta(days=2)
            p1_cutoff = datetime.combine(next_day, time.min, timezone.utc)
            p2_cutoff = datetime.combine(after_next_day, time.min, timezone.utc)
            effective_at = datetime.combine(day - timedelta(days=1), time.min, timezone.utc).isoformat()
            sale_at = datetime.combine(day, time.min, timezone.utc).isoformat()
            next_period_at = p1_cutoff + timedelta(hours=1)

            case_p1 = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), archive=True)
            chain_p1 = _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_p1,
                currency="TWD",
                scale=_TWD_SCALE,
                captured=1000,
                created_at=sale_at,
            )
            contract_a = _create_contract(
                ctx.conn,
                tenant_id=store_a,
                currency="TWD",
                scale=_TWD_SCALE,
                effective_at=effective_at,
            )
            comm_p1 = _record_channel_commission(
                ctx.conn,
                tenant_id=store_a,
                order_id=chain_p1["order_id"],
                contract_version_id=contract_a["id"],
                amount=100,
                currency="TWD",
                scale=_TWD_SCALE,
                occurred_at=sale_at,
                business_key="comm:p1:order-1",
            )
            refund_1 = _succeed_refund(
                ctx.conn,
                tenant_id=store_a,
                payment_id=chain_p1["payment_id"],
                amount=400,
                currency="TWD",
                scale=_TWD_SCALE,
                business_key="refund:p1:400",
            )
            rev_1 = billing_repository.record_settlement_reversal(
                ctx.conn,
                tenant_id=store_a,
                reversal_id=_uid(),
                refund_id=refund_1["id"],
                original_entry_id=comm_p1["id"],
                business_key="adjust:p1:partial-40",
                amount_minor_units=40,
                basis={"refund": refund_1["id"], "stage": "partial"},
                occurred_at=partial_at.isoformat(),
            )

        snap_p1_initial = _capture_snapshot(
            session_p1,
            scope_p1,
            store_id=store_a,
            case_id=case_p1,
            boundaries=(day, next_day),
            as_of=p1_cutoff,
        )
        init_rev = _find_metric(snap_p1_initial["periods"][0], "refund_adjusted_revenue", "TWD")
        assert init_rev["numerator"]["revenue"] == 1000
        assert init_rev["numerator"]["refund"] == 400
        assert init_rev["numerator"]["value"] == 600
        init_prof = _find_metric(snap_p1_initial["periods"][0], "known_cost_contribution", "TWD")
        assert init_prof["numerator"]["known_cost"] == 60
        assert init_prof["numerator"]["value"] == 540
        assert init_prof["coverage"]["complete"] is True
    finally:
        conn_p1.close()

    # Reconnect for Period 2: record remaining refund/reversal and two uncommissioned channel orders.
    conn_p2, session_p2 = _open_session(settlement_stores)
    try:
        scope_p2 = session_p2.switch(store_a)
        with session_p2.command(scope_p2) as ctx:
            refund_2 = _succeed_refund(
                ctx.conn,
                tenant_id=store_a,
                payment_id=chain_p1["payment_id"],
                amount=600,
                currency="TWD",
                scale=_TWD_SCALE,
                business_key="refund:p2:600",
            )

        # Chronological invariant: reversal cannot precede its original settlement entry.
        with pytest.raises(RepositoryError, match="precedes original settlement entry"):
            with session_p2.command(scope_p2) as ctx:
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    tenant_id=store_a,
                    reversal_id=_uid(),
                    refund_id=refund_2["id"],
                    original_entry_id=comm_p1["id"],
                    business_key="adjust:p2:before-sale",
                    amount_minor_units=60,
                    basis={"refund": refund_2["id"], "stage": "invalid"},
                    occurred_at=(datetime.fromisoformat(sale_at) - timedelta(microseconds=1)).isoformat(),
                )

        rev_args_2 = dict(
            tenant_id=store_a,
            refund_id=refund_2["id"],
            original_entry_id=comm_p1["id"],
            business_key="adjust:p2:remaining-60",
            amount_minor_units=60,
            basis={"refund": refund_2["id"], "stage": "remaining"},
            occurred_at=next_period_at.isoformat(),
        )
        with session_p2.command(scope_p2) as ctx:
            rev_2 = billing_repository.record_settlement_reversal(
                ctx.conn,
                reversal_id=_uid(),
                **rev_args_2,
            )

        # Replay cross-period remaining reversal in a separate committed transaction.
        with session_p2.command(scope_p2) as ctx:
            assert (
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    reversal_id=_uid(),
                    **rev_args_2,
                )
                == rev_2
            )

        # Period 2 channel orders lacking CHANNEL_COMMISSION entries verify missing-cost distinction.
        with session_p2.command(scope_p2) as ctx:
            case_p2_twd = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), archive=True)
            chain_p2_twd = _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_p2_twd,
                currency="TWD",
                scale=_TWD_SCALE,
                captured=500,
                created_at=next_period_at.isoformat(),
            )
            billing_repository.record_order_attribution(
                ctx.conn,
                tenant_id=store_a,
                order_id=chain_p2_twd["order_id"],
                attribution_kind="CHANNEL_CUSTOMER",
                source_channel="OTA",
                source_customer_ref=None,
                evidence={"synthetic": True},
                attributed_at=next_period_at.isoformat(),
            )
            model_p2 = billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_a,
                cost_id=_uid(),
                case_id=case_p2_twd,
                order_id=chain_p2_twd["order_id"],
                business_key="cost:p2:model",
                request_hash="1" * 64,
                cost_kind="MODEL",
                outcome="SUCCEEDED",
                cost_status="ACTUAL",
                manual_remediation=False,
                quantity="10",
                unit="token",
                amount_minor_units=15,
                currency="TWD",
                currency_scale_ref=_TWD_SCALE,
                provider_usage_ref="prov:p2:model:1",
                occurred_at=next_period_at.isoformat(),
                evidence={"synthetic": True},
            )

            case_p2_usd = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), archive=True)
            chain_p2_usd = _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_p2_usd,
                currency="USD",
                scale=_USD_SCALE,
                captured=200,
                created_at=next_period_at.isoformat(),
            )
            billing_repository.record_order_attribution(
                ctx.conn,
                tenant_id=store_a,
                order_id=chain_p2_usd["order_id"],
                attribution_kind="CHANNEL_CUSTOMER",
                source_channel="OTA",
                source_customer_ref=None,
                evidence={"synthetic": True},
                attributed_at=next_period_at.isoformat(),
            )
    finally:
        conn_p2.close()

    # Reconnect and check both Period 1 cutoff and Period 2 cutoff against the real contract.
    conn_verify, verify_session = _open_session(settlement_stores)
    try:
        scope_v = verify_session.switch(store_a)
        boundaries = (day, next_day, after_next_day)

        # Cutoff 1 (next_day 00:00Z): excludes rev_2 and Period 2 orders.
        snap_c1 = _capture_snapshot(
            verify_session,
            scope_v,
            store_id=store_a,
            case_id=case_p1,
            boundaries=boundaries,
            as_of=p1_cutoff,
        )
        c1_group, = snap_c1["details"]["groups"]
        c1_comm = c1_group["metrics"]["CHANNEL_COMMISSION"]
        assert c1_comm["amount_minor_units"] == "60"
        assert c1_comm["source_ids"] == sorted([comm_p1["id"], rev_1["id"]])
        assert c1_comm["reversals"] == [
            {
                "id": rev_1["id"],
                "reversal_of": comm_p1["id"],
                "refund_id": refund_1["id"],
                "occurred_at": partial_at.isoformat(),
                "original_occurred_at": sale_at,
                "amount_minor_units": "-40",
            }
        ]
        c1_order, = snap_c1["sources"][0].rows
        assert c1_order.verified_order_id == chain_p1["order_id"]
        assert c1_order.costs == {"commission": 60}
        # Formal contract: refund rows filter by r.updated_at <= as_of (trigger sets now()),
        # while settlement_entry rows filter by occurred_at <= as_of.
        expected_c1_refund = 400 + (600 if refund_2["updated_at"] <= p1_cutoff else 0)
        c1_p1_rows, c1_p2_rows = snap_c1["periods"]
        c1_p1_rev = _find_metric(c1_p1_rows, "refund_adjusted_revenue", "TWD")
        assert c1_p1_rev["numerator"]["refund"] == expected_c1_refund
        assert c1_p1_rev["numerator"]["value"] == 1000 - expected_c1_refund
        c1_p1_prof = _find_metric(c1_p1_rows, "known_cost_contribution", "TWD")
        assert c1_p1_prof["numerator"]["known_cost"] == 60
        assert c1_p1_prof["numerator"]["value"] == (1000 - expected_c1_refund) - 60
        assert c1_p1_prof["coverage"]["covered"] == 1
        assert c1_p1_prof["coverage"]["missing_costs"] == {}

        c1_p2_rev = _find_metric(c1_p2_rows, "refund_adjusted_revenue", None)
        assert c1_p2_rev["denominator"] == {"value": 0, "unit": "orders"}
        assert c1_p2_rev["numerator"]["value"] is None
        assert c1_p2_rev["coverage"]["stale_sources"] == ["platform:billing"]

        # Cutoff 2 (after_next_day 00:00Z): includes rev_2, preserves full provenance, distinguishes missing costs.
        snap_c2 = _capture_snapshot(
            verify_session,
            scope_v,
            store_id=store_a,
            case_id=case_p1,
            boundaries=boundaries,
            as_of=p2_cutoff,
        )
        c2_twd_group = next(g for g in snap_c2["details"]["groups"] if g["currency"] == "TWD")
        c2_comm = c2_twd_group["metrics"]["CHANNEL_COMMISSION"]
        assert c2_comm["amount_minor_units"] == "0"
        assert c2_comm["source_ids"] == sorted([comm_p1["id"], rev_1["id"], rev_2["id"]])
        # reconcile() emits reversals sorted by UUID id, not occurred_at.
        reversals_by_id = {entry["id"]: entry for entry in c2_comm["reversals"]}
        assert reversals_by_id == {
            rev_1["id"]: {
                "id": rev_1["id"],
                "reversal_of": comm_p1["id"],
                "refund_id": refund_1["id"],
                "occurred_at": partial_at.isoformat(),
                "original_occurred_at": sale_at,
                "amount_minor_units": "-40",
            },
            rev_2["id"]: {
                "id": rev_2["id"],
                "reversal_of": comm_p1["id"],
                "refund_id": refund_2["id"],
                "occurred_at": next_period_at.isoformat(),
                "original_occurred_at": sale_at,
                "amount_minor_units": "-60",
            },
        }

        with verify_session.command(scope_v) as ctx:
            raw_order_rows = insight_repository.read_improvement_order_rows(
                ctx.conn, tenant_id=store_a, as_of=p2_cutoff.isoformat()
            )
        assert {(s["id"], s["reversal_of"], s["amount_minor_units"]) for s in raw_order_rows["settlements"]} == {
            (comm_p1["id"], None, 100),
            (rev_1["id"], comm_p1["id"], -40),
            (rev_2["id"], comm_p1["id"], -60),
        }
        assert {r["id"] for r in raw_order_rows["refunds"]} == {refund_1["id"], refund_2["id"]}
        assert {row.verified_order_id for row in snap_c2["sources"][0].rows} == {
            chain_p1["order_id"],
            chain_p2_twd["order_id"],
            chain_p2_usd["order_id"],
        }
        assert len(snap_c2["sources"][0].rows) == 3

        c2_p1_rows, c2_p2_rows = snap_c2["periods"]
        # Period 1 after full cross-period reversal: net commission 0 is explicit known zero, not missing.
        c2_p1_rev = _find_metric(c2_p1_rows, "refund_adjusted_revenue", "TWD")
        assert c2_p1_rev["numerator"]["revenue"] == 1000
        assert c2_p1_rev["numerator"]["refund"] == 1000
        assert c2_p1_rev["numerator"]["value"] == 0
        assert c2_p1_rev["denominator"] == {"value": 1, "unit": "orders"}
        assert c2_p1_rev["coverage"]["complete"] is True

        c2_p1_prof = _find_metric(c2_p1_rows, "known_cost_contribution", "TWD")
        assert c2_p1_prof["numerator"]["known_cost"] == 0
        assert c2_p1_prof["numerator"]["value"] == 0
        assert c2_p1_prof["denominator"] == {"value": 1, "unit": "orders"}
        assert c2_p1_prof["coverage"]["covered"] == 1
        assert c2_p1_prof["coverage"]["missing_costs"] == {}
        assert c2_p1_prof["coverage"]["complete"] is True
        assert c2_p1_prof["coverage"]["partial"] is False

        p1_overview = snap_c2["overviews"][0]
        assert p1_overview["axes"]["Revenue"]["state"] == "READY"
        assert p1_overview["axes"]["Profit"]["state"] == "READY"
        assert p1_overview["axes"]["Profit"]["gaps"] == []

        # Period 2 TWD: known MODEL cost 15 recorded while CHANNEL_COMMISSION is missing.
        c2_p2_rev_twd = _find_metric(c2_p2_rows, "refund_adjusted_revenue", "TWD")
        assert c2_p2_rev_twd["numerator"]["revenue"] == 500
        assert c2_p2_rev_twd["numerator"]["refund"] == 0
        assert c2_p2_rev_twd["numerator"]["value"] == 500
        assert c2_p2_rev_twd["denominator"] == {"value": 1, "unit": "orders"}
        assert c2_p2_rev_twd["coverage"]["complete"] is True

        c2_p2_prof_twd = _find_metric(c2_p2_rows, "known_cost_contribution", "TWD")
        assert c2_p2_prof_twd["numerator"]["known_cost"] == 15
        assert c2_p2_prof_twd["numerator"]["value"] == 485
        assert c2_p2_prof_twd["denominator"] == {"value": 1, "unit": "orders"}
        assert c2_p2_prof_twd["coverage"]["covered"] == 0
        assert c2_p2_prof_twd["coverage"]["missing_costs"] == {"commission": 1}
        assert c2_p2_prof_twd["coverage"]["order_cost_source_ids"] == [model_p2["id"]]
        assert c2_p2_prof_twd["coverage"]["complete"] is False
        assert c2_p2_prof_twd["coverage"]["partial"] is True

        # Period 2 USD: no operational cost and missing CHANNEL_COMMISSION -> known_cost/value remain None.
        c2_p2_rev_usd = _find_metric(c2_p2_rows, "refund_adjusted_revenue", "USD")
        assert c2_p2_rev_usd["numerator"]["revenue"] == 200
        assert c2_p2_rev_usd["numerator"]["refund"] == 0
        assert c2_p2_rev_usd["numerator"]["value"] == 200
        assert c2_p2_rev_usd["denominator"] == {"value": 1, "unit": "orders"}
        assert c2_p2_rev_usd["coverage"]["complete"] is True

        c2_p2_prof_usd = _find_metric(c2_p2_rows, "known_cost_contribution", "USD")
        assert c2_p2_prof_usd["numerator"]["known_cost"] is None
        assert c2_p2_prof_usd["numerator"]["value"] is None
        assert c2_p2_prof_usd["denominator"] == {"value": 1, "unit": "orders"}
        assert c2_p2_prof_usd["coverage"]["covered"] == 0
        assert c2_p2_prof_usd["coverage"]["missing_costs"] == {"commission": 1}
        assert c2_p2_prof_usd["coverage"]["complete"] is False
        assert c2_p2_prof_usd["coverage"]["partial"] is True

        p2_overview = snap_c2["overviews"][1]
        assert p2_overview["axes"]["Revenue"]["state"] == "READY"
        assert p2_overview["axes"]["Profit"]["state"] == "PARTIAL"
        assert any(
            gap["code"] == "MISSING_COSTS" and gap["missing_costs"] == {"commission": 1}
            for gap in p2_overview["axes"]["Profit"]["gaps"]
        )
    finally:
        conn_verify.close()


def test_over_reversal_and_cross_tenant_references_preserve_ledgers_and_snapshots(settlement_stores):
    store_a = settlement_stores["store_a"]
    store_b = settlement_stores["store_b"]

    conn_write, write_session = _open_session(settlement_stores)
    try:
        scope_a = write_session.switch(store_a)
        with write_session.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            partial_at = tx_now.astimezone(timezone.utc)
            day = partial_at.date()
            next_day = day + timedelta(days=1)
            after_next_day = day + timedelta(days=2)
            p1_cutoff = datetime.combine(next_day, time.min, timezone.utc)
            p2_cutoff = datetime.combine(after_next_day, time.min, timezone.utc)
            effective_at = datetime.combine(day - timedelta(days=1), time.min, timezone.utc).isoformat()
            sale_at = datetime.combine(day, time.min, timezone.utc).isoformat()
            next_period_at = p1_cutoff + timedelta(hours=1)

            case_a = _create_case(ctx.conn, tenant_id=store_a, case_id=_uid(), archive=True)
            chain_a = _create_order_chain(
                ctx.conn,
                tenant_id=store_a,
                case_id=case_a,
                currency="TWD",
                scale=_TWD_SCALE,
                captured=1000,
                created_at=sale_at,
            )
            contract_a = _create_contract(
                ctx.conn,
                tenant_id=store_a,
                currency="TWD",
                scale=_TWD_SCALE,
                effective_at=effective_at,
            )
            comm_a = _record_channel_commission(
                ctx.conn,
                tenant_id=store_a,
                order_id=chain_a["order_id"],
                contract_version_id=contract_a["id"],
                amount=100,
                currency="TWD",
                scale=_TWD_SCALE,
                occurred_at=sale_at,
            )
            refund_a1 = _succeed_refund(
                ctx.conn,
                tenant_id=store_a,
                payment_id=chain_a["payment_id"],
                amount=400,
                currency="TWD",
                scale=_TWD_SCALE,
                business_key="refund:a:400",
            )
            billing_repository.record_settlement_reversal(
                ctx.conn,
                tenant_id=store_a,
                reversal_id=_uid(),
                refund_id=refund_a1["id"],
                original_entry_id=comm_a["id"],
                business_key="adjust:a:partial-40",
                amount_minor_units=40,
                basis={"refund": refund_a1["id"], "stage": "partial"},
                occurred_at=partial_at.isoformat(),
            )
            # Succeeded 600 refund keeps payment balance sufficient so settlement over-reversal guard triggers.
            refund_a2 = _succeed_refund(
                ctx.conn,
                tenant_id=store_a,
                payment_id=chain_a["payment_id"],
                amount=600,
                currency="TWD",
                scale=_TWD_SCALE,
                business_key="refund:a:600",
            )

        scope_b = write_session.switch(store_b)
        with write_session.command(scope_b) as ctx:
            case_b = _create_case(ctx.conn, tenant_id=store_b, case_id=_uid(), archive=True)
            chain_b = _create_order_chain(
                ctx.conn,
                tenant_id=store_b,
                case_id=case_b,
                currency="JPY",
                scale=_JPY_SCALE,
                captured=5000,
                created_at=sale_at,
            )
            contract_b = _create_contract(
                ctx.conn,
                tenant_id=store_b,
                currency="JPY",
                scale=_JPY_SCALE,
                effective_at=effective_at,
            )
            comm_b = _record_channel_commission(
                ctx.conn,
                tenant_id=store_b,
                order_id=chain_b["order_id"],
                contract_version_id=contract_b["id"],
                amount=500,
                currency="JPY",
                scale=_JPY_SCALE,
                occurred_at=sale_at,
            )
            refund_b1 = _succeed_refund(
                ctx.conn,
                tenant_id=store_b,
                payment_id=chain_b["payment_id"],
                amount=1500,
                currency="JPY",
                scale=_JPY_SCALE,
                business_key="refund:b:1500",
            )
            rev_b1 = billing_repository.record_settlement_reversal(
                ctx.conn,
                tenant_id=store_b,
                reversal_id=_uid(),
                refund_id=refund_b1["id"],
                original_entry_id=comm_b["id"],
                business_key="adjust:b:partial-150",
                amount_minor_units=150,
                basis={"refund": refund_b1["id"], "stage": "partial"},
                occurred_at=partial_at.isoformat(),
            )
            refund_b2 = _succeed_refund(
                ctx.conn,
                tenant_id=store_b,
                payment_id=chain_b["payment_id"],
                amount=2000,
                currency="JPY",
                scale=_JPY_SCALE,
                business_key="refund:b:2000",
            )
    finally:
        conn_write.close()

    conn_check, check_session = _open_session(settlement_stores)
    try:
        boundaries = (day, next_day, after_next_day)
        scope_a = check_session.switch(store_a)
        before_a = _capture_snapshot(
            check_session,
            scope_a,
            store_id=store_a,
            case_id=case_a,
            boundaries=boundaries,
            as_of=p2_cutoff,
        )
        scope_b = check_session.switch(store_b)
        before_b = _capture_snapshot(
            check_session,
            scope_b,
            store_id=store_b,
            case_id=case_b,
            boundaries=boundaries,
            as_of=p2_cutoff,
        )

        # 1. Over-reversal on Store A (61 > remaining 60) must be rejected.
        scope_a = check_session.switch(store_a)
        with pytest.raises(RepositoryError, match="exceed the original entry amount"):
            with check_session.command(scope_a) as ctx:
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    tenant_id=store_a,
                    reversal_id=_uid(),
                    refund_id=refund_a2["id"],
                    original_entry_id=comm_a["id"],
                    business_key="adjust:a:over-61",
                    amount_minor_units=61,
                    basis={"refund": refund_a2["id"], "stage": "over"},
                    occurred_at=next_period_at.isoformat(),
                )

        # 2. Cross-tenant original settlement entry from Store B must be rejected.
        scope_b = check_session.switch(store_b)
        with pytest.raises(RepositoryError, match="original settlement entry not found"):
            with check_session.command(scope_b) as ctx:
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    tenant_id=store_b,
                    reversal_id=_uid(),
                    refund_id=refund_b2["id"],
                    original_entry_id=comm_a["id"],
                    business_key="adjust:b:cross-original",
                    amount_minor_units=100,
                    basis={"refund": refund_b2["id"], "stage": "cross-original"},
                    occurred_at=next_period_at.isoformat(),
                )

        # 3. Cross-tenant refund from Store B must be rejected.
        with pytest.raises(RepositoryError, match="requires a succeeded refund"):
            with check_session.command(scope_b) as ctx:
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    tenant_id=store_b,
                    reversal_id=_uid(),
                    refund_id=refund_a2["id"],
                    original_entry_id=comm_b["id"],
                    business_key="adjust:b:cross-refund",
                    amount_minor_units=100,
                    basis={"refund": refund_a2["id"], "stage": "cross-refund"},
                    occurred_at=next_period_at.isoformat(),
                )

        # 4. Cross-tenant pair (both original entry and refund from Store A) must be rejected.
        with pytest.raises(RepositoryError, match="requires a succeeded refund"):
            with check_session.command(scope_b) as ctx:
                billing_repository.record_settlement_reversal(
                    ctx.conn,
                    tenant_id=store_b,
                    reversal_id=_uid(),
                    refund_id=refund_a2["id"],
                    original_entry_id=comm_a["id"],
                    business_key="adjust:b:cross-both",
                    amount_minor_units=100,
                    basis={"refund": refund_a2["id"], "stage": "cross-both"},
                    occurred_at=next_period_at.isoformat(),
                )

        # Rejected attempts must leave both tenants' ledgers and improvement snapshots unchanged.
        after_reject_b = _capture_snapshot(
            check_session,
            scope_b,
            store_id=store_b,
            case_id=case_b,
            boundaries=boundaries,
            as_of=p2_cutoff,
        )
        scope_a = check_session.switch(store_a)
        after_reject_a = _capture_snapshot(
            check_session,
            scope_a,
            store_id=store_a,
            case_id=case_a,
            boundaries=boundaries,
            as_of=p2_cutoff,
        )
        assert after_reject_a == before_a
        assert after_reject_b == before_b

        # Store B's legitimate reversal continues normally and stays completely isolated from Store A.
        scope_b = check_session.switch(store_b)
        with check_session.command(scope_b) as ctx:
            rev_b2 = billing_repository.record_settlement_reversal(
                ctx.conn,
                tenant_id=store_b,
                reversal_id=_uid(),
                refund_id=refund_b2["id"],
                original_entry_id=comm_b["id"],
                business_key="adjust:b:valid-200",
                amount_minor_units=200,
                basis={"refund": refund_b2["id"], "stage": "valid"},
                occurred_at=next_period_at.isoformat(),
            )

        final_b = _capture_snapshot(
            check_session,
            scope_b,
            store_id=store_b,
            case_id=case_b,
            boundaries=boundaries,
            as_of=p2_cutoff,
        )
        scope_a = check_session.switch(store_a)
        final_a = _capture_snapshot(
            check_session,
            scope_a,
            store_id=store_a,
            case_id=case_a,
            boundaries=boundaries,
            as_of=p2_cutoff,
        )
        assert final_a == before_a

        assert len(final_b["raw"]["settlements"]) == 3
        assert [(row[1], row[7]) for row in final_b["raw"]["settlements"]] == [
            (comm_b["id"], 500),
            (rev_b1["id"], -150),
            (rev_b2["id"], -200),
        ]
        rev_b = _find_metric(final_b["periods"][0], "refund_adjusted_revenue", "JPY")
        assert rev_b["numerator"]["revenue"] == 5000
        assert rev_b["numerator"]["refund"] == 3500
        assert rev_b["numerator"]["value"] == 1500
        prof_b = _find_metric(final_b["periods"][0], "known_cost_contribution", "JPY")
        assert prof_b["numerator"]["known_cost"] == 150
        assert prof_b["numerator"]["value"] == 1350
        assert prof_b["coverage"]["complete"] is True

        store_a_ids = {
            case_a,
            chain_a["order_id"],
            chain_a["payment_id"],
            comm_a["id"],
            refund_a1["id"],
            refund_a2["id"],
        }
        serialized_b = json.dumps(final_b["details"]) + repr(final_b["periods"])
        assert all(identifier not in serialized_b for identifier in store_a_ids)
        assert "TWD" not in serialized_b
    finally:
        conn_check.close()
