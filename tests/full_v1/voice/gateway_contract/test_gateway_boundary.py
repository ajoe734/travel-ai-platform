"""Boundary contract, schema, capability, admission grant, and anti-coupling tests."""
from __future__ import annotations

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
    MEDIA_EVENT_VERSION,
    PINNED_DRTS_SHA,
    CatalogRegistration,
    ControlOwner,
    MediaContractError,
    MediaEventEnvelope,
    SessionAuthorityError,
    ToolDefinition,
    ToolExecutionResult,
    ToolOutcome,
    ToolSideEffect,
    TransportKind,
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


if __name__ == "__main__":
    unittest.main()
