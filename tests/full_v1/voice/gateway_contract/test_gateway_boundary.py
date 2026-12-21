"""Boundary contract, schema, capability, admission grant, and anti-coupling tests."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import unittest
from uuid import UUID

from jsonschema import ValidationError

from connectors.errors import CapabilityUnavailableError
from connectors.idempotency import request_hash
from connectors.types import (
    AuthorizationState,
    CapabilityDescriptor,
    ConnectorMode,
    MerchantConsentState,
    OperationalAvailability,
    SideEffect,
    SupportLevel,
)
from connectors.voice_gateway import (
    CAP_SESSION_CONTROL,
    CAP_TRANSPORT_MAP,
    GATEWAY_CONTRACT_VERSION,
    GATEWAY_SCHEMA_VERSION,
    MEDIA_EVENT_VERSION,
    PINNED_DRTS_SHA,
    CatalogRegistration,
    ControlOwner,
    MediaContractError,
    MediaEventEnvelope,
    OperationConflictError,
    SessionAuthorityError,
    ToolDefinition,
    ToolExecutionRequest,
    ToolExecutionResult,
    ToolOutcome,
    ToolSideEffect,
    TransportKind,
    TrustedExecutionContext,
    VerificationTier,
    VoiceGatewayBoundary,
    default_development_capabilities,
    load_upstream_gaps,
    validate_boundary_payload,
    validate_media_event,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
T0 = datetime(2026, 12, 21, 1, 0, 0, tzinfo=timezone.utc)


def uid(n: int) -> str:
    return str(UUID(int=n))


def pbx_start(conn: str = "conn-1") -> dict:
    return {
        "connection_id": conn,
        "channel": "PJSIP/test-00000001",
        "format": "ulaw",
        "optimal_frame_size": 160,
        "ptime_ms": 20,
    }


def make_catalog(catalog_id: str, tenant_id: str, tool_name: str) -> CatalogRegistration:
    return CatalogRegistration(
        catalog_id=catalog_id,
        domain_namespace=f"ns.{catalog_id}",
        allowed_tenant_ids=(tenant_id,),
        callback_endpoint_ref=f"cb://{catalog_id}/voice-events",
        recording_policy_namespace=f"rec.{catalog_id}",
        transfer_queue_namespace=f"queue.{catalog_id}",
        tools=(
            ToolDefinition(
                name=tool_name,
                description=f"Synthetic tool for {catalog_id}",
                side_effect=ToolSideEffect.READ,
                required_params=("query",),
            ),
        ),
        executor=lambda req: ToolExecutionResult(
            tool_name=req.tool_name,
            outcome=ToolOutcome.OK,
            correlation_ref=req.trusted_context.provider_call_id,
            operation_ref=f"op_{catalog_id}_1",
            business_operation_key=req.trusted_context.business_operation_key,
            reconciliation_token=None,
            data={"echo": req.arguments["query"]},
            error_code=None,
            error_message=None,
            retryable=False,
            evidence_refs=(f"ev:{catalog_id}",),
            source_connection_generation=req.trusted_context.connection_generation,
        ),
    )


class GatewayBoundaryContractTest(unittest.TestCase):
    def test_upstream_gaps_and_license_audit_pinned(self) -> None:
        audit = load_upstream_gaps()
        self.assertEqual(audit["pinned_drts_sha"], PINNED_DRTS_SHA)
        self.assertEqual(audit["integration_mode"], "independent_gateway_api_boundary")
        self.assertFalse(audit["extracted_upstream"])
        self.assertFalse(audit["production_enabled"])
        self.assertFalse(audit["drts_license_audit"]["root_license_file_present"])
        self.assertEqual(
            audit["drts_license_audit"]["status"],
            "INTERNAL_UNLICENSED_CLEARANCE_REQUIRED",
        )
        self.assertEqual(len(audit["upstream_gaps"]), 7)
        transports = {item["transport"]: item for item in audit["transport_matrix"]}
        self.assertEqual(transports["WEBRTC"]["upstream_status"], "UPSTREAM_GAP")
        self.assertFalse(transports["PBX_ARI_EXTERNAL_MEDIA"]["real_carrier_verified"])
        self.assertFalse(transports["SIP_TRUNK"]["real_carrier_verified"])

    def test_json_schemas_accept_valid_and_reject_invalid(self) -> None:
        gw = VoiceGatewayBoundary()
        cat = make_catalog("catalog_alpha", uid(1), "alpha.lookup")
        gw.register_catalog(cat)
        validate_boundary_payload(cat.manifest_dict())

        grant = gw.admit_session(
            tenant_id=uid(1),
            catalog_id="catalog_alpha",
            voice_session_id="vs-schema-1",
            conversation_thread_id=uid(10),
            case_id=uid(20),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        validate_boundary_payload(grant.to_admission_dict())

        bad_manifest = cat.manifest_dict()
        bad_manifest["pinned_drts_sha"] = "0" * 40
        with self.assertRaises(ValidationError):
            validate_boundary_payload(bad_manifest)

        bad_manifest_extra = cat.manifest_dict()
        bad_manifest_extra["unexpected_field"] = True
        with self.assertRaises(ValidationError):
            validate_boundary_payload(bad_manifest_extra)

        payload = {"duration_ms": 20}
        event = MediaEventEnvelope(
            event_version=MEDIA_EVENT_VERSION,
            event_id="ev-1",
            source_event_id="src-1",
            sequence=1,
            tenant_id=uid(1),
            catalog_id="catalog_alpha",
            voice_session_id="vs-schema-1",
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            verification_tier=VerificationTier.CONTRACT_UNIT,
            connection_generation=1,
            owner_epoch=0,
            playback_generation=1,
            playback_sequence=0,
            response_id="resp-1",
            item_id="item-1",
            call_id=None,
            kind="audio_output",
            occurred_at="2026-12-21T01:00:01Z",
            payload_hash=request_hash(payload),
            payload=payload,
        )
        validate_media_event(event.to_dict())

        bad_event = event.to_dict()
        bad_event["event_version"] = "2.0"
        with self.assertRaises(ValidationError):
            validate_media_event(bad_event)

    def test_four_dimension_capability_gating(self) -> None:
        cases = [
            ("support", dict(support=SupportLevel.UNSUPPORTED)),
            ("authorization", dict(authorization_state=AuthorizationState.REVOKED)),
            ("consent", dict(merchant_consent=MerchantConsentState.WITHDRAWN)),
            ("availability", dict(operational_availability=OperationalAvailability.UNAVAILABLE)),
        ]
        for label, override in cases:
            with self.subTest(dimension=label):
                caps = default_development_capabilities()
                base = caps[CAP_SESSION_CONTROL]
                caps[CAP_SESSION_CONTROL] = CapabilityDescriptor(
                    capability_key=base.capability_key,
                    support=override.get("support", base.support),
                    authorization_state=override.get("authorization_state", base.authorization_state),
                    merchant_consent=override.get("merchant_consent", base.merchant_consent),
                    operational_availability=override.get(
                        "operational_availability", base.operational_availability
                    ),
                    mode=ConnectorMode.SYNC,
                    inventory_model=base.inventory_model,
                    side_effect=SideEffect.WRITE,
                )
                gw = VoiceGatewayBoundary(capabilities=caps)
                gw.register_catalog(make_catalog("cat_a", uid(1), "a.read"))
                with self.assertRaises(CapabilityUnavailableError):
                    gw.admit_session(
                        tenant_id=uid(1),
                        catalog_id="cat_a",
                        voice_session_id=f"vs-{label}",
                        conversation_thread_id=uid(10),
                        case_id=uid(20),
                        transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                        admission_epoch=1,
                        now=T0,
                    )

    def test_real_media_rejected_in_dev_and_webrtc_gap_fails_closed(self) -> None:
        gw = VoiceGatewayBoundary()
        gw.register_catalog(make_catalog("cat_a", uid(1), "a.read"))

        with self.assertRaises(MediaContractError) as ctx:
            gw.admit_session(
                tenant_id=uid(1),
                catalog_id="cat_a",
                voice_session_id="vs-real",
                conversation_thread_id=uid(10),
                case_id=uid(20),
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                admission_epoch=1,
                verification_tier=VerificationTier.REAL_MEDIA_CARRIER,
                now=T0,
            )
        self.assertEqual(ctx.exception.code, "REAL_MEDIA_NOT_ENABLED")

        with self.assertRaises(CapabilityUnavailableError):
            gw.admit_session(
                tenant_id=uid(1),
                catalog_id="cat_a",
                voice_session_id="vs-webrtc",
                conversation_thread_id=uid(10),
                case_id=uid(20),
                transport=TransportKind.WEBRTC,
                admission_epoch=1,
                now=T0,
            )

        with self.assertRaises(CapabilityUnavailableError):
            gw.admit_session(
                tenant_id=uid(1),
                catalog_id="cat_a",
                voice_session_id="vs-sip",
                conversation_thread_id=uid(10),
                case_id=uid(20),
                transport=TransportKind.SIP_TRUNK,
                admission_epoch=1,
                now=T0,
            )

        self.assertFalse(
            default_development_capabilities()[CAP_TRANSPORT_MAP[TransportKind.PBX_ARI_EXTERNAL_MEDIA]]
            .verification.production_enabled
        )

    def test_admission_grant_expiry_single_use_and_epoch_supersede(self) -> None:
        gw = VoiceGatewayBoundary(grant_ttl_seconds=30)
        gw.register_catalog(make_catalog("cat_a", uid(1), "a.read"))

        g1 = gw.admit_session(
            tenant_id=uid(1),
            catalog_id="cat_a",
            voice_session_id="vs-1",
            conversation_thread_id=uid(10),
            case_id=uid(20),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=1,
            now=T0,
        )
        # Wrong token rejected
        with self.assertRaises(SessionAuthorityError) as ctx:
            gw.connect_media(
                grant_token="grant_wrong",
                tenant_id=uid(1),
                catalog_id="cat_a",
                voice_session_id="vs-1",
                media_start_payload=pbx_start(),
                now=T0 + timedelta(seconds=1),
            )
        self.assertEqual(ctx.exception.code, "GRANT_TOKEN_INVALID")

        # Expired grant rejected
        with self.assertRaises(SessionAuthorityError) as ctx:
            gw.connect_media(
                grant_token=g1.grant_token,
                tenant_id=uid(1),
                catalog_id="cat_a",
                voice_session_id="vs-1",
                media_start_payload=pbx_start(),
                now=T0 + timedelta(seconds=30),
            )
        self.assertEqual(ctx.exception.code, "GRANT_EXPIRED")

        # Higher epoch supersedes prior pending grant
        g2 = gw.admit_session(
            tenant_id=uid(1),
            catalog_id="cat_a",
            voice_session_id="vs-1",
            conversation_thread_id=uid(10),
            case_id=uid(20),
            transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
            admission_epoch=2,
            now=T0 + timedelta(seconds=5),
        )
        with self.assertRaises(SessionAuthorityError) as ctx:
            gw.connect_media(
                grant_token=g1.grant_token,
                tenant_id=uid(1),
                catalog_id="cat_a",
                voice_session_id="vs-1",
                media_start_payload=pbx_start(),
                now=T0 + timedelta(seconds=6),
            )
        self.assertEqual(ctx.exception.code, "GRANT_TOKEN_INVALID")

        session = gw.connect_media(
            grant_token=g2.grant_token,
            tenant_id=uid(1),
            catalog_id="cat_a",
            voice_session_id="vs-1",
            media_start_payload=pbx_start(),
            now=T0 + timedelta(seconds=6),
        )
        self.assertEqual(session.admission_epoch, 2)
        self.assertEqual(session.control_owner, ControlOwner.AI)

        # Single-use consumption
        with self.assertRaises(SessionAuthorityError) as ctx:
            gw.connect_media(
                grant_token=g2.grant_token,
                tenant_id=uid(1),
                catalog_id="cat_a",
                voice_session_id="vs-1",
                media_start_payload=pbx_start(),
                now=T0 + timedelta(seconds=7),
            )
        self.assertEqual(ctx.exception.code, "GRANT_ALREADY_CONSUMED")

    def test_no_taxi_domain_coupling_in_connector_source(self) -> None:
        forbidden_tokens = [
            "resolve_location",
            "prepare_booking_cancellation",
            "pickup",
            "dropoff",
            "drts_dispatch",
            "callcenter/voice",
            "x-drts-internal-key",
            "VOICE_BASELINE_SYSTEM_INSTRUCTIONS",
        ]
        connector_dir = REPO_ROOT / "connectors/voice_gateway"
        for py_file in sorted(connector_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                with self.subTest(file=py_file.name, token=token):
                    self.assertIsNone(re.search(re.escape(token), text))

    def test_tool_execution_result_schema_version_and_contract_enforced(self) -> None:
        """F23: enforce schema_version=1.0 and contract invariants at construction and first receipt."""
        tenant = uid(1)
        cat_id = "catalog_alpha"
        valid_result = ToolExecutionResult(
            tool_name="alpha.mutate",
            outcome=ToolOutcome.OK,
            correlation_ref="c-1",
            operation_ref="op-1",
            business_operation_key="order:mine:0001",
            reconciliation_token=None,
            data={"ok": True},
            error_code=None,
            error_message=None,
            retryable=False,
            evidence_refs=("ev:1",),
            source_connection_generation=1,
            schema_version=GATEWAY_SCHEMA_VERSION,
        )
        validate_boundary_payload(valid_result.to_dict())

        # Direct construction / replace rejects unsupported schema_version and malformed contract fields
        for bad_ver in ("2.0", "", None, 1.0):
            with self.subTest(bad_schema_version=bad_ver):
                with self.assertRaises(ValueError):
                    replace(valid_result, schema_version=bad_ver)  # type: ignore[arg-type]

        invalid_overrides = [
            ("outcome", {"outcome": "ok"}),
            ("operation_ref_blank", {"operation_ref": "   "}),
            ("reconciliation_token_blank", {"reconciliation_token": ""}),
            ("business_operation_key_long", {"business_operation_key": "order:" + ("x" * 200)}),
            ("data_not_dict", {"data": ["not-dict"]}),
            ("data_non_str_key", {"data": {1: "bad"}}),
            ("error_code_blank", {"error_code": " "}),
            ("error_message_too_long", {"error_message": "e" * 1001}),
            ("evidence_refs_list", {"evidence_refs": ["ev:1"]}),
            ("evidence_refs_blank_item", {"evidence_refs": ("   ",)}),
        ]
        for label, override in invalid_overrides:
            with self.subTest(invalid_field=label):
                with self.assertRaises(ValueError):
                    replace(valid_result, **override)  # type: ignore[arg-type]

        ctx = TrustedExecutionContext(
            tenant_id=tenant,
            catalog_id=cat_id,
            voice_session_id="vs-schema-ver",
            conversation_thread_id=uid(10),
            case_id=uid(20),
            principal_grant_ref="grant:test",
            control_owner=ControlOwner.AI,
            owner_epoch=0,
            session_version=1,
            connection_generation=1,
            provider_response_id="resp-1",
            provider_call_id="c-1",
            execution_ref="exec_test_1",
            business_operation_key="order:mine:0001",
            source_utterance_refs=(),
            input_epoch=0,
            last_processed_input_sequence=0,
            playback_generation=1,
            playback_sequence=0,
        )
        with self.assertRaises(ValueError):
            ToolExecutionRequest(
                tool_name="alpha.mutate",
                arguments={"item_code": "a"},
                trusted_context=ctx,
                schema_version="2.0",
            )
        with self.assertRaises(ValueError):
            CatalogRegistration(
                catalog_id=cat_id,
                domain_namespace="ns.alpha",
                allowed_tenant_ids=(tenant,),
                callback_endpoint_ref="cb://alpha/ver",
                recording_policy_namespace="rec.alpha.ver",
                transfer_queue_namespace="queue.alpha.ver",
                tools=(
                    ToolDefinition(
                        name="alpha.mutate",
                        description="mutate",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("item_code",),
                    ),
                ),
                executor=lambda req: valid_result,
                schema_version="2.0",
            )
        with self.assertRaises(ValueError):
            CatalogRegistration(
                catalog_id=cat_id,
                domain_namespace="ns.alpha",
                allowed_tenant_ids=(tenant,),
                callback_endpoint_ref="cb://alpha/ver",
                recording_policy_namespace="rec.alpha.ver",
                transfer_queue_namespace="queue.alpha.ver",
                tools=(
                    ToolDefinition(
                        name="alpha.mutate",
                        description="mutate",
                        side_effect=ToolSideEffect.MUTATE,
                        required_params=("item_code",),
                    ),
                ),
                executor=lambda req: valid_result,
                contract_version="2099-01-01.v9",
            )

        probe_now = T0 + timedelta(seconds=22, microseconds=54792)

        # Helper to run gateway probes
        def make_gw_and_session(executor):
            gw = VoiceGatewayBoundary()
            cbs = []
            gw.register_catalog(
                CatalogRegistration(
                    catalog_id=cat_id,
                    domain_namespace="ns.alpha",
                    allowed_tenant_ids=(tenant,),
                    callback_endpoint_ref="cb://alpha/f23",
                    recording_policy_namespace="rec.alpha.f23",
                    transfer_queue_namespace="queue.alpha.f23",
                    tools=(
                        ToolDefinition(
                            name="alpha.mutate",
                            description="mutate",
                            side_effect=ToolSideEffect.MUTATE,
                            required_params=("item_code",),
                        ),
                        ToolDefinition(
                            name="alpha.read",
                            description="read",
                            side_effect=ToolSideEffect.READ,
                            required_params=("item_code",),
                        ),
                    ),
                    executor=executor,
                    contract_version=GATEWAY_CONTRACT_VERSION,
                ),
                callback_sink=cbs.append,
            )
            grant = gw.admit_session(
                tenant_id=tenant,
                catalog_id=cat_id,
                voice_session_id="vs-f23",
                conversation_thread_id=uid(10),
                case_id=uid(20),
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                admission_epoch=1,
                now=T0,
            )
            gw.connect_media(
                grant_token=grant.grant_token,
                tenant_id=tenant,
                catalog_id=cat_id,
                voice_session_id="vs-f23",
                media_start_payload=pbx_start("conn-f23"),
                now=T0 + timedelta(seconds=1),
            )
            return gw, cbs

        def make_proposal(event_id: str, seq: int, tool: str, bkey: str | None) -> MediaEventEnvelope:
            body: dict = {"tool_name": tool, "arguments": {"item_code": "aaaa"}}
            if bkey is not None:
                body["business_operation_key"] = bkey
            return MediaEventEnvelope(
                event_version=MEDIA_EVENT_VERSION,
                event_id=event_id,
                source_event_id=f"src-{event_id}",
                sequence=seq,
                tenant_id=tenant,
                catalog_id=cat_id,
                voice_session_id="vs-f23",
                transport=TransportKind.PBX_ARI_EXTERNAL_MEDIA,
                verification_tier=VerificationTier.CONTRACT_UNIT,
                connection_generation=1,
                owner_epoch=0,
                playback_generation=1,
                playback_sequence=0,
                response_id=f"resp-{seq}",
                item_id=f"item-{seq}",
                call_id=f"call-{seq}",
                kind="tool_proposal",
                occurred_at="2026-12-21T01:00:05Z",
                payload_hash=request_hash(body),
                payload=body,
            )

        # Gateway probe 1: positive 1.0 executes and reuses with schema_version="1.0"
        ok_calls = []

        def ok_exec(req: ToolExecutionRequest) -> ToolExecutionResult:
            ok_calls.append(req)
            return ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_ok_{len(ok_calls)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"ok": True},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:ok:{len(ok_calls)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )

        gw_ok, cbs_ok = make_gw_and_session(ok_exec)
        r_ok1 = gw_ok.ingest_media_event(make_proposal("ok-e1", 1, "alpha.mutate", "order:ok:aaaa"), now=probe_now)
        self.assertEqual(r_ok1["status"], "ok")
        self.assertEqual(r_ok1["result"]["schema_version"], "1.0")
        validate_boundary_payload(r_ok1["result"])
        self.assertTrue(any(cb.event_type == "tool_result_submitted" for cb in cbs_ok))
        r_ok2 = gw_ok.ingest_media_event(make_proposal("ok-e2", 2, "alpha.mutate", "order:ok:aaaa"), now=probe_now)
        self.assertEqual(r_ok2["status"], "reused")
        self.assertEqual(r_ok2["result"]["schema_version"], "1.0")
        validate_boundary_payload(r_ok2["result"])
        self.assertEqual(len(ok_calls), 1)

        # Gateway probe 2: exact replace(result, schema_version="2.0") fails closed with UNKNOWN 1.0
        bad_replace_calls = []

        def bad_replace_exec(req: ToolExecutionRequest) -> ToolExecutionResult:
            bad_replace_calls.append(req)
            return replace(ok_exec(req), schema_version="2.0")

        gw_bad1, cbs_bad1 = make_gw_and_session(bad_replace_exec)
        with self.assertRaises(ValueError):
            gw_bad1.ingest_media_event(make_proposal("bad1-e1", 1, "alpha.mutate", "order:mine:aaaa"), now=probe_now)
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in cbs_bad1))
        r_bad1_retry = gw_bad1.ingest_media_event(make_proposal("bad1-e3", 2, "alpha.mutate", "order:mine:aaaa"), now=probe_now)
        self.assertEqual(r_bad1_retry["status"], "reused")
        self.assertFalse(r_bad1_retry["dispatched"])
        self.assertEqual(r_bad1_retry["result"]["outcome"], "unknown")
        self.assertEqual(r_bad1_retry["result"]["schema_version"], "1.0")
        validate_boundary_payload(r_bad1_retry["result"])
        self.assertEqual(len(bad_replace_calls), 1)
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in cbs_bad1))

        # Gateway probe 3: bypassing __post_init__ via object.__setattr__ is still caught on first receipt
        bypass_calls = []

        def bypass_exec(req: ToolExecutionRequest) -> ToolExecutionResult:
            bypass_calls.append(req)
            base = ToolExecutionResult(
                tool_name=req.tool_name,
                outcome=ToolOutcome.OK,
                correlation_ref=req.trusted_context.provider_call_id,
                operation_ref=f"op_bypass_{len(bypass_calls)}",
                business_operation_key=req.trusted_context.business_operation_key,
                reconciliation_token=None,
                data={"ok": True},
                error_code=None,
                error_message=None,
                retryable=False,
                evidence_refs=(f"ev:bypass:{len(bypass_calls)}",),
                source_connection_generation=req.trusted_context.connection_generation,
            )
            object.__setattr__(base, "schema_version", "2.0")
            return base

        gw_bad2, cbs_bad2 = make_gw_and_session(bypass_exec)
        with self.assertRaises(OperationConflictError) as ver_ctx:
            gw_bad2.ingest_media_event(make_proposal("bad2-e1", 1, "alpha.mutate", "order:mine:aaaa"), now=probe_now)
        self.assertEqual(ver_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        self.assertNotIn("2.0", str(ver_ctx.exception))
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in cbs_bad2))
        mismatch_cbs = [cb for cb in cbs_bad2 if cb.event_type == "tool_result_mismatch_unknown"]
        self.assertEqual(len(mismatch_cbs), 1)
        self.assertEqual(mismatch_cbs[0].payload["mismatches"], ["schema_version:unsupported_version"])
        callback = mismatch_cbs[0].to_dict()
        self.assertEqual(callback["occurred_at"], "2026-12-21T01:00:22.054792Z")
        self.assertEqual(callback["schema_version"], GATEWAY_SCHEMA_VERSION)
        self.assertEqual(callback["correlation_ref"], "call-1")
        r_bad2_retry = gw_bad2.ingest_media_event(make_proposal("bad2-e3", 2, "alpha.mutate", "order:mine:aaaa"), now=probe_now)
        self.assertEqual(r_bad2_retry["status"], "reused")
        self.assertFalse(r_bad2_retry["dispatched"])
        self.assertEqual(r_bad2_retry["result"]["outcome"], "unknown")
        self.assertEqual(r_bad2_retry["result"]["schema_version"], "1.0")
        validate_boundary_payload(r_bad2_retry["result"])
        self.assertEqual(len(bypass_calls), 1)
        self.assertFalse(any(cb.event_type == "tool_result_submitted" for cb in cbs_bad2))

        def assert_mismatch_payload(payload):
            for field in ("operation_ref", "reconciliation_token"):
                self.assertNotIn("2.0", payload[field])
            self.assertEqual(payload, {
                "error_code": "EXECUTOR_RESULT_MISMATCH",
                "mismatches": ["schema_version:unsupported_version"],
                "tool_name": "alpha.mutate",
                "outcome": "unknown",
                "operation_ref": r_bad2_retry["result"]["operation_ref"],
                "reconciliation_token": r_bad2_retry["result"]["reconciliation_token"],
                "business_operation_key": "order:mine:aaaa",
                "source_connection_generation": 1,
            })

        payload = callback["payload"]
        assert_mismatch_payload(payload)
        for field, leaked in (
            ("mismatches", ["schema_version:unsupported_version:2.0"]),
            ("operation_ref", "op_unknown_2.0"),
            ("data", {"schema_version": "2.0"}),
        ):
            with self.subTest(leak=field), self.assertRaises(AssertionError):
                assert_mismatch_payload({**payload, field: leaked})

        # Unkeyed READ with bypassed schema_version="2.0" writes no receipt
        before_d = len(gw_bad2._dispatch_receipts)
        before_a = len(gw_bad2._operations)
        with self.assertRaises(OperationConflictError) as read_ver_ctx:
            gw_bad2.ingest_media_event(make_proposal("bad2-read", 3, "alpha.read", None), now=probe_now)
        self.assertEqual(read_ver_ctx.exception.code, "EXECUTOR_RESULT_MISMATCH")
        self.assertEqual(len(gw_bad2._dispatch_receipts), before_d)
        self.assertEqual(len(gw_bad2._operations), before_a)


if __name__ == "__main__":
    unittest.main()
