"""PostgreSQL receipt projection through the production repositories."""
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from dataclasses import replace

import psycopg
import pytest

from connectors.idempotency import request_hash
from connectors.voice_gateway import (CatalogRegistration, MediaEventEnvelope, ToolDefinition,
                                      ToolExecutionResult, ToolOutcome, ToolSideEffect,
                                      TransportKind, VerificationTier, VoiceGatewayBoundary)
from db.repository import db, execution_repository, full_v1, work_repository
from db.seeds import full_v1 as seed
from services.voice.gateway_receipt import TrustedGatewayReceiptBinding, VOICE_GATEWAY_SYSTEM_ACTOR_ID
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding


def uid():
    return str(uuid4())


def admitted_gateway(*, tenant_id, thread_id, case_id, business_key):
    """Use the production boundary and a synthetic executor exactly once."""
    calls = []
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)

    def executor(request):
        calls.append(request)
        return ToolExecutionResult(
            tool_name=request.tool_name, outcome=ToolOutcome.UNKNOWN,
            correlation_ref=request.trusted_context.provider_call_id, operation_ref="operation-1",
            business_operation_key=request.trusted_context.business_operation_key,
            reconciliation_token="reconcile:operation-1", data={}, error_code=None,
            # The formal boundary publishes its generated execution reference
            # as a dispatch evidence alias.  A reconnect must use that alias
            # to read the already-created receipt, not synthesize an alias.
            error_message=None, retryable=True,
            evidence_refs=(f"dispatch:{request.trusted_context.execution_ref}",),
            source_connection_generation=request.trusted_context.connection_generation,
        )

    gateway = VoiceGatewayBoundary()
    gateway.register_catalog(CatalogRegistration(
        catalog_id="catalog", domain_namespace="receipt", allowed_tenant_ids=(tenant_id,),
        callback_endpoint_ref="cb://receipt", recording_policy_namespace="receipt",
        transfer_queue_namespace="receipt", tools=(ToolDefinition(
            name="booking.create", description="synthetic receipt test", side_effect=ToolSideEffect.READ,
            required_params=("query",)),), executor=executor,
    ))
    grant = gateway.admit_session(
        tenant_id=tenant_id, catalog_id="catalog", voice_session_id="gateway-session",
        conversation_thread_id=thread_id, case_id=case_id, transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
        admission_epoch=1, owner_epoch=1, now=now,
    )
    gateway.connect_media(
        grant_token=grant.grant_token, tenant_id=tenant_id, catalog_id="catalog",
        voice_session_id="gateway-session", media_start_payload={
            "connection_id": "receipt", "channel": "PJSIP/receipt", "format": "ulaw",
            "optimal_frame_size": 160, "ptime_ms": 20,
        }, now=now + timedelta(seconds=1),
    )
    payload = {"tool_name": "booking.create", "arguments": {"query": "receipt"},
               "business_operation_key": business_key}
    result = gateway.ingest_media_event(MediaEventEnvelope(
        event_version="1.0", event_id="receipt-proposal", source_event_id="receipt-source", sequence=1,
        tenant_id=tenant_id, catalog_id="catalog", voice_session_id="gateway-session",
        transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA, verification_tier=VerificationTier.CONTRACT_UNIT,
        connection_generation=1, owner_epoch=1, playback_generation=1, playback_sequence=0,
        response_id="receipt-response", item_id="receipt-item", call_id="receipt-call",
        kind="tool_proposal", occurred_at="2026-12-21T00:00:02Z",
        payload_hash=request_hash(payload), payload=payload,
    ))
    assert result["status"] == "ok"
    return gateway, calls, result


def test_disconnect_reconciliation_reads_original_receipt_once_in_timeline(conn, admin_database_url, app_database_url):
    """A second connection check reads the same receipt; it never dispatches."""
    namespace, actor = uuid4(), uid()
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, "eng02_test_app_user")
    ids = seed.ids(namespace, "north")
    with full_v1.store_transaction(conn, tenant_id=ids["store"], actor_id=actor):
        account, thread, conversation = uid(), uid(), uid()
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (ids["store"], account, uid()))
        trusted = TrustedVoiceBinding(
            tenant_id=ids["store"], case_id=ids["case"], thread_id=thread,
            conversation_id=conversation, account_id=account, external_ref="gateway:receipt",
            provider_ref="gateway-session",
        )
        session = VoiceService().create_thread_bound_session(
            conn, binding=trusted, transport="WEBRTC", provider_session_ref=trusted.provider_ref,
            recording_policy={}, recording_notice_given=False,
        )
        conn.execute("INSERT INTO reply_lease VALUES (%s,%s,1,%s,'AI_ACTIVE',clock_timestamp()+interval '1 hour',NULL,NULL,NULL)",
                     (ids["store"], thread, actor))
        work_id, task_id = uid(), uid()
        work_repository.create_work(
            conn, tenant_id=ids["store"], work_id=work_id, case_id=ids["case"], work_type="BOOKING",
            objective="receipt test", completion_contract_version="1", completion_conditions=[],
            principal={"actor_kind": "AI_AGENT", "actor_id": actor},
        )
        task = execution_repository.create_execution_task(
            conn, tenant_id=ids["store"], task_id=task_id, work_id=work_id, kind="ACTION",
            operation="booking.create", business_key="booking:create:receipt", request_hash="a" * 64,
            request_snapshot={"voice_gateway_receipt_binding": {
                "gateway_voice_session_id": "gateway-session",
                "principal_grant_ref": "pgrant:gateway-session:e1",
                "owner_epoch": 1,
            }}, postcondition_version="1", postcondition={},
        )
        gateway, executor_calls, dispatched = admitted_gateway(
            tenant_id=ids["store"], thread_id=thread, case_id=ids["case"],
            business_key=task["business_key"],
        )
        # The public receipt result exposes the boundary's internal execution
        # reference as evidence.  It is a real lookup alias, not a hand-made
        # replacement receipt.
        execution_ref = dispatched["result"]["evidence_refs"][0].removeprefix("dispatch:")
        binding = TrustedGatewayReceiptBinding(
            tenant_id=ids["store"], catalog_id="catalog", thread_id=thread,
            conversation_id=conversation, account_id=account, case_id=ids["case"],
            voice_session_id=session["id"], gateway_voice_session_id="gateway-session",
            principal_grant_ref="pgrant:gateway-session:e1", owner_epoch=1,
        )
        # A distinct local VOICE session in the same Thread/Case is not a
        # substitute for the original gateway session.  Its provider binding
        # is authoritative even though every other local relation is shared.
        local_b = VoiceService().create_thread_bound_session(
            conn,
            binding=replace(trusted, provider_ref="gateway-session-b"),
            transport="WEBRTC", provider_session_ref="gateway-session-b",
            recording_policy={}, recording_notice_given=False,
        )
        assert local_b["id"] != session["id"]
        local_b_with_gateway_a = replace(binding, voice_session_id=local_b["id"])
        receipt_binding = {
            "gateway_voice_session_id": "gateway-session",
            "principal_grant_ref": "pgrant:gateway-session:e1",
            "owner_epoch": 1,
        }
        wrong_tool = execution_repository.create_execution_task(
            conn, tenant_id=ids["store"], task_id=uid(), work_id=work_id, kind="SINGLE",
            operation="booking.cancel", business_key=task["business_key"], request_hash="b" * 64,
            request_snapshot={"voice_gateway_receipt_binding": receipt_binding},
            postcondition_version="1", postcondition={},
        )
        wrong_key = execution_repository.create_execution_task(
            conn, tenant_id=ids["store"], task_id=uid(), work_id=work_id, kind="SINGLE",
            operation="booking.create", business_key="booking:create:other", request_hash="c" * 64,
            request_snapshot={"voice_gateway_receipt_binding": receipt_binding},
            postcondition_version="1", postcondition={},
        )
        # None of the caller-visible binding fields are authority.  A rejected
        # reconnect must leave both the timeline and the already-dispatched
        # gateway operation untouched.
        rejected = (
            (local_b_with_gateway_a, task_id),
            (replace(binding, gateway_voice_session_id="gateway-other"), task_id),
            (replace(binding, principal_grant_ref="pgrant:other:e1"), task_id),
            (replace(binding, account_id=uid()), task_id),
            (replace(binding, case_id=uid()), task_id),
            (binding, uid()),
            (binding, wrong_tool["id"]),
            (binding, wrong_key["id"]),
        )
        for rejected_binding, rejected_task_id in rejected:
            with pytest.raises((PermissionError, ValueError)):
                VoiceService().project_gateway_receipt(
                    conn, gateway=gateway, binding=rejected_binding,
                    operation_ref="operation-1", task_id=rejected_task_id,
                )
        assert conn.execute("SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                            (ids["store"], thread)).fetchone() == (0,)
        assert len(executor_calls) == 1
        first = VoiceService().project_gateway_receipt(
            conn, gateway=gateway, binding=binding, operation_ref="operation-1", task_id=task_id,
        )
        assert first["outcome"] == "CREATED"
        assert conn.execute("SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                            (ids["store"], thread)).fetchone() == (1,)
        assert conn.execute(
            "SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s AND event_type='TOOL_RECEIPT'",
            (ids["store"], thread),
        ).fetchone() == (1,)
        actor_id, owner_revision = conn.execute(
            "SELECT envelope#>>'{actor,actor_id}',(envelope->>'owner_revision')::int "
            "FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (ids["store"], thread),
        ).fetchone()
        assert (actor_id, owner_revision) == (VOICE_GATEWAY_SYSTEM_ACTOR_ID, task["owner_revision"])
        event_task, event_key = conn.execute(
            "SELECT envelope->'task',envelope->>'business_key' "
            "FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (ids["store"], thread),
        ).fetchone()
        assert event_task == {"tenant_id": ids["store"], "id": task_id}
        assert event_key == task["business_key"]
        # The formal boundary preserves the source generation on the original
        # receipt after a disconnect/reconnect.  It must not dispatch again.
        assert gateway.disconnect_session(
            tenant_id=ids["store"], catalog_id="catalog", voice_session_id="gateway-session",
        ).connection_generation == 1
        assert gateway.reconnect_session(
            tenant_id=ids["store"], catalog_id="catalog", voice_session_id="gateway-session",
        ).connection_generation == 2
    # The reconnect path uses a fresh app_role connection.  Its only gateway
    # method is the read-side receipt query; no executor is available here.
    with db.connect(app_database_url) as reconnect, full_v1.store_transaction(
            reconnect, tenant_id=ids["store"], actor_id=actor):
        second = VoiceService().project_gateway_receipt(
            reconnect, gateway=gateway, binding=binding, operation_ref=execution_ref, task_id=task_id.upper(),
        )
        assert second["outcome"] == "DUPLICATE"
        assert first["receipt_outcome"] == second["receipt_outcome"] == "unknown"
        assert len(executor_calls) == 1
        # Read the committed receipt back on the reconnect connection rather
        # than carrying the first transaction's envelope forward.  Counting a
        # row or task alone would not prove that a DUPLICATE refers to the
        # original task/key/event rather than a different timeline event.
        replayed_event_id, replayed_task, replayed_key = reconnect.execute(
            "SELECT id::text,envelope->'task',envelope->>'business_key' "
            "FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (ids["store"], thread),
        ).fetchone()
        assert (replayed_event_id, replayed_task, replayed_key) == (
            first["event_id"], {"tenant_id": ids["store"], "id": task_id}, task["business_key"],
        )
        assert (second["event_id"], second["business_key"]) == (
            replayed_event_id, replayed_key,
        )
        assert reconnect.execute("SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                                 (ids["store"], thread)).fetchone() == (1,)
        assert reconnect.execute(
            "SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s AND event_type='TOOL_RECEIPT'",
            (ids["store"], thread),
        ).fetchone() == (1,)
        assert reconnect.execute("SELECT count(*) FROM execution_task WHERE tenant_id=%s AND id=%s",
                            (ids["store"], task_id)).fetchone() == (1,)
        assert gateway.get_operation_receipt(
            tenant_id=ids["store"], catalog_id="catalog", operation_ref="operation-1",
            voice_session_id="gateway-session", conversation_thread_id=thread,
            case_id=ids["case"], principal_grant_ref="pgrant:gateway-session:e1",
        ).to_dict()["source_connection_generation"] == 1
    # A real, newer active lease cannot authorize receipt projection for the
    # task's immutable epoch-1 snapshot.  This happens after the replay check
    # so the latter can exercise the original valid binding on a fresh DB
    # connection.
    with db.connect(app_database_url) as epoch_changed, full_v1.store_transaction(
            epoch_changed, tenant_id=ids["store"], actor_id=actor):
        epoch_changed.execute(
            "INSERT INTO reply_lease VALUES (%s,%s,2,%s,'AI_ACTIVE',clock_timestamp()+interval '1 hour',NULL,NULL,NULL)",
            (ids["store"], thread, actor),
        )
        with pytest.raises(PermissionError, match="operation authority"):
            VoiceService().project_gateway_receipt(
                epoch_changed, gateway=gateway, binding=replace(binding, owner_epoch=2),
                operation_ref="operation-1", task_id=task_id,
            )
        assert epoch_changed.execute(
            "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (ids["store"], thread),
        ).fetchone() == (1,)
        assert epoch_changed.execute(
            "SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s AND event_type='TOOL_RECEIPT'",
            (ids["store"], thread),
        ).fetchone() == (1,)
        assert len(executor_calls) == 1
