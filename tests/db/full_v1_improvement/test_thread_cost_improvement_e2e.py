"""PostgreSQL E2E acceptance tests for FV1-IMPROVEMENT-COST (0001-0016, app_role, StoreSession).

Exercises the real persistence, billing, settlement, thread/channel/voice/handoff
and four-axis insight pathways without creating a second billing or analytics engine.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest

from db.repository import (
    billing_repository,
    case_repository,
    conversation_repository,
    db as repo_db,
    full_v1,
    insight_repository,
    outbox_inbox_repository,
    refund_repository,
    voice_repository,
    work_repository,
)
from db.repository.errors import IdempotencyConflict, RepositoryError
from db.repository.full_v1 import thread_scope
from services.authorization.repository import PostgresAuthorizationRepository, ref as auth_ref
from services.authorization.service import AuthorizationService
from services.billing import results as billing_results
from services.billing import settlement as billing_settlement
from services.billing.export import read_details
from services.conversations.ownership import LeaseEvent, apply_thread_event
from services.insights import (
    InsightError,
    InsightService,
    StoreImprovementAuthority,
    build_four_axis_overview,
    build_store_sources_for_context,
    summarize_cost_provenance,
    summarize_customer_breakdown,
    summarize_operations_breakdown,
)
from services.insights.improvement_metrics import calculate_periods
from services.organization.context import StoreSession

END_FAR = "2099-01-01T00:00:00Z"


def _uid() -> str:
    return str(uuid4())


def _ref(tenant_id: str, obj_id: str) -> dict[str, str]:
    return {"tenant_id": tenant_id, "id": obj_id}


def _scope_open(session: StoreSession, store_id: str):
    return session.switch(store_id)


@pytest.fixture(scope="module", autouse=True)
def _org_schema(admin_database_url: str) -> None:
    install_sql = Path(__file__).resolve().parents[3] / "services/organization/install.sql"
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        if admin.execute("SELECT to_regclass('public.scope_event')").fetchone()[0] is None:
            admin.execute(install_sql.read_text())


@pytest.fixture()
def thread_cost_stores(conn, admin_database_url: str, app_database_url: str, _org_schema) -> dict[str, str]:
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    org = _uid()
    actor = _uid()
    store_a = _uid()
    store_b = _uid()
    with psycopg.connect(admin_database_url) as admin:
        admin.execute(
            "INSERT INTO operating_organization (id, name) VALUES (%s, %s)",
            (org, "Synthetic Thread Cost Org"),
        )
        for store_id, label in ((store_a, "a"), (store_b, "b")):
            admin.execute(
                "INSERT INTO tenant (id, name, environment, organization_id) VALUES (%s, %s, 'TEST', %s)",
                (store_id, f"thread-cost-{label}-{store_id}", org),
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


def _open_session(info: dict[str, str]) -> tuple[psycopg.Connection, StoreSession]:
    c = repo_db.connect(info["app_database_url"])
    return c, StoreSession(c, organization_id=info["org"], actor_id=info["actor"])


def _register_room(conn, tenant_id: str, thread_id: str, channel: str, case_ids: list[str]) -> dict[str, str]:
    sid, account, conv = _uid(), _uid(), _uid()
    conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,%s)", (tenant_id, account, _uid(), channel))
    if channel == "VOICE":
        voice_repository.create_session(
            conn, tenant_id=tenant_id, session_id=sid, case_id=case_ids[0],
            transport="WEBRTC", provider_session_ref=sid, recording_policy={},
            recording_status="NOT_REQUESTED", case_owner_revision=0,
        )
        voice_repository.apply_session_command(conn, tenant_id=tenant_id, session_id=sid, command="start")
    conversation_repository.register_session(
        conn, thread_id=thread_id, conversation_id=conv, session_id=sid,
        account_id=account, channel=channel, external_ref=conv, provider_ref=sid,
        case_ids=case_ids, session_case=case_ids[0] if channel == "VOICE" else None,
    )
    return {"session_id": sid, "account_id": account, "conversation_id": conv}


def _seed_source_version(conn, tenant_id: str, account_id: str, source_id: str, observed_at: str) -> dict:
    src = {
        "schema_version": "1.0",
        "tenant_id": tenant_id,
        "account": _ref(tenant_id, account_id),
        "source": _ref(tenant_id, source_id),
        "scope": _ref(tenant_id, tenant_id),
        "external_ref": "faq-checkin",
        "purpose": "QUOTE",
        "usage": "ACTIVE",
        "observed_at": observed_at,
        "source_revision": "etag-1",
    }
    full_v1.record_source(conn, src, version_id=_uid(), revision=1, fragment_ref="fixture:faq", confirmed=True)
    return src


def _create_order_and_payment(conn, tenant_id: str, case_id: str, *, amount: int, currency: str, scale: str, created_at: str):
    quote_id, order_id, payment_id = _uid(), _uid(), _uid()
    conn.execute(
        """INSERT INTO quote_snapshot
               (tenant_id, id, case_id, content, content_hash,
                total_amount_minor_units, total_currency, total_currency_scale_ref, created_at)
           VALUES (%s, %s, %s, '{"ok":true}', repeat('a', 64), %s, %s, %s, %s)""",
        (tenant_id, quote_id, case_id, str(amount), currency, scale, created_at),
    )
    conn.execute(
        """INSERT INTO order_record
               (tenant_id, id, case_id, quote_id, status,
                total_amount_minor_units, total_currency, total_currency_scale_ref,
                supplier_booking_status, payment_status, created_at)
           VALUES (%s, %s, %s, %s, 'CONFIRMED', %s, %s, %s, 'CONFIRMED', 'CAPTURED', %s)""",
        (tenant_id, order_id, case_id, quote_id, str(amount), currency, scale, created_at),
    )
    conn.execute(
        """INSERT INTO payment
               (tenant_id, id, order_id, collector_account, environment,
                currency, currency_scale_ref, captured_amount_minor_units,
                refunded_amount_minor_units, created_at)
           VALUES (%s, %s, %s, 'psp-main', 'MOCK', %s, %s, %s, 0, %s)""",
        (tenant_id, payment_id, order_id, currency, scale, amount, created_at),
    )
    return order_id, payment_id


def _create_completed_work(conn, tenant_id: str, case_id: str, actor: str, *, created_at: str, verified_at: str) -> str:
    work_id = _uid()
    ev_id = _uid()
    work_repository.create_work(
        conn, tenant_id=tenant_id, work_id=work_id, case_id=case_id,
        work_type="BOOKING", objective="Synthetic booking",
        completion_contract_version="v1", completion_conditions=[{"id": "c1", "required": True, "satisfied": True}],
        principal={"actor_kind": "AI_AGENT", "actor_id": actor}, status="RUNNING",
    )
    conn.execute(
        "UPDATE work SET created_at = %s WHERE tenant_id = %s AND id = %s",
        (created_at, tenant_id, work_id),
    )
    conn.execute(
        """INSERT INTO completion_evidence
               (tenant_id, id, work_id, evidence_type, source_account, environment,
                external_ref, source_revision, observed_at, verified_at, payload_hash, verifier_version)
           VALUES (%s, %s, %s, 'SUPPLY_CONFIRMED', %s, 'MOCK', %s, 'rev-1', %s, %s, repeat('e', 64), 'v1')""",
        (tenant_id, ev_id, work_id, _uid(), f"ext:{work_id}", verified_at, verified_at),
    )
    completion = {"evidence_refs": [{"tenant_id": tenant_id, "id": ev_id}], "completed_at": verified_at}
    conn.execute(
        "UPDATE work SET status = 'COMPLETED', completion_record = %s::jsonb WHERE tenant_id = %s AND id = %s",
        (json.dumps(completion), tenant_id, work_id),
    )
    work_repository.append_work_event(
        conn, tenant_id=tenant_id, work_id=work_id, event_type="work.completed",
        schema_version="1.0", payload={"completion_record": completion}, occurred_at=verified_at,
    )
    return work_id


def test_thread_cost_replay_handoff_exclusion_and_four_axis_metrics_pg(thread_cost_stores):
    """[metric_provenance] [cost_replay]: multi-channel Thread costs, handoff exclusion, refund reversal."""
    info = thread_cost_stores
    store_a, actor = info["store_a"], info["actor"]
    now = datetime.now(timezone.utc)
    day_p1 = (now - timedelta(days=3)).date()
    day_p2 = (now - timedelta(days=1)).date()
    day_end = (now + timedelta(days=2)).date()

    t_p1 = datetime(day_p1.year, day_p1.month, day_p1.day, 10, 0, 0, tzinfo=timezone.utc)
    t_p1_later = t_p1 + timedelta(minutes=5)
    t_p2 = datetime(day_p2.year, day_p2.month, day_p2.day, 10, 0, 0, tzinfo=timezone.utc)
    as_of_p1 = datetime(day_p2.year, day_p2.month, day_p2.day, 0, 0, 0, tzinfo=timezone.utc)
    as_of_p2 = datetime(day_end.year, day_end.month, day_end.day, 0, 0, 0, tzinfo=timezone.utc)
    ai_actor = _uid()

    c, session = _open_session(info)
    try:
        scope_a = _scope_open(session, store_a)
        with session.command(scope_a) as ctx:
            conn = ctx.conn
            case_conv = _uid()
            case_unconv = _uid()
            for cid, ctype in ((case_conv, "BOOKING"), (case_unconv, "INQUIRY")):
                case_repository.create_case(
                    conn, tenant_id=store_a, case_id=cid, case_type=ctype,
                    demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": actor},
                    next_step={"topic": "stay"},
                )
                conn.execute(
                    "UPDATE case_record SET created_at = %s WHERE tenant_id = %s AND id = %s",
                    (t_p1.isoformat(), store_a, cid),
                )

            thread_id = _uid()
            line_room = _register_room(conn, store_a, thread_id, "LINE", [case_conv, case_unconv])
            voice_room = _register_room(conn, store_a, thread_id, "VOICE", [case_conv])
            source_id = conn.execute(
                "SELECT source_id::text FROM source_account WHERE tenant_id=%s AND id=%s",
                (store_a, line_room["account_id"]),
            ).fetchone()[0]
            src_dict = _seed_source_version(conn, store_a, line_room["account_id"], source_id, t_p1.isoformat())

            lease1 = {
                "schema_version": "1.1", "tenant_id": store_a, "thread": _ref(store_a, thread_id),
                "owner": _ref(store_a, ai_actor), "owner_epoch": 1, "state": "AI_ACTIVE",
                "expires_at": END_FAR, "handoff_attempt": None, "accepted_evidence": None, "connected_evidence": None,
            }
            thread_scope.append_lease(conn, lease1, expected_epoch=0)

            base_ev = {
                "schema_version": "1.1", "tenant_id": store_a, "session": _ref(store_a, line_room["session_id"]),
                "case": _ref(store_a, case_conv), "occurred_at": t_p1.isoformat(), "received_at": t_p1.isoformat(),
                "causation_id": None, "correlation_id": _uid(), "visibility": "traveler_visible",
                "producer": "pg-line", "content_hash": "a" * 64, "content_ref": _ref(store_a, _uid()),
                "retention": "RETAINED",
            }
            ai_ev = {
                **base_ev, "event_id": _uid(), "sequence": 1, "aggregate_version": 1, "channel_sequence": 1,
                "source_event_id": "ev-ai-1", "event_type": "AI_RESPONSE", "owner_epoch": 1,
                "actor": {"actor_kind": "AI_AGENT", "actor_id": ai_actor},
                "evidence_links": [{
                    "schema_version": "1.1", "tenant_id": store_a, "source": src_dict,
                    "payload_hash": "c" * 64, "visibility": "traveler_visible", "evidence_ref": _ref(store_a, _uid()),
                }],
            }
            assert conversation_repository.append_event(
                conn, thread_id=thread_id, account_id=line_room["account_id"], expected_revision=0, event=ai_ev,
            ) == "CREATED"

            # Reply delivery attempts (failed + delivered)
            del_fail, del_ok = _uid(), _uid()
            for attempt_id, status, at in ((del_fail, "FAILED", t_p1), (del_ok, "DELIVERED", t_p1_later)):
                outbox_inbox_repository.append_next_outbox_event(
                    conn, tenant_id=store_a, event_id=attempt_id,
                    aggregate_type="CustomerReplyDelivery", aggregate_id=ai_ev["event_id"],
                    event_type="Conversation.DeliveryAttemptRecorded", schema_version="1.0",
                    payload={"attempt_id": attempt_id, "status": status},
                    occurred_at=at.isoformat(), causation_id=ai_ev["event_id"], correlation_id=thread_id,
                )
            # Split-time REPLY_DELIVERY: Started at t_p1, Recorded DELIVERED at t_p1_later
            attempt_split = _uid()
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=store_a, event_id=_uid(),
                aggregate_type="CustomerReplyDispatch", aggregate_id=attempt_split,
                event_type="Conversation.DeliveryAttemptStarted", schema_version="1.0",
                payload={"attempt_id": attempt_split, "reply_event_id": ai_ev["event_id"]},
                occurred_at=t_p1.isoformat(), causation_id=ai_ev["event_id"], correlation_id=thread_id,
            )

            # Voice media events across reconnect generations 1 & 2
            media_g1, media_g2 = _uid(), _uid()
            for mid, gen in ((media_g1, 1), (media_g2, 2)):
                outbox_inbox_repository.append_next_outbox_event(
                    conn, tenant_id=store_a, event_id=mid,
                    aggregate_type="VoiceGateway", aggregate_id=voice_room["session_id"],
                    event_type="VoiceGateway.Media", schema_version="1.0",
                    payload={"kind": "ended", "generation": gen, "call_id": "call-pg-1"},
                    occurred_at=t_p1.isoformat(), correlation_id=thread_id,
                )

            # Async media
            async_id = _uid()
            conn.execute(
                """INSERT INTO asynchronous_media_intake
                       (tenant_id, id, case_id, source_event_id, producer_ref, payload_hash,
                        media_kind, asset_ref, status, created_at)
                   VALUES (%s, %s, %s, 'am-1', 'line', repeat('f', 64), 'AUDIO_MESSAGE', 'obj://1', 'READY', %s)""",
                (store_a, async_id, case_unconv, t_p1.isoformat()),
            )

            # Order + payment + settlement + billing contract
            order_id, payment_id = _create_order_and_payment(
                conn, store_a, case_conv, amount=1000, currency="TWD", scale="twd-v1", created_at=t_p1.isoformat(),
            )
            billing_repository.record_order_attribution(
                conn, tenant_id=store_a, order_id=order_id, attribution_kind="CHANNEL_CUSTOMER",
                source_channel="LINE", source_customer_ref="cust-1", evidence={"src": "line"},
                attributed_at=t_p1.isoformat(),
            )
            terms = {
                "rates": {"WORK_COMPLETED": {"unit": "work", "minor_units": 20, "included": 0}},
                "settlement_bps": {
                    "CHANNEL_CUSTOMER": {"PLATFORM_REVENUE": 1500, "CHANNEL_COMMISSION": 500},
                },
            }
            contract_id = "c-thread-cost"
            billing_repository.create_contract_version(
                conn, tenant_id=store_a, contract_version_id=_uid(), contract_id=contract_id,
                version=1, terms=terms, terms_hash=billing_results.digest(terms),
                currency="TWD", currency_scale_ref="twd-v1", effective_at=t_p1.isoformat(),
            )
            work_id = _create_completed_work(
                conn, store_a, case_conv, actor, created_at=t_p1.isoformat(), verified_at=t_p1_later.isoformat(),
            )
            fee1 = billing_results.charge_result(conn, contract_id=contract_id, kind="WORK_COMPLETED", source_id=work_id)
            fee2 = billing_results.charge_result(conn, contract_id=contract_id, kind="WORK_COMPLETED", source_id=work_id.upper())
            assert fee1["id"] == fee2["id"] and fee1["amount_minor_units"] == 20

            # Record thread usage costs: MODEL (INCOMPLETE -> finalized in P2), QUERY, MESSAGE (fail+ok), VOICE (gen1+2), ASYNC_MEDIA
            model_usage = _uid()
            inc = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev["event_id"],
                usage_id=model_usage, cost_kind="MODEL", quantity=800, unit="tokens",
                observed_at=t_p1_later, work_id=work_id, order_id=order_id,
            )
            assert inc["cost_status"] == "INCOMPLETE" and inc["amount_minor_units"] is None

            q_row = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="KNOWLEDGE_RETRIEVAL", source_ref_id=ai_ev["event_id"],
                usage_id=_uid(), cost_kind="QUERY", quantity=1, unit="query",
                observed_at=t_p1_later, work_id=work_id, order_id=order_id,
                amount_minor_units=5, currency="TWD", currency_scale_ref="twd-v1", provider_usage_ref="rag-pg-1",
            )
            q_replay = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id.upper(), source_kind="KNOWLEDGE_RETRIEVAL",
                source_ref_id=UUID(ai_ev["event_id"]).hex,
                usage_id=q_row["business_key"].split(":", 1)[1].upper(),
                cost_kind="QUERY", quantity=1, unit="query",
                observed_at=t_p1_later, work_id=work_id, order_id=order_id,
                amount_minor_units=5, currency="TWD", currency_scale_ref="twd-v1", provider_usage_ref="rag-pg-1",
            )
            assert q_row["id"] == q_replay["id"]

            for aid, ref_key in ((del_fail, "msg-fail"), (del_ok, "msg-ok")):
                billing_results.record_thread_usage_cost(
                    conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=aid,
                    reply_event_id=ai_ev["event_id"], usage_id=_uid(), cost_kind="MESSAGE",
                    quantity=1, unit="message", observed_at=t_p1_later,
                    work_id=work_id, order_id=order_id,
                    amount_minor_units=2, currency="TWD", currency_scale_ref="twd-v1", provider_usage_ref=ref_key,
                )
            # Finding 1 PG regression: replay INCOMPLETE across DeliveryAttemptStarted -> DeliveryAttemptRecorded
            split_usage = _uid()
            with pytest.raises(RepositoryError, match="耗用觀測時間早於回覆投遞嘗試時間"):
                with conn.transaction():
                    billing_results.record_thread_usage_cost(
                        conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=attempt_split,
                        reply_event_id=ai_ev["event_id"], usage_id=split_usage, cost_kind="MESSAGE",
                        quantity=1, unit="message", observed_at=t_p1 - timedelta(minutes=1),
                        work_id=work_id, order_id=order_id,
                    )
            split_inc = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=attempt_split,
                reply_event_id=ai_ev["event_id"], usage_id=split_usage, cost_kind="MESSAGE",
                quantity=1, unit="message", observed_at=t_p1,
                work_id=work_id, order_id=order_id,
            )
            assert split_inc["cost_status"] == "INCOMPLETE"
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=store_a, event_id=attempt_split,
                aggregate_type="CustomerReplyDelivery", aggregate_id=ai_ev["event_id"],
                event_type="Conversation.DeliveryAttemptRecorded", schema_version="1.0",
                payload={"attempt_id": attempt_split, "status": "DELIVERED"},
                occurred_at=t_p1_later.isoformat(), causation_id=ai_ev["event_id"], correlation_id=thread_id,
            )
            split_replay = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=attempt_split,
                reply_event_id=ai_ev["event_id"], usage_id=split_usage, cost_kind="MESSAGE",
                quantity=1, unit="message", observed_at=t_p1,
                work_id=work_id, order_id=order_id,
            )
            assert split_replay["id"] == split_inc["id"]
            with pytest.raises(RepositoryError, match="耗用觀測時間早於回覆投遞嘗試時間"):
                with conn.transaction():
                    billing_results.record_thread_usage_cost(
                        conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=attempt_split,
                        reply_event_id=ai_ev["event_id"], usage_id=_uid(), cost_kind="MESSAGE",
                        quantity=1, unit="message", observed_at=t_p1 - timedelta(minutes=1),
                        work_id=work_id, order_id=order_id,
                    )
            split_fin = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=attempt_split,
                reply_event_id=ai_ev["event_id"], usage_id=split_usage, cost_kind="MESSAGE",
                quantity=1, unit="message", observed_at=t_p1_later,
                work_id=work_id, order_id=order_id,
                amount_minor_units=3, currency="TWD", currency_scale_ref="twd-v1",
                provider_usage_ref="msg-split-fin",
            )
            assert split_fin["supersedes_cost_id"] == split_inc["id"]
            assert split_fin["evidence"]["delivery_status"] == "DELIVERED"
            for mid, ref_key, mins in ((media_g1, "v-g1", 3), (media_g2, "v-g2", 2)):
                billing_results.record_thread_usage_cost(
                    conn, thread_id=thread_id, source_kind="VOICE_MEDIA", source_ref_id=mid,
                    session_id=voice_room["session_id"], usage_id=_uid(), cost_kind="VOICE",
                    quantity=mins, unit="minutes", observed_at=t_p1_later,
                    work_id=work_id, order_id=order_id,
                    amount_minor_units=mins * 10, currency="TWD", currency_scale_ref="twd-v1", provider_usage_ref=ref_key,
                )
            billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="ASYNC_MEDIA", source_ref_id=async_id,
                usage_id=_uid(), cost_kind="VOICE", quantity=1, unit="audio_file",
                observed_at=t_p1_later, case_id=case_unconv,
                amount_minor_units=12, currency="TWD", currency_scale_ref="twd-v1", provider_usage_ref="am-stt-1",
            )

            # Settle capture (inside own savepoint)
            billing_settlement.settle_capture(conn, payment_id=payment_id, contract_id=contract_id)

            # Closed P1 verification: MODEL INCOMPLETE stays missing (never zero)
            p1_summary = billing_repository.cost_summary_by_outcome(
                conn, tenant_id=store_a,
                period_start=datetime(day_p1.year, day_p1.month, day_p1.day, tzinfo=timezone.utc).isoformat(),
                period_end=as_of_p1.isoformat(),
            )
            assert any(r["cost_status"] == "INCOMPLETE" and r["amount_minor_units"] is None for r in p1_summary["by_outcome"])

            # P2: finalize MODEL cost, record refund + settle_refund, transition Thread to HUMAN_ACTIVE
            fin = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="CONVERSATION_EVENT", source_ref_id=ai_ev["event_id"],
                usage_id=model_usage, cost_kind="MODEL", quantity=800, unit="tokens",
                observed_at=t_p2, work_id=work_id, order_id=order_id,
                amount_minor_units=18, currency="TWD", currency_scale_ref="twd-v1", provider_usage_ref="llm-pg-fin",
            )
            assert fin["supersedes_cost_id"] == inc["id"]

            refund_id = _uid()
            refund_repository.reserve_refund(
                conn,
                tenant_id=store_a,
                payment_id=payment_id,
                refund_id=refund_id,
                business_key=f"ref:{refund_id}",
                amount_minor_units=200,
                currency="TWD",
                currency_scale_ref="twd-v1",
            )
            refund_repository.mark_refund_succeeded(
                conn,
                tenant_id=store_a,
                refund_id=refund_id,
                provider_refund_id=f"pr:{refund_id}",
                source_revision="rev-1",
                evidence={"ok": True},
            )
            billing_settlement.settle_refund(conn, refund_id=refund_id)

            # Real Thread human handoff via ownership.apply_thread_event (no HUMAN cost needed to exclude automation!)
            req = LeaseEvent(
                event_id=_uid(), thread=_ref(store_a, thread_id), expected_epoch=1,
                kind="REQUEST", attempt=_ref(store_a, _uid()),
            )
            apply_thread_event(conn, req)
            claim = LeaseEvent(
                event_id=_uid(), thread=_ref(store_a, thread_id), expected_epoch=2,
                kind="CLAIM", attempt=req.attempt, actor=_ref(store_a, actor), source="INBOX",
                accepted_evidence=_ref(store_a, _uid()), connected_evidence=_ref(store_a, _uid()),
            )
            proof = {
                "thread": req.thread, "attempt": req.attempt, "actor": claim.actor,
                "expected_epoch": 2, "accepted": claim.accepted_evidence,
                "connected": claim.connected_evidence, "outcome": "CLAIMED",
            }
            apply_thread_event(conn, claim, read_evidence=lambda *_: proof)

            # Period checks across P1 and P2 (before recording HUMAN cost: handoff alone excludes automation)
            p2_summary = billing_repository.cost_summary_by_outcome(
                conn, tenant_id=store_a,
                period_start=datetime(day_p1.year, day_p1.month, day_p1.day, tzinfo=timezone.utc).isoformat(),
                period_end=as_of_p2.isoformat(),
            )
            assert p2_summary["automatic_success_case_count"] == 0

            # Also exercise HUMAN_HANDOFF source_kind against the persisted Thread.LeaseEvent outbox row
            claim_outbox_id = conn.execute(
                """SELECT id::text FROM outbox_event
                   WHERE tenant_id=%s AND aggregate_type='Thread' AND aggregate_id=%s
                     AND event_type='Thread.LeaseEvent' AND payload->>'state'='HUMAN_ACTIVE'
                   ORDER BY sequence DESC LIMIT 1""",
                (store_a, thread_id),
            ).fetchone()[0]
            h_row = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="HUMAN_HANDOFF", source_ref_id=claim_outbox_id,
                case_id=case_conv, usage_id=_uid(), cost_kind="HUMAN", quantity=5, unit="minutes",
                observed_at=datetime.now(timezone.utc) + timedelta(seconds=1),
                amount_minor_units=50, currency="TWD", currency_scale_ref="twd-v1", provider_usage_ref="staff-pg-1",
            )
            assert h_row["manual_remediation"] is True

            sources = build_store_sources_for_context(
                ctx, timezone="UTC", as_of=as_of_p2.isoformat(), version="v-e2e", date_basis="order",
            )
            periods = calculate_periods(
                sources, tenant_id=store_a, store_id=store_a, case_id=case_conv,
                boundaries=(day_p1, day_p2, day_end), minimum_sample=1,
            )
            ops_p1 = next(m for m in periods[0] if m["metric_key"] == "fully_automated_rate")
            assert ops_p1["denominator"]["value"] == 1
            assert ops_p1["numerator"]["value"] == 0

            ops_bd = summarize_operations_breakdown(
                insight_repository.read_improvement_work_rows(conn, tenant_id=store_a, as_of=as_of_p2.isoformat())
            )
            assert ops_bd["manual_recovery_excluded_count"] == 1
            assert ops_bd["manual_recovery_reasons"]["thread_handoff"] == 1

            cust_bd = summarize_customer_breakdown(
                insight_repository.read_improvement_case_rows(conn, tenant_id=store_a, as_of=as_of_p2.isoformat())
            )
            assert cust_bd["channel_counts"] == {"LINE": 2, "VOICE": 1}

            order_data = insight_repository.read_improvement_order_rows(conn, tenant_id=store_a, as_of=as_of_p2.isoformat())
            prov_p1 = summarize_cost_provenance(order_data, period_start=t_p1.replace(hour=0).isoformat(), period_end=as_of_p1.isoformat())
            assert prov_p1["missing_cost_ids"] == [inc["id"]]
            assert prov_p1["unconverted_cost_ids"]

            prov_full = summarize_cost_provenance(order_data, period_start=t_p1.replace(hour=0).isoformat(), period_end=as_of_p2.isoformat())
            assert prov_full["settlement_by_unit"]["TWD:twd-v1"]["GMV"] == 800
            assert prov_full["settlement_by_unit"]["TWD:twd-v1"]["PLATFORM_REVENUE"] == 120
            assert prov_full["settlement_by_unit"]["TWD:twd-v1"]["CHANNEL_COMMISSION"] == 40
            assert prov_full["missing_cost_ids"] == []
            assert prov_full["costs_by_kind"]["MODEL"]["corrections"] == [{"id": fin["id"], "supersedes_cost_id": inc["id"]}]
            assert prov_full["costs_by_kind"]["HUMAN"]["actual_by_unit"] == {"TWD:twd-v1": 50}

            overview = build_four_axis_overview(periods[0])
            assert overview["causality"] == "not_established"
            assert overview["denominator_separation"]["mixed_allowed"] is False

        details = read_details(session, scope_a, before=as_of_p2)
        assert details["missing_count"] == 0
        assert details["automation"]["automatic_success_case_count"] == 0
    finally:
        c.close()


def test_improvement_work_traces_back_to_source_channels_and_cross_tenant_fails_closed(thread_cost_stores):
    """[improvement_work]: policy-covered vs decision Work trace back to LINE/VOICE; foreign tenant isolated."""
    info = thread_cost_stores
    store_a, store_b, actor = info["store_a"], info["store_b"], info["actor"]
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    exp_iso = (now + timedelta(days=7)).isoformat()

    c, session = _open_session(info)
    try:
        # Seed a real foreign-tenant thread in Store B for spoofed same-tenant tests
        scope_b_seed = _scope_open(session, store_b)
        with session.command(scope_b_seed) as ctx_b_seed:
            case_b = _uid()
            case_repository.create_case(
                ctx_b_seed.conn, tenant_id=store_b, case_id=case_b, case_type="INQUIRY",
                demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": actor},
                next_step={"topic": "foreign"},
            )
            thread_b = _uid()
            _register_room(ctx_b_seed.conn, store_b, thread_b, "LINE", [case_b])

        scope_a = _scope_open(session, store_a)
        with session.command(scope_a) as ctx:
            conn = ctx.conn
            case_id = _uid()
            case_other = _uid()
            for cid, topic in ((case_id, "faq"), (case_other, "unrelated")):
                case_repository.create_case(
                    conn, tenant_id=store_a, case_id=cid, case_type="IMPROVEMENT",
                    demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": actor},
                    next_step={"topic": topic},
                )
            thread_id = _uid()
            thread_other = _uid()
            line_room_a = _register_room(conn, store_a, thread_id, "LINE", [case_id])
            _register_room(conn, store_a, thread_id, "VOICE", [case_id])
            _register_room(conn, store_a, thread_other, "WEB", [case_other])

            insight = InsightService().record_observation(
                conn, tenant_id=store_a, case_id=case_id, query_version="v1",
                metric_key="known_cost_contribution", period_start=(now - timedelta(days=2)).isoformat(),
                period_end=now_iso, numerator={"value": 100}, denominator={"value": 1},
                coverage={"axis": "Profit"}, case_dedupe_version="v1",
                observed_facts=[{"source_ref": "platform:billing"}], hypotheses=[],
                evidence_refs=[{"tenant_id": store_a, "thread_id": thread_id}],
            )

            # Standing-policy grant for routine FAQ update + out-of-scope decision check
            authority = StoreImprovementAuthority(permits_fn=lambda *_: True)
            auth_repo = PostgresAuthorizationRepository(conn, tenant_id=store_a, authority=authority)
            auth_svc = AuthorizationService(auth_repo)
            seed_work = _uid()
            work_repository.create_work(
                conn, tenant_id=store_a, work_id=seed_work, case_id=case_id,
                work_type="IMPROVEMENT", objective="seed grant",
                completion_contract_version="v1", completion_conditions=[],
                principal={"actor_kind": "AI_AGENT", "actor_id": actor}, status="RUNNING",
            )
            employee = {"actor_kind": "EMPLOYEE", "actor_id": actor}
            target_id = auth_ref(store_a, _uid())
            grant_item = {
                "item_id": "item-1",
                "operation": "publication.update",
                "purpose": "CONTENT_UPDATE",
                "channel": "LINE",
                "account": "line-acct-1",
                "resource_ref": target_id,
                "resource_revision": 1,
                "expires_at": exp_iso,
            }
            grant_payload = {
                "schema_version": "1.0",
                "canonicalization_version": "travel-canonical-json-v1",
                "tenant_id": store_a,
                "purpose": "CONTENT_UPDATE",
                "target_type": "SERVICE",
                "target_id": target_id,
                "target_revision": 1,
                "work_id": auth_ref(store_a, seed_work),
                "root_business_key": f"policy:content-update:{seed_work}",
                "operation": "publication.update",
                "service_or_policy_version": "v1",
                "expires_at": exp_iso,
                "data_purpose": "operations",
                "manifest_items": [grant_item],
                "customer_impact": "low",
                "required_consent_refs": [],
                "approval_option_id": "grant",
                "max_uses": 1,
                "principal_kind": "AI_AGENT",
            }
            dec, nonce = auth_svc.create_decision(
                tenant_id=store_a,
                work_id=auth_ref(store_a, seed_work),
                decision_type="AUTHORITY_GRANT",
                options=[{"option_id": "grant", "description": "Grant routine content updates"}],
                display_payload=grant_payload,
                target_revision=1,
                expires_at=exp_iso,
                requested_role="EMPLOYEE",
                created_at=now_iso,
            )
            auth_svc.approve_decision(
                tenant_id=store_a,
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
            svc = InsightService()
            common = dict(
                tenant_id=store_a, case_id=case_id, objective="Improve FAQ copy",
                insight_id=insight["id"], evidence_refs=[{"tenant_id": store_a, "thread_id": thread_id}],
                hypothesis_refs=[], content_diff={"faq": "clearer"},
                cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE", "VOICE"]},
                required_material=[], principal={"actor_kind": "AI_AGENT", "actor_id": actor},
                operation="publication.update", purpose="CONTENT_UPDATE", data_purpose="operations",
                target_type="SERVICE", target_id=target_id, target_revision=1,
                service_or_policy_version="v1", expires_at=exp_iso, now=now_iso, customer_impact="low",
                authorization_service=auth_svc, authority=authority,
            )
            # Cross-tenant, spoofed same-tenant, unrelated-case, conflicting-alias and malformed evidence rejected before write
            nonexistent_tid = _uid()
            bad_ev_cases = [
                ([{"tenant_id": store_b, "thread_id": thread_id}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "thread_id": thread_b}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "thread_id": nonexistent_tid}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "thread_id": thread_other}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "thread_id": "not-a-uuid"}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "thread_id": thread_id, "thread": {"id": nonexistent_tid}}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "thread_id": thread_id, "thread": {"id": thread_other}}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "session_id": line_room_a["session_id"], "session": {"id": _uid()}}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "kind": "operating_insight", "insight_id": insight["id"], "id": _uid()}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "insight_id": insight["id"], "operating_insight": {"id": _uid()}}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "thread": "malformed"}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "session": {"id": "not-uuid"}}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "case_id": case_id, "session": {"id": line_room_a["session_id"], "case_id": case_other}}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "case_id": case_id, "session": {"id": line_room_a["session_id"], "case": {"id": case_other}}}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "case_id": case_id, "session": {"id": line_room_a["session_id"], "thread_id": thread_other}}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "case_id": case_id, "session": {"id": line_room_a["session_id"], "thread": {"id": thread_other}}}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "case_id": case_id, "thread_id": thread_id, "session": {"id": line_room_a["session_id"], "thread_id": thread_other}}], "IMPROVEMENT_EVIDENCE_INVALID"),
                ([{"tenant_id": store_a, "case_id": case_id, "thread": {"id": thread_id, "case_id": case_other}}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
                ([{"tenant_id": store_a, "case_id": case_id, "operating_insight": {"id": insight["id"], "case_id": case_other}}], "IMPROVEMENT_EVIDENCE_SCOPE_MISMATCH"),
            ]
            works_before = conn.execute("SELECT count(*) FROM work WHERE tenant_id=%s", (store_a,)).fetchone()[0]
            props_before = conn.execute("SELECT count(*) FROM change_proposal WHERE tenant_id=%s", (store_a,)).fetchone()[0]
            insights_before = conn.execute("SELECT count(*) FROM operating_insight WHERE tenant_id=%s", (store_a,)).fetchone()[0]
            for bad_refs, err_code in bad_ev_cases:
                with pytest.raises(InsightError, match=err_code):
                    svc.launch_improvement_work(
                        conn, **{**common, "business_key": f"imp:bk-bad-{_uid()}", "manifest_items": [grant_item],
                                 "evidence_refs": bad_refs},
                    )
                with pytest.raises(InsightError, match=err_code):
                    svc.propose_change(
                        conn, tenant_id=store_a, case_id=case_id, work_id=seed_work, insight_id=insight["id"],
                        evidence_refs=bad_refs, hypothesis_refs=[], content_diff={"faq": "x"},
                        cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
                        required_material=[],
                    )
                with pytest.raises(ValueError, match=err_code):
                    insight_repository.create_proposal(
                        conn, tenant_id=store_a, proposal_id=_uid(), case_id=case_id, work_id=seed_work,
                        insight_id=insight["id"], evidence_refs=bad_refs, hypothesis_refs=[],
                        content_diff={"faq": "x"}, cost_impact={"estimated_minor_units": 0},
                        shared_resource_impact={"channels": ["LINE"]}, required_material=[],
                    )
                with pytest.raises(InsightError, match=err_code):
                    svc.record_observation(
                        conn, tenant_id=store_a, case_id=case_id, query_version="v1",
                        metric_key="known_cost_contribution", period_start=(now - timedelta(days=2)).isoformat(),
                        period_end=now_iso, numerator={"value": 1}, denominator={"value": 1},
                        coverage={"axis": "Profit"}, case_dedupe_version="v1",
                        observed_facts=[{"source_ref": "platform:billing"}], hypotheses=[],
                        evidence_refs=bad_refs,
                    )
            assert conn.execute("SELECT count(*) FROM work WHERE tenant_id=%s", (store_a,)).fetchone()[0] == works_before
            assert conn.execute("SELECT count(*) FROM change_proposal WHERE tenant_id=%s", (store_a,)).fetchone()[0] == props_before
            assert conn.execute("SELECT count(*) FROM operating_insight WHERE tenant_id=%s", (store_a,)).fetchone()[0] == insights_before

            # Equivalent normalized aliases (upper/hex) succeed and verify cleanly on reread
            alias_positive_refs = [
                {
                    "tenant_id": store_a,
                    "thread_id": thread_id,
                    "thread": {"id": UUID(thread_id).hex},
                    "session_id": line_room_a["session_id"].upper(),
                    "session": {"id": UUID(line_room_a["session_id"]).hex},
                },
                {
                    "tenant_id": store_a,
                    "case_id": case_id,
                    "session": {
                        "id": line_room_a["session_id"],
                        "case_id": case_id.upper(),
                        "case": {"id": UUID(case_id).hex},
                        "thread_id": thread_id.upper(),
                        "thread": {"id": UUID(thread_id).hex},
                    },
                },
                {
                    "tenant_id": store_a,
                    "kind": "operating_insight",
                    "insight_id": insight["id"],
                    "id": insight["id"].upper(),
                    "operating_insight": {"id": UUID(insight["id"]).hex},
                    "result_hash": insight["result_hash"],
                    "sources": insight["evidence_refs"],
                },
            ]
            direct_prop = svc.propose_change(
                conn, tenant_id=store_a, case_id=case_id, work_id=seed_work, insight_id=insight["id"],
                evidence_refs=alias_positive_refs,
                hypothesis_refs=[], content_diff={"faq": "direct"},
                cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
                required_material=[],
            )
            assert direct_prop["case_id"] == case_id
            direct_state = insight_repository.read_proposal_execution_state(
                conn, tenant_id=store_a, proposal_id=direct_prop["id"],
            )
            assert direct_state["verified_proposal_evidence_refs"] == alias_positive_refs
            assert direct_state["unverified_proposal_evidence_refs"] == []

            # Policy-covered launch creates durable Work + AuthorizationUse-bound ExecutionTask; replay is idempotent
            covered = svc.launch_improvement_work(
                conn, **{**common, "business_key": "imp:bk-policy", "manifest_items": [grant_item],
                         "commercial_commitment_change": False},
            )
            assert covered["mode"] == "POLICY_AUTHORIZED"
            assert covered["replayed"] is False
            assert covered["authorization_use"] is not None
            assert covered["execution_tasks"][0]["authorization_use_id"] == covered["authorization_use"]["id"]
            replayed = svc.launch_improvement_work(
                conn, **{**common, "business_key": "imp:bk-policy", "manifest_items": [grant_item],
                         "commercial_commitment_change": False},
            )
            assert replayed["replayed"] is True
            assert replayed["work"]["id"] == covered["work"]["id"]
            assert replayed["proposal"]["id"] == covered["proposal"]["id"]

            # Out-of-scope commercial commitment change creates DecisionRequest without ExecutionTask
            over = svc.launch_improvement_work(
                conn, **{**common, "business_key": "imp:bk-over", "manifest_items": [grant_item],
                         "commercial_commitment_change": True},
            )
            assert over["mode"] == "REQUIRES_DECISION"
            assert over["execution_tasks"] == []
            assert over["work"]["status"] == "WAITING_DECISION"

            review = svc.review_improvement_effect(
                conn, tenant_id=store_a, proposal_id=over["proposal"]["id"], revision=1, now=now_iso,
            )
            assert sorted(ch["channel"] for ch in review["execution"]["source_channels"]) == ["LINE", "VOICE"]
            assert review["execution"]["proposal_evidence_refs"] == [{"tenant_id": store_a, "thread_id": thread_id}]
            assert review["execution"]["unverified_proposal_evidence_refs"] == []
            assert review["causality"] == "not_established"

            # Legacy/raw proposal containing mixed valid + unverified/conflicting-alias refs
            # must NOT leak thread_other channels into source_channels and must quarantine whole unverified refs.
            legacy_prop_id = _uid()
            conflicting_thread_ref = {"tenant_id": store_a, "thread_id": thread_id, "thread": {"id": nonexistent_tid}}
            conflicting_session_ref = {"tenant_id": store_a, "session_id": line_room_a["session_id"], "session": {"id": _uid()}}
            conflicting_insight_ref = {"tenant_id": store_a, "kind": "operating_insight", "insight_id": insight["id"], "id": _uid()}
            nested_pos_session_ref = {
                "tenant_id": store_a,
                "case_id": case_id,
                "session": {
                    "id": line_room_a["session_id"],
                    "case_id": case_id,
                    "thread_id": thread_id,
                },
            }
            nested_bad_case_ref = {
                "tenant_id": store_a,
                "case_id": case_id,
                "session": {
                    "id": line_room_a["session_id"],
                    "case_id": case_other,
                },
            }
            nested_bad_thread_ref = {
                "tenant_id": store_a,
                "case_id": case_id,
                "session": {
                    "id": line_room_a["session_id"],
                    "thread_id": thread_other,
                },
            }
            legacy_refs = [
                {"tenant_id": store_a, "thread_id": thread_id},
                nested_pos_session_ref,
                {"tenant_id": store_a, "thread_id": thread_other},
                {"tenant_id": store_a, "thread_id": nonexistent_tid},
                conflicting_thread_ref,
                conflicting_session_ref,
                conflicting_insight_ref,
                nested_bad_case_ref,
                nested_bad_thread_ref,
            ]
            conn.execute(
                """INSERT INTO change_proposal
                       (tenant_id, id, case_id, work_id, insight_id, status,
                        evidence_refs, hypothesis_refs, content_diff, cost_impact,
                        shared_resource_impact, required_material)
                   VALUES (%s, %s, %s, %s, %s, 'DISCUSSING', %s::jsonb, '[]'::jsonb, '{}'::jsonb,
                           '{"estimated_minor_units":0}'::jsonb, '{"channels":["LINE"]}'::jsonb, '[]'::jsonb)""",
                (store_a, legacy_prop_id, case_id, seed_work, insight["id"], json.dumps(legacy_refs)),
            )
            legacy_review = svc.review_improvement_effect(
                conn, tenant_id=store_a, proposal_id=legacy_prop_id, revision=1, now=now_iso,
            )
            assert sorted(ch["channel"] for ch in legacy_review["execution"]["source_channels"]) == ["LINE", "VOICE"]
            assert legacy_review["execution"]["proposal_evidence_refs"] == [
                {"tenant_id": store_a, "thread_id": thread_id},
                nested_pos_session_ref,
            ]
            assert legacy_review["execution"]["unverified_proposal_evidence_refs"] == [
                {"tenant_id": store_a, "thread_id": thread_other},
                {"tenant_id": store_a, "thread_id": nonexistent_tid},
                conflicting_thread_ref,
                conflicting_session_ref,
                conflicting_insight_ref,
                nested_bad_case_ref,
                nested_bad_thread_ref,
            ]

            # Record cross-tenant negative check: Store B only sees its own seeded case_b, never Store A data
        scope_b = _scope_open(session, store_b)
        with session.command(scope_b) as ctx_b:
            assert insight_repository.read_proposal_execution_state(
                ctx_b.conn, tenant_id=store_b, proposal_id=over["proposal"]["id"],
            ) is None
            store_b_cases = insight_repository.read_improvement_case_rows(
                ctx_b.conn, tenant_id=store_b, as_of=exp_iso,
            )
            assert [row["id"] for row in store_b_cases] == [case_b]
            assert store_b_cases[0]["thread_ids"] == [thread_b]
            assert case_id not in {row["id"] for row in store_b_cases}
            assert case_other not in {row["id"] for row in store_b_cases}
            assert all(thread_id not in row["thread_ids"] for row in store_b_cases)
            with pytest.raises(RepositoryError):
                billing_results.record_thread_usage_cost(
                    ctx_b.conn, thread_id=thread_id, source_kind="CONVERSATION_EVENT",
                    source_ref_id=_uid(), usage_id=_uid(), cost_kind="MODEL",
                    quantity=10, unit="tokens", observed_at=now,
                )
    finally:
        c.close()


def test_thread_split_cases_shared_channels_and_session_mismatch_pg(thread_cost_stores):
    """[metric_provenance]: split-case sessions stay isolated, shared rooms stay shared, mismatches write zero rows."""
    info = thread_cost_stores
    store_a, actor = info["store_a"], info["actor"]
    now = datetime.now(timezone.utc)
    t0 = now - timedelta(hours=1)
    t1 = now - timedelta(minutes=30)
    as_of = (now + timedelta(days=1)).isoformat()

    c, session = _open_session(info)
    try:
        scope_a = _scope_open(session, store_a)
        with session.command(scope_a) as ctx:
            conn = ctx.conn
            case_a, case_b = _uid(), _uid()
            for cid, topic in ((case_a, "a"), (case_b, "b")):
                case_repository.create_case(
                    conn, tenant_id=store_a, case_id=cid, case_type="INQUIRY",
                    demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": actor},
                    next_step={"topic": topic},
                )
                conn.execute(
                    "UPDATE case_record SET created_at = %s WHERE tenant_id = %s AND id = %s",
                    (t0.isoformat(), store_a, cid),
                )

            thread_id = _uid()
            line_a = _register_room(conn, store_a, thread_id, "LINE", [case_a])
            voice_a = _register_room(conn, store_a, thread_id, "VOICE", [case_a])
            web_b = _register_room(conn, store_a, thread_id, "WEB", [case_b])
            shared_email = _register_room(conn, store_a, thread_id, "EMAIL", [case_a, case_b])

            case_rows = insight_repository.read_improvement_case_rows(conn, tenant_id=store_a, as_of=as_of)
            by_case = {row["id"]: row for row in case_rows}
            assert by_case[case_a]["channels"] == ["EMAIL", "LINE", "VOICE"]
            assert by_case[case_b]["channels"] == ["EMAIL", "WEB"]
            cust_bd = summarize_customer_breakdown(case_rows)
            assert cust_bd["channel_counts"] == {"EMAIL": 2, "LINE": 1, "VOICE": 1, "WEB": 1}

            async_b = _uid()
            conn.execute(
                """INSERT INTO asynchronous_media_intake
                       (tenant_id, id, case_id, source_event_id, producer_ref, payload_hash,
                        media_kind, asset_ref, status, created_at)
                   VALUES (%s, %s, %s, 'am-split-b', 'web', repeat('d', 64), 'AUDIO_MESSAGE', 'obj://b', 'READY', %s)""",
                (store_a, async_b, case_b, t0.isoformat()),
            )
            lease_ev = _uid()
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=store_a, event_id=lease_ev,
                aggregate_type="Thread", aggregate_id=thread_id,
                event_type="Thread.LeaseEvent", schema_version="1.0",
                payload={"state": "HUMAN_ACTIVE", "owner_epoch": 1},
                occurred_at=t0.isoformat(), correlation_id=thread_id,
            )
            takeover_b = _uid()
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=store_a, event_id=takeover_b,
                aggregate_type="Case", aggregate_id=case_b,
                event_type="Conversation.TAKEOVER", schema_version="1.0",
                payload={}, occurred_at=t0.isoformat(), correlation_id=thread_id,
            )

            count_before = conn.execute(
                "SELECT count(*) FROM operational_cost_record WHERE tenant_id = %s",
                (store_a,),
            ).fetchone()[0]

            for bad_sess in (voice_a["session_id"], line_a["session_id"]):
                with pytest.raises(RepositoryError):
                    with conn.transaction():
                        billing_results.record_thread_usage_cost(
                            conn, thread_id=thread_id, source_kind="ASYNC_MEDIA",
                            source_ref_id=async_b, case_id=case_b, session_id=bad_sess,
                            usage_id=_uid(), cost_kind="VOICE", quantity=1, unit="audio_file", observed_at=t1,
                        )
                with pytest.raises(RepositoryError):
                    with conn.transaction():
                        billing_results.record_thread_usage_cost(
                            conn, thread_id=thread_id, source_kind="HUMAN_HANDOFF",
                            source_ref_id=lease_ev, case_id=case_b, session_id=bad_sess,
                            usage_id=_uid(), cost_kind="HUMAN", quantity=1, unit="minutes", observed_at=t1,
                        )
                with pytest.raises(RepositoryError):
                    with conn.transaction():
                        billing_results.record_thread_usage_cost(
                            conn, thread_id=thread_id, source_kind="HUMAN_HANDOFF",
                            source_ref_id=takeover_b, case_id=case_b, session_id=bad_sess,
                            usage_id=_uid(), cost_kind="HUMAN", quantity=1, unit="minutes", observed_at=t1,
                        )

            count_after_rejects = conn.execute(
                "SELECT count(*) FROM operational_cost_record WHERE tenant_id = %s",
                (store_a,),
            ).fetchone()[0]
            assert count_after_rejects == count_before

            # Legitimate own-room and shared-room writes succeed
            r_web = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="ASYNC_MEDIA",
                source_ref_id=async_b, case_id=case_b, session_id=web_b["session_id"],
                usage_id=_uid(), cost_kind="VOICE", quantity=1, unit="audio_file", observed_at=t1,
            )
            r_shared = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="ASYNC_MEDIA",
                source_ref_id=async_b, case_id=case_b, session_id=shared_email["session_id"],
                usage_id=_uid(), cost_kind="VOICE", quantity=1, unit="audio_file", observed_at=t1,
            )
            assert r_web["evidence"]["channel"] == "WEB"
            assert r_shared["evidence"]["channel"] == "EMAIL"

            # read_proposal_execution_state for case_a must NOT expose case_b's WEB channel
            work_a = _uid()
            work_repository.create_work(
                conn, tenant_id=store_a, work_id=work_a, case_id=case_a,
                work_type="IMPROVEMENT", objective="split channel check",
                completion_contract_version="v1", completion_conditions=[],
                principal={"actor_kind": "AI_AGENT", "actor_id": actor}, status="RUNNING",
            )
            prop_a = InsightService().propose_change(
                conn, tenant_id=store_a, case_id=case_a, work_id=work_a, insight_id=None,
                evidence_refs=[{"tenant_id": store_a, "thread_id": thread_id}],
                hypothesis_refs=[], content_diff={"note": "case_a only"},
                cost_impact={"estimated_minor_units": 0}, shared_resource_impact={"channels": ["LINE"]},
                required_material=[],
            )
            state_a = insight_repository.read_proposal_execution_state(
                conn, tenant_id=store_a, proposal_id=prop_a["id"],
            )
            assert sorted(ch["channel"] for ch in state_a["source_channels"]) == ["EMAIL", "LINE", "VOICE"]
    finally:
        c.close()


def test_cost_provenance_separates_failed_non_order_and_unconverted_pg(thread_cost_stores):
    """[metric_provenance]: FAILED with order, SUCCEEDED without order, and UNCONVERTED stay separated."""
    info = thread_cost_stores
    store_a, actor = info["store_a"], info["actor"]
    now = datetime.now(timezone.utc)
    t0 = now - timedelta(hours=2)
    t1 = now - timedelta(hours=1)
    as_of = (now + timedelta(days=1)).isoformat()
    ai_actor = _uid()

    c, session = _open_session(info)
    try:
        scope_a = _scope_open(session, store_a)
        with session.command(scope_a) as ctx:
            conn = ctx.conn
            case_conv, case_unconv = _uid(), _uid()
            for cid, ctype in ((case_conv, "BOOKING"), (case_unconv, "INQUIRY")):
                case_repository.create_case(
                    conn, tenant_id=store_a, case_id=cid, case_type=ctype,
                    demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": actor},
                    next_step={"topic": "provenance"},
                )
                conn.execute(
                    "UPDATE case_record SET created_at = %s WHERE tenant_id = %s AND id = %s",
                    (t0.isoformat(), store_a, cid),
                )

            thread_id = _uid()
            line_conv = _register_room(conn, store_a, thread_id, "LINE", [case_conv])
            line_unconv = _register_room(conn, store_a, thread_id, "LINE", [case_unconv])
            source_id = conn.execute(
                "SELECT source_id::text FROM source_account WHERE tenant_id=%s AND id=%s",
                (store_a, line_conv["account_id"]),
            ).fetchone()[0]
            src_dict = _seed_source_version(conn, store_a, line_conv["account_id"], source_id, t0.isoformat())

            lease1 = {
                "schema_version": "1.1", "tenant_id": store_a, "thread": _ref(store_a, thread_id),
                "owner": _ref(store_a, ai_actor), "owner_epoch": 1, "state": "AI_ACTIVE",
                "expires_at": END_FAR, "handoff_attempt": None, "accepted_evidence": None, "connected_evidence": None,
            }
            thread_scope.append_lease(conn, lease1, expected_epoch=0)

            ev_conv = {
                "schema_version": "1.1", "tenant_id": store_a, "session": _ref(store_a, line_conv["session_id"]),
                "case": _ref(store_a, case_conv), "occurred_at": t0.isoformat(), "received_at": t0.isoformat(),
                "causation_id": None, "correlation_id": _uid(), "visibility": "traveler_visible",
                "producer": "pg-prov", "content_hash": "a" * 64, "content_ref": _ref(store_a, _uid()),
                "retention": "RETAINED", "event_id": _uid(), "sequence": 1, "aggregate_version": 1,
                "channel_sequence": 1, "source_event_id": "ev-prov-1", "event_type": "AI_RESPONSE",
                "owner_epoch": 1, "actor": {"actor_kind": "AI_AGENT", "actor_id": ai_actor},
                "evidence_links": [{
                    "schema_version": "1.1", "tenant_id": store_a, "source": src_dict,
                    "payload_hash": "c" * 64, "visibility": "traveler_visible", "evidence_ref": _ref(store_a, _uid()),
                }],
            }
            assert conversation_repository.append_event(
                conn, thread_id=thread_id, account_id=line_conv["account_id"], expected_revision=0, event=ev_conv,
            ) == "CREATED"

            ev_unconv = {
                **ev_conv,
                "session": _ref(store_a, line_unconv["session_id"]),
                "case": _ref(store_a, case_unconv),
                "correlation_id": _uid(),
                "event_id": _uid(),
                "sequence": 2,
                "aggregate_version": 2,
                "channel_sequence": 1,
                "source_event_id": "ev-prov-2",
                "content_hash": "b" * 64,
                "content_ref": _ref(store_a, _uid()),
                "evidence_links": [{
                    "schema_version": "1.1", "tenant_id": store_a, "source": src_dict,
                    "payload_hash": "d" * 64, "visibility": "traveler_visible", "evidence_ref": _ref(store_a, _uid()),
                }],
            }
            assert conversation_repository.append_event(
                conn, thread_id=thread_id, account_id=line_unconv["account_id"], expected_revision=1, event=ev_unconv,
            ) == "CREATED"

            order_id, _ = _create_order_and_payment(
                conn, store_a, case_conv, amount=1000, currency="TWD", scale="twd-v1", created_at=t0.isoformat(),
            )
            _create_completed_work(
                conn, store_a, case_conv, actor, created_at=t0.isoformat(), verified_at=t1.isoformat(),
            )
            work_fail = _uid()
            work_repository.create_work(
                conn, tenant_id=store_a, work_id=work_fail, case_id=case_conv,
                work_type="NOTIFICATION", objective="Post-sale notification",
                completion_contract_version="v1", completion_conditions=[],
                principal={"actor_kind": "AI_AGENT", "actor_id": actor}, status="RUNNING",
            )
            conn.execute(
                """UPDATE work
                   SET status = 'FAILED',
                       failure = '{"reason":"post_sale_notify_failed","irreversible_effects_resolved":true}'::jsonb
                   WHERE tenant_id = %s AND id = %s""",
                (store_a, work_fail),
            )

            att_fail, att_succ, att_unconv = _uid(), _uid(), _uid()
            for aid, reply_ev, status in (
                (att_fail, ev_conv["event_id"], "FAILED"),
                (att_succ, ev_conv["event_id"], "DELIVERED"),
                (att_unconv, ev_unconv["event_id"], "DELIVERED"),
            ):
                outbox_inbox_repository.append_next_outbox_event(
                    conn, tenant_id=store_a, event_id=aid,
                    aggregate_type="CustomerReplyDelivery", aggregate_id=reply_ev,
                    event_type="Conversation.DeliveryAttemptRecorded", schema_version="1.0",
                    payload={"attempt_id": aid, "status": status},
                    occurred_at=t0.isoformat(), causation_id=reply_ev, correlation_id=thread_id,
                )

            c_failed = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=att_fail,
                reply_event_id=ev_conv["event_id"], usage_id=_uid(), cost_kind="MESSAGE",
                quantity=1, unit="message", observed_at=t1,
                work_id=work_fail, order_id=order_id,
            )
            c_succeeded_no_order = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=att_succ,
                reply_event_id=ev_conv["event_id"], usage_id=_uid(), cost_kind="MESSAGE",
                quantity=1, unit="message", observed_at=t1,
                case_id=case_conv, order_id=None, outcome="SUCCEEDED",
            )
            c_unconv = billing_results.record_thread_usage_cost(
                conn, thread_id=thread_id, source_kind="REPLY_DELIVERY", source_ref_id=att_unconv,
                reply_event_id=ev_unconv["event_id"], usage_id=_uid(), cost_kind="MESSAGE",
                quantity=1, unit="message", observed_at=t1,
                case_id=case_unconv, order_id=None,
            )

            order_data = insight_repository.read_improvement_order_rows(conn, tenant_id=store_a, as_of=as_of)
            prov = summarize_cost_provenance(order_data)
            assert prov["unconverted_cost_ids"] == [c_unconv["id"]]
            assert prov["failed_cost_ids"] == [c_failed["id"]]
            assert prov["cancelled_cost_ids"] == []
            assert sorted(prov["unlinked_order_cost_ids"]) == sorted([c_succeeded_no_order["id"], c_unconv["id"]])
            assert sorted(prov["missing_cost_ids"]) == sorted([c_failed["id"], c_succeeded_no_order["id"], c_unconv["id"]])
            assert prov["cost_ids_by_outcome"] == {
                "FAILED": [c_failed["id"]],
                "SUCCEEDED": [c_succeeded_no_order["id"]],
                "UNCONVERTED": [c_unconv["id"]],
            }
            assert prov["costs_by_kind"]["MESSAGE"]["by_outcome"] == {
                "FAILED": 1,
                "SUCCEEDED": 1,
                "UNCONVERTED": 1,
            }
            assert prov["missing_cost_is_not_zero"] is True
    finally:
        c.close()


def test_same_channel_session_binding_replay_and_correction_pg(thread_cost_stores):
    """[cost_replay] [metric_provenance]: same-channel session switch conflicts; UUID aliases replay/finalize."""
    info = thread_cost_stores
    store_a, actor = info["store_a"], info["actor"]
    now = datetime.now(timezone.utc)
    t0 = now - timedelta(hours=2)
    t1 = now - timedelta(hours=1)
    t2 = now - timedelta(minutes=30)
    as_of_dt = now + timedelta(days=1)

    c, session = _open_session(info)
    try:
        scope_a = _scope_open(session, store_a)
        with session.command(scope_a) as ctx:
            conn = ctx.conn
            case_a = _uid()
            case_repository.create_case(
                conn, tenant_id=store_a, case_id=case_a, case_type="INQUIRY",
                demand_revision=1, current_owner={"actor_kind": "AI_AGENT", "actor_id": actor},
                next_step={"topic": "same-channel-session"},
            )
            conn.execute(
                "UPDATE case_record SET created_at = %s WHERE tenant_id = %s AND id = %s",
                (t0.isoformat(), store_a, case_a),
            )
            thread_id = _uid()
            line_1 = _register_room(conn, store_a, thread_id, "LINE", [case_a])
            s1 = line_1["session_id"]
            s2 = _uid()
            conversation_repository.register_session(
                conn, thread_id=thread_id, conversation_id=line_1["conversation_id"],
                session_id=s2, account_id=line_1["account_id"], channel="LINE",
                external_ref=line_1["conversation_id"], provider_ref=s2,
                case_ids=[case_a], session_case=None,
            )

            async_id = _uid()
            conn.execute(
                """INSERT INTO asynchronous_media_intake
                       (tenant_id, id, case_id, source_event_id, producer_ref, payload_hash,
                        media_kind, asset_ref, status, created_at)
                   VALUES (%s, %s, %s, 'am-same-ch', 'line', repeat('e', 64), 'AUDIO_MESSAGE', 'obj://same', 'READY', %s)""",
                (store_a, async_id, case_a, t0.isoformat()),
            )
            lease_ev = _uid()
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=store_a, event_id=lease_ev,
                aggregate_type="Thread", aggregate_id=thread_id,
                event_type="Thread.LeaseEvent", schema_version="1.0",
                payload={"state": "HUMAN_ACTIVE", "owner_epoch": 1},
                occurred_at=t0.isoformat(), correlation_id=thread_id,
            )
            takeover_ev = _uid()
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=store_a, event_id=takeover_ev,
                aggregate_type="Case", aggregate_id=case_a,
                event_type="Conversation.TAKEOVER", schema_version="1.0",
                payload={}, occurred_at=t0.isoformat(), correlation_id=thread_id,
            )

            def _count() -> int:
                return conn.execute(
                    "SELECT count(*) FROM operational_cost_record WHERE tenant_id = %s",
                    (store_a,),
                ).fetchone()[0]

            cases = [
                ("ASYNC_MEDIA", async_id, "MODEL", 1, "token", None, "pg-sess-media"),
                ("HUMAN_HANDOFF", lease_ev, "HUMAN", 5, "minutes", case_a, "pg-sess-lease"),
                ("HUMAN_HANDOFF", takeover_ev, "HUMAN", 5, "minutes", case_a, "pg-sess-takeover"),
            ]
            for source_kind, ref_id, cost_kind, qty, unit, case_id, prov_ref in cases:
                before = _count()
                common = dict(
                    thread_id=thread_id, source_kind=source_kind, source_ref_id=ref_id,
                    usage_id=_uid(), cost_kind=cost_kind, quantity=qty, unit=unit,
                    case_id=case_id,
                )
                inc = billing_results.record_thread_usage_cost(
                    conn, **common, session_id=s1, observed_at=t1,
                )
                assert inc["evidence"]["channel"] == "LINE"
                assert inc["evidence"]["session_id"] == s1
                assert _count() == before + 1

                for alias in (s1.upper(), UUID(s1).hex):
                    replayed = billing_results.record_thread_usage_cost(
                        conn, **common, session_id=alias, observed_at=t1,
                    )
                    assert replayed == inc
                    assert _count() == before + 1

                for bad_sess in (s2, None):
                    with pytest.raises(IdempotencyConflict):
                        with conn.transaction():
                            billing_results.record_thread_usage_cost(
                                conn, **common, session_id=bad_sess, observed_at=t1,
                            )
                    with pytest.raises(IdempotencyConflict):
                        with conn.transaction():
                            billing_results.record_thread_usage_cost(
                                conn, **common, session_id=bad_sess, observed_at=t2,
                                amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                                provider_usage_ref=prov_ref,
                            )
                    assert _count() == before + 1

                fin = billing_results.record_thread_usage_cost(
                    conn, **common, session_id=s1.upper(), observed_at=t2,
                    amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                    provider_usage_ref=prov_ref,
                )
                assert fin["supersedes_cost_id"] == inc["id"]
                assert fin["evidence"]["session_id"] == s1
                assert fin["request_hash"] == inc["request_hash"]
                assert _count() == before + 2

                fin_replay = billing_results.record_thread_usage_cost(
                    conn, **common, session_id=UUID(s1).hex, observed_at=t2,
                    amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                    provider_usage_ref=prov_ref,
                )
                assert fin_replay == fin
                with pytest.raises(IdempotencyConflict):
                    with conn.transaction():
                        billing_results.record_thread_usage_cost(
                            conn, **common, session_id=s2, observed_at=t2,
                            amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                            provider_usage_ref=prov_ref,
                        )
                assert _count() == before + 2

                none_common = {**common, "usage_id": _uid()}
                none_inc = billing_results.record_thread_usage_cost(
                    conn, **none_common, session_id=None, observed_at=t1,
                )
                assert "session_id" not in none_inc["evidence"]
                with pytest.raises(IdempotencyConflict):
                    with conn.transaction():
                        billing_results.record_thread_usage_cost(
                            conn, **none_common, session_id=s1, observed_at=t2,
                            amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                            provider_usage_ref=f"{prov_ref}-none",
                        )
                assert _count() == before + 3
                none_fin = billing_results.record_thread_usage_cost(
                    conn, **none_common, session_id=None, observed_at=t2,
                    amount_minor_units=30, currency="TWD", currency_scale_ref="twd-v1",
                    provider_usage_ref=f"{prov_ref}-none",
                )
                assert none_fin["supersedes_cost_id"] == none_inc["id"]
                assert "session_id" not in none_fin["evidence"]
                assert _count() == before + 4

        details = read_details(session, scope_a, before=as_of_dt)
        assert details["missing_count"] == 0
        assert len(details["costs"]) == 12
        twd_group = next(g for g in details["groups"] if g["currency"] == "TWD" and g["currency_scale_ref"] == "twd-v1")
        assert twd_group["metrics"]["AI_COST"]["amount_minor_units"] == "60"
        assert twd_group["metrics"]["HUMAN"]["amount_minor_units"] == "120"
    finally:
        c.close()
