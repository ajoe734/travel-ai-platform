"""Barge-in keeps an admitted gateway operation and its original receipt."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from json import dumps
from uuid import uuid4

import psycopg
import pytest

from connectors.idempotency import request_hash
from connectors.voice_gateway import (
    CatalogRegistration,
    MediaEventEnvelope,
    ToolDefinition,
    ToolExecutionResult,
    ToolOutcome,
    ToolSideEffect,
    TransportKind,
    VerificationTier,
    VoiceGatewayBoundary,
)
from connectors.voice_gateway import SessionAuthorityError, TenantIsolationError
from db.repository import db, execution_repository, full_v1, work_repository
from db.seeds import full_v1 as seed
from services.voice.errors import VoiceStateConflict
from services.voice.gateway_receipt import TrustedGatewayReceiptBinding
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding


def uid():
    return str(uuid4())


def admitted_gateway(*, tenant_id, thread_id, case_id, business_key, outcome,
                     allowed_tenant_ids=()):
    """Dispatch once through the formal boundary, retaining its read alias."""
    calls = []
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)

    def executor(request):
        calls.append(request)
        return ToolExecutionResult(
            tool_name=request.tool_name,
            outcome=outcome,
            correlation_ref=request.trusted_context.provider_call_id,
            operation_ref=f"operation-{outcome.value}",
            business_operation_key=request.trusted_context.business_operation_key,
            reconciliation_token=f"reconcile:{outcome.value}",
            data={},
            error_code=None,
            error_message="awaiting reconciliation" if outcome is ToolOutcome.PENDING else None,
            retryable=outcome is ToolOutcome.UNKNOWN,
            evidence_refs=(f"dispatch:{request.trusted_context.execution_ref}",),
            source_connection_generation=request.trusted_context.connection_generation,
        )

    gateway = VoiceGatewayBoundary()
    gateway.register_catalog(CatalogRegistration(
        catalog_id="catalog",
        domain_namespace="barge-in-receipt",
        allowed_tenant_ids=(tenant_id, *allowed_tenant_ids),
        callback_endpoint_ref="cb://barge-in-receipt",
        recording_policy_namespace="barge-in-receipt",
        transfer_queue_namespace="barge-in-receipt",
        tools=(ToolDefinition(
            name="booking.create",
            description="synthetic barge-in receipt test",
            side_effect=ToolSideEffect.READ,
            required_params=("query",),
        ),),
        executor=executor,
    ))
    grant = gateway.admit_session(
        tenant_id=tenant_id,
        catalog_id="catalog",
        voice_session_id="gateway-session",
        conversation_thread_id=thread_id,
        case_id=case_id,
        transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
        admission_epoch=1,
        owner_epoch=1,
        now=now,
    )
    gateway.connect_media(
        grant_token=grant.grant_token,
        tenant_id=tenant_id,
        catalog_id="catalog",
        voice_session_id="gateway-session",
        media_start_payload={
            "connection_id": "barge-in-receipt",
            "channel": "PJSIP/barge-in-receipt",
            "format": "ulaw",
            "optimal_frame_size": 160,
            "ptime_ms": 20,
        },
        now=now + timedelta(seconds=1),
    )
    payload = {
        "tool_name": "booking.create",
        "arguments": {"query": "barge-in receipt"},
        "business_operation_key": business_key,
    }
    dispatched = gateway.ingest_media_event(MediaEventEnvelope(
        event_version="1.0",
        event_id=f"barge-in-{outcome.value}",
        source_event_id=f"barge-in-source-{outcome.value}",
        sequence=1,
        tenant_id=tenant_id,
        catalog_id="catalog",
        voice_session_id="gateway-session",
        transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
        verification_tier=VerificationTier.CONTRACT_UNIT,
        connection_generation=1,
        owner_epoch=1,
        playback_generation=1,
        playback_sequence=0,
        response_id="barge-in-response",
        item_id="barge-in-item",
        call_id="barge-in-call",
        kind="tool_proposal",
        occurred_at="2026-12-21T00:00:02Z",
        payload_hash=request_hash(payload),
        payload=payload,
    ))
    assert dispatched["status"] == "ok"
    return gateway, calls, dispatched


def playback_state(conn, *, tenant_id, playback_id):
    return conn.execute(
        "SELECT status FROM voice_playback WHERE tenant_id=%s AND id=%s",
        (tenant_id, playback_id),
    ).fetchone()[0]


def receipt_event_snapshot(conn, *, tenant_id, thread_id):
    """Read the immutable receipt envelope rather than merely counting it."""
    return conn.execute(
        "SELECT id::text,session_id::text,case_id::text,task_id::text,"
        "envelope->>'business_key',envelope->>'content_hash' "
        "FROM conversation_event WHERE tenant_id=%s AND thread_id=%s "
        "AND event_type='TOOL_RECEIPT' ORDER BY sequence",
        (tenant_id, thread_id),
    ).fetchall()


@pytest.mark.parametrize(
    ("outcome", "expected_receipt_outcome"),
    ((ToolOutcome.PENDING, "pending"), (ToolOutcome.UNKNOWN, "unknown")),
)
def test_barge_in_keeps_admitted_operation_and_original_receipt(
        conn, admin_database_url, app_database_url, outcome, expected_receipt_outcome):
    """Correction stops obsolete playback, never re-dispatches its accepted operation."""
    namespace, other_namespace, actor = uuid4(), uuid4(), uid()
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, "eng02_test_app_user")
        seed.baseline(admin, other_namespace)
    ids = seed.ids(namespace, "north")
    other_ids = seed.ids(other_namespace, "north")

    with full_v1.store_transaction(conn, tenant_id=ids["store"], actor_id=actor):
        account, thread, conversation = uid(), uid(), uid()
        conn.execute(
            "INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')",
            (ids["store"], account, uid()),
        )
        trusted = TrustedVoiceBinding(
            tenant_id=ids["store"],
            case_id=ids["case"],
            thread_id=thread,
            conversation_id=conversation,
            account_id=account,
            external_ref="gateway:barge-in-receipt",
            provider_ref="gateway-session",
        )
        voice = VoiceService()
        session = voice.create_thread_bound_session(
            conn,
            binding=trusted,
            transport="WEBRTC",
            provider_session_ref=trusted.provider_ref,
            recording_policy={},
            recording_notice_given=False,
        )
        scope = {"tenant_id": ids["store"], "session_id": session["id"]}
        assert voice.start_session(conn, **scope)["status"] == "ACTIVE"
        conn.execute(
            "INSERT INTO reply_lease VALUES (%s,%s,1,%s,'AI_ACTIVE',"
            "clock_timestamp()+interval '1 hour',NULL,NULL,NULL)",
            (ids["store"], thread, actor),
        )
        work_id, task_id = uid(), uid()
        work_repository.create_work(
            conn,
            tenant_id=ids["store"],
            work_id=work_id,
            case_id=ids["case"],
            work_type="BOOKING",
            objective="barge-in receipt test",
            completion_contract_version="1",
            completion_conditions=[],
            principal={"actor_kind": "AI_AGENT", "actor_id": actor},
        )
        task = execution_repository.create_execution_task(
            conn,
            tenant_id=ids["store"],
            task_id=task_id,
            work_id=work_id,
            kind="ACTION",
            operation="booking.create",
            business_key=f"booking:create:barge-in:{outcome.value}",
            request_hash="b" * 64,
            request_snapshot={"voice_gateway_receipt_binding": {
                "gateway_voice_session_id": "gateway-session",
                "principal_grant_ref": "pgrant:gateway-session:e1",
                "owner_epoch": 1,
            }},
            postcondition_version="1",
            postcondition={},
        )
        old_playback_id = voice.create_playback(conn, **scope, demand_revision=1)
        old_playback = {"tenant_id": ids["store"], "playback_id": old_playback_id}
        voice.set_playback_status(conn, **old_playback, status="PLAYING")
        # QUEUED playback can also be interrupted.  Establish that this is the
        # stricter live-output case before the customer correction arrives.
        assert playback_state(conn, **old_playback) == "PLAYING"
        gateway, executor_calls, dispatched = admitted_gateway(
            tenant_id=ids["store"],
            thread_id=thread,
            case_id=ids["case"],
            business_key=task["business_key"],
            outcome=outcome,
            allowed_tenant_ids=(other_ids["store"],),
        )
        execution_ref = dispatched["result"]["evidence_refs"][0].removeprefix("dispatch:")
        binding = TrustedGatewayReceiptBinding(
            tenant_id=ids["store"],
            catalog_id="catalog",
            thread_id=thread,
            conversation_id=conversation,
            account_id=account,
            case_id=ids["case"],
            voice_session_id=session["id"],
            gateway_voice_session_id="gateway-session",
            principal_grant_ref="pgrant:gateway-session:e1",
            owner_epoch=1,
        )
        first = voice.project_gateway_receipt(
            conn,
            gateway=gateway,
            binding=binding,
            operation_ref=f"operation-{outcome.value}",
            task_id=task_id,
        )
        assert (first["outcome"], first["receipt_outcome"], len(executor_calls)) == (
            "CREATED", expected_receipt_outcome, 1,
        )
        original_receipt = gateway.get_operation_receipt(
            tenant_id=ids["store"],
            catalog_id="catalog",
            operation_ref=execution_ref,
            voice_session_id="gateway-session",
            conversation_thread_id=thread,
            case_id=ids["case"],
            principal_grant_ref="pgrant:gateway-session:e1",
        ).to_dict()
        original_digest = sha256(dumps(
            original_receipt, sort_keys=True, separators=(",", ":"), default=str,
        ).encode()).hexdigest()
        original_event = [(
            first["event_id"], session["id"], ids["case"], task_id,
            task["business_key"], original_digest,
        )]
        assert receipt_event_snapshot(
            conn, tenant_id=ids["store"], thread_id=thread,
        ) == original_event

        assert voice.interrupt_for_correction(
            conn,
            **scope,
            expected_resume_count=0,
            expected_demand_revision=1,
        ) == 2
        assert playback_state(conn, **old_playback) == "INTERRUPTED"
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **old_playback, status="PLAYING")
        assert conn.execute(
            "SELECT demand_revision FROM case_record WHERE tenant_id=%s AND id=%s",
            (ids["store"], ids["case"]),
        ).fetchone() == (2,)
        assert conn.execute(
            "SELECT business_key FROM execution_task WHERE tenant_id=%s AND id=%s",
            (ids["store"], task_id),
        ).fetchone() == (task["business_key"],)
        assert receipt_event_snapshot(
            conn, tenant_id=ids["store"], thread_id=thread,
        ) == original_event

        # These use the formal Gateway directly, so _validate_binding cannot
        # reject locally before the boundary proves its own receipt authority.
        with pytest.raises(TenantIsolationError, match="operation belongs to another tenant"):
            gateway.get_operation_receipt(
                tenant_id=other_ids["store"],
                catalog_id="catalog",
                operation_ref=execution_ref,
            )
        other_grant = gateway.admit_session(
            tenant_id=ids["store"],
            catalog_id="catalog",
            voice_session_id="gateway-session-other",
            conversation_thread_id=thread,
            case_id=ids["case"],
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            owner_epoch=1,
            now=datetime(2026, 12, 21, tzinfo=timezone.utc),
        )
        gateway.connect_media(
            grant_token=other_grant.grant_token,
            tenant_id=ids["store"],
            catalog_id="catalog",
            voice_session_id="gateway-session-other",
            media_start_payload={
                "connection_id": "barge-in-receipt-other",
                "channel": "PJSIP/barge-in-receipt-other",
                "format": "ulaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=datetime(2026, 12, 21, tzinfo=timezone.utc) + timedelta(seconds=1),
        )
        with pytest.raises(SessionAuthorityError, match="session authority"):
            gateway.get_operation_receipt(
                tenant_id=ids["store"],
                catalog_id="catalog",
                operation_ref=execution_ref,
                voice_session_id="gateway-session-other",
            )
        assert gateway.get_operation_receipt(
            tenant_id=ids["store"],
            catalog_id="catalog",
            operation_ref=execution_ref,
            voice_session_id="gateway-session",
            conversation_thread_id=thread,
            case_id=ids["case"],
            principal_grant_ref="pgrant:gateway-session:e1",
        ).to_dict() == original_receipt
        with pytest.raises((PermissionError, ValueError)):
            voice.project_gateway_receipt(
                conn,
                gateway=gateway,
                binding=replace(binding, tenant_id=other_ids["store"]),
                operation_ref=execution_ref,
                task_id=task_id,
            )
        with pytest.raises((PermissionError, ValueError)):
            voice.project_gateway_receipt(
                conn,
                gateway=gateway,
                binding=replace(binding, voice_session_id=uid()),
                operation_ref=execution_ref,
                task_id=task_id,
            )
        assert len(executor_calls) == 1
        assert gateway.disconnect_session(
            tenant_id=ids["store"], catalog_id="catalog", voice_session_id="gateway-session",
        ).connection_generation == 1
        assert gateway.reconnect_session(
            tenant_id=ids["store"], catalog_id="catalog", voice_session_id="gateway-session",
        ).connection_generation == 2

    with db.connect(app_database_url) as reconnect, full_v1.store_transaction(
            reconnect, tenant_id=ids["store"], actor_id=actor):
        replay = VoiceService().project_gateway_receipt(
            reconnect,
            gateway=gateway,
            binding=binding,
            operation_ref=execution_ref,
            task_id=task_id.upper(),
        )
        assert (replay["outcome"], replay["receipt_outcome"], replay["event_id"]) == (
            "DUPLICATE", expected_receipt_outcome, first["event_id"],
        )
        assert replay["business_key"] == task["business_key"]
        assert receipt_event_snapshot(
            reconnect, tenant_id=ids["store"], thread_id=thread,
        ) == original_event
        assert reconnect.execute(
            "SELECT count(*) FROM execution_task WHERE tenant_id=%s AND id=%s AND business_key=%s",
            (ids["store"], task_id, task["business_key"]),
        ).fetchone() == (1,)
        assert playback_state(reconnect, **old_playback) == "INTERRUPTED"
        assert reconnect.execute(
            "SELECT demand_revision FROM case_record WHERE tenant_id=%s AND id=%s",
            (ids["store"], ids["case"]),
        ).fetchone() == (2,)
        assert gateway.get_operation_receipt(
            tenant_id=ids["store"],
            catalog_id="catalog",
            operation_ref=f"operation-{outcome.value}",
            voice_session_id="gateway-session",
            conversation_thread_id=thread,
            case_id=ids["case"],
            principal_grant_ref="pgrant:gateway-session:e1",
        ).to_dict() == {
            "schema_version": "1.0",
            "tool_name": "booking.create",
            "outcome": expected_receipt_outcome,
            "correlation_ref": "barge-in-call",
            "operation_ref": f"operation-{outcome.value}",
            "business_operation_key": task["business_key"],
            "reconciliation_token": f"reconcile:{outcome.value}",
            "data": {},
            "error_code": None,
            "error_message": "awaiting reconciliation" if outcome is ToolOutcome.PENDING else None,
            "retryable": outcome is ToolOutcome.UNKNOWN,
            "evidence_refs": [f"dispatch:{execution_ref}"],
            "source_connection_generation": 1,
        }
        assert len(executor_calls) == 1
