"""Dual-catalog isolation contract tests for [dual_catalog] acceptance.

Injects two independent synthetic catalogs into ONE VoiceGatewayBoundary instance
and verifies strict isolation across:
1. session
2. tenant (including forbidden model privilege keys)
3. tool call
4. operation (business_operation_key + receipt lookup)
5. callback (sink + query)
6. recording consent
7. transfer / human handoff & owner epoch fencing
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from uuid import UUID

from connectors.idempotency import request_hash
from connectors.voice_gateway import (
    MEDIA_EVENT_VERSION,
    CallbackIsolationError,
    CallbackRecord,
    CatalogIsolationError,
    CatalogRegistration,
    ControlOwner,
    HandoffIsolationError,
    MediaEventEnvelope,
    OperationConflictError,
    RecordingConsentError,
    RecordingDecision,
    RecordingProofKind,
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
    validate_boundary_payload,
)

T0 = datetime(2026, 12, 21, 2, 0, 0, tzinfo=timezone.utc)


def uid(n: int) -> str:
    return str(UUID(int=n))


TENANT_A = uid(101)
TENANT_B = uid(202)
CAT_A = "catalog_synthetic_alpha"
CAT_B = "catalog_synthetic_travel"


def pbx_start(conn: str) -> dict:
    return {
        "connection_id": conn,
        "channel": f"PJSIP/{conn}",
        "format": "ulaw",
        "optimal_frame_size": 160,
        "ptime_ms": 20,
    }


def make_tool_event(
    *,
    event_id: str,
    sequence: int,
    tenant_id: str,
    catalog_id: str,
    session_id: str,
    tool_name: str,
    arguments: dict,
    business_operation_key: str | None = None,
    owner_epoch: int = 0,
    connection_generation: int = 1,
    call_id: str | None = None,
) -> MediaEventEnvelope:
    payload: dict = {"tool_name": tool_name, "arguments": arguments}
    if business_operation_key is not None:
        payload["business_operation_key"] = business_operation_key
    return MediaEventEnvelope(
        event_version=MEDIA_EVENT_VERSION,
        event_id=event_id,
        source_event_id=f"src-{event_id}",
        sequence=sequence,
        tenant_id=tenant_id,
        catalog_id=catalog_id,
        voice_session_id=session_id,
        transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
        verification_tier=VerificationTier.CONTRACT_UNIT,
        connection_generation=connection_generation,
        owner_epoch=owner_epoch,
        playback_generation=1,
        playback_sequence=0,
        response_id=f"resp-{event_id}",
        item_id=f"item-{event_id}",
        call_id=call_id or f"call-{event_id}",
        kind="tool_proposal",
        occurred_at="2026-12-21T02:00:05Z",
        payload_hash=request_hash(payload),
        payload=payload,
    )


class DualCatalogIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gw = VoiceGatewayBoundary()
        self.calls_a: list[ToolExecutionRequest] = []
        self.calls_b: list[ToolExecutionRequest] = []
        self.cbs_a: list[CallbackRecord] = []
        self.cbs_b: list[CallbackRecord] = []

        def exec_a(req: ToolExecutionRequest) -> ToolExecutionResult:
            self.calls_a.append(req)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_alpha_{len(self.calls_a)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"catalog": CAT_A, "item": req.arguments.get("item_code")},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:alpha:{len(self.calls_a)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        def exec_b(req: ToolExecutionRequest) -> ToolExecutionResult:
            self.calls_b.append(req)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_travel_{len(self.calls_b)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"catalog": CAT_B, "offer": req.arguments.get("offer_ref")},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:travel:{len(self.calls_b)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        self.gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT_A,
                domain_namespace="synthetic.alpha",
                allowed_tenant_ids=(TENANT_A,),
                callback_endpoint_ref="cb://alpha/voice",
                recording_policy_namespace="rec.alpha",
                transfer_queue_namespace="queue.alpha",
                tools=(
                    ToolDefinition(
                        name="alpha.reserve_slot",
                        description="Reserve synthetic slot in catalog A",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("item_code",),
                    ),
                ),
                executor=exec_a,
            ),
            callback_sink=self.cbs_a.append,
        )
        self.gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT_B,
                domain_namespace="synthetic.travel",
                allowed_tenant_ids=(TENANT_B,),
                callback_endpoint_ref="cb://travel/voice",
                recording_policy_namespace="rec.travel",
                transfer_queue_namespace="queue.travel",
                tools=(
                    ToolDefinition(
                        name="travel.quote_check",
                        description="Read synthetic quote in catalog B",
                        side_effect=ToolSideEffect.READ,
                        required_params=("offer_ref",),
                    ),
                    ToolDefinition(
                        name="travel.submit_request",
                        description="Submit synthetic request in catalog B",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("offer_ref",),
                    ),
                ),
                executor=exec_b,
            ),
            callback_sink=self.cbs_b.append,
        )

        # Admit & connect one session per catalog
        grant_a = self.gw.admit_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            conversation_thread_id=uid(1001),
            case_id=uid(1002),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        grant_b = self.gw.admit_session(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            conversation_thread_id=uid(2001),
            case_id=uid(2002),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        self.gw.connect_media(
            grant_token=grant_a.grant_token,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            media_start_payload=pbx_start("conn-a"),
            now=T0 + timedelta(seconds=1),
        )
        self.gw.connect_media(
            grant_token=grant_b.grant_token,
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            media_start_payload=pbx_start("conn-b"),
            now=T0 + timedelta(seconds=1),
        )

    def test_duplicate_tenant_callback_recording_transfer_registration_rejected(self) -> None:
        dummy = lambda req: None  # noqa: E731
        tool = (
            ToolDefinition(name="extra.tool", description="extra", side_effect=ToolSideEffect.READ),
        )
        with self.assertRaises(TenantIsolationError):
            self.gw.register_catalog(
                CatalogRegistration(
                    catalog_id="cat_dup_tenant",
                    domain_namespace="dup",
                    allowed_tenant_ids=(TENANT_A,),
                    callback_endpoint_ref="cb://dup/voice",
                    recording_policy_namespace="rec.dup",
                    transfer_queue_namespace="queue.dup",
                    tools=tool,
                    executor=dummy,  # type: ignore[arg-type]
                )
            )
        with self.assertRaises(CallbackIsolationError):
            self.gw.register_catalog(
                CatalogRegistration(
                    catalog_id="cat_dup_cb",
                    domain_namespace="dup",
                    allowed_tenant_ids=(uid(999),),
                    callback_endpoint_ref="cb://alpha/voice",
                    recording_policy_namespace="rec.dup2",
                    transfer_queue_namespace="queue.dup2",
                    tools=tool,
                    executor=dummy,  # type: ignore[arg-type]
                )
            )
        with self.assertRaises(RecordingConsentError):
            self.gw.register_catalog(
                CatalogRegistration(
                    catalog_id="cat_dup_rec",
                    domain_namespace="dup",
                    allowed_tenant_ids=(uid(998),),
                    callback_endpoint_ref="cb://dup3/voice",
                    recording_policy_namespace="rec.alpha",
                    transfer_queue_namespace="queue.dup3",
                    tools=tool,
                    executor=dummy,  # type: ignore[arg-type]
                )
            )
        with self.assertRaises(HandoffIsolationError):
            self.gw.register_catalog(
                CatalogRegistration(
                    catalog_id="cat_dup_q",
                    domain_namespace="dup",
                    allowed_tenant_ids=(uid(997),),
                    callback_endpoint_ref="cb://dup4/voice",
                    recording_policy_namespace="rec.dup4",
                    transfer_queue_namespace="queue.alpha",
                    tools=tool,
                    executor=dummy,  # type: ignore[arg-type]
                )
            )

    def test_session_and_tenant_isolation(self) -> None:
        with self.assertRaises(TenantIsolationError):
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_B, voice_session_id="sess-b")
        with self.assertRaises(TenantIsolationError):
            self.gw.get_session(tenant_id=TENANT_B, catalog_id=CAT_B, voice_session_id="sess-a")
        with self.assertRaises(TenantIsolationError):
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-cross",
                    sequence=1,
                    tenant_id=TENANT_B,
                    catalog_id=CAT_B,
                    session_id="sess-a",
                    tool_name="travel.quote_check",
                    arguments={"offer_ref": "o-1"},
                )
            )
        self.assertEqual(len(self.calls_a), 0)
        self.assertEqual(len(self.calls_b), 0)

    def test_tool_call_isolation_and_forbidden_privilege_keys(self) -> None:
        # Catalog A cannot call Catalog B's tool
        with self.assertRaises(CatalogIsolationError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-tool-cross",
                    sequence=1,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a",
                    tool_name="travel.quote_check",
                    arguments={"offer_ref": "o-1"},
                )
            )
        self.assertEqual(ctx.exception.code, "UNKNOWN_TOOL")

        # Forbidden privilege keys rejected before executor runs
        with self.assertRaises(TenantIsolationError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-priv",
                    sequence=2,
                    tenant_id=TENANT_B,
                    catalog_id=CAT_B,
                    session_id="sess-b",
                    tool_name="travel.quote_check",
                    arguments={"offer_ref": "o-1", "tenant_id": TENANT_A, "confirmed": True},
                )
            )
        self.assertEqual(ctx.exception.code, "FORBIDDEN_PRIVILEGE_ARGUMENT")
        self.assertEqual(len(self.calls_b), 0)

        # Schema violation rejected
        with self.assertRaises(CatalogIsolationError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-extra-arg",
                    sequence=3,
                    tenant_id=TENANT_B,
                    catalog_id=CAT_B,
                    session_id="sess-b",
                    tool_name="travel.quote_check",
                    arguments={"offer_ref": "o-1", "unexpected": "x"},
                )
            )
        self.assertEqual(ctx.exception.code, "TOOL_SCHEMA_VIOLATION")

    def test_operation_isolation_and_payload_conflict(self) -> None:
        shared_key = "op:shared-key-001"
        res_a = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-op-a",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "A-100"},
                business_operation_key=shared_key,
            )
        )
        res_b = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-op-b",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "B-200"},
                business_operation_key=shared_key,
            )
        )
        validate_boundary_payload(res_a["result"])
        validate_boundary_payload(res_b["result"])
        self.assertNotEqual(res_a["result"]["operation_ref"], res_b["result"]["operation_ref"])

        # Cross-tenant receipt lookup rejected
        with self.assertRaises(TenantIsolationError):
            self.gw.get_operation_receipt(
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                operation_ref=res_a["result"]["operation_ref"],
            )

        # Same tenant + same business_operation_key + different payload rejected
        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-op-a-conflict",
                    sequence=2,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "A-DIFFERENT"},
                    business_operation_key=shared_key,
                )
            )
        self.assertEqual(ctx.exception.code, "BUSINESS_KEY_CONFLICT")
        self.assertEqual(len(self.calls_a), 1)

    def test_callback_isolation(self) -> None:
        self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-cb-b",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.quote_check",
                arguments={"offer_ref": "OFFER-9"},
            )
        )
        # Catalog A callback sink never saw Catalog B events
        self.assertTrue(all(cb.tenant_id == TENANT_A and cb.catalog_id == CAT_A for cb in self.cbs_a))
        self.assertTrue(all(cb.tenant_id == TENANT_B and cb.catalog_id == CAT_B for cb in self.cbs_b))
        self.assertEqual(len(self.cbs_a), 1)  # only session_ready
        self.assertEqual(len(self.cbs_b), 2)  # session_ready + tool_result_submitted
        validate_boundary_payload(self.cbs_b[-1].to_dict())

        with self.assertRaises(TenantIsolationError):
            self.gw.list_callbacks(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-b")

    def test_recording_consent_isolation_and_declined_keeps_live_voice(self) -> None:
        # Cannot grant before notice played
        with self.assertRaises(RecordingConsentError) as ctx:
            self.gw.apply_recording_consent(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a",
                decision=RecordingDecision.GRANTED,
                channel_proof=RecordingProofKind.DTMF,
            )
        self.assertEqual(ctx.exception.code, "NOTICE_NOT_PLAYED")

        # Wrong namespace rejected
        with self.assertRaises(RecordingConsentError) as ctx:
            self.gw.record_recording_notice(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a",
                notice_ref="rec.travel:v1",
                notice_played_evidence_ref="ev:notice:1",
            )
        self.assertEqual(ctx.exception.code, "RECORDING_NAMESPACE_MISMATCH")

        # Catalog A grants recording; Catalog B declines (V1-AT-019)
        self.gw.record_recording_notice(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            notice_ref="rec.alpha:notice-v1",
            notice_played_evidence_ref="ev:notice:alpha",
        )
        state_a = self.gw.apply_recording_consent(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            decision=RecordingDecision.GRANTED,
            channel_proof=RecordingProofKind.SPOKEN_ATTESTATION,
            transcript_retention_allowed=True,
        )
        state_b = self.gw.apply_recording_consent(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            decision=RecordingDecision.DECLINED,
            channel_proof=RecordingProofKind.DTMF,
            transcript_retention_allowed=False,
        )
        validate_boundary_payload(state_a.to_dict())
        validate_boundary_payload(state_b.to_dict())
        self.assertTrue(state_a.recording_active)
        self.assertIsNotNone(state_a.manifest_ref)
        self.assertFalse(state_b.recording_active)
        self.assertTrue(state_b.live_voice_allowed)
        self.assertIsNone(state_b.manifest_ref)

        with self.assertRaises(TenantIsolationError):
            self.gw.get_recording_state(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-b")

    def test_transfer_isolation_handoff_wait_and_owner_epoch_fencing(self) -> None:
        # Cross-catalog transfer queue rejected
        with self.assertRaises(HandoffIsolationError) as ctx:
            self.gw.request_transfer(
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                voice_session_id="sess-b",
                target_queue="queue.alpha:tier1",
                now=T0 + timedelta(seconds=2),
            )
        self.assertEqual(ctx.exception.code, "CROSS_CATALOG_TRANSFER_QUEUE")

        # Valid transfer request enters TRANSFERRING / HANDOFF_WAIT
        tr = self.gw.request_transfer(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            target_queue="queue.travel:support",
            now=T0 + timedelta(seconds=2),
        )
        validate_boundary_payload(tr.to_dict())

        # Mutating AI tool blocked while HANDOFF_WAIT active
        blocked = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-wait-block",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "o-wait"},
                business_operation_key="travel:wait:1",
            )
        )
        self.assertEqual(blocked["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
        self.assertFalse(blocked["dispatched"])

        # Catalog A is completely unaffected by Catalog B's transfer
        res_a = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-a-ok",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "A-1"},
                business_operation_key="alpha:ok:1",
            )
        )
        self.assertTrue(res_a["dispatched"])

        # BRIDGED_CONNECTED requires verified evidence
        with self.assertRaises(HandoffIsolationError) as ctx:
            self.gw.apply_transfer_result(
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                voice_session_id="sess-b",
                transfer_id=tr.transfer_id,
                state=TransferState.BRIDGED_CONNECTED,
                connected_evidence_ref="",
                now=T0 + timedelta(seconds=5),
            )
        self.assertEqual(ctx.exception.code, "CONNECTED_EVIDENCE_REQUIRED")

        connected = self.gw.apply_transfer_result(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            transfer_id=tr.transfer_id,
            state=TransferState.BRIDGED_CONNECTED,
            connected_evidence_ref="pbx:bridge:ev-1",
            now=T0 + timedelta(seconds=5),
        )
        self.assertEqual(connected.owner_epoch_after, 1)
        # Idempotent replay of terminal transfer result
        replayed = self.gw.apply_transfer_result(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            transfer_id=tr.transfer_id,
            state=TransferState.BRIDGED_CONNECTED,
            connected_evidence_ref="pbx:bridge:ev-1",
            now=T0 + timedelta(seconds=6),
        )
        self.assertEqual(replayed, connected)

        # Late AI response with old owner_epoch=0 is fenced (UCV-AT-005)
        fenced = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-late-ai",
                sequence=2,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "o-late"},
                business_operation_key="travel:late:1",
                owner_epoch=0,
            )
        )
        self.assertEqual(fenced["code"], "stale_owner_epoch_fenced")
        self.assertFalse(fenced["dispatched"])

        # Disconnect while HUMAN owns session preserves HUMAN ownership
        disconnected = self.gw.disconnect_session(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            now=T0 + timedelta(seconds=8),
        )
        self.assertEqual(disconnected.state, SessionState.DISCONNECTED)
        self.assertEqual(disconnected.control_owner, ControlOwner.HUMAN)

        # Releasing human owner requires refreshed_state_ref (UCV-AT-008)
        with self.assertRaises(HandoffIsolationError):
            self.gw.release_human_owner(
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                voice_session_id="sess-b",
                human_actor_ref="emp:1",
                refreshed_state_ref="",
                now=T0 + timedelta(seconds=9),
            )
        released = self.gw.release_human_owner(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            human_actor_ref="emp:1",
            refreshed_state_ref="thread:rev:12",
            now=T0 + timedelta(seconds=9),
        )
        self.assertEqual(released.control_owner, ControlOwner.AI)
        self.assertEqual(released.owner_epoch, 2)

    def test_transfer_no_agent_preserves_followup(self) -> None:
        tr = self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            target_queue="queue.alpha:fallback",
            now=T0 + timedelta(seconds=2),
        )
        failed = self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            transfer_id=tr.transfer_id,
            state=TransferState.FAILED_NO_AGENT,
            now=T0 + timedelta(seconds=10),
        )
        self.assertTrue(failed.followup_preserved)
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a").state,
            SessionState.ACTIVE,
        )


if __name__ == "__main__":
    unittest.main()
