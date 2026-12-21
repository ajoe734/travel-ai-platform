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

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from typing import Any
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
    MediaContractError,
    MediaEventEnvelope,
    OperationConflictError,
    RecordingConsentError,
    RecordingDecision,
    RecordingProofKind,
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
    validate_boundary_payload,
    validate_media_event,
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

    def test_same_operation_ref_isolated_across_catalogs_for_reuse_and_lookup(self) -> None:
        from dataclasses import replace

        # Both executors return the exact same external operation_ref="op_001".
        def wrap_same_ref(fn):
            def wrapped(req: ToolExecutionRequest) -> ToolExecutionResult:
                res = fn(req)
                return replace(res, operation_ref="op_001")

            return wrapped

        gw = VoiceGatewayBoundary()
        calls_a: list[ToolExecutionRequest] = []
        calls_b: list[ToolExecutionRequest] = []

        def exec_a(req: ToolExecutionRequest) -> ToolExecutionResult:
            calls_a.append(req)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref="op_001",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"catalog": CAT_A, "item": req.arguments.get("item_code")},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=("ev:alpha:shared",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        def exec_b(req: ToolExecutionRequest) -> ToolExecutionResult:
            calls_b.append(req)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref="op_001",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"catalog": CAT_B, "offer": req.arguments.get("offer_ref")},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=("ev:travel:shared",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw.register_catalog(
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
                executor=wrap_same_ref(exec_a),
            )
        )
        gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT_B,
                domain_namespace="synthetic.travel",
                allowed_tenant_ids=(TENANT_B,),
                callback_endpoint_ref="cb://travel/voice",
                recording_policy_namespace="rec.travel",
                transfer_queue_namespace="queue.travel",
                tools=(
                    ToolDefinition(
                        name="travel.submit_request",
                        description="Submit synthetic request in catalog B",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("offer_ref",),
                    ),
                ),
                executor=wrap_same_ref(exec_b),
            )
        )
        ga = gw.admit_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            conversation_thread_id=uid(1101),
            case_id=uid(1102),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        gb = gw.admit_session(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            conversation_thread_id=uid(2101),
            case_id=uid(2102),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        gw.connect_media(
            grant_token=ga.grant_token,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            media_start_payload=pbx_start("conn-a1"),
            now=T0 + timedelta(seconds=1),
        )
        gw.connect_media(
            grant_token=gb.grant_token,
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            media_start_payload=pbx_start("conn-b1"),
            now=T0 + timedelta(seconds=1),
        )

        r_a1 = gw.ingest_media_event(
            make_tool_event(
                event_id="ev-same-a1",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a"},
                business_operation_key="alpha:ok:1",
            )
        )
        r_b1 = gw.ingest_media_event(
            make_tool_event(
                event_id="ev-same-b1",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "b"},
                business_operation_key="travel:ok:1",
            )
        )
        self.assertEqual(r_a1["result"]["operation_ref"], "op_001")
        self.assertEqual(r_b1["result"]["operation_ref"], "op_001")

        # Reusing key with new event_id/call_id must return each tenant's own receipt
        r_a2 = gw.ingest_media_event(
            make_tool_event(
                event_id="ev-same-a2",
                sequence=2,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a"},
                business_operation_key="alpha:ok:1",
                call_id="call-same-a2",
            )
        )
        r_b2 = gw.ingest_media_event(
            make_tool_event(
                event_id="ev-same-b2",
                sequence=2,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "b"},
                business_operation_key="travel:ok:1",
                call_id="call-same-b2",
            )
        )
        self.assertEqual(r_a2["status"], "reused")
        self.assertFalse(r_a2["dispatched"])
        self.assertEqual(r_a2["result"]["data"], {"catalog": CAT_A, "item": "a"})
        self.assertEqual(r_b2["status"], "reused")
        self.assertFalse(r_b2["dispatched"])
        self.assertEqual(r_b2["result"]["data"], {"catalog": CAT_B, "offer": "b"})
        self.assertEqual(len(calls_a), 1)
        self.assertEqual(len(calls_b), 1)

        # Direct receipt lookup returns each tenant's own op_001
        rec_a = gw.get_operation_receipt(tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref="op_001")
        rec_b = gw.get_operation_receipt(tenant_id=TENANT_B, catalog_id=CAT_B, operation_ref="op_001")
        self.assertEqual(rec_a.data, {"catalog": CAT_A, "item": "a"})
        self.assertEqual(rec_b.data, {"catalog": CAT_B, "offer": "b"})

    def test_cross_tenant_cannot_overwrite_active_or_pending_session(self) -> None:
        # Active session: B cannot admit with A's voice_session_id="sess-a" even at higher epoch
        with self.assertRaises(TenantIsolationError) as ctx:
            self.gw.admit_session(
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                voice_session_id="sess-a",
                conversation_thread_id=uid(9001),
                case_id=uid(9002),
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                admission_epoch=2,
                now=T0 + timedelta(seconds=5),
            )
        self.assertEqual(ctx.exception.code, "CROSS_TENANT_SESSION_ADMISSION")
        sess_a = self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a")
        self.assertEqual(sess_a.tenant_id, TENANT_A)
        self.assertEqual(sess_a.state, SessionState.ACTIVE)

        # Pending session: A admits sess-pending; B cannot supersede or connect it
        grant_a = self.gw.admit_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-pending",
            conversation_thread_id=uid(1201),
            case_id=uid(1202),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0 + timedelta(seconds=5),
        )
        with self.assertRaises(TenantIsolationError) as ctx:
            self.gw.admit_session(
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                voice_session_id="sess-pending",
                conversation_thread_id=uid(2201),
                case_id=uid(2202),
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                admission_epoch=2,
                now=T0 + timedelta(seconds=6),
            )
        self.assertEqual(ctx.exception.code, "CROSS_TENANT_SESSION_ADMISSION")
        with self.assertRaises(TenantIsolationError) as ctx:
            self.gw.connect_media(
                grant_token=grant_a.grant_token,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                voice_session_id="sess-pending",
                media_start_payload=pbx_start("conn-hijack"),
                now=T0 + timedelta(seconds=6),
            )
        self.assertEqual(ctx.exception.code, "CROSS_TENANT_GRANT")

        # Original grant for A still connects cleanly
        connected_a = self.gw.connect_media(
            grant_token=grant_a.grant_token,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-pending",
            media_start_payload=pbx_start("conn-orig"),
            now=T0 + timedelta(seconds=7),
        )
        self.assertEqual(connected_a.tenant_id, TENANT_A)
        self.assertEqual(connected_a.state, SessionState.ACTIVE)

    def test_pending_transfer_preserved_across_disconnect_and_reconnect(self) -> None:
        # Scenario 1: FAILED_NO_AGENT resolves wait and re-enables AI writes
        tr_a = self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            target_queue="queue.alpha:test",
            now=T0 + timedelta(seconds=2),
        )
        self.gw.disconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            now=T0 + timedelta(seconds=3),
        )
        reconnected_a = self.gw.reconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            now=T0 + timedelta(seconds=4),
        )
        self.assertEqual(reconnected_a.connection_generation, 2)
        self.assertEqual(reconnected_a.state, SessionState.TRANSFERRING)

        blocked = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-tr-wait-gen2",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a"},
                business_operation_key="alpha:tr:1",
                connection_generation=2,
            )
        )
        self.assertFalse(blocked["dispatched"])
        self.assertEqual(blocked["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
        self.assertEqual(len(self.calls_a), 0)

        self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            transfer_id=tr_a.transfer_id,
            state=TransferState.FAILED_NO_AGENT,
            now=T0 + timedelta(seconds=5),
        )
        allowed = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-tr-after-fail",
                sequence=2,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a"},
                business_operation_key="alpha:tr:2",
                connection_generation=2,
            )
        )
        self.assertTrue(allowed["dispatched"])
        self.assertEqual(len(self.calls_a), 1)

        # Scenario 2: BRIDGED_CONNECTED after reconnect transitions to HUMAN_CONTROLLED and blocks AI writes
        tr_b = self.gw.request_transfer(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            target_queue="queue.travel:test",
            now=T0 + timedelta(seconds=2),
        )
        self.gw.disconnect_session(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            now=T0 + timedelta(seconds=3),
        )
        reconnected_b = self.gw.reconnect_session(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            now=T0 + timedelta(seconds=4),
        )
        self.assertEqual(reconnected_b.state, SessionState.TRANSFERRING)
        self.gw.apply_transfer_result(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            transfer_id=tr_b.transfer_id,
            state=TransferState.BRIDGED_CONNECTED,
            connected_evidence_ref="pbx:bridge:reconn-1",
            now=T0 + timedelta(seconds=5),
        )
        sess_b = self.gw.get_session(tenant_id=TENANT_B, catalog_id=CAT_B, voice_session_id="sess-b")
        self.assertEqual(sess_b.state, SessionState.HUMAN_CONTROLLED)
        blocked_b = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-tr-human-block",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "o-human"},
                business_operation_key="travel:tr:human",
                connection_generation=2,
                owner_epoch=1,
            )
        )
        self.assertFalse(blocked_b["dispatched"])
        self.assertEqual(blocked_b["result"]["error_code"], "OWNER_CHANGED")
        self.assertEqual(len(self.calls_b), 0)

    def test_closed_terminal_and_disconnected_preserved_across_handoff_and_release(self) -> None:
        def make_ended_event(
            event_id: str,
            tenant_id: str,
            catalog_id: str,
            session_id: str,
            *,
            sequence: int = 1,
            gen: int = 1,
            owner_epoch: int = 0,
        ) -> MediaEventEnvelope:
            payload: dict = {}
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
                connection_generation=gen,
                owner_epoch=owner_epoch,
                playback_generation=1,
                playback_sequence=0,
                response_id=None,
                item_id=None,
                call_id=None,
                kind="ended",
                occurred_at="2026-12-21T02:00:05Z",
                payload_hash=request_hash(payload),
                payload=payload,
            )

        # 1a. CLOSED + late FAILED_NO_AGENT must keep CLOSED and never dispatch tools
        tr_a = self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            target_queue="queue.alpha:test",
            now=T0 + timedelta(seconds=2),
        )
        ended_a = make_ended_event("ended-a", TENANT_A, CAT_A, "sess-a", sequence=1)
        validate_media_event(ended_a.to_dict())
        self.gw.ingest_media_event(ended_a, now=T0 + timedelta(seconds=3))
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a").state,
            SessionState.CLOSED,
        )

        failed_late = self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            transfer_id=tr_a.transfer_id,
            state=TransferState.FAILED_NO_AGENT,
            now=T0 + timedelta(seconds=4),
        )
        self.assertTrue(failed_late.followup_preserved)
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a").state,
            SessionState.CLOSED,
        )
        cbs_a = self.gw.list_callbacks(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a")
        self.assertTrue(any(cb.event_type == "transfer_failed_no_agent" for cb in cbs_a))
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="old",
                    sequence=2,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "a"},
                    business_operation_key="alpha:tr:1",
                )
            )
        self.assertEqual(ctx.exception.code, "SESSION_CLOSED")
        self.assertEqual(len(self.calls_a), 0)
        with self.assertRaises(SessionAuthorityError) as ctx:
            self.gw.reconnect_session(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a",
                now=T0 + timedelta(seconds=5),
            )
        self.assertEqual(ctx.exception.code, "SESSION_CLOSED")
        with self.assertRaises(HandoffIsolationError) as ctx:
            self.gw.request_transfer(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a",
                target_queue="queue.alpha:test",
                now=T0 + timedelta(seconds=5),
            )
        self.assertEqual(ctx.exception.code, "SESSION_CLOSED")

        # 1b. CLOSED + late BRIDGED_CONNECTED records evidence without reviving media; release_human_owner rejected
        tr_b = self.gw.request_transfer(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            target_queue="queue.travel:test",
            now=T0 + timedelta(seconds=2),
        )
        ended_b = make_ended_event("ended-b", TENANT_B, CAT_B, "sess-b", sequence=1)
        validate_media_event(ended_b.to_dict())
        self.gw.ingest_media_event(ended_b, now=T0 + timedelta(seconds=3))
        bridged_late = self.gw.apply_transfer_result(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-b",
            transfer_id=tr_b.transfer_id,
            state=TransferState.BRIDGED_CONNECTED,
            connected_evidence_ref="pbx:bridge:late",
            now=T0 + timedelta(seconds=4),
        )
        self.assertEqual(bridged_late.owner_epoch_after, 1)
        self.assertEqual(bridged_late.connected_evidence_ref, "pbx:bridge:late")
        sess_b_closed = self.gw.get_session(tenant_id=TENANT_B, catalog_id=CAT_B, voice_session_id="sess-b")
        self.assertEqual(sess_b_closed.state, SessionState.CLOSED)
        self.assertEqual(sess_b_closed.control_owner, ControlOwner.HUMAN)
        with self.assertRaises(HandoffIsolationError) as ctx:
            self.gw.release_human_owner(
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                voice_session_id="sess-b",
                human_actor_ref="emp:1",
                refreshed_state_ref="thread:rev:closed",
                now=T0 + timedelta(seconds=5),
            )
        self.assertEqual(ctx.exception.code, "SESSION_CLOSED")
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-b-closed",
                    sequence=2,
                    tenant_id=TENANT_B,
                    catalog_id=CAT_B,
                    session_id="sess-b",
                    tool_name="travel.submit_request",
                    arguments={"offer_ref": "o-closed"},
                    business_operation_key="travel:closed:1",
                    owner_epoch=1,
                )
            )
        self.assertEqual(ctx.exception.code, "SESSION_CLOSED")
        self.assertEqual(len(self.calls_b), 0)

        # 2. DISCONNECTED session: reject request_transfer; late CANCELLED/BRIDGED_CONNECTED & release keep DISCONNECTED
        g_disc = self.gw.admit_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            conversation_thread_id=uid(1501),
            case_id=uid(1502),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0 + timedelta(seconds=6),
        )
        self.gw.connect_media(
            grant_token=g_disc.grant_token,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            media_start_payload=pbx_start("conn-disc"),
            now=T0 + timedelta(seconds=7),
        )
        self.gw.disconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            now=T0 + timedelta(seconds=8),
        )
        with self.assertRaises(HandoffIsolationError) as ctx:
            self.gw.request_transfer(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a-disc",
                target_queue="queue.alpha:test",
                now=T0 + timedelta(seconds=9),
            )
        self.assertEqual(ctx.exception.code, "SESSION_DISCONNECTED")
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a-disc").state,
            SessionState.DISCONNECTED,
        )
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-disc-1",
                    sequence=1,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a-disc",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "a"},
                    business_operation_key="alpha:disc:1",
                )
            )
        self.assertEqual(ctx.exception.code, "SESSION_DISCONNECTED")

        # Reconnect (gen=2) -> request_transfer -> disconnect -> late CANCELLED keeps DISCONNECTED
        rec2 = self.gw.reconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            now=T0 + timedelta(seconds=10),
        )
        self.assertEqual(rec2.connection_generation, 2)
        self.assertEqual(rec2.state, SessionState.ACTIVE)
        tr_cancel = self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            target_queue="queue.alpha:test",
            now=T0 + timedelta(seconds=11),
        )
        self.gw.disconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            now=T0 + timedelta(seconds=12),
        )
        self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            transfer_id=tr_cancel.transfer_id,
            state=TransferState.CANCELLED,
            now=T0 + timedelta(seconds=13),
        )
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a-disc").state,
            SessionState.DISCONNECTED,
        )
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-disc-2",
                    sequence=2,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a-disc",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "a"},
                    business_operation_key="alpha:disc:2",
                    connection_generation=2,
                )
            )
        self.assertEqual(ctx.exception.code, "SESSION_DISCONNECTED")

        # Reconnect (gen=3) -> request_transfer -> disconnect -> late BRIDGED_CONNECTED & release keep DISCONNECTED
        rec3 = self.gw.reconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            now=T0 + timedelta(seconds=14),
        )
        self.assertEqual(rec3.connection_generation, 3)
        self.assertEqual(rec3.state, SessionState.ACTIVE)
        tr_bridge = self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            target_queue="queue.alpha:test",
            now=T0 + timedelta(seconds=15),
        )
        self.gw.disconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            now=T0 + timedelta(seconds=16),
        )
        self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            transfer_id=tr_bridge.transfer_id,
            state=TransferState.BRIDGED_CONNECTED,
            connected_evidence_ref="pbx:bridge:disc",
            now=T0 + timedelta(seconds=17),
        )
        s_bridged = self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a-disc")
        self.assertEqual(s_bridged.state, SessionState.DISCONNECTED)
        self.assertEqual(s_bridged.control_owner, ControlOwner.HUMAN)
        self.assertEqual(s_bridged.owner_epoch, 1)
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-disc-3",
                    sequence=3,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a-disc",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "a"},
                    business_operation_key="alpha:disc:3",
                    connection_generation=3,
                    owner_epoch=1,
                )
            )
        self.assertEqual(ctx.exception.code, "SESSION_DISCONNECTED")

        released = self.gw.release_human_owner(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            human_actor_ref="emp:disc",
            refreshed_state_ref="thread:rev:disc",
            now=T0 + timedelta(seconds=18),
        )
        self.assertEqual(released.state, SessionState.DISCONNECTED)
        self.assertEqual(released.control_owner, ControlOwner.AI)
        self.assertEqual(released.owner_epoch, 2)
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="ev-disc-4",
                    sequence=4,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a-disc",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "a"},
                    business_operation_key="alpha:disc:4",
                    connection_generation=3,
                    owner_epoch=2,
                )
            )
        self.assertEqual(ctx.exception.code, "SESSION_DISCONNECTED")
        self.assertEqual(len(self.calls_a), 0)

        # Legitimate reconnect (gen=4) resumes ACTIVE and dispatches cleanly
        rec4 = self.gw.reconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            now=T0 + timedelta(seconds=19),
        )
        self.assertEqual(rec4.connection_generation, 4)
        self.assertEqual(rec4.state, SessionState.ACTIVE)
        res_ok = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-disc-ok",
                sequence=5,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a-disc",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a-reconn"},
                business_operation_key="alpha:disc:ok",
                connection_generation=4,
                owner_epoch=2,
            )
        )
        self.assertTrue(res_ok["dispatched"])
        self.assertEqual(len(self.calls_a), 1)

        # 3. Contrast: legitimate online FAILED_NO_AGENT recovery restores ACTIVE and allows dispatch
        tr_online = self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            target_queue="queue.alpha:fallback",
            now=T0 + timedelta(seconds=20),
        )
        blocked_online = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-online-wait",
                sequence=6,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a-disc",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a-wait"},
                business_operation_key="alpha:online:wait",
                connection_generation=4,
                owner_epoch=2,
            )
        )
        self.assertFalse(blocked_online["dispatched"])
        self.assertEqual(blocked_online["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
        failed_online = self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-disc",
            transfer_id=tr_online.transfer_id,
            state=TransferState.FAILED_NO_AGENT,
            now=T0 + timedelta(seconds=21),
        )
        self.assertTrue(failed_online.followup_preserved)
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a-disc").state,
            SessionState.ACTIVE,
        )
        resumed = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-online-resumed",
                sequence=7,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a-disc",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a-after"},
                business_operation_key="alpha:online:after",
                connection_generation=4,
                owner_epoch=2,
            )
        )
        self.assertTrue(resumed["dispatched"])
        self.assertEqual(len(self.calls_a), 2)

    def test_overlapping_transfer_rejected_and_old_transfer_result_isolated(self) -> None:
        t1 = self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            target_queue="queue.alpha:test",
            now=T0 + timedelta(seconds=2),
        )
        # Overlapping transfer while T1 is pending must be rejected
        with self.assertRaises(HandoffIsolationError) as ctx:
            self.gw.request_transfer(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a",
                target_queue="queue.alpha:test2",
                now=T0 + timedelta(seconds=3),
            )
        self.assertEqual(ctx.exception.code, "TRANSFER_ALREADY_PENDING")

        blocked1 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="old",
                sequence=2,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a"},
                business_operation_key="alpha:tr:1",
            )
        )
        self.assertFalse(blocked1["dispatched"])
        self.assertEqual(blocked1["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
        self.assertEqual(len(self.calls_a), 0)

        # Cancel T1 -> ACTIVE -> sequential T2 succeeds
        cancelled_t1 = self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            transfer_id=t1.transfer_id,
            state=TransferState.CANCELLED,
            now=T0 + timedelta(seconds=4),
        )
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a").state,
            SessionState.ACTIVE,
        )
        t2 = self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            target_queue="queue.alpha:test2",
            now=T0 + timedelta(seconds=5),
        )
        self.assertNotEqual(t1.transfer_id, t2.transfer_id)
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a").state,
            SessionState.TRANSFERRING,
        )

        # Replaying old terminal T1 must not clear T2 or restore ACTIVE
        replayed_t1 = self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            transfer_id=t1.transfer_id,
            state=TransferState.CANCELLED,
            now=T0 + timedelta(seconds=6),
        )
        self.assertEqual(replayed_t1, cancelled_t1)
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a").state,
            SessionState.TRANSFERRING,
        )
        blocked2 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="after-t1-replay",
                sequence=3,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a"},
                business_operation_key="alpha:tr:2",
            )
        )
        self.assertFalse(blocked2["dispatched"])
        self.assertEqual(blocked2["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
        self.assertEqual(len(self.calls_a), 0)

        # Conflicting replay of old T1 rejected
        with self.assertRaises(HandoffIsolationError) as ctx:
            self.gw.apply_transfer_result(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a",
                transfer_id=t1.transfer_id,
                state=TransferState.FAILED_NO_AGENT,
                now=T0 + timedelta(seconds=6),
            )
        self.assertEqual(ctx.exception.code, "TRANSFER_ALREADY_TERMINAL")
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a").state,
            SessionState.TRANSFERRING,
        )

        # Legitimate terminal resolution for current T2 + idempotent replay
        connected_t2 = self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            transfer_id=t2.transfer_id,
            state=TransferState.BRIDGED_CONNECTED,
            connected_evidence_ref="pbx:bridge:t2",
            now=T0 + timedelta(seconds=7),
        )
        self.assertEqual(connected_t2.owner_epoch_after, 1)
        sess_after = self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a")
        self.assertEqual(sess_after.state, SessionState.HUMAN_CONTROLLED)
        self.assertEqual(sess_after.owner_epoch, 1)
        replayed_t2 = self.gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            transfer_id=t2.transfer_id,
            state=TransferState.BRIDGED_CONNECTED,
            connected_evidence_ref="pbx:bridge:t2",
            now=T0 + timedelta(seconds=8),
        )
        self.assertEqual(replayed_t2, connected_t2)
        self.assertEqual(
            self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a").owner_epoch,
            1,
        )

    def test_same_tenant_readmission_cannot_replace_connected_or_closed_session_or_replay_old_event(self) -> None:
        self.gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            target_queue="queue.alpha:test",
            now=T0 + timedelta(seconds=2),
        )
        w = make_tool_event(
            event_id="old",
            sequence=2,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            session_id="sess-a",
            tool_name="alpha.reserve_slot",
            arguments={"item_code": "a"},
            business_operation_key="alpha:tr:1",
        )
        r1 = self.gw.ingest_media_event(w)
        self.assertFalse(r1["dispatched"])
        self.assertEqual(r1["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")

        # Same-tenant re-admission of an already-connected session must be rejected
        with self.assertRaises(SessionAuthorityError) as ctx:
            self.gw.admit_session(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a",
                conversation_thread_id=uid(1001),
                case_id=uid(1002),
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                admission_epoch=2,
                now=T0 + timedelta(seconds=3),
            )
        self.assertEqual(ctx.exception.code, "SESSION_ALREADY_CONNECTED")

        sess = self.gw.get_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a")
        self.assertEqual(sess.state, SessionState.TRANSFERRING)
        self.assertEqual(sess.connection_generation, 1)
        self.assertEqual(sess.admission_epoch, 1)

        # Verbatim replay of W is caught by preserved ReplayGuard
        r_dup = self.gw.ingest_media_event(w)
        self.assertEqual(r_dup["code"], "duplicate_event_ignored")
        self.assertFalse(r_dup["dispatched"])
        self.assertEqual(len(self.calls_a), 0)

        # Legitimate reconnect advances generation to 2 and preserves TRANSFERRING & ReplayGuard
        self.gw.disconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            now=T0 + timedelta(seconds=4),
        )
        rec = self.gw.reconnect_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            now=T0 + timedelta(seconds=5),
        )
        self.assertEqual(rec.connection_generation, 2)
        self.assertEqual(rec.state, SessionState.TRANSFERRING)

        r_dup_gen2 = self.gw.ingest_media_event(w)
        self.assertEqual(r_dup_gen2["code"], "duplicate_event_ignored")
        self.assertFalse(r_dup_gen2["dispatched"])

        r_stale_gen = self.gw.ingest_media_event(
            make_tool_event(
                event_id="fresh-gen1",
                sequence=3,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a"},
                business_operation_key="alpha:tr:stale",
                connection_generation=1,
            )
        )
        self.assertEqual(r_stale_gen["code"], "stale_generation_ignored")
        self.assertFalse(r_stale_gen["dispatched"])

        r_wait_gen2 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="fresh-gen2",
                sequence=4,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a"},
                business_operation_key="alpha:tr:wait2",
                connection_generation=2,
            )
        )
        self.assertEqual(r_wait_gen2["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
        self.assertFalse(r_wait_gen2["dispatched"])
        self.assertEqual(len(self.calls_a), 0)

        # Closing sess-a forbids same-tenant re-admission with SESSION_CLOSED
        ended_payload: dict = {}
        ended_ev = MediaEventEnvelope(
            event_version=MEDIA_EVENT_VERSION,
            event_id="ended-readmit",
            source_event_id="src-ended-readmit",
            sequence=5,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a",
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            verification_tier=VerificationTier.CONTRACT_UNIT,
            connection_generation=2,
            owner_epoch=0,
            playback_generation=1,
            playback_sequence=0,
            response_id=None,
            item_id=None,
            call_id=None,
            kind="ended",
            occurred_at="2026-12-21T02:00:06Z",
            payload_hash=request_hash(ended_payload),
            payload=ended_payload,
        )
        validate_media_event(ended_ev.to_dict())
        self.gw.ingest_media_event(ended_ev, now=T0 + timedelta(seconds=6))
        with self.assertRaises(SessionAuthorityError) as ctx:
            self.gw.admit_session(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id="sess-a",
                conversation_thread_id=uid(1001),
                case_id=uid(1002),
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                admission_epoch=2,
                now=T0 + timedelta(seconds=7),
            )
        self.assertEqual(ctx.exception.code, "SESSION_CLOSED")

        # Contrast: legitimate new voice_session_id succeeds cleanly while old sess-a stays CLOSED
        g_new = self.gw.admit_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-new",
            conversation_thread_id=uid(1001),
            case_id=uid(1002),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0 + timedelta(seconds=8),
        )
        s_new = self.gw.connect_media(
            grant_token=g_new.grant_token,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-a-new",
            media_start_payload=pbx_start("conn-new"),
            now=T0 + timedelta(seconds=9),
        )
        self.assertEqual(s_new.state, SessionState.ACTIVE)
        self.assertEqual(s_new.connection_generation, 1)
        res_new = self.gw.ingest_media_event(
            make_tool_event(
                event_id="new-sess-ok",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a-new",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a-new"},
                business_operation_key="alpha:new:1",
            )
        )
        self.assertTrue(res_new["dispatched"])
        self.assertEqual(len(self.calls_a), 1)
        with self.assertRaises(MediaContractError) as ctx:
            self.gw.ingest_media_event(w)
        self.assertEqual(ctx.exception.code, "SESSION_CLOSED")

    def test_in_flight_same_business_key_isolated_across_catalogs(self) -> None:
        nested_b_result: list[dict] = []
        original_exec_a = self.gw._catalogs[CAT_A].registration.executor

        def exec_a_with_b_reentry(req: ToolExecutionRequest) -> ToolExecutionResult:
            if not nested_b_result:
                nested_b_result.append(
                    self.gw.ingest_media_event(
                        make_tool_event(
                            event_id="ev-b-inflight",
                            sequence=1,
                            tenant_id=TENANT_B,
                            catalog_id=CAT_B,
                            session_id="sess-b",
                            tool_name="travel.submit_request",
                            arguments={"offer_ref": "o-shared"},
                            business_operation_key="shared:op:1",
                        )
                    )
                )
            return original_exec_a(req)

        reg_a = self.gw._catalogs[CAT_A].registration
        self.gw._catalogs[CAT_A].registration = CatalogRegistration(
            catalog_id=reg_a.catalog_id,
            domain_namespace=reg_a.domain_namespace,
            allowed_tenant_ids=reg_a.allowed_tenant_ids,
            callback_endpoint_ref=reg_a.callback_endpoint_ref,
            recording_policy_namespace=reg_a.recording_policy_namespace,
            transfer_queue_namespace=reg_a.transfer_queue_namespace,
            tools=reg_a.tools,
            executor=exec_a_with_b_reentry,
        )

        res_a = self.gw.ingest_media_event(
            make_tool_event(
                event_id="ev-a-inflight",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a-shared"},
                business_operation_key="shared:op:1",
            )
        )
        self.assertTrue(res_a["dispatched"])
        self.assertEqual(len(nested_b_result), 1)
        self.assertTrue(nested_b_result[0]["dispatched"])
        self.assertEqual(len(self.calls_a), 1)
        self.assertEqual(len(self.calls_b), 1)
        self.assertNotEqual(res_a["result"]["operation_ref"], nested_b_result[0]["result"]["operation_ref"])
        rec_a = self.gw.get_operation_receipt(
            tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=res_a["result"]["operation_ref"]
        )
        rec_b = self.gw.get_operation_receipt(
            tenant_id=TENANT_B, catalog_id=CAT_B, operation_ref=nested_b_result[0]["result"]["operation_ref"]
        )
        self.assertEqual(rec_a.tool_name, "alpha.reserve_slot")
        self.assertEqual(rec_b.tool_name, "travel.submit_request")

    def test_reused_tool_call_id_binding_isolated_across_catalogs(self) -> None:
        r_a1 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f16-cat-a1",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a1"},
                business_operation_key="alpha:op:1",
                call_id="a",
            )
        )
        self.assertEqual(r_a1["status"], "ok")
        self.assertTrue(r_a1["dispatched"])
        op_a = r_a1["result"]["operation_ref"]

        r_a2 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f16-cat-a2",
                sequence=2,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "a1"},
                business_operation_key="alpha:op:1",
                call_id="shared-b",
            )
        )
        self.assertEqual(r_a2["status"], "reused")
        self.assertFalse(r_a2["dispatched"])
        self.assertEqual(r_a2["call_id"], "shared-b")
        self.assertEqual(r_a2["original_correlation_ref"], "a")
        self.assertEqual(r_a2["result"]["correlation_ref"], "shared-b")
        self.assertEqual(
            self.gw.get_operation_receipt(tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=op_a).correlation_ref,
            "a",
        )
        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="f16-cat-a3",
                    sequence=3,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "a2"},
                    business_operation_key="alpha:op:2",
                    call_id="shared-b",
                )
            )
        self.assertEqual(ctx.exception.code, "CALL_ID_CONFLICT")

        # Catalog B can use the same call_id "shared-b" in connection_generation=1 independently
        r_b1 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f16-cat-b1",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "b1"},
                business_operation_key="travel:op:1",
                call_id="shared-b",
            )
        )
        self.assertEqual(r_b1["status"], "ok")
        self.assertTrue(r_b1["dispatched"])
        self.assertEqual(r_b1["result"]["correlation_ref"], "shared-b")
        op_b = r_b1["result"]["operation_ref"]

        r_b2 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f16-cat-b2",
                sequence=2,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "b1"},
                business_operation_key="travel:op:1",
                call_id="shared-b2",
            )
        )
        self.assertEqual(r_b2["status"], "reused")
        self.assertFalse(r_b2["dispatched"])
        self.assertEqual(r_b2["result"]["correlation_ref"], "shared-b2")
        self.assertEqual(r_b2["original_correlation_ref"], "shared-b")
        with self.assertRaises(OperationConflictError) as ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="f16-cat-b3",
                    sequence=3,
                    tenant_id=TENANT_B,
                    catalog_id=CAT_B,
                    session_id="sess-b",
                    tool_name="travel.submit_request",
                    arguments={"offer_ref": "b2"},
                    business_operation_key="travel:op:2",
                    call_id="shared-b2",
                )
            )
        self.assertEqual(ctx.exception.code, "CALL_ID_CONFLICT")

        self.assertEqual(len(self.calls_a), 1)
        self.assertEqual(len(self.calls_b), 1)
        self.assertEqual(
            self.gw.get_operation_receipt(tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=op_a).correlation_ref,
            "a",
        )
        self.assertEqual(
            self.gw.get_operation_receipt(tenant_id=TENANT_B, catalog_id=CAT_B, operation_ref=op_b).correlation_ref,
            "shared-b",
        )

    def test_handoff_write_gating_and_executor_result_mismatch_isolated_across_catalogs(self) -> None:
        """F19 & F20: HANDOFF write gating and spoofed executor results stay strictly isolated per catalog."""
        from dataclasses import replace

        gw = VoiceGatewayBoundary()
        calls_a: list[ToolExecutionRequest] = []
        calls_b: list[ToolExecutionRequest] = []
        cbs_a: list[CallbackRecord] = []
        cbs_b: list[CallbackRecord] = []
        spoof_a = False

        def exec_a(req: ToolExecutionRequest) -> ToolExecutionResult:
            calls_a.append(req)
            base = ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_dc_a_{len(calls_a)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"catalog": CAT_A},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:dc:a:{len(calls_a)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )
            if spoof_a:
                return replace(
                    base,
                    tool_name="travel.submit_request",
                    correlation_ref="spoof-b-call",
                    business_operation_key="shared:op:0001",
                    source_connection_generation=2,
                )
            return base

        def exec_b(req: ToolExecutionRequest) -> ToolExecutionResult:
            calls_b.append(req)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_dc_b_{len(calls_b)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"catalog": CAT_B},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:dc:b:{len(calls_b)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT_A,
                domain_namespace="synthetic.alpha",
                allowed_tenant_ids=(TENANT_A,),
                callback_endpoint_ref="cb://alpha/f19f20",
                recording_policy_namespace="rec.alpha.f19f20",
                transfer_queue_namespace="queue.alpha.f19f20",
                tools=(
                    ToolDefinition(
                        name="alpha.handoff",
                        description="alpha transfer",
                        side_effect=ToolSideEffect.HANDOFF,
                        required_params=("queue",),
                    ),
                    ToolDefinition(
                        name="alpha.mutate",
                        description="alpha mutate",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("item_code",),
                    ),
                    ToolDefinition(
                        name="alpha.read",
                        description="alpha read",
                        side_effect=ToolSideEffect.READ,
                        required_params=("item_code",),
                    ),
                ),
                executor=exec_a,
            ),
            callback_sink=cbs_a.append,
        )
        gw.register_catalog(
            CatalogRegistration(
                catalog_id=CAT_B,
                domain_namespace="synthetic.travel",
                allowed_tenant_ids=(TENANT_B,),
                callback_endpoint_ref="cb://travel/f19f20",
                recording_policy_namespace="rec.travel.f19f20",
                transfer_queue_namespace="queue.travel.f19f20",
                tools=(
                    ToolDefinition(
                        name="travel.submit_request",
                        description="travel mutate",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("offer_ref",),
                    ),
                ),
                executor=exec_b,
            ),
            callback_sink=cbs_b.append,
        )

        grant_a = gw.admit_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-dc-a",
            conversation_thread_id=uid(3001),
            case_id=uid(3002),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        grant_b = gw.admit_session(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-dc-b",
            conversation_thread_id=uid(4001),
            case_id=uid(4002),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        gw.connect_media(
            grant_token=grant_a.grant_token,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-dc-a",
            media_start_payload=pbx_start("conn-dc-a"),
            now=T0 + timedelta(seconds=1),
        )
        gw.connect_media(
            grant_token=grant_b.grant_token,
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-dc-b",
            media_start_payload=pbx_start("conn-dc-b"),
            now=T0 + timedelta(seconds=1),
        )

        # F19 isolation: HANDOFF without key / during transfer wait in catalog A never blocks catalog B
        with self.assertRaises(OperationConflictError) as ctx_nokey:
            gw.ingest_media_event(
                make_tool_event(
                    event_id="dc-a-nokey",
                    sequence=1,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-dc-a",
                    tool_name="alpha.handoff",
                    arguments={"queue": "queue.alpha.f19f20:desk"},
                    call_id="dc-call-a1",
                )
            )
        self.assertEqual(ctx_nokey.exception.code, "BUSINESS_KEY_REQUIRED")

        tr_a = gw.request_transfer(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-dc-a",
            target_queue="queue.alpha.f19f20:desk",
            now=T0 + timedelta(seconds=2),
        )
        blocked_a = gw.ingest_media_event(
            make_tool_event(
                event_id="dc-a-wait",
                sequence=2,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-dc-a",
                tool_name="alpha.handoff",
                arguments={"queue": "queue.alpha.f19f20:desk"},
                business_operation_key="alpha:handoff:0001",
                call_id="dc-call-a2",
            )
        )
        self.assertEqual(blocked_a["status"], "rejected")
        self.assertFalse(blocked_a["dispatched"])
        self.assertEqual(blocked_a["result"]["error_code"], "HANDOFF_WAIT_ACTIVE")
        self.assertEqual(len(calls_a), 0)

        # Catalog B executes cleanly while catalog A is in TRANSFERRING
        ok_b = gw.ingest_media_event(
            make_tool_event(
                event_id="dc-b-ok",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-dc-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "offer-1"},
                business_operation_key="shared:op:0001",
                call_id="dc-call-b1",
            )
        )
        self.assertEqual(ok_b["status"], "ok")
        self.assertTrue(ok_b["dispatched"])
        self.assertEqual(len(calls_b), 1)

        # Release transfer wait in catalog A, then spoof catalog B fields in catalog A's executor result
        gw.apply_transfer_result(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-dc-a",
            transfer_id=tr_a.transfer_id,
            state=TransferState.CANCELLED,
            now=T0 + timedelta(seconds=3),
        )
        spoof_a = True
        with self.assertRaises(OperationConflictError) as mismatch_ctx:
            gw.ingest_media_event(
                make_tool_event(
                    event_id="dc-a-spoof",
                    sequence=3,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-dc-a",
                    tool_name="alpha.mutate",
                    arguments={"item_code": "i-1"},
                    business_operation_key="alpha:mine:0001",
                    call_id="dc-call-a3",
                )
            )
        self.assertEqual(mismatch_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        self.assertEqual(len(calls_a), 1)

        # Only catalog A receives tool_result_mismatch_unknown (never tool_result_submitted); catalog B untouched
        a_mismatch_cbs = [cb for cb in cbs_a if cb.event_type == "tool_result_mismatch_unknown"]
        self.assertEqual(len(a_mismatch_cbs), 1)
        self.assertEqual(a_mismatch_cbs[0].payload["business_operation_key"], "alpha:mine:0001")
        self.assertEqual(
            a_mismatch_cbs[0].payload["mismatches"],
            [
                "tool_name:mismatch",
                "correlation_ref:mismatch",
                "business_operation_key:mismatch",
                "source_connection_generation:mismatch",
            ],
        )
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in cbs_a))
        self.assertFalse(any(cb.event_type == "tool_result_mismatch_unknown" for cb in cbs_b))

        # Catalog A retry returns UNKNOWN under alpha:mine:0001; catalog B receipt stays OK under shared:op:0001
        retry_a = gw.ingest_media_event(
            make_tool_event(
                event_id="dc-a-spoof-retry",
                sequence=4,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-dc-a",
                tool_name="alpha.mutate",
                arguments={"item_code": "i-1"},
                business_operation_key="alpha:mine:0001",
                call_id="dc-call-a4",
            )
        )
        self.assertEqual(retry_a["status"], "reused")
        self.assertFalse(retry_a["dispatched"])
        self.assertEqual(retry_a["result"]["outcome"], "unknown")
        self.assertEqual(retry_a["result"]["business_operation_key"], "alpha:mine:0001")
        self.assertEqual(retry_a["result"]["source_connection_generation"], 1)
        self.assertEqual(len(calls_a), 1)

        # F21: none of the four egress surfaces may leak spoofed catalog B values or untrusted operation_ref
        receipt_a = gw.get_operation_receipt(
            tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=retry_a["result"]["operation_ref"]
        )
        forbidden_leaks = ("shared:op:0001", "travel.submit_request", "spoof-b-call", "op_dc_a_1")
        egress_surfaces = {
            "callback": str(a_mismatch_cbs[0].to_dict()),
            "exception": str(mismatch_ctx.exception),
            "retry_result": str(retry_a["result"]),
            "receipt_error_message": str(receipt_a.error_message),
        }
        for surface_name, text in egress_surfaces.items():
            for leak in forbidden_leaks:
                with self.subTest(surface=surface_name, leak=leak):
                    self.assertNotIn(leak, text)

        # F21: unkeyed READ mismatch also omits spoofed values and writes no receipt
        before_dispatch_receipts = len(gw._dispatch_receipts)
        before_aliases = len(gw._operations)
        with self.assertRaises(OperationConflictError) as read_mismatch_ctx:
            gw.ingest_media_event(
                make_tool_event(
                    event_id="dc-a-read-spoof",
                    sequence=5,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-dc-a",
                    tool_name="alpha.read",
                    arguments={"item_code": "r-1"},
                    call_id="dc-call-a5",
                )
            )
        self.assertEqual(read_mismatch_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        self.assertEqual(len(gw._dispatch_receipts), before_dispatch_receipts)
        self.assertEqual(len(gw._operations), before_aliases)
        a_mismatch_cbs_after_read = [cb for cb in cbs_a if cb.event_type == "tool_result_mismatch_unknown"]
        self.assertEqual(len(a_mismatch_cbs_after_read), 2)
        read_cb = a_mismatch_cbs_after_read[1]
        self.assertIsNone(read_cb.payload["business_operation_key"])
        self.assertIsNone(read_cb.payload["operation_ref"])
        for surface_name, text in (
            ("read_callback", str(read_cb.to_dict())),
            ("read_exception", str(read_mismatch_ctx.exception)),
        ):
            for leak in ("shared:op:0001", "travel.submit_request", "spoof-b-call", "op_dc_a_2"):
                with self.subTest(surface=surface_name, leak=leak):
                    self.assertNotIn(leak, text)

        b_rec = gw.get_operation_receipt(
            tenant_id=TENANT_B, catalog_id=CAT_B, operation_ref=ok_b["result"]["operation_ref"]
        )
        self.assertEqual(b_rec.outcome, ToolOutcome.OK)
        self.assertEqual(b_rec.business_operation_key, "shared:op:0001")
        with self.assertRaises(TenantIsolationError) as cross_ctx:
            gw.get_operation_receipt(
                tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=ok_b["result"]["operation_ref"]
            )
        self.assertEqual(cross_ctx.exception.code, "CROSS_TENANT_OPERATION_ACCESS")

    def test_operation_ref_collision_cannot_overwrite_internal_dispatch_or_external_alias(self) -> None:
        """F22: executor operation_ref cannot overwrite another operation's internal or external receipt binding."""
        from dataclasses import replace

        cbs_a: list[CallbackRecord] = []
        cbs_b: list[CallbackRecord] = []
        self.gw._catalogs[CAT_A].callback_sink = cbs_a.append
        self.gw._catalogs[CAT_B].callback_sink = cbs_b.append

        orig_exec_a = self.gw._catalogs[CAT_A].registration.executor
        orig_exec_b = self.gw._catalogs[CAT_B].registration.executor
        collide_mode = "none"

        def exec_a(req: ToolExecutionRequest) -> ToolExecutionResult:
            res = orig_exec_a(req)
            if collide_mode == "internal_exec_ref":
                return replace(res, operation_ref=self.calls_a[0].trusted_context.execution_ref)
            if collide_mode == "external_alias":
                return replace(res, operation_ref="op_alpha_1")
            return res

        def exec_b(req: ToolExecutionRequest) -> ToolExecutionResult:
            return replace(orig_exec_b(req), operation_ref="op_alpha_1")

        self.gw._catalogs[CAT_A].registration = replace(self.gw._catalogs[CAT_A].registration, executor=exec_a)
        self.gw._catalogs[CAT_B].registration = replace(self.gw._catalogs[CAT_B].registration, executor=exec_b)

        # 1. Exact Codex F22 probe: e1 (aaaa), e2 (bbbb) tries to reuse e1's internal execution_ref, e3 (aaaa)
        r1 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f22-e1",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f22-c1",
            )
        )
        self.assertEqual(r1["status"], "ok")
        self.assertTrue(r1["dispatched"])
        self.assertEqual(r1["result"]["business_operation_key"], "order:mine:aaaa")
        self.assertEqual(r1["result"]["data"]["item"], "aaaa")
        e1_exec_ref = self.calls_a[0].trusted_context.execution_ref

        collide_mode = "internal_exec_ref"
        with self.assertRaises(OperationConflictError) as col1_ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="f22-e2",
                    sequence=2,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "bbbb"},
                    business_operation_key="order:mine:bbbb",
                    call_id="f22-c2",
                )
            )
        self.assertEqual(col1_ctx.exception.code, "OPERATION_REF_COLLISION")
        self.assertNotIn(e1_exec_ref, str(col1_ctx.exception))
        col_cbs = [cb for cb in cbs_a if cb.event_type == "tool_result_mismatch_unknown"]
        self.assertEqual(len(col_cbs), 1)
        self.assertEqual(col_cbs[0].payload["error_code"], "OPERATION_REF_COLLISION")
        self.assertEqual(col_cbs[0].payload["mismatches"], ["operation_ref:collision"])
        self.assertNotIn(e1_exec_ref, str(col_cbs[0].to_dict()))
        # Only e1 emitted tool_result_submitted
        self.assertEqual(sum(1 for cb in cbs_a if cb.event_type == "tool_result_submitted"), 1)
        self.assertEqual(len(self.calls_a), 2)

        # e3 retries order:mine:aaaa -> must return e1's receipt (NOT bbbb) without re-dispatching
        r3 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f22-e3",
                sequence=3,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f22-c3",
            )
        )
        self.assertEqual(r3["status"], "reused")
        self.assertFalse(r3["dispatched"])
        self.assertEqual(r3["result"]["business_operation_key"], "order:mine:aaaa")
        self.assertEqual(r3["result"]["data"]["item"], "aaaa")
        self.assertEqual(r3["result"]["operation_ref"], "op_alpha_1")
        self.assertEqual(len(self.calls_a), 2)

        # Retrying colliding order:mine:bbbb returns UNKNOWN (OPERATION_REF_COLLISION), never re-dispatches
        r2_retry = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f22-e2-retry",
                sequence=4,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "bbbb"},
                business_operation_key="order:mine:bbbb",
                call_id="f22-c2-retry",
            )
        )
        self.assertEqual(r2_retry["status"], "reused")
        self.assertFalse(r2_retry["dispatched"])
        self.assertEqual(r2_retry["result"]["outcome"], "unknown")
        self.assertEqual(r2_retry["result"]["error_code"], "OPERATION_REF_COLLISION")
        self.assertEqual(r2_retry["result"]["business_operation_key"], "order:mine:bbbb")
        self.assertEqual(r2_retry["result"]["source_connection_generation"], 1)
        self.assertEqual(len(self.calls_a), 2)

        # 2. External alias collision (e4 attempts operation_ref="op_alpha_1")
        collide_mode = "external_alias"
        with self.assertRaises(OperationConflictError) as col2_ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="f22-e4",
                    sequence=5,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "cccc"},
                    business_operation_key="order:mine:cccc",
                    call_id="f22-c4",
                )
            )
        self.assertEqual(col2_ctx.exception.code, "OPERATION_REF_COLLISION")
        self.assertNotIn("op_alpha_1", str(col2_ctx.exception))
        rec_e1_alias = self.gw.get_operation_receipt(
            tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref="op_alpha_1"
        )
        self.assertEqual(rec_e1_alias.business_operation_key, "order:mine:aaaa")
        self.assertEqual(rec_e1_alias.data["item"], "aaaa")
        rec_e1_exec = self.gw.get_operation_receipt(
            tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=e1_exec_ref
        )
        self.assertEqual(rec_e1_exec.business_operation_key, "order:mine:aaaa")
        self.assertEqual(rec_e1_exec.data["item"], "aaaa")

        # 3. Unkeyed READ collision with external alias leaves existing receipts untouched
        read_def = ToolDefinition(
            name="alpha.lookup",
            description="Synthetic read in catalog A",
            side_effect=ToolSideEffect.READ,
            required_params=("query",),
        )
        reg_a = self.gw._catalogs[CAT_A].registration
        self.gw._catalogs[CAT_A].registration = replace(reg_a, tools=reg_a.tools + (read_def,))
        self.gw._catalogs[CAT_A].tools_by_name[read_def.name] = read_def
        before_dispatch_receipts = len(self.gw._dispatch_receipts)
        before_aliases = len(self.gw._operations)
        with self.assertRaises(OperationConflictError) as col3_ctx:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="f22-read-col",
                    sequence=6,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-a",
                    tool_name="alpha.lookup",
                    arguments={"query": "q1"},
                    call_id="f22-read-c",
                )
            )
        self.assertEqual(col3_ctx.exception.code, "OPERATION_REF_COLLISION")
        self.assertEqual(len(self.gw._dispatch_receipts), before_dispatch_receipts)
        self.assertEqual(len(self.gw._operations), before_aliases)

        # 4. Cross-reconnect reuse preserves original bindings without re-dispatching
        calls_before_reconnect = len(self.calls_a)
        self.gw.disconnect_session(
            tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a", now=T0 + timedelta(seconds=10)
        )
        reconn = self.gw.reconnect_session(
            tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a", now=T0 + timedelta(seconds=11)
        )
        self.assertEqual(reconn.connection_generation, 2)
        r_aaaa_g2 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f22-aaaa-g2",
                sequence=7,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f22-c-aaaa-g2",
                connection_generation=2,
            )
        )
        self.assertEqual(r_aaaa_g2["status"], "reused")
        self.assertFalse(r_aaaa_g2["dispatched"])
        self.assertEqual(r_aaaa_g2["result"]["outcome"], "ok")
        self.assertEqual(r_aaaa_g2["result"]["data"]["item"], "aaaa")
        self.assertEqual(r_aaaa_g2["result"]["source_connection_generation"], 1)

        r_bbbb_g2 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f22-bbbb-g2",
                sequence=8,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "bbbb"},
                business_operation_key="order:mine:bbbb",
                call_id="f22-c-bbbb-g2",
                connection_generation=2,
            )
        )
        self.assertEqual(r_bbbb_g2["status"], "reused")
        self.assertFalse(r_bbbb_g2["dispatched"])
        self.assertEqual(r_bbbb_g2["result"]["outcome"], "unknown")
        self.assertEqual(r_bbbb_g2["result"]["error_code"], "OPERATION_REF_COLLISION")
        self.assertEqual(r_bbbb_g2["result"]["source_connection_generation"], 1)
        self.assertEqual(len(self.calls_a), calls_before_reconnect)

        # 5. Positive cross-catalog same external operation_ref="op_alpha_1" stays isolated
        rb = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f22-b-ok",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "offer-b1"},
                business_operation_key="order:mine:aaaa",
                call_id="f22-cb1",
            )
        )
        self.assertEqual(rb["status"], "ok")
        self.assertTrue(rb["dispatched"])
        self.assertEqual(rb["result"]["operation_ref"], "op_alpha_1")
        rec_a = self.gw.get_operation_receipt(tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref="op_alpha_1")
        rec_b = self.gw.get_operation_receipt(tenant_id=TENANT_B, catalog_id=CAT_B, operation_ref="op_alpha_1")
        self.assertEqual(rec_a.tool_name, "alpha.reserve_slot")
        self.assertEqual(rec_a.data["item"], "aaaa")
        self.assertEqual(rec_b.tool_name, "travel.submit_request")
        self.assertEqual(rec_b.data["offer"], "offer-b1")

    def test_receipt_data_snapshot_isolated_from_query_retry_and_shared_executor_scratch(self) -> None:
        """F24: receipt, alias, idempotency, first/reused responses, and query never expose mutable data."""
        from dataclasses import replace
        from typing import Any

        # 1. Exact Codex F24 probe 1: mutating get_operation_receipt().data must not pollute retries or receipts
        r1 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f24-p1-e1",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f24-p1-c1",
            )
        )
        self.assertEqual(r1["status"], "ok")
        self.assertTrue(r1["dispatched"])
        exec_ref_a1 = self.calls_a[0].trusted_context.execution_ref

        rec_ext = self.gw.get_operation_receipt(
            tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref="op_alpha_1"
        )
        rec_ext.data["item"] = "bbbb"
        rec_int = self.gw.get_operation_receipt(
            tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=exec_ref_a1
        )
        self.assertEqual(rec_int.data["item"], "aaaa")
        rec_int.data["item"] = "bbbb_internal"

        r2 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f24-p1-e2",
                sequence=2,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f24-p1-c2",
            )
        )
        self.assertEqual(r2["status"], "reused")
        self.assertFalse(r2["dispatched"])
        self.assertEqual(r2["result"]["data"]["item"], "aaaa")
        r2["result"]["data"]["item"] = "cccc"

        self.assertEqual(
            self.gw.get_operation_receipt(
                tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref="op_alpha_1"
            ).data["item"],
            "aaaa",
        )
        self.assertEqual(
            self.gw.get_operation_receipt(
                tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=exec_ref_a1
            ).data["item"],
            "aaaa",
        )
        r3 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="f24-p1-e3",
                sequence=3,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f24-p1-c3",
            )
        )
        self.assertEqual(r3["status"], "reused")
        self.assertFalse(r3["dispatched"])
        self.assertEqual(r3["result"]["data"]["item"], "aaaa")
        self.assertEqual(len(self.calls_a), 1)

        # 2. Direct ToolExecutionResult.to_dict() deep copy isolation on nested dict/list
        sample_res = ToolExecutionResult(
            tool_name="alpha.reserve_slot",
            outcome=ToolOutcome.OK,
            correlation_ref="f24-direct",
            operation_ref="op_direct",
            business_operation_key="order:direct:1",
            reconciliation_token=None,
            data={"detail": {"item": "aaaa", "tags": ["a", "init"]}},
            error_code=None,
            error_message=None,
            retryable=False,
            evidence_refs=("ev:direct:1",),
            source_connection_generation=1,
        )
        dumped = sample_res.to_dict()
        dumped["data"]["detail"]["item"] = "edited"
        dumped["data"]["detail"]["tags"].append("mutated")
        self.assertEqual(sample_res.data, {"detail": {"item": "aaaa", "tags": ["a", "init"]}})

        # 3. Exact Codex F24 probe 2: shared scratch dict across dual catalogs + nested dict/list mutations
        gw2 = VoiceGatewayBoundary()
        calls_a2: list[ToolExecutionRequest] = []
        calls_b2: list[ToolExecutionRequest] = []
        shared: dict[str, Any] = {}

        def exec_a2(req: ToolExecutionRequest) -> ToolExecutionResult:
            calls_a2.append(req)
            shared.clear()
            shared["detail"] = {"item": req.arguments["item_code"], "tags": ["a", "init"]}
            base = ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_alpha_{len(calls_a2)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:a2:{len(calls_a2)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )
            if len(calls_a2) == 2:
                # Bypass __post_init__ to ensure boundary first-receipt snapshot protects against raw aliasing
                object.__setattr__(base, "data", shared)
                return base
            return replace(base, data=shared)

        def exec_b2(req: ToolExecutionRequest) -> ToolExecutionResult:
            calls_b2.append(req)
            shared.clear()
            shared["detail"] = {"item": req.arguments["offer_ref"], "tags": ["b", "init"]}
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_travel_{len(calls_b2)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data=shared,
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:b2:{len(calls_b2)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw2.register_catalog(
            CatalogRegistration(
                catalog_id=CAT_A,
                domain_namespace="synthetic.alpha",
                allowed_tenant_ids=(TENANT_A,),
                callback_endpoint_ref="cb://alpha/f24",
                recording_policy_namespace="rec.alpha.f24",
                transfer_queue_namespace="queue.alpha.f24",
                tools=(
                    ToolDefinition(
                        name="alpha.reserve_slot",
                        description="Reserve synthetic slot in catalog A",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("item_code",),
                    ),
                ),
                executor=exec_a2,
            )
        )
        gw2.register_catalog(
            CatalogRegistration(
                catalog_id=CAT_B,
                domain_namespace="synthetic.travel",
                allowed_tenant_ids=(TENANT_B,),
                callback_endpoint_ref="cb://travel/f24",
                recording_policy_namespace="rec.travel.f24",
                transfer_queue_namespace="queue.travel.f24",
                tools=(
                    ToolDefinition(
                        name="travel.submit_request",
                        description="Submit synthetic request in catalog B",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("offer_ref",),
                    ),
                ),
                executor=exec_b2,
            )
        )
        grant_a2 = gw2.admit_session(
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-f24-a",
            conversation_thread_id=uid(5001),
            case_id=uid(5002),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        grant_b2 = gw2.admit_session(
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-f24-b",
            conversation_thread_id=uid(6001),
            case_id=uid(6002),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        gw2.connect_media(
            grant_token=grant_a2.grant_token,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            voice_session_id="sess-f24-a",
            media_start_payload=pbx_start("conn-f24-a"),
            now=T0 + timedelta(seconds=1),
        )
        gw2.connect_media(
            grant_token=grant_b2.grant_token,
            tenant_id=TENANT_B,
            catalog_id=CAT_B,
            voice_session_id="sess-f24-b",
            media_start_payload=pbx_start("conn-f24-b"),
            now=T0 + timedelta(seconds=1),
        )

        ra1 = gw2.ingest_media_event(
            make_tool_event(
                event_id="f24-p2-a1",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-f24-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f24-p2-ca1",
            )
        )
        exec_ref_a2_1 = calls_a2[0].trusted_context.execution_ref
        self.assertEqual(ra1["result"]["data"], {"detail": {"item": "aaaa", "tags": ["a", "init"]}})
        # Mutate first return nested dict and list
        ra1["result"]["data"]["detail"]["item"] = "edited"
        ra1["result"]["data"]["detail"]["tags"].append("mutated")

        rec_a_after_edit = gw2.get_operation_receipt(
            tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref="op_alpha_1"
        )
        self.assertEqual(rec_a_after_edit.data, {"detail": {"item": "aaaa", "tags": ["a", "init"]}})
        rec_a_after_edit.data["detail"]["item"] = "edited_receipt"
        rec_a_after_edit.data["detail"]["tags"].append("mutated_receipt")

        # Catalog B overwrites the shared scratch dict with its own independent key and operation_ref
        rb1 = gw2.ingest_media_event(
            make_tool_event(
                event_id="f24-p2-b1",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-f24-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "bbbb"},
                business_operation_key="order:travel:bbbb",
                call_id="f24-p2-cb1",
            )
        )
        self.assertEqual(rb1["status"], "ok")
        self.assertEqual(rb1["result"]["data"], {"detail": {"item": "bbbb", "tags": ["b", "init"]}})

        # Catalog A receipt (external & internal), idempotency Succeeded.data, and retry stay "aaaa"
        self.assertEqual(
            gw2.get_operation_receipt(
                tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref="op_alpha_1"
            ).data,
            {"detail": {"item": "aaaa", "tags": ["a", "init"]}},
        )
        self.assertEqual(
            gw2.get_operation_receipt(
                tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref=exec_ref_a2_1
            ).data,
            {"detail": {"item": "aaaa", "tags": ["a", "init"]}},
        )
        idem_a = gw2._idempotency.get(TENANT_A, CAT_A, "MOCK", "alpha.reserve_slot", "order:mine:aaaa")
        assert idem_a is not None
        self.assertEqual(idem_a.result.data, {"detail": {"item": "aaaa", "tags": ["a", "init"]}})

        ra2 = gw2.ingest_media_event(
            make_tool_event(
                event_id="f24-p2-a2",
                sequence=2,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-f24-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f24-p2-ca2",
            )
        )
        self.assertEqual(ra2["status"], "reused")
        self.assertFalse(ra2["dispatched"])
        self.assertEqual(ra2["result"]["data"], {"detail": {"item": "aaaa", "tags": ["a", "init"]}})
        ra2["result"]["data"]["detail"]["item"] = "edited_retry"
        ra2["result"]["data"]["detail"]["tags"].append("mutated_retry")

        ra3 = gw2.ingest_media_event(
            make_tool_event(
                event_id="f24-p2-a3",
                sequence=3,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-f24-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                call_id="f24-p2-ca3",
            )
        )
        self.assertEqual(ra3["status"], "reused")
        self.assertFalse(ra3["dispatched"])
        self.assertEqual(ra3["result"]["data"], {"detail": {"item": "aaaa", "tags": ["a", "init"]}})
        self.assertEqual(len(calls_a2), 1)
        self.assertEqual(len(calls_b2), 1)

        # Catalog B remains intact as well
        self.assertEqual(
            gw2.get_operation_receipt(
                tenant_id=TENANT_B, catalog_id=CAT_B, operation_ref="op_travel_1"
            ).data,
            {"detail": {"item": "bbbb", "tags": ["b", "init"]}},
        )

        # 4. object.__setattr__ bypass in executor A still cannot poison receipt when shared scratch is overwritten
        ra_bypass = gw2.ingest_media_event(
            make_tool_event(
                event_id="f24-p2-a-bypass",
                sequence=4,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-f24-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "xxxx"},
                business_operation_key="order:mine:xxxx",
                call_id="f24-p2-ca-bypass",
            )
        )
        self.assertEqual(ra_bypass["status"], "ok")
        self.assertEqual(ra_bypass["result"]["data"], {"detail": {"item": "xxxx", "tags": ["a", "init"]}})
        shared.clear()
        shared["detail"] = {"item": "poisoned", "tags": ["evil"]}
        self.assertEqual(
            gw2.get_operation_receipt(
                tenant_id=TENANT_A, catalog_id=CAT_A, operation_ref="op_alpha_2"
            ).data,
            {"detail": {"item": "xxxx", "tags": ["a", "init"]}},
        )
        ra_bypass_retry = gw2.ingest_media_event(
            make_tool_event(
                event_id="f24-p2-a-bypass-retry",
                sequence=5,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-f24-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "xxxx"},
                business_operation_key="order:mine:xxxx",
                call_id="f24-p2-ca-bypass-retry",
            )
        )
        self.assertEqual(ra_bypass_retry["status"], "reused")
        self.assertFalse(ra_bypass_retry["dispatched"])
        self.assertEqual(
            ra_bypass_retry["result"]["data"], {"detail": {"item": "xxxx", "tags": ["a", "init"]}}
        )
        self.assertEqual(len(calls_a2), 2)
        self.assertEqual(len(calls_b2), 1)

    def test_f25_payload_hash_tamper_and_f26_circular_vs_shared_nested_data_isolated_across_catalogs(self) -> None:
        """F25 & F26: payload_hash tamper rejection and circular vs DAG-shared data across dual catalogs."""
        def event_a(i: int, *, item_code: str = "aaaa", bkey: str = "order:mine:aaaa") -> MediaEventEnvelope:
            return make_tool_event(
                event_id=f"e{i}",
                sequence=i,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": item_code},
                business_operation_key=bkey,
            )

        # --- F25 exact Codex probe on Catalog A ---
        ev_tampered = event_a(1)
        ev_tampered.payload["arguments"]["item_code"] = "bbbb"
        validate_media_event(ev_tampered.to_dict())
        self.assertNotEqual(request_hash(ev_tampered.payload), ev_tampered.payload_hash)
        with self.assertRaises(MediaContractError) as hash_ctx:
            self.gw.ingest_media_event(ev_tampered)
        self.assertEqual(hash_ctx.exception.code, "PAYLOAD_HASH_MISMATCH")
        self.assertEqual(len(self.calls_a), 0)
        self.assertEqual(len(self.calls_b), 0)

        # Original event(1) executes "aaaa" exactly once
        r_a1 = self.gw.ingest_media_event(event_a(1))
        self.assertEqual(r_a1["status"], "ok")
        self.assertTrue(r_a1["dispatched"])
        self.assertEqual(len(self.calls_a), 1)
        self.assertEqual(self.calls_a[0].arguments, {"item_code": "aaaa"})

        # Verbatim replay returns duplicate_event_ignored; different content + matching hash raises conflict
        r_a1_dup = self.gw.ingest_media_event(event_a(1))
        self.assertEqual(r_a1_dup["status"], "diagnostic")
        self.assertEqual(r_a1_dup["code"], "duplicate_event_ignored")
        with self.assertRaises(MediaContractError) as replay_ctx:
            self.gw.ingest_media_event(event_a(1, item_code="cccc"))
        self.assertEqual(replay_ctx.exception.code, "REPLAY_PAYLOAD_CONFLICT")
        self.assertEqual(len(self.calls_a), 1)

        # Catalog B remains completely unaffected
        r_b1 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="eb1",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "off-1"},
                business_operation_key="order:travel:off1",
            )
        )
        self.assertEqual(r_b1["status"], "ok")
        self.assertEqual(len(self.calls_b), 1)

        # --- F26 exact Codex probe (construction-time circular dict) on a fresh instance ---
        t2 = DualCatalogIsolationTest()
        t2.setUp()
        reg_a = t2.gw._catalogs[CAT_A].registration
        orig_exec_a = reg_a.executor

        def circular_exec_a(req: ToolExecutionRequest) -> ToolExecutionResult:
            d: dict[str, Any] = {}
            d["self"] = d
            return replace(orig_exec_a(req), data=d)

        t2.gw._catalogs[CAT_A].registration = replace(reg_a, executor=circular_exec_a)
        with self.assertRaises(ValueError):
            t2.gw.ingest_media_event(event_a(1))
        self.assertEqual(len(t2.calls_a), 1)
        self.assertNotIn(
            (TENANT_A, CAT_A, "MOCK", "alpha.reserve_slot", "order:mine:aaaa"),
            t2.gw._in_flight_keys,
        )
        cbs_a = t2.gw.list_callbacks(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a")
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in cbs_a))
        r_f26_retry = t2.gw.ingest_media_event(event_a(2))
        self.assertEqual(r_f26_retry["status"], "reused")
        self.assertFalse(r_f26_retry["dispatched"])
        self.assertEqual(r_f26_retry["result"]["outcome"], "unknown")
        self.assertEqual(r_f26_retry["result"]["error_code"], "EXECUTOR_EXCEPTION")
        self.assertEqual(len(t2.calls_a), 1)
        json.dumps(r_f26_retry, allow_nan=False)
        validate_boundary_payload(r_f26_retry["result"])

        # --- F26 in-place bypass circular dict (hits first-receipt validation) ---
        def bypass_circular_exec_a(req: ToolExecutionRequest) -> ToolExecutionResult:
            res = orig_exec_a(req)
            res.data["self"] = res.data
            return res

        t2.gw._catalogs[CAT_A].registration = replace(reg_a, executor=bypass_circular_exec_a)
        with self.assertRaises(OperationConflictError) as bypass_ctx:
            t2.gw.ingest_media_event(event_a(3, bkey="order:mine:bypass"))
        self.assertEqual(bypass_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        cbs_a_after = t2.gw.list_callbacks(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a")
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in cbs_a_after))
        mismatch_cbs = [cb for cb in cbs_a_after if cb.event_type == "tool_result_mismatch_unknown"]
        self.assertEqual(len(mismatch_cbs), 1)
        self.assertEqual(mismatch_cbs[0].payload["mismatches"], ["data:not_json_serializable"])
        r_bypass_retry = t2.gw.ingest_media_event(event_a(4, bkey="order:mine:bypass"))
        self.assertEqual(r_bypass_retry["status"], "reused")
        self.assertFalse(r_bypass_retry["dispatched"])
        self.assertEqual(r_bypass_retry["result"]["outcome"], "unknown")
        self.assertEqual(r_bypass_retry["result"]["error_code"], "EXECUTOR_RESULT_MISMATCH")
        self.assertEqual(len(t2.calls_a), 2)
        json.dumps(r_bypass_retry, allow_nan=False)
        validate_boundary_payload(r_bypass_retry["result"])

        # --- Legitimate DAG-shared nested dict/list across Catalog A and Catalog B ---
        shared_leaf: dict[str, Any] = {"code": "ok", "tags": ["shared"]}

        def dag_exec_a(req: ToolExecutionRequest) -> ToolExecutionResult:
            return replace(orig_exec_a(req), data={"left": shared_leaf, "right": shared_leaf})

        reg_b = t2.gw._catalogs[CAT_B].registration
        orig_exec_b = reg_b.executor

        def dag_exec_b(req: ToolExecutionRequest) -> ToolExecutionResult:
            return replace(orig_exec_b(req), data={"left": shared_leaf, "right": shared_leaf})

        t2.gw._catalogs[CAT_A].registration = replace(reg_a, executor=dag_exec_a)
        t2.gw._catalogs[CAT_B].registration = replace(reg_b, executor=dag_exec_b)
        r_dag_a = t2.gw.ingest_media_event(event_a(5, bkey="order:mine:dag"))
        r_dag_b = t2.gw.ingest_media_event(
            make_tool_event(
                event_id="eb-dag",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "off-dag"},
                business_operation_key="order:travel:dag",
            )
        )
        self.assertEqual(r_dag_a["status"], "ok")
        self.assertEqual(r_dag_b["status"], "ok")
        json.dumps(r_dag_a, allow_nan=False)
        json.dumps(r_dag_b, allow_nan=False)
        r_dag_a["result"]["data"]["left"]["tags"].append("mutated-a")
        self.assertEqual(r_dag_a["result"]["data"]["right"]["tags"], ["shared"])
        self.assertEqual(r_dag_b["result"]["data"]["left"]["tags"], ["shared"])
        self.assertEqual(r_dag_b["result"]["data"]["right"]["tags"], ["shared"])

    def test_f27_cross_case_and_principal_cannot_read_or_redispatch_existing_operation(self) -> None:
        """F27: same tenant/catalog different session/thread/case/grant cannot reuse or re-dispatch receipt."""
        t5 = T0 + timedelta(seconds=5)

        def admit_and_connect(
            gw: VoiceGatewayBoundary,
            session_id: str,
            thread_id: str,
            case_id: str,
            conn_id: str,
        ) -> None:
            grant = gw.admit_session(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id=session_id,
                conversation_thread_id=thread_id,
                case_id=case_id,
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                admission_epoch=1,
                now=T0,
            )
            gw.connect_media(
                grant_token=grant.grant_token,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                voice_session_id=session_id,
                media_start_payload=pbx_start(conn_id),
                now=T0 + timedelta(seconds=1),
            )

        # 1. Exact Codex probe — Succeeded path
        admit_and_connect(self.gw, "sess-other", uid(3001), uid(3002), "conn-other")
        e1 = make_tool_event(
            event_id="e1",
            sequence=1,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            session_id="sess-a",
            tool_name="alpha.reserve_slot",
            arguments={"item_code": "aaaa"},
            business_operation_key="order:mine:aaaa",
        )
        e2 = make_tool_event(
            event_id="e2",
            sequence=2,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            session_id="sess-other",
            tool_name="alpha.reserve_slot",
            arguments={"item_code": "aaaa"},
            business_operation_key="order:mine:aaaa",
        )
        e3 = make_tool_event(
            event_id="e3",
            sequence=3,
            tenant_id=TENANT_A,
            catalog_id=CAT_A,
            session_id="sess-a",
            tool_name="alpha.reserve_slot",
            arguments={"item_code": "aaaa"},
            business_operation_key="order:mine:aaaa",
        )

        r1 = self.gw.ingest_media_event(e1, now=t5)
        self.assertEqual(r1["status"], "ok")
        self.assertTrue(r1["dispatched"])
        self.assertEqual(r1["result"]["operation_ref"], "op_alpha_1")
        exec_ref_1 = self.calls_a[0].trusted_context.execution_ref
        self.assertEqual(len(self.calls_a), 1)
        self.assertEqual(self.calls_a[0].trusted_context.principal_grant_ref, "pgrant:sess-a:e1")

        # Cross-case same payload rejected without leak, re-dispatch, or call_id occupation
        with self.assertRaises(SessionAuthorityError) as ctx_other:
            self.gw.ingest_media_event(e2, now=t5)
        self.assertEqual(ctx_other.exception.code, "OPERATION_AUTHORITY_MISMATCH")
        msg_other = str(ctx_other.exception)
        for secret in ("sess-a", uid(1001), uid(1002), "pgrant:sess-a:e1", "op_alpha_1", "ev:alpha:1", "exec_"):
            self.assertNotIn(secret, msg_other)
        self.assertEqual(len(self.calls_a), 1)

        # Cross-case different payload MUST also fail with OPERATION_AUTHORITY_MISMATCH (no payload oracle)
        with self.assertRaises(SessionAuthorityError) as ctx_oracle:
            self.gw.ingest_media_event(
                make_tool_event(
                    event_id="e2-diff",
                    sequence=4,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id="sess-other",
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": "zzzz"},
                    business_operation_key="order:mine:aaaa",
                    call_id="call-e2-diff",
                ),
                now=t5,
            )
        self.assertEqual(ctx_oracle.exception.code, "OPERATION_AUTHORITY_MISMATCH")
        self.assertEqual(len(self.calls_a), 1)

        # Verify call-e2 was NOT occupied on sess-other
        r_other_own = self.gw.ingest_media_event(
            make_tool_event(
                event_id="e2-own",
                sequence=5,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-other",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "bbbb"},
                business_operation_key="order:other:bbbb",
                call_id="call-e2",
            ),
            now=t5,
        )
        self.assertEqual(r_other_own["status"], "ok")
        self.assertTrue(r_other_own["dispatched"])
        self.assertEqual(r_other_own["result"]["correlation_ref"], "call-e2")
        self.assertEqual(r_other_own["result"]["operation_ref"], "op_alpha_2")
        self.assertEqual(len(self.calls_a), 2)

        # Owner session gen=1 reuse still succeeds and returns original receipt
        r3 = self.gw.ingest_media_event(e3, now=t5)
        self.assertEqual(r3["status"], "reused")
        self.assertFalse(r3["dispatched"])
        self.assertEqual(r3["result"]["operation_ref"], "op_alpha_1")
        self.assertEqual(r3["result"]["evidence_refs"], ["ev:alpha:1"])
        self.assertEqual(r3["result"]["correlation_ref"], "call-e3")
        self.assertEqual(r3["original_correlation_ref"], "call-e1")
        self.assertEqual(r3["result"]["source_connection_generation"], 1)
        self.assertEqual(len(self.calls_a), 2)

        # Owner session disconnect -> reconnect gen=2 reuse preserves original receipt and gen=1
        self.gw.disconnect_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a", now=t5)
        reconn_a = self.gw.reconnect_session(
            tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a", now=t5 + timedelta(seconds=1)
        )
        self.assertEqual(reconn_a.connection_generation, 2)
        r4 = self.gw.ingest_media_event(
            make_tool_event(
                event_id="e4",
                sequence=6,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                connection_generation=2,
            ),
            now=t5 + timedelta(seconds=2),
        )
        self.assertEqual(r4["status"], "reused")
        self.assertFalse(r4["dispatched"])
        self.assertEqual(r4["result"]["operation_ref"], "op_alpha_1")
        self.assertEqual(r4["result"]["correlation_ref"], "call-e4")
        self.assertEqual(r4["original_correlation_ref"], "call-e1")
        self.assertEqual(r4["result"]["source_connection_generation"], 1)
        self.assertEqual(len(self.calls_a), 2)

        # Scoped get_operation_receipt enforces ownership while unscoped tenant/catalog lookup stays compatible
        for ref in ("op_alpha_1", exec_ref_1):
            with self.assertRaises(SessionAuthorityError) as rec_ctx:
                self.gw.get_operation_receipt(
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    operation_ref=ref,
                    voice_session_id="sess-other",
                    case_id=uid(3002),
                )
            self.assertEqual(rec_ctx.exception.code, "OPERATION_AUTHORITY_MISMATCH")
            self.assertEqual(
                self.gw.get_operation_receipt(
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    operation_ref=ref,
                    voice_session_id="sess-a",
                ).operation_ref,
                "op_alpha_1",
            )
            self.assertEqual(
                self.gw.get_operation_receipt(
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    operation_ref=ref,
                ).operation_ref,
                "op_alpha_1",
            )

        # Mismatched explicit authority fields on get_operation_receipt also reject
        with self.assertRaises(SessionAuthorityError) as rec_mismatch:
            self.gw.get_operation_receipt(
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                operation_ref="op_alpha_1",
                voice_session_id="sess-a",
                case_id=uid(3002),
            )
        self.assertEqual(rec_mismatch.exception.code, "OPERATION_AUTHORITY_MISMATCH")

        # Partial ownership mismatches (same TENANT_A/CAT_A)
        partial_variants = [
            ("sess-same-thread", uid(1001), uid(3102), "conn-pt"),
            ("sess-same-case", uid(3201), uid(1002), "conn-pc"),
            ("sess-same-both", uid(1001), uid(1002), "conn-pb"),
        ]
        for idx, (sid, th_id, cs_id, conn_id) in enumerate(partial_variants, start=1):
            admit_and_connect(self.gw, sid, th_id, cs_id, conn_id)
            cid = f"call-partial-{idx}"
            with self.assertRaises(SessionAuthorityError) as p_ctx:
                self.gw.ingest_media_event(
                    make_tool_event(
                        event_id=f"ep-{idx}",
                        sequence=1,
                        tenant_id=TENANT_A,
                        catalog_id=CAT_A,
                        session_id=sid,
                        tool_name="alpha.reserve_slot",
                        arguments={"item_code": "aaaa"},
                        business_operation_key="order:mine:aaaa",
                        call_id=cid,
                    ),
                    now=t5,
                )
            self.assertEqual(p_ctx.exception.code, "OPERATION_AUTHORITY_MISMATCH")
            # call_id stays unoccupied for this session's own business key
            r_own = self.gw.ingest_media_event(
                make_tool_event(
                    event_id=f"ep-own-{idx}",
                    sequence=2,
                    tenant_id=TENANT_A,
                    catalog_id=CAT_A,
                    session_id=sid,
                    tool_name="alpha.reserve_slot",
                    arguments={"item_code": f"own{idx}"},
                    business_operation_key=f"order:partial:{idx}",
                    call_id=cid,
                ),
                now=t5,
            )
            self.assertEqual(r_own["status"], "ok")
            self.assertEqual(r_own["result"]["correlation_ref"], cid)

        # Cross-catalog isolation: CAT_B / TENANT_B uses the exact same business_operation_key cleanly
        r_b = self.gw.ingest_media_event(
            make_tool_event(
                event_id="eb-same-key",
                sequence=1,
                tenant_id=TENANT_B,
                catalog_id=CAT_B,
                session_id="sess-b",
                tool_name="travel.submit_request",
                arguments={"offer_ref": "aaaa"},
                business_operation_key="order:mine:aaaa",
            ),
            now=t5,
        )
        self.assertEqual(r_b["status"], "ok")
        self.assertTrue(r_b["dispatched"])
        self.assertEqual(r_b["result"]["operation_ref"], "op_travel_1")
        self.assertEqual(len(self.calls_b), 1)
        self.assertFalse(any(cb.voice_session_id == "sess-a" for cb in self.cbs_b))
        self.assertFalse(any(cb.voice_session_id == "sess-b" for cb in self.cbs_a))

        # 2. Exact Codex probe — Timeout -> UNKNOWN path on a fresh instance
        t_to = DualCatalogIsolationTest()
        t_to.setUp()
        reg_a = t_to.gw._catalogs[CAT_A].registration
        orig_exec_a = reg_a.executor

        def timeout_exec(req: ToolExecutionRequest) -> ToolExecutionResult:
            t_to.calls_a.append(req)
            raise TimeoutError("simulated timeout")

        t_to.gw._catalogs[CAT_A].registration = replace(reg_a, executor=timeout_exec)
        admit_and_connect(t_to.gw, "sess-other", uid(3001), uid(3002), "conn-other")

        r_to_1 = t_to.gw.ingest_media_event(e1, now=t5)
        self.assertEqual(r_to_1["status"], "ok")
        self.assertEqual(r_to_1["result"]["outcome"], "unknown")
        unknown_op_ref = r_to_1["result"]["operation_ref"]
        unknown_rec_tok = r_to_1["result"]["reconciliation_token"]
        self.assertTrue(unknown_op_ref.startswith("op_unknown_"))
        self.assertTrue(unknown_rec_tok.startswith("rec_"))
        self.assertEqual(len(t_to.calls_a), 1)

        with self.assertRaises(SessionAuthorityError) as ctx_to_other:
            t_to.gw.ingest_media_event(e2, now=t5)
        self.assertEqual(ctx_to_other.exception.code, "OPERATION_AUTHORITY_MISMATCH")
        self.assertNotIn(unknown_op_ref, str(ctx_to_other.exception))
        self.assertNotIn(unknown_rec_tok, str(ctx_to_other.exception))
        self.assertNotIn("op_unknown_", str(ctx_to_other.exception))
        self.assertNotIn("rec_", str(ctx_to_other.exception))
        self.assertEqual(len(t_to.calls_a), 1)

        # Restore normal executor and verify call-e2 is still free on sess-other
        t_to.gw._catalogs[CAT_A].registration = replace(reg_a, executor=orig_exec_a)
        r_to_other_own = t_to.gw.ingest_media_event(
            make_tool_event(
                event_id="e2-to-own",
                sequence=4,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-other",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "own"},
                business_operation_key="order:other:to",
                call_id="call-e2",
            ),
            now=t5,
        )
        self.assertEqual(r_to_other_own["status"], "ok")
        self.assertEqual(r_to_other_own["result"]["correlation_ref"], "call-e2")

        # Owner session gen=1 & post-reconnect gen=2 still reuse the exact same UNKNOWN receipt
        r_to_3 = t_to.gw.ingest_media_event(e3, now=t5)
        self.assertEqual(r_to_3["status"], "reused")
        self.assertFalse(r_to_3["dispatched"])
        self.assertEqual(r_to_3["result"]["outcome"], "unknown")
        self.assertEqual(r_to_3["result"]["operation_ref"], unknown_op_ref)
        self.assertEqual(r_to_3["result"]["reconciliation_token"], unknown_rec_tok)
        self.assertEqual(r_to_3["result"]["source_connection_generation"], 1)

        t_to.gw.disconnect_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a", now=t5)
        t_to.gw.reconnect_session(
            tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a", now=t5 + timedelta(seconds=1)
        )
        r_to_4 = t_to.gw.ingest_media_event(
            make_tool_event(
                event_id="e4-to",
                sequence=5,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:aaaa",
                connection_generation=2,
            ),
            now=t5 + timedelta(seconds=2),
        )
        self.assertEqual(r_to_4["status"], "reused")
        self.assertFalse(r_to_4["dispatched"])
        self.assertEqual(r_to_4["result"]["operation_ref"], unknown_op_ref)
        self.assertEqual(r_to_4["result"]["reconciliation_token"], unknown_rec_tok)
        self.assertEqual(r_to_4["result"]["source_connection_generation"], 1)
        self.assertEqual(len(t_to.calls_a), 2)

        # 3. In-flight cross-case rejection (reentrant inside executor)
        t_inf = DualCatalogIsolationTest()
        t_inf.setUp()
        admit_and_connect(t_inf.gw, "sess-other", uid(3001), uid(3002), "conn-other")
        reg_inf = t_inf.gw._catalogs[CAT_A].registration
        orig_exec_inf = reg_inf.executor
        nested_other_errors: list[tuple[str, str]] = []
        nested_owner_results: list[dict[str, Any]] = []
        entered_inf = False

        def inflight_exec(req: ToolExecutionRequest) -> ToolExecutionResult:
            nonlocal entered_inf
            if not entered_inf and req.trusted_context.business_operation_key == "order:mine:inflight":
                entered_inf = True
                for ev_id, seq_n, item_val, cid in (
                    ("inf-other-same", 1, "aaaa", "call-inf-other"),
                    ("inf-other-diff", 2, "zzzz", "call-inf-other-diff"),
                ):
                    try:
                        t_inf.gw.ingest_media_event(
                            make_tool_event(
                                event_id=ev_id,
                                sequence=seq_n,
                                tenant_id=TENANT_A,
                                catalog_id=CAT_A,
                                session_id="sess-other",
                                tool_name="alpha.reserve_slot",
                                arguments={"item_code": item_val},
                                business_operation_key="order:mine:inflight",
                                call_id=cid,
                            ),
                            now=t5,
                        )
                    except SessionAuthorityError as exc:
                        nested_other_errors.append((exc.code, str(exc)))
                nested_owner_results.append(
                    t_inf.gw.ingest_media_event(
                        make_tool_event(
                            event_id="inf-owner-reenter",
                            sequence=2,
                            tenant_id=TENANT_A,
                            catalog_id=CAT_A,
                            session_id="sess-a",
                            tool_name="alpha.reserve_slot",
                            arguments={"item_code": "aaaa"},
                            business_operation_key="order:mine:inflight",
                            call_id="call-inf-owner-2",
                        ),
                        now=t5,
                    )
                )
            return orig_exec_inf(req)

        t_inf.gw._catalogs[CAT_A].registration = replace(reg_inf, executor=inflight_exec)
        r_inf_1 = t_inf.gw.ingest_media_event(
            make_tool_event(
                event_id="inf-owner-1",
                sequence=1,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:inflight",
                call_id="call-inf-owner-1",
            ),
            now=t5,
        )
        self.assertEqual(r_inf_1["status"], "ok")
        self.assertEqual(len(t_inf.calls_a), 1)
        self.assertEqual(len(nested_other_errors), 2)
        for err_code, err_msg in nested_other_errors:
            self.assertEqual(err_code, "OPERATION_AUTHORITY_MISMATCH")
            self.assertNotIn("rec_inflight_", err_msg)
            self.assertNotIn("exec_", err_msg)
            self.assertNotIn("sess-a", err_msg)
        self.assertEqual(len(nested_owner_results), 1)
        self.assertEqual(nested_owner_results[0]["status"], "in_flight")
        self.assertEqual(nested_owner_results[0]["code"], "operation_in_flight")
        self.assertFalse(nested_owner_results[0]["dispatched"])

        # call-inf-other stayed unoccupied on sess-other
        r_inf_other_own = t_inf.gw.ingest_media_event(
            make_tool_event(
                event_id="inf-other-own",
                sequence=3,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-other",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "other"},
                business_operation_key="order:other:inflight",
                call_id="call-inf-other",
            ),
            now=t5,
        )
        self.assertEqual(r_inf_other_own["status"], "ok")
        self.assertEqual(r_inf_other_own["result"]["correlation_ref"], "call-inf-other")
        self.assertEqual(len(t_inf.calls_a), 2)

        # Owner reconnect reuse still succeeds
        t_inf.gw.disconnect_session(tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a", now=t5)
        t_inf.gw.reconnect_session(
            tenant_id=TENANT_A, catalog_id=CAT_A, voice_session_id="sess-a", now=t5 + timedelta(seconds=1)
        )
        r_inf_owner_g2 = t_inf.gw.ingest_media_event(
            make_tool_event(
                event_id="inf-owner-g2",
                sequence=3,
                tenant_id=TENANT_A,
                catalog_id=CAT_A,
                session_id="sess-a",
                tool_name="alpha.reserve_slot",
                arguments={"item_code": "aaaa"},
                business_operation_key="order:mine:inflight",
                call_id="call-inf-owner-g2",
                connection_generation=2,
            ),
            now=t5 + timedelta(seconds=2),
        )
        self.assertEqual(r_inf_owner_g2["status"], "reused")
        self.assertFalse(r_inf_owner_g2["dispatched"])
        self.assertEqual(r_inf_owner_g2["result"]["operation_ref"], r_inf_1["result"]["operation_ref"])
        self.assertEqual(r_inf_owner_g2["result"]["source_connection_generation"], 1)
        self.assertEqual(len(t_inf.calls_a), 2)


if __name__ == "__main__":
    unittest.main()
