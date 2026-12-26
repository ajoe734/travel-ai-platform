"""PostgreSQL end-to-end acceptance tests for FV1-IMPROVEMENT (0001-0014, app_role, StoreSession)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import (
    billing_repository,
    case_repository,
    full_v1,
    insight_repository,
    publication_repository,
    work_repository,
)
from db.seeds import full_v1 as seed
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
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
        assert commercial["decision"]["display_payload"]["work_revision"] == commercial["work"]["revision"] + 1
        assert commercial["authorization"] is None
        assert commercial["execution_tasks"] == []
        assert commercial["missing_material"] == req_mat

        # 3) Policy max_uses exhausted -> WAITING_DECISION (OUTSIDE_STANDING_POLICY).
        exhausted = svc.launch_improvement_work(
            conn, business_key="imp:pickup-2", objective="Second routine update",
            content_diff={"description": "Another clarification"},
            required_material=[], commercial_commitment_change=False, **common,
        )
        assert exhausted["mode"] == "REQUIRES_DECISION"
        assert exhausted["decision_reason"] == "OUTSIDE_STANDING_POLICY"
        assert exhausted["work"]["status"] == "WAITING_DECISION"
        assert exhausted["decision"]["display_payload"]["work_revision"] == exhausted["work"]["revision"] + 1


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
