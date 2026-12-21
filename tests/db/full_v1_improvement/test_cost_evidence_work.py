"""Cross-module PostgreSQL linkage tests for FV1-IMPROVEMENT-COST-DEV-3.

Connects the formal billing cost sources from ``test_billing_usage_replay.py``
and the ``AUTHORITY_GRANT`` / ``StoreImprovementAuthority`` authorization setup
from ``test_improvement_end_to_end.py`` through ``InsightService.record_observation``
and ``InsightService.launch_improvement_work`` against the real migrated schema,
``app_role`` RLS policies, and ``StoreSession`` (synthetic data only).

Parent task ``FV1-IMPROVEMENT-COST`` retains its own delivery, live text/voice/
knowledge-tool integration, and external acceptance obligations.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from db.repository import (
    approval_repository,
    billing_repository,
    case_repository,
    db as repo_db,
    execution_repository,
    insight_repository,
    work_repository,
)
from db.repository.rows import row_as_dict
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.billing.export import read_details
from services.billing.results import charge_result, digest
from services.insights import (
    InsightError,
    InsightService,
    StoreImprovementAuthority,
    build_four_axis_overview,
    build_store_sources,
    build_store_sources_for_context,
    summarize_customer_breakdown,
    summarize_operations_breakdown,
)
from services.insights.improvement_metrics import Order, Source, calculate_periods
from services.insights.service import _result_hash
from services.organization.context import StoreSession

_TWD_SCALE = "iso4217-minor-unit-2"
_USD_SCALE = "iso4217-minor-unit-2"
_JPY_SCALE = "iso4217-JPY"
_CONTRACT_ID = "enterprise-plan"
_SOURCE_VERSION = "pg-cost-evidence-work-v1"
_INSIGHT_COLUMNS = [
    "tenant_id", "id", "case_id", "query_version", "metric_key", "period_start", "period_end",
    "numerator", "denominator", "coverage", "case_dedupe_version", "observed_facts",
    "hypotheses", "evidence_refs", "result_hash",
]
_COUNT_TABLES = (
    "operating_insight",
    "change_proposal",
    "work",
    "work_context",
    "work_event",
    "execution_authorization",
    "authorization_use",
    "execution_task",
    "decision_request",
    "material_request",
    "idempotency_key_record",
)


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
def cost_work_stores(conn, admin_database_url: str, app_database_url: str, organization_schema) -> dict[str, str]:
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
            (org, "Synthetic Cost Work Org"),
        )
        for store_id, label in ((store_a, "store-a"), (store_b, "store-b")):
            admin.execute(
                "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                (store_id, f"cost-evidence-work-{label}-{store_id}", org),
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


def _create_running_work(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    case_id: str,
    work_type: str = "IMPROVEMENT",
    objective: str = "standing policy anchor",
) -> str:
    return work_repository.create_work(
        conn,
        tenant_id=tenant_id,
        work_id=_uid(),
        case_id=case_id,
        work_type=work_type,
        objective=objective,
        completion_contract_version="improvement-v1",
        completion_conditions=[],
        principal={"actor_kind": "AI_AGENT"},
        status="RUNNING",
    )["id"]


def _create_order_chain(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    case_id: str,
    currency: str,
    scale: str,
    captured: int,
    refunded: int,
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
           VALUES (%s, %s, %s, 'psp-main', 'MOCK', %s, %s, %s, %s, %s)""",
        (tenant_id, payment_id, order_id, currency, scale, captured, refunded, created_at),
    )
    if refunded > 0:
        conn.execute(
            """INSERT INTO refund
                   (tenant_id, id, payment_id, operation, business_key, amount_minor_units,
                    currency, currency_scale_ref, state, provider_refund_id, evidence, created_at)
               VALUES (%s, %s, %s, 'refund', %s, %s, %s, %s, 'SUCCEEDED', %s, '{"ok":true}', %s)""",
            (tenant_id, _uid(), payment_id, f"ref:{order_id}", refunded, currency, scale, f"pr:{order_id}", created_at),
        )
    return order_id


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


def _make_authority(employee: dict) -> StoreImprovementAuthority:
    return StoreImprovementAuthority(
        permits_fn=lambda tenant, actor, action, vref, rid: (
            actor.get("actor_kind") == "AI_AGENT" if action == "execute" else actor == employee
        ),
    )


def _grant_standing_policy(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    policy_work_id: str,
    employee: dict,
    target: dict,
    account: str,
    expiry: str,
    now_iso: str,
    channel: str = "OTA",
    max_uses: int = 1,
    policy_version: str = "content-v1",
) -> tuple[dict, dict]:
    auth_source = _make_authority(employee)
    auth_svc = AuthorizationService(
        PostgresAuthorizationRepository(conn, tenant_id=tenant_id, authority=auth_source)
    )
    grant_item = {
        "item_id": "pub-item",
        "operation": "publication.update",
        "purpose": "CONTENT_UPDATE",
        "channel": channel,
        "account": account,
        "resource_ref": target,
        "resource_revision": 1,
        "expires_at": expiry,
    }
    grant_payload = {
        "schema_version": "1.0",
        "canonicalization_version": "travel-canonical-json-v1",
        "tenant_id": tenant_id,
        "purpose": "CONTENT_UPDATE",
        "target_type": "SERVICE",
        "target_id": target,
        "target_revision": 1,
        "work_id": ref(tenant_id, policy_work_id),
        "root_business_key": f"policy:content-update:{policy_work_id}",
        "operation": "publication.update",
        "service_or_policy_version": policy_version,
        "expires_at": expiry,
        "data_purpose": "channel_update",
        "manifest_items": [grant_item],
        "customer_impact": "Clarify existing pickup info",
        "required_consent_refs": [],
        "approval_option_id": "grant",
        "max_uses": max_uses,
        "principal_kind": "AI_AGENT",
    }
    dec, nonce = auth_svc.create_decision(
        tenant_id=tenant_id,
        work_id=ref(tenant_id, policy_work_id),
        decision_type="AUTHORITY_GRANT",
        options=[{"option_id": "grant", "description": "Grant routine content updates"}],
        display_payload=grant_payload,
        target_revision=1,
        expires_at=expiry,
        requested_role="EMPLOYEE",
        created_at=now_iso,
    )
    approval = auth_svc.approve_decision(
        tenant_id=tenant_id,
        decision_id=dec["id"],
        expected_revision=1,
        selected_option_id="grant",
        nonce_id=nonce,
        approved_by=employee,
        verified_actor_ref="emp:verified",
        scope_manifest=[grant_item],
        approved_at=now_iso,
        idempotency_key=_uid(),
    )
    return approval, grant_item


def _read_insight_rows(conn: psycopg.Connection) -> list[dict]:
    # Intentionally omit WHERE tenant_id=... so app_role RLS enforces visibility.
    rows = conn.execute(
        f"""SELECT {", ".join(_INSIGHT_COLUMNS)}
            FROM operating_insight
            ORDER BY created_at, id"""
    ).fetchall()
    return [row_as_dict(_INSIGHT_COLUMNS, row) for row in rows]


def _table_counts(conn: psycopg.Connection) -> dict[str, int]:
    # Intentionally omit WHERE tenant_id=... so app_role RLS enforces visibility.
    return {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in _COUNT_TABLES
    }


def _seed_store_a_cost_case(conn: psycopg.Connection, *, store_a: str, occurred_at: str, effective_at: str) -> dict:
    case_converted = _create_case(
        conn,
        tenant_id=store_a,
        case_id=_uid(),
        case_type="BOOKING",
        next_step={"topic": "booking"},
        archive=True,
    )
    case_rescued = _create_case(
        conn,
        tenant_id=store_a,
        case_id=_uid(),
        case_type="BOOKING",
        next_step={"topic": "manual_rescue", "resolution_state": "UNRESOLVED"},
    )
    case_unconverted = _create_case(
        conn,
        tenant_id=store_a,
        case_id=_uid(),
        case_type="INQUIRY",
        next_step={"topic": "quote_inquiry"},
    )
    work_auto = _create_completed_work(
        conn,
        tenant_id=store_a,
        case_id=case_converted,
        occurred_at=occurred_at,
        released_minutes=12,
    )
    work_rescued = _create_completed_work(
        conn,
        tenant_id=store_a,
        case_id=case_rescued,
        occurred_at=occurred_at,
        released_minutes=None,
    )
    order_twd = _create_order_chain(
        conn,
        tenant_id=store_a,
        case_id=case_converted,
        currency="TWD",
        scale=_TWD_SCALE,
        captured=1200,
        refunded=200,
        created_at=occurred_at,
    )
    order_usd = _create_order_chain(
        conn,
        tenant_id=store_a,
        case_id=case_rescued,
        currency="USD",
        scale=_USD_SCALE,
        captured=500,
        refunded=0,
        created_at=occurred_at,
    )
    contract_a = _create_contract(
        conn,
        tenant_id=store_a,
        currency="TWD",
        scale=_TWD_SCALE,
        effective_at=effective_at,
        work_rate=25,
    )
    commission_twd = _record_commission(
        conn,
        tenant_id=store_a,
        order_id=order_twd,
        contract_version_id=contract_a["id"],
        amount=100,
        currency="TWD",
        scale=_TWD_SCALE,
        occurred_at=occurred_at,
    )
    fee_a = charge_result(
        conn,
        contract_id=_CONTRACT_ID,
        kind="WORK_COMPLETED",
        source_id=work_auto,
    )
    model_cost = billing_repository.record_operational_cost(
        conn,
        tenant_id=store_a,
        cost_id=_uid(),
        case_id=case_converted,
        order_id=order_twd,
        business_key="cost:a:model",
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
        provider_usage_ref="prov:a:model:1",
        occurred_at=occurred_at,
        evidence={"synthetic": True, "kind": "model"},
    )
    usd_incomplete_model = billing_repository.record_operational_cost(
        conn,
        tenant_id=store_a,
        cost_id=_uid(),
        case_id=case_rescued,
        order_id=order_usd,
        business_key="cost:a:usd-model-incomplete",
        request_hash="2" * 64,
        cost_kind="MODEL",
        outcome="SUCCEEDED",
        cost_status="INCOMPLETE",
        manual_remediation=False,
        quantity="1",
        unit="call",
        amount_minor_units=None,
        currency=None,
        currency_scale_ref=None,
        provider_usage_ref="prov:a:usd-model:1",
        occurred_at=occurred_at,
        evidence={"synthetic": True, "kind": "model_incomplete"},
    )
    human_cost = billing_repository.record_operational_cost(
        conn,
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
    query_cost = billing_repository.record_operational_cost(
        conn,
        tenant_id=store_a,
        cost_id=_uid(),
        case_id=case_unconverted,
        order_id=None,
        business_key="cost:a:query",
        request_hash="4" * 64,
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
    return {
        "case_converted": case_converted,
        "case_rescued": case_rescued,
        "case_unconverted": case_unconverted,
        "work_auto": work_auto,
        "work_rescued": work_rescued,
        "order_twd": order_twd,
        "order_usd": order_usd,
        "contract_a": contract_a,
        "commission_twd": commission_twd,
        "fee_a": fee_a,
        "model_cost": model_cost,
        "usd_incomplete_model": usd_incomplete_model,
        "human_cost": human_cost,
        "query_cost": query_cost,
    }


def _recompute_hash_from_db_row(row: dict) -> str:
    return _result_hash({
        "query_version": row["query_version"],
        "metric_key": row["metric_key"],
        "period_start": row["period_start"].astimezone(timezone.utc).isoformat(),
        "period_end": row["period_end"].astimezone(timezone.utc).isoformat(),
        "numerator": row["numerator"],
        "denominator": row["denominator"],
        "coverage": row["coverage"],
        "case_dedupe_version": row["case_dedupe_version"],
        "observed_facts": row["observed_facts"],
        "evidence_refs": row["evidence_refs"],
    })


def test_cost_metrics_observation_and_policy_authorized_work_reread_and_replay(cost_work_stores):
    store_a = cost_work_stores["store_a"]
    employee = {"actor_kind": "EMPLOYEE", "actor_id": _uid()}
    target = ref(store_a, _uid())
    svc = InsightService()
    principal = {"actor_kind": "AI_AGENT", "actor_id": _uid()}

    conn_write, write_session = _open_session(cost_work_stores)
    try:
        scope_a = write_session.switch(store_a)
        # Tx 1 (Store A): formal billing, order-linked & non-order operational costs.
        with write_session.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            occurred_at = tx_now.astimezone(timezone.utc).isoformat()
            day = tx_now.astimezone(timezone.utc).date()
            prev_day = day - timedelta(days=1)
            next_day = day + timedelta(days=1)
            next_day_utc = datetime.combine(next_day, time.min, timezone.utc)
            as_of_iso = next_day_utc.isoformat()
            effective_at = datetime.combine(prev_day, time.min, timezone.utc).isoformat()
            expiry = (tx_now.astimezone(timezone.utc) + timedelta(hours=2)).isoformat()

            seeded = _seed_store_a_cost_case(
                ctx.conn,
                store_a=store_a,
                occurred_at=occurred_at,
                effective_at=effective_at,
            )

        # Formal billing export requires an IDLE connection (opens its own StoreSession tx).
        details_a = read_details(write_session, scope_a, before=next_day_utc)
        assert details_a["missing_count"] == 2
        assert set(details_a["missing_ids"]) == {
            seeded["usd_incomplete_model"]["id"],
            seeded["query_cost"]["id"],
        }
        assert len(details_a["fees"]) == 1
        assert details_a["fees"][0]["id"] == seeded["fee_a"]["id"]
        assert details_a["fees"][0]["amount_minor_units"] == "25"
        twd_group = next(g for g in details_a["groups"] if g["currency"] == "TWD")
        assert twd_group["metrics"]["CHANNEL_COMMISSION"]["amount_minor_units"] == "100"
        assert twd_group["metrics"]["CHANNEL_COMMISSION"]["source_ids"] == [seeded["commission_twd"]["id"]]
        # Store A also has an INCOMPLETE MODEL record (unknown currency), so reconcile()
        # preserves known_minor_units ("12") while keeping total AI_COST amount_minor_units None
        # instead of treating missing pricing as zero.
        assert twd_group["metrics"]["AI_COST"]["amount_minor_units"] is None
        assert twd_group["metrics"]["AI_COST"]["known_minor_units"] == "12"
        assert twd_group["metrics"]["AI_COST"]["source_ids"] == [seeded["model_cost"]["id"]]
        assert twd_group["metrics"]["HUMAN"]["amount_minor_units"] == "50"
        assert twd_group["metrics"]["HUMAN"]["known_minor_units"] == "50"
        assert twd_group["metrics"]["HUMAN"]["source_ids"] == [seeded["human_cost"]["id"]]

        # Tx 2a (Store A): compute four-axis metrics BEFORE adding policy_work_a so eligible_work stays clean.
        with write_session.command(scope_a) as ctx:
            db_sources = build_store_sources(
                ctx.conn,
                tenant_id=store_a,
                store_id=store_a,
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
                == db_sources
            )
            dup_ota = Source(
                tenant_id=store_a,
                store_id=store_a,
                ref="external:ota",
                version="ota-dup-1",
                updated_at=as_of_iso,
                timezone="UTC",
                kind="order",
                rows=(
                    Order(
                        id="ota-dup-row-1",
                        at=occurred_at,
                        currency="TWD",
                        currency_scale_ref=_TWD_SCALE,
                        revenue=1200,
                        refund=200,
                        costs={"commission": 100},
                        verified_order_id=seeded["order_twd"],
                    ),
                ),
            )
            periods = calculate_periods(
                (*db_sources, dup_ota),
                tenant_id=store_a,
                store_id=store_a,
                case_id=seeded["case_converted"],
                boundaries=(prev_day, day, next_day),
                minimum_sample=1,
            )
            period_a = periods[1]
            overview = build_four_axis_overview(period_a)

            rev_twd = next(
                r for r in period_a
                if r["metric_key"] == "refund_adjusted_revenue" and r["numerator"]["currency"] == "TWD"
            )
            assert rev_twd["numerator"]["value"] == 1000
            assert rev_twd["numerator"]["revenue"] == 1200
            assert rev_twd["numerator"]["refund"] == 200
            assert rev_twd["denominator"] == {"value": 1, "unit": "orders"}

            prof_twd = next(
                r for r in period_a
                if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
            )
            assert prof_twd["denominator"] == {"value": 1, "unit": "orders"}
            assert prof_twd["numerator"]["known_cost"] == 162  # 100 comm + 12 model + 50 human; fee 25 excluded
            assert prof_twd["numerator"]["known_cost"] != 162 + 25
            assert prof_twd["numerator"]["value"] == 838
            assert prof_twd["coverage"]["order_cost_source_ids"] == [seeded["model_cost"]["id"]]
            assert prof_twd["coverage"]["non_order_cost_source_ids"] == [seeded["human_cost"]["id"]]
            assert prof_twd["coverage"]["unpriced_non_order_cost_source_ids"] == [seeded["query_cost"]["id"]]
            assert prof_twd["coverage"]["missing_costs"] == {"non_order_currency_unknown": 1}
            assert prof_twd["coverage"]["complete"] is False
            assert prof_twd["coverage"]["partial"] is True

            prof_usd = next(
                r for r in period_a
                if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "USD"
            )
            assert prof_usd["denominator"] == {"value": 1, "unit": "orders"}
            assert prof_usd["numerator"]["known_cost"] is None
            assert prof_usd["numerator"]["value"] is None
            assert prof_usd["coverage"]["order_cost_source_ids"] == [seeded["usd_incomplete_model"]["id"]]
            assert prof_usd["coverage"]["missing_costs"] == {"model": 1, "non_order_currency_unknown": 1}
            assert prof_usd["coverage"]["complete"] is False
            assert prof_usd["coverage"]["partial"] is True

            prof_unknown = next(
                r for r in period_a
                if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] is None
            )
            assert prof_unknown["numerator"]["currency"] is None
            assert prof_unknown["numerator"]["currency_scale_ref"] is None
            assert prof_unknown["denominator"] == {"value": 0, "unit": "orders"}
            assert prof_unknown["numerator"]["known_cost"] is None
            assert prof_unknown["numerator"]["value"] is None
            assert prof_unknown["coverage"]["missing_costs"] == {"query": 1}
            assert prof_unknown["coverage"]["unpriced_non_order_cost_source_ids"] == [seeded["query_cost"]["id"]]
            assert prof_unknown["coverage"]["complete"] is False
            assert prof_unknown["coverage"]["partial"] is True

            ops_row = next(r for r in period_a if r["metric_key"] == "fully_automated_rate")
            assert ops_row["numerator"] == {"value": 1, "released_minutes": 12}
            assert ops_row["denominator"] == {"value": 2, "unit": "eligible_work"}
            ops_breakdown = summarize_operations_breakdown(
                insight_repository.read_improvement_work_rows(ctx.conn, tenant_id=store_a, as_of=as_of_iso)
            )
            assert ops_breakdown["manual_recovery_excluded_count"] == 1

            cust_row = next(r for r in period_a if r["metric_key"] == "resolution_rate")
            assert cust_row["numerator"] == {"value": 1}
            assert cust_row["denominator"] == {"value": 2, "unit": "cases_with_known_resolution"}
            assert cust_row["coverage"]["total_cases"] == 3
            cust_breakdown = summarize_customer_breakdown(
                insight_repository.read_improvement_case_rows(ctx.conn, tenant_id=store_a, as_of=as_of_iso)
            )
            assert cust_breakdown["resolved_count"] == 1
            assert cust_breakdown["unresolved_count"] == 1
            assert cust_breakdown["unknown_outcome_count"] == 1

            assert overview["axes"]["Profit"]["state"] == "PARTIAL"
            assert overview["axes"]["Operations"]["state"] == "PARTIAL"
            assert overview["axes"]["Customer"]["state"] == "PARTIAL"
            assert overview["denominator_separation"]["mixed_allowed"] is False
            assert overview["causality"] == "not_established"
            rev_bucket = next(
                b for b in overview["currency_comparison"]["buckets"]
                if b["metric_key"] == "refund_adjusted_revenue"
            )
            assert rev_bucket["presentation_mode"] == "SEPARATE_BY_CURRENCY"

            insight_twd = svc.record_observation(ctx.conn, **prof_twd)
            insight_usd = svc.record_observation(ctx.conn, **prof_usd)
            insight_unknown = svc.record_observation(ctx.conn, **prof_unknown)

        # Tx 2b (Store A): standing policy grant + launch improvement work using real insight_id.
        with write_session.command(scope_a) as ctx:
            policy_work_a = _create_running_work(
                ctx.conn, tenant_id=store_a, case_id=seeded["case_converted"]
            )
            grant_approval, grant_item = _grant_standing_policy(
                ctx.conn,
                tenant_id=store_a,
                policy_work_id=policy_work_a,
                employee=employee,
                target=target,
                account="ota-acct-a",
                expiry=expiry,
                now_iso=occurred_at,
                max_uses=1,
            )
            auth_source = _make_authority(employee)
            auth_svc = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=auth_source)
            )
            evidence_refs = [
                {
                    "kind": "operating_insight",
                    "insight_id": insight_twd["id"],
                    "result_hash": insight_twd["result_hash"],
                    "sources": insight_twd["evidence_refs"],
                },
                {"kind": "settlement_entry", "id": seeded["commission_twd"]["id"]},
                {"kind": "operational_cost_record", "id": seeded["model_cost"]["id"]},
                {"kind": "operational_cost_record", "id": seeded["human_cost"]["id"]},
                {"kind": "operational_cost_record", "id": seeded["query_cost"]["id"]},
                {"kind": "operational_cost_record", "id": seeded["usd_incomplete_model"]["id"]},
            ]
            cost_impact = {
                "known_cost_twd_minor_units": 162,
                "manual_remediation_minor_units": 50,
                "unpriced_cost_count": 2,
            }
            shared_resource_impact = {"desk": "reduce manual OTA remediation"}
            launch_kwargs = dict(
                tenant_id=store_a,
                case_id=seeded["case_converted"],
                business_key="imp:cost-evidence-1",
                objective="Clarify pickup details to reduce manual remediation",
                insight_id=insight_twd["id"],
                evidence_refs=evidence_refs,
                hypothesis_refs=[],
                content_diff={"description": "Pickup at North Gate B2"},
                cost_impact=cost_impact,
                shared_resource_impact=shared_resource_impact,
                required_material=[],
                principal=principal,
                operation="publication.update",
                purpose="CONTENT_UPDATE",
                data_purpose="channel_update",
                target_type="SERVICE",
                target_id=target,
                target_revision=1,
                service_or_policy_version="content-v1",
                manifest_items=[grant_item],
                expires_at=expiry,
                now=occurred_at,
                customer_impact="Clarify existing pickup info",
                commercial_commitment_change=False,
                authorization_service=auth_svc,
                authority=auth_source,
            )
            launched = svc.launch_improvement_work(ctx.conn, **launch_kwargs)
            assert launched["mode"] == "POLICY_AUTHORIZED"
            assert launched["replayed"] is False
            assert launched["work"]["status"] == "RUNNING"
            assert launched["proposal"]["insight_id"] == insight_twd["id"]
            assert launched["authorization"]["grant_refs"] == [ref(store_a, grant_approval["id"])]
            assert launched["execution_tasks"][0]["authorization_use_id"] == launched["authorization_use"]["id"]
    finally:
        conn_write.close()

    # Open a brand-new connection/StoreSession to verify durable linkage, replay, and rejection.
    conn_read, read_session = _open_session(cost_work_stores)
    try:
        scope_a = read_session.switch(store_a)
        # Tx 3: fresh reread and key-by-key provenance verification.
        with read_session.command(scope_a) as ctx:
            persisted_insights = _read_insight_rows(ctx.conn)
            assert len(persisted_insights) == 3
            by_id = {row["id"]: row for row in persisted_insights}
            for expected_row, expected_src in (
                (insight_twd, prof_twd),
                (insight_usd, prof_usd),
                (insight_unknown, prof_unknown),
            ):
                row = by_id[expected_row["id"]]
                assert row["tenant_id"] == store_a
                assert row["case_id"] == seeded["case_converted"]
                assert row["query_version"] == expected_src["query_version"]
                assert row["metric_key"] == expected_src["metric_key"]
                assert row["case_dedupe_version"] == expected_src["case_dedupe_version"]
                assert (
                    row["period_start"].astimezone(timezone.utc)
                    == datetime.fromisoformat(expected_src["period_start"]).astimezone(timezone.utc)
                )
                assert (
                    row["period_end"].astimezone(timezone.utc)
                    == datetime.fromisoformat(expected_src["period_end"]).astimezone(timezone.utc)
                )
                assert row["numerator"] == expected_src["numerator"]
                assert row["denominator"] == expected_src["denominator"]
                assert row["coverage"] == expected_src["coverage"]
                assert row["observed_facts"] == expected_src["observed_facts"]
                assert row["evidence_refs"] == expected_src["evidence_refs"]
                assert row["result_hash"] == expected_row["result_hash"]
                assert _recompute_hash_from_db_row(row) == row["result_hash"]

            assert by_id[insight_usd["id"]]["numerator"]["known_cost"] is None
            assert by_id[insight_usd["id"]]["numerator"]["value"] is None
            assert by_id[insight_unknown["id"]]["numerator"]["known_cost"] is None
            assert by_id[insight_unknown["id"]]["numerator"]["value"] is None

            state = insight_repository.read_proposal_execution_state(
                ctx.conn, tenant_id=store_a, proposal_id=launched["proposal"]["id"]
            )
            assert state is not None
            assert state["proposal"]["case_id"] == seeded["case_converted"]
            assert state["proposal"]["work_id"] == launched["work"]["id"]
            assert state["proposal"]["insight_id"] == insight_twd["id"]
            assert state["proposal"]["evidence_refs"] == evidence_refs
            assert state["proposal"]["content_diff"] == {"description": "Pickup at North Gate B2"}
            assert state["proposal"]["cost_impact"] == cost_impact
            assert state["proposal"]["shared_resource_impact"] == shared_resource_impact
            assert state["work"]["case_id"] == seeded["case_converted"]
            assert state["work"]["work_type"] == "IMPROVEMENT"
            assert state["work"]["status"] == "RUNNING"
            assert state["decisions"] == []
            assert len(state["authorizations"]) == 1
            persisted_auth = state["authorizations"][0]
            assert persisted_auth["id"] == launched["authorization"]["id"]
            assert persisted_auth["grant_refs"] == [ref(store_a, grant_approval["id"])]
            assert persisted_auth["capabilities"] == ["publication.update"]
            assert persisted_auth["policy_versions"] == ["content-v1"]
            assert persisted_auth["manifest_hash"] == launched["authorization"]["manifest_hash"]
            assert persisted_auth["root_business_key"] == "imp:cost-evidence-1"
            assert len(state["tasks"]) == 1
            persisted_task = state["tasks"][0]
            assert persisted_task["authorization_use_id"] == launched["authorization_use"]["id"]
            assert persisted_task["manifest_item_id"] == grant_item["item_id"]
            assert persisted_task["request_hash"] == payload_hash(persisted_task["request_snapshot"])

            work_contexts = ctx.conn.execute(
                """SELECT ref_kind, target_id::text, purpose
                   FROM work_context
                   WHERE work_id = %s
                   ORDER BY purpose""",
                (launched["work"]["id"],),
            ).fetchall()
            assert work_contexts == [
                ("OTHER", launched["proposal"]["id"], "change_proposal"),
                ("OTHER", insight_twd["id"], "insight_basis"),
            ]
            plan_refs = ctx.conn.execute(
                "SELECT context_refs FROM work_plan WHERE work_id = %s AND plan_revision = 1",
                (launched["work"]["id"],),
            ).fetchone()[0]
            assert plan_refs == [ref(store_a, insight_twd["id"])]
            events = work_repository.list_work_events(
                ctx.conn, tenant_id=store_a, work_id=launched["work"]["id"]
            )
            assert [e["event_type"] for e in events] == ["improvement.policy_authorized"]
            assert events[0]["payload"]["authorization_id"] == persisted_auth["id"]
            assert events[0]["payload"]["authorization_use_id"] == launched["authorization_use"]["id"]

            use_row = ctx.conn.execute(
                """SELECT id::text, authorization_id::text, root_task_id::text, root_business_key, request_hash
                   FROM authorization_use
                   WHERE authorization_id = %s""",
                (persisted_auth["id"],),
            ).fetchone()
            assert use_row == (
                launched["authorization_use"]["id"],
                persisted_auth["id"],
                persisted_task["id"],
                "imp:cost-evidence-1",
                persisted_task["request_hash"],
            )
            case_row = ctx.conn.execute(
                "SELECT id::text, status FROM case_record WHERE id = %s",
                (seeded["case_converted"],),
            ).fetchone()
            assert case_row == (seeded["case_converted"], "ARCHIVED")

            # Resolve every formal cost ID cited by the observations directly from billing tables.
            cited_op_cost_ids = set(
                by_id[insight_twd["id"]]["coverage"]["order_cost_source_ids"]
                + by_id[insight_twd["id"]]["coverage"]["non_order_cost_source_ids"]
                + by_id[insight_twd["id"]]["coverage"]["unpriced_non_order_cost_source_ids"]
                + by_id[insight_usd["id"]]["coverage"]["order_cost_source_ids"]
            )
            assert cited_op_cost_ids == {
                seeded["model_cost"]["id"],
                seeded["human_cost"]["id"],
                seeded["query_cost"]["id"],
                seeded["usd_incomplete_model"]["id"],
            }
            found_op_cost_ids = {
                r[0]
                for r in ctx.conn.execute(
                    "SELECT id::text FROM operational_cost_record WHERE id = ANY(%s::uuid[])",
                    (list(cited_op_cost_ids),),
                ).fetchall()
            }
            assert found_op_cost_ids == cited_op_cost_ids
            assert ctx.conn.execute(
                "SELECT amount_minor_units, currency FROM settlement_entry WHERE id = %s",
                (seeded["commission_twd"]["id"],),
            ).fetchone() == (100, "TWD")
            assert ctx.conn.execute(
                "SELECT amount_minor_units, currency FROM business_fee_charge WHERE id = %s",
                (seeded["fee_a"]["id"],),
            ).fetchone() == (25, "TWD")

            review = svc.review_improvement_effect(
                ctx.conn,
                tenant_id=store_a,
                proposal_id=launched["proposal"]["id"],
                revision=launched["proposal"]["revision"],
                now=occurred_at,
            )
            assert review["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
            assert review["execution"]["authorization_mode"] == "STANDING_POLICY"
            assert review["causality"] == "not_established"
            counts_before = _table_counts(ctx.conn)

        # Tx 4: idempotent replay with identical business_key and payload creates zero new rows.
        with read_session.command(scope_a) as ctx:
            replay_auth_source = _make_authority(employee)
            replay_auth_svc = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=replay_auth_source)
            )
            replay = svc.launch_improvement_work(
                ctx.conn,
                **(launch_kwargs | {"authorization_service": replay_auth_svc, "authority": replay_auth_source}),
            )
            assert replay["replayed"] is True
            assert replay["work"]["id"] == launched["work"]["id"]
            assert replay["proposal"]["id"] == launched["proposal"]["id"]
            assert replay["proposal"]["insight_id"] == insight_twd["id"]
            assert replay["authorization"]["id"] == launched["authorization"]["id"]
            assert [t["id"] for t in replay["execution_tasks"]] == [persisted_task["id"]]
            assert replay["execution_tasks"][0]["authorization_use_id"] == launched["authorization_use"]["id"]
            assert _table_counts(ctx.conn) == counts_before

        # Tx 5: same business_key with altered content_diff or altered insight_id must be rejected.
        for mutation in (
            {"content_diff": {"description": "Altered pickup location"}},
            {"insight_id": insight_unknown["id"]},
        ):
            with read_session.command(scope_a) as ctx:
                conflict_auth_source = _make_authority(employee)
                conflict_auth_svc = AuthorizationService(
                    PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=conflict_auth_source)
                )
                with pytest.raises(InsightError, match="IMPROVEMENT_IDEMPOTENCY_CONFLICT"):
                    svc.launch_improvement_work(
                        ctx.conn,
                        **(
                            launch_kwargs
                            | mutation
                            | {"authorization_service": conflict_auth_svc, "authority": conflict_auth_source}
                        ),
                    )
                assert _table_counts(ctx.conn) == counts_before

        # Tx 6: altered content cannot reuse the original ExecutionAuthorization.
        with read_session.command(scope_a) as ctx:
            good_source = _make_authority(employee)
            good_source.register_payload(
                store_a, launched["work"]["id"], "imp:cost-evidence-1", persisted_task["request_snapshot"]
            )
            good_auth_svc = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=good_source)
            )
            good_auth_svc.precheck_before_dispatch(
                tenant_id=store_a,
                authorization_id=persisted_auth["id"],
                now=occurred_at,
            )

            with pytest.raises(AuthorizationError) as consume_exc:
                good_auth_svc.consume_authorization_use(
                    tenant_id=store_a,
                    authorization_id=persisted_auth["id"],
                    root_task_id=ref(store_a, persisted_task["id"]),
                    root_business_key="imp:cost-evidence-1",
                    request_hash="f" * 64,
                    used_at=occurred_at,
                    now=occurred_at,
                )
            assert consume_exc.value.code == "IDEMPOTENCY_CONFLICT"

            tampered_source = _make_authority(employee)
            tampered_payload = dict(
                persisted_task["request_snapshot"],
                content_diff={"description": "Tampered after authorization"},
            )
            tampered_source.register_payload(
                store_a, launched["work"]["id"], "imp:cost-evidence-1", tampered_payload
            )
            tampered_auth_svc = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=tampered_source)
            )
            with pytest.raises(AuthorizationError) as precheck_exc:
                tampered_auth_svc.precheck_before_dispatch(
                    tenant_id=store_a,
                    authorization_id=persisted_auth["id"],
                    now=occurred_at,
                )
            assert precheck_exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"
            assert _table_counts(ctx.conn) == counts_before
    finally:
        conn_read.close()


def test_over_authority_improvement_waits_for_decision_without_execution_side_effects(cost_work_stores):
    store_a = cost_work_stores["store_a"]
    employee = {"actor_kind": "EMPLOYEE", "actor_id": _uid()}
    target = ref(store_a, _uid())
    svc = InsightService()
    principal = {"actor_kind": "AI_AGENT", "actor_id": _uid()}

    conn_write, write_session = _open_session(cost_work_stores)
    try:
        scope_a = write_session.switch(store_a)
        with write_session.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            occurred_at = tx_now.astimezone(timezone.utc).isoformat()
            day = tx_now.astimezone(timezone.utc).date()
            next_day = day + timedelta(days=1)
            as_of_iso = datetime.combine(next_day, time.min, timezone.utc).isoformat()
            effective_at = datetime.combine(day - timedelta(days=1), time.min, timezone.utc).isoformat()
            expiry = (tx_now.astimezone(timezone.utc) + timedelta(hours=2)).isoformat()

            seeded = _seed_store_a_cost_case(
                ctx.conn,
                store_a=store_a,
                occurred_at=occurred_at,
                effective_at=effective_at,
            )
            db_sources = build_store_sources(
                ctx.conn,
                tenant_id=store_a,
                store_id=store_a,
                timezone="UTC",
                as_of=as_of_iso,
                version=_SOURCE_VERSION,
            )
            period_a = calculate_periods(
                db_sources,
                tenant_id=store_a,
                store_id=store_a,
                case_id=seeded["case_converted"],
                boundaries=(day, next_day),
                minimum_sample=1,
            )[0]
            prof_twd = next(
                r for r in period_a
                if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
            )
            insight_twd = svc.record_observation(ctx.conn, **prof_twd)
            policy_work_a = _create_running_work(
                ctx.conn, tenant_id=store_a, case_id=seeded["case_converted"]
            )
            _, grant_item = _grant_standing_policy(
                ctx.conn,
                tenant_id=store_a,
                policy_work_id=policy_work_a,
                employee=employee,
                target=target,
                account="ota-acct-a",
                expiry=expiry,
                now_iso=occurred_at,
                max_uses=1,
            )
    finally:
        conn_write.close()

    # Fresh connection for over-authority launches.
    conn_act, act_session = _open_session(cost_work_stores)
    try:
        scope_a = act_session.switch(store_a)
        req_mat = [{"requirement_id": "banner", "purpose": "MARKETING", "channel": "OTA", "language": "zh"}]
        base_kwargs = dict(
            tenant_id=store_a,
            case_id=seeded["case_converted"],
            insight_id=insight_twd["id"],
            evidence_refs=[{"kind": "operating_insight", "insight_id": insight_twd["id"], "result_hash": insight_twd["result_hash"]}],
            hypothesis_refs=[],
            cost_impact={"known_cost_twd_minor_units": 162, "unpriced_cost_count": 2},
            shared_resource_impact={"desk": "campaign impact"},
            principal=principal,
            operation="publication.update",
            purpose="CONTENT_UPDATE",
            data_purpose="channel_update",
            target_type="SERVICE",
            target_id=target,
            target_revision=1,
            service_or_policy_version="content-v1",
            expires_at=expiry,
            now=occurred_at,
            customer_impact="Update customer-facing terms",
        )
        with act_session.command(scope_a) as ctx:
            auth_source = _make_authority(employee)
            auth_svc = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=auth_source)
            )
            # Case A: commercial commitment change while standing grant budget is still 1.
            case_a_kwargs = dict(
                base_kwargs,
                business_key="imp:over-commercial-1",
                objective="Offer 15% discount",
                content_diff={"description": "15% off"},
                required_material=req_mat,
                missing_material_channels=["OTA"],
                commercial_commitment_change=True,
                manifest_items=[grant_item],
                authorization_service=auth_svc,
                authority=auth_source,
            )
            commercial = svc.launch_improvement_work(ctx.conn, **case_a_kwargs)
            assert commercial["mode"] == "REQUIRES_DECISION"
            assert commercial["decision_reason"] == "COMMERCIAL_COMMITMENT_CHANGE"
            assert commercial["work"]["status"] == "WAITING_DECISION"
            assert commercial["decision"]["status"] == "PENDING"
            assert commercial["authorization"] is None
            assert commercial["authorization_use"] is None
            assert commercial["execution_tasks"] == []
            assert commercial["missing_material"] == req_mat

            # Case B: non-commercial change outside standing grant channel/account while budget is still 1.
            ungranted_item = dict(grant_item, channel="DIRECT", account="direct-acct-ungranted")
            outside_scope = svc.launch_improvement_work(
                ctx.conn,
                **(
                    base_kwargs
                    | {
                        "business_key": "imp:over-channel-1",
                        "objective": "Update ungranted DIRECT channel",
                        "content_diff": {"description": "Direct pickup info"},
                        "required_material": [],
                        "commercial_commitment_change": False,
                        "manifest_items": [ungranted_item],
                        "authorization_service": auth_svc,
                        "authority": auth_source,
                    }
                ),
            )
            assert outside_scope["mode"] == "REQUIRES_DECISION"
            assert outside_scope["decision_reason"] == "OUTSIDE_STANDING_POLICY"
            assert outside_scope["work"]["status"] == "WAITING_DECISION"
            assert outside_scope["decision"]["status"] == "PENDING"
            assert outside_scope["authorization"] is None
            assert outside_scope["execution_tasks"] == []

            # Case C: consume the single standing grant use, then attempt a second in-policy work.
            in_policy = svc.launch_improvement_work(
                ctx.conn,
                **(
                    base_kwargs
                    | {
                        "business_key": "imp:within-policy-1",
                        "objective": "First routine OTA update",
                        "content_diff": {"description": "Pickup at North Gate"},
                        "required_material": [],
                        "commercial_commitment_change": False,
                        "manifest_items": [grant_item],
                        "authorization_service": auth_svc,
                        "authority": auth_source,
                    }
                ),
            )
            assert in_policy["mode"] == "POLICY_AUTHORIZED"
            exhausted = svc.launch_improvement_work(
                ctx.conn,
                **(
                    base_kwargs
                    | {
                        "business_key": "imp:over-exhausted-2",
                        "objective": "Second routine OTA update after budget exhausted",
                        "content_diff": {"description": "Pickup at South Gate"},
                        "required_material": [],
                        "commercial_commitment_change": False,
                        "manifest_items": [grant_item],
                        "authorization_service": auth_svc,
                        "authority": auth_source,
                    }
                ),
            )
            assert exhausted["mode"] == "REQUIRES_DECISION"
            assert exhausted["decision_reason"] == "OUTSIDE_STANDING_POLICY"
            assert exhausted["work"]["status"] == "WAITING_DECISION"
            assert exhausted["decision"]["status"] == "PENDING"
            assert exhausted["authorization"] is None
            assert exhausted["execution_tasks"] == []
    finally:
        conn_act.close()

    # Fresh connection reread confirming zero execution side effects on waiting works.
    conn_read, read_session = _open_session(cost_work_stores)
    try:
        scope_a = read_session.switch(store_a)
        with read_session.command(scope_a) as ctx:
            for waiting, expected_reason in (
                (commercial, "COMMERCIAL_COMMITMENT_CHANGE"),
                (outside_scope, "OUTSIDE_STANDING_POLICY"),
                (exhausted, "OUTSIDE_STANDING_POLICY"),
            ):
                state = insight_repository.read_proposal_execution_state(
                    ctx.conn, tenant_id=store_a, proposal_id=waiting["proposal"]["id"]
                )
                assert state["work"]["status"] == "WAITING_DECISION"
                assert state["proposal"]["insight_id"] == insight_twd["id"]
                assert state["authorizations"] == []
                assert state["tasks"] == []
                assert len(state["decisions"]) == 1
                assert state["decisions"][0]["status"] == "PENDING"
                decision_row = approval_repository.get_decision_request(
                    ctx.conn,
                    tenant_id=store_a,
                    decision_id=state["decisions"][0]["id"],
                    revision=state["decisions"][0]["revision"],
                )
                assert decision_row["context_refs"] == [ref(store_a, insight_twd["id"])]
                use_count = ctx.conn.execute(
                    """SELECT count(*) FROM authorization_use u
                       JOIN execution_authorization a ON (a.tenant_id, a.id) = (u.tenant_id, u.authorization_id)
                       WHERE a.work_id = %s""",
                    (waiting["work"]["id"],),
                ).fetchone()[0]
                assert use_count == 0
                events = work_repository.list_work_events(
                    ctx.conn, tenant_id=store_a, work_id=waiting["work"]["id"]
                )
                assert [e["event_type"] for e in events] == ["improvement.decision_requested"]
                assert events[0]["payload"]["reason"] == expected_reason
                review = svc.review_improvement_effect(
                    ctx.conn,
                    tenant_id=store_a,
                    proposal_id=waiting["proposal"]["id"],
                    revision=waiting["proposal"]["revision"],
                    now=occurred_at,
                )
                assert review["summary_state"] == "AWAITING_DECISION"
                assert review["execution"]["authorization_mode"] == "AWAITING_DECISION"
                assert review["execution"]["task_counts"] == {}
            counts_before = _table_counts(ctx.conn)

        # Replay waiting decision with same key -> same objects; altered content -> conflict.
        with read_session.command(scope_a) as ctx:
            replay_auth_source = _make_authority(employee)
            replay_auth_svc = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=replay_auth_source)
            )
            replay = svc.launch_improvement_work(
                ctx.conn,
                **(case_a_kwargs | {"authorization_service": replay_auth_svc, "authority": replay_auth_source}),
            )
            assert replay["replayed"] is True
            assert replay["work"]["id"] == commercial["work"]["id"]
            assert replay["decision"]["id"] == commercial["decision"]["id"]
            assert _table_counts(ctx.conn) == counts_before

        with read_session.command(scope_a) as ctx:
            conflict_auth_source = _make_authority(employee)
            conflict_auth_svc = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=conflict_auth_source)
            )
            with pytest.raises(InsightError, match="IMPROVEMENT_IDEMPOTENCY_CONFLICT"):
                svc.launch_improvement_work(
                    ctx.conn,
                    **(
                        case_a_kwargs
                        | {
                            "content_diff": {"description": "25% off"},
                            "authorization_service": conflict_auth_svc,
                            "authority": conflict_auth_source,
                        }
                    ),
                )
            assert _table_counts(ctx.conn) == counts_before
    finally:
        conn_read.close()


def test_cross_tenant_isolation_for_cost_observations_and_improvement_work(cost_work_stores):
    store_a = cost_work_stores["store_a"]
    store_b = cost_work_stores["store_b"]
    employee_a = {"actor_kind": "EMPLOYEE", "actor_id": _uid()}
    employee_b = {"actor_kind": "EMPLOYEE", "actor_id": _uid()}
    target_a = ref(store_a, _uid())
    target_b = ref(store_b, _uid())
    principal_a = {"actor_kind": "AI_AGENT", "actor_id": _uid()}
    principal_b = {"actor_kind": "AI_AGENT", "actor_id": _uid()}
    svc = InsightService()
    shared_key = "imp:shared-key"

    conn_write, write_session = _open_session(cost_work_stores)
    try:
        # Store A (TWD + unpriced QUERY).
        scope_a = write_session.switch(store_a)
        with write_session.command(scope_a) as ctx:
            tx_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            occurred_a = tx_now.astimezone(timezone.utc).isoformat()
            day_a = tx_now.astimezone(timezone.utc).date()
            next_day_a = day_a + timedelta(days=1)
            as_of_a = datetime.combine(next_day_a, time.min, timezone.utc).isoformat()
            effective_a = datetime.combine(day_a - timedelta(days=1), time.min, timezone.utc).isoformat()
            expiry_a = (tx_now.astimezone(timezone.utc) + timedelta(hours=2)).isoformat()

            seeded_a = _seed_store_a_cost_case(
                ctx.conn, store_a=store_a, occurred_at=occurred_a, effective_at=effective_a
            )
            sources_a = build_store_sources(
                ctx.conn, tenant_id=store_a, store_id=store_a, timezone="UTC",
                as_of=as_of_a, version=_SOURCE_VERSION,
            )
            period_a = calculate_periods(
                sources_a, tenant_id=store_a, store_id=store_a, case_id=seeded_a["case_converted"],
                boundaries=(day_a, next_day_a), minimum_sample=1,
            )[0]
            prof_a_twd = next(
                r for r in period_a
                if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD"
            )
            prof_a_unpriced = next(
                r for r in period_a
                if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] is None
            )
            insight_a_twd = svc.record_observation(ctx.conn, **prof_a_twd)
            insight_a_unpriced = svc.record_observation(ctx.conn, **prof_a_unpriced)
            policy_work_a = _create_running_work(
                ctx.conn, tenant_id=store_a, case_id=seeded_a["case_converted"]
            )
            _, grant_item_a = _grant_standing_policy(
                ctx.conn, tenant_id=store_a, policy_work_id=policy_work_a, employee=employee_a,
                target=target_a, account="ota-acct-a", expiry=expiry_a, now_iso=occurred_a, max_uses=1,
            )
            auth_source_a = _make_authority(employee_a)
            auth_svc_a = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_a, authority=auth_source_a)
            )
            launched_a = svc.launch_improvement_work(
                ctx.conn,
                tenant_id=store_a,
                case_id=seeded_a["case_converted"],
                business_key=shared_key,
                objective="Store A improvement",
                insight_id=insight_a_twd["id"],
                evidence_refs=[{"kind": "operating_insight", "insight_id": insight_a_twd["id"]}],
                hypothesis_refs=[],
                content_diff={"description": "Store A pickup"},
                cost_impact={"known_cost_twd_minor_units": 162, "unpriced_cost_count": 2},
                shared_resource_impact={"desk": "store a desk"},
                required_material=[],
                principal=principal_a,
                operation="publication.update",
                purpose="CONTENT_UPDATE",
                data_purpose="channel_update",
                target_type="SERVICE",
                target_id=target_a,
                target_revision=1,
                service_or_policy_version="content-v1",
                manifest_items=[grant_item_a],
                expires_at=expiry_a,
                now=occurred_a,
                customer_impact="Store A update",
                commercial_commitment_change=False,
                authorization_service=auth_svc_a,
                authority=auth_source_a,
            )

        # Store B (JPY, fully priced, shares business_key with Store A).
        scope_b = write_session.switch(store_b)
        with write_session.command(scope_b) as ctx:
            tx_b_now = ctx.conn.execute("SELECT now()").fetchone()[0]
            occurred_b = tx_b_now.astimezone(timezone.utc).isoformat()
            day_b = tx_b_now.astimezone(timezone.utc).date()
            next_day_b = day_b + timedelta(days=1)
            as_of_b_dt = datetime.combine(next_day_b, time.min, timezone.utc)
            as_of_b = as_of_b_dt.isoformat()
            effective_b = datetime.combine(day_b - timedelta(days=1), time.min, timezone.utc).isoformat()
            expiry_b = (tx_b_now.astimezone(timezone.utc) + timedelta(hours=2)).isoformat()

            case_b = _create_case(ctx.conn, tenant_id=store_b, case_id=_uid(), archive=True)
            work_b = _create_completed_work(ctx.conn, tenant_id=store_b, case_id=case_b, occurred_at=occurred_b)
            order_b = _create_order_chain(
                ctx.conn, tenant_id=store_b, case_id=case_b, currency="JPY", scale=_JPY_SCALE,
                captured=5000, refunded=0, created_at=occurred_b,
            )
            contract_b = _create_contract(
                ctx.conn, tenant_id=store_b, currency="JPY", scale=_JPY_SCALE,
                effective_at=effective_b, work_rate=40,
            )
            _record_commission(
                ctx.conn, tenant_id=store_b, order_id=order_b, contract_version_id=contract_b["id"],
                amount=500, currency="JPY", scale=_JPY_SCALE, occurred_at=occurred_b,
            )
            charge_result(ctx.conn, contract_id=_CONTRACT_ID, kind="WORK_COMPLETED", source_id=work_b)
            cost_b = billing_repository.record_operational_cost(
                ctx.conn,
                tenant_id=store_b,
                cost_id=_uid(),
                case_id=case_b,
                order_id=order_b,
                business_key="cost:b:model",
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
                provider_usage_ref="prov:b:model:1",
                occurred_at=occurred_b,
                evidence={"synthetic": True, "store": "b"},
            )
            sources_b = build_store_sources(
                ctx.conn, tenant_id=store_b, store_id=store_b, timezone="UTC",
                as_of=as_of_b, version=_SOURCE_VERSION,
            )
            period_b = calculate_periods(
                sources_b, tenant_id=store_b, store_id=store_b, case_id=case_b,
                boundaries=(day_b, next_day_b), minimum_sample=1,
            )[0]
            prof_b_jpy = next(
                r for r in period_b
                if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "JPY"
            )
            insight_b_jpy = svc.record_observation(ctx.conn, **prof_b_jpy)
            policy_work_b = _create_running_work(ctx.conn, tenant_id=store_b, case_id=case_b)
            _, grant_item_b = _grant_standing_policy(
                ctx.conn, tenant_id=store_b, policy_work_id=policy_work_b, employee=employee_b,
                target=target_b, account="ota-acct-b", expiry=expiry_b, now_iso=occurred_b, max_uses=1,
            )
            auth_source_b = _make_authority(employee_b)
            auth_svc_b = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_b, authority=auth_source_b)
            )
            launched_b = svc.launch_improvement_work(
                ctx.conn,
                tenant_id=store_b,
                case_id=case_b,
                business_key=shared_key,
                objective="Store B improvement",
                insight_id=insight_b_jpy["id"],
                evidence_refs=[{"kind": "operating_insight", "insight_id": insight_b_jpy["id"]}],
                hypothesis_refs=[],
                content_diff={"description": "Store B pickup"},
                cost_impact={"known_cost_jpy_minor_units": 530},
                shared_resource_impact={"desk": "store b desk"},
                required_material=[],
                principal=principal_b,
                operation="publication.update",
                purpose="CONTENT_UPDATE",
                data_purpose="channel_update",
                target_type="SERVICE",
                target_id=target_b,
                target_revision=1,
                service_or_policy_version="content-v1",
                manifest_items=[grant_item_b],
                expires_at=expiry_b,
                now=occurred_b,
                customer_impact="Store B update",
                commercial_commitment_change=False,
                authorization_service=auth_svc_b,
                authority=auth_source_b,
            )
    finally:
        conn_write.close()

    conn_read, read_session = _open_session(cost_work_stores)
    try:
        store_a_ids = {
            seeded_a["case_converted"],
            seeded_a["order_twd"],
            seeded_a["model_cost"]["id"],
            seeded_a["human_cost"]["id"],
            seeded_a["query_cost"]["id"],
            seeded_a["usd_incomplete_model"]["id"],
            insight_a_twd["id"],
            insight_a_unpriced["id"],
            launched_a["work"]["id"],
            launched_a["proposal"]["id"],
            launched_a["authorization"]["id"],
        }
        store_b_ids = {
            case_b,
            order_b,
            cost_b["id"],
            insight_b_jpy["id"],
            launched_b["work"]["id"],
            launched_b["proposal"]["id"],
            launched_b["authorization"]["id"],
        }

        scope_b = read_session.switch(store_b)
        details_b = read_details(read_session, scope_b, before=as_of_b_dt)
        assert details_b["missing_count"] == 0

        with read_session.command(scope_b) as ctx:
            counts_b_before = _table_counts(ctx.conn)
            for table, expected_tenant_col in (
                ("operating_insight", "tenant_id"),
                ("change_proposal", "tenant_id"),
                ("work", "tenant_id"),
                ("work_context", "tenant_id"),
                ("execution_task", "tenant_id"),
                ("execution_authorization", "tenant_id"),
                ("authorization_use", "tenant_id"),
                ("operational_cost_record", "tenant_id"),
            ):
                rows = ctx.conn.execute(f"SELECT {expected_tenant_col}::text, id::text FROM {table}").fetchall()
                assert {r[0] for r in rows} == {store_b}
                assert not ({r[1] for r in rows} & store_a_ids)

            assert insight_repository.get_proposal(
                ctx.conn, tenant_id=store_b, proposal_id=launched_a["proposal"]["id"]
            ) is None
            assert insight_repository.get_proposal(
                ctx.conn, tenant_id=store_a, proposal_id=launched_a["proposal"]["id"]
            ) is None
            assert insight_repository.read_proposal_execution_state(
                ctx.conn, tenant_id=store_b, proposal_id=launched_a["proposal"]["id"]
            ) is None
            assert work_repository.get_work(
                ctx.conn, tenant_id=store_b, work_id=launched_a["work"]["id"]
            ) is None
            assert execution_repository.list_tasks_for_work(
                ctx.conn, tenant_id=store_b, work_id=launched_a["work"]["id"]
            ) == []
            with pytest.raises(InsightError, match="PROPOSAL_NOT_FOUND"):
                svc.review_improvement_effect(
                    ctx.conn,
                    tenant_id=store_b,
                    proposal_id=launched_a["proposal"]["id"],
                    revision=launched_a["proposal"]["revision"],
                    now=occurred_b,
                )
            b_sources = build_store_sources_for_context(
                ctx, timezone="UTC", as_of=as_of_b, version=_SOURCE_VERSION
            )
            b_periods = calculate_periods(
                b_sources, tenant_id=store_b, store_id=store_b, case_id=case_b,
                boundaries=(day_b, next_day_b), minimum_sample=1,
            )
            serialized_b = repr(b_periods)
            assert all(identifier not in serialized_b for identifier in store_a_ids)
            assert "TWD" not in serialized_b

        # Cross-tenant write attempts (isolated in separate StoreSession commands).
        base_b_launch = dict(
            tenant_id=store_b,
            business_key="imp:b-cross-attempt",
            objective="Cross-tenant test",
            evidence_refs=[{"kind": "operating_insight", "insight_id": insight_a_twd["id"]}],
            hypothesis_refs=[],
            content_diff={"description": "cross"},
            cost_impact={"known_cost_jpy_minor_units": 10},
            shared_resource_impact={"desk": "store b"},
            required_material=[],
            principal=principal_b,
            operation="publication.update",
            purpose="CONTENT_UPDATE",
            data_purpose="channel_update",
            target_type="SERVICE",
            target_id=target_b,
            target_revision=1,
            service_or_policy_version="content-v1",
            manifest_items=[grant_item_b],
            expires_at=expiry_b,
            now=occurred_b,
            customer_impact="cross test",
            commercial_commitment_change=False,
        )
        with read_session.command(scope_b) as ctx:
            with pytest.raises(InsightError, match="CASE_NOT_FOUND"):
                svc.launch_improvement_work(
                    ctx.conn,
                    **(base_b_launch | {"case_id": seeded_a["case_converted"], "insight_id": None}),
                )

        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            with read_session.command(scope_b) as ctx:
                svc.launch_improvement_work(
                    ctx.conn,
                    **(base_b_launch | {
                        "case_id": case_b,
                        "insight_id": insight_a_twd["id"],
                        "evidence_refs": [{"kind": "operating_insight", "insight_id": insight_b_jpy["id"]}],
                    }),
                )

        with read_session.command(scope_b) as ctx:
            with pytest.raises(InsightError, match="IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"):
                svc.launch_improvement_work(
                    ctx.conn,
                    **(base_b_launch | {"case_id": case_b, "insight_id": None}),
                )

        with read_session.command(scope_b) as ctx:
            with pytest.raises(InsightError, match="IMPROVEMENT_TARGET_SCOPE_MISMATCH"):
                svc.launch_improvement_work(
                    ctx.conn,
                    **(base_b_launch | {"case_id": case_b, "insight_id": None, "target_id": target_a}),
                )

        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            with read_session.command(scope_b) as ctx:
                svc.record_observation(
                    ctx.conn,
                    **(prof_b_jpy | {"tenant_id": store_b, "case_id": seeded_a["case_converted"]}),
                )

        with read_session.command(scope_b) as ctx:
            cross_auth_source = _make_authority(employee_b)
            cross_auth_svc = AuthorizationService(
                PostgresAuthorizationRepository(ctx.conn, tenant_id=store_b, authority=cross_auth_source)
            )
            with pytest.raises(AuthorizationError) as precheck_err:
                cross_auth_svc.precheck_before_dispatch(
                    tenant_id=store_b,
                    authorization_id=launched_a["authorization"]["id"],
                    now=occurred_b,
                )
            assert precheck_err.value.code == "CROSS_TENANT_REFERENCE_REJECTED"

            with pytest.raises(AuthorizationError) as consume_err:
                cross_auth_svc.consume_authorization_use(
                    tenant_id=store_b,
                    authorization_id=launched_a["authorization"]["id"],
                    root_task_id=ref(store_b, _uid()),
                    root_business_key=shared_key,
                    request_hash="0" * 64,
                    used_at=occurred_b,
                    now=occurred_b,
                )
            assert consume_err.value.code == "CROSS_TENANT_REFERENCE_REJECTED"

            assert _table_counts(ctx.conn) == counts_b_before

        # Switch back to Store A: Store A retains its exact observations, zero Store B leakage, unpriced != 0.
        scope_a = read_session.switch(store_a)
        with read_session.command(scope_a) as ctx:
            rows_a = _read_insight_rows(ctx.conn)
            assert {r["id"] for r in rows_a} == {insight_a_twd["id"], insight_a_unpriced["id"]}
            assert not ({r["id"] for r in rows_a} & store_b_ids)
            serialized_a = repr(rows_a)
            assert all(identifier not in serialized_a for identifier in store_b_ids)
            assert "JPY" not in serialized_a
            unpriced_row = next(r for r in rows_a if r["id"] == insight_a_unpriced["id"])
            assert unpriced_row["numerator"]["value"] is None
            assert unpriced_row["numerator"]["known_cost"] is None
            assert unpriced_row["coverage"]["unpriced_non_order_cost_source_ids"] == [seeded_a["query_cost"]["id"]]
            assert unpriced_row["coverage"]["missing_costs"] == {"query": 1}
    finally:
        conn_read.close()
