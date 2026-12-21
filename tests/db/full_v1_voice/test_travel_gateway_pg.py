"""Hosted PG only. WebRTC handshake capabilities here are synthetic, never carrier evidence."""
from dataclasses import replace
from uuid import uuid4

import psycopg
import pytest

from connectors.voice_gateway.boundary import (
    CAP_TRANSPORT_MAP, VoiceGatewayBoundary, default_development_capabilities,
)
from connectors.voice_gateway.types import (
    MediaEventEnvelope, RecordingDecision, RecordingProofKind, TransferState, TransportKind,
    VerificationTier, media_event_payload_hash,
)
from db.repository import full_v1, voice_repository
from db.seeds import full_v1 as seed
from services.voice.gateway import TravelGateway, VoiceRoute
from services.voice.gateway_store import GatewayStore, Segment
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding


def uid():
    return str(uuid4())


@pytest.fixture
def call(conn, admin_database_url):
    namespace, actor = uuid4(), uid()
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, namespace)
        seed.enroll(admin, namespace, actor, "eng02_test_app_user")
    north = seed.ids(namespace, "north")
    tenant = north["store"]
    voice = VoiceService(transfer_destinations={"desk"})
    binding = TrustedVoiceBinding(tenant, uid(), uid(), uid(), uid(), north["case"], uid())

    def transaction(route):
        return full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor)

    with transaction(None):
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (tenant, binding.account_id, uid()))
        session = voice.create_thread_bound_session(
            conn, binding=binding, transport="WEBRTC", provider_session_ref=binding.provider_ref,
            recording_policy={"recording": False}, recording_notice_given=False)
        route = VoiceRoute(binding, session["id"], uid(), uid(), 1, 1, TransportKind.WEBRTC,
                           VerificationTier.CONTRACT_UNIT)
        voice.start_session(conn, **route.local())
    store = GatewayStore(voice=voice, transaction=transaction, agent_options=lambda _: pytest.fail("no dispatch"),
                         segment=lambda *_: Segment("zh-TW", 0.42, "FINAL", "unretained", business_key="booking:demo:1"))
    caps = default_development_capabilities()
    key = CAP_TRANSPORT_MAP[TransportKind.WEBRTC]
    caps[key] = replace(caps[CAP_TRANSPORT_MAP[TransportKind.PBX_ARI_EXTERNAL_MEDIA]],
                        capability_key=key, inventory_model="WEBRTC_PEER")
    gateway = TravelGateway(VoiceGatewayBoundary(caps), tenants=[tenant], resolve=lambda *_: route, store=store)
    gateway.connect(tenant, binding.provider_ref, dict(peer_connection_ref="contract", codec="opus",
                                                       sample_rate_hz=48000, ice_state="connected"))
    return gateway, route


def send(gateway, route, index, kind, **payload):
    return gateway.ingest(MediaEventEnvelope(
        event_version="1.0", event_id=f"evt-{index}", source_event_id=f"src-{index}", sequence=index,
        **route.gateway(), transport=route.transport, verification_tier=route.tier, connection_generation=1,
        owner_epoch=1, playback_generation=1, playback_sequence=0, response_id="response", item_id="item",
        call_id=f"call-{index}", kind=kind, occurred_at="2026-12-21T00:00:00Z",
        payload_hash=media_event_payload_hash(payload), payload=payload))


def test_denied_recording_live_turn_and_barge_in(call):
    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    gateway.notice(*args, notice_ref="travel:notice", played_ref="played")
    state = gateway.recording(*args, decision=RecordingDecision.DECLINED, proof=RecordingProofKind.DTMF)
    assert not state.recording_active and state.live_voice_allowed
    send(gateway, route, 1, "input_transcript", text="not retained")
    with pytest.raises(PermissionError, match="unverified proposal"):
        send(gateway, route, 2, "tool_proposal", tool_name="booking.propose", arguments={},
             business_operation_key="booking:demo:1")
    with gateway.store.control(route) as (conn, voice):
        turn = voice_repository.latest_turn(conn, **route.local())
        assert turn["transcript_ref"] is None and turn["status"] == "FINAL"
        playback = voice.create_playback(conn, **route.local(), demand_revision=turn["demand_revision"])
    send(gateway, route, 3, "response_started")
    send(gateway, route, 4, "barge_in_truncated")
    with gateway.store.control(route) as (conn, voice):
        assert conn.execute("SELECT status FROM voice_playback WHERE id=%s", (playback,)).fetchone() == ("INTERRUPTED",)
        events = conn.execute("SELECT payload FROM outbox_event WHERE aggregate_type='VoiceGateway' "
                              "AND aggregate_id=%s ORDER BY sequence", (route.session_id,)).fetchall()
        assert [e[0]["kind"] for e in events] == ["input_transcript", "response_started", "barge_in_truncated"]
        assert events[0][0]["turn_id"] == turn["id"] and "not retained" not in str(events)
    send(gateway, route, 5, "disconnected")
    with gateway.store.control(route) as (conn, voice):
        challenge = voice.issue_resume_challenge(conn, **route.local(), proof="verified", expires_at="infinity")
    record, resumed = gateway.reconnect(*args, challenge_id=challenge, proof="verified")
    assert record.connection_generation == 2 and resumed["id"] == route.session_id
    assert resumed["continuation"]["case_id"] == route.binding.case_id


def test_missed_transfer_preserves_work_before_connected(call):
    gateway, route = call
    args = (route.binding.tenant_id, route.binding.provider_ref)
    missed = gateway.request_transfer(*args, "desk")
    assert gateway.transfer_result(*args, missed.transfer_id, TransferState.FAILED_NO_AGENT).followup_preserved
    with gateway.store.control(route) as (conn, _):
        local = gateway.store.transfer_id(conn, route, missed.transfer_id)
        assert conn.execute("SELECT case_id::text FROM work WHERE id=%s", (local,)).fetchone() == (route.binding.case_id,)
    next_call = gateway.request_transfer(*args, "desk")
    gateway.transfer_result(*args, next_call.transfer_id, TransferState.RINGING)
    with pytest.raises(ValueError):
        gateway.transfer_result(*args, next_call.transfer_id, TransferState.BRIDGED_CONNECTED)
    bridge = gateway.transfer_result(*args, next_call.transfer_id, TransferState.BRIDGED_CONNECTED,
                                     connected_ref="contract-bridge")
    assert bridge.owner_epoch_after == 2
    with gateway.store.control(route) as (conn, _):
        _, case = voice_repository.lock_session_and_case(conn, **route.local())
        assert case["current_owner"]["actor_kind"] == "HUMAN_MERCHANT"
