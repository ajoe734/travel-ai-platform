"""Native duplex media contract tests for [media_contract] acceptance.

Explicitly separates CONTRACT_UNIT, LOOPBACK_SIMULATION, and REAL_MEDIA_CARRIER.
No real SIP trunk, carrier, WebRTC peer, or live LLM provider is called.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import threading
import unittest
from uuid import UUID

from connectors.idempotency import request_hash
from connectors.voice_gateway import (
    MEDIA_EVENT_VERSION,
    CatalogRegistration,
    ControlOwner,
    HandoffIsolationError,
    MediaContractError,
    MediaEventEnvelope,
    OperationConflictError,
    ReplayGuard,
    SessionAuthorityError,
    SessionState,
    TenantIsolationError,
    ToolDefinition,
    ToolExecutionRequest,
    ToolExecutionResult,
    ToolOutcome,
    ToolSideEffect,
    TransferState,
    TransportKind,
    VerificationTier,
    VoiceGatewayBoundary,
    media_event_payload_hash,
    validate_boundary_payload,
    validate_media_event,
    validate_transport_start,
)

T0 = datetime(2026, 12, 21, 3, 0, 0, tzinfo=timezone.utc)
TENANT = str(UUID(int=303))
CAT = "catalog_media_contract"


def make_event(
    *,
    event_id: str,
    source_event_id: str | None = None,
    seq: int = 1,
    kind: str,
    payload: dict | None = None,
    event_version: str = MEDIA_EVENT_VERSION,
    tier: VerificationTier = VerificationTier.CONTRACT_UNIT,
    gen: int = 1,
    owner_epoch: int = 0,
    playback_gen: int = 1,
    playback_seq: int = 0,
    response_id: str | None = "resp-1",
    call_id: str | None = "call-1",
) -> MediaEventEnvelope:
    body = dict(payload or {})
    return MediaEventEnvelope(
        event_version=event_version,
        event_id=event_id,
        source_event_id=source_event_id or f"src-{event_id}",
        sequence=seq,
        tenant_id=TENANT,
        catalog_id=CAT,
        voice_session_id="sess-media-1",
        transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
        verification_tier=tier,
        connection_generation=gen,
        owner_epoch=owner_epoch,
        playback_generation=playback_gen,
        playback_sequence=playback_seq,
        response_id=response_id,
        item_id=f"item-{event_id}",
        call_id=call_id,
        kind=kind,
        occurred_at="2026-12-21T03:00:05Z",
        payload_hash=request_hash(body),
        payload=body,
    )


class MediaContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gw = VoiceGatewayBoundary()
        self.exec_count = 0
        self.mode = "ok"

        def executor(req: ToolExecutionRequest) -> ToolExecutionResult:
            self.exec_count += 1
            if self.mode == "timeout":
                raise TimeoutError("synthetic provider timeout")
            if self.mode == "pending":
                return ToolExecutionResult(
                    tool_name=req.tool_name,
                    outcome=ToolOutcome.PENDING,
                    correlation_ref=req.trusted_context.provider_call_id,
                    operation_ref="op_pending_1",
                    business_operation_key=req.trusted_context.business_operation_key,
                    reconciliation_token="rec_pending_1",
                    data={"state": "awaiting_external"},
                    error_code=None,
                    error_message="query still running",
                    retryable=False,
                    evidence_refs=("ev:pending:1",),
                    source_connection_generation=req.trusted_context.connection_generation,
                )
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_media_{self.exec_count}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data=(
                    {"lookup_ok": True}
                    if req.tool_name == "media.lookup_status"
                    else {
                        "playback_generation": req.trusted_context.playback_generation,
                        "playback_sequence": req.trusted_context.playback_sequence,
                        "party_size": req.arguments["party_size"],
                    }
                ),
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:media:{self.exec_count}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        self.gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT,
                domain_namespace="synthetic.media",
                allowed_tenant_ids=(TENANT,),
                callback_endpoint_ref="cb://media/voice",
                recording_policy_namespace="rec.media",
                transfer_queue_namespace="queue.media",
                tools=(
                    ToolDefinition(
                        name="media.update_order",
                        description="Synthetic mutating tool",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("party_size",),
                    ),
                    ToolDefinition(
                        name="media.lookup_status",
                        description="Synthetic read-only tool",
                        side_effect=ToolSideEffect.READ,
                        required_params=("ref",),
                    ),
                ),
                executor=executor,
            )
        )
        grant = self.gw.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            conversation_thread_id=str(UUID(int=304)),
            case_id=str(UUID(int=305)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
            now=T0,
        )
        self.gw.connect_media(
            grant_token=grant.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            media_start_payload={
                "connection_id": "conn-m1",
                "channel": "PJSIP/loopback-1",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )

    def test_event_version_pinned(self) -> None:
        for bad_version in ("0.9", "2.0", "draft"):
            with self.subTest(event_version=bad_version):
                with self.assertRaises(MediaContractError) as ctx:
                    self.gw.ingest_media_event(
                        make_event(event_id=f"ev-v-{bad_version}", kind="session_ready", event_version=bad_version)
                    )
                self.assertEqual(ctx.exception.code, "UNSUPPORTED_EVENT_VERSION")

    def test_transport_start_validation_pbx_sip_webrtc(self) -> None:
        # Valid payloads
        validate_transport_start(
            TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            {"connection_id": "c1", "channel": "PJSIP/1", "format": "ulaw", "optimal_frame_size": 160, "ptime_ms": 20},
        )
        validate_transport_start(
            TransportKind.SIP_TRUNK,
            {"sip_call_id": "sip-1", "endpoint_name": "carrier-a", "codec": "alaw", "ptime_ms": 30},
        )
        validate_transport_start(
            TransportKind.WEBRTC,
            {"peer_connection_ref": "pc-1", "codec": "opus", "sample_rate_hz": 48000, "ice_state": "connected"},
        )
        # Invalid PBX codec / ptime
        with self.assertRaises(MediaContractError):
            validate_transport_start(
                TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                {"connection_id": "c1", "channel": "PJSIP/1", "format": "mp3", "optimal_frame_size": 160, "ptime_ms": 20},
            )
        with self.assertRaises(MediaContractError):
            validate_transport_start(
                TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                {"connection_id": "c1", "channel": "PJSIP/1", "format": "ulaw", "optimal_frame_size": 160, "ptime_ms": 40},
            )
        # Invalid WebRTC rate
        with self.assertRaises(MediaContractError):
            validate_transport_start(
                TransportKind.WEBRTC,
                {"peer_connection_ref": "pc-1", "codec": "opus", "sample_rate_hz": 8000, "ice_state": "connected"},
            )

    def test_barge_in_xoff_xon_playback_timing_and_late_chunk_fenced(self) -> None:
        # Start response
        ev1 = make_event(event_id="e1", seq=1, kind="response_started", tier=VerificationTier.LOOPBACK_SIMULATION)
        validate_media_event(ev1.to_dict())
        self.gw.ingest_media_event(ev1)

        # Send 20ms directly
        r2 = self.gw.ingest_media_event(
            make_event(event_id="e2", seq=2, kind="audio_output", payload={"duration_ms": 20})
        )
        self.assertEqual(r2["disposition"], "sent")

        # XOFF -> 40ms queued (NOT sent)
        self.gw.ingest_media_event(make_event(event_id="e3", seq=3, kind="media_xoff"))
        r4 = self.gw.ingest_media_event(
            make_event(event_id="e4", seq=4, kind="audio_output", payload={"duration_ms": 40})
        )
        self.assertEqual(r4["disposition"], "queued")
        snap = self.gw.get_playback_timing(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        self.assertEqual(snap["generated_audio_ms"], 60)
        self.assertEqual(snap["sent_audio_ms"], 20)
        self.assertEqual(snap["queued_audio_ms"], 40)
        self.assertIsNone(snap["confirmed_audio_ms"])
        self.assertIsNone(snap["recorded_audio_ms"])

        # XON moves 40ms queued -> sent
        self.gw.ingest_media_event(make_event(event_id="e5", seq=5, kind="media_xon"))
        snap = self.gw.get_playback_timing(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        self.assertEqual(snap["sent_audio_ms"], 60)
        self.assertEqual(snap["queued_audio_ms"], 0)
        self.assertIsNone(snap["confirmed_audio_ms"])

        # Accepted tool call BEFORE barge-in must NOT be rolled back
        tool_res = self.gw.ingest_media_event(
            make_event(
                event_id="e6",
                seq=6,
                kind="tool_proposal",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:1",
                },
            )
        )
        self.assertTrue(tool_res["dispatched"])
        self.assertEqual(tool_res["result"]["data"]["playback_generation"], 1)
        self.assertEqual(tool_res["result"]["data"]["playback_sequence"], 2)

        # Queue another 20ms under XOFF, then barge-in discards it without counting as sent
        self.gw.ingest_media_event(make_event(event_id="e7", seq=7, kind="media_xoff"))
        self.gw.ingest_media_event(
            make_event(event_id="e8", seq=8, kind="audio_output", payload={"duration_ms": 20})
        )
        barge = self.gw.ingest_media_event(make_event(event_id="e9", seq=9, kind="barge_in_truncated"))
        self.assertEqual(barge["flush"]["discarded_queued_audio_ms"], 20)
        self.assertEqual(barge["playback"]["generated_audio_ms"], 80)
        self.assertEqual(barge["playback"]["sent_audio_ms"], 60)
        self.assertEqual(barge["playback"]["queued_audio_ms"], 0)
        self.assertEqual(barge["playback"]["playback_generation"], 2)
        self.assertIsNone(barge["playback"]["recorded_audio_ms"])

        # Late chunk from old playback_generation=1 is fenced
        late = self.gw.ingest_media_event(
            make_event(event_id="e10", seq=10, kind="audio_output", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(late["disposition"], "fenced")
        self.assertEqual(late["code"], "stale_response_ignored")

        # Receipt from accepted tool call before barge-in still exists intact
        receipt = self.gw.get_operation_receipt(
            tenant_id=TENANT,
            catalog_id=CAT,
            operation_ref=tool_res["result"]["operation_ref"],
        )
        self.assertEqual(receipt.outcome, ToolOutcome.OK)

    def test_disconnect_reconnect_generation_fence_and_idempotent_tool(self) -> None:
        first = self.gw.ingest_media_event(
            make_event(
                event_id="r1",
                seq=1,
                kind="tool_proposal",
                gen=1,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:reconnect:1",
                },
            )
        )
        self.assertTrue(first["dispatched"])
        self.gw.disconnect_session(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0)
        reconnected = self.gw.reconnect_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            now=T0 + timedelta(seconds=5),
        )
        self.assertEqual(reconnected.connection_generation, 2)

        # Stale event from gen 1 ignored
        stale = self.gw.ingest_media_event(
            make_event(
                event_id="r2",
                seq=2,
                kind="tool_proposal",
                gen=1,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "media:reconnect:2",
                },
            )
        )
        self.assertEqual(stale["code"], "stale_generation_ignored")
        self.assertFalse(stale["dispatched"])

        # Same business_operation_key on gen 2 returns original receipt without re-dispatch
        reused = self.gw.ingest_media_event(
            make_event(
                event_id="r3",
                seq=3,
                kind="tool_proposal",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:reconnect:1",
                },
            )
        )
        self.assertEqual(reused["status"], "reused")
        self.assertFalse(reused["dispatched"])
        self.assertEqual(reused["result"]["operation_ref"], first["result"]["operation_ref"])
        self.assertEqual(self.exec_count, 1)

    def test_timeout_records_unknown_and_never_retries(self) -> None:
        self.mode = "timeout"
        res = self.gw.ingest_media_event(
            make_event(
                event_id="t1",
                seq=1,
                kind="tool_proposal",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:timeout:1",
                },
            )
        )
        self.assertEqual(res["result"]["outcome"], "unknown")
        self.assertEqual(res["result"]["error_code"], "PROVIDER_TIMEOUT")
        self.assertIsNotNone(res["result"]["reconciliation_token"])
        self.assertFalse(res["result"]["retryable"])
        self.assertEqual(self.exec_count, 1)

        # Retry with same business_operation_key returns UNKNOWN receipt instead of re-executing
        retry = self.gw.ingest_media_event(
            make_event(
                event_id="t2",
                seq=2,
                kind="tool_proposal",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:timeout:1",
                },
            )
        )
        self.assertEqual(retry["status"], "reused")
        self.assertEqual(retry["result"]["outcome"], "unknown")
        self.assertEqual(self.exec_count, 1)

        callbacks = self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        self.assertTrue(any(cb.event_type == "tool_timeout_unknown" for cb in callbacks))

    def test_pending_outcome_and_replay_protection(self) -> None:
        self.mode = "pending"
        payload = {
            "tool_name": "media.update_order",
            "arguments": {"party_size": 5},
            "business_operation_key": "media:pending:1",
        }
        first = self.gw.ingest_media_event(
            make_event(event_id="p1", source_event_id="src-p1", seq=1, kind="tool_proposal", payload=payload)
        )
        self.assertEqual(first["result"]["outcome"], "pending")
        self.assertEqual(self.exec_count, 1)

        # Exact duplicate event_id ignored
        dup1 = self.gw.ingest_media_event(
            make_event(event_id="p1", source_event_id="src-p1", seq=1, kind="tool_proposal", payload=payload)
        )
        self.assertEqual(dup1["code"], "duplicate_event_ignored")
        self.assertFalse(dup1["dispatched"])
        self.assertEqual(self.exec_count, 1)

        # Duplicate source_event_id with new event_id ignored
        dup2 = self.gw.ingest_media_event(
            make_event(event_id="p1-dup", source_event_id="src-p1", seq=2, kind="tool_proposal", payload=payload)
        )
        self.assertEqual(dup2["code"], "duplicate_event_ignored")
        self.assertFalse(dup2["dispatched"])
        self.assertEqual(self.exec_count, 1)

        # Same source_event_id with tampered payload raises REPLAY_PAYLOAD_CONFLICT
        tampered = dict(payload, arguments={"party_size": 99})
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_event(event_id="p1-tamper", source_event_id="src-p1", seq=3, kind="tool_proposal", payload=tampered)
            )
        self.assertEqual(ctx.exception.code, "REPLAY_PAYLOAD_CONFLICT")
        self.assertEqual(self.exec_count, 1)

    def test_disconnected_session_rejects_tool_and_media_disconnected_event_takes_effect(self) -> None:
        # 1. After disconnect_session, gen=1 tool must be rejected
        self.gw.disconnect_session(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0)
        ev_after_disc = make_event(
            event_id="d1",
            seq=1,
            kind="tool_proposal",
            gen=1,
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 2},
                "business_operation_key": "media:disc:1",
            },
        )
        validate_media_event(ev_after_disc.to_dict())
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(ev_after_disc)
        self.assertEqual(ctx.exception.code, "SESSION_DISCONNECTED")
        self.assertEqual(self.exec_count, 0)

        # Duplicate disconnected event reports diagnostic and stays DISCONNECTED
        disc_again = self.gw.ingest_media_event(
            make_event(event_id="d2", seq=2, kind="disconnected", gen=1, payload={"reason": "late_hangup"})
        )
        self.assertEqual(disc_again["status"], "diagnostic")
        self.assertEqual(disc_again["code"], "session_already_disconnected")
        self.assertEqual(disc_again["session_state"], SessionState.DISCONNECTED.value)

        # Reconnect to gen=2; stale gen=1 disconnected event must be ignored
        self.gw.reconnect_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            now=T0 + timedelta(seconds=5),
        )
        stale_disc = self.gw.ingest_media_event(
            make_event(event_id="d3", seq=3, kind="disconnected", gen=1, payload={"reason": "old_leg"})
        )
        self.assertEqual(stale_disc["code"], "stale_generation_ignored")
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1").state,
            SessionState.ACTIVE,
        )

        # 2. Direct schema-validated kind="disconnected" at current gen=2 transitions state & flushes queued audio
        # (disconnect_session + reconnect_session each incremented playback_generation: 1 -> 2 -> 3)
        self.gw.ingest_media_event(make_event(event_id="d4", seq=4, kind="response_started", gen=2, playback_gen=3))
        self.gw.ingest_media_event(make_event(event_id="d5", seq=5, kind="media_xoff", gen=2, playback_gen=3))
        self.gw.ingest_media_event(
            make_event(event_id="d6", seq=6, kind="audio_output", gen=2, playback_gen=3, payload={"duration_ms": 20})
        )
        disc_ev = make_event(
            event_id="d7", seq=7, kind="disconnected", gen=2, playback_gen=3, payload={"reason": "caller_hangup"}
        )
        validate_media_event(disc_ev.to_dict())
        disc_res = self.gw.ingest_media_event(disc_ev)
        self.assertEqual(disc_res["status"], "ok")
        self.assertEqual(disc_res["session_state"], SessionState.DISCONNECTED.value)
        self.assertEqual(disc_res["flushed_queued_audio_ms"], 20)
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1").state,
            SessionState.DISCONNECTED,
        )
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id="d8",
                    seq=8,
                    kind="tool_proposal",
                    gen=2,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 2},
                        "business_operation_key": "media:disc:2",
                    },
                )
            )
        self.assertEqual(ctx.exception.code, "SESSION_DISCONNECTED")
        self.assertEqual(self.exec_count, 0)

        # 3. kind="ended" transitions to CLOSED and rejects further events/reconnect
        ended_ev = make_event(event_id="d9", seq=9, kind="ended", gen=2, payload={"reason": "call_complete"})
        validate_media_event(ended_ev.to_dict())
        ended_res = self.gw.ingest_media_event(ended_ev)
        self.assertEqual(ended_res["session_state"], SessionState.CLOSED.value)
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(make_event(event_id="d10", seq=10, kind="error", gen=2, payload={"code": "x"}))
        self.assertEqual(ctx.exception.code, "SESSION_CLOSED")

    def test_future_generation_future_owner_epoch_and_transport_mismatch_rejected(self) -> None:
        # Future connection_generation=99 while current is 1
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id="g99",
                    seq=1,
                    kind="tool_proposal",
                    gen=99,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 2},
                        "business_operation_key": "media:gen99:1",
                    },
                )
            )
        self.assertEqual(ctx.exception.code, "INVALID_CONNECTION_GENERATION")

        # Future owner_epoch=99 while current is 0
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id="e99",
                    seq=2,
                    kind="tool_proposal",
                    gen=1,
                    owner_epoch=99,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 2},
                        "business_operation_key": "media:epoch99:1",
                    },
                )
            )
        self.assertEqual(ctx.exception.code, "INVALID_OWNER_EPOCH")

        # Transport mismatch (SIP_TRUNK event on PBX_ARI_EXTERNAL_MEDIA session)
        body = {
            "tool_name": "media.update_order",
            "arguments": {"party_size": 2},
            "business_operation_key": "media:tr:mismatch",
        }
        wrong_transport = MediaEventEnvelope(
            event_version=MEDIA_EVENT_VERSION,
            event_id="tm1",
            source_event_id="src-tm1",
            sequence=3,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            transport=TransportKind.SIP_TRUNK,
            verification_tier=VerificationTier.CONTRACT_UNIT,
            connection_generation=1,
            owner_epoch=0,
            playback_generation=1,
            playback_sequence=0,
            response_id="resp-tm1",
            item_id="item-tm1",
            call_id="call-tm1",
            kind="tool_proposal",
            occurred_at="2026-12-21T03:00:05Z",
            payload_hash=request_hash(body),
            payload=body,
        )
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(wrong_transport)
        self.assertEqual(ctx.exception.code, "TRANSPORT_MISMATCH")
        self.assertEqual(self.exec_count, 0)

    def test_timeout_unknown_persisted_before_callback_and_sink_failure_isolated(self) -> None:
        self.mode = "timeout"

        def flaky_sink(cb) -> None:
            if cb.event_type == "tool_timeout_unknown":
                raise RuntimeError("synthetic callback sink outage")

        # Inject flaky sink on the registered catalog
        self.gw._catalogs[CAT].callback_sink = flaky_sink

        first = self.gw.ingest_media_event(
            make_event(
                event_id="to-sink-1",
                seq=1,
                kind="tool_proposal",
                call_id="call-to-1",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:to-sink:1",
                },
            )
        )
        self.assertTrue(first["dispatched"])
        self.assertEqual(first["result"]["outcome"], "unknown")
        self.assertIsNotNone(first["result"]["reconciliation_token"])
        self.assertEqual(self.exec_count, 1)

        # Receipt is durably retrievable even though callback sink raised RuntimeError
        receipt = self.gw.get_operation_receipt(
            tenant_id=TENANT,
            catalog_id=CAT,
            operation_ref=first["result"]["operation_ref"],
        )
        self.assertEqual(receipt.outcome, ToolOutcome.UNKNOWN)

        # Both callbacks are recorded locally and the sink failure is isolated & recorded
        cbs = self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        event_types = [cb.event_type for cb in cbs]
        self.assertIn("tool_timeout_unknown", event_types)
        self.assertIn("tool_result_submitted", event_types)
        failures = self.gw.list_callback_delivery_failures(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
        )
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["event_type"], "tool_timeout_unknown")
        self.assertEqual(failures[0]["error_type"], "RuntimeError")

        # Cross-tenant failure inspection is rejected
        with self.assertRaises(TenantIsolationError):
            self.gw.list_callback_delivery_failures(
                tenant_id=str(UUID(int=9999)),
                catalog_id=CAT,
                voice_session_id="sess-media-1",
            )

        # Retrying same business_operation_key with new event_id/call_id returns UNKNOWN without re-executing
        retry = self.gw.ingest_media_event(
            make_event(
                event_id="to-sink-2",
                seq=2,
                kind="tool_proposal",
                call_id="call-to-2",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:to-sink:1",
                },
            )
        )
        self.assertEqual(retry["status"], "reused")
        self.assertFalse(retry["dispatched"])
        self.assertEqual(retry["result"]["outcome"], "unknown")
        self.assertEqual(retry["result"]["operation_ref"], first["result"]["operation_ref"])
        self.assertEqual(self.exec_count, 1)

    def test_in_flight_reentrant_same_key_timeout_and_conflict_no_redispatch(self) -> None:
        gw = VoiceGatewayBoundary()
        calls: list[str] = []
        nested_same: list[dict] = []
        nested_conflict: list[OperationConflictError] = []
        reentered = False

        def executor(req: ToolExecutionRequest) -> ToolExecutionResult:
            nonlocal reentered
            calls.append(req.trusted_context.provider_call_id)
            if not reentered:
                reentered = True
                # Same key & same payload with new event/source/call IDs must NOT re-dispatch
                nested_same.append(
                    gw.ingest_media_event(
                        make_event(
                            event_id="reenter-same",
                            source_event_id="src-reenter-same",
                            seq=2,
                            kind="tool_proposal",
                            call_id="retry-2",
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 3},
                                "business_operation_key": "media:update:1",
                            },
                        )
                    )
                )
                # Same key & different payload while in flight must be rejected
                try:
                    gw.ingest_media_event(
                        make_event(
                            event_id="reenter-conflict",
                            source_event_id="src-reenter-conflict",
                            seq=3,
                            kind="tool_proposal",
                            call_id="retry-conflict",
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 9},
                                "business_operation_key": "media:update:1",
                            },
                        )
                    )
                except OperationConflictError as exc:
                    nested_conflict.append(exc)
            raise TimeoutError("synthetic timeout")

        gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT,
                domain_namespace="synthetic.media",
                allowed_tenant_ids=(TENANT,),
                callback_endpoint_ref="cb://media/voice",
                recording_policy_namespace="rec.media",
                transfer_queue_namespace="queue.media",
                tools=(
                    ToolDefinition(
                        name="media.update_order",
                        description="Synthetic mutating tool",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("party_size",),
                    ),
                ),
                executor=executor,
            )
        )
        grant = gw.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            conversation_thread_id=str(UUID(int=304)),
            case_id=str(UUID(int=305)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
            now=T0,
        )
        gw.connect_media(
            grant_token=grant.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            media_start_payload={
                "connection_id": "conn-m1",
                "channel": "PJSIP/loopback-1",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )

        first = gw.ingest_media_event(
            make_event(
                event_id="reenter-1",
                source_event_id="src-reenter-1",
                seq=1,
                kind="tool_proposal",
                call_id="retry-1",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:1",
                },
            )
        )
        self.assertEqual(calls, ["retry-1"])
        self.assertEqual(len(nested_same), 1)
        self.assertEqual(nested_same[0]["status"], "in_flight")
        self.assertEqual(nested_same[0]["code"], "operation_in_flight")
        self.assertFalse(nested_same[0]["dispatched"])
        self.assertEqual(nested_same[0]["result"]["outcome"], "pending")
        self.assertFalse(nested_same[0]["result"]["retryable"])
        self.assertEqual(len(nested_conflict), 1)
        self.assertEqual(nested_conflict[0].code, "BUSINESS_KEY_CONFLICT")

        self.assertTrue(first["dispatched"])
        self.assertEqual(first["result"]["outcome"], "unknown")
        self.assertEqual(first["result"]["error_code"], "PROVIDER_TIMEOUT")

        # Both the final op_ref and the in-flight execution_ref resolve to the same UNKNOWN receipt
        final_ref = first["result"]["operation_ref"]
        inflight_ref = nested_same[0]["result"]["operation_ref"]
        rec_final = gw.get_operation_receipt(tenant_id=TENANT, catalog_id=CAT, operation_ref=final_ref)
        rec_inflight = gw.get_operation_receipt(tenant_id=TENANT, catalog_id=CAT, operation_ref=inflight_ref)
        self.assertEqual(rec_final.outcome, ToolOutcome.UNKNOWN)
        self.assertEqual(rec_inflight, rec_final)

        # Follow-up retry reuses the same UNKNOWN receipt without re-dispatch
        third = gw.ingest_media_event(
            make_event(
                event_id="reenter-3",
                source_event_id="src-reenter-3",
                seq=4,
                kind="tool_proposal",
                call_id="retry-3",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:1",
                },
            )
        )
        self.assertEqual(third["status"], "reused")
        self.assertFalse(third["dispatched"])
        self.assertEqual(third["result"]["outcome"], "unknown")
        self.assertEqual(third["result"]["operation_ref"], final_ref)
        self.assertEqual(calls, ["retry-1"])

        # Post-UNKNOWN different payload under same key is still rejected
        with self.assertRaises(OperationConflictError) as ctx:
            gw.ingest_media_event(
                make_event(
                    event_id="reenter-4",
                    source_event_id="src-reenter-4",
                    seq=5,
                    kind="tool_proposal",
                    call_id="retry-4",
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 10},
                        "business_operation_key": "media:update:1",
                    },
                )
            )
        self.assertEqual(ctx.exception.code, "BUSINESS_KEY_CONFLICT")
        self.assertEqual(calls, ["retry-1"])

    def test_in_flight_reentrant_and_concurrent_threads_success_same_receipt(self) -> None:
        # 1. Deterministic reentrant success
        gw_re = VoiceGatewayBoundary()
        calls_re: list[str] = []
        nested_re: list[dict] = []

        def exec_re(req: ToolExecutionRequest) -> ToolExecutionResult:
            calls_re.append(req.trusted_context.provider_call_id)
            if len(calls_re) == 1:
                nested_re.append(
                    gw_re.ingest_media_event(
                        make_event(
                            event_id="ok-re-2",
                            source_event_id="src-ok-re-2",
                            seq=2,
                            kind="tool_proposal",
                            call_id="ok-call-2",
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 4},
                                "business_operation_key": "media:ok:reenter",
                            },
                        )
                    )
                )
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref="op_media_1",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"party_size": req.arguments["party_size"]},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=("ev:ok:re:1",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw_re.register_catalog(
            CatalogRegistration(
                catalog_id=CAT,
                domain_namespace="synthetic.media",
                allowed_tenant_ids=(TENANT,),
                callback_endpoint_ref="cb://media/voice",
                recording_policy_namespace="rec.media",
                transfer_queue_namespace="queue.media",
                tools=(
                    ToolDefinition(
                        name="media.update_order",
                        description="Synthetic mutating tool",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("party_size",),
                    ),
                ),
                executor=exec_re,
            )
        )
        g_re = gw_re.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            conversation_thread_id=str(UUID(int=304)),
            case_id=str(UUID(int=305)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
            now=T0,
        )
        gw_re.connect_media(
            grant_token=g_re.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            media_start_payload={
                "connection_id": "conn-m1",
                "channel": "PJSIP/loopback-1",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )
        res_re = gw_re.ingest_media_event(
            make_event(
                event_id="ok-re-1",
                source_event_id="src-ok-re-1",
                seq=1,
                kind="tool_proposal",
                call_id="ok-call-1",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "media:ok:reenter",
                },
            )
        )
        self.assertEqual(calls_re, ["ok-call-1"])
        self.assertEqual(nested_re[0]["status"], "in_flight")
        self.assertFalse(nested_re[0]["dispatched"])
        self.assertEqual(res_re["result"]["outcome"], "ok")
        self.assertEqual(res_re["result"]["operation_ref"], "op_media_1")
        self.assertEqual(
            gw_re.get_operation_receipt(
                tenant_id=TENANT, catalog_id=CAT, operation_ref=nested_re[0]["result"]["operation_ref"]
            ),
            gw_re.get_operation_receipt(tenant_id=TENANT, catalog_id=CAT, operation_ref="op_media_1"),
        )

        # 2. Multi-threaded concurrent dispatch with Event barrier
        gw_th = VoiceGatewayBoundary()
        entered = threading.Event()
        release = threading.Event()
        calls_th: list[str] = []
        calls_lock = threading.Lock()

        def exec_th(req: ToolExecutionRequest) -> ToolExecutionResult:
            with calls_lock:
                calls_th.append(req.trusted_context.provider_call_id)
            entered.set()
            release.wait(timeout=5)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref="op_media_1",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"party_size": req.arguments["party_size"]},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=("ev:ok:th:1",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw_th.register_catalog(
            CatalogRegistration(
                catalog_id=CAT,
                domain_namespace="synthetic.media",
                allowed_tenant_ids=(TENANT,),
                callback_endpoint_ref="cb://media/voice",
                recording_policy_namespace="rec.media",
                transfer_queue_namespace="queue.media",
                tools=(
                    ToolDefinition(
                        name="media.update_order",
                        description="Synthetic mutating tool",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("party_size",),
                    ),
                ),
                executor=exec_th,
            )
        )
        g_th = gw_th.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            conversation_thread_id=str(UUID(int=304)),
            case_id=str(UUID(int=305)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
            now=T0,
        )
        gw_th.connect_media(
            grant_token=g_th.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            media_start_payload={
                "connection_id": "conn-m1",
                "channel": "PJSIP/loopback-1",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )

        holder: dict[str, object] = {}

        def run_t1() -> None:
            holder["t1"] = gw_th.ingest_media_event(
                make_event(
                    event_id="th-1",
                    source_event_id="src-th-1",
                    seq=1,
                    kind="tool_proposal",
                    call_id="th-call-1",
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 3},
                        "business_operation_key": "media:ok:thread",
                    },
                )
            )

        t1 = threading.Thread(target=run_t1)
        t1.start()
        self.assertTrue(entered.wait(timeout=5))

        t2_res = gw_th.ingest_media_event(
            make_event(
                event_id="th-2",
                source_event_id="src-th-2",
                seq=2,
                kind="tool_proposal",
                call_id="th-call-2",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:ok:thread",
                },
            )
        )
        with self.assertRaises(OperationConflictError) as ctx:
            gw_th.ingest_media_event(
                make_event(
                    event_id="th-3",
                    source_event_id="src-th-3",
                    seq=3,
                    kind="tool_proposal",
                    call_id="th-call-3",
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 8},
                        "business_operation_key": "media:ok:thread",
                    },
                )
            )
        self.assertEqual(ctx.exception.code, "BUSINESS_KEY_CONFLICT")

        release.set()
        t1.join(timeout=5)
        self.assertFalse(t1.is_alive())

        t1_res = holder["t1"]
        assert isinstance(t1_res, dict)
        self.assertEqual(calls_th, ["th-call-1"])
        self.assertEqual(t2_res["status"], "in_flight")
        self.assertFalse(t2_res["dispatched"])
        self.assertTrue(t1_res["dispatched"])
        self.assertEqual(t1_res["result"]["outcome"], "ok")
        self.assertEqual(t1_res["result"]["operation_ref"], "op_media_1")

        # Both refs resolve to the same final OK receipt
        r_inflight = gw_th.get_operation_receipt(
            tenant_id=TENANT, catalog_id=CAT, operation_ref=t2_res["result"]["operation_ref"]
        )
        r_final = gw_th.get_operation_receipt(tenant_id=TENANT, catalog_id=CAT, operation_ref="op_media_1")
        self.assertEqual(r_inflight, r_final)

        t4_reuse = gw_th.ingest_media_event(
            make_event(
                event_id="th-4",
                source_event_id="src-th-4",
                seq=4,
                kind="tool_proposal",
                call_id="th-call-4",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:ok:thread",
                },
            )
        )
        self.assertEqual(t4_reuse["status"], "reused")
        self.assertFalse(t4_reuse["dispatched"])
        self.assertEqual(t4_reuse["result"]["operation_ref"], "op_media_1")
        self.assertEqual(calls_th, ["th-call-1"])

    def test_stale_control_events_and_response_started_do_not_flush_active_response(self) -> None:
        self.gw.ingest_media_event(
            make_event(event_id="c1", source_event_id="sc1", seq=1, kind="response_started", response_id="resp-1", playback_gen=1)
        )
        barge = self.gw.ingest_media_event(
            make_event(event_id="c2", source_event_id="sc2", seq=2, kind="barge_in_truncated", response_id="resp-1", playback_gen=1)
        )
        self.assertEqual(barge["status"], "ok")
        self.assertEqual(barge["playback"]["playback_generation"], 2)

        started2 = self.gw.ingest_media_event(
            make_event(event_id="c3", source_event_id="sc3", seq=3, kind="response_started", response_id="resp-2", playback_gen=2)
        )
        self.assertEqual(started2["status"], "ok")
        self.gw.ingest_media_event(
            make_event(event_id="c4", source_event_id="sc4", seq=4, kind="media_xoff", response_id="resp-2", playback_gen=2)
        )
        chunk1 = self.gw.ingest_media_event(
            make_event(
                event_id="c5",
                source_event_id="sc5",
                seq=5,
                kind="audio_output",
                response_id="resp-2",
                playback_gen=2,
                payload={"duration_ms": 20},
            )
        )
        self.assertEqual(chunk1["disposition"], "queued")
        cbs_before = len(self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"))

        stale_events = [
            make_event(event_id="c6", source_event_id="sc6", seq=6, kind="response_cancelled", response_id="resp-1", playback_gen=1),
            make_event(event_id="c7", source_event_id="sc7", seq=7, kind="response_cancelled", response_id="resp-1", playback_gen=2),
            make_event(event_id="c8", source_event_id="sc8", seq=8, kind="barge_in_truncated", response_id="resp-1", playback_gen=1),
            make_event(event_id="c9", source_event_id="sc9", seq=9, kind="playback_flushed", response_id="resp-1", playback_gen=1),
            make_event(event_id="c10", source_event_id="sc10", seq=10, kind="media_xon", response_id="resp-1", playback_gen=1),
            make_event(event_id="c11", source_event_id="sc11", seq=11, kind="response_started", response_id="resp-0", playback_gen=1),
            make_event(event_id="c12", source_event_id="sc12", seq=12, kind="response_started", response_id="resp-1", playback_gen=2),
        ]
        for ev in stale_events:
            with self.subTest(event_id=ev.event_id, kind=ev.kind, response_id=ev.response_id, playback_gen=ev.playback_generation):
                res = self.gw.ingest_media_event(ev)
                self.assertEqual(res["status"], "diagnostic")
                self.assertEqual(res["code"], "stale_response_ignored")
                self.assertFalse(res["dispatched"])
                self.assertEqual(res["playback"]["playback_generation"], 2)
                self.assertEqual(res["playback"]["queued_audio_ms"], 20)

        # No spurious response_cancelled/flush callback emitted for stale events
        cbs_after = self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        self.assertEqual(len(cbs_after), cbs_before)

        # Active resp-2 gen=2 continues to accept audio and flush via XON
        chunk2 = self.gw.ingest_media_event(
            make_event(
                event_id="c13",
                source_event_id="sc13",
                seq=13,
                kind="audio_output",
                response_id="resp-2",
                playback_gen=2,
                payload={"duration_ms": 20},
            )
        )
        self.assertEqual(chunk2["disposition"], "queued")
        self.assertEqual(chunk2["playback"]["queued_audio_ms"], 40)

        xon = self.gw.ingest_media_event(
            make_event(event_id="c14", source_event_id="sc14", seq=14, kind="media_xon", response_id="resp-2", playback_gen=2)
        )
        self.assertEqual(xon["status"], "ok")
        self.assertEqual(xon["flushed_sent_ms"], 40)
        self.assertEqual(xon["playback"]["sent_audio_ms"], 40)
        self.assertEqual(xon["playback"]["queued_audio_ms"], 0)
        self.assertEqual(xon["playback"]["playback_generation"], 2)

        # Legitimate cancel of active resp-2 gen=2 advances to gen=3
        cancel_active = self.gw.ingest_media_event(
            make_event(event_id="c15", source_event_id="sc15", seq=15, kind="response_cancelled", response_id="resp-2", playback_gen=2)
        )
        self.assertEqual(cancel_active["status"], "ok")
        self.assertEqual(cancel_active["flush"]["previous_response_id"], "resp-2")
        self.assertEqual(cancel_active["playback"]["playback_generation"], 3)

    def test_cancelled_response_late_write_proposal_fenced_while_preserving_valid_paths(self) -> None:
        self.gw.ingest_media_event(
            make_event(event_id="w1", source_event_id="sw1", seq=1, kind="response_started", response_id="resp-1", playback_gen=1)
        )
        # Accepted write BEFORE barge-in must stay intact and never roll back
        accepted = self.gw.ingest_media_event(
            make_event(
                event_id="w2",
                source_event_id="sw2",
                seq=2,
                kind="tool_proposal",
                response_id="resp-1",
                playback_gen=1,
                call_id="before-barge-call",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:before:1",
                },
            )
        )
        self.assertTrue(accepted["dispatched"])
        self.assertEqual(accepted["result"]["data"]["playback_generation"], 1)
        self.assertEqual(self.exec_count, 1)

        # Barge-in cancels resp-1 and moves playback_generation to 2
        self.gw.ingest_media_event(
            make_event(event_id="w3", source_event_id="sw3", seq=3, kind="barge_in_truncated", response_id="resp-1", playback_gen=1)
        )

        # Late NEW write proposals from cancelled resp-1 (gen=1 or gen=2) and unstarted old gen=1 must be fenced
        for idx, (resp_id, pgen) in enumerate([("resp-1", 1), ("resp-1", 2), ("resp-old", 1)], start=4):
            late = self.gw.ingest_media_event(
                make_event(
                    event_id=f"w{idx}",
                    source_event_id=f"sw{idx}",
                    seq=idx,
                    kind="tool_proposal",
                    response_id=resp_id,
                    playback_gen=pgen,
                    call_id=f"late-call-{idx}",
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 3},
                        "business_operation_key": "media:update:1",
                    },
                )
            )
            self.assertEqual(late["status"], "diagnostic")
            self.assertEqual(late["code"], "stale_response_ignored")
            self.assertFalse(late["dispatched"])
            self.assertEqual(self.exec_count, 1)

        # Contrast 1: already-accepted operation before barge-in is preserved & reusable
        receipt = self.gw.get_operation_receipt(
            tenant_id=TENANT, catalog_id=CAT, operation_ref=accepted["result"]["operation_ref"]
        )
        self.assertEqual(receipt.outcome, ToolOutcome.OK)
        reused = self.gw.ingest_media_event(
            make_event(
                event_id="w7",
                source_event_id="sw7",
                seq=7,
                kind="tool_proposal",
                response_id="resp-1",
                playback_gen=1,
                call_id="retry-before-call",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:before:1",
                },
            )
        )
        self.assertEqual(reused["status"], "reused")
        self.assertFalse(reused["dispatched"])
        self.assertEqual(reused["result"]["operation_ref"], accepted["result"]["operation_ref"])
        self.assertEqual(self.exec_count, 1)

        # Contrast 2: unrelated tool (response_id=None) and uncancelled READ tool remain allowed
        unrelated = self.gw.ingest_media_event(
            make_event(
                event_id="w8",
                source_event_id="sw8",
                seq=8,
                kind="tool_proposal",
                response_id=None,
                playback_gen=1,
                call_id="unrelated-call",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 1},
                    "business_operation_key": "media:unrelated:1",
                },
            )
        )
        self.assertTrue(unrelated["dispatched"])
        read_res = self.gw.ingest_media_event(
            make_event(
                event_id="w9",
                source_event_id="sw9",
                seq=9,
                kind="tool_proposal",
                response_id="resp-unstarted-read",
                playback_gen=1,
                call_id="read-call",
                payload={
                    "tool_name": "media.lookup_status",
                    "arguments": {"ref": "ord-1"},
                },
            )
        )
        self.assertTrue(read_res["dispatched"])
        self.assertEqual(self.exec_count, 3)

        # Contrast 3: legitimate new resp-2 gen=2 can still use media:update:1 (late resp-1 proposal did not reserve it)
        self.gw.ingest_media_event(
            make_event(event_id="w10", source_event_id="sw10", seq=10, kind="response_started", response_id="resp-2", playback_gen=2)
        )
        valid_new = self.gw.ingest_media_event(
            make_event(
                event_id="w11",
                source_event_id="sw11",
                seq=11,
                kind="tool_proposal",
                response_id="resp-2",
                playback_gen=2,
                call_id="resp2-call",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:1",
                },
            )
        )
        self.assertTrue(valid_new["dispatched"])
        self.assertEqual(valid_new["result"]["data"]["playback_generation"], 2)
        self.assertEqual(self.exec_count, 4)

    def _create_loopback_gateway(self) -> tuple[VoiceGatewayBoundary, list[str]]:
        gw = VoiceGatewayBoundary()
        calls: list[str] = []

        def executor(req: ToolExecutionRequest) -> ToolExecutionResult:
            calls.append(req.trusted_context.provider_call_id)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_fresh_{len(calls)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={
                    "playback_generation": req.trusted_context.playback_generation,
                    "playback_sequence": req.trusted_context.playback_sequence,
                    "party_size": req.arguments["party_size"],
                },
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:fresh:{len(calls)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT,
                domain_namespace="synthetic.media",
                allowed_tenant_ids=(TENANT,),
                callback_endpoint_ref="cb://media/voice",
                recording_policy_namespace="rec.media",
                transfer_queue_namespace="queue.media",
                tools=(
                    ToolDefinition(
                        name="media.update_order",
                        description="Synthetic mutating tool",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("party_size",),
                    ),
                ),
                executor=executor,
            )
        )
        grant = gw.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            conversation_thread_id=str(UUID(int=304)),
            case_id=str(UUID(int=305)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
            now=T0,
        )
        gw.connect_media(
            grant_token=grant.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            media_start_payload={
                "connection_id": "conn-m1",
                "channel": "PJSIP/loopback-1",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )
        return gw, calls

    def test_invalid_tool_proposal_validation_does_not_poison_call_id_or_idempotency(self) -> None:
        # 1. Exact F11 probe sequence with distinct call_ids: deadline_ms 0 -> 5000 -> 5000
        with self.assertRaises(ValueError):
            self.gw.ingest_media_event(
                make_event(
                    event_id="f11-1",
                    source_event_id="src-f11-1",
                    seq=1,
                    kind="tool_proposal",
                    call_id="f11-c1",
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 3},
                        "business_operation_key": "media:update:1",
                        "deadline_ms": 0,
                    },
                )
            )
        self.assertEqual(self.exec_count, 0)

        second = self.gw.ingest_media_event(
            make_event(
                event_id="f11-2",
                source_event_id="src-f11-2",
                seq=2,
                kind="tool_proposal",
                call_id="f11-c2",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:1",
                    "deadline_ms": 5000,
                },
            )
        )
        self.assertEqual(second["status"], "ok")
        self.assertTrue(second["dispatched"])
        self.assertEqual(second["result"]["outcome"], "ok")
        self.assertEqual(self.exec_count, 1)

        third = self.gw.ingest_media_event(
            make_event(
                event_id="f11-3",
                source_event_id="src-f11-3",
                seq=3,
                kind="tool_proposal",
                call_id="f11-c3",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:1",
                    "deadline_ms": 5000,
                },
            )
        )
        self.assertEqual(third["status"], "reused")
        self.assertFalse(third["dispatched"])
        self.assertEqual(third["result"]["operation_ref"], second["result"]["operation_ref"])
        self.assertEqual(self.exec_count, 1)

        # 2. Same call_id retry after invalid deadline_ms values (0, 30001, True, None)
        seq = 4
        for bad_deadline in (0, 30001, True, None):
            with self.subTest(bad_deadline=bad_deadline):
                with self.assertRaises(ValueError):
                    self.gw.ingest_media_event(
                        make_event(
                            event_id=f"f11-dl-{seq}",
                            source_event_id=f"src-f11-dl-{seq}",
                            seq=seq,
                            kind="tool_proposal",
                            call_id="same-call-dl",
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 3},
                                "business_operation_key": "media:update:same-call",
                                "deadline_ms": bad_deadline,
                            },
                        )
                    )
                seq += 1
                self.assertEqual(self.exec_count, 1)

        same_call_ok = self.gw.ingest_media_event(
            make_event(
                event_id=f"f11-dl-{seq}",
                source_event_id=f"src-f11-dl-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="same-call-dl",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:same-call",
                    "deadline_ms": 5000,
                },
            )
        )
        seq += 1
        self.assertEqual(same_call_ok["status"], "ok")
        self.assertTrue(same_call_ok["dispatched"])
        self.assertEqual(self.exec_count, 2)

        same_key_reuse = self.gw.ingest_media_event(
            make_event(
                event_id=f"f11-dl-{seq}",
                source_event_id=f"src-f11-dl-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="new-call-dl",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:same-call",
                    "deadline_ms": 5000,
                },
            )
        )
        seq += 1
        self.assertEqual(same_key_reuse["status"], "reused")
        self.assertFalse(same_key_reuse["dispatched"])
        self.assertEqual(same_key_reuse["result"]["operation_ref"], same_call_ok["result"]["operation_ref"])
        self.assertEqual(self.exec_count, 2)

        # 3. Invalid business_operation_key format / non-string does not consume call_id
        for bad_key in ("invalid-no-colon", 123):
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(ValueError):
                    self.gw.ingest_media_event(
                        make_event(
                            event_id=f"f11-key-{seq}",
                            source_event_id=f"src-f11-key-{seq}",
                            seq=seq,
                            kind="tool_proposal",
                            call_id="same-call-bad-key",
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 3},
                                "business_operation_key": bad_key,
                                "deadline_ms": 5000,
                            },
                        )
                    )
                seq += 1
                self.assertEqual(self.exec_count, 2)

        after_bad_key = self.gw.ingest_media_event(
            make_event(
                event_id=f"f11-key-{seq}",
                source_event_id=f"src-f11-key-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="same-call-bad-key",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:after-bad-key",
                    "deadline_ms": 5000,
                },
            )
        )
        seq += 1
        self.assertTrue(after_bad_key["dispatched"])
        self.assertEqual(self.exec_count, 3)

        # 4. Whitespace-only call_id fails validation without reserving business_operation_key
        with self.assertRaises(ValueError):
            self.gw.ingest_media_event(
                make_event(
                    event_id=f"f11-ws-{seq}",
                    source_event_id=f"src-f11-ws-{seq}",
                    seq=seq,
                    kind="tool_proposal",
                    call_id="   ",
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 3},
                        "business_operation_key": "media:update:ws-call",
                        "deadline_ms": 5000,
                    },
                )
            )
        seq += 1
        self.assertEqual(self.exec_count, 3)

        ws_ok = self.gw.ingest_media_event(
            make_event(
                event_id=f"f11-ws-{seq}",
                source_event_id=f"src-f11-ws-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="valid-after-ws",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:ws-call",
                    "deadline_ms": 5000,
                },
            )
        )
        seq += 1
        self.assertTrue(ws_ok["dispatched"])
        self.assertEqual(self.exec_count, 4)

        ws_reuse = self.gw.ingest_media_event(
            make_event(
                event_id=f"f11-ws-{seq}",
                source_event_id=f"src-f11-ws-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="valid-after-ws-2",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:ws-call",
                    "deadline_ms": 5000,
                },
            )
        )
        self.assertEqual(ws_reuse["status"], "reused")
        self.assertFalse(ws_reuse["dispatched"])
        self.assertEqual(ws_reuse["result"]["operation_ref"], ws_ok["result"]["operation_ref"])
        self.assertEqual(self.exec_count, 4)

    def test_wrong_generation_playback_controls_with_active_response_id_do_not_cancel_active_response(self) -> None:
        for control_kind in ("response_cancelled", "barge_in_truncated", "playback_flushed"):
            with self.subTest(control_kind=control_kind):
                gw, calls = self._create_loopback_gateway()
                seq = 0

                def ev(**kw):
                    nonlocal seq
                    seq += 1
                    return make_event(
                        event_id=f"f12-{control_kind}-{seq}",
                        source_event_id=f"src-f12-{control_kind}-{seq}",
                        seq=seq,
                        **kw,
                    )

                gw.ingest_media_event(ev(kind="response_started", response_id="resp-1", playback_gen=1))
                gw.ingest_media_event(ev(kind="barge_in_truncated", response_id="resp-1", playback_gen=1))
                gw.ingest_media_event(ev(kind="response_started", response_id="resp-2", playback_gen=2))
                gw.ingest_media_event(ev(kind="media_xoff", response_id="resp-2", playback_gen=2))
                gw.ingest_media_event(
                    ev(kind="audio_output", response_id="resp-2", playback_gen=2, payload={"duration_ms": 20})
                )
                cbs_before = len(gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"))

                stale_ctrl = gw.ingest_media_event(ev(kind=control_kind, response_id="resp-2", playback_gen=1))
                self.assertEqual(stale_ctrl["status"], "diagnostic")
                self.assertEqual(stale_ctrl["code"], "stale_response_ignored")
                self.assertFalse(stale_ctrl["dispatched"])
                self.assertEqual(stale_ctrl["playback"]["playback_generation"], 2)
                self.assertEqual(stale_ctrl["playback"]["queued_audio_ms"], 20)
                self.assertEqual(
                    len(gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")),
                    cbs_before,
                )

                xon = gw.ingest_media_event(ev(kind="media_xon", response_id="resp-2", playback_gen=2))
                self.assertEqual(xon["status"], "ok")
                self.assertEqual(xon["flushed_sent_ms"], 20)
                self.assertEqual(xon["playback"]["sent_audio_ms"], 20)
                self.assertEqual(xon["playback"]["queued_audio_ms"], 0)
                self.assertEqual(xon["playback"]["playback_generation"], 2)

                tp = gw.ingest_media_event(
                    ev(
                        kind="tool_proposal",
                        response_id="resp-2",
                        playback_gen=2,
                        call_id=f"f12-call-{control_kind}",
                        payload={
                            "tool_name": "media.update_order",
                            "arguments": {"party_size": 3},
                            "business_operation_key": "media:update:1",
                            "deadline_ms": 5000,
                        },
                    )
                )
                self.assertEqual(tp["status"], "ok")
                self.assertTrue(tp["dispatched"])
                self.assertEqual(tp["result"]["data"]["playback_generation"], 2)
                self.assertEqual(len(calls), 1)

                # Contrast: genuine cancellation of active resp-2 gen=2 still rejects late writes
                cancel_ok = gw.ingest_media_event(ev(kind="response_cancelled", response_id="resp-2", playback_gen=2))
                self.assertEqual(cancel_ok["status"], "ok")
                self.assertEqual(cancel_ok["playback"]["playback_generation"], 3)
                for late_gen in (2, 3):
                    late_write = gw.ingest_media_event(
                        ev(
                            kind="tool_proposal",
                            response_id="resp-2",
                            playback_gen=late_gen,
                            call_id=f"f12-late-{control_kind}-{late_gen}",
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 3},
                                "business_operation_key": "media:update:after-cancel",
                                "deadline_ms": 5000,
                            },
                        )
                    )
                    self.assertEqual(late_write["status"], "diagnostic")
                    self.assertEqual(late_write["code"], "stale_response_ignored")
                    self.assertFalse(late_write["dispatched"])
                    self.assertEqual(len(calls), 1)

        # Same-generation mismatched-response control must not pre-poison a future response ID
        gw, calls = self._create_loopback_gateway()
        seq = 0

        def ev_mismatch(**kw):
            nonlocal seq
            seq += 1
            return make_event(event_id=f"f12-mm-{seq}", source_event_id=f"src-f12-mm-{seq}", seq=seq, **kw)

        gw.ingest_media_event(ev_mismatch(kind="response_started", response_id="resp-1", playback_gen=1))
        gw.ingest_media_event(ev_mismatch(kind="barge_in_truncated", response_id="resp-1", playback_gen=1))
        gw.ingest_media_event(ev_mismatch(kind="response_started", response_id="resp-2", playback_gen=2))

        mismatch = gw.ingest_media_event(ev_mismatch(kind="response_cancelled", response_id="resp-3", playback_gen=2))
        self.assertEqual(mismatch["status"], "diagnostic")
        self.assertEqual(mismatch["code"], "stale_response_ignored")
        self.assertEqual(mismatch["playback"]["playback_generation"], 2)

        cancel_r2 = gw.ingest_media_event(ev_mismatch(kind="response_cancelled", response_id="resp-2", playback_gen=2))
        self.assertEqual(cancel_r2["status"], "ok")
        self.assertEqual(cancel_r2["playback"]["playback_generation"], 3)

        start_r3 = gw.ingest_media_event(ev_mismatch(kind="response_started", response_id="resp-3", playback_gen=3))
        self.assertEqual(start_r3["status"], "ok")
        tp_r3 = gw.ingest_media_event(
            ev_mismatch(
                kind="tool_proposal",
                response_id="resp-3",
                playback_gen=3,
                call_id="f12-mm-call-r3",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:update:r3",
                    "deadline_ms": 5000,
                },
            )
        )
        self.assertEqual(tp_r3["status"], "ok")
        self.assertTrue(tp_r3["dispatched"])
        self.assertEqual(len(calls), 1)

    def test_named_playback_controls_rejected_in_idle_window_while_preserving_valid_and_unnamed_controls(self) -> None:
        # 1. Exact F13 sequence across all three named control kinds
        for control_kind in ("response_cancelled", "barge_in_truncated", "playback_flushed"):
            with self.subTest(control_kind=control_kind):
                gw, _calls = self._create_loopback_gateway()
                seq = 0

                def ev(**kw):
                    nonlocal seq
                    seq += 1
                    return make_event(
                        event_id=f"f13-{control_kind}-{seq}",
                        source_event_id=f"src-f13-{control_kind}-{seq}",
                        seq=seq,
                        **kw,
                    )

                gw.ingest_media_event(ev(kind="response_started", response_id="A", playback_gen=1))
                barge = gw.ingest_media_event(ev(kind="barge_in_truncated", response_id="A", playback_gen=1))
                self.assertEqual(barge["status"], "ok")
                self.assertEqual(barge["playback"]["playback_generation"], 2)

                slot = gw._sessions["sess-media-1"]
                cbs_before = len(gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"))
                input_epoch_before = slot.input_epoch

                idle_ctrl = gw.ingest_media_event(ev(kind=control_kind, response_id="x", playback_gen=2))
                self.assertEqual(idle_ctrl["status"], "diagnostic")
                self.assertEqual(idle_ctrl["code"], "stale_response_ignored")
                self.assertFalse(idle_ctrl["dispatched"])
                self.assertEqual(idle_ctrl["playback"]["playback_generation"], 2)
                self.assertEqual(slot.input_epoch, input_epoch_before)
                self.assertEqual(
                    len(gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")),
                    cbs_before,
                )
                self.assertFalse(slot.fence.is_response_cancelled("x"))

                # Following response B at gen=2 must succeed
                start_b = gw.ingest_media_event(ev(kind="response_started", response_id="B", playback_gen=2))
                self.assertEqual(start_b["status"], "ok")
                self.assertEqual(start_b["playback"]["playback_generation"], 2)
                self.assertEqual(start_b["playback"]["outcome"], "playing")

                # Contrast: legitimate named cancellation of active B at gen=2 advances to gen=3 & emits callback
                cancel_b = gw.ingest_media_event(ev(kind="response_cancelled", response_id="B", playback_gen=2))
                self.assertEqual(cancel_b["status"], "ok")
                self.assertEqual(cancel_b["playback"]["playback_generation"], 3)
                self.assertEqual(slot.input_epoch, input_epoch_before + 1)
                self.assertEqual(
                    len(gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")),
                    cbs_before + 1,
                )

                # Fresh gateway: rejected idle control for "x" must not pre-poison "x"
                gw_x, _ = self._create_loopback_gateway()
                seq_x = 0

                def ev_x(**kw):
                    nonlocal seq_x
                    seq_x += 1
                    return make_event(
                        event_id=f"f13x-{control_kind}-{seq_x}",
                        source_event_id=f"src-f13x-{control_kind}-{seq_x}",
                        seq=seq_x,
                        **kw,
                    )

                gw_x.ingest_media_event(ev_x(kind="response_started", response_id="A", playback_gen=1))
                gw_x.ingest_media_event(ev_x(kind="barge_in_truncated", response_id="A", playback_gen=1))
                rej_x = gw_x.ingest_media_event(ev_x(kind=control_kind, response_id="x", playback_gen=2))
                self.assertEqual(rej_x["status"], "diagnostic")
                self.assertEqual(rej_x["code"], "stale_response_ignored")
                start_x = gw_x.ingest_media_event(ev_x(kind="response_started", response_id="x", playback_gen=2))
                self.assertEqual(start_x["status"], "ok")
                self.assertEqual(start_x["playback"]["playback_generation"], 2)

        # 2. Idle-window named flow/lifecycle events rejected without setting xoff_paused
        gw_idle, _ = self._create_loopback_gateway()
        seq_i = 0

        def ev_i(**kw):
            nonlocal seq_i
            seq_i += 1
            return make_event(event_id=f"f13-idle-{seq_i}", source_event_id=f"src-f13-idle-{seq_i}", seq=seq_i, **kw)

        gw_idle.ingest_media_event(ev_i(kind="response_started", response_id="A", playback_gen=1))
        gw_idle.ingest_media_event(ev_i(kind="barge_in_truncated", response_id="A", playback_gen=1))
        for kind in ("media_xoff", "media_xon", "audio_output_done", "response_terminal"):
            with self.subTest(idle_kind=kind):
                res = gw_idle.ingest_media_event(ev_i(kind=kind, response_id="x", playback_gen=2))
                self.assertEqual(res["status"], "diagnostic")
                self.assertEqual(res["code"], "stale_response_ignored")
                self.assertFalse(res["dispatched"])
                self.assertFalse(gw_idle._sessions["sess-media-1"].fence.xoff_paused)

        # 3. Unnamed (response_id=None) transport/session control semantics preserved
        gw_u, _ = self._create_loopback_gateway()
        seq_u = 0

        def ev_u(**kw):
            nonlocal seq_u
            seq_u += 1
            return make_event(event_id=f"f13-un-{seq_u}", source_event_id=f"src-f13-un-{seq_u}", seq=seq_u, **kw)

        gw_u.ingest_media_event(ev_u(kind="response_started", response_id="A", playback_gen=1))
        cbs_u0 = len(gw_u.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"))
        barge_u = gw_u.ingest_media_event(ev_u(kind="barge_in_truncated", response_id=None, playback_gen=1))
        self.assertEqual(barge_u["status"], "ok")
        self.assertEqual(barge_u["playback"]["playback_generation"], 2)
        self.assertTrue(gw_u._sessions["sess-media-1"].fence.is_response_cancelled("A"))
        cbs_u1 = len(gw_u.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"))
        self.assertEqual(cbs_u1, cbs_u0 + 1)

        flush_u = gw_u.ingest_media_event(ev_u(kind="playback_flushed", response_id=None, playback_gen=2))
        self.assertEqual(flush_u["status"], "ok")
        self.assertEqual(flush_u["playback"]["playback_generation"], 3)
        cbs_u2 = len(gw_u.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"))
        self.assertEqual(cbs_u2, cbs_u1 + 1)

        stale_u = gw_u.ingest_media_event(ev_u(kind="response_cancelled", response_id=None, playback_gen=2))
        self.assertEqual(stale_u["status"], "diagnostic")
        self.assertEqual(stale_u["code"], "stale_response_ignored")
        self.assertEqual(stale_u["playback"]["playback_generation"], 3)
        self.assertEqual(
            len(gw_u.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")),
            cbs_u2,
        )

    def test_playback_confirmation_and_queue_isolated_per_response_and_overlapping_switch_rejected(self) -> None:
        # 1. F14a exact sequence + legitimate B2 confirmation bounded by B2's own sent audio
        gw_a, _ = self._create_loopback_gateway()
        seq_a = 0

        def ev_a(**kw):
            nonlocal seq_a
            seq_a += 1
            return make_event(event_id=f"f14a-{seq_a}", source_event_id=f"src-f14a-{seq_a}", seq=seq_a, **kw)

        gw_a.ingest_media_event(ev_a(kind="response_started", response_id="A", playback_gen=1))
        gw_a.ingest_media_event(ev_a(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20}))
        gw_a.ingest_media_event(ev_a(kind="barge_in_truncated", response_id="A", playback_gen=1))
        start_b2 = gw_a.ingest_media_event(ev_a(kind="response_started", response_id="B", playback_gen=2))
        self.assertEqual(start_b2["status"], "ok")
        self.assertEqual(start_b2["playback"]["generated_audio_ms"], 20)
        self.assertEqual(start_b2["playback"]["sent_audio_ms"], 20)
        self.assertEqual(start_b2["playback"]["queued_audio_ms"], 0)
        self.assertIsNone(start_b2["playback"]["confirmed_audio_ms"])
        self.assertEqual(start_b2["playback"]["outcome"], "playing")

        with self.assertRaises(MediaContractError) as ctx:
            gw_a.ingest_media_event(
                ev_a(kind="playback_confirmed", response_id="B", playback_gen=2, payload={"confirmed_audio_ms": 20})
            )
        self.assertEqual(ctx.exception.code, "PLAYBACK_CURSOR_INVALID")
        snap = gw_a.get_playback_timing(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        self.assertEqual(snap["outcome"], "playing")
        self.assertIsNone(snap["confirmed_audio_ms"])

        # Send 20ms for B2; session total is 40ms, but B2 can only confirm up to 20ms
        out_b2 = gw_a.ingest_media_event(
            ev_a(kind="audio_output", response_id="B", playback_gen=2, payload={"duration_ms": 20})
        )
        self.assertEqual(out_b2["disposition"], "sent")
        self.assertEqual(out_b2["playback"]["generated_audio_ms"], 40)
        self.assertEqual(out_b2["playback"]["sent_audio_ms"], 40)

        with self.assertRaises(MediaContractError) as ctx:
            gw_a.ingest_media_event(
                ev_a(kind="playback_confirmed", response_id="B", playback_gen=2, payload={"confirmed_audio_ms": 30})
            )
        self.assertEqual(ctx.exception.code, "PLAYBACK_CURSOR_INVALID")

        ok_b2 = gw_a.ingest_media_event(
            ev_a(kind="playback_confirmed", response_id="B", playback_gen=2, payload={"confirmed_audio_ms": 20})
        )
        self.assertEqual(ok_b2["status"], "ok")
        self.assertEqual(ok_b2["playback"]["outcome"], "completed")
        self.assertEqual(ok_b2["playback"]["confirmed_audio_ms"], 20)
        self.assertEqual(ok_b2["playback"]["sent_audio_ms"], 40)

        # 2. F14b exact sequence: overlapping response_started B1 while A1 has queued audio is rejected
        gw_b, _ = self._create_loopback_gateway()
        seq_b = 0

        def ev_b(**kw):
            nonlocal seq_b
            seq_b += 1
            return make_event(event_id=f"f14b-{seq_b}", source_event_id=f"src-f14b-{seq_b}", seq=seq_b, **kw)

        gw_b.ingest_media_event(ev_b(kind="response_started", response_id="A", playback_gen=1))
        gw_b.ingest_media_event(ev_b(kind="media_xoff", response_id="A", playback_gen=1))
        gw_b.ingest_media_event(ev_b(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20}))

        overlap_b1 = gw_b.ingest_media_event(ev_b(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(overlap_b1["status"], "diagnostic")
        self.assertEqual(overlap_b1["code"], "stale_response_ignored")
        self.assertEqual(gw_b._sessions["sess-media-1"].fence.active_response_id, "A")
        self.assertEqual(overlap_b1["playback"]["queued_audio_ms"], 20)
        self.assertEqual(overlap_b1["playback"]["sent_audio_ms"], 0)

        xon_b1 = gw_b.ingest_media_event(ev_b(kind="media_xon", response_id="B", playback_gen=1))
        self.assertEqual(xon_b1["status"], "diagnostic")
        self.assertEqual(xon_b1["code"], "stale_response_ignored")
        self.assertEqual(xon_b1["playback"]["queued_audio_ms"], 20)
        self.assertEqual(xon_b1["playback"]["sent_audio_ms"], 0)

        conf_b1 = gw_b.ingest_media_event(
            ev_b(kind="playback_confirmed", response_id="B", playback_gen=1, payload={"confirmed_audio_ms": 20})
        )
        self.assertEqual(conf_b1["status"], "diagnostic")
        self.assertEqual(conf_b1["code"], "stale_response_ignored")
        self.assertEqual(conf_b1["playback"]["outcome"], "playing")
        self.assertIsNone(conf_b1["playback"]["confirmed_audio_ms"])

        # Contrast 1: A1 legitimately completes, then B1 starts in same gen=1 cleanly
        xon_a1 = gw_b.ingest_media_event(ev_b(kind="media_xon", response_id="A", playback_gen=1))
        self.assertEqual(xon_a1["status"], "ok")
        self.assertEqual(xon_a1["flushed_sent_ms"], 20)
        self.assertEqual(xon_a1["playback"]["sent_audio_ms"], 20)
        self.assertEqual(xon_a1["playback"]["queued_audio_ms"], 0)

        conf_a1 = gw_b.ingest_media_event(
            ev_b(kind="playback_confirmed", response_id="A", playback_gen=1, payload={"confirmed_audio_ms": 20})
        )
        self.assertEqual(conf_a1["status"], "ok")
        self.assertEqual(conf_a1["playback"]["outcome"], "completed")
        self.assertEqual(conf_a1["playback"]["confirmed_audio_ms"], 20)

        start_b1 = gw_b.ingest_media_event(ev_b(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(start_b1["status"], "ok")
        self.assertEqual(start_b1["playback"]["outcome"], "playing")
        self.assertIsNone(start_b1["playback"]["confirmed_audio_ms"])
        self.assertEqual(start_b1["playback"]["sent_audio_ms"], 20)

        with self.assertRaises(MediaContractError) as ctx:
            gw_b.ingest_media_event(
                ev_b(kind="playback_confirmed", response_id="B", playback_gen=1, payload={"confirmed_audio_ms": 20})
            )
        self.assertEqual(ctx.exception.code, "PLAYBACK_CURSOR_INVALID")

        out_b1 = gw_b.ingest_media_event(
            ev_b(kind="audio_output", response_id="B", playback_gen=1, payload={"duration_ms": 15})
        )
        self.assertEqual(out_b1["disposition"], "sent")
        self.assertEqual(out_b1["playback"]["sent_audio_ms"], 35)

        with self.assertRaises(MediaContractError) as ctx:
            gw_b.ingest_media_event(
                ev_b(kind="playback_confirmed", response_id="B", playback_gen=1, payload={"confirmed_audio_ms": 20})
            )
        self.assertEqual(ctx.exception.code, "PLAYBACK_CURSOR_INVALID")

        ok_b1 = gw_b.ingest_media_event(
            ev_b(kind="playback_confirmed", response_id="B", playback_gen=1, payload={"confirmed_audio_ms": 15})
        )
        self.assertEqual(ok_b1["status"], "ok")
        self.assertEqual(ok_b1["playback"]["outcome"], "completed")
        self.assertEqual(ok_b1["playback"]["confirmed_audio_ms"], 15)
        self.assertEqual(ok_b1["playback"]["sent_audio_ms"], 35)

        # Contrast 2: after barge-in with XOFF queue, next gen response starts unpaused and confirms cleanly
        gw_c, _ = self._create_loopback_gateway()
        seq_c = 0

        def ev_c(**kw):
            nonlocal seq_c
            seq_c += 1
            return make_event(event_id=f"f14c-{seq_c}", source_event_id=f"src-f14c-{seq_c}", seq=seq_c, **kw)

        gw_c.ingest_media_event(ev_c(kind="response_started", response_id="A", playback_gen=1))
        gw_c.ingest_media_event(ev_c(kind="media_xoff", response_id="A", playback_gen=1))
        gw_c.ingest_media_event(ev_c(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20}))
        barge_c = gw_c.ingest_media_event(ev_c(kind="barge_in_truncated", response_id="A", playback_gen=1))
        self.assertEqual(barge_c["flush"]["discarded_queued_audio_ms"], 20)
        self.assertFalse(gw_c._sessions["sess-media-1"].fence.xoff_paused)

        gw_c.ingest_media_event(ev_c(kind="response_started", response_id="B", playback_gen=2))
        out_c = gw_c.ingest_media_event(
            ev_c(kind="audio_output", response_id="B", playback_gen=2, payload={"duration_ms": 20})
        )
        self.assertEqual(out_c["disposition"], "sent")
        ok_c = gw_c.ingest_media_event(
            ev_c(kind="playback_confirmed", response_id="B", playback_gen=2, payload={"confirmed_audio_ms": 20})
        )
        self.assertEqual(ok_c["status"], "ok")
        self.assertEqual(ok_c["playback"]["outcome"], "completed")
        self.assertEqual(ok_c["playback"]["confirmed_audio_ms"], 20)

    def test_response_terminal_and_audio_output_done_fence_late_chunks_and_allow_zero_audio_next_response(self) -> None:
        # 1. F15a exact sequence: late audio_output after playback_confirmed + response_terminal
        gw_a, _ = self._create_loopback_gateway()
        seq_a = 0

        def ev_a(**kw):
            nonlocal seq_a
            seq_a += 1
            return make_event(event_id=f"f15a-{seq_a}", source_event_id=f"src-f15a-{seq_a}", seq=seq_a, **kw)

        gw_a.ingest_media_event(ev_a(kind="response_started", response_id="A", playback_gen=1))
        out_a = gw_a.ingest_media_event(
            ev_a(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(out_a["disposition"], "sent")
        conf_a = gw_a.ingest_media_event(
            ev_a(kind="playback_confirmed", response_id="A", playback_gen=1, payload={"confirmed_audio_ms": 20})
        )
        self.assertEqual(conf_a["status"], "ok")
        self.assertEqual(conf_a["playback"]["outcome"], "completed")
        self.assertEqual(conf_a["playback"]["confirmed_audio_ms"], 20)

        term_a = gw_a.ingest_media_event(ev_a(kind="response_terminal", response_id="A", playback_gen=1))
        self.assertEqual(term_a["status"], "ok")
        self.assertEqual(term_a["playback"]["outcome"], "completed")
        self.assertEqual(term_a["playback"]["confirmed_audio_ms"], 20)

        late_a = gw_a.ingest_media_event(
            ev_a(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(late_a["status"], "diagnostic")
        self.assertEqual(late_a["code"], "stale_response_ignored")
        self.assertEqual(late_a["disposition"], "fenced")
        self.assertEqual(late_a["playback"]["outcome"], "completed")
        self.assertEqual(late_a["playback"]["generated_audio_ms"], 20)
        self.assertEqual(late_a["playback"]["sent_audio_ms"], 20)
        self.assertEqual(late_a["playback"]["queued_audio_ms"], 0)
        self.assertEqual(late_a["playback"]["playback_sequence"], 1)
        self.assertEqual(late_a["playback"]["confirmed_audio_ms"], 20)

        start_b = gw_a.ingest_media_event(ev_a(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(start_b["status"], "ok")
        self.assertEqual(start_b["playback"]["outcome"], "playing")
        self.assertIsNone(start_b["playback"]["confirmed_audio_ms"])
        out_b = gw_a.ingest_media_event(
            ev_a(kind="audio_output", response_id="B", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(out_b["status"], "ok")
        self.assertEqual(out_b["disposition"], "sent")
        self.assertEqual(out_b["playback"]["generated_audio_ms"], 40)
        self.assertEqual(out_b["playback"]["sent_audio_ms"], 40)

        # 2. F15b exact zero-audio sequence: terminal closes A without fabricating confirmed_audio_ms
        gw_z, _ = self._create_loopback_gateway()
        seq_z = 0

        def ev_z(**kw):
            nonlocal seq_z
            seq_z += 1
            return make_event(event_id=f"f15z-{seq_z}", source_event_id=f"src-f15z-{seq_z}", seq=seq_z, **kw)

        gw_z.ingest_media_event(ev_z(kind="response_started", response_id="A", playback_gen=1))
        term_z = gw_z.ingest_media_event(ev_z(kind="response_terminal", response_id="A", playback_gen=1))
        self.assertEqual(term_z["status"], "ok")
        self.assertEqual(term_z["playback"]["outcome"], "idle")
        self.assertIsNone(term_z["playback"]["confirmed_audio_ms"])

        late_z = gw_z.ingest_media_event(
            ev_z(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(late_z["status"], "diagnostic")
        self.assertEqual(late_z["code"], "stale_response_ignored")
        self.assertEqual(late_z["disposition"], "fenced")
        self.assertEqual(late_z["playback"]["generated_audio_ms"], 0)
        self.assertEqual(late_z["playback"]["sent_audio_ms"], 0)
        self.assertEqual(late_z["playback"]["queued_audio_ms"], 0)
        self.assertEqual(late_z["playback"]["outcome"], "idle")
        self.assertIsNone(late_z["playback"]["confirmed_audio_ms"])

        dup_term_z = gw_z.ingest_media_event(ev_z(kind="response_terminal", response_id="A", playback_gen=1))
        self.assertEqual(dup_term_z["status"], "diagnostic")
        self.assertEqual(dup_term_z["code"], "stale_response_ignored")
        restart_z = gw_z.ingest_media_event(ev_z(kind="response_started", response_id="A", playback_gen=1))
        self.assertEqual(restart_z["status"], "diagnostic")
        self.assertEqual(restart_z["code"], "stale_response_ignored")

        start_bz = gw_z.ingest_media_event(ev_z(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(start_bz["status"], "ok")
        self.assertEqual(start_bz["playback"]["outcome"], "playing")
        self.assertIsNone(start_bz["playback"]["confirmed_audio_ms"])
        out_bz = gw_z.ingest_media_event(
            ev_z(kind="audio_output", response_id="B", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(out_bz["status"], "ok")
        self.assertEqual(out_bz["disposition"], "sent")

        # Zero-audio A paused with media_xoff before response_terminal must not leave B paused
        gw_zx, _ = self._create_loopback_gateway()
        seq_zx = 0

        def ev_zx(**kw):
            nonlocal seq_zx
            seq_zx += 1
            return make_event(event_id=f"f15zx-{seq_zx}", source_event_id=f"src-f15zx-{seq_zx}", seq=seq_zx, **kw)

        gw_zx.ingest_media_event(ev_zx(kind="response_started", response_id="A", playback_gen=1))
        gw_zx.ingest_media_event(ev_zx(kind="media_xoff", response_id="A", playback_gen=1))
        term_zx = gw_zx.ingest_media_event(ev_zx(kind="response_terminal", response_id="A", playback_gen=1))
        self.assertEqual(term_zx["playback"]["outcome"], "idle")
        self.assertIsNone(term_zx["playback"]["confirmed_audio_ms"])
        self.assertFalse(gw_zx._sessions["sess-media-1"].fence.xoff_paused)
        gw_zx.ingest_media_event(ev_zx(kind="response_started", response_id="B", playback_gen=1))
        out_bzx = gw_zx.ingest_media_event(
            ev_zx(kind="audio_output", response_id="B", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(out_bzx["disposition"], "sent")

        # 3. Queued drain + audio_output_done + response_terminal + late legitimate playback_confirmed
        gw_q, _ = self._create_loopback_gateway()
        seq_q = 0

        def ev_q(**kw):
            nonlocal seq_q
            seq_q += 1
            return make_event(event_id=f"f15q-{seq_q}", source_event_id=f"src-f15q-{seq_q}", seq=seq_q, **kw)

        gw_q.ingest_media_event(ev_q(kind="response_started", response_id="A", playback_gen=1))
        gw_q.ingest_media_event(ev_q(kind="media_xoff", response_id="A", playback_gen=1))
        q_out = gw_q.ingest_media_event(
            ev_q(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(q_out["disposition"], "queued")
        done_q = gw_q.ingest_media_event(ev_q(kind="audio_output_done", response_id="A", playback_gen=1))
        self.assertEqual(done_q["status"], "ok")
        late_q1 = gw_q.ingest_media_event(
            ev_q(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(late_q1["disposition"], "fenced")
        self.assertEqual(late_q1["playback"]["queued_audio_ms"], 20)
        self.assertEqual(late_q1["playback"]["generated_audio_ms"], 20)

        term_q = gw_q.ingest_media_event(ev_q(kind="response_terminal", response_id="A", playback_gen=1))
        self.assertEqual(term_q["status"], "ok")
        self.assertEqual(term_q["playback"]["outcome"], "playing")
        self.assertIsNone(term_q["playback"]["confirmed_audio_ms"])
        premature_bq1 = gw_q.ingest_media_event(ev_q(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(premature_bq1["status"], "diagnostic")
        self.assertEqual(premature_bq1["code"], "stale_response_ignored")

        xon_q = gw_q.ingest_media_event(ev_q(kind="media_xon", response_id="A", playback_gen=1))
        self.assertEqual(xon_q["status"], "ok")
        self.assertEqual(xon_q["flushed_sent_ms"], 20)
        self.assertEqual(xon_q["playback"]["sent_audio_ms"], 20)
        self.assertEqual(xon_q["playback"]["queued_audio_ms"], 0)
        premature_bq2 = gw_q.ingest_media_event(ev_q(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(premature_bq2["code"], "stale_response_ignored")
        late_q2 = gw_q.ingest_media_event(
            ev_q(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(late_q2["disposition"], "fenced")
        self.assertEqual(late_q2["playback"]["sent_audio_ms"], 20)

        conf_q = gw_q.ingest_media_event(
            ev_q(kind="playback_confirmed", response_id="A", playback_gen=1, payload={"confirmed_audio_ms": 20})
        )
        self.assertEqual(conf_q["status"], "ok")
        self.assertEqual(conf_q["playback"]["outcome"], "completed")
        self.assertEqual(conf_q["playback"]["confirmed_audio_ms"], 20)
        start_bq = gw_q.ingest_media_event(ev_q(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(start_bq["status"], "ok")
        out_bq = gw_q.ingest_media_event(
            ev_q(kind="audio_output", response_id="B", playback_gen=1, payload={"duration_ms": 15})
        )
        self.assertEqual(out_bq["disposition"], "sent")
        self.assertEqual(out_bq["playback"]["sent_audio_ms"], 35)

        # 4. Late legitimate playback_confirmed after response_terminal (without XOFF)
        gw_l, _ = self._create_loopback_gateway()
        seq_l = 0

        def ev_l(**kw):
            nonlocal seq_l
            seq_l += 1
            return make_event(event_id=f"f15l-{seq_l}", source_event_id=f"src-f15l-{seq_l}", seq=seq_l, **kw)

        gw_l.ingest_media_event(ev_l(kind="response_started", response_id="A", playback_gen=1))
        gw_l.ingest_media_event(
            ev_l(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        term_l = gw_l.ingest_media_event(ev_l(kind="response_terminal", response_id="A", playback_gen=1))
        self.assertEqual(term_l["status"], "ok")
        self.assertEqual(term_l["playback"]["outcome"], "playing")
        self.assertIsNone(term_l["playback"]["confirmed_audio_ms"])
        late_l = gw_l.ingest_media_event(
            ev_l(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(late_l["disposition"], "fenced")
        self.assertEqual(late_l["playback"]["sent_audio_ms"], 20)
        premature_bl = gw_l.ingest_media_event(ev_l(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(premature_bl["code"], "stale_response_ignored")
        conf_l = gw_l.ingest_media_event(
            ev_l(kind="playback_confirmed", response_id="A", playback_gen=1, payload={"confirmed_audio_ms": 20})
        )
        self.assertEqual(conf_l["status"], "ok")
        self.assertEqual(conf_l["playback"]["outcome"], "completed")
        self.assertEqual(conf_l["playback"]["confirmed_audio_ms"], 20)
        start_bl = gw_l.ingest_media_event(ev_l(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(start_bl["status"], "ok")

        # 5. Zero-audio audio_output_done alone does not allow switching to B, and fences late chunks
        gw_d, _ = self._create_loopback_gateway()
        seq_d = 0

        def ev_d(**kw):
            nonlocal seq_d
            seq_d += 1
            return make_event(event_id=f"f15d-{seq_d}", source_event_id=f"src-f15d-{seq_d}", seq=seq_d, **kw)

        gw_d.ingest_media_event(ev_d(kind="response_started", response_id="A", playback_gen=1))
        done_d = gw_d.ingest_media_event(ev_d(kind="audio_output_done", response_id="A", playback_gen=1))
        self.assertEqual(done_d["status"], "ok")
        late_d = gw_d.ingest_media_event(
            ev_d(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        self.assertEqual(late_d["disposition"], "fenced")
        self.assertEqual(late_d["playback"]["generated_audio_ms"], 0)
        blocked_bd = gw_d.ingest_media_event(ev_d(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(blocked_bd["code"], "stale_response_ignored")
        term_d = gw_d.ingest_media_event(ev_d(kind="response_terminal", response_id="A", playback_gen=1))
        self.assertEqual(term_d["status"], "ok")
        self.assertEqual(term_d["playback"]["outcome"], "idle")
        self.assertIsNone(term_d["playback"]["confirmed_audio_ms"])
        start_bd = gw_d.ingest_media_event(ev_d(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(start_bd["status"], "ok")

        # 6. Zero/partial confirmation keeps outcome=playing and blocks switching until full confirmation
        gw_x, _ = self._create_loopback_gateway()
        seq_x = 0

        def ev_x(**kw):
            nonlocal seq_x
            seq_x += 1
            return make_event(event_id=f"f15x-{seq_x}", source_event_id=f"src-f15x-{seq_x}", seq=seq_x, **kw)

        gw_x.ingest_media_event(ev_x(kind="response_started", response_id="A", playback_gen=1))
        gw_x.ingest_media_event(ev_x(kind="media_xoff", response_id="A", playback_gen=1))
        gw_x.ingest_media_event(
            ev_x(kind="audio_output", response_id="A", playback_gen=1, payload={"duration_ms": 20})
        )
        conf_zero = gw_x.ingest_media_event(
            ev_x(kind="playback_confirmed", response_id="A", playback_gen=1, payload={"confirmed_audio_ms": 0})
        )
        self.assertEqual(conf_zero["status"], "ok")
        self.assertEqual(conf_zero["playback"]["outcome"], "playing")
        self.assertEqual(conf_zero["playback"]["confirmed_audio_ms"], 0)
        blocked_bx0 = gw_x.ingest_media_event(ev_x(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(blocked_bx0["status"], "diagnostic")
        self.assertEqual(blocked_bx0["code"], "stale_response_ignored")
        xon_x = gw_x.ingest_media_event(ev_x(kind="media_xon", response_id="A", playback_gen=1))
        self.assertEqual(xon_x["flushed_sent_ms"], 20)
        self.assertEqual(xon_x["playback"]["outcome"], "playing")
        blocked_bx = gw_x.ingest_media_event(ev_x(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(blocked_bx["code"], "stale_response_ignored")
        conf_20 = gw_x.ingest_media_event(
            ev_x(kind="playback_confirmed", response_id="A", playback_gen=1, payload={"confirmed_audio_ms": 20})
        )
        self.assertEqual(conf_20["playback"]["outcome"], "completed")
        start_bx = gw_x.ingest_media_event(ev_x(kind="response_started", response_id="B", playback_gen=1))
        self.assertEqual(start_bx["status"], "ok")

    def test_tool_call_id_bound_on_reuse_and_in_flight_rejects_key_swap_and_preserves_receipt(self) -> None:
        # 1. F16 exact sequence: (a, media:update:1) -> (b, media:update:1) -> (b, media:update:2)
        def prop(seq: int, call_id: str, bkey: str, *, response_id: str = "A", gen: int = 1, playback_gen: int = 1, deadline_ms: int = 5000, party_size: int = 2, tag: str = "f16"):
            return make_event(
                event_id=f"{tag}-{seq}",
                source_event_id=f"src-{tag}-{seq}",
                seq=seq,
                kind="tool_proposal",
                response_id=response_id,
                call_id=call_id,
                gen=gen,
                playback_gen=playback_gen,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": party_size},
                    "business_operation_key": bkey,
                    "deadline_ms": deadline_ms,
                },
            )

        r1 = self.gw.ingest_media_event(prop(1, "a", "media:update:1"))
        self.assertEqual(r1["status"], "ok")
        self.assertTrue(r1["dispatched"])
        self.assertEqual(r1["result"]["correlation_ref"], "a")
        op1 = r1["result"]["operation_ref"]
        self.assertEqual(self.exec_count, 1)

        r2 = self.gw.ingest_media_event(prop(2, "b", "media:update:1"))
        self.assertEqual(r2["status"], "reused")
        self.assertFalse(r2["dispatched"])
        self.assertEqual(r2["call_id"], "b")
        self.assertEqual(r2["original_correlation_ref"], "a")
        self.assertEqual(r2["result"]["correlation_ref"], "b")
        self.assertEqual(r2["result"]["operation_ref"], op1)
        validate_boundary_payload(r2["result"])
        rec1 = self.gw.get_operation_receipt(tenant_id=TENANT, catalog_id=CAT, operation_ref=op1)
        self.assertEqual(rec1.correlation_ref, "a")
        self.assertEqual(self.exec_count, 1)

        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(prop(3, "b", "media:update:2"))
        self.assertEqual(ctx.exception.code, "CALL_ID_CONFLICT")
        self.assertEqual(self.exec_count, 1)

        # Swapped key media:update:2 was NOT reserved/poisoned; fresh call_id "c" succeeds
        r4 = self.gw.ingest_media_event(prop(4, "c", "media:update:2"))
        self.assertEqual(r4["status"], "ok")
        self.assertTrue(r4["dispatched"])
        self.assertEqual(r4["result"]["correlation_ref"], "c")
        self.assertEqual(self.exec_count, 2)

        # 2. Key swap to an ALREADY existing key still raises CALL_ID_CONFLICT
        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(prop(5, "b", "media:update:2"))
        self.assertEqual(ctx.exception.code, "CALL_ID_CONFLICT")
        self.assertEqual(self.exec_count, 2)

        # 3. Same-key legal retries for both "b" and "a" keep working and preserve original receipt
        r6 = self.gw.ingest_media_event(prop(6, "b", "media:update:1"))
        self.assertEqual(r6["status"], "reused")
        self.assertEqual(r6["result"]["correlation_ref"], "b")
        self.assertEqual(r6["original_correlation_ref"], "a")
        self.assertEqual(r6["result"]["operation_ref"], op1)
        r7 = self.gw.ingest_media_event(prop(7, "a", "media:update:1"))
        self.assertEqual(r7["status"], "reused")
        self.assertEqual(r7["result"]["correlation_ref"], "a")
        self.assertEqual(r7["original_correlation_ref"], "a")
        self.assertEqual(r7["result"]["operation_ref"], op1)
        self.assertEqual(self.gw.get_operation_receipt(tenant_id=TENANT, catalog_id=CAT, operation_ref=op1).correlation_ref, "a")
        self.assertEqual(self.exec_count, 2)

        # 4. In-flight reentrancy binds call_id on in_flight and rejects key swap inside executor
        nested_results: list[dict] = []
        nested_conflicts: list[OperationConflictError] = []
        gw_inf = VoiceGatewayBoundary()
        exec_inf: list[str] = []

        def inf_executor(req: ToolExecutionRequest) -> ToolExecutionResult:
            exec_inf.append(req.trusted_context.provider_call_id)
            if len(exec_inf) == 1:
                nested_results.append(
                    gw_inf.ingest_media_event(prop(2, "b", "media:update:1", tag="f16i"))
                )
                nested_results.append(
                    gw_inf.ingest_media_event(prop(3, "b", "media:update:1", tag="f16i"))
                )
                try:
                    gw_inf.ingest_media_event(prop(4, "b", "media:update:2", tag="f16i"))
                except OperationConflictError as exc:
                    nested_conflicts.append(exc)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_inf_{len(exec_inf)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"party_size": req.arguments["party_size"]},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:inf:{len(exec_inf)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw_inf.register_catalog(
            CatalogRegistration(
                catalog_id=CAT,
                domain_namespace="synthetic.media",
                allowed_tenant_ids=(TENANT,),
                callback_endpoint_ref="cb://media/voice",
                recording_policy_namespace="rec.media",
                transfer_queue_namespace="queue.media",
                tools=(
                    ToolDefinition(
                        name="media.update_order",
                        description="Synthetic mutating tool",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("party_size",),
                    ),
                ),
                executor=inf_executor,
            )
        )
        g_inf = gw_inf.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            conversation_thread_id=str(UUID(int=304)),
            case_id=str(UUID(int=305)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
            now=T0,
        )
        gw_inf.connect_media(
            grant_token=g_inf.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            media_start_payload={
                "connection_id": "conn-m1",
                "channel": "PJSIP/loopback-1",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )
        inf_r1 = gw_inf.ingest_media_event(prop(1, "a", "media:update:1", tag="f16i"))
        self.assertEqual(inf_r1["status"], "ok")
        self.assertTrue(inf_r1["dispatched"])
        self.assertEqual(exec_inf, ["a"])
        self.assertEqual(len(nested_results), 2)
        for nr in nested_results:
            self.assertEqual(nr["status"], "in_flight")
            self.assertEqual(nr["code"], "operation_in_flight")
            self.assertFalse(nr["dispatched"])
            self.assertEqual(nr["call_id"], "b")
            self.assertEqual(nr["original_correlation_ref"], "a")
            self.assertEqual(nr["result"]["correlation_ref"], "b")
            validate_boundary_payload(nr["result"])
        self.assertEqual(len(nested_conflicts), 1)
        self.assertEqual(nested_conflicts[0].code, "CALL_ID_CONFLICT")
        inf_rec = gw_inf.get_operation_receipt(tenant_id=TENANT, catalog_id=CAT, operation_ref="op_inf_1")
        self.assertEqual(inf_rec.correlation_ref, "a")

        inf_reuse = gw_inf.ingest_media_event(prop(5, "b", "media:update:1", tag="f16i"))
        self.assertEqual(inf_reuse["status"], "reused")
        self.assertEqual(inf_reuse["result"]["correlation_ref"], "b")
        self.assertEqual(inf_reuse["original_correlation_ref"], "a")
        self.assertEqual(inf_reuse["result"]["operation_ref"], "op_inf_1")
        with self.assertRaises(OperationConflictError) as ctx:
            gw_inf.ingest_media_event(prop(6, "b", "media:update:2", tag="f16i"))
        self.assertEqual(ctx.exception.code, "CALL_ID_CONFLICT")
        inf_c = gw_inf.ingest_media_event(prop(7, "c", "media:update:2", tag="f16i"))
        self.assertTrue(inf_c["dispatched"])
        self.assertEqual(exec_inf, ["a", "c"])

        # 5. Invalid requests (deadline_ms, key format, whitespace call_id, payload conflict) do not occupy call_id
        with self.assertRaises(ValueError):
            self.gw.ingest_media_event(prop(8, "free-id", "media:update:free", deadline_ms=0))
        with self.assertRaises(ValueError):
            self.gw.ingest_media_event(prop(9, "free-id", "bad-key-no-colon"))
        with self.assertRaises(ValueError):
            self.gw.ingest_media_event(prop(10, "   ", "media:update:1"))
        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(prop(11, "free-id", "media:update:1", party_size=9))
        self.assertEqual(ctx.exception.code, "BUSINESS_KEY_CONFLICT")
        r_free = self.gw.ingest_media_event(prop(12, "free-id", "media:update:free"))
        self.assertEqual(r_free["status"], "ok")
        self.assertTrue(r_free["dispatched"])
        self.assertEqual(self.exec_count, 3)

        # 6. Cross-playback-generation (same connection_generation=1) remains bound;
        # cross-connection-generation (reconnect -> gen=2) is isolated
        self.gw.ingest_media_event(make_event(event_id="f16-start-a", seq=13, kind="response_started", response_id="A"))
        self.gw.ingest_media_event(make_event(event_id="f16-barge-a", seq=14, kind="barge_in_truncated", response_id="A"))
        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(prop(15, "b", "media:update:3", response_id="B", gen=1, playback_gen=2))
        self.assertEqual(ctx.exception.code, "CALL_ID_CONFLICT")
        self.assertEqual(self.exec_count, 3)

        self.gw.disconnect_session(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0)
        reconn = self.gw.reconnect_session(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0 + timedelta(seconds=5)
        )
        self.assertEqual(reconn.connection_generation, 2)
        r_gen2 = self.gw.ingest_media_event(prop(16, "b", "media:update:gen2", response_id="B", gen=2, playback_gen=2))
        self.assertEqual(r_gen2["status"], "ok")
        self.assertTrue(r_gen2["dispatched"])
        self.assertEqual(r_gen2["result"]["correlation_ref"], "b")
        self.assertEqual(self.exec_count, 4)

        r_gen2_reuse = self.gw.ingest_media_event(prop(17, "b2", "media:update:1", response_id="B", gen=2, playback_gen=2))
        self.assertEqual(r_gen2_reuse["status"], "reused")
        self.assertEqual(r_gen2_reuse["result"]["correlation_ref"], "b2")
        self.assertEqual(r_gen2_reuse["original_correlation_ref"], "a")
        self.assertEqual(r_gen2_reuse["result"]["source_connection_generation"], 1)
        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(prop(18, "b2", "media:update:gen2-swap", response_id="B", gen=2, playback_gen=2))
        self.assertEqual(ctx.exception.code, "CALL_ID_CONFLICT")
        self.assertEqual(self.exec_count, 4)

    def test_tool_proposal_only_falls_back_on_none_and_rejects_invalid_ids_before_binding(self) -> None:
        def make_prop(
            seq: int,
            *,
            call_id,
            response_id,
            bkey: str,
            item_id="valid-item",
            tag: str = "f17",
            party_size: int = 2,
        ) -> MediaEventEnvelope:
            body = {
                "tool_name": "media.update_order",
                "arguments": {"party_size": party_size},
                "business_operation_key": bkey,
            }
            return MediaEventEnvelope(
                event_version=MEDIA_EVENT_VERSION,
                event_id=f"{tag}-{seq}",
                source_event_id=f"src-{tag}-{seq}",
                sequence=seq,
                tenant_id=TENANT,
                catalog_id=CAT,
                voice_session_id="sess-media-1",
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                verification_tier=VerificationTier.CONTRACT_UNIT,
                connection_generation=1,
                owner_epoch=0,
                playback_generation=1,
                playback_sequence=0,
                response_id=response_id,
                item_id=item_id,
                call_id=call_id,
                kind="tool_proposal",
                occurred_at="2026-12-21T03:00:05Z",
                payload_hash=request_hash(body),
                payload=body,
            )

        # 1. Exact F17 Probe 1 (reused path): (a, A, 1) -> (b, "", 1) -> (b, B, 2)
        gw1, calls1 = self._create_loopback_gateway()
        r1 = gw1.ingest_media_event(make_prop(1, call_id="a", response_id="A", bkey="media:update:1", tag="f17p1"))
        self.assertEqual(r1["status"], "ok")
        self.assertTrue(r1["dispatched"])
        self.assertEqual(r1["result"]["correlation_ref"], "a")

        bad_reuse = make_prop(2, call_id="b", response_id="", bkey="media:update:1", tag="f17p1")
        with self.assertRaises(Exception):
            validate_media_event(bad_reuse.to_dict())
        with self.assertRaises(ValueError):
            gw1.ingest_media_event(bad_reuse)

        r3 = gw1.ingest_media_event(make_prop(3, call_id="b", response_id="B", bkey="media:update:2", tag="f17p1"))
        self.assertEqual(r3["status"], "ok")
        self.assertTrue(r3["dispatched"])
        self.assertEqual(r3["result"]["correlation_ref"], "b")
        self.assertEqual(calls1, ["a", "b"])

        # 2. Exact F17 Probe 2 (new key path): ("", A, 1) and ("", A, 2) rejected before dispatch
        gw2, calls2 = self._create_loopback_gateway()
        for seq_idx, n in enumerate((1, 2), start=1):
            bad_new = make_prop(seq_idx, call_id="", response_id="A", bkey=f"media:update:{n}", tag="f17p2")
            with self.assertRaises(Exception):
                validate_media_event(bad_new.to_dict())
            with self.assertRaises(ValueError):
                gw2.ingest_media_event(bad_new)
        self.assertEqual(calls2, [])
        ok_after = gw2.ingest_media_event(
            make_prop(3, call_id="valid-1", response_id="A", bkey="media:update:1", tag="f17p2")
        )
        self.assertEqual(ok_after["status"], "ok")
        self.assertTrue(ok_after["dispatched"])
        self.assertEqual(calls2, ["valid-1"])

        # 3. Whitespace and non-string raw values rejected for call_id/response_id/item_id without occupying IDs
        gw3, calls3 = self._create_loopback_gateway()
        seq3 = 0
        for bad_val in ("", "   ", "\t", 0, False, 123):
            for field_name in ("call_id", "response_id", "item_id"):
                seq3 += 1
                kwargs = {
                    "call_id": "retry-id",
                    "response_id": "A",
                    "item_id": "item-ok",
                    "bkey": "media:update:clean",
                    "tag": "f17bad",
                }
                kwargs[field_name] = bad_val
                ev_bad = make_prop(seq3, **kwargs)
                with self.subTest(field=field_name, bad_val=bad_val):
                    with self.assertRaises(Exception):
                        validate_media_event(ev_bad.to_dict())
                    with self.assertRaises(ValueError):
                        gw3.ingest_media_event(ev_bad)
        self.assertEqual(calls3, [])
        # Retrying with corrected values using the exact same call_id succeeds
        seq3 += 1
        retry_ok = gw3.ingest_media_event(
            make_prop(seq3, call_id="retry-id", response_id="A", bkey="media:update:clean", tag="f17bad")
        )
        self.assertEqual(retry_ok["status"], "ok")
        self.assertTrue(retry_ok["dispatched"])
        self.assertEqual(retry_ok["result"]["correlation_ref"], "retry-id")
        self.assertEqual(calls3, ["retry-id"])

        # 4. In-flight reentrancy: invalid reuse does not occupy call_id; legal None fallback returns in_flight
        gw_inf = VoiceGatewayBoundary()
        exec_inf: list[str] = []
        inf_errors: list[str] = []
        inf_valid_nested: list[dict] = []

        def inf_executor(req: ToolExecutionRequest) -> ToolExecutionResult:
            exec_inf.append(req.trusted_context.provider_call_id)
            if len(exec_inf) == 1:
                for bad_seq, cid, rid in [(2, "b", ""), (3, "", "A")]:
                    try:
                        gw_inf.ingest_media_event(
                            make_prop(bad_seq, call_id=cid, response_id=rid, bkey="media:update:1", tag="f17inf")
                        )
                    except ValueError as exc:
                        inf_errors.append(str(exc))
                ev_none_resp = make_prop(4, call_id="b2", response_id=None, bkey="media:update:1", tag="f17inf")
                validate_media_event(ev_none_resp.to_dict())
                inf_valid_nested.append(gw_inf.ingest_media_event(ev_none_resp))
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_f17_inf_{len(exec_inf)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"party_size": req.arguments["party_size"]},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:f17inf:{len(exec_inf)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw_inf.register_catalog(
            CatalogRegistration(
                catalog_id=CAT,
                domain_namespace="synthetic.media",
                allowed_tenant_ids=(TENANT,),
                callback_endpoint_ref="cb://media/voice",
                recording_policy_namespace="rec.media",
                transfer_queue_namespace="queue.media",
                tools=(
                    ToolDefinition(
                        name="media.update_order",
                        description="Synthetic mutating tool",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("party_size",),
                    ),
                ),
                executor=inf_executor,
            )
        )
        g_inf = gw_inf.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            conversation_thread_id=str(UUID(int=304)),
            case_id=str(UUID(int=305)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
            now=T0,
        )
        gw_inf.connect_media(
            grant_token=g_inf.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            media_start_payload={
                "connection_id": "conn-m1",
                "channel": "PJSIP/loopback-1",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )
        inf_first = gw_inf.ingest_media_event(
            make_prop(1, call_id="a", response_id="A", bkey="media:update:1", tag="f17inf")
        )
        self.assertEqual(inf_first["status"], "ok")
        self.assertEqual(len(inf_errors), 2)
        self.assertEqual(len(inf_valid_nested), 1)
        self.assertEqual(inf_valid_nested[0]["status"], "in_flight")
        self.assertFalse(inf_valid_nested[0]["dispatched"])
        self.assertEqual(inf_valid_nested[0]["call_id"], "b2")
        # "b" was not occupied by the rejected in-flight reuse attempt
        inf_b = gw_inf.ingest_media_event(
            make_prop(5, call_id="b", response_id="B", bkey="media:update:2", tag="f17inf")
        )
        self.assertEqual(inf_b["status"], "ok")
        self.assertTrue(inf_b["dispatched"])
        self.assertEqual(exec_inf, ["a", "b"])

        # 5. Legal None (null) fallback to event_id is preserved
        gw_null, calls_null = self._create_loopback_gateway()
        ev_null_call = make_prop(1, call_id=None, response_id="A", bkey="media:null:call", tag="f17null")
        validate_media_event(ev_null_call.to_dict())
        res_null_call = gw_null.ingest_media_event(ev_null_call)
        self.assertEqual(res_null_call["status"], "ok")
        self.assertTrue(res_null_call["dispatched"])
        self.assertEqual(res_null_call["result"]["correlation_ref"], "f17null-1")

        ev_null_resp = make_prop(2, call_id="c-null-resp", response_id=None, bkey="media:null:resp", tag="f17null")
        validate_media_event(ev_null_resp.to_dict())
        res_null_resp = gw_null.ingest_media_event(ev_null_resp)
        self.assertEqual(res_null_resp["status"], "ok")
        self.assertTrue(res_null_resp["dispatched"])
        self.assertEqual(res_null_resp["result"]["correlation_ref"], "c-null-resp")
        self.assertEqual(calls_null, ["f17null-1", "c-null-resp"])

        ev_null_reuse = make_prop(3, call_id=None, response_id=None, bkey="media:null:call", tag="f17null")
        validate_media_event(ev_null_reuse.to_dict())
        res_null_reuse = gw_null.ingest_media_event(ev_null_reuse)
        self.assertEqual(res_null_reuse["status"], "reused")
        self.assertFalse(res_null_reuse["dispatched"])
        self.assertEqual(res_null_reuse["call_id"], "f17null-3")
        self.assertEqual(res_null_reuse["original_correlation_ref"], "f17null-1")
        self.assertEqual(res_null_reuse["result"]["correlation_ref"], "f17null-3")

        # 6. Non-tool media event with empty or whitespace response_id is rejected
        for bad_rid in ("", "   "):
            ev_nt = make_event(
                event_id=f"f17nt-{len(bad_rid)}",
                seq=10 + len(bad_rid),
                kind="response_started",
                response_id=bad_rid,
            )
            with self.assertRaises(Exception):
                validate_media_event(ev_nt.to_dict())
            with self.assertRaises(ValueError):
                gw_null.ingest_media_event(ev_nt)

    def test_partial_playback_confirmation_preserves_progress_and_blocks_next_response_until_complete_or_cleared(self) -> None:
        def send_ev(gw: VoiceGatewayBoundary, seq: int, kind: str, response_id: str, *, playback_gen: int = 1, payload: dict | None = None, tag: str = "f18"):
            ev = make_event(
                event_id=f"{tag}-{seq}",
                source_event_id=f"src-{tag}-{seq}",
                seq=seq,
                kind=kind,
                response_id=response_id,
                playback_gen=playback_gen,
                payload=payload,
            )
            validate_media_event(ev.to_dict())
            return gw.ingest_media_event(ev)

        # 1. Exact F18 sequence: partial 20/40 keeps playing and blocks B; late full 40/40 completes and allows B
        gw_a, _ = self._create_loopback_gateway()
        send_ev(gw_a, 1, "response_started", "A", tag="f18a")
        send_ev(gw_a, 2, "audio_output", "A", payload={"duration_ms": 40}, tag="f18a")
        send_ev(gw_a, 3, "response_terminal", "A", tag="f18a")

        partial_a = send_ev(gw_a, 4, "playback_confirmed", "A", payload={"confirmed_audio_ms": 20}, tag="f18a")
        self.assertEqual(partial_a["status"], "ok")
        self.assertIsNone(partial_a["code"])
        self.assertEqual(partial_a["playback"]["outcome"], "playing")
        self.assertEqual(partial_a["playback"]["confirmed_audio_ms"], 20)

        blocked_b = send_ev(gw_a, 5, "response_started", "B", tag="f18a")
        self.assertEqual(blocked_b["status"], "diagnostic")
        self.assertEqual(blocked_b["code"], "stale_response_ignored")
        self.assertEqual(blocked_b["playback"]["outcome"], "playing")
        self.assertEqual(blocked_b["playback"]["confirmed_audio_ms"], 20)
        self.assertEqual(gw_a._sessions["sess-media-1"].fence.active_response_id, "A")

        full_a = send_ev(gw_a, 6, "playback_confirmed", "A", payload={"confirmed_audio_ms": 40}, tag="f18a")
        self.assertEqual(full_a["status"], "ok")
        self.assertIsNone(full_a["code"])
        self.assertEqual(full_a["playback"]["outcome"], "completed")
        self.assertEqual(full_a["playback"]["confirmed_audio_ms"], 40)

        start_b = send_ev(gw_a, 7, "response_started", "B", tag="f18a")
        self.assertEqual(start_b["status"], "ok")
        self.assertEqual(start_b["playback"]["outcome"], "playing")
        self.assertIsNone(start_b["playback"]["confirmed_audio_ms"])

        # 2. Zero / partial / monotonic / full cursor progression and regression rejection
        gw_m, _ = self._create_loopback_gateway()
        send_ev(gw_m, 1, "response_started", "A", tag="f18m")
        send_ev(gw_m, 2, "audio_output", "A", payload={"duration_ms": 40}, tag="f18m")

        c0 = send_ev(gw_m, 3, "playback_confirmed", "A", payload={"confirmed_audio_ms": 0}, tag="f18m")
        self.assertEqual(c0["status"], "ok")
        self.assertEqual(c0["playback"]["outcome"], "playing")
        self.assertEqual(c0["playback"]["confirmed_audio_ms"], 0)
        self.assertEqual(send_ev(gw_m, 4, "response_started", "B", tag="f18m")["code"], "stale_response_ignored")

        c20 = send_ev(gw_m, 5, "playback_confirmed", "A", payload={"confirmed_audio_ms": 20}, tag="f18m")
        self.assertEqual(c20["status"], "ok")
        self.assertEqual(c20["playback"]["outcome"], "playing")
        self.assertEqual(c20["playback"]["confirmed_audio_ms"], 20)
        self.assertEqual(send_ev(gw_m, 6, "response_started", "B", tag="f18m")["code"], "stale_response_ignored")

        reg10 = send_ev(gw_m, 7, "playback_confirmed", "A", payload={"confirmed_audio_ms": 10}, tag="f18m")
        self.assertEqual(reg10["status"], "diagnostic")
        self.assertEqual(reg10["code"], "stale_response_ignored")
        self.assertEqual(reg10["playback"]["outcome"], "playing")
        self.assertEqual(reg10["playback"]["confirmed_audio_ms"], 20)

        c40 = send_ev(gw_m, 8, "playback_confirmed", "A", payload={"confirmed_audio_ms": 40}, tag="f18m")
        self.assertEqual(c40["status"], "ok")
        self.assertEqual(c40["playback"]["outcome"], "completed")
        self.assertEqual(c40["playback"]["confirmed_audio_ms"], 40)

        reg20 = send_ev(gw_m, 9, "playback_confirmed", "A", payload={"confirmed_audio_ms": 20}, tag="f18m")
        self.assertEqual(reg20["status"], "diagnostic")
        self.assertEqual(reg20["code"], "stale_response_ignored")
        self.assertEqual(reg20["playback"]["outcome"], "completed")
        self.assertEqual(reg20["playback"]["confirmed_audio_ms"], 40)

        self.assertEqual(send_ev(gw_m, 10, "response_started", "B", tag="f18m")["status"], "ok")

        # 3. Zero-audio response confirmed at 0ms stays playing until response_terminal
        gw_z, _ = self._create_loopback_gateway()
        send_ev(gw_z, 1, "response_started", "A", tag="f18z")
        cz0 = send_ev(gw_z, 2, "playback_confirmed", "A", payload={"confirmed_audio_ms": 0}, tag="f18z")
        self.assertEqual(cz0["status"], "ok")
        self.assertEqual(cz0["playback"]["outcome"], "playing")
        self.assertEqual(cz0["playback"]["confirmed_audio_ms"], 0)
        self.assertEqual(send_ev(gw_z, 3, "response_started", "B", tag="f18z")["code"], "stale_response_ignored")
        term_z = send_ev(gw_z, 4, "response_terminal", "A", tag="f18z")
        self.assertEqual(term_z["status"], "ok")
        self.assertEqual(term_z["playback"]["outcome"], "completed")
        self.assertIsNone(gw_z._sessions["sess-media-1"].fence.active_response_id)
        self.assertEqual(send_ev(gw_z, 5, "response_started", "B", tag="f18z")["status"], "ok")

        # 4. Explicit interruption during partial confirmation clears A and preserves partial confirmed_audio_ms
        for ctrl_kind in ("barge_in_truncated", "response_cancelled", "playback_flushed"):
            with self.subTest(control_kind=ctrl_kind):
                gw_c, _ = self._create_loopback_gateway()
                send_ev(gw_c, 1, "response_started", "A", tag=f"f18c-{ctrl_kind}")
                send_ev(gw_c, 2, "audio_output", "A", payload={"duration_ms": 40}, tag=f"f18c-{ctrl_kind}")
                send_ev(gw_c, 3, "response_terminal", "A", tag=f"f18c-{ctrl_kind}")
                p_c = send_ev(
                    gw_c, 4, "playback_confirmed", "A", payload={"confirmed_audio_ms": 20}, tag=f"f18c-{ctrl_kind}"
                )
                self.assertEqual(p_c["playback"]["outcome"], "playing")
                self.assertEqual(p_c["playback"]["confirmed_audio_ms"], 20)
                self.assertEqual(
                    send_ev(gw_c, 5, "response_started", "B", playback_gen=1, tag=f"f18c-{ctrl_kind}")["code"],
                    "stale_response_ignored",
                )
                cleared = send_ev(gw_c, 6, ctrl_kind, "A", playback_gen=1, tag=f"f18c-{ctrl_kind}")
                self.assertEqual(cleared["status"], "ok")
                self.assertEqual(cleared["flush"]["confirmed_audio_ms"], 20)
                self.assertEqual(cleared["playback"]["playback_generation"], 2)
                self.assertEqual(cleared["playback"]["outcome"], "cleared")
                start_b2 = send_ev(gw_c, 7, "response_started", "B", playback_gen=2, tag=f"f18c-{ctrl_kind}")
                self.assertEqual(start_b2["status"], "ok")
                late_a1 = send_ev(
                    gw_c,
                    8,
                    "playback_confirmed",
                    "A",
                    playback_gen=1,
                    payload={"confirmed_audio_ms": 40},
                    tag=f"f18c-{ctrl_kind}",
                )
                late_a2 = send_ev(
                    gw_c,
                    9,
                    "playback_confirmed",
                    "A",
                    playback_gen=2,
                    payload={"confirmed_audio_ms": 40},
                    tag=f"f18c-{ctrl_kind}",
                )
                self.assertEqual(late_a1["code"], "stale_response_ignored")
                self.assertEqual(late_a2["code"], "stale_response_ignored")

        # 5. XOFF/XON partial playback: confirming sent 20ms while 20ms queued stays playing and blocks B
        gw_q, _ = self._create_loopback_gateway()
        send_ev(gw_q, 1, "response_started", "A", tag="f18q")
        send_ev(gw_q, 2, "audio_output", "A", payload={"duration_ms": 20}, tag="f18q")
        send_ev(gw_q, 3, "media_xoff", "A", tag="f18q")
        send_ev(gw_q, 4, "audio_output", "A", payload={"duration_ms": 20}, tag="f18q")
        p_q = send_ev(gw_q, 5, "playback_confirmed", "A", payload={"confirmed_audio_ms": 20}, tag="f18q")
        self.assertEqual(p_q["status"], "ok")
        self.assertEqual(p_q["playback"]["outcome"], "playing")
        self.assertEqual(p_q["playback"]["sent_audio_ms"], 20)
        self.assertEqual(p_q["playback"]["queued_audio_ms"], 20)
        self.assertEqual(p_q["playback"]["confirmed_audio_ms"], 20)
        self.assertEqual(send_ev(gw_q, 6, "response_started", "B", tag="f18q")["code"], "stale_response_ignored")

        xon_q = send_ev(gw_q, 7, "media_xon", "A", tag="f18q")
        self.assertEqual(xon_q["flushed_sent_ms"], 20)
        self.assertEqual(xon_q["playback"]["sent_audio_ms"], 40)
        self.assertEqual(xon_q["playback"]["queued_audio_ms"], 0)
        self.assertEqual(xon_q["playback"]["outcome"], "playing")
        self.assertEqual(xon_q["playback"]["confirmed_audio_ms"], 20)
        self.assertEqual(send_ev(gw_q, 8, "response_started", "B", tag="f18q")["code"], "stale_response_ignored")

        full_q = send_ev(gw_q, 9, "playback_confirmed", "A", payload={"confirmed_audio_ms": 40}, tag="f18q")
        self.assertEqual(full_q["status"], "ok")
        self.assertEqual(full_q["playback"]["outcome"], "completed")
        self.assertEqual(full_q["playback"]["confirmed_audio_ms"], 40)
        self.assertEqual(send_ev(gw_q, 10, "response_started", "B", tag="f18q")["status"], "ok")

    def test_handoff_side_effect_unified_with_write_gating_and_read_positive(self) -> None:
        """F19: HANDOFF shares PREPARE/MUTATE write gating and stable business_operation_key rules."""
        gw = VoiceGatewayBoundary()
        executed: list[tuple[str, str | None, int]] = []

        def executor(req: ToolExecutionRequest) -> ToolExecutionResult:
            executed.append(
                (
                    req.tool_name,
                    req.trusted_context.business_operation_key,
                    req.trusted_context.connection_generation,
                )
            )
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_f19_{len(executed)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"ok": True, "tool": req.tool_name},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:f19:{len(executed)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT,
                domain_namespace="synthetic.media",
                allowed_tenant_ids=(TENANT,),
                callback_endpoint_ref="cb://media/voice",
                recording_policy_namespace="rec.media",
                transfer_queue_namespace="queue.media",
                tools=(
                    ToolDefinition(
                        name="media.handoff",
                        description="transfer",
                        side_effect=ToolSideEffect.HANDOFF,
                        required_params=("queue",),
                    ),
                    ToolDefinition(
                        name="media.handoff_human_listed",
                        description="transfer listing HUMAN owner",
                        side_effect=ToolSideEffect.HANDOFF,
                        required_params=("queue",),
                        allowed_owners=(ControlOwner.AI, ControlOwner.HUMAN),
                    ),
                    ToolDefinition(
                        name="media.prepare_order",
                        description="prepare write",
                        side_effect=ToolSideEffect.PREPARE,
                        required_params=("ref",),
                    ),
                    ToolDefinition(
                        name="media.lookup_status",
                        description="read only",
                        side_effect=ToolSideEffect.READ,
                        required_params=("ref",),
                        allowed_owners=(ControlOwner.AI, ControlOwner.HUMAN),
                    ),
                ),
                executor=executor,
            )
        )
        grant = gw.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            conversation_thread_id=str(UUID(int=304)),
            case_id=str(UUID(int=305)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
            now=T0,
        )
        gw.connect_media(
            grant_token=grant.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            media_start_payload={
                "connection_id": "conn-m1",
                "channel": "PJSIP/loopback-1",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )

        # 1. Exact Codex F19 probe: HANDOFF without business_operation_key must never dispatch.
        for idx, (eid, cid) in enumerate((("e1", "c1"), ("e2", "c2")), start=1):
            ev = make_event(
                event_id=eid,
                seq=idx,
                kind="tool_proposal",
                call_id=cid,
                gen=1,
                payload={"tool_name": "media.handoff", "arguments": {"queue": "queue.media:desk"}},
            )
            validate_media_event(ev.to_dict())
            with self.assertRaises(OperationConflictError) as ctx:
                gw.ingest_media_event(ev)
            self.assertEqual(ctx.exception.code, "BUSINESS_KEY_REQUIRED")
        self.assertEqual(len(executed), 0)

        # PREPARE without key also requires business_operation_key.
        with self.assertRaises(OperationConflictError) as ctx:
            gw.ingest_media_event(
                make_event(
                    event_id="e-prep-nokey",
                    seq=3,
                    kind="tool_proposal",
                    call_id="c-prep-nokey",
                    gen=1,
                    payload={"tool_name": "media.prepare_order", "arguments": {"ref": "r-1"}},
                )
            )
        self.assertEqual(ctx.exception.code, "BUSINESS_KEY_REQUIRED")
        self.assertEqual(len(executed), 0)

        # 2. Pending transfer blocks HANDOFF (with and without key) and PREPARE.
        tr = gw.request_transfer(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            target_queue="queue.media:desk",
            now=T0 + timedelta(seconds=2),
        )
        self.assertEqual(tr.state, TransferState.REQUESTED)
        self.assertEqual(
            gw.get_session(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1").state,
            SessionState.TRANSFERRING,
        )

        e3 = make_event(
            event_id="e3",
            seq=4,
            kind="tool_proposal",
            call_id="c3",
            gen=1,
            payload={"tool_name": "media.handoff", "arguments": {"queue": "queue.media:desk"}},
        )
        e4 = make_event(
            event_id="e4",
            seq=5,
            kind="tool_proposal",
            call_id="c4",
            gen=1,
            payload={
                "tool_name": "media.handoff",
                "arguments": {"queue": "queue.media:desk"},
                "business_operation_key": "handoff:desk:0001",
            },
        )
        validate_media_event(e3.to_dict())
        validate_media_event(e4.to_dict())
        for ev in (e3, e4):
            res = gw.ingest_media_event(ev)
            self.assertEqual(res["status"], "rejected")
            self.assertFalse(res["dispatched"])
            self.assertEqual(res["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
            validate_boundary_payload(res["result"])

        prep_wait = gw.ingest_media_event(
            make_event(
                event_id="e-prep-wait",
                seq=6,
                kind="tool_proposal",
                call_id="c-prep-wait",
                gen=1,
                payload={
                    "tool_name": "media.prepare_order",
                    "arguments": {"ref": "r-1"},
                    "business_operation_key": "prepare:r1:0001",
                },
            )
        )
        self.assertEqual(prep_wait["status"], "rejected")
        self.assertFalse(prep_wait["dispatched"])
        self.assertEqual(prep_wait["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
        self.assertEqual(len(executed), 0)

        # 3. Disconnect + reconnect preserves TRANSFERRING wait; HANDOFF stays blocked while READ works.
        gw.disconnect_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            now=T0 + timedelta(seconds=3),
        )
        rec = gw.reconnect_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            now=T0 + timedelta(seconds=4),
        )
        self.assertEqual(rec.connection_generation, 2)
        self.assertEqual(rec.state, SessionState.TRANSFERRING)

        h_reconn = gw.ingest_media_event(
            make_event(
                event_id="e-h-reconn",
                seq=7,
                kind="tool_proposal",
                call_id="c-h-reconn",
                gen=2,
                payload={
                    "tool_name": "media.handoff",
                    "arguments": {"queue": "queue.media:desk"},
                    "business_operation_key": "handoff:desk:0001",
                },
            )
        )
        self.assertEqual(h_reconn["status"], "rejected")
        self.assertFalse(h_reconn["dispatched"])
        self.assertEqual(h_reconn["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")

        read_wait = gw.ingest_media_event(
            make_event(
                event_id="e-read-wait",
                seq=8,
                kind="tool_proposal",
                call_id="c-read-wait",
                gen=2,
                payload={"tool_name": "media.lookup_status", "arguments": {"ref": "r-wait"}},
            )
        )
        self.assertEqual(read_wait["status"], "ok")
        self.assertTrue(read_wait["dispatched"])
        self.assertEqual(executed, [("media.lookup_status", None, 2)])

        # 4. Human control blocks both AI-only and (AI, HUMAN)-declared HANDOFF; READ still works.
        gw.apply_transfer_result(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            transfer_id=tr.transfer_id,
            state=TransferState.BRIDGED_CONNECTED,
            connected_evidence_ref="bridge:f19:1",
            now=T0 + timedelta(seconds=5),
        )
        for seq_num, tname in ((9, "media.handoff"), (10, "media.handoff_human_listed")):
            blocked = gw.ingest_media_event(
                make_event(
                    event_id=f"e-h-human-{seq_num}",
                    seq=seq_num,
                    kind="tool_proposal",
                    call_id=f"c-h-human-{seq_num}",
                    gen=2,
                    owner_epoch=1,
                    payload={
                        "tool_name": tname,
                        "arguments": {"queue": "queue.media:desk"},
                        "business_operation_key": "handoff:desk:human",
                    },
                )
            )
            self.assertEqual(blocked["status"], "rejected")
            self.assertFalse(blocked["dispatched"])
            self.assertEqual(blocked["result"]["error_code"], "OWNER_CHANGED")

        read_human = gw.ingest_media_event(
            make_event(
                event_id="e-read-human",
                seq=11,
                kind="tool_proposal",
                call_id="c-read-human",
                gen=2,
                owner_epoch=1,
                payload={"tool_name": "media.lookup_status", "arguments": {"ref": "r-human"}},
            )
        )
        self.assertEqual(read_human["status"], "ok")
        self.assertTrue(read_human["dispatched"])
        self.assertEqual(len(executed), 2)

        # 5. Release human owner -> valid keyed HANDOFF runs ONCE; same-key retry & post-reconnect reuse do not re-run.
        released = gw.release_human_owner(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            human_actor_ref="agent:f19:1",
            refreshed_state_ref="state:f19:2",
            now=T0 + timedelta(seconds=6),
        )
        self.assertEqual(released.owner_epoch, 2)
        self.assertEqual(released.state, SessionState.ACTIVE)

        h_ok = gw.ingest_media_event(
            make_event(
                event_id="e-h-ok",
                seq=12,
                kind="tool_proposal",
                call_id="c-h-ok",
                gen=2,
                owner_epoch=2,
                payload={
                    "tool_name": "media.handoff",
                    "arguments": {"queue": "queue.media:desk"},
                    "business_operation_key": "handoff:desk:0001",
                },
            )
        )
        self.assertEqual(h_ok["status"], "ok")
        self.assertTrue(h_ok["dispatched"])
        self.assertEqual(h_ok["result"]["source_connection_generation"], 2)
        self.assertEqual(len(executed), 3)

        h_retry = gw.ingest_media_event(
            make_event(
                event_id="e-h-retry",
                seq=13,
                kind="tool_proposal",
                call_id="c-h-retry",
                gen=2,
                owner_epoch=2,
                payload={
                    "tool_name": "media.handoff",
                    "arguments": {"queue": "queue.media:desk"},
                    "business_operation_key": "handoff:desk:0001",
                },
            )
        )
        self.assertEqual(h_retry["status"], "reused")
        self.assertFalse(h_retry["dispatched"])
        self.assertEqual(h_retry["result"]["operation_ref"], h_ok["result"]["operation_ref"])
        self.assertEqual(len(executed), 3)

        gw.disconnect_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            now=T0 + timedelta(seconds=7),
        )
        rec3 = gw.reconnect_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-1",
            now=T0 + timedelta(seconds=8),
        )
        self.assertEqual(rec3.connection_generation, 3)

        h_reconn_retry = gw.ingest_media_event(
            make_event(
                event_id="e-h-reconn-retry",
                seq=14,
                kind="tool_proposal",
                call_id="c-h-reconn-retry",
                gen=3,
                owner_epoch=2,
                payload={
                    "tool_name": "media.handoff",
                    "arguments": {"queue": "queue.media:desk"},
                    "business_operation_key": "handoff:desk:0001",
                },
            )
        )
        self.assertEqual(h_reconn_retry["status"], "reused")
        self.assertFalse(h_reconn_retry["dispatched"])
        self.assertEqual(h_reconn_retry["result"]["operation_ref"], h_ok["result"]["operation_ref"])
        self.assertEqual(h_reconn_retry["result"]["source_connection_generation"], 2)
        self.assertEqual(len(executed), 3)

    def test_executor_result_mismatch_rejected_persists_unknown_and_preserves_valid_reconnect_reuse(self) -> None:
        """F20: verify first-received executor result fields against trusted_context before persisting/callbacks."""
        orig_exec = self.gw._catalogs[CAT].registration.executor

        # 1. Exact Codex F20 probe (multiple spoofed fields passing schema validation)
        def bad_exec_multi(req: ToolExecutionRequest) -> ToolExecutionResult:
            out = replace(
                orig_exec(req),
                correlation_ref="another-call",
                business_operation_key="order:other:0002",
                source_connection_generation=2,
            )
            validate_boundary_payload(out.to_dict())
            return out

        self.gw._catalogs[CAT].registration = replace(self.gw._catalogs[CAT].registration, executor=bad_exec_multi)
        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id="f20-e1",
                    seq=1,
                    kind="tool_proposal",
                    call_id="c1",
                    gen=1,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 2},
                        "business_operation_key": "order:mine:0001",
                    },
                )
            )
        self.assertEqual(ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        self.assertEqual(self.exec_count, 1)

        cbs = self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in cbs))
        mismatch_cbs = [cb for cb in cbs if cb.event_type == "tool_result_mismatch_unknown"]
        self.assertEqual(len(mismatch_cbs), 1)
        mcb = mismatch_cbs[0]
        validate_boundary_payload(mcb.to_dict())
        self.assertEqual(mcb.payload["outcome"], "unknown")
        self.assertEqual(mcb.payload["business_operation_key"], "order:mine:0001")
        self.assertEqual(mcb.payload["error_code"], "EXECUTOR_RESULT_MISMATCH")
        self.assertEqual(
            mcb.payload["mismatches"],
            [
                "correlation_ref:mismatch",
                "business_operation_key:mismatch",
                "source_connection_generation:mismatch",
            ],
        )
        self.assertEqual(mcb.payload["source_connection_generation"], 1)
        unknown_op_ref = mcb.payload["operation_ref"]
        unknown_rec_token = mcb.payload["reconciliation_token"]
        self.assertIsNotNone(unknown_op_ref)
        self.assertIsNotNone(unknown_rec_token)
        # F21: no untrusted spoofed values leak via callback, exception, or receipt
        for surface_name, text in (
            ("callback", str(mcb.to_dict())),
            ("exception", str(ctx.exception)),
        ):
            for leak in ("another-call", "order:other:0002", "op_media_1"):
                self.assertNotIn(leak, text, f"{surface_name} leaked {leak}")

        # Untrusted operation_ref from spoofed result must NOT be stored
        with self.assertRaises(OperationConflictError) as missing_ctx:
            self.gw.get_operation_receipt(tenant_id=TENANT, catalog_id=CAT, operation_ref="op_media_1")
        self.assertEqual(missing_ctx.exception.code, "OPERATION_NOT_FOUND")

        stored_unknown = self.gw.get_operation_receipt(
            tenant_id=TENANT, catalog_id=CAT, operation_ref=unknown_op_ref
        )
        self.assertEqual(stored_unknown.outcome, ToolOutcome.UNKNOWN)
        self.assertEqual(stored_unknown.tool_name, "media.update_order")
        self.assertEqual(stored_unknown.correlation_ref, "c1")
        self.assertEqual(stored_unknown.business_operation_key, "order:mine:0001")
        self.assertEqual(stored_unknown.source_connection_generation, 1)
        self.assertFalse(stored_unknown.retryable)
        self.assertEqual(stored_unknown.error_code, "EXECUTOR_RESULT_MISMATCH")
        for leak in ("another-call", "order:other:0002", "op_media_1"):
            self.assertNotIn(leak, str(stored_unknown.error_message))

        # Retrying same key returns UNKNOWN receipt with original key/gen and never re-dispatches
        r2 = self.gw.ingest_media_event(
            make_event(
                event_id="f20-e2",
                seq=2,
                kind="tool_proposal",
                call_id="c2",
                gen=1,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "order:mine:0001",
                },
            )
        )
        self.assertEqual(r2["status"], "reused")
        self.assertFalse(r2["dispatched"])
        self.assertEqual(r2["call_id"], "c2")
        self.assertEqual(r2["original_correlation_ref"], "c1")
        self.assertEqual(r2["result"]["outcome"], "unknown")
        self.assertEqual(r2["result"]["business_operation_key"], "order:mine:0001")
        self.assertEqual(r2["result"]["source_connection_generation"], 1)
        self.assertEqual(r2["result"]["reconciliation_token"], unknown_rec_token)
        validate_boundary_payload(r2["result"])
        self.assertEqual(self.exec_count, 1)

        # Different payload under the same UNKNOWN key is rejected
        with self.assertRaises(OperationConflictError) as conflict_ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id="f20-e2-conflict",
                    seq=3,
                    kind="tool_proposal",
                    call_id="c2-conflict",
                    gen=1,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 9},
                        "business_operation_key": "order:mine:0001",
                    },
                )
            )
        self.assertEqual(conflict_ctx.exception.code, "BUSINESS_KEY_CONFLICT")
        self.assertEqual(self.exec_count, 1)

        # 2. Individual single-field mismatch subtests for keyed MUTATE tool
        single_cases = [
            ("tool_name", {"tool_name": "media.lookup_status"}),
            ("correlation_ref", {"correlation_ref": "another-call"}),
            ("business_operation_key_other", {"business_operation_key": "order:other:0002"}),
            ("business_operation_key_none", {"business_operation_key": None}),
            ("source_connection_generation_future", {"source_connection_generation": 2}),
        ]
        seq = 10
        for label, override in single_cases:
            with self.subTest(case=label):
                bkey = f"order:single:{seq}"
                before_calls = self.exec_count
                before_submitted = sum(
                    1
                    for cb in self.gw.list_callbacks(
                        tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"
                    )
                    if cb.event_type == "tool_result_submitted"
                )

                def single_bad(req: ToolExecutionRequest, _ovr=override) -> ToolExecutionResult:
                    out = replace(orig_exec(req), **_ovr)
                    validate_boundary_payload(out.to_dict())
                    return out

                self.gw._catalogs[CAT].registration = replace(
                    self.gw._catalogs[CAT].registration, executor=single_bad
                )
                with self.assertRaises(OperationConflictError) as sc_ctx:
                    self.gw.ingest_media_event(
                        make_event(
                            event_id=f"f20-s-{seq}",
                            seq=seq,
                            kind="tool_proposal",
                            call_id=f"cs-{seq}",
                            gen=1,
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 2},
                                "business_operation_key": bkey,
                            },
                        )
                    )
                self.assertEqual(sc_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
                self.assertEqual(self.exec_count, before_calls + 1)
                after_submitted = sum(
                    1
                    for cb in self.gw.list_callbacks(
                        tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"
                    )
                    if cb.event_type == "tool_result_submitted"
                )
                self.assertEqual(after_submitted, before_submitted)

                reused = self.gw.ingest_media_event(
                    make_event(
                        event_id=f"f20-s-retry-{seq}",
                        seq=seq + 1,
                        kind="tool_proposal",
                        call_id=f"cs-retry-{seq}",
                        gen=1,
                        payload={
                            "tool_name": "media.update_order",
                            "arguments": {"party_size": 2},
                            "business_operation_key": bkey,
                        },
                    )
                )
                self.assertEqual(reused["status"], "reused")
                self.assertFalse(reused["dispatched"])
                self.assertEqual(reused["result"]["outcome"], "unknown")
                self.assertEqual(reused["result"]["tool_name"], "media.update_order")
                self.assertEqual(reused["result"]["business_operation_key"], bkey)
                self.assertEqual(reused["result"]["source_connection_generation"], 1)
                self.assertEqual(self.exec_count, before_calls + 1)
                seq += 2

        # 3. Unkeyed READ tool mismatches emit no tool_result_submitted, store no receipt, and leak no spoofed value
        read_cases = [
            ("read_tool_name", {"tool_name": "media.update_order"}, "media.update_order"),
            ("read_correlation_ref", {"correlation_ref": "other-read-call"}, "other-read-call"),
            ("read_unexpected_key", {"business_operation_key": "order:other:0002"}, "order:other:0002"),
            ("read_generation", {"source_connection_generation": 2}, "got=2"),
        ]
        for label, override, secret in read_cases:
            with self.subTest(case=label):
                before_ops = len(self.gw._operations)
                before_dispatch = len(self.gw._dispatch_receipts)

                def read_bad(req: ToolExecutionRequest, _ovr=override) -> ToolExecutionResult:
                    out = replace(orig_exec(req), **_ovr)
                    validate_boundary_payload(out.to_dict())
                    return out

                self.gw._catalogs[CAT].registration = replace(
                    self.gw._catalogs[CAT].registration, executor=read_bad
                )
                with self.assertRaises(OperationConflictError) as rc_ctx:
                    self.gw.ingest_media_event(
                        make_event(
                            event_id=f"f20-r-{seq}",
                            seq=seq,
                            kind="tool_proposal",
                            call_id=f"cr-{seq}",
                            gen=1,
                            payload={"tool_name": "media.lookup_status", "arguments": {"ref": "r-1"}},
                        )
                    )
                self.assertEqual(rc_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
                self.assertEqual(len(self.gw._operations), before_ops)
                self.assertEqual(len(self.gw._dispatch_receipts), before_dispatch)
                self.assertNotIn(secret, str(rc_ctx.exception))
                latest_cb = [
                    cb
                    for cb in self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
                    if cb.event_type == "tool_result_mismatch_unknown"
                ][-1]
                self.assertNotIn(secret, str(latest_cb.to_dict()))
                seq += 1

        # 3b. Non-ToolExecutionResult return type must not leak custom class name
        class SecretCustomReturnType:
            pass

        before_ops = len(self.gw._operations)
        before_dispatch = len(self.gw._dispatch_receipts)
        self.gw._catalogs[CAT].registration = replace(
            self.gw._catalogs[CAT].registration,
            executor=lambda req: SecretCustomReturnType(),  # type: ignore[return-value]
        )
        with self.assertRaises(OperationConflictError) as type_ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id=f"f21-type-{seq}",
                    seq=seq,
                    kind="tool_proposal",
                    call_id=f"ctype-{seq}",
                    gen=1,
                    payload={"tool_name": "media.lookup_status", "arguments": {"ref": "r-type"}},
                )
            )
        self.assertEqual(type_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        self.assertNotIn("SecretCustomReturnType", str(type_ctx.exception))
        latest_cb = [
            cb
            for cb in self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
            if cb.event_type == "tool_result_mismatch_unknown"
        ][-1]
        self.assertEqual(latest_cb.payload["mismatches"], ["result:invalid_type"])
        self.assertNotIn("SecretCustomReturnType", str(latest_cb.to_dict()))
        self.assertEqual(len(self.gw._operations), before_ops)
        self.assertEqual(len(self.gw._dispatch_receipts), before_dispatch)
        seq += 1

        # 4. Sink failure during mismatch callback still persists UNKNOWN and clears in-flight key
        def flaky_mismatch_sink(cb) -> None:
            if cb.event_type == "tool_result_mismatch_unknown":
                raise RuntimeError("synthetic mismatch sink failure")

        self.gw._catalogs[CAT].callback_sink = flaky_mismatch_sink
        self.gw._catalogs[CAT].registration = replace(
            self.gw._catalogs[CAT].registration,
            executor=lambda req: replace(orig_exec(req), correlation_ref="bad-corr"),
        )
        before_calls = self.exec_count
        with self.assertRaises(OperationConflictError) as sf_ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id=f"f20-sink-{seq}",
                    seq=seq,
                    kind="tool_proposal",
                    call_id=f"csink-{seq}",
                    gen=1,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 2},
                        "business_operation_key": "order:sink:0001",
                    },
                )
            )
        self.assertEqual(sf_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        sink_retry = self.gw.ingest_media_event(
            make_event(
                event_id=f"f20-sink-retry-{seq}",
                seq=seq + 1,
                kind="tool_proposal",
                call_id=f"csink-retry-{seq}",
                gen=1,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "order:sink:0001",
                },
            )
        )
        self.assertEqual(sink_retry["status"], "reused")
        self.assertEqual(sink_retry["result"]["outcome"], "unknown")
        self.assertEqual(self.exec_count, before_calls + 1)
        failures = self.gw.list_callback_delivery_failures(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"
        )
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["event_type"], "tool_result_mismatch_unknown")
        seq += 2

        # 5. Valid positive execution on gen=1 + cross-reconnect reuse on gen=2 + stale gen on gen=2
        self.gw._catalogs[CAT].callback_sink = None
        self.gw._catalogs[CAT].registration = replace(self.gw._catalogs[CAT].registration, executor=orig_exec)
        valid_g1 = self.gw.ingest_media_event(
            make_event(
                event_id=f"f20-ok-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="c-valid-1",
                gen=1,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "order:valid:0001",
                },
            )
        )
        self.assertEqual(valid_g1["status"], "ok")
        self.assertTrue(valid_g1["dispatched"])
        self.assertEqual(valid_g1["result"]["source_connection_generation"], 1)
        submitted_ok = [
            cb
            for cb in self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
            if cb.event_type == "tool_result_submitted"
        ]
        self.assertEqual(len(submitted_ok), 1)
        self.assertEqual(submitted_ok[0].payload["business_operation_key"], "order:valid:0001")
        self.assertEqual(submitted_ok[0].payload["outcome"], "ok")
        calls_after_valid = self.exec_count
        seq += 1

        self.gw.disconnect_session(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0 + timedelta(seconds=10)
        )
        reconn = self.gw.reconnect_session(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0 + timedelta(seconds=11)
        )
        self.assertEqual(reconn.connection_generation, 2)

        # Retry original F20 UNKNOWN key on gen=2 -> still UNKNOWN with source_connection_generation=1
        unknown_g2 = self.gw.ingest_media_event(
            make_event(
                event_id=f"f20-unk-g2-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="c-unk-g2",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "order:mine:0001",
                },
            )
        )
        self.assertEqual(unknown_g2["status"], "reused")
        self.assertFalse(unknown_g2["dispatched"])
        self.assertEqual(unknown_g2["result"]["outcome"], "unknown")
        self.assertEqual(unknown_g2["result"]["source_connection_generation"], 1)
        self.assertEqual(self.exec_count, calls_after_valid)
        seq += 1

        # Reuse valid gen=1 receipt on gen=2 -> reused with new correlation_ref and original gen=1
        reused_g2 = self.gw.ingest_media_event(
            make_event(
                event_id=f"f20-reused-g2-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="c-valid-g2-retry",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "order:valid:0001",
                },
            )
        )
        self.assertEqual(reused_g2["status"], "reused")
        self.assertFalse(reused_g2["dispatched"])
        self.assertEqual(reused_g2["result"]["outcome"], "ok")
        self.assertEqual(reused_g2["result"]["correlation_ref"], "c-valid-g2-retry")
        self.assertEqual(reused_g2["original_correlation_ref"], "c-valid-1")
        self.assertEqual(reused_g2["result"]["business_operation_key"], "order:valid:0001")
        self.assertEqual(reused_g2["result"]["source_connection_generation"], 1)
        self.assertEqual(self.exec_count, calls_after_valid)
        seq += 1

        # On gen=2, fresh call returning stale source_connection_generation=1 must be rejected as UNKNOWN
        self.gw._catalogs[CAT].registration = replace(
            self.gw._catalogs[CAT].registration,
            executor=lambda req: replace(orig_exec(req), source_connection_generation=1),
        )
        with self.assertRaises(OperationConflictError) as stale_gen_ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id=f"f20-stale-g2-{seq}",
                    seq=seq,
                    kind="tool_proposal",
                    call_id="c-stale-g2",
                    gen=2,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 4},
                        "business_operation_key": "order:stale:0002",
                    },
                )
            )
        self.assertEqual(stale_gen_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        stale_retry = self.gw.ingest_media_event(
            make_event(
                event_id=f"f20-stale-g2-r-{seq}",
                seq=seq + 1,
                kind="tool_proposal",
                call_id="c-stale-g2-retry",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "order:stale:0002",
                },
            )
        )
        self.assertEqual(stale_retry["status"], "reused")
        self.assertEqual(stale_retry["result"]["outcome"], "unknown")
        self.assertEqual(stale_retry["result"]["source_connection_generation"], 2)
        seq += 2

        # On gen=2, valid fresh call returning source_connection_generation=2 succeeds
        self.gw._catalogs[CAT].registration = replace(self.gw._catalogs[CAT].registration, executor=orig_exec)
        valid_g2 = self.gw.ingest_media_event(
            make_event(
                event_id=f"f20-ok-g2-{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id="c-valid-2",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "order:valid:0002",
                },
            )
        )
        self.assertEqual(valid_g2["status"], "ok")
        self.assertTrue(valid_g2["dispatched"])
        self.assertEqual(valid_g2["result"]["source_connection_generation"], 2)

    def test_in_flight_operation_ref_collision_and_receipt_binding_tamper_rejected(self) -> None:
        """F22: reentrant collision against in-flight execution_ref fails closed without affecting e1."""
        orig_exec = self.gw._catalogs[CAT].registration.executor
        nested_error_codes: list[str] = []
        entered_reentrant = False

        def exec_with_reentrant_collision(req: ToolExecutionRequest) -> ToolExecutionResult:
            nonlocal entered_reentrant
            if not entered_reentrant and req.trusted_context.business_operation_key == "order:inf:1":
                entered_reentrant = True
                target_exec_ref = req.trusted_context.execution_ref
                self.gw._catalogs[CAT].registration = replace(
                    self.gw._catalogs[CAT].registration,
                    executor=lambda inner_req: replace(orig_exec(inner_req), operation_ref=target_exec_ref),
                )
                try:
                    self.gw.ingest_media_event(
                        make_event(
                            event_id="f22-inf-e2",
                            seq=2,
                            kind="tool_proposal",
                            call_id="f22-inf-c2",
                            gen=1,
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 9},
                                "business_operation_key": "order:inf:2",
                            },
                        )
                    )
                except OperationConflictError as exc:
                    nested_error_codes.append(exc.code)
                finally:
                    self.gw._catalogs[CAT].registration = replace(
                        self.gw._catalogs[CAT].registration, executor=exec_with_reentrant_collision
                    )
            return orig_exec(req)

        self.gw._catalogs[CAT].registration = replace(
            self.gw._catalogs[CAT].registration, executor=exec_with_reentrant_collision
        )
        r1 = self.gw.ingest_media_event(
            make_event(
                event_id="f22-inf-e1",
                seq=1,
                kind="tool_proposal",
                call_id="f22-inf-c1",
                gen=1,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "order:inf:1",
                },
            )
        )
        self.assertEqual(nested_error_codes, ["OPERATION_REF_COLLISION"])
        self.assertEqual(r1["status"], "ok")
        self.assertTrue(r1["dispatched"])
        self.assertEqual(r1["result"]["business_operation_key"], "order:inf:1")
        self.assertEqual(r1["result"]["data"]["party_size"], 3)

        r2_retry = self.gw.ingest_media_event(
            make_event(
                event_id="f22-inf-e2-retry",
                seq=3,
                kind="tool_proposal",
                call_id="f22-inf-c2-retry",
                gen=1,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 9},
                    "business_operation_key": "order:inf:2",
                },
            )
        )
        self.assertEqual(r2_retry["status"], "reused")
        self.assertFalse(r2_retry["dispatched"])
        self.assertEqual(r2_retry["result"]["outcome"], "unknown")
        self.assertEqual(r2_retry["result"]["error_code"], "OPERATION_REF_COLLISION")
        self.assertEqual(r2_retry["result"]["business_operation_key"], "order:inf:2")

        # Tampered internal receipt binding is caught during reuse instead of returning wrong receipt
        idem_rec = self.gw._idempotency.get(TENANT, CAT, "MOCK", "media.update_order", "order:inf:1")
        assert idem_rec is not None
        dispatch_key = (TENANT, CAT, idem_rec.external_reference)
        orig_receipt = self.gw._dispatch_receipts[dispatch_key]
        self.gw._dispatch_receipts[dispatch_key] = replace(
            orig_receipt, business_operation_key="order:inf:tampered"
        )
        with self.assertRaises(OperationConflictError) as tamper_ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id="f22-tamper-reuse",
                    seq=4,
                    kind="tool_proposal",
                    call_id="f22-tamper-c",
                    gen=1,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 3},
                        "business_operation_key": "order:inf:1",
                    },
                )
            )
        self.assertEqual(tamper_ctx.exception.code, "RECEIPT_BINDING_MISMATCH")

    def test_receipt_and_in_flight_data_snapshots_survive_mutations_and_reconnect_and_reject_uncopyable_data(
        self,
    ) -> None:
        """F24: media receipt, in-flight, reconnect reuse, callbacks, and uncopyable data isolation."""
        orig_exec = self.gw._catalogs[CAT].registration.executor
        seen_calls: list[str] = []
        nested_in_flight: list[dict] = []
        cbs: list = []
        self.gw._catalogs[CAT].callback_sink = lambda cb: (
            cb.payload.update({"mutated_by_sink": True}),
            cbs.append(cb),
        )
        mode = "nested"

        def exec_f24(req: ToolExecutionRequest) -> ToolExecutionResult:
            seen_calls.append(req.trusted_context.provider_call_id)
            base = orig_exec(req)
            if mode == "nested":
                return replace(
                    base,
                    data={
                        "detail": {
                            "party_size": req.arguments.get("party_size"),
                            "tags": ["media", "ok"],
                        }
                    },
                )
            if mode == "in_flight":
                nested = self.gw.ingest_media_event(
                    make_event(
                        event_id="f24-inf-e2",
                        seq=4,
                        kind="tool_proposal",
                        call_id="f24-inf-c2",
                        gen=2,
                        payload={
                            "tool_name": "media.update_order",
                            "arguments": {"party_size": 5},
                            "business_operation_key": "media:f24:inf",
                        },
                    )
                )
                nested_in_flight.append(nested)
                nested["result"]["data"]["in_flight"] = False
                inf_rec = self.gw.get_operation_receipt(
                    tenant_id=TENANT,
                    catalog_id=CAT,
                    operation_ref=nested["result"]["operation_ref"],
                )
                self.assertEqual(inf_rec.data, {"in_flight": True})
                inf_rec.data["in_flight"] = "tampered"
                self.assertEqual(
                    self.gw.get_operation_receipt(
                        tenant_id=TENANT,
                        catalog_id=CAT,
                        operation_ref=nested["result"]["operation_ref"],
                    ).data,
                    {"in_flight": True},
                )
                return replace(base, data={"detail": {"party_size": 5, "tags": ["final"]}})
            # mode == "uncopyable": bypass __post_init__ with a threading.Lock inside data
            object.__setattr__(base, "data", {"lock": threading.Lock()})
            return base

        self.gw._catalogs[CAT].registration = replace(
            self.gw._catalogs[CAT].registration, executor=exec_f24
        )

        # 1. Keyed write op across disconnect -> reconnect (gen=1 -> gen=2)
        r1 = self.gw.ingest_media_event(
            make_event(
                event_id="f24-m-e1",
                seq=1,
                kind="tool_proposal",
                call_id="f24-m-c1",
                gen=1,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "media:f24:1",
                },
            )
        )
        self.assertEqual(r1["status"], "ok")
        op_ref = r1["result"]["operation_ref"]
        r1["result"]["data"]["detail"]["party_size"] = 99
        r1["result"]["data"]["detail"]["tags"].append("corrupted")

        rec_before = self.gw.get_operation_receipt(
            tenant_id=TENANT, catalog_id=CAT, operation_ref=op_ref
        )
        self.assertEqual(rec_before.data, {"detail": {"party_size": 4, "tags": ["media", "ok"]}})
        rec_before.data["detail"]["party_size"] = 77
        rec_before.data["detail"]["tags"].clear()

        self.gw.disconnect_session(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0 + timedelta(seconds=10)
        )
        self.gw.reconnect_session(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0 + timedelta(seconds=11)
        )
        r2 = self.gw.ingest_media_event(
            make_event(
                event_id="f24-m-e2",
                seq=2,
                kind="tool_proposal",
                call_id="f24-m-c2",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "media:f24:1",
                },
            )
        )
        self.assertEqual(r2["status"], "reused")
        self.assertFalse(r2["dispatched"])
        self.assertEqual(r2["result"]["data"], {"detail": {"party_size": 4, "tags": ["media", "ok"]}})
        r2["result"]["data"]["detail"]["tags"].append("after-reuse")
        self.assertEqual(
            self.gw.get_operation_receipt(
                tenant_id=TENANT, catalog_id=CAT, operation_ref=op_ref
            ).data,
            {"detail": {"party_size": 4, "tags": ["media", "ok"]}},
        )
        idem = self.gw._idempotency.get(TENANT, CAT, "MOCK", "media.update_order", "media:f24:1")
        assert idem is not None
        self.assertEqual(idem.result.data, {"detail": {"party_size": 4, "tags": ["media", "ok"]}})
        self.assertEqual(seen_calls, ["f24-m-c1"])

        # 2. Callback payloads mutated by sink or query do not affect stored callbacks
        stored_cbs = self.gw.list_callbacks(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"
        )
        self.assertTrue(stored_cbs)
        self.assertTrue(all("mutated_by_sink" not in cb.payload for cb in stored_cbs))
        stored_cbs[0].payload["mutated_by_caller"] = True
        stored_cbs_again = self.gw.list_callbacks(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"
        )
        self.assertNotIn("mutated_by_caller", stored_cbs_again[0].payload)

        # 3. In-flight reentrant snapshot isolation
        mode = "in_flight"
        r_inf = self.gw.ingest_media_event(
            make_event(
                event_id="f24-inf-e1",
                seq=3,
                kind="tool_proposal",
                call_id="f24-inf-c1",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 5},
                    "business_operation_key": "media:f24:inf",
                },
            )
        )
        self.assertEqual(nested_in_flight[0]["status"], "in_flight")
        self.assertEqual(r_inf["status"], "ok")
        self.assertEqual(r_inf["result"]["data"], {"detail": {"party_size": 5, "tags": ["final"]}})
        self.assertEqual(
            self.gw.get_operation_receipt(
                tenant_id=TENANT,
                catalog_id=CAT,
                operation_ref=nested_in_flight[0]["result"]["operation_ref"],
            ).data,
            {"detail": {"party_size": 5, "tags": ["final"]}},
        )

        # 4. Uncopyable data via __post_init__ bypass fails closed, clears _in_flight_keys, records UNKNOWN
        mode = "uncopyable"
        cbs_before = len(
            self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        )
        with self.assertRaises(OperationConflictError) as uncopy_ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id="f24-uncopy-e1",
                    seq=5,
                    kind="tool_proposal",
                    call_id="f24-uncopy-c1",
                    gen=2,
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 6},
                        "business_operation_key": "media:f24:uncopy",
                    },
                )
            )
        self.assertEqual(uncopy_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        new_cbs = self.gw.list_callbacks(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"
        )[cbs_before:]
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in new_cbs))
        mismatch_cbs = [cb for cb in new_cbs if cb.event_type == "tool_result_mismatch_unknown"]
        self.assertEqual(len(mismatch_cbs), 1)
        self.assertEqual(mismatch_cbs[0].payload["mismatches"], ["data:not_json_serializable"])
        self.assertNotIn(
            (TENANT, CAT, "MOCK", "media.update_order", "media:f24:uncopy"),
            self.gw._in_flight_keys,
        )
        calls_before_retry = len(seen_calls)
        r_uncopy_retry = self.gw.ingest_media_event(
            make_event(
                event_id="f24-uncopy-e2",
                seq=6,
                kind="tool_proposal",
                call_id="f24-uncopy-c2",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 6},
                    "business_operation_key": "media:f24:uncopy",
                },
            )
        )
        self.assertEqual(r_uncopy_retry["status"], "reused")
        self.assertFalse(r_uncopy_retry["dispatched"])
        self.assertEqual(r_uncopy_retry["result"]["outcome"], "unknown")
        self.assertEqual(r_uncopy_retry["result"]["error_code"], "EXECUTOR_RESULT_MISMATCH")
        self.assertEqual(len(seen_calls), calls_before_retry)

    def test_payload_hash_verified_on_single_snapshot_before_replay_and_dispatch(self) -> None:
        """F25: verify canonical payload_hash on a single independent snapshot before replay & dispatch."""
        # 1. Canonical hash matches request_hash for ASCII, non-ASCII, and DAG-shared nested dicts
        ascii_payload = {"tool_name": "media.update_order", "arguments": {"party_size": 3, "note": "ok"}}
        unicode_payload = {"tool_name": "media.update_order", "arguments": {"party_size": 2, "note": "靠窗座位"}}
        shared_leaf = {"k": "v", "nums": [1, 2]}
        dag_payload = {"left": shared_leaf, "right": shared_leaf}
        self.assertEqual(media_event_payload_hash(ascii_payload), request_hash(ascii_payload))
        self.assertEqual(media_event_payload_hash(unicode_payload), request_hash(unicode_payload))
        self.assertEqual(media_event_payload_hash(dag_payload), request_hash(dag_payload))

        # 2. Mutating payload after construction (valid schema, stale payload_hash) fails without occupying state
        ev_tampered = make_event(
            event_id="f25-e1",
            source_event_id="f25-src-1",
            seq=1,
            kind="tool_proposal",
            call_id="f25-c1",
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 2},
                "business_operation_key": "media:f25:1",
            },
        )
        ev_tampered.payload["arguments"]["party_size"] = 99
        validate_media_event(ev_tampered.to_dict())
        self.assertNotEqual(request_hash(ev_tampered.payload), ev_tampered.payload_hash)
        cbs_before = len(
            self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        )
        with self.assertRaises(MediaContractError) as mismatch_ctx:
            self.gw.ingest_media_event(ev_tampered)
        self.assertEqual(mismatch_ctx.exception.code, "PAYLOAD_HASH_MISMATCH")
        self.assertEqual(self.exec_count, 0)
        self.assertEqual(
            len(self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")),
            cbs_before,
        )

        # Original event with matching hash now runs exactly once with party_size=2
        ev_orig = make_event(
            event_id="f25-e1",
            source_event_id="f25-src-1",
            seq=1,
            kind="tool_proposal",
            call_id="f25-c1",
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 2},
                "business_operation_key": "media:f25:1",
            },
        )
        r_ok = self.gw.ingest_media_event(ev_orig)
        self.assertEqual(r_ok["status"], "ok")
        self.assertTrue(r_ok["dispatched"])
        self.assertEqual(r_ok["result"]["data"]["party_size"], 2)
        self.assertEqual(self.exec_count, 1)

        # 3. Post-acceptance tampered replay carrying old payload_hash is rejected (not duplicate_event_ignored)
        ev_tampered_after = make_event(
            event_id="f25-e1",
            source_event_id="f25-src-1",
            seq=1,
            kind="tool_proposal",
            call_id="f25-c1",
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 2},
                "business_operation_key": "media:f25:1",
            },
        )
        ev_tampered_after.payload["arguments"]["party_size"] = 77
        with self.assertRaises(MediaContractError) as post_ctx:
            self.gw.ingest_media_event(ev_tampered_after)
        self.assertEqual(post_ctx.exception.code, "PAYLOAD_HASH_MISMATCH")
        self.assertEqual(self.exec_count, 1)

        # 4. Legitimate verbatim replay returns duplicate_event_ignored
        r_dup = self.gw.ingest_media_event(ev_orig)
        self.assertEqual(r_dup["status"], "diagnostic")
        self.assertEqual(r_dup["code"], "duplicate_event_ignored")
        self.assertFalse(r_dup["dispatched"])
        self.assertEqual(self.exec_count, 1)

        # 5. Same event_id or source_event_id with different content + matching new hash raises REPLAY_PAYLOAD_CONFLICT
        ev_conflict_eid = make_event(
            event_id="f25-e1",
            source_event_id="f25-src-other",
            seq=2,
            kind="tool_proposal",
            call_id="f25-c2",
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 5},
                "business_operation_key": "media:f25:1",
            },
        )
        with self.assertRaises(MediaContractError) as eid_ctx:
            self.gw.ingest_media_event(ev_conflict_eid)
        self.assertEqual(eid_ctx.exception.code, "REPLAY_PAYLOAD_CONFLICT")

        ev_conflict_sid = make_event(
            event_id="f25-e-other",
            source_event_id="f25-src-1",
            seq=3,
            kind="tool_proposal",
            call_id="f25-c3",
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 5},
                "business_operation_key": "media:f25:1",
            },
        )
        with self.assertRaises(MediaContractError) as sid_ctx:
            self.gw.ingest_media_event(ev_conflict_sid)
        self.assertEqual(sid_ctx.exception.code, "REPLAY_PAYLOAD_CONFLICT")
        self.assertEqual(self.exec_count, 1)

        # 6. Post-construction circular or NaN payload fails with PAYLOAD_INVALID without occupying event/op
        ev_circ = make_event(
            event_id="f25-circ",
            source_event_id="f25-src-circ",
            seq=4,
            kind="tool_proposal",
            call_id="f25-c-circ",
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 4},
                "business_operation_key": "media:f25:circ",
            },
        )
        ev_circ.payload["self"] = ev_circ.payload
        with self.assertRaises(MediaContractError) as circ_ctx:
            self.gw.ingest_media_event(ev_circ)
        self.assertEqual(circ_ctx.exception.code, "PAYLOAD_INVALID")

        ev_nan = make_event(
            event_id="f25-nan",
            source_event_id="f25-src-nan",
            seq=5,
            kind="tool_proposal",
            call_id="f25-c-nan",
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 4},
                "business_operation_key": "media:f25:nan",
            },
        )
        ev_nan.payload["arguments"]["bad"] = float("nan")
        with self.assertRaises(MediaContractError) as nan_ctx:
            self.gw.ingest_media_event(ev_nan)
        self.assertEqual(nan_ctx.exception.code, "PAYLOAD_INVALID")

        # Valid retry using the same event_id after PAYLOAD_INVALID succeeds
        ev_circ_fixed = make_event(
            event_id="f25-circ",
            source_event_id="f25-src-circ",
            seq=4,
            kind="tool_proposal",
            call_id="f25-c-circ",
            payload={
                "tool_name": "media.update_order",
                "arguments": {"party_size": 4},
                "business_operation_key": "media:f25:circ",
            },
        )
        r_fixed = self.gw.ingest_media_event(ev_circ_fixed)
        self.assertEqual(r_fixed["status"], "ok")
        self.assertEqual(r_fixed["result"]["data"]["party_size"], 4)
        self.assertEqual(self.exec_count, 2)

        # 7. Non-tool_proposal event (audio_output) with mutated payload fails without mutating playback fence
        self.gw.ingest_media_event(make_event(event_id="f25-rs", seq=6, kind="response_started", response_id="r-f25"))
        ev_audio_tampered = make_event(
            event_id="f25-ao-1",
            seq=7,
            kind="audio_output",
            response_id="r-f25",
            payload={"duration_ms": 20},
        )
        ev_audio_tampered.payload["duration_ms"] = 500
        with self.assertRaises(MediaContractError) as audio_ctx:
            self.gw.ingest_media_event(ev_audio_tampered)
        self.assertEqual(audio_ctx.exception.code, "PAYLOAD_HASH_MISMATCH")
        timing = self.gw.get_playback_timing(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        self.assertEqual(timing["generated_audio_ms"], 0)
        self.assertEqual(timing["sent_audio_ms"], 0)

        # 8. Direct ReplayGuard.check_event rejects mismatch & circular payload without occupying IDs
        guard = ReplayGuard()
        ev_g_bad = make_event(
            event_id="f25-g1",
            source_event_id="f25-gsrc-1",
            seq=8,
            kind="audio_output",
            payload={"duration_ms": 20},
        )
        ev_g_bad.payload["duration_ms"] = 40
        with self.assertRaises(MediaContractError) as g_mismatch_ctx:
            guard.check_event(ev_g_bad)
        self.assertEqual(g_mismatch_ctx.exception.code, "PAYLOAD_HASH_MISMATCH")

        ev_g_circ = make_event(
            event_id="f25-g1",
            source_event_id="f25-gsrc-1",
            seq=8,
            kind="audio_output",
            payload={"duration_ms": 20},
        )
        ev_g_circ.payload["loop"] = ev_g_circ.payload
        with self.assertRaises(MediaContractError) as g_circ_ctx:
            guard.check_event(ev_g_circ)
        self.assertEqual(g_circ_ctx.exception.code, "PAYLOAD_INVALID")

        ev_g_ok = make_event(
            event_id="f25-g1",
            source_event_id="f25-gsrc-1",
            seq=8,
            kind="audio_output",
            payload={"duration_ms": 20},
        )
        self.assertEqual(guard.check_event(ev_g_ok), "ACCEPT")
        self.assertEqual(guard.check_event(ev_g_ok), "DUPLICATE")

    def test_non_json_and_circular_executor_data_fails_closed_unknown_while_shared_dag_succeeds(self) -> None:
        """F26: circular and non-JSON executor data fail closed to UNKNOWN; legitimate DAG-shared data succeeds."""
        orig_exec = self.gw._catalogs[CAT].registration.executor
        seen_calls: list[str] = []
        current_mode: list[str] = ["construct_cycle"]

        def make_bad_data(mode: str) -> dict:
            if mode == "construct_cycle":
                d: dict = {}
                d["self"] = d
                return d
            if mode == "inplace_cycle":
                d2: dict = {}
                d2["self"] = d2
                return d2
            if mode == "list_cycle":
                lst: list = []
                lst.append(lst)
                return {"items": lst}
            if mode == "indirect_cycle":
                a: dict = {}
                b: dict = {"a": a}
                a["b"] = b
                return a
            if mode == "nan":
                return {"value": float("nan")}
            if mode == "inf":
                return {"value": float("inf")}
            if mode == "non_str_key":
                return {"nested": {1: "x"}}
            if mode == "set":
                return {"tags": {"a", "b"}}
            if mode == "bytes":
                return {"raw": b"abc"}
            if mode == "object":
                return {"obj": object()}
            raise AssertionError(f"unexpected mode: {mode}")

        def exec_f26(req: ToolExecutionRequest) -> ToolExecutionResult:
            seen_calls.append(req.trusted_context.provider_call_id)
            base = orig_exec(req)
            mode = current_mode[0]
            if mode == "construct_cycle":
                return replace(base, data=make_bad_data(mode))
            if mode == "shared_dag":
                leaf = {"code": "ok", "tags": ["a"]}
                return replace(base, data={"left": leaf, "right": leaf, "items": [leaf, leaf]})
            object.__setattr__(base, "data", make_bad_data(mode))
            return base

        self.gw._catalogs[CAT].registration = replace(
            self.gw._catalogs[CAT].registration, executor=exec_f26
        )

        # 1. Construction-time circular dict raises ValueError, clears _in_flight_keys, persists UNKNOWN (EXECUTOR_EXCEPTION)
        seq = 1
        cbs_before = len(
            self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        )
        calls_before = len(seen_calls)
        with self.assertRaises(ValueError):
            self.gw.ingest_media_event(
                make_event(
                    event_id=f"f26-e{seq}",
                    seq=seq,
                    kind="tool_proposal",
                    call_id=f"f26-c{seq}",
                    payload={
                        "tool_name": "media.update_order",
                        "arguments": {"party_size": 2},
                        "business_operation_key": "media:f26:construct_cycle",
                    },
                )
            )
        seq += 1
        self.assertEqual(len(seen_calls), calls_before + 1)
        self.assertNotIn(
            (TENANT, CAT, "MOCK", "media.update_order", "media:f26:construct_cycle"),
            self.gw._in_flight_keys,
        )
        new_cbs = self.gw.list_callbacks(
            tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"
        )[cbs_before:]
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in new_cbs))
        r_retry = self.gw.ingest_media_event(
            make_event(
                event_id=f"f26-e{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id=f"f26-c{seq}",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:f26:construct_cycle",
                },
            )
        )
        seq += 1
        self.assertEqual(r_retry["status"], "reused")
        self.assertFalse(r_retry["dispatched"])
        self.assertEqual(r_retry["result"]["outcome"], "unknown")
        self.assertEqual(r_retry["result"]["error_code"], "EXECUTOR_EXCEPTION")
        self.assertEqual(len(seen_calls), calls_before + 1)
        json.dumps(r_retry, allow_nan=False)
        validate_boundary_payload(r_retry["result"])

        # 2. All post-construction/bypass invalid JSON shapes fail closed to UNKNOWN with fixed token
        bypass_modes = [
            "inplace_cycle",
            "list_cycle",
            "indirect_cycle",
            "nan",
            "inf",
            "non_str_key",
            "set",
            "bytes",
            "object",
        ]
        for mode in bypass_modes:
            with self.subTest(mode=mode):
                current_mode[0] = mode
                bkey = f"media:f26:{mode}"
                cbs_before = len(
                    self.gw.list_callbacks(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
                )
                calls_before = len(seen_calls)
                with self.assertRaises(OperationConflictError) as ctx:
                    self.gw.ingest_media_event(
                        make_event(
                            event_id=f"f26-e{seq}",
                            seq=seq,
                            kind="tool_proposal",
                            call_id=f"f26-c{seq}",
                            payload={
                                "tool_name": "media.update_order",
                                "arguments": {"party_size": 3},
                                "business_operation_key": bkey,
                            },
                        )
                    )
                seq += 1
                self.assertEqual(ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
                self.assertNotIn(
                    (TENANT, CAT, "MOCK", "media.update_order", bkey),
                    self.gw._in_flight_keys,
                )
                new_cbs = self.gw.list_callbacks(
                    tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1"
                )[cbs_before:]
                self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in new_cbs))
                mismatch_cbs = [cb for cb in new_cbs if cb.event_type == "tool_result_mismatch_unknown"]
                self.assertEqual(len(mismatch_cbs), 1)
                self.assertEqual(mismatch_cbs[0].payload["mismatches"], ["data:not_json_serializable"])
                json.dumps(mismatch_cbs[0].to_dict(), allow_nan=False)

                r_retry = self.gw.ingest_media_event(
                    make_event(
                        event_id=f"f26-e{seq}",
                        seq=seq,
                        kind="tool_proposal",
                        call_id=f"f26-c{seq}",
                        payload={
                            "tool_name": "media.update_order",
                            "arguments": {"party_size": 3},
                            "business_operation_key": bkey,
                        },
                    )
                )
                seq += 1
                self.assertEqual(r_retry["status"], "reused")
                self.assertFalse(r_retry["dispatched"])
                self.assertEqual(r_retry["result"]["outcome"], "unknown")
                self.assertEqual(r_retry["result"]["data"], {})
                self.assertEqual(r_retry["result"]["error_code"], "EXECUTOR_RESULT_MISMATCH")
                self.assertEqual(len(seen_calls), calls_before + 1)
                json.dumps(r_retry, allow_nan=False)
                validate_boundary_payload(r_retry["result"])
                receipt = self.gw.get_operation_receipt(
                    tenant_id=TENANT,
                    catalog_id=CAT,
                    operation_ref=r_retry["result"]["operation_ref"],
                )
                json.dumps(receipt.to_dict(), allow_nan=False)

        # 3. Unkeyed READ with circular data writes no receipt
        current_mode[0] = "inplace_cycle"
        before_d = len(self.gw._dispatch_receipts)
        before_a = len(self.gw._operations)
        with self.assertRaises(OperationConflictError) as read_ctx:
            self.gw.ingest_media_event(
                make_event(
                    event_id=f"f26-e{seq}",
                    seq=seq,
                    kind="tool_proposal",
                    call_id=f"f26-c{seq}",
                    payload={"tool_name": "media.lookup_status", "arguments": {"ref": "r1"}},
                )
            )
        seq += 1
        self.assertEqual(read_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        self.assertEqual(len(self.gw._dispatch_receipts), before_d)
        self.assertEqual(len(self.gw._operations), before_a)

        # 4. Legitimate DAG-shared nested dict/list succeeds with independent per-branch clones
        current_mode[0] = "shared_dag"
        calls_before = len(seen_calls)
        r_dag1 = self.gw.ingest_media_event(
            make_event(
                event_id=f"f26-e{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id=f"f26-c{seq}",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "media:f26:dag",
                },
            )
        )
        seq += 1
        self.assertEqual(r_dag1["status"], "ok")
        self.assertTrue(r_dag1["dispatched"])
        json.dumps(r_dag1, allow_nan=False)
        validate_boundary_payload(r_dag1["result"])
        # Mutating left branch must not affect right branch, items, receipt, or retry
        r_dag1["result"]["data"]["left"]["tags"].append("mutated")
        self.assertEqual(r_dag1["result"]["data"]["right"]["tags"], ["a"])
        self.assertEqual(r_dag1["result"]["data"]["items"][0]["tags"], ["a"])
        self.assertEqual(r_dag1["result"]["data"]["items"][1]["tags"], ["a"])

        r_dag2 = self.gw.ingest_media_event(
            make_event(
                event_id=f"f26-e{seq}",
                seq=seq,
                kind="tool_proposal",
                call_id=f"f26-c{seq}",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 4},
                    "business_operation_key": "media:f26:dag",
                },
            )
        )
        self.assertEqual(r_dag2["status"], "reused")
        self.assertFalse(r_dag2["dispatched"])
        self.assertEqual(r_dag2["result"]["data"]["left"]["tags"], ["a"])
        self.assertEqual(r_dag2["result"]["data"]["right"]["tags"], ["a"])
        self.assertEqual(len(seen_calls), calls_before + 1)
        json.dumps(r_dag2, allow_nan=False)
        validate_boundary_payload(r_dag2["result"])

    def test_cross_case_in_flight_and_reconnect_reuse_authority_boundary(self) -> None:
        """F27: second same-tenant session is rejected across in-flight, UNKNOWN, and OK without re-dispatch."""
        other_grant = self.gw.admit_session(
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-other",
            conversation_thread_id=str(UUID(int=901)),
            case_id=str(UUID(int=902)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        self.gw.connect_media(
            grant_token=other_grant.grant_token,
            tenant_id=TENANT,
            catalog_id=CAT,
            voice_session_id="sess-media-other",
            media_start_payload={
                "connection_id": "conn-media-other",
                "channel": "PJSIP/conn-media-other",
                "format": "ulaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
            now=T0 + timedelta(seconds=1),
        )

        def make_other_event(
            event_id: str,
            seq: int,
            *,
            bkey: str,
            party_size: int = 2,
            call_id: str,
        ) -> MediaEventEnvelope:
            body = {
                "tool_name": "media.update_order",
                "arguments": {"party_size": party_size},
                "business_operation_key": bkey,
            }
            return MediaEventEnvelope(
                event_version=MEDIA_EVENT_VERSION,
                event_id=event_id,
                source_event_id=f"src-{event_id}",
                sequence=seq,
                tenant_id=TENANT,
                catalog_id=CAT,
                voice_session_id="sess-media-other",
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                verification_tier=VerificationTier.CONTRACT_UNIT,
                connection_generation=1,
                owner_epoch=0,
                playback_generation=1,
                playback_sequence=0,
                response_id=f"resp-{event_id}",
                item_id=f"item-{event_id}",
                call_id=call_id,
                kind="tool_proposal",
                occurred_at="2026-12-21T03:00:05Z",
                payload_hash=request_hash(body),
                payload=body,
            )

        reg = self.gw._catalogs[CAT].registration
        orig_exec = reg.executor
        nested_other_codes: list[str] = []
        nested_owner_status: list[str] = []
        in_flight_mode = "ok"
        entered = False

        def wrapped_exec(req: ToolExecutionRequest) -> ToolExecutionResult:
            nonlocal entered
            if not entered:
                entered = True
                try:
                    self.gw.ingest_media_event(
                        make_other_event(
                            f"f27-inf-other-{in_flight_mode}",
                            10 if in_flight_mode == "ok" else 20,
                            bkey=req.trusted_context.business_operation_key or "",
                            party_size=req.arguments["party_size"],
                            call_id=f"c-inf-other-{in_flight_mode}",
                        ),
                        now=T0 + timedelta(seconds=5),
                    )
                except SessionAuthorityError as exc:
                    nested_other_codes.append(exc.code)
                owner_re = self.gw.ingest_media_event(
                    make_event(
                        event_id=f"f27-inf-owner-{in_flight_mode}",
                        seq=10 if in_flight_mode == "ok" else 20,
                        kind="tool_proposal",
                        call_id=f"c-inf-owner-{in_flight_mode}",
                        payload={
                            "tool_name": "media.update_order",
                            "arguments": {"party_size": req.arguments["party_size"]},
                            "business_operation_key": req.trusted_context.business_operation_key,
                        },
                    ),
                    now=T0 + timedelta(seconds=5),
                )
                nested_owner_status.append(owner_re["status"])
            if in_flight_mode == "timeout":
                self.exec_count += 1
                raise TimeoutError("simulated timeout")
            return orig_exec(req)

        self.gw._catalogs[CAT].registration = replace(reg, executor=wrapped_exec)

        # OK path (with in-flight probe)
        r_ok = self.gw.ingest_media_event(
            make_event(
                event_id="f27-ok-1",
                seq=1,
                kind="tool_proposal",
                call_id="c-ok-1",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:f27:ok",
                },
            ),
            now=T0 + timedelta(seconds=5),
        )
        self.assertEqual(r_ok["status"], "ok")
        self.assertEqual(nested_other_codes, ["OPERATION_AUTHORITY_MISMATCH"])
        self.assertEqual(nested_owner_status, ["in_flight"])
        self.assertEqual(self.exec_count, 1)

        with self.assertRaises(SessionAuthorityError) as post_ok_ctx:
            self.gw.ingest_media_event(
                make_other_event(
                    "f27-ok-other-post",
                    11,
                    bkey="media:f27:ok",
                    party_size=2,
                    call_id="c-inf-other-ok",
                ),
                now=T0 + timedelta(seconds=6),
            )
        self.assertEqual(post_ok_ctx.exception.code, "OPERATION_AUTHORITY_MISMATCH")
        self.assertEqual(self.exec_count, 1)

        # Verify c-inf-other-ok stayed free
        r_other_own = self.gw.ingest_media_event(
            make_other_event(
                "f27-ok-other-own",
                12,
                bkey="media:f27:other:own",
                party_size=5,
                call_id="c-inf-other-ok",
            ),
            now=T0 + timedelta(seconds=6),
        )
        self.assertEqual(r_other_own["status"], "ok")
        self.assertEqual(r_other_own["result"]["correlation_ref"], "c-inf-other-ok")
        self.assertEqual(self.exec_count, 2)

        # Timeout -> UNKNOWN path (with in-flight probe)
        nested_other_codes.clear()
        nested_owner_status.clear()
        in_flight_mode = "timeout"
        entered = False
        r_unk = self.gw.ingest_media_event(
            make_event(
                event_id="f27-unk-1",
                seq=2,
                kind="tool_proposal",
                call_id="c-unk-1",
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:f27:unk",
                },
            ),
            now=T0 + timedelta(seconds=7),
        )
        self.assertEqual(r_unk["status"], "ok")
        self.assertEqual(r_unk["result"]["outcome"], "unknown")
        self.assertEqual(nested_other_codes, ["OPERATION_AUTHORITY_MISMATCH"])
        self.assertEqual(nested_owner_status, ["in_flight"])
        self.assertEqual(self.exec_count, 3)

        with self.assertRaises(SessionAuthorityError) as post_unk_ctx:
            self.gw.ingest_media_event(
                make_other_event(
                    "f27-unk-other-post",
                    21,
                    bkey="media:f27:unk",
                    party_size=3,
                    call_id="c-inf-other-timeout",
                ),
                now=T0 + timedelta(seconds=8),
            )
        self.assertEqual(post_unk_ctx.exception.code, "OPERATION_AUTHORITY_MISMATCH")
        self.assertNotIn("op_unknown_", str(post_unk_ctx.exception))
        self.assertEqual(self.exec_count, 3)

        # Owner disconnect -> reconnect gen=2 reuses both OK and UNKNOWN receipts without re-dispatch
        self.gw.disconnect_session(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0 + timedelta(seconds=9))
        self.gw.reconnect_session(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1", now=T0 + timedelta(seconds=10))
        r_ok_g2 = self.gw.ingest_media_event(
            make_event(
                event_id="f27-ok-g2",
                seq=3,
                kind="tool_proposal",
                call_id="c-ok-g2",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 2},
                    "business_operation_key": "media:f27:ok",
                },
            ),
            now=T0 + timedelta(seconds=11),
        )
        r_unk_g2 = self.gw.ingest_media_event(
            make_event(
                event_id="f27-unk-g2",
                seq=4,
                kind="tool_proposal",
                call_id="c-unk-g2",
                gen=2,
                payload={
                    "tool_name": "media.update_order",
                    "arguments": {"party_size": 3},
                    "business_operation_key": "media:f27:unk",
                },
            ),
            now=T0 + timedelta(seconds=11),
        )
        self.assertEqual(r_ok_g2["status"], "reused")
        self.assertEqual(r_ok_g2["result"]["operation_ref"], r_ok["result"]["operation_ref"])
        self.assertEqual(r_ok_g2["result"]["source_connection_generation"], 1)
        self.assertEqual(r_unk_g2["status"], "reused")
        self.assertEqual(r_unk_g2["result"]["operation_ref"], r_unk["result"]["operation_ref"])
        self.assertEqual(r_unk_g2["result"]["reconciliation_token"], r_unk["result"]["reconciliation_token"])
        self.assertEqual(r_unk_g2["result"]["source_connection_generation"], 1)
        self.assertEqual(self.exec_count, 3)

        # Verify scoped receipt lookup rejects other session and accepts owner session
        with self.assertRaises(SessionAuthorityError) as rec_ctx:
            self.gw.get_operation_receipt(
                tenant_id=TENANT,
                catalog_id=CAT,
                operation_ref=r_unk["result"]["operation_ref"],
                voice_session_id="sess-media-other",
            )
        self.assertEqual(rec_ctx.exception.code, "OPERATION_AUTHORITY_MISMATCH")
        self.assertEqual(
            self.gw.get_operation_receipt(
                tenant_id=TENANT,
                catalog_id=CAT,
                operation_ref=r_unk["result"]["operation_ref"],
                voice_session_id="sess-media-1",
            ).operation_ref,
            r_unk["result"]["operation_ref"],
        )


    def test_transfer_operation_key_is_accepted_once_and_can_be_looked_up(self) -> None:
        """The key returns the original transfer. A missing mapping is never reported as a refusal."""
        scope = dict(tenant_id=TENANT, catalog_id=CAT, voice_session_id="sess-media-1")
        queue = f"{self.gw._catalogs[CAT].registration.transfer_queue_namespace}:desk"
        key = str(UUID(int=901))
        self.assertIsNone(self.gw.get_transfer_by_operation(**scope, operation_key=key))

        barrier, results = threading.Barrier(2), []

        def send() -> None:
            barrier.wait()
            results.append(self.gw.request_transfer(**scope, target_queue=queue, operation_key=key))

        threads = [threading.Thread(target=send) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        accepted = results[0]
        self.assertEqual(
            [cb.correlation_ref for cb in self.gw.list_callbacks(**scope) if cb.event_type == "transfer_requested"],
            [accepted.transfer_id],
        )
        self.assertEqual(self.gw.get_transfer_by_operation(**scope, operation_key=key), accepted)

        other = dict(scope, voice_session_id="sess-media-2")
        grant = self.gw.admit_session(
            **other,
            conversation_thread_id=str(UUID(int=306)),
            case_id=str(UUID(int=307)),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            verification_tier=VerificationTier.LOOPBACK_SIMULATION,
        )
        self.gw.connect_media(
            grant_token=grant.grant_token,
            **other,
            media_start_payload={
                "connection_id": "conn-m2",
                "channel": "PJSIP/loopback-2",
                "format": "alaw",
                "optimal_frame_size": 160,
                "ptime_ms": 20,
            },
        )
        for call in (
            lambda: self.gw.request_transfer(**other, target_queue=queue, operation_key=key),
            lambda: self.gw.request_transfer(**scope, target_queue=queue + "-night", operation_key=key),
            lambda: self.gw.get_transfer_by_operation(**other, operation_key=key),
        ):
            with self.assertRaises(HandoffIsolationError) as conflict:
                call()
            self.assertEqual(conflict.exception.code, "TRANSFER_KEY_CONFLICT")
        with self.assertRaises(HandoffIsolationError) as pending:
            self.gw.request_transfer(**scope, target_queue=queue, operation_key=str(UUID(int=902)))
        self.assertEqual(pending.exception.code, "TRANSFER_ALREADY_PENDING")
        self.assertIsNone(self.gw.get_transfer_by_operation(**scope, operation_key=str(UUID(int=902))))
        for bad in (None, "", " "):
            with self.assertRaises(ValueError):
                self.gw.get_transfer_by_operation(**scope, operation_key=bad)

        # The original key keeps answering after the transfer ended and after the media closed.
        ended = self.gw.apply_transfer_result(
            **scope, transfer_id=accepted.transfer_id, state=TransferState.FAILED_NO_AGENT)
        self.gw.disconnect_session(**scope)
        self.assertEqual(self.gw.request_transfer(**scope, target_queue=queue, operation_key=key), ended)
        with self.assertRaises(HandoffIsolationError) as lost:
            self.gw.request_transfer(**scope, target_queue=queue, operation_key=str(UUID(int=903)))
        self.assertEqual(lost.exception.code, "SESSION_DISCONNECTED")


if __name__ == "__main__":
    unittest.main()
