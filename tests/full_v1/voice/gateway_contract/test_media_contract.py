"""Native duplex media contract tests for [media_contract] acceptance.

Explicitly separates CONTRACT_UNIT, LOOPBACK_SIMULATION, and REAL_MEDIA_CARRIER.
No real SIP trunk, carrier, WebRTC peer, or live LLM provider is called.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from uuid import UUID

from connectors.idempotency import request_hash
from connectors.voice_gateway import (
    MEDIA_EVENT_VERSION,
    CatalogRegistration,
    MediaContractError,
    MediaEventEnvelope,
    SessionState,
    TenantIsolationError,
    ToolDefinition,
    ToolExecutionRequest,
    ToolExecutionResult,
    ToolOutcome,
    ToolSideEffect,
    TransportKind,
    VerificationTier,
    VoiceGatewayBoundary,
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
                data={
                    "playback_generation": req.trusted_context.playback_generation,
                    "playback_sequence": req.trusted_context.playback_sequence,
                    "party_size": req.arguments["party_size"],
                },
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


if __name__ == "__main__":
    unittest.main()
