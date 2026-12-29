"""PostgreSQL end-to-end acceptance tests for FV1-IMPROVEMENT (0001-0014, app_role, StoreSession)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import time
from uuid import uuid4

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import (
    approval_repository,
    billing_repository,
    case_repository,
    execution_repository,
    full_v1,
    insight_repository,
    publication_repository,
    work_repository,
)
from db.seeds import full_v1 as seed
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.execution import engine
from services.insights import (
    FxRate,
    InsightError,
    InsightService,
    StoreImprovementAuthority,
    build_four_axis_overview,
    build_store_sources_for_context,
    summarize_customer_breakdown,
    summarize_operations_breakdown,
)
from services.insights.improvement_metrics import Order, Source, calculate_observations
from services.publication.schedule import prepare
from services.workbench.repository import _work_to_wire
from services.workbench.schema_validation import validate_work
from tests.db.full_v1_source_context.test_context import fact, install, put, stores  # noqa: F401
from tests.db.test_insight_workflow import _approval


def _uid() -> str:
    return str(uuid4())


def _create_order_chain(conn, *, tenant_id: str, case_id: str, currency: str, scale: str,
                        captured: int, refunded: int, created_at: str) -> str:
    quote_id, order_id, payment_id = _uid(), _uid(), _uid()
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
        # Keep refund.updated_at consistent inside the seeded test window (trigger sets now() on update).
    return order_id


def test_four_axis_db_sources_dedupe_and_gaps(stores):
    session, north, south = stores
    t_a, t_b = north["store"], south["store"]
    now = datetime.now(timezone.utc)
    day = now.date()
    next_day = day + timedelta(days=1)
    as_of = (now + timedelta(minutes=5)).isoformat()
    created = now.isoformat()

    with session.command(session.switch(t_a)) as ctx:
        conn = ctx.conn
        c_auto, c_rescued, c_complaint, c_silent = _uid(), _uid(), _uid(), _uid()
        for cid, ctype, topic in (
            (c_auto, "BOOKING", "pickup"),
            (c_rescued, "REFUND", "refund"),
            (c_complaint, "COMPLAINT", "service"),
            (c_silent, "INQUIRY", "pickup"),
        ):
            case_repository.create_case(
                conn, tenant_id=t_a, case_id=cid, case_type=ctype, demand_revision=1,
                current_owner={"actor_kind": "AI_AGENT"}, next_step={"topic": topic},
            )
        conn.execute(
            "UPDATE case_record SET status = 'ARCHIVED' WHERE tenant_id = %s AND id = %s",
            (t_a, c_auto),
        )
        conn.execute(
            """INSERT INTO complaint
                   (tenant_id, id, case_id, status, verification_state, requested_outcome)
               VALUES (%s, %s, %s, 'OPEN', 'UNVERIFIED', '{"kind":"review"}')""",
            (t_a, _uid(), c_complaint),
        )

        # Orders: one TWD captured+refunded with commission+INCOMPLETE cost, one USD captured.
        ord_twd = _create_order_chain(
            conn, tenant_id=t_a, case_id=c_auto, currency="TWD", scale="twd-v1",
            captured=1200, refunded=200, created_at=created,
        )
        _create_order_chain(
            conn, tenant_id=t_a, case_id=c_rescued, currency="USD", scale="usd-v1",
            captured=100, refunded=0, created_at=created,
        )
        billing_repository.record_order_attribution(
            conn, tenant_id=t_a, order_id=ord_twd, attribution_kind="CHANNEL_CUSTOMER",
            source_channel="OTA", source_customer_ref=None, evidence={"src": "ota"}, attributed_at=created,
        )
        contract_id = _uid()
        billing_repository.create_contract_version(
            conn, tenant_id=t_a, contract_version_id=contract_id, contract_id="c-ota",
            version=1, terms={"rate": 1}, terms_hash=payload_hash({"rate": 1}),
            currency="TWD", currency_scale_ref="twd-v1", effective_at="2000-01-01T00:00:00Z",
        )
        billing_repository.record_settlement_entry(
            conn, tenant_id=t_a, entry_id=_uid(), order_id=ord_twd, contract_version_id=contract_id,
            attribution_kind="CHANNEL_CUSTOMER", entry_kind="CHANNEL_COMMISSION",
            business_key=f"comm:{ord_twd}", amount_minor_units=100, currency="TWD",
            currency_scale_ref="twd-v1", basis={"order": ord_twd}, occurred_at=created,
        )
        billing_repository.record_operational_cost(
            conn, tenant_id=t_a, cost_id=_uid(), case_id=c_auto, order_id=ord_twd,
            business_key=f"cost:{ord_twd}:model", request_hash="1" * 64, cost_kind="MODEL",
            outcome="SUCCEEDED", cost_status="INCOMPLETE", manual_remediation=False,
            quantity="1", unit="call", amount_minor_units=None, currency=None,
            currency_scale_ref=None, provider_usage_ref=None, occurred_at=created, evidence={},
        )

        # Works: one verified AI-automated, one completed WITH manual human cost remediation.
        w_auto, w_rescued = _uid(), _uid()
        ev_auto, ev_rescued = _uid(), _uid()
        for wid, cid, eid in ((w_auto, c_auto, ev_auto), (w_rescued, c_rescued, ev_rescued)):
            work_repository.create_work(
                conn, tenant_id=t_a, work_id=wid, case_id=cid, work_type="BOOKING",
                objective="test", completion_contract_version="v1", completion_conditions=[],
                principal={"actor_kind": "AI_AGENT"}, status="RUNNING",
            )
            work_repository.create_completion_evidence(
                conn, tenant_id=t_a, evidence_id=eid, work_id=wid,
                evidence_type="SUPPLIER_BOOKING_CONFIRMATION", environment="MOCK",
                external_ref=f"ext:{wid}", observed_at=created, verified_at=created, verifier_version="v1",
            )
            work_repository.update_work_status(
                conn, tenant_id=t_a, work_id=wid, expected_revision=1, new_status="COMPLETED",
                completion_record={"completed_at": created, "evidence_refs": [{"tenant_id": t_a, "id": eid}]},
            )
        work_repository.append_work_event(
            conn, tenant_id=t_a, work_id=w_auto, event_type="work.timing_measured",
            schema_version="1.0",
            payload={"ai_processing_minutes": 1, "external_wait_minutes": 20, "released_minutes": 12},
            occurred_at=created,
        )
        human_cost_id = _uid()
        billing_repository.record_operational_cost(
            conn, tenant_id=t_a, cost_id=human_cost_id, case_id=c_rescued, order_id=None,
            business_key=f"cost:{w_rescued}:human", request_hash="2" * 64, cost_kind="HUMAN",
            outcome="SUCCEEDED", cost_status="ACTUAL", manual_remediation=True,
            quantity="10", unit="minute", amount_minor_units=50, currency="TWD",
            currency_scale_ref="twd-v1", provider_usage_ref=None, occurred_at=created, evidence={},
        )

        db_sources = build_store_sources_for_context(
            ctx, timezone="UTC", as_of=as_of, version="db-v1",
            required_cost_kinds=("fulfillment",),
        )
        # External OTA snapshot repeats the SAME verified order (ord_twd) and must deduplicate.
        dup_ota = Source(
            tenant_id=t_a, store_id=t_a, ref="external:ota", version="ota-1",
            updated_at=as_of, timezone="UTC", kind="order",
            rows=(Order(
                id="ota-local-1", at=created, currency="TWD", currency_scale_ref="twd-v1",
                revenue=1200, refund=200, costs={"commission": 100},
                verified_order_id=ord_twd,
            ),),
        )
        obs = calculate_observations(
            (*db_sources, dup_ota), tenant_id=t_a, store_id=t_a, case_id=c_auto,
            start=day, end=next_day, minimum_sample=1,
        )
        rev_twd = next(r for r in obs if r["metric_key"] == "refund_adjusted_revenue" and r["numerator"]["currency"] == "TWD")
        # Deduplicated: 1200 - 200 = 1000, denominator = 1 (not 2!).
        assert rev_twd["numerator"]["value"] == 1000
        assert rev_twd["denominator"]["value"] == 1
        prof_twd = next(r for r in obs if r["metric_key"] == "known_cost_contribution" and r["numerator"]["currency"] == "TWD")
        assert prof_twd["numerator"]["value"] == 850  # 1000 - 100 known commission - 50 non-order human remediation
        assert prof_twd["numerator"]["known_cost"] == 150  # 100 commission + 50 HUMAN/ACTUAL counted once
        assert prof_twd["denominator"]["value"] == 1
        assert prof_twd["coverage"]["non_order_cost_source_ids"] == [human_cost_id]
        assert prof_twd["coverage"]["missing_costs"] == {"fulfillment": 1, "model": 1}

        ops_row = next(r for r in obs if r["metric_key"] == "fully_automated_rate")
        assert ops_row["numerator"]["value"] == 1  # w_rescued excluded due to HUMAN cost
        assert ops_row["numerator"]["released_minutes"] == 12
        assert "cash" not in str(ops_row)

        ops_breakdown = summarize_operations_breakdown(
            insight_repository.read_improvement_work_rows(conn, tenant_id=t_a, as_of=as_of)
        )
        assert ops_breakdown["manual_recovery_excluded_count"] == 1
        assert ops_breakdown["capacity_note"] == "released_capacity_minutes_is_not_cash_savings"

        cust_breakdown = summarize_customer_breakdown(
            insight_repository.read_improvement_case_rows(conn, tenant_id=t_a, as_of=as_of)
        )
        assert cust_breakdown["resolved_count"] == 1
        assert cust_breakdown["unresolved_count"] == 1  # open complaint
        assert cust_breakdown["unknown_outcome_count"] >= 1  # silent inquiry

        overview_sep = build_four_axis_overview(obs)
        rev_bucket = next(b for b in overview_sep["currency_comparison"]["buckets"] if b["metric_key"] == "refund_adjusted_revenue")
        assert rev_bucket["presentation_mode"] == "SEPARATE_BY_CURRENCY"

        overview_fx = build_four_axis_overview(
            obs, target_currency="TWD", target_scale_ref="twd-v1", as_of=as_of,
            fx_rates=[FxRate("USD", "usd-v1", "TWD", "twd-v1", "30", "fx:test", "2000-01-01T00:00:00Z")],
        )
        rev_fx = next(b for b in overview_fx["currency_comparison"]["buckets"] if b["metric_key"] == "refund_adjusted_revenue")
        assert rev_fx["converted_total"]["value"] == 1000 + 100 * 30

    # Store B sees zero Store A orders/cases.
    with session.command(session.switch(t_b)) as ctx_b:
        other_sources = build_store_sources_for_context(ctx_b, timezone="UTC", as_of=as_of, version="db-v1")
        other_orders = next(s for s in other_sources if s.kind == "order").rows
        assert other_orders == ()


def test_policy_covered_work_vs_commercial_decision_and_idempotency(stores):
    session, north, south = stores
    t_a = north["store"]
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    expiry = (now + timedelta(hours=2)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": _uid()}
    ai_principal = {"actor_kind": "AI_AGENT", "actor_id": _uid()}
    target = ref(t_a, _uid())

    with session.command(session.switch(t_a)) as ctx:
        conn = ctx.conn
        auth_source = StoreImprovementAuthority(
            permits_fn=lambda tenant, actor, action, vref, rid: (
                actor.get("actor_kind") == "AI_AGENT" if action == "execute" else actor == employee
            ),
        )
        auth_svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=t_a, authority=auth_source))

        # Create real AUTHORITY_GRANT policy covering publication.update with max_uses=1.
        policy_work = north["work"]
        grant_item = {
            "item_id": "pub-item",
            "operation": "publication.update",
            "purpose": "CONTENT_UPDATE",
            "channel": "OTA",
            "account": north["account"],
            "resource_ref": target,
            "resource_revision": 1,
            "expires_at": expiry,
        }
        grant_payload = {
            "schema_version": "1.0",
            "canonicalization_version": "travel-canonical-json-v1",
            "tenant_id": t_a,
            "purpose": "CONTENT_UPDATE",
            "target_type": "SERVICE",
            "target_id": target,
            "target_revision": 1,
            "work_id": ref(t_a, policy_work),
            "root_business_key": "policy:content-update-1",
            "operation": "publication.update",
            "service_or_policy_version": "content-v1",
            "expires_at": expiry,
            "data_purpose": "channel_update",
            "manifest_items": [grant_item],
            "customer_impact": "Clarify existing pickup info",
            "required_consent_refs": [],
            "approval_option_id": "grant",
            "max_uses": 1,
            "principal_kind": "AI_AGENT",
        }
        dec, nonce = auth_svc.create_decision(
            tenant_id=t_a, work_id=ref(t_a, policy_work), decision_type="AUTHORITY_GRANT",
            options=[{"option_id": "grant", "description": "Grant routine content updates"}],
            display_payload=grant_payload, target_revision=1, expires_at=expiry,
            requested_role="EMPLOYEE", created_at=now_iso,
        )
        auth_svc.approve_decision(
            tenant_id=t_a, decision_id=dec["id"], expected_revision=1,
            selected_option_id="grant", nonce_id=nonce, approved_by=employee,
            verified_actor_ref="emp:verified", scope_manifest=[grant_item],
            approved_at=now_iso, idempotency_key=_uid(),
        )

        svc = InsightService()
        common = dict(
            tenant_id=t_a,
            case_id=north["case"],
            insight_id=None,
            evidence_refs=[{"ref": "insight:pickup"}],
            hypothesis_refs=[],
            cost_impact={"labor": "5"},
            shared_resource_impact={"desk": "fewer repeat questions"},
            principal={"actor_kind": "AI_AGENT", "actor_id": _uid()},
            operation="publication.update",
            purpose="CONTENT_UPDATE",
            data_purpose="channel_update",
            target_type="SERVICE",
            target_id=target,
            target_revision=1,
            service_or_policy_version="content-v1",
            manifest_items=[grant_item],
            expires_at=expiry,
            now=now_iso,
            customer_impact="Clarify existing pickup info",
            authorization_service=auth_svc,
            authority=auth_source,
        )

        # 1) Within policy -> durable Work RUNNING + ExecutionAuthorization + ExecutionTask bound.
        first = svc.launch_improvement_work(
            conn, business_key="imp:pickup-1", objective="Clarify pickup",
            content_diff={"description": "Pickup at North Gate"},
            required_material=[], commercial_commitment_change=False, **common,
        )
        assert first["mode"] == "POLICY_AUTHORIZED"
        assert first["work"]["status"] == "RUNNING"
        validate_work(_work_to_wire(first["work"]))
        assert auth_source.current(t_a, first["work"]["id"], "imp:pickup-1")["work_revision"] == first["work"]["revision"]
        assert first["authorization"]["grant_refs"]
        assert first["execution_tasks"][0]["authorization_use_id"] == first["authorization_use"]["id"]

        # Idempotent replay returns exact same Work/Proposal without creating duplicates.
        replay = svc.launch_improvement_work(
            conn, business_key="imp:pickup-1", objective="Clarify pickup",
            content_diff={"description": "Pickup at North Gate"},
            required_material=[], commercial_commitment_change=False, **common,
        )
        assert replay["replayed"] is True
        assert replay["work"]["id"] == first["work"]["id"]
        assert replay["proposal"]["id"] == first["proposal"]["id"]

        with pytest.raises(InsightError, match="IMPROVEMENT_IDEMPOTENCY_CONFLICT"):
            svc.launch_improvement_work(
                conn, business_key="imp:pickup-1", objective="Clarify pickup",
                content_diff={"description": "Altered"},
                required_material=[], commercial_commitment_change=False, **common,
            )

        # 2) Commercial commitment change -> WAITING_DECISION + prepared material request, no write task.
        req_mat = [{"requirement_id": "banner", "purpose": "MARKETING", "channel": "OTA", "language": "zh"}]
        commercial = svc.launch_improvement_work(
            conn, business_key="imp:discount-1", objective="Offer discount",
            content_diff={"description": "15% off"},
            required_material=req_mat, missing_material_channels=["OTA"],
            commercial_commitment_change=True, **common,
        )
        assert commercial["mode"] == "REQUIRES_DECISION"
        assert commercial["decision_reason"] == "COMMERCIAL_COMMITMENT_CHANGE"
        assert commercial["work"]["status"] == "WAITING_DECISION"
        assert commercial["decision"]["status"] == "PENDING"
        validate_work(_work_to_wire(commercial["work"]))
        assert commercial["work"]["waiting_decision"] == {"decision_ref": ref(t_a, commercial["decision"]["id"])}
        assert commercial["decision"]["display_payload"]["work_revision"] == commercial["work"]["revision"] + 1
        assert auth_source.current(t_a, commercial["work"]["id"], "imp:discount-1") == commercial["decision"]["display_payload"]
        assert payload_hash(commercial["decision"]["display_payload"]) == commercial["decision"]["payload_hash"]
        assert commercial["authorization"] is None
        assert commercial["execution_tasks"] == []
        assert commercial["missing_material"] == req_mat
        commercial_events = work_repository.list_work_events(conn, tenant_id=t_a, work_id=commercial["work"]["id"])
        assert [e["event_type"] for e in commercial_events] == ["improvement.decision_requested"]
        assert commercial_events[0]["payload"] == {
            "proposal_id": commercial["proposal"]["id"],
            "decision_id": commercial["decision"]["id"],
            "reason": "COMMERCIAL_COMMITMENT_CHANGE",
            "decision_revision": 1,
            "requested_role": "EMPLOYEE",
            "expires_at": expiry,
            "proposal_revision": 1,
            "missing_material_count": 1,
            "cost_impact": {"labor": "5"},
            "shared_resource_impact": {"desk": "fewer repeat questions"},
        }
        commercial_replay = svc.launch_improvement_work(
            conn, business_key="imp:discount-1", objective="Offer discount",
            content_diff={"description": "15% off"},
            required_material=req_mat, missing_material_channels=["OTA"],
            commercial_commitment_change=True, **common,
        )
        assert commercial_replay["replayed"] is True
        assert commercial_replay["work"]["id"] == commercial["work"]["id"]
        assert commercial_replay["decision"]["id"] == commercial["decision"]["id"]
        assert commercial_replay["execution_tasks"] == []

        # 3) Policy max_uses exhausted -> WAITING_DECISION (OUTSIDE_STANDING_POLICY).
        exhausted = svc.launch_improvement_work(
            conn, business_key="imp:pickup-2", objective="Second routine update",
            content_diff={"description": "Another clarification"},
            required_material=[], commercial_commitment_change=False, **common,
        )
        assert exhausted["mode"] == "REQUIRES_DECISION"
        assert exhausted["decision_reason"] == "OUTSIDE_STANDING_POLICY"
        assert exhausted["work"]["status"] == "WAITING_DECISION"
        validate_work(_work_to_wire(exhausted["work"]))
        assert exhausted["work"]["waiting_decision"] == {"decision_ref": ref(t_a, exhausted["decision"]["id"])}
        assert exhausted["decision"]["display_payload"]["work_revision"] == exhausted["work"]["revision"] + 1
        assert auth_source.current(t_a, exhausted["work"]["id"], "imp:pickup-2") == exhausted["decision"]["display_payload"]
        assert payload_hash(exhausted["decision"]["display_payload"]) == exhausted["decision"]["payload_hash"]
        exhausted_events = work_repository.list_work_events(conn, tenant_id=t_a, work_id=exhausted["work"]["id"])
        assert [e["event_type"] for e in exhausted_events] == ["improvement.decision_requested"]
        assert exhausted_events[0]["payload"]["reason"] == "OUTSIDE_STANDING_POLICY"
        assert exhausted_events[0]["payload"]["decision_revision"] == 1
        assert exhausted_events[0]["payload"]["requested_role"] == "EMPLOYEE"
        assert exhausted_events[0]["payload"]["expires_at"] == expiry
        assert exhausted_events[0]["payload"]["proposal_revision"] == 1
        assert exhausted_events[0]["payload"]["missing_material_count"] == 0
        assert exhausted_events[0]["payload"]["cost_impact"] == {"labor": "5"}
        assert exhausted_events[0]["payload"]["shared_resource_impact"] == {"desk": "fewer repeat questions"}


def test_improvement_decision_approval_execution_binding_and_fail_closed_guards(stores):
    session, north, south = stores
    t_a, t_b = north["store"], south["store"]
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    expiry = (now + timedelta(hours=2)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": _uid()}
    ai_principal = {"actor_kind": "AI_AGENT", "actor_id": _uid()}
    target = ref(t_a, _uid())
    grant_item = {
        "item_id": "pub-item",
        "operation": "publication.update",
        "purpose": "CONTENT_UPDATE",
        "channel": "OTA",
        "account": north["account"],
        "resource_ref": target,
        "resource_revision": 1,
        "expires_at": expiry,
    }
    svc = InsightService()

    def _make_auth(conn, tenant_id):
        source = StoreImprovementAuthority(
            permits_fn=lambda tenant, actor, action, vref, rid: (
                actor.get("actor_kind") == "AI_AGENT" if action == "execute" else actor == employee
            ),
        )
        return source, AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant_id, authority=source))

    with session.command(session.switch(t_a)) as ctx:
        conn = ctx.conn
        auth_source, auth_svc = _make_auth(conn, t_a)
        owner_revision = conn.execute(
            "SELECT owner_revision FROM case_record WHERE tenant_id = %s AND id = %s",
            (t_a, north["case"]),
        ).fetchone()[0]

        # Seed an active standing grant so missing-material must bypass policy execution.
        grant_payload = {
            "schema_version": "1.0",
            "canonicalization_version": "travel-canonical-json-v1",
            "tenant_id": t_a,
            "purpose": "CONTENT_UPDATE",
            "target_type": "SERVICE",
            "target_id": target,
            "target_revision": 1,
            "work_id": ref(t_a, north["work"]),
            "root_business_key": "policy:missing-material-guard",
            "operation": "publication.update",
            "service_or_policy_version": "content-v1",
            "expires_at": expiry,
            "data_purpose": "channel_update",
            "manifest_items": [grant_item],
            "customer_impact": "Clarify pickup info",
            "required_consent_refs": [],
            "approval_option_id": "grant",
            "max_uses": 2,
            "principal_kind": "AI_AGENT",
        }
        g_dec, g_nonce = auth_svc.create_decision(
            tenant_id=t_a, work_id=ref(t_a, north["work"]), decision_type="AUTHORITY_GRANT",
            options=[{"option_id": "grant", "description": "Grant routine content updates"}],
            display_payload=grant_payload, target_revision=1, expires_at=expiry,
            requested_role="EMPLOYEE", created_at=now_iso,
        )
        auth_svc.approve_decision(
            tenant_id=t_a, decision_id=g_dec["id"], expected_revision=1,
            selected_option_id="grant", nonce_id=g_nonce, approved_by=employee,
            verified_actor_ref="emp:verified", scope_manifest=[grant_item],
            approved_at=now_iso, idempotency_key=_uid(),
        )

        common = dict(
            tenant_id=t_a,
            case_id=north["case"],
            insight_id=None,
            evidence_refs=[{"ref": "insight:pickup"}],
            hypothesis_refs=[],
            cost_impact={"labor": "5"},
            shared_resource_impact={"desk": "fewer repeat questions"},
            principal={"actor_kind": "AI_AGENT", "actor_id": _uid()},
            operation="publication.update",
            purpose="CONTENT_UPDATE",
            data_purpose="channel_update",
            target_type="SERVICE",
            target_id=target,
            target_revision=1,
            service_or_policy_version="content-v1",
            manifest_items=[grant_item],
            expires_at=expiry,
            now=now_iso,
            customer_impact="Clarify pickup info",
            authorization_service=auth_svc,
            authority=auth_source,
        )

        # A) Missing material rights bypass standing grant and bind post-approval rev 3.
        req_mat = [{"requirement_id": "photo", "purpose": "MARKETING", "channel": "OTA", "language": "zh"}]
        missing = svc.launch_improvement_work(
            conn, business_key="imp:missing-mat-1", objective="Update hero photo",
            content_diff={"description": "New photo"},
            required_material=req_mat, commercial_commitment_change=False, **common,
        )
        assert missing["mode"] == "REQUIRES_DECISION"
        assert missing["decision_reason"] == "MISSING_MATERIAL_RIGHTS"
        assert missing["work"]["status"] == "WAITING_DECISION"
        assert missing["work"]["revision"] == 2
        assert missing["decision"]["display_payload"]["work_revision"] == 3
        validate_work(_work_to_wire(missing["work"]))
        assert missing["execution_tasks"] == []
        assert execution_repository.list_tasks_for_work(conn, tenant_id=t_a, work_id=missing["work"]["id"]) == []
        missing_events = work_repository.list_work_events(conn, tenant_id=t_a, work_id=missing["work"]["id"])
        assert missing_events[0]["payload"]["missing_material_count"] == 1

        # B) Commercial decision -> approve -> RUNNING rev 3 -> authorize -> retry -> reread -> stale rev -> observe.
        obs_window = {
            "start": date(2026, 1, 2),
            "end": date(2026, 1, 3),
            "timezone": "UTC",
            "source_keys": [("order", "ota")],
            "minimum_sample": 2,
        }
        launched = svc.launch_improvement_work(
            conn, business_key="imp:commercial-flow-1", objective="Offer seasonal package",
            content_diff={"description": "10% off"}, required_material=[],
            commercial_commitment_change=True, observation_window=obs_window, **common,
        )
        w_id = launched["work"]["id"]
        dec = launched["decision"]
        assert launched["work"]["status"] == "WAITING_DECISION"
        assert launched["work"]["revision"] == 2
        assert dec["display_payload"]["work_revision"] == 3
        validate_work(_work_to_wire(launched["work"]))

        # Old revision (1) in authority.current must be rejected with zero side effects.
        auth_source.register_payload(t_a, w_id, "imp:commercial-flow-1", {**dec["display_payload"], "work_revision": 1})
        with pytest.raises(AuthorizationError) as stale_approve_exc:
            auth_svc.approve_decision(
                tenant_id=t_a, decision_id=dec["id"], expected_revision=1,
                selected_option_id="approve_improvement", nonce_id=launched["confirmation_nonce"],
                approved_by=employee, verified_actor_ref="emp:verified",
                scope_manifest=[grant_item], approved_at=now_iso, idempotency_key=_uid(),
            )
        assert stale_approve_exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"
        assert approval_repository.get_decision_request(conn, tenant_id=t_a, decision_id=dec["id"], revision=1)["status"] == "PENDING"
        assert execution_repository.list_tasks_for_work(conn, tenant_id=t_a, work_id=w_id) == []

        # Restore exact rev-3 payload; approve succeeds and idempotent replay returns same approval.
        auth_source.register_payload(t_a, w_id, "imp:commercial-flow-1", dec["display_payload"])
        approve_key = _uid()
        approval = auth_svc.approve_decision(
            tenant_id=t_a, decision_id=dec["id"], expected_revision=1,
            selected_option_id="approve_improvement", nonce_id=launched["confirmation_nonce"],
            approved_by=employee, verified_actor_ref="emp:verified",
            scope_manifest=[grant_item], approved_at=now_iso, idempotency_key=approve_key,
        )
        approval_replay = auth_svc.approve_decision(
            tenant_id=t_a, decision_id=dec["id"], expected_revision=1,
            selected_option_id="approve_improvement", nonce_id=launched["confirmation_nonce"],
            approved_by=employee, verified_actor_ref="emp:verified",
            scope_manifest=[grant_item], approved_at=now_iso, idempotency_key=approve_key,
        )
        assert approval_replay["id"] == approval["id"]

        # Issuing execution authorization while still WAITING_DECISION (rev 2) fails closed.
        with pytest.raises(AuthorizationError) as wait_exc:
            auth_svc.issue_execution_authorization(
                tenant_id=t_a, work_id=ref(t_a, w_id), root_business_key="imp:commercial-flow-1",
                capabilities=["publication.update"], manifest=[grant_item],
                approval_refs=[ref(t_a, approval["id"])], issued_at=now_iso, now=now_iso, expiry=expiry,
            )
        assert wait_exc.value.code == "AUTHORIZATION_STALE"

        # Transition WAITING_DECISION (rev 2) -> RUNNING (rev 3) and bind authorization + root task.
        running_work = work_repository.update_work_status(
            conn, tenant_id=t_a, work_id=w_id, expected_revision=2, new_status="RUNNING",
        )
        assert running_work["revision"] == 3
        validate_work(_work_to_wire(running_work))
        exec_auth = auth_svc.issue_execution_authorization(
            tenant_id=t_a, work_id=ref(t_a, w_id), root_business_key="imp:commercial-flow-1",
            capabilities=["publication.update"], manifest=[grant_item],
            approval_refs=[ref(t_a, approval["id"])], issued_at=now_iso, now=now_iso, expiry=expiry,
        )
        exec_auth_replay = auth_svc.issue_execution_authorization(
            tenant_id=t_a, work_id=ref(t_a, w_id), root_business_key="imp:commercial-flow-1",
            capabilities=["publication.update"], manifest=[grant_item],
            approval_refs=[ref(t_a, approval["id"])], issued_at=now_iso, now=now_iso, expiry=expiry,
        )
        assert exec_auth_replay["id"] == exec_auth["id"]

        task = execution_repository.create_execution_task(
            conn, tenant_id=t_a, task_id=_uid(), work_id=w_id, kind="ACTION",
            operation="publication.update", business_key="imp:commercial-flow-1",
            request_hash=dec["payload_hash"], request_snapshot=dec["display_payload"],
            postcondition_version="improvement-v1",
            postcondition={"proposal_id": launched["proposal"]["id"], "item_id": "pub-item"},
            deadline=expiry, owner_revision=owner_revision,
        )
        auth_use = auth_svc.consume_authorization_use(
            tenant_id=t_a, authorization_id=exec_auth["id"], root_task_id=ref(t_a, task["id"]),
            root_business_key="imp:commercial-flow-1", request_hash=dec["payload_hash"],
            used_at=now_iso, now=now_iso,
        )
        auth_use_replay = auth_svc.consume_authorization_use(
            tenant_id=t_a, authorization_id=exec_auth["id"], root_task_id=ref(t_a, task["id"]),
            root_business_key="imp:commercial-flow-1", request_hash=dec["payload_hash"],
            used_at=now_iso, now=now_iso,
        )
        assert auth_use_replay["id"] == auth_use["id"]
        auth_svc.precheck_before_dispatch(tenant_id=t_a, authorization_id=exec_auth["id"], now=now_iso)

        state = insight_repository.read_proposal_execution_state(
            conn, tenant_id=t_a, proposal_id=launched["proposal"]["id"],
        )
        assert state["work"]["id"] == w_id
        assert len(state["tasks"]) == 1
        assert state["tasks"][0]["authorization_use_id"] == auth_use["id"]
        executing_review = svc.review_improvement_effect(
            conn, tenant_id=t_a, proposal_id=launched["proposal"]["id"], revision=1,
            now="2026-01-02T12:00:00Z",
        )
        assert executing_review["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
        assert executing_review["execution"]["work_id"] == w_id
        assert executing_review["execution"]["work_revision"] == 3
        assert executing_review["execution"]["authorization_mode"] == "COMMERCIAL_DECISION"
        assert executing_review["observation"]["state"] == "OBSERVING"
        assert executing_review["causality"] == "not_established"
        assert executing_review["attribution_limit"] == "OBSERVED_CHANGE_ONLY_NO_CAUSAL_CLAIM"

        # Extra revision bump (3 -> 4 -> 5) invalidates the rev-3-bound authorization on dispatch precheck.
        verifying = work_repository.update_work_status(
            conn, tenant_id=t_a, work_id=w_id, expected_revision=3, new_status="VERIFYING",
        )
        assert verifying["revision"] == 4
        bumped = work_repository.update_work_status(
            conn, tenant_id=t_a, work_id=w_id, expected_revision=4, new_status="RUNNING",
        )
        assert bumped["revision"] == 5
        with pytest.raises(AuthorizationError) as bumped_exc:
            auth_svc.precheck_before_dispatch(tenant_id=t_a, authorization_id=exec_auth["id"], now=now_iso)
        assert bumped_exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"
        assert len(execution_repository.list_tasks_for_work(conn, tenant_id=t_a, work_id=w_id)) == 1

        # Complete with verified evidence and check insufficient-sample observation stays non-causal.
        ev_id = _uid()
        work_repository.create_completion_evidence(
            conn, tenant_id=t_a, evidence_id=ev_id, work_id=w_id, task_id=task["id"],
            evidence_type="OTA_PUBLICATION_READBACK", environment="MOCK",
            external_ref=f"ota:{w_id}", observed_at=now_iso, verified_at=now_iso,
            verifier_version="improvement-v1",
        )
        completed = work_repository.update_work_status(
            conn, tenant_id=t_a, work_id=w_id, expected_revision=5, new_status="COMPLETED",
            completion_conditions=[{
                "condition_id": "item:pub-item",
                "description": "分項 pub-item 具有已驗證的執行證據",
                "satisfied": True,
                "evidence_ref": ev_id,
            }],
            completion_record={
                "evidence_refs": [ref(t_a, ev_id)],
                "verifier_version": "improvement-v1",
                "completed_at": now_iso,
                "completion_contract_version": "improvement-v1",
            },
        )
        validate_work(_work_to_wire(completed))
        awaiting_obs = svc.review_improvement_effect(
            conn, tenant_id=t_a, proposal_id=launched["proposal"]["id"], revision=1,
            now="2026-01-02T12:00:00Z",
        )
        assert awaiting_obs["summary_state"] == "UPDATED_AWAITING_OBSERVATION"

        eval_now = "2026-01-03T00:00:00Z"
        ota_src = Source(
            tenant_id=t_a, store_id=t_a, ref="ota", version="v1",
            updated_at=eval_now, timezone="UTC", kind="order",
            rows=(
                Order("b1", "2026-01-01T10:00:00Z", "TWD", 1000, 0, {"commission": 100},
                      verified_order_id="v1", currency_scale_ref="twd-v1"),
                Order("o1", "2026-01-02T10:00:00Z", "TWD", 1200, 0, {"commission": 120},
                      verified_order_id="v2", currency_scale_ref="twd-v1"),
            ),
        )
        svc.evaluate_observation_window(
            conn, tenant_id=t_a, proposal_id=launched["proposal"]["id"], expected_revision=1,
            now=eval_now, sources=[ota_src],
        )
        observed = svc.review_improvement_effect(
            conn, tenant_id=t_a, proposal_id=launched["proposal"]["id"], revision=1, now=eval_now,
        )
        assert observed["summary_state"] == "OBSERVED_NOT_COMPARABLE"
        rev_comp = next(c for c in observed["observation"]["comparisons"] if c["metric_key"] == "refund_adjusted_revenue")
        assert "insufficient_sample" in rev_comp["caveats"]
        assert observed["causality"] == "not_established"
        assert observed["attribution_limit"] == "OBSERVED_CHANGE_ONLY_NO_CAUSAL_CLAIM"

        # C) Revoked approval cannot issue ExecutionAuthorization or tasks.
        revoked_launch = svc.launch_improvement_work(
            conn, business_key="imp:revoked-1", objective="Revoked promo",
            content_diff={"description": "5% off"}, required_material=[],
            commercial_commitment_change=True, **common,
        )
        rev_approval = auth_svc.approve_decision(
            tenant_id=t_a, decision_id=revoked_launch["decision"]["id"], expected_revision=1,
            selected_option_id="approve_improvement", nonce_id=revoked_launch["confirmation_nonce"],
            approved_by=employee, verified_actor_ref="emp:verified",
            scope_manifest=[grant_item], approved_at=now_iso, idempotency_key=_uid(),
        )
        work_repository.update_work_status(
            conn, tenant_id=t_a, work_id=revoked_launch["work"]["id"],
            expected_revision=2, new_status="RUNNING",
        )
        auth_svc.revoke_approval(
            tenant_id=t_a, approval_id=rev_approval["id"], revoked_by=employee,
            reason="policy hold", effective_at=now_iso, created_at=now_iso,
        )
        with pytest.raises(AuthorizationError) as rev_exc:
            auth_svc.issue_execution_authorization(
                tenant_id=t_a, work_id=ref(t_a, revoked_launch["work"]["id"]),
                root_business_key="imp:revoked-1", capabilities=["publication.update"],
                manifest=[grant_item], approval_refs=[ref(t_a, rev_approval["id"])],
                issued_at=now_iso, now=now_iso, expiry=expiry,
            )
        assert rev_exc.value.code == "AUTHORIZATION_REVOKED"
        assert execution_repository.list_tasks_for_work(conn, tenant_id=t_a, work_id=revoked_launch["work"]["id"]) == []
        assert conn.execute(
            "SELECT count(*) FROM execution_authorization WHERE tenant_id = %s AND work_id = %s",
            (t_a, revoked_launch["work"]["id"]),
        ).fetchone()[0] == 0

        # D) Expired decision fails closed on approval with zero side effects.
        db_now = conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc)
        short_expiry = (db_now + timedelta(seconds=1.5)).isoformat()
        short_item = {**grant_item, "expires_at": short_expiry}
        exp_common = {**common, "expires_at": short_expiry, "now": db_now.isoformat(), "manifest_items": [short_item]}
        exp_launch = svc.launch_improvement_work(
            conn, business_key="imp:expired-1", objective="Short-lived offer",
            content_diff={"description": "Flash deal"}, required_material=[],
            commercial_commitment_change=True, **exp_common,
        )
        deadline = datetime.fromisoformat(short_expiry)
        while conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc) <= deadline:
            time.sleep(0.1)
        time.sleep(0.1)
        with pytest.raises(AuthorizationError) as exp_exc:
            auth_svc.approve_decision(
                tenant_id=t_a, decision_id=exp_launch["decision"]["id"], expected_revision=1,
                selected_option_id="approve_improvement", nonce_id=exp_launch["confirmation_nonce"],
                approved_by=employee, verified_actor_ref="emp:verified",
                scope_manifest=[short_item], approved_at=short_expiry, idempotency_key=_uid(),
            )
        assert exp_exc.value.code == "AUTHORIZATION_STALE"
        assert execution_repository.list_tasks_for_work(conn, tenant_id=t_a, work_id=exp_launch["work"]["id"]) == []
        assert conn.execute(
            "SELECT count(*) FROM execution_authorization WHERE tenant_id = %s AND work_id = %s",
            (t_a, exp_launch["work"]["id"]),
        ).fetchone()[0] == 0

        # E) Prepare pending decision in store A for cross-tenant isolation check from store B.
        cross_launch = svc.launch_improvement_work(
            conn, business_key="imp:cross-tenant-1", objective="Store A only offer",
            content_diff={"description": "Store A deal"}, required_material=[],
            commercial_commitment_change=True, **common,
        )
        cross_decision_id = cross_launch["decision"]["id"]
        cross_nonce = cross_launch["confirmation_nonce"]
        cross_work_id = cross_launch["work"]["id"]
        approved_ref_a = ref(t_a, approval["id"])
        work_ref_a = ref(t_a, w_id)

    with session.command(session.switch(t_b)) as ctx_b:
        conn_b = ctx_b.conn
        _, auth_svc_b = _make_auth(conn_b, t_b)
        item_b = {**grant_item, "resource_ref": ref(t_b, _uid())}
        with pytest.raises(AuthorizationError) as xt_1:
            auth_svc_b.approve_decision(
                tenant_id=t_b, decision_id=cross_decision_id, expected_revision=1,
                selected_option_id="approve_improvement", nonce_id=cross_nonce,
                approved_by=employee, verified_actor_ref="emp:verified",
                scope_manifest=[item_b], approved_at=now_iso, idempotency_key=_uid(),
            )
        assert xt_1.value.code == "CROSS_TENANT_REFERENCE_REJECTED"
        with pytest.raises(AuthorizationError) as xt_2:
            auth_svc_b.approve_decision(
                tenant_id=t_a, decision_id=cross_decision_id, expected_revision=1,
                selected_option_id="approve_improvement", nonce_id=cross_nonce,
                approved_by=employee, verified_actor_ref="emp:verified",
                scope_manifest=[grant_item], approved_at=now_iso, idempotency_key=_uid(),
            )
        assert xt_2.value.code == "CROSS_TENANT_REFERENCE_REJECTED"
        with pytest.raises(AuthorizationError) as xt_3:
            auth_svc_b.issue_execution_authorization(
                tenant_id=t_b, work_id=work_ref_a, root_business_key="imp:commercial-flow-1",
                capabilities=["publication.update"], manifest=[item_b],
                approval_refs=[approved_ref_a], issued_at=now_iso, now=now_iso, expiry=expiry,
            )
        assert xt_3.value.code == "CROSS_TENANT_REFERENCE_REJECTED"
        with pytest.raises(AuthorizationError) as xt_4:
            auth_svc_b.issue_execution_authorization(
                tenant_id=t_b, work_id=ref(t_b, south["work"]), root_business_key="imp:cross-tenant-b",
                capabilities=["publication.update"], manifest=[item_b],
                approval_refs=[approved_ref_a], issued_at=now_iso, now=now_iso, expiry=expiry,
            )
        assert xt_4.value.code == "CROSS_TENANT_REFERENCE_REJECTED"
        assert execution_repository.list_tasks_for_work(conn_b, tenant_id=t_b, work_id=south["work"]) == []

    with session.command(session.switch(t_a)) as ctx_a:
        assert approval_repository.get_decision_request(
            ctx_a.conn, tenant_id=t_a, decision_id=cross_decision_id, revision=1
        )["status"] == "PENDING"
        assert execution_repository.list_tasks_for_work(ctx_a.conn, tenant_id=t_a, work_id=cross_work_id) == []
        assert ctx_a.conn.execute(
            "SELECT count(*) FROM execution_authorization WHERE tenant_id = %s AND work_id = %s",
            (t_a, cross_work_id),
        ).fetchone()[0] == 0


def test_followup_revision_defer_publication_and_effect_review(stores):
    session, north, south = stores
    t_a, t_b, account = north["store"], south["store"], north["account"]
    now = datetime.now(timezone.utc)
    service_id = _uid()
    svc = InsightService()

    with session.command(session.switch(t_a)) as ctx:
        conn = ctx.conn
        work_id = work_repository.create_work(
            conn, tenant_id=t_a, work_id=_uid(), case_id=north["case"], work_type="IMPROVEMENT",
            objective="Improve pickup info", completion_contract_version="improvement-v1",
            completion_conditions=[], principal={"actor_kind": "AI_AGENT"}, status="RUNNING",
        )["id"]
        source_ref = put(
            ctx, north, [fact("old", service=service_id, channel="OTA", predicate="description",
                              valid_from=now - timedelta(days=1), valid_to=now + timedelta(days=1))],
            kind="SYSTEM",
        )
        channel = OtaDelayedPublicationMock(account=MockAccount(t_a, account, now.isoformat(), environment="test"))
        for op in ("publication.update", "publication.read"):
            full_v1.record_capability(conn, tenant_id=t_a, descriptor=channel.describe_capability(op),
                                      contract_version="v1")
        change = dict(
            account=account, environment="MOCK", external_ref=source_ref, if_match="1",
            interval_seconds=60, due_at=now.isoformat(),
            expires_at=(now + timedelta(hours=1)).isoformat(),
            contract_version="v1", api_product_version="mock-v1",
            patch={"description": "new"}, mode="UPDATE", notify="EXCEPTIONS",
        )
        proposal = svc.propose_change(
            conn, tenant_id=t_a, case_id=north["case"], work_id=work_id, insight_id=None,
            evidence_refs=[{"ref": source_ref}], hypothesis_refs=[],
            content_diff={"channel_changes": {"OTA": change}},
            cost_impact={"labor": "5"}, shared_resource_impact={"guide": "shared"},
            required_material=[],
        )
        # Follow-up Q&A locked to proposal revision 1.
        seq1 = svc.record_followup_question(
            conn, tenant_id=t_a, proposal_id=proposal["id"], expected_revision=1,
            question="Which costs are missing?", analysis_scope={"store": t_a, "axis": "Profit"},
        )
        seq2 = svc.record_followup_answer(
            conn, tenant_id=t_a, proposal_id=proposal["id"], expected_revision=1,
            answer_facts=[{"source_ref": "platform:billing", "missing_cost": "fulfillment"}],
            hypotheses=[{"label": "Supplier invoice delayed"}],
            analysis_scope={"store": t_a, "axis": "Profit"},
        )
        assert (seq1, seq2) == (1, 2)
        msgs = insight_repository.list_proposal_discussion(conn, tenant_id=t_a, proposal_id=proposal["id"])
        assert [m["message_kind"] for m in msgs] == ["QUESTION", "ANSWER"]

        # Approve -> publish via schedule.prepare -> mark LIVE readback & evidence.
        content = svc.approve_proposal_for_service_version(
            conn, tenant_id=t_a, proposal_id=proposal["id"], expected_revision=1,
            now=now.isoformat(), base_content={}, ctx=ctx, service_id=service_id,
            channels={"OTA": ["description"]},
        )
        approval_id, when = _approval(conn, t_a, work_id, service_id, 2, content, [("OTA", account)])
        target = {"channel": "OTA", "connector_account_id": account, "environment": "MOCK"}
        publication_repository.set_channel_access(conn, tenant_id=t_a, **target, publication_enabled=True, reason=None)
        prepared = prepare(
            ctx, proposal_id=proposal["id"], expected_revision=2, now=when,
            base_content={}, service_id=service_id, version=2, approval_id=approval_id,
            targets=[target], connectors={("OTA", account, "MOCK"): channel},
        )
        pub_id = next(iter(prepared["tasks"]))
        conn.execute(
            """UPDATE channel_publication
               SET status = 'LIVE', submitted_version = 2, observed_version = 2,
                   external_reference = %s, observed_at = %s
               WHERE tenant_id = %s AND id = %s""",
            (source_ref, when, t_a, pub_id),
        )
        # Proposal revision is now 3 (APPROVED). Set observation window and check states.
        svc.set_observation_window(
            conn, tenant_id=t_a, proposal_id=proposal["id"], expected_revision=3,
            start=date(2026, 1, 2), end=date(2026, 1, 3), timezone="UTC",
            source_keys=[("order", "ota")], minimum_sample=1,
        )
        before_due = svc.review_improvement_effect(
            conn, tenant_id=t_a, proposal_id=proposal["id"], revision=3,
            now="2026-01-02T12:00:00Z",
        )
        assert before_due["summary_state"] == "UPDATED_AWAITING_OBSERVATION"
        assert before_due["execution"]["live_channels"] == ["OTA"]

        # Evaluate due window with concurrent promotion -> OBSERVED_WITH_CONFOUNDERS.
        eval_now = "2026-01-03T00:00:00Z"
        ota_src = Source(
            tenant_id=t_a, store_id=t_a, ref="ota", version="v2",
            updated_at=eval_now, timezone="UTC", kind="order", promotion=True,
            rows=(
                Order("b1", "2026-01-01T10:00:00Z", "TWD", 1000, 0, {"commission": 100},
                      verified_order_id="v1", currency_scale_ref="twd-v1"),
                Order("o1", "2026-01-02T10:00:00Z", "TWD", 1500, 0, {"commission": 150},
                      verified_order_id="v2", currency_scale_ref="twd-v1"),
            ),
        )
        svc.evaluate_observation_window(
            conn, tenant_id=t_a, proposal_id=proposal["id"], expected_revision=3,
            now=eval_now, sources=[ota_src],
        )
        after = svc.review_improvement_effect(
            conn, tenant_id=t_a, proposal_id=proposal["id"], revision=3, now=eval_now,
        )
        assert after["summary_state"] == "OBSERVED_WITH_CONFOUNDERS"
        assert after["causality"] == "not_established"
        rev_comp = next(c for c in after["observation"]["comparisons"] if c["metric_key"] == "refund_adjusted_revenue")
        assert rev_comp["delta"] == 500
        assert "concurrent_promotion" in rev_comp["caveats"]

        # APPROVED proposals cannot be revised directly without a new proposal version.
        with pytest.raises(InsightError, match="PROPOSAL_VERSION_CONFLICT"):
            svc.revise_proposal(
                conn, tenant_id=t_a, proposal_id=proposal["id"], expected_revision=3,
                content_diff={"channel_changes": {"OTA": change}},
                cost_impact={"labor": "6"}, shared_resource_impact={"guide": "shared"},
                required_material=[],
            )

        # Defer on a fresh DISCUSSING proposal persists and reviews as DEFERRED.
        deferred = svc.propose_change(
            conn, tenant_id=t_a, case_id=north["case"], work_id=work_id, insight_id=None,
            evidence_refs=[{"ref": source_ref}], hypothesis_refs=[],
            content_diff={"description": "hold for next season"},
            cost_impact={"labor": "1"}, shared_resource_impact={"guide": "shared"},
            required_material=[],
        )
        svc.defer_proposal(conn, tenant_id=t_a, proposal_id=deferred["id"], expected_revision=1, reason="wait for peak")
        deferred_review = svc.review_improvement_effect(
            conn, tenant_id=t_a, proposal_id=deferred["id"], revision=1, now=eval_now,
        )
        assert deferred_review["summary_state"] == "DEFERRED"

    # Cross-store isolation on effect review.
    with session.command(session.switch(t_b)) as ctx_b:
        with pytest.raises(InsightError, match="PROPOSAL_NOT_FOUND"):
            svc.review_improvement_effect(
                ctx_b.conn, tenant_id=t_b, proposal_id=proposal["id"], revision=3, now=eval_now,
            )


def test_improvement_two_item_aggregate_precheck_and_completion_in_pg(stores):
    """Two-item improvement Works keep RUNNING revision intact, pass second-item precheck, and never borrow proof."""
    session, north, _south = stores
    t_a = north["store"]
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    expiry = (now + timedelta(hours=2)).isoformat()
    employee = {"actor_kind": "EMPLOYEE", "actor_id": _uid()}
    ai_principal = {"actor_kind": "AI_AGENT", "actor_id": _uid()}
    target = ref(t_a, _uid())
    svc = InsightService()

    def _seed_grant(auth_svc, *, policy_version: str, grant_item: dict, max_uses: int = 2) -> None:
        grant_payload = {
            "schema_version": "1.0",
            "canonicalization_version": "travel-canonical-json-v1",
            "tenant_id": t_a,
            "purpose": "CONTENT_UPDATE",
            "target_type": "SERVICE",
            "target_id": target,
            "target_revision": 1,
            "work_id": ref(t_a, north["work"]),
            "root_business_key": f"policy:{policy_version}",
            "operation": "publication.update",
            "service_or_policy_version": policy_version,
            "expires_at": expiry,
            "data_purpose": "channel_update",
            "manifest_items": [grant_item],
            "customer_impact": "Routine two-item update",
            "required_consent_refs": [],
            "approval_option_id": "grant",
            "max_uses": max_uses,
            "principal_kind": "AI_AGENT",
        }
        g_dec, g_nonce = auth_svc.create_decision(
            tenant_id=t_a, work_id=ref(t_a, north["work"]), decision_type="AUTHORITY_GRANT",
            options=[{"option_id": "grant", "description": "Grant routine multi-item updates"}],
            display_payload=grant_payload, target_revision=1, expires_at=expiry,
            requested_role="EMPLOYEE", created_at=now_iso,
        )
        auth_svc.approve_decision(
            tenant_id=t_a, decision_id=g_dec["id"], expected_revision=1,
            selected_option_id="grant", nonce_id=g_nonce, approved_by=employee,
            verified_actor_ref="emp:verified", scope_manifest=[grant_item],
            approved_at=now_iso, idempotency_key=_uid(),
        )

    def _mk_item(item_id: str, channel: str | None = None) -> dict:
        item = {
            "item_id": item_id,
            "operation": "publication.update",
            "purpose": "CONTENT_UPDATE",
            "account": north["account"],
            "resource_ref": target,
            "resource_revision": 1,
            "expires_at": expiry,
        }
        if channel is not None:
            item["channel"] = channel
        return item

    def _mk_evidence(conn, *, work_id: str, task_id: str, ext_ref: str) -> str:
        ev_id = _uid()
        work_repository.create_completion_evidence(
            conn, tenant_id=t_a, evidence_id=ev_id, work_id=work_id, task_id=task_id,
            evidence_type="CHANNEL_PUBLICATION_READBACK", source_account=north["account"],
            environment="MOCK", external_ref=ext_ref, source_revision="1",
            observed_at=now_iso, verified_at=now_iso,
            payload_hash=payload_hash({"work_id": work_id, "task_id": task_id, "ext": ext_ref}),
            verifier_version="improvement-v1",
        )
        return ev_id

    with session.command(session.switch(t_a)) as ctx:
        conn = ctx.conn
        auth_source = StoreImprovementAuthority(
            permits_fn=lambda tenant, actor, action, vref, rid: (
                actor.get("actor_kind") == "AI_AGENT" if action == "execute" else actor == employee
            ),
        )
        auth_svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=t_a, authority=auth_source))
        owner_revision = conn.execute(
            "SELECT owner_revision FROM case_record WHERE tenant_id = %s AND id = %s",
            (t_a, north["case"]),
        ).fetchone()[0]

        def _base(policy_version: str, items: list[dict]) -> dict:
            return dict(
                tenant_id=t_a,
                case_id=north["case"],
                insight_id=None,
                evidence_refs=[{"ref": "insight:multi"}],
                hypothesis_refs=[],
                content_diff={"description": "Two-item update"},
                cost_impact={"labor": "5"},
                shared_resource_impact={"desk": "shared"},
                required_material=[],
                principal=ai_principal,
                operation="publication.update",
                purpose="CONTENT_UPDATE",
                data_purpose="channel_update",
                target_type="SERVICE",
                target_id=target,
                target_revision=1,
                service_or_policy_version=policy_version,
                manifest_items=items,
                expires_at=expiry,
                now=now_iso,
                customer_impact="Update both items",
                authorization_service=auth_svc,
                authority=auth_source,
            )

        # 1) Direct policy-authorized two-item (same channel OTA: ota-a + ota-b):
        #    AUTHORITY_GRANT uses a single limit item per policy.validate_display;
        #    covers() covers both OTA items with matching op/purpose/channel/account/resource.
        #    DONE+NEW keeps rev=1 & passes child precheck; both DONE -> COMPLETED with distinct evidence_refs.
        same_items = [_mk_item("ota-a", "OTA"), _mk_item("ota-b", "OTA")]
        _seed_grant(auth_svc, policy_version="content-two-same-v1", grant_item=_mk_item("ota-policy", "OTA"), max_uses=3)
        direct_launch = svc.launch_improvement_work(
            conn, business_key="imp:two-direct-1", objective="Two-item direct OTA",
            commercial_commitment_change=False, **_base("content-two-same-v1", same_items),
        )
        assert direct_launch["mode"] == "POLICY_AUTHORIZED"
        dw_id = direct_launch["work"]["id"]
        assert direct_launch["work"]["revision"] == 1
        assert [c["condition_id"] for c in direct_launch["work"]["completion_conditions"]] == [
            "item:ota-a", "item:ota-b",
        ]
        validate_work(_work_to_wire(direct_launch["work"]))
        direct_replay = svc.launch_improvement_work(
            conn, business_key="imp:two-direct-1", objective="Two-item direct OTA",
            commercial_commitment_change=False, **_base("content-two-same-v1", same_items),
        )
        assert direct_replay["replayed"] is True and direct_replay["work"]["id"] == dw_id

        d_actions = {
            t["postcondition"]["item_id"]: t
            for t in direct_launch["execution_tasks"] if t["kind"] == "ACTION"
        }
        execution_repository.update_task_status(
            conn, tenant_id=t_a, task_id=d_actions["ota-a"]["id"], expected_revision=1, new_status="DONE",
        )
        ev_d_a = _mk_evidence(conn, work_id=dw_id, task_id=d_actions["ota-a"]["id"], ext_ref=f"ota-a:{dw_id}")
        still_running = engine.aggregate_work(conn, tenant_id=t_a, work_id=dw_id, now=now_iso)
        assert still_running["status"] == "RUNNING"
        assert still_running["revision"] == 1
        assert all(c["satisfied"] is False for c in still_running["completion_conditions"])
        # Second item precheck succeeds (GROUP requires child_task_id) because work.revision stayed 1.
        auth_svc.precheck_before_dispatch(
            tenant_id=t_a,
            authorization_id=direct_launch["authorization"]["id"],
            now=now_iso,
            child_task_id=ref(t_a, d_actions["ota-b"]["id"]),
        )

        execution_repository.update_task_status(
            conn, tenant_id=t_a, task_id=d_actions["ota-b"]["id"], expected_revision=1, new_status="DONE",
        )
        ev_d_b = _mk_evidence(conn, work_id=dw_id, task_id=d_actions["ota-b"]["id"], ext_ref=f"ota-b:{dw_id}")
        completed = engine.aggregate_work(conn, tenant_id=t_a, work_id=dw_id, now=now_iso)
        assert completed["status"] == "COMPLETED"
        validate_work(_work_to_wire(completed))
        assert completed["completion_conditions"] == [
            {"condition_id": "item:ota-a", "description": "分項 ota-a 具有已驗證的執行證據", "satisfied": True, "evidence_ref": ev_d_a},
            {"condition_id": "item:ota-b", "description": "分項 ota-b 具有已驗證的執行證據", "satisfied": True, "evidence_ref": ev_d_b},
        ]
        assert {r["id"] for r in completed["completion_record"]["evidence_refs"]} == {ev_d_a, ev_d_b}
        persisted = insight_repository.read_proposal_execution_state(
            conn, tenant_id=t_a, proposal_id=direct_launch["proposal"]["id"],
        )
        assert persisted["work"]["status"] == "COMPLETED"
        assert len(persisted["tasks"]) == 3

        # 2) Same-channel two items DONE+FAILED -> PARTIAL without borrowing proof.
        partial_launch = svc.launch_improvement_work(
            conn, business_key="imp:two-same-partial-1", objective="Two OTA items partial",
            commercial_commitment_change=False, **_base("content-two-same-v1", same_items),
        )
        sw_id = partial_launch["work"]["id"]
        s_actions = {t["postcondition"]["item_id"]: t for t in partial_launch["execution_tasks"] if t["kind"] == "ACTION"}
        execution_repository.update_task_status(
            conn, tenant_id=t_a, task_id=s_actions["ota-a"]["id"], expected_revision=1, new_status="DONE",
        )
        ev_s_a = _mk_evidence(conn, work_id=sw_id, task_id=s_actions["ota-a"]["id"], ext_ref=f"ota-a:{sw_id}")
        s_running = engine.aggregate_work(conn, tenant_id=t_a, work_id=sw_id, now=now_iso)
        assert s_running["status"] == "RUNNING" and s_running["revision"] == 1
        auth_svc.precheck_before_dispatch(
            tenant_id=t_a,
            authorization_id=partial_launch["authorization"]["id"],
            now=now_iso,
            child_task_id=ref(t_a, s_actions["ota-b"]["id"]),
        )
        execution_repository.update_task_status(
            conn, tenant_id=t_a, task_id=s_actions["ota-b"]["id"], expected_revision=1, new_status="FAILED",
        )
        s_partial = engine.aggregate_work(conn, tenant_id=t_a, work_id=sw_id, now=now_iso)
        assert s_partial["status"] == "PARTIAL"
        validate_work(_work_to_wire(s_partial))
        assert s_partial["completion_conditions"] == [
            {"condition_id": "item:ota-a", "description": "分項 ota-a 具有已驗證的執行證據", "satisfied": True, "evidence_ref": ev_s_a},
            {"condition_id": "item:ota-b", "description": "分項 ota-b 具有已驗證的執行證據", "satisfied": False},
        ]

        # 3) Decision-approved cross-channel two-item (DIRECT + OTA):
        #    rev 3 stays intact on DONE+NEW, passes second-item child precheck, then DONE+FAILED -> PARTIAL.
        cross_items = [_mk_item("item-direct", "DIRECT"), _mk_item("item-ota", "OTA")]
        dec_launch = svc.launch_improvement_work(
            conn, business_key="imp:two-decision-1", objective="Two-item commercial",
            commercial_commitment_change=True, **_base("content-two-same-v1", cross_items),
        )
        cw_id = dec_launch["work"]["id"]
        dec = dec_launch["decision"]
        assert dec_launch["work"]["status"] == "WAITING_DECISION"
        assert dec_launch["work"]["revision"] == 2
        assert dec["display_payload"]["work_revision"] == 3
        validate_work(_work_to_wire(dec_launch["work"]))
        approve_key = _uid()
        approval = auth_svc.approve_decision(
            tenant_id=t_a, decision_id=dec["id"], expected_revision=1,
            selected_option_id="approve_improvement", nonce_id=dec_launch["confirmation_nonce"],
            approved_by=employee, verified_actor_ref="emp:verified",
            scope_manifest=cross_items, approved_at=now_iso, idempotency_key=approve_key,
        )
        assert auth_svc.approve_decision(
            tenant_id=t_a, decision_id=dec["id"], expected_revision=1,
            selected_option_id="approve_improvement", nonce_id=dec_launch["confirmation_nonce"],
            approved_by=employee, verified_actor_ref="emp:verified",
            scope_manifest=cross_items, approved_at=now_iso, idempotency_key=approve_key,
        )["id"] == approval["id"]
        running_cw = work_repository.update_work_status(
            conn, tenant_id=t_a, work_id=cw_id, expected_revision=2, new_status="RUNNING",
        )
        assert running_cw["revision"] == 3
        exec_auth = auth_svc.issue_execution_authorization(
            tenant_id=t_a, work_id=ref(t_a, cw_id), root_business_key="imp:two-decision-1",
            capabilities=["publication.update"], manifest=cross_items,
            approval_refs=[ref(t_a, approval["id"])], issued_at=now_iso, now=now_iso, expiry=expiry,
        )
        assert auth_svc.issue_execution_authorization(
            tenant_id=t_a, work_id=ref(t_a, cw_id), root_business_key="imp:two-decision-1",
            capabilities=["publication.update"], manifest=cross_items,
            approval_refs=[ref(t_a, approval["id"])], issued_at=now_iso, now=now_iso, expiry=expiry,
        )["id"] == exec_auth["id"]
        c_group = execution_repository.create_execution_task(
            conn, tenant_id=t_a, task_id=_uid(), work_id=cw_id, kind="GROUP",
            operation="publication.update", business_key="imp:two-decision-1",
            request_hash=dec["payload_hash"], request_snapshot=dec["display_payload"],
            postcondition_version="improvement-v1",
            postcondition={"proposal_id": dec_launch["proposal"]["id"], "item_count": 2},
            deadline=expiry, owner_revision=owner_revision,
        )
        c_actions = {}
        for item in cross_items:
            c_actions[item["item_id"]] = execution_repository.create_execution_task(
                conn, tenant_id=t_a, task_id=_uid(), work_id=cw_id, kind="ACTION",
                parent_task_id=c_group["id"], operation="publication.update",
                business_key=f"imp:two-decision-1:{item['item_id']}",
                request_hash=payload_hash(item), request_snapshot=item,
                postcondition_version="improvement-v1",
                postcondition={"proposal_id": dec_launch["proposal"]["id"], "item_id": item["item_id"]},
                deadline=expiry, owner_revision=owner_revision,
            )
        auth_use = auth_svc.consume_authorization_use(
            tenant_id=t_a, authorization_id=exec_auth["id"], root_task_id=ref(t_a, c_group["id"]),
            root_business_key="imp:two-decision-1", request_hash=dec["payload_hash"],
            used_at=now_iso, now=now_iso,
        )
        assert auth_svc.consume_authorization_use(
            tenant_id=t_a, authorization_id=exec_auth["id"], root_task_id=ref(t_a, c_group["id"]),
            root_business_key="imp:two-decision-1", request_hash=dec["payload_hash"],
            used_at=now_iso, now=now_iso,
        )["id"] == auth_use["id"]

        execution_repository.update_task_status(
            conn, tenant_id=t_a, task_id=c_actions["item-ota"]["id"], expected_revision=1, new_status="DONE",
        )
        ev_c_ota = _mk_evidence(conn, work_id=cw_id, task_id=c_actions["item-ota"]["id"], ext_ref=f"ota:{cw_id}")
        cw_running = engine.aggregate_work(conn, tenant_id=t_a, work_id=cw_id, now=now_iso)
        assert cw_running["status"] == "RUNNING" and cw_running["revision"] == 3
        auth_svc.precheck_before_dispatch(
            tenant_id=t_a,
            authorization_id=exec_auth["id"],
            now=now_iso,
            child_task_id=ref(t_a, c_actions["item-direct"]["id"]),
        )

        execution_repository.update_task_status(
            conn, tenant_id=t_a, task_id=c_actions["item-direct"]["id"], expected_revision=1, new_status="FAILED",
        )
        cw_partial = engine.aggregate_work(conn, tenant_id=t_a, work_id=cw_id, now=now_iso)
        assert cw_partial["status"] == "PARTIAL"
        validate_work(_work_to_wire(cw_partial))
        assert cw_partial["completion_conditions"] == [
            {"condition_id": "item:item-direct", "description": "分項 item-direct 具有已驗證的執行證據", "satisfied": False},
            {"condition_id": "item:item-ota", "description": "分項 item-ota 具有已驗證的執行證據", "satisfied": True, "evidence_ref": ev_c_ota},
        ]

        # 4) Cross-channel two items outside single-channel grant fail closed to WAITING_DECISION.
        outside_launch = svc.launch_improvement_work(
            conn, business_key="imp:two-outside-policy-1", objective="Cross-channel outside policy",
            commercial_commitment_change=False, **_base("content-two-same-v1", cross_items),
        )
        assert outside_launch["mode"] == "REQUIRES_DECISION"
        assert outside_launch["decision_reason"] == "OUTSIDE_STANDING_POLICY"
        assert outside_launch["work"]["status"] == "WAITING_DECISION"
        assert outside_launch["decision"]["display_payload"]["work_revision"] == 3
        validate_work(_work_to_wire(outside_launch["work"]))
        assert outside_launch["execution_tasks"] == []

        # 5) No-channel two items: DONE+NEW keeps rev=1 & passes child precheck; both DONE -> COMPLETED with distinct evidence_refs.
        nochan_items = [_mk_item("nochan-a"), _mk_item("nochan-b")]
        _seed_grant(auth_svc, policy_version="content-nochan-v1", grant_item=_mk_item("nochan-policy"), max_uses=1)
        nochan_launch = svc.launch_improvement_work(
            conn, business_key="imp:two-nochan-1", objective="Two no-channel items",
            commercial_commitment_change=False, **_base("content-nochan-v1", nochan_items),
        )
        assert nochan_launch["mode"] == "POLICY_AUTHORIZED"
        nw_id = nochan_launch["work"]["id"]
        n_actions = {t["postcondition"]["item_id"]: t for t in nochan_launch["execution_tasks"] if t["kind"] == "ACTION"}
        execution_repository.update_task_status(
            conn, tenant_id=t_a, task_id=n_actions["nochan-a"]["id"], expected_revision=1, new_status="DONE",
        )
        ev_n_a = _mk_evidence(conn, work_id=nw_id, task_id=n_actions["nochan-a"]["id"], ext_ref=f"nc-a:{nw_id}")
        n_running = engine.aggregate_work(conn, tenant_id=t_a, work_id=nw_id, now=now_iso)
        assert n_running["status"] == "RUNNING" and n_running["revision"] == 1
        auth_svc.precheck_before_dispatch(
            tenant_id=t_a,
            authorization_id=nochan_launch["authorization"]["id"],
            now=now_iso,
            child_task_id=ref(t_a, n_actions["nochan-b"]["id"]),
        )
        execution_repository.update_task_status(
            conn, tenant_id=t_a, task_id=n_actions["nochan-b"]["id"], expected_revision=1, new_status="DONE",
        )
        ev_n_b = _mk_evidence(conn, work_id=nw_id, task_id=n_actions["nochan-b"]["id"], ext_ref=f"nc-b:{nw_id}")
        n_done = engine.aggregate_work(conn, tenant_id=t_a, work_id=nw_id, now=now_iso)
        assert n_done["status"] == "COMPLETED"
        validate_work(_work_to_wire(n_done))
        assert n_done["completion_conditions"] == [
            {"condition_id": "item:nochan-a", "description": "分項 nochan-a 具有已驗證的執行證據", "satisfied": True, "evidence_ref": ev_n_a},
            {"condition_id": "item:nochan-b", "description": "分項 nochan-b 具有已驗證的執行證據", "satisfied": True, "evidence_ref": ev_n_b},
        ]


def _effect_side_effects(conn, tenant):
    """以同一店的持久紀錄核對查詢前後，包含尚未交給外部的派送。"""
    return conn.execute(
        """SELECT (SELECT count(*) FROM work WHERE tenant_id=%(tenant)s),
                  (SELECT count(*) FROM execution_task WHERE tenant_id=%(tenant)s),
                  (SELECT count(*) FROM execution_attempt WHERE tenant_id=%(tenant)s),
                  (SELECT count(*) FROM authorization_use WHERE tenant_id=%(tenant)s),
                  (SELECT count(*) FROM channel_publication WHERE tenant_id=%(tenant)s),
                  (SELECT count(*) FROM outbox_event WHERE tenant_id=%(tenant)s),
                  (SELECT count(*) FROM completion_evidence WHERE tenant_id=%(tenant)s),
                  count(*), sum(amount_minor_units)
           FROM business_fee_charge WHERE tenant_id=%(tenant)s""",
        {"tenant": tenant},
    ).fetchone()


def test_managed_improvement_workbench_decision_execution_and_guards_in_pg(
    stores, app_database_url, admin_database_url
):
    """End-to-end PG acceptance: managed improvement read/reissue/approve/defer/execute/guards/SR regression."""
    from contextlib import contextmanager
    from uuid import UUID, uuid5
    import psycopg
    from db.repository import db as repo_db
    from services.application.http import AuthenticatedContext
    from services.organization.context import StoreSession, change_member
    from services.workbench.errors import AuthorizationStaleError, DecisionNotPendingError
    from services.workbench.repository import PostgresWorkbenchRepository
    from services.workbench.service import WorkbenchService
    from tests.db.full_v1_execution._helpers import make_mock_connector, record_publication_capability

    session, north, south = stores
    t_a, t_b = north["store"], south["store"]
    direct_account = str(uuid5(UUID(t_a), "DIRECT"))
    manager_actor_id = session.actor
    manager_actor = {"actor_kind": "EMPLOYEE", "actor_id": manager_actor_id}
    manager_2_id = _uid()
    manager_2_actor = {"actor_kind": "EMPLOYEE", "actor_id": manager_2_id}
    manager_3_id = _uid()
    manager_3_actor = {"actor_kind": "EMPLOYEE", "actor_id": manager_3_id}
    manager_4_id = _uid()
    manager_4_actor = {"actor_kind": "EMPLOYEE", "actor_id": manager_4_id}
    operator_actor_id = _uid()
    operator_actor = {"actor_kind": "EMPLOYEE", "actor_id": operator_actor_id}
    viewer_actor_id = _uid()
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    expiry = (now + timedelta(hours=2)).isoformat()
    service_id, version_id = _uid(), _uid()
    target = ref(t_a, service_id)
    ver_service_id, ver_v1_id, ver_v2_id = _uid(), _uid(), _uid()
    ver_target = ref(t_a, ver_service_id)

    with repo_db.connect(app_database_url) as login_conn:
        with login_conn.transaction():
            login = login_conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        for actor_id, role in (
            (manager_2_id, "MANAGER"),
            (manager_3_id, "MANAGER"),
            (operator_actor_id, "OPERATOR"),
            (viewer_actor_id, "VIEWER"),
        ):
            admin.execute(
                """INSERT INTO store_membership (tenant_id, actor_id, login_role, store_role)
                   VALUES (%s, %s, %s, %s)""",
                (t_a, actor_id, login, role),
            )
        proc = admin.execute(
            """SELECT prosecdef, proconfig,
                      has_function_privilege('public', 'approval_manager_retained(uuid)', 'EXECUTE'),
                      has_function_privilege('app_role', 'approval_manager_retained(uuid)', 'EXECUTE')
               FROM pg_proc
               WHERE proname = 'approval_manager_retained'
                 AND pronamespace = 'public'::regnamespace"""
        ).fetchone()
        assert proc is not None
        assert proc[0] is True
        normalized_cfg = [c.replace(" ", "") for c in (proc[1] or ())]
        assert "search_path=pg_catalog,public,pg_temp" in normalized_cfg
        assert proc[2] is False
        assert proc[3] is True

    with session.command(session.switch(t_a)) as ctx:
        conn = ctx.conn
        ai_principal = conn.execute(
            "SELECT current_owner FROM case_record WHERE tenant_id = %s AND id = %s",
            (t_a, north["case"]),
        ).fetchone()[0]

        content = {"name": "Tea Tour", "description": "North Gate pickup"}
        approval_id, approved_at = _approval(
            conn, t_a, north["work"], service_id, 1, content,
            [("DIRECT", direct_account), ("OTA", north["account"])],
        )
        publication_repository.create_service_version(
            conn, tenant_id=t_a, version_id=version_id, service_id=service_id,
            version=1, base_version=None, content=content, change_diff={},
            content_hash=payload_hash(content), approval_id=approval_id, approved_at=approved_at,
        )
        ver_approval_id, ver_approved_at = _approval(
            conn, t_a, north["work"], ver_service_id, 1, content, [("OTA", north["account"])],
        )
        publication_repository.create_service_version(
            conn, tenant_id=t_a, version_id=ver_v1_id, service_id=ver_service_id,
            version=1, base_version=None, content=content, change_diff={},
            content_hash=payload_hash(content), approval_id=ver_approval_id, approved_at=ver_approved_at,
        )
        for ch, acc in (("OTA", north["account"]), ("DIRECT", direct_account)):
            publication_repository.set_channel_access(
                conn, tenant_id=t_a, channel=ch, connector_account_id=acc,
                environment="MOCK", publication_enabled=True, reason=None,
            )
            record_publication_capability(conn, tenant_id=t_a, account_id=acc, checked_at=now_iso)

        # Grant 1 standing policy use for publication.update (subsequent launches require decision).
        active_managers = {manager_actor_id, manager_2_id, manager_3_id}
        auth_source = StoreImprovementAuthority(
            permits_fn=lambda tenant, actor, action, vref, rid: (
                actor == ai_principal if action == "execute"
                else (actor.get("actor_kind") == "EMPLOYEE" and actor.get("actor_id") in active_managers)
            ),
        )
        auth_svc = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=t_a, authority=auth_source))
        ota_item = {
            "item_id": f"publish:{version_id}:OTA:{north['account']}:1",
            "operation": "publication.update",
            "purpose": "CONTENT_UPDATE",
            "account": north["account"],
            "channel": "OTA",
            "resource_ref": target,
            "resource_revision": 1,
            "expires_at": expiry,
        }
        direct_item = {
            "item_id": f"publish:{version_id}:DIRECT:{direct_account}:1",
            "operation": "publication.update",
            "purpose": "CONTENT_UPDATE",
            "account": direct_account,
            "channel": "DIRECT",
            "resource_ref": target,
            "resource_revision": 1,
            "expires_at": expiry,
        }
        ver_v1_item = {
            "item_id": f"publish:{ver_v1_id}:OTA:{north['account']}:1",
            "operation": "publication.update",
            "purpose": "CONTENT_UPDATE",
            "account": north["account"],
            "channel": "OTA",
            "resource_ref": ver_target,
            "resource_revision": 1,
            "expires_at": expiry,
        }
        grant_payload = {
            "schema_version": "1.0",
            "canonicalization_version": "travel-canonical-json-v1",
            "tenant_id": t_a,
            "purpose": "CONTENT_UPDATE",
            "target_type": "SERVICE",
            "target_id": target,
            "target_revision": 1,
            "work_id": ref(t_a, north["work"]),
            "root_business_key": "policy:imp-wb-pg",
            "operation": "publication.update",
            "service_or_policy_version": "service-revision-publication-v1",
            "expires_at": expiry,
            "data_purpose": "channel_update",
            "manifest_items": [ota_item],
            "customer_impact": "Clarify pickup spot",
            "required_consent_refs": [],
            "approval_option_id": "grant",
            "max_uses": 1,
            "principal_kind": "AI_AGENT",
        }
        g_dec, g_nonce = auth_svc.create_decision(
            tenant_id=t_a, work_id=ref(t_a, north["work"]), decision_type="AUTHORITY_GRANT",
            options=[{"option_id": "grant", "description": "Grant 1 routine content update"}],
            display_payload=grant_payload, target_revision=1, expires_at=expiry,
            requested_role="EMPLOYEE", created_at=now_iso,
        )
        auth_svc.approve_decision(
            tenant_id=t_a, decision_id=g_dec["id"], expected_revision=1,
            selected_option_id="grant", nonce_id=g_nonce, approved_by=manager_actor,
            verified_actor_ref="emp:manager", scope_manifest=[ota_item],
            approved_at=now_iso, idempotency_key=_uid(),
        )

        ins = InsightService()
        common = dict(
            tenant_id=t_a,
            case_id=north["case"],
            insight_id=None,
            evidence_refs=[{"ref": "insight:pickup"}],
            hypothesis_refs=[],
            cost_impact={"labor": "5"},
            shared_resource_impact={"desk": "shared"},
            required_material=[],
            principal=ai_principal,
            operation="publication.update",
            purpose="CONTENT_UPDATE",
            data_purpose="channel_update",
            target_type="SERVICE",
            target_id=target,
            target_revision=1,
            service_or_policy_version="service-revision-publication-v1",
            manifest_items=[ota_item],
            expires_at=expiry,
            now=now_iso,
            customer_impact="Clarify pickup spot",
            publication_batch=True,
            authorization_service=auth_svc,
            authority=auth_source,
            decision_options=[
                {"option_id": "approve", "description": "核准"},
                {"option_id": "defer", "description": "暫不採用"},
            ],
        )
        obs_window = {
            "start": now.date(),
            "end": now.date() + timedelta(days=1),
            "timezone": "UTC",
            "source_keys": [("order", "ota")],
            "minimum_sample": 2,
        }
        # 1) Policy-authorized managed publication batch.
        policy_run = ins.launch_improvement_work(
            conn, business_key="improvement:pg-policy-1", objective="Policy pickup update",
            content_diff={"description": "North Gate"}, commercial_commitment_change=False,
            observation_window=obs_window, **common,
        )
        assert policy_run["mode"] == "POLICY_AUTHORIZED"
        assert policy_run["work"]["revision"] == 1
        assert policy_run["work"]["authority_context"]["execution_authorization_id"]["id"] == policy_run["authorization"]["id"]
        policy_replay = ins.launch_improvement_work(
            conn, business_key="improvement:pg-policy-1", objective="Policy pickup update",
            content_diff={"description": "North Gate"}, commercial_commitment_change=False,
            observation_window=obs_window, **common,
        )
        assert policy_replay["replayed"] is True and policy_replay["work"]["id"] == policy_run["work"]["id"]

        # 2) Commercial decision awaiting workbench manager approval (dispatched by peer manager).
        approved_case = ins.launch_improvement_work(
            conn, business_key="improvement:pg-approve-1", objective="Approved pickup update",
            content_diff={"description": "South Gate"}, commercial_commitment_change=True,
            observation_window=obs_window, **common,
        )
        # 3) Same-version two-channel (DIRECT + OTA, both access_revision=1) -> DONE + FAILED -> PARTIAL.
        two_chan_case = ins.launch_improvement_work(
            conn, **{**common, "manifest_items": sorted([ota_item, direct_item], key=lambda x: x["item_id"])},
            business_key="improvement:pg-twochan-1", objective="Two-channel same-version update",
            content_diff={"description": "Dual channel"}, commercial_commitment_change=True,
        )
        # 4) Commercial decision awaiting defer.
        deferred_case = ins.launch_improvement_work(
            conn, business_key="improvement:pg-defer-1", objective="Deferred pickup update",
            content_diff={"description": "West Gate"}, commercial_commitment_change=True, **common,
        )
        # 5) General improvement (publication_batch=False) must NOT enter workbench publication path.
        general_case = ins.launch_improvement_work(
            conn, **{**common, "publication_batch": False},
            business_key="improvement:pg-general-1", objective="General unbatched",
            content_diff={"description": "Not managed"}, commercial_commitment_change=True,
        )
        # 6) Stale channel access decision (disabled before confirmation).
        stale_case = ins.launch_improvement_work(
            conn, business_key="improvement:pg-stale-1", objective="Stale channel access",
            content_diff={"description": "East Gate"}, commercial_commitment_change=True, **common,
        )
        # 7) Approved-then-disabled channel access (must block before external write).
        blocked_after_approve = ins.launch_improvement_work(
            conn, business_key="improvement:pg-blocked-after-1", objective="Blocked after approve",
            content_diff={"description": "Lobby"}, commercial_commitment_change=True, **common,
        )
        # 8) Post-approval approver revoked / demoted / re-granted / approval revoked / approver expired cases.
        revoke_case = ins.launch_improvement_work(
            conn, business_key="improvement:pg-revoke-mgr-1", objective="Approver revoked after approve",
            content_diff={"description": "Revoke test"}, commercial_commitment_change=True, **common,
        )
        demote_case = ins.launch_improvement_work(
            conn, business_key="improvement:pg-demote-mgr-1", objective="Approver demoted after approve",
            content_diff={"description": "Demote test"}, commercial_commitment_change=True, **common,
        )
        rev_approval_case = ins.launch_improvement_work(
            conn, business_key="improvement:pg-rev-approval-1", objective="Approval revoked after approve",
            content_diff={"description": "Approval revoke test"}, commercial_commitment_change=True, **common,
        )
        exp_mgr_case = ins.launch_improvement_work(
            conn, business_key="improvement:pg-exp-mgr-1", objective="Approver expired after approve",
            content_diff={"description": "Approver expiry test"}, commercial_commitment_change=True, **common,
        )
        # 9) Dedicated service_version v1 -> v2 upgrade rejects reissue, submit, and dispatch.
        ver_pending_case = ins.launch_improvement_work(
            conn, **{**common, "target_id": ver_target, "manifest_items": [ver_v1_item]},
            business_key="improvement:pg-ver-pending-1", objective="Pending before v2",
            content_diff={"description": "V1 pending"}, commercial_commitment_change=True,
        )
        ver_approved_case = ins.launch_improvement_work(
            conn, **{**common, "target_id": ver_target, "manifest_items": [ver_v1_item]},
            business_key="improvement:pg-ver-approved-1", objective="Approved before v2",
            content_diff={"description": "V1 approved"}, commercial_commitment_change=True,
        )
        # 10) Decision type mismatch (IMPROVEMENT work pointing to SERVICE_REVISION_APPROVAL decision).
        mm_work_id, mm_dec_id = _uid(), _uid()
        work_repository.create_work(
            conn, tenant_id=t_a, work_id=mm_work_id, case_id=north["case"],
            work_type="IMPROVEMENT", objective="Mismatched decision type",
            completion_contract_version="improvement-v1", completion_conditions=[],
            principal=ai_principal, status="RUNNING",
        )
        mm_payload = {
            **ver_pending_case["decision"]["display_payload"],
            "work_id": ref(t_a, mm_work_id),
            "work_revision": 3,
            "root_business_key": "improvement:pg-mismatch-1",
        }
        approval_repository.create_decision_request(
            conn, tenant_id=t_a, decision_id=mm_dec_id, revision=1, work_id=mm_work_id,
            decision_type="SERVICE_REVISION_APPROVAL",
            options=[{"option_id": "approve", "description": "核准"}, {"option_id": "defer", "description": "暫不採用"}],
            payload_hash=payload_hash(mm_payload), target_revision=1, expires_at=expiry,
            requested_role="EMPLOYEE", display_payload=mm_payload,
        )
        work_repository.update_work_status(
            conn, tenant_id=t_a, work_id=mm_work_id, expected_revision=1, new_status="WAITING_DECISION",
            waiting_decision={"decision_ref": ref(t_a, mm_dec_id)},
        )
        # 11) Short-lived decision for expiry check.
        db_now = conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc)
        short_expiry = (db_now + timedelta(seconds=1.5)).isoformat()
        short_item = {**ota_item, "expires_at": short_expiry}
        exp_case = ins.launch_improvement_work(
            conn, **{**common, "expires_at": short_expiry, "now": db_now.isoformat(), "manifest_items": [short_item]},
            business_key="improvement:pg-expired-1", objective="Short-lived offer",
            content_diff={"description": "Flash"}, commercial_commitment_change=True,
        )

    ota_connector = make_mock_connector(t_a, north["account"], now_iso)
    direct_connector = make_mock_connector(t_a, direct_account, now_iso)
    connectors_by_account = {
        north["account"]: ota_connector,
        direct_account: direct_connector,
    }
    p_child = next(t for t in policy_run["execution_tasks"] if t["kind"] == "ACTION")
    writes: list[tuple[str, str, str]] = []
    for conn_obj in connectors_by_account.values():
        orig_submit = conn_obj.submit_publication

        def _make_spy(orig):
            def _spy_submit(tenant, key, channel, *args, **kwargs):
                writes.append((tenant, key, channel))
                if key == p_child["business_key"]:
                    kwargs["simulate_response_lost"] = True
                return orig(tenant, key, channel, *args, **kwargs)
            return _spy_submit

        conn_obj.submit_publication = _make_spy(orig_submit)  # type: ignore[method-assign]

    def _resolve_connector(_tenant, task):
        account = (task.get("request_snapshot") or {}).get("account")
        return connectors_by_account.get(account, ota_connector)

    def _make_wb(actor_id: str) -> WorkbenchService:
        repo = PostgresWorkbenchRepository(lambda: repo_db.connect(app_database_url), actor_id=actor_id)

        def _store_session(context):
            @contextmanager
            def _open():
                with repo_db.connect(app_database_url) as s_conn:
                    s = StoreSession(s_conn, organization_id=session.org, actor_id=context.actor["actor_id"])
                    yield s, s.switch(context.tenant_id)

            return _open()

        return WorkbenchService(
            repository=repo, connector=ota_connector,
            connector_resolver=_resolve_connector, store_session=_store_session,
        )

    def _db_now(*, add_seconds: float = 0.0) -> str:
        with repo_db.connect(app_database_url) as t_conn:
            with t_conn.transaction():
                ts = t_conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc)
        if add_seconds:
            ts = ts + timedelta(seconds=add_seconds)
        return ts.isoformat()

    wb_mgr = _make_wb(manager_actor_id)
    wb_mgr2 = _make_wb(manager_2_id)
    wb_mgr3 = _make_wb(manager_3_id)
    wb_mgr4 = _make_wb(manager_4_id)
    wb_op = _make_wb(operator_actor_id)
    mgr_ctx = AuthenticatedContext(
        t_a, manager_actor, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=_uid(),
    )
    mgr2_ctx = AuthenticatedContext(
        t_a, manager_2_actor, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=_uid(),
    )
    mgr3_ctx = AuthenticatedContext(
        t_a, manager_3_actor, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=_uid(),
    )
    mgr4_ctx = AuthenticatedContext(
        t_a, manager_4_actor, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=_uid(),
    )
    op_ctx = AuthenticatedContext(
        t_a, operator_actor, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=_uid(),
    )
    other_store_ctx = AuthenticatedContext(
        t_b, manager_actor, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}), session_id=_uid(),
    )

    def approve_managed(launch, wb, context):
        decision = launch["decision"]
        binding = {"decision_id": decision["id"], "if_match_revision": decision["revision"],
                   "if_match_payload_hash": decision["payload_hash"]}
        _, _, nonce = wb.request_decision_with_nonce(
            t_a, launch["work"]["id"], _db_now(), decision["expires_at"],
            actor=context.actor, binding=binding, context=context,
        )
        return wb.submit_decision(
            t_a, decision["id"], _db_now(), "approve", decision["revision"], decision["payload_hash"],
            approved_by=context.actor, verified_actor_ref="session:manager", nonce_id=nonce,
            idempotency_key=_uid(), context=context,
        )

    def review_twice(launch, live, unfinished, *, partial=False, revision=1, reader=session):
        sent = list(writes)
        with reader.command(reader.switch(t_a)) as ctx:
            before = _effect_side_effects(ctx.conn, t_a)
            args = dict(tenant_id=t_a, proposal_id=launch["proposal"]["id"], revision=revision,
                        now=(now + timedelta(minutes=5)).isoformat())
            effect = ins.review_improvement_effect(ctx.conn, **args)
            assert ins.review_improvement_effect(ctx.conn, **args) == effect
            assert _effect_side_effects(ctx.conn, t_a) == before
        assert sent == writes
        execution = effect["execution"]
        assert execution["work_id"] == launch["work"]["id"] and execution["channels"] == []
        assert (execution["live_channels"], execution["unfinished_channels"]) == (live, unfinished)
        assert execution["partial_execution"] is partial
        assert effect["causality"] == "not_established"
        assert effect["attribution_limit"] == "OBSERVED_CHANGE_ONLY_NO_CAUSAL_CLAIM"
        assert effect["observation"]["comparisons"] == []
        assert effect["observation"]["plan"] == (launch["observation_plan"] if revision == 1 else None)
        return effect

    initial = review_twice(policy_run, [], ["OTA"])
    assert initial["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
    assert initial["execution"]["effective_at"] is None
    assert review_twice(approved_case, [], [])["summary_state"] == "AWAITING_DECISION"
    with session.command(session.switch(t_b)) as ctx:
        with pytest.raises(InsightError, match="PROPOSAL_NOT_FOUND"):
            ins.review_improvement_effect(ctx.conn, tenant_id=t_b, proposal_id=policy_run["proposal"]["id"],
                                          revision=1, now=now_iso)

    # Policy-authorized work (approved by manager_1): preview in SET TRANSACTION READ ONLY first,
    # then dispatch via OPERATOR and complete on readback.
    pw_id = policy_run["work"]["id"]
    p_auth_id = policy_run["authorization"]["id"]
    p_child_item_id = p_child["request_snapshot"]["item_id"]
    with repo_db.connect(app_database_url) as ro_conn:
        with ro_conn.transaction():
            ro_conn.execute("SET TRANSACTION READ ONLY")
            ro_conn.execute("SELECT set_config('app.tenant_id', %s, true)", (t_a,))
            ro_conn.execute("SELECT set_config('app.actor_id', %s, true)", (operator_actor_id,))
            ro_auth = wb_op._repo.build_auth_service(ro_conn, t_a)
            ro_now = ro_conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
            p_use = ro_auth.repository.get_authorization_use(t_a, p_auth_id)
            assert p_use is not None
            assert ro_auth.is_execution_authorization_effective(
                tenant_id=t_a, authorization_id=p_auth_id, now=ro_now,
                child_task_id=ref(t_a, p_child["id"]),
            ) is True
            assert ro_conn.execute(
                """SELECT count(*) FROM pg_locks
                   WHERE pid = pg_backend_pid()
                     AND (locktype = 'tuple'
                          OR mode IN ('RowShareLock', 'RowExclusiveLock', 'ShareUpdateExclusiveLock'))"""
            ).fetchone()[0] == 0
            assert ro_conn.execute(
                "SELECT authorization_use_id, manifest_item_id FROM execution_task WHERE tenant_id=%s AND id=%s",
                (t_a, p_child["id"]),
            ).fetchone() == (None, None)
            assert ro_auth.repository.get_idempotency(t_a, p_use["id"], "item", p_child_item_id) is None
    # 回覆遺失與已知審核中分開查核，兩次重建 worker 都沿用原 ACTION。
    assert p_child["business_key"] == f"improvement:pg-policy-1:{p_child_item_id}"
    for delay, reason in ((0, "RESULT_UNKNOWN"), (120, "KNOWN_PENDING")):
        waiting = wb_op.run_worker_tick(t_a, pw_id, _db_now(add_seconds=delay))
        assert waiting["status"] == "WAITING_EXTERNAL" and waiting["waiting_external"]["waiting_reason"] == reason
        assert writes == [(t_a, p_child["business_key"], "OTA")]
        pending = review_twice(policy_run, [], ["OTA"])
        assert pending["execution"]["evidence_refs"] == [] and pending["execution"]["effective_at"] is None
        assert pending["observation"] == initial["observation"]
        assert pending["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
    ota_connector.advance_review(t_a, p_child["business_key"], "LIVE_VERIFIED")
    done_policy = wb_op.run_worker_tick(t_a, pw_id, _db_now(add_seconds=240))
    assert done_policy["status"] == "COMPLETED"
    assert writes == [(t_a, p_child["business_key"], "OTA")]
    effect = review_twice(policy_run, ["OTA"], [])
    assert effect["summary_state"] == "UPDATED_AWAITING_OBSERVATION"
    assert effect["observation"] == initial["observation"]
    assert effect["execution"]["authorization_mode"] == "STANDING_POLICY"
    with session.command(session.switch(t_a)) as ctx:
        attempts = execution_repository.list_attempts_for_task(ctx.conn, tenant_id=t_a, task_id=p_child["id"])
        assert [a["attempt_kind"] for a in attempts] == ["DISPATCH", "RECONCILE", "RECONCILE"]
        state = insight_repository.read_proposal_execution_state(
            ctx.conn, tenant_id=t_a, proposal_id=policy_run["proposal"]["id"],
        )
        assert state["publication_binding"]["authorization_id"] == p_auth_id
        assert state["publication_binding"]["use_id"] == p_use["id"]
        proof, = state["evidence"]
        assert proof["evidence_type"] == "CHANNEL_PUBLICATION_READBACK" and proof["task_id"] == p_child["id"]
        assert [e["id"] for e in effect["execution"]["evidence_refs"]] == [proof["id"]]
        # 即使內容未變，下一版也不能使用初版的發布進度。
        original = state["proposal"]
        revised = ins.revise_proposal(
            ctx.conn, tenant_id=t_a, proposal_id=original["id"], expected_revision=1,
            content_diff=original["content_diff"], cost_impact=original["cost_impact"],
            shared_resource_impact=original["shared_resource_impact"], required_material=[],
        )
        assert revised["revision"] == 2
    assert review_twice(policy_run, [], [], revision=2)["observation"]["state"] == "NOT_SCHEDULED"
    assert review_twice(policy_run, [], [])["observation"] == initial["observation"]

    # Commercial decision: OPERATOR, missing context, and cross-store rejected.
    aw_id, a_dec = approved_case["work"]["id"], approved_case["decision"]
    a_binding = {
        "decision_id": a_dec["id"],
        "if_match_revision": a_dec["revision"],
        "if_match_payload_hash": a_dec["payload_hash"],
    }
    assert "decision_card" not in wb_op.get_work_status(t_a, aw_id, context=op_ctx)
    with pytest.raises(PermissionError):
        wb_op.request_decision_with_nonce(
            t_a, aw_id, now_iso, a_dec["expires_at"], actor=operator_actor, binding=a_binding, context=op_ctx,
        )
    with pytest.raises(PermissionError):
        wb_mgr.request_decision_with_nonce(
            t_a, aw_id, now_iso, a_dec["expires_at"], actor=manager_actor, binding=a_binding, context=None,
        )
    with pytest.raises(PermissionError):
        wb_mgr.request_decision_with_nonce(
            t_a, aw_id, now_iso, a_dec["expires_at"], actor=manager_actor, binding=a_binding, context=other_store_ctx,
        )

    # MANAGER 1 reads, reissues nonce, approves; peer MANAGER 2 dispatches once and completes.
    detail = wb_mgr.get_work_status(t_a, aw_id, context=mgr_ctx)
    assert detail["can_review_improvement"] and detail["decision_card"]["decision_id"] == a_dec["id"]
    _, _, nonce = wb_mgr.request_decision_with_nonce(
        t_a, aw_id, now_iso, a_dec["expires_at"], actor=manager_actor, binding=a_binding, context=mgr_ctx,
    )
    approved_work = wb_mgr.submit_decision(
        t_a, a_dec["id"], now_iso, "approve", a_dec["revision"], a_dec["payload_hash"],
        approved_by=manager_actor, verified_actor_ref="session:mgr", nonce_id=nonce,
        idempotency_key=_uid(), context=mgr_ctx,
    )
    assert approved_work["status"] == "RUNNING" and approved_work["revision"] == 3
    with session.command(session.switch(t_a)) as ctx:
        a_approval_id = ctx.conn.execute(
            """SELECT id::text FROM approval_record
               WHERE tenant_id = %s AND decision_id = %s
               ORDER BY reviewed_revision DESC LIMIT 1""",
            (t_a, a_dec["id"]),
        ).fetchone()[0]
    # Verify approval_manager_retained exposes only a boolean without relaxing RLS or roster visibility.
    with wb_op._repo.short_tx(t_a) as op_conn:
        assert op_conn.execute("SELECT approval_manager_retained(%s)", (a_approval_id,)).fetchone()[0] is True
        assert op_conn.execute("SELECT count(*) FROM store_membership").fetchone()[0] == 1
        assert op_conn.execute("SELECT * FROM store_roster()").fetchall() == []
    with wb_mgr2._repo.short_tx(t_a) as mgr2_conn:
        assert mgr2_conn.execute("SELECT approval_manager_retained(%s)", (a_approval_id,)).fetchone()[0] is True
    with repo_db.connect(app_database_url) as viewer_conn:
        with full_v1.store_transaction(viewer_conn, tenant_id=t_a, actor_id=viewer_actor_id):
            assert viewer_conn.execute("SELECT approval_manager_retained(%s)", (a_approval_id,)).fetchone()[0] is False
    with wb_mgr._repo.short_tx(t_b) as b_conn:
        assert b_conn.execute("SELECT approval_manager_retained(%s)", (a_approval_id,)).fetchone()[0] is False
    with pytest.raises(DecisionNotPendingError):
        wb_mgr.submit_decision(
            t_a, a_dec["id"], now_iso, "approve", a_dec["revision"], a_dec["payload_hash"],
            approved_by=manager_actor, verified_actor_ref="session:mgr", nonce_id=nonce,
            idempotency_key=_uid(), context=mgr_ctx,
        )
    a_tasks = wb_mgr._repo.list_tasks_for_work(t_a, aw_id)
    a_child = next(t for t in a_tasks if t["kind"] == "ACTION")
    a_auth_id = approved_work["authority_context"]["execution_authorization_id"]["id"]
    a_child_item_id = a_child["request_snapshot"]["item_id"]
    # Commercial decision preview in SET TRANSACTION READ ONLY as peer MANAGER 2: no locks, no binding.
    with repo_db.connect(app_database_url) as ro_conn:
        with ro_conn.transaction():
            ro_conn.execute("SET TRANSACTION READ ONLY")
            ro_conn.execute("SELECT set_config('app.tenant_id', %s, true)", (t_a,))
            ro_conn.execute("SELECT set_config('app.actor_id', %s, true)", (manager_2_id,))
            ro_auth = wb_mgr2._repo.build_auth_service(ro_conn, t_a)
            ro_now = ro_conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
            a_use = ro_auth.repository.get_authorization_use(t_a, a_auth_id)
            assert a_use is not None
            assert ro_auth.is_execution_authorization_effective(
                tenant_id=t_a, authorization_id=a_auth_id, now=ro_now,
                child_task_id=ref(t_a, a_child["id"]),
            ) is True
            assert ro_conn.execute(
                """SELECT count(*) FROM pg_locks
                   WHERE pid = pg_backend_pid()
                     AND (locktype = 'tuple'
                          OR mode IN ('RowShareLock', 'RowExclusiveLock', 'ShareUpdateExclusiveLock'))"""
            ).fetchone()[0] == 0
            assert ro_conn.execute(
                "SELECT authorization_use_id, manifest_item_id FROM execution_task WHERE tenant_id=%s AND id=%s",
                (t_a, a_child["id"]),
            ).fetchone() == (None, None)
            assert ro_auth.repository.get_idempotency(t_a, a_use["id"], "item", a_child_item_id) is None
    # Dispatch precheck MUST lock rows and persist child binding; subsequent tick remains idempotent.
    with wb_mgr2._repo.short_tx(t_a) as dispatch_conn:
        dispatch_auth = wb_mgr2._repo.build_auth_service(dispatch_conn, t_a)
        dispatch_auth.precheck_before_dispatch(
            tenant_id=t_a, authorization_id=a_auth_id, now=_db_now(),
            child_task_id=ref(t_a, a_child["id"]),
        )
        held_modes = {
            r[0]
            for r in dispatch_conn.execute(
                "SELECT mode FROM pg_locks WHERE pid = pg_backend_pid()"
            ).fetchall()
        }
        assert "RowShareLock" in held_modes
        assert "RowExclusiveLock" in held_modes
        assert dispatch_conn.execute(
            "SELECT authorization_use_id::text, manifest_item_id FROM execution_task WHERE tenant_id=%s AND id=%s",
            (t_a, a_child["id"]),
        ).fetchone() == (a_use["id"], a_child_item_id)
        assert dispatch_auth.repository.get_idempotency(t_a, a_use["id"], "item", a_child_item_id) is not None
    wb_mgr2.run_worker_tick(t_a, aw_id, _db_now())
    assert writes[-1] == (t_a, a_child["business_key"], "OTA") and len(writes) == 2
    assert review_twice(approved_case, [], ["OTA"])["summary_state"] == "EXECUTING_NOT_EFFECTIVE"
    ota_connector.advance_review(t_a, a_child["business_key"], "LIVE_VERIFIED")
    done_approved = wb_mgr2.run_worker_tick(t_a, aw_id, _db_now(add_seconds=120))
    assert done_approved["status"] == "COMPLETED"
    with session.command(session.switch(t_a)) as ctx:
        # 用正式 repository 加入同 Work 未消耗的另一筆政策授權，不得取代原商業決定。
        auth_repo = PostgresAuthorizationRepository(ctx.conn, tenant_id=t_a, authority=auth_source)
        unrelated = dict(policy_run["authorization"], id=_uid(), work_id=ref(t_a, aw_id),
                         root_business_key="improvement:other-batch")
        auth_repo.put_authorization(unrelated)
        state = insight_repository.read_proposal_execution_state(
            ctx.conn, tenant_id=t_a, proposal_id=approved_case["proposal"]["id"],
        )
        assert {a["id"] for a in state["authorizations"]} == {a_auth_id, unrelated["id"]}
        assert state["publication_binding"]["authorization_id"] == a_auth_id
    eff_app = review_twice(approved_case, ["OTA"], [])
    assert eff_app["execution"]["authorization_mode"] == "COMMERCIAL_DECISION"

    # Same-version two-channel (DIRECT + OTA, both access_revision=1): approve -> OPERATOR dispatches ->
    # OTA DONE + DIRECT FAILED -> PARTIAL without borrowing evidence.
    tcw_id = two_chan_case["work"]["id"]
    tc_running = approve_managed(two_chan_case, wb_mgr2, mgr2_ctx)
    assert tc_running["status"] == "RUNNING" and tc_running["revision"] == 3
    tc_actions = {
        t["request_snapshot"]["channel"]: t
        for t in wb_mgr._repo.list_tasks_for_work(t_a, tcw_id) if t["kind"] == "ACTION"
    }
    assert set(tc_actions) == {"DIRECT", "OTA"}
    wb_op.run_worker_tick(t_a, tcw_id, _db_now())
    assert len(writes) == 4
    assert {w[1] for w in writes[-2:]} == {tc_actions["DIRECT"]["business_key"], tc_actions["OTA"]["business_key"]}
    ota_connector.advance_review(t_a, tc_actions["OTA"]["business_key"], "LIVE_VERIFIED")
    direct_connector.advance_review(t_a, tc_actions["DIRECT"]["business_key"], "REJECTED")
    tc_partial = wb_op.run_worker_tick(t_a, tcw_id, _db_now(add_seconds=120))
    assert tc_partial["status"] == "PARTIAL"
    conds = {c["condition_id"]: c for c in tc_partial["completion_conditions"]}
    assert conds[f"item:{ota_item['item_id']}"]["satisfied"] is True
    assert conds[f"item:{ota_item['item_id']}"].get("evidence_ref")
    assert conds[f"item:{direct_item['item_id']}"]["satisfied"] is False
    assert "evidence_ref" not in conds[f"item:{direct_item['item_id']}"]
    tc_status = wb_mgr.get_work_status(t_a, tcw_id, context=mgr_ctx)
    assert tc_status["channels"] == {"DIRECT": "rejected", "OTA": "live"}
    partial = review_twice(two_chan_case, ["OTA"], ["DIRECT"], partial=True)
    assert partial["execution"]["work_status"] == "PARTIAL"
    assert [e["id"] for e in partial["execution"]["evidence_refs"]] == [
        conds[f"item:{ota_item['item_id']}"]["evidence_ref"]
    ]
    assert partial["observation"]["state"] == "NOT_SCHEDULED"
    assert len(writes) == 4
    with session.command(session.switch(t_a)) as ctx:
        approval_repository.revoke_approval(
            ctx.conn, tenant_id=t_a, revocation_id=_uid(), approval_id=a_approval_id,
            revoked_by=manager_actor, reason="停止使用先前批准",
            effective_at=ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat(),
        )
    revoked = review_twice(approved_case, [], [])
    assert revoked["execution"]["evidence_refs"] == eff_app["execution"]["evidence_refs"]
    assert revoked["observation"] == eff_app["observation"]
    writes_before_guards = len(writes)

    # Defer path cancels with zero tasks and zero external writes.
    dw_id, d_dec = deferred_case["work"]["id"], deferred_case["decision"]
    d_binding = {
        "decision_id": d_dec["id"],
        "if_match_revision": d_dec["revision"],
        "if_match_payload_hash": d_dec["payload_hash"],
    }
    _, _, d_nonce = wb_mgr.request_decision_with_nonce(
        t_a, dw_id, now_iso, d_dec["expires_at"], actor=manager_actor, binding=d_binding, context=mgr_ctx,
    )
    deferred_work = wb_mgr.submit_decision(
        t_a, d_dec["id"], now_iso, "defer", d_dec["revision"], d_dec["payload_hash"],
        approved_by=manager_actor, verified_actor_ref="session:mgr", nonce_id=d_nonce,
        idempotency_key=_uid(), context=mgr_ctx,
    )
    assert deferred_work["status"] == "CANCELLED"
    assert wb_mgr._repo.list_tasks_for_work(t_a, dw_id) == []
    assert len(writes) == writes_before_guards

    # General (unbatched) improvement is rejected by _review_digest on BOTH reissue and submit.
    gw_id, g_dec_row = general_case["work"]["id"], general_case["decision"]
    g_binding = {
        "decision_id": g_dec_row["id"],
        "if_match_revision": g_dec_row["revision"],
        "if_match_payload_hash": g_dec_row["payload_hash"],
    }
    with pytest.raises(AuthorizationStaleError):
        wb_mgr.request_decision_with_nonce(
            t_a, gw_id, now_iso, g_dec_row["expires_at"], actor=manager_actor, binding=g_binding, context=mgr_ctx,
        )
    with pytest.raises(AuthorizationStaleError):
        wb_mgr.submit_decision(
            t_a, g_dec_row["id"], now_iso, "approve", g_dec_row["revision"], g_dec_row["payload_hash"],
            approved_by=manager_actor, verified_actor_ref="session:mgr",
            nonce_id=general_case["confirmation_nonce"], idempotency_key=_uid(), context=mgr_ctx,
        )
    assert wb_mgr._repo.list_tasks_for_work(t_a, gw_id) == []

    # Decision type mismatch (IMPROVEMENT + SERVICE_REVISION_APPROVAL) rejected across read/reissue/submit/_review_digest.
    assert "decision_card" not in wb_mgr.get_work_status(t_a, mm_work_id, context=mgr_ctx)
    mm_binding = {"decision_id": mm_dec_id, "if_match_revision": 1, "if_match_payload_hash": payload_hash(mm_payload)}
    with pytest.raises(AuthorizationStaleError):
        wb_mgr.request_decision_with_nonce(
            t_a, mm_work_id, now_iso, expiry, actor=manager_actor, binding=mm_binding, context=mgr_ctx,
        )
    with pytest.raises(AuthorizationStaleError):
        wb_mgr.submit_decision(
            t_a, mm_dec_id, now_iso, "approve", 1, payload_hash(mm_payload),
            approved_by=manager_actor, verified_actor_ref="session:mgr", nonce_id="unused",
            idempotency_key=_uid(), context=mgr_ctx,
        )
    with wb_mgr._repo.short_tx(t_a) as mm_conn:
        with pytest.raises(AuthorizationStaleError):
            wb_mgr._repo._review_digest(mm_conn, t_a, mm_work_id, 2, mm_dec_id, 1, manager_actor)
    assert wb_mgr._repo.list_tasks_for_work(t_a, mm_work_id) == []

    # Approve revoke_case by manager_2 and demote_case by manager_3, then revoke/demote them -> zero dispatch.
    rw_id, dmw_id = revoke_case["work"]["id"], demote_case["work"]["id"]
    approve_managed(revoke_case, wb_mgr2, mgr2_ctx)
    approve_managed(demote_case, wb_mgr3, mgr3_ctx)
    with session.command(session.switch(t_a)) as ctx:
        change_member(ctx, manager_2_id)
        change_member(ctx, manager_3_id, login=login, role="OPERATOR")
    for inactive in (revoke_case, demote_case):
        assert review_twice(inactive, [], [])["execution"]["effective_at"] is None
    # 原批准主管離職不抹除已派送批次的逐項結果。查詢者仍須具備本店營運權限。
    assert review_twice(two_chan_case, ["OTA"], ["DIRECT"], partial=True) == partial
    operator = StoreSession(session.conn, organization_id=session.org, actor_id=operator_actor_id)
    assert review_twice(two_chan_case, ["OTA"], ["DIRECT"], partial=True, reader=operator) == partial
    viewer = StoreSession(session.conn, organization_id=session.org, actor_id=viewer_actor_id)
    review_twice(two_chan_case, [], [], partial=True, reader=viewer)
    # Negative preview in SET TRANSACTION READ ONLY after approver revocation: False, no locks/writes.
    r_auth_id = wb_mgr._repo.get_work_row(t_a, rw_id)["authority_context"]["execution_authorization_id"]["id"]
    r_child = next(t for t in wb_mgr._repo.list_tasks_for_work(t_a, rw_id) if t["kind"] == "ACTION")
    with repo_db.connect(app_database_url) as ro_conn:
        with ro_conn.transaction():
            ro_conn.execute("SET TRANSACTION READ ONLY")
            ro_conn.execute("SELECT set_config('app.tenant_id', %s, true)", (t_a,))
            ro_conn.execute("SELECT set_config('app.actor_id', %s, true)", (operator_actor_id,))
            ro_auth = wb_op._repo.build_auth_service(ro_conn, t_a)
            ro_now = ro_conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
            assert ro_auth.is_execution_authorization_effective(
                tenant_id=t_a, authorization_id=r_auth_id, now=ro_now,
                child_task_id=ref(t_a, r_child["id"]),
            ) is False
            assert ro_conn.execute(
                """SELECT count(*) FROM pg_locks
                   WHERE pid = pg_backend_pid()
                     AND (locktype = 'tuple'
                          OR mode IN ('RowShareLock', 'RowExclusiveLock', 'ShareUpdateExclusiveLock'))"""
            ).fetchone()[0] == 0
    for blocked_wid in (rw_id, dmw_id):
        for wb in (wb_mgr, wb_op):
            with pytest.raises(AuthorizationError):
                wb.run_worker_tick(t_a, blocked_wid, _db_now())
    # Re-granting manager_2 as MANAGER must NOT resurrect previously revoked approval.
    with session.command(session.switch(t_a)) as ctx:
        change_member(ctx, manager_2_id, login=login, role="MANAGER")
    for wb in (wb_mgr, wb_mgr2, wb_op):
        with pytest.raises(AuthorizationError):
            wb.run_worker_tick(t_a, rw_id, _db_now())
    assert len(writes) == writes_before_guards

    # Explicitly revoking an approval record blocks approval_manager_retained and dispatch.
    raw_id, ra_dec = rev_approval_case["work"]["id"], rev_approval_case["decision"]
    _, _, ra_nonce = wb_mgr.request_decision_with_nonce(
        t_a, raw_id, now_iso, ra_dec["expires_at"], actor=manager_actor,
        binding={"decision_id": ra_dec["id"], "if_match_revision": ra_dec["revision"], "if_match_payload_hash": ra_dec["payload_hash"]},
        context=mgr_ctx,
    )
    wb_mgr.submit_decision(
        t_a, ra_dec["id"], now_iso, "approve", ra_dec["revision"], ra_dec["payload_hash"],
        approved_by=manager_actor, verified_actor_ref="session:mgr", nonce_id=ra_nonce,
        idempotency_key=_uid(), context=mgr_ctx,
    )
    with session.command(session.switch(t_a)) as ctx:
        ra_approval_id = ctx.conn.execute(
            """SELECT id::text FROM approval_record
               WHERE tenant_id = %s AND decision_id = %s
               ORDER BY reviewed_revision DESC LIMIT 1""",
            (t_a, ra_dec["id"]),
        ).fetchone()[0]
        approval_repository.revoke_approval(
            ctx.conn, tenant_id=t_a, revocation_id=_uid(), approval_id=ra_approval_id,
            revoked_by=manager_actor, reason="revoked for guard test",
            effective_at=ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat(),
        )
        assert ctx.conn.execute("SELECT approval_manager_retained(%s)", (ra_approval_id,)).fetchone()[0] is False
    for wb in (wb_mgr, wb_op):
        with pytest.raises(AuthorizationError):
            wb.run_worker_tick(t_a, raw_id, _db_now())
    assert len(writes) == writes_before_guards

    # 以同一個資料庫截止時間分別驗證批准到期與主管帳號到期，避免改寫不可變的批准紀錄。
    with session.command(session.switch(t_a)) as ctx:
        mgr4_now = ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc)
        mgr4_expiry = mgr4_now + timedelta(seconds=12)
        change_member(ctx, manager_4_id, login=login, role="MANAGER", expires_at=mgr4_expiry)

        def launch_expiring(label, deadline):
            return ins.launch_improvement_work(
                ctx.conn, business_key=f"improvement:pg-expiry-{label}", objective=f"Expiry {label}",
                content_diff={"description": label}, commercial_commitment_change=True,
                **dict(common, now=mgr4_now.isoformat(), expires_at=deadline,
                       manifest_items=[dict(ota_item, expires_at=deadline)]),
            )

        completed, pending, unsent = (
            launch_expiring(label, mgr4_expiry.isoformat()) for label in ("completed", "pending", "unsent")
        )
        member_completed = launch_expiring("member", expiry)

    for launch in (completed, pending, unsent):
        approve_managed(launch, wb_mgr, mgr_ctx)
    for launch in (exp_mgr_case, member_completed):
        approve_managed(launch, wb_mgr4, mgr4_ctx)
    for launch, finish in ((completed, True), (member_completed, True), (pending, False)):
        work_id = launch["work"]["id"]
        waiting = wb_op.run_worker_tick(t_a, work_id, _db_now())
        assert waiting["status"] == "WAITING_EXTERNAL"
        assert waiting["waiting_external"]["waiting_reason"] == "KNOWN_PENDING"
        if finish:
            child, = [t for t in wb_op._repo.list_tasks_for_work(t_a, work_id) if t["kind"] == "ACTION"]
            ota_connector.advance_review(t_a, child["business_key"], "LIVE_VERIFIED")
            assert wb_op.run_worker_tick(t_a, work_id, _db_now())["status"] == "COMPLETED"
    assert len(writes) == writes_before_guards + 3
    writes_before_guards = len(writes)
    completed_view = review_twice(completed, ["OTA"], [])
    member_view = review_twice(member_completed, ["OTA"], [])
    pending_view = review_twice(pending, [], ["OTA"])
    assert review_twice(unsent, [], ["OTA"])["execution"]["evidence_refs"] == []
    emw_id, em_dec = exp_mgr_case["work"]["id"], exp_mgr_case["decision"]
    with session.command(session.switch(t_a)) as ctx:
        em_approval_id = ctx.conn.execute(
            """SELECT id::text FROM approval_record
               WHERE tenant_id = %s AND decision_id = %s
               ORDER BY reviewed_revision DESC LIMIT 1""",
            (t_a, em_dec["id"]),
        ).fetchone()[0]
        assert ctx.conn.execute("SELECT approval_manager_retained(%s)", (em_approval_id,)).fetchone()[0] is True
        while ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc) <= mgr4_expiry:
            time.sleep(0.1)
        time.sleep(0.1)
        assert ctx.conn.execute("SELECT approval_manager_retained(%s)", (em_approval_id,)).fetchone()[0] is False
    assert review_twice(completed, ["OTA"], []) == completed_view
    assert review_twice(pending, [], ["OTA"]) == pending_view
    assert review_twice(member_completed, ["OTA"], []) == member_view
    assert review_twice(unsent, [], [])["execution"]["effective_at"] is None
    assert review_twice(exp_mgr_case, [], [])["execution"]["effective_at"] is None
    with pytest.raises(AuthorizationError):
        wb_op.run_worker_tick(t_a, unsent["work"]["id"], _db_now())
    for wb in (wb_mgr, wb_op):
        with pytest.raises(AuthorizationError):
            wb.run_worker_tick(t_a, emw_id, (mgr4_expiry + timedelta(seconds=1)).isoformat())
    assert len(writes) == writes_before_guards

    # Approve ver_approved_case while v1 is latest, then publish v2 -> reissue, submit, and dispatch ALL rejected.
    vaw_id, va_dec = ver_approved_case["work"]["id"], ver_approved_case["decision"]
    _, _, va_nonce = wb_mgr.request_decision_with_nonce(
        t_a, vaw_id, now_iso, va_dec["expires_at"], actor=manager_actor,
        binding={"decision_id": va_dec["id"], "if_match_revision": va_dec["revision"], "if_match_payload_hash": va_dec["payload_hash"]},
        context=mgr_ctx,
    )
    wb_mgr.submit_decision(
        t_a, va_dec["id"], now_iso, "approve", va_dec["revision"], va_dec["payload_hash"],
        approved_by=manager_actor, verified_actor_ref="session:mgr", nonce_id=va_nonce,
        idempotency_key=_uid(), context=mgr_ctx,
    )
    with session.command(session.switch(t_a)) as ctx:
        v2_content = {"name": "Tea Tour", "description": "V2 updated"}
        v2_approval_id, v2_approved_at = _approval(
            ctx.conn, t_a, north["work"], ver_service_id, 2, v2_content, [("OTA", north["account"])],
        )
        publication_repository.create_service_version(
            ctx.conn, tenant_id=t_a, version_id=ver_v2_id, service_id=ver_service_id,
            version=2, base_version=1, content=v2_content, change_diff={"description": "V2 updated"},
            content_hash=payload_hash(v2_content), approval_id=v2_approval_id, approved_at=v2_approved_at,
        )
    vpw_id, vp_dec = ver_pending_case["work"]["id"], ver_pending_case["decision"]
    with pytest.raises(AuthorizationStaleError):
        wb_mgr.request_decision_with_nonce(
            t_a, vpw_id, now_iso, vp_dec["expires_at"], actor=manager_actor,
            binding={"decision_id": vp_dec["id"], "if_match_revision": vp_dec["revision"], "if_match_payload_hash": vp_dec["payload_hash"]},
            context=mgr_ctx,
        )
    with pytest.raises(AuthorizationStaleError):
        wb_mgr.submit_decision(
            t_a, vp_dec["id"], now_iso, "approve", vp_dec["revision"], vp_dec["payload_hash"],
            approved_by=manager_actor, verified_actor_ref="session:mgr",
            nonce_id=ver_pending_case["confirmation_nonce"], idempotency_key=_uid(), context=mgr_ctx,
        )
    assert wb_mgr._repo.list_tasks_for_work(t_a, vpw_id) == []
    with pytest.raises(AuthorizationError):
        wb_mgr.run_worker_tick(t_a, vaw_id, _db_now())
    assert len(writes) == writes_before_guards

    # Approve blocked_after_approve while channel access is still enabled; disable before dispatch.
    bw_id, b_dec = blocked_after_approve["work"]["id"], blocked_after_approve["decision"]
    b_binding = {
        "decision_id": b_dec["id"],
        "if_match_revision": b_dec["revision"],
        "if_match_payload_hash": b_dec["payload_hash"],
    }
    _, _, b_nonce = wb_mgr.request_decision_with_nonce(
        t_a, bw_id, now_iso, b_dec["expires_at"], actor=manager_actor, binding=b_binding, context=mgr_ctx,
    )
    wb_mgr.submit_decision(
        t_a, b_dec["id"], now_iso, "approve", b_dec["revision"], b_dec["payload_hash"],
        approved_by=manager_actor, verified_actor_ref="session:mgr", nonce_id=b_nonce,
        idempotency_key=_uid(), context=mgr_ctx,
    )

    # Disabling channel access rejects pending stale_case AND blocks pre-dispatch on blocked_after_approve.
    with session.command(session.switch(t_a)) as ctx:
        publication_repository.set_channel_access(
            ctx.conn, tenant_id=t_a, channel="OTA", connector_account_id=north["account"],
            environment="MOCK", publication_enabled=False, reason="paused",
        )
    sw_id, s_dec = stale_case["work"]["id"], stale_case["decision"]
    s_binding = {
        "decision_id": s_dec["id"],
        "if_match_revision": s_dec["revision"],
        "if_match_payload_hash": s_dec["payload_hash"],
    }
    with pytest.raises(AuthorizationStaleError):
        wb_mgr.request_decision_with_nonce(
            t_a, sw_id, now_iso, s_dec["expires_at"], actor=manager_actor, binding=s_binding, context=mgr_ctx,
        )
    assert wb_mgr._repo.list_tasks_for_work(t_a, sw_id) == []
    with pytest.raises(AuthorizationError):
        wb_mgr.run_worker_tick(t_a, bw_id, _db_now())
    # Negative preview in SET TRANSACTION READ ONLY after channel disable: False, no locks/writes.
    b_auth_id = wb_mgr._repo.get_work_row(t_a, bw_id)["authority_context"]["execution_authorization_id"]["id"]
    b_child = next(t for t in wb_mgr._repo.list_tasks_for_work(t_a, bw_id) if t["kind"] == "ACTION")
    with repo_db.connect(app_database_url) as ro_conn:
        with ro_conn.transaction():
            ro_conn.execute("SET TRANSACTION READ ONLY")
            ro_conn.execute("SELECT set_config('app.tenant_id', %s, true)", (t_a,))
            ro_conn.execute("SELECT set_config('app.actor_id', %s, true)", (operator_actor_id,))
            ro_auth = wb_op._repo.build_auth_service(ro_conn, t_a)
            ro_now = ro_conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc).isoformat()
            assert ro_auth.is_execution_authorization_effective(
                tenant_id=t_a, authorization_id=b_auth_id, now=ro_now,
                child_task_id=ref(t_a, b_child["id"]),
            ) is False
            assert ro_conn.execute(
                """SELECT count(*) FROM pg_locks
                   WHERE pid = pg_backend_pid()
                     AND (locktype = 'tuple'
                          OR mode IN ('RowShareLock', 'RowExclusiveLock', 'ShareUpdateExclusiveLock'))"""
            ).fetchone()[0] == 0
    assert len(writes) == writes_before_guards

    # Expired decision fails closed with zero tasks/writes.
    ew_id, e_dec = exp_case["work"]["id"], exp_case["decision"]
    deadline = datetime.fromisoformat(e_dec["expires_at"])
    with session.command(session.switch(t_a)) as ctx:
        while ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0].astimezone(timezone.utc) <= deadline:
            time.sleep(0.1)
    time.sleep(0.1)
    with pytest.raises(DecisionNotPendingError):
        wb_mgr.request_decision_with_nonce(
            t_a, ew_id, (deadline + timedelta(seconds=1)).isoformat(), e_dec["expires_at"],
            actor=manager_actor, binding={
                "decision_id": e_dec["id"],
                "if_match_revision": e_dec["revision"],
                "if_match_payload_hash": e_dec["payload_hash"],
            }, context=mgr_ctx,
        )
    assert wb_mgr._repo.list_tasks_for_work(t_a, ew_id) == []

    # SERVICE_REVISION regression via OPERATOR still works end-to-end.
    sr_now = _db_now()
    sr_text = "新增平日下午茶席時段，現場中文接待。"
    sr_work = wb_op.propose_service_revision(
        t_a, ref(t_a, north["case"]), operator_actor,
        now=sr_now, due_at=expiry, merchant_text=sr_text,
        fields={
            "name": "午後茶席", "content": sr_text,
            "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
            "duration_minutes": 60, "capacity": 4, "available_times": "平日 14:00",
            "onsite_note": "中文", "channels": ["WEB"],
        },
    )
    wb_op.submit_missing_input(t_a, sr_work["id"], now=sr_now, asset_waived=True)
    _, sr_dec, sr_nonce = wb_op.request_decision_with_nonce(
        t_a, sr_work["id"], now=sr_now, expires_at=expiry, actor=operator_actor,
    )
    sr_running = wb_op.submit_decision(
        t_a, sr_dec["id"], sr_now, "approve", sr_dec["revision"], sr_dec["payload_hash"],
        approved_by=operator_actor, verified_actor_ref="session:op", nonce_id=sr_nonce,
        idempotency_key=_uid(), context=op_ctx,
    )
    assert sr_running["status"] == "RUNNING"
