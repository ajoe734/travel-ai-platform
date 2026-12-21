"""Transport validation, playback output fence, and replay guard.

Mirrors the domain-neutral media invariants audited in DRTS 5dc60fef:
- apps/voice-media-worker/src/pbx/external-media-protocol.ts (codec/ptime)
- apps/voice-media-worker/src/media/output-fence.ts (generated/sent/queued/confirmed/recorded)
- apps/voice-media-worker/src/providers/native-voice/duplex-transport.ts (dedup/at-most-once)
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hmac
from typing import Any, Literal, Mapping

from .errors import MediaContractError
from .types import (
    ControlOwner,
    MediaEventEnvelope,
    PlaybackTimingEvidence,
    TransportKind,
    canonical_json_hash,
    deep_snapshot_dict,
)

ALLOWED_PBX_CODECS: frozenset[str] = frozenset({"ulaw", "alaw"})
ALLOWED_PBX_PTIME_MS: frozenset[int] = frozenset({10, 20, 30})
ALLOWED_WEBRTC_CODECS: frozenset[str] = frozenset({"opus", "pcm16"})
ALLOWED_WEBRTC_SAMPLE_RATES_HZ: frozenset[int] = frozenset({16000, 24000, 48000})


def _require_str(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise MediaContractError("MEDIA_START_INVALID", f"missing or blank {key}")
    return value


def validate_transport_start(transport: TransportKind, payload: Mapping[str, Any]) -> None:
    """Validate transport-specific media start handshake metadata."""
    if not isinstance(payload, Mapping):
        raise MediaContractError("MEDIA_START_INVALID", "media start payload must be a mapping")
    if transport is TransportKind.PBX_ARI_EXTERNAL_MEDIA:
        _require_str(payload, "connection_id")
        _require_str(payload, "channel")
        codec = payload.get("format")
        if codec not in ALLOWED_PBX_CODECS:
            raise MediaContractError(
                "MEDIA_START_INVALID",
                f"unsupported PBX codec {codec!r}; allowed={sorted(ALLOWED_PBX_CODECS)}",
            )
        ptime = payload.get("ptime_ms")
        if type(ptime) is not int or ptime not in ALLOWED_PBX_PTIME_MS:
            raise MediaContractError(
                "MEDIA_START_INVALID",
                f"unsupported PBX ptime_ms {ptime!r}; allowed={sorted(ALLOWED_PBX_PTIME_MS)}",
            )
        frame_size = payload.get("optimal_frame_size")
        if type(frame_size) is not int or frame_size < 1:
            raise MediaContractError("MEDIA_START_INVALID", "optimal_frame_size must be >= 1")
    elif transport is TransportKind.SIP_TRUNK:
        _require_str(payload, "sip_call_id")
        _require_str(payload, "endpoint_name")
        codec = payload.get("codec")
        if codec not in ALLOWED_PBX_CODECS:
            raise MediaContractError("MEDIA_START_INVALID", f"unsupported SIP codec {codec!r}")
        ptime = payload.get("ptime_ms")
        if type(ptime) is not int or ptime not in ALLOWED_PBX_PTIME_MS:
            raise MediaContractError("MEDIA_START_INVALID", f"unsupported SIP ptime_ms {ptime!r}")
    elif transport is TransportKind.WEBRTC:
        _require_str(payload, "peer_connection_ref")
        codec = payload.get("codec")
        if codec not in ALLOWED_WEBRTC_CODECS:
            raise MediaContractError("MEDIA_START_INVALID", f"unsupported WebRTC codec {codec!r}")
        rate = payload.get("sample_rate_hz")
        if type(rate) is not int or rate not in ALLOWED_WEBRTC_SAMPLE_RATES_HZ:
            raise MediaContractError("MEDIA_START_INVALID", f"unsupported sample_rate_hz {rate!r}")
        ice = payload.get("ice_state")
        if ice not in {"new", "checking", "connected", "disconnected", "closed"}:
            raise MediaContractError("MEDIA_START_INVALID", f"invalid ice_state {ice!r}")
    else:
        raise MediaContractError("MEDIA_START_INVALID", f"unsupported transport {transport!r}")


@dataclass
class _ResponsePlaybackState:
    response_id: str
    playback_generation: int
    generated_audio_ms: int = 0
    sent_audio_ms: int = 0
    queued_chunks_ms: list[int] = field(default_factory=list)
    confirmed_audio_ms: int | None = None
    audio_output_done: bool = False
    terminal: bool = False

    @property
    def queued_audio_ms(self) -> int:
        return sum(self.queued_chunks_ms)


class PlaybackOutputFence:
    """Local owner/generation fence separating generated, sent, queued, confirmed, and recorded audio."""

    def __init__(self, initial_owner: ControlOwner = ControlOwner.AI, initial_epoch: int = 0) -> None:
        self.owner: ControlOwner = initial_owner
        self.owner_epoch: int = initial_epoch
        self.playback_generation: int = 1
        self.playback_sequence: int = 0
        self.active_response_id: str | None = None
        self.outcome: str = "idle"
        self.xoff_paused: bool = False
        self._response_states: dict[tuple[str, int], _ResponsePlaybackState] = {}
        self._completed_responses: set[str] = set()
        self.generated_audio_ms: int = 0
        self.sent_audio_ms: int = 0
        self.queued_audio_ms: int = 0
        self.confirmed_audio_ms: int | None = None
        # Recording pipeline is a distinct consent/manifest surface; never inferred here.
        self.recorded_audio_ms: int | None = None
        self._cancelled_responses: dict[str, int] = {}
        self._response_generations: dict[str, int] = {}
        self.min_valid_playback_generation: int = 1

    def _active_state(self) -> _ResponsePlaybackState | None:
        if self.active_response_id is None:
            return None
        return self._response_states.get((self.active_response_id, self.playback_generation))

    def _is_response_playback_complete(self, state: _ResponsePlaybackState | None) -> bool:
        if state is None:
            return False
        return (
            state.queued_audio_ms == 0
            and state.sent_audio_ms > 0
            and state.confirmed_audio_ms == state.sent_audio_ms
        )

    def is_response_cancelled(self, response_id: str | None) -> bool:
        return bool(response_id and response_id in self._cancelled_responses)

    def response_generation(self, response_id: str | None) -> int | None:
        if not response_id:
            return None
        return self._response_generations.get(response_id)

    def reset_connection_playback_floor(self) -> None:
        """Reset per-connection playback generation floor on reconnect while keeping cancelled response history."""
        self.min_valid_playback_generation = 1

    def is_current_playback_scope(self, *, response_id: str | None, playback_generation: int) -> bool:
        if playback_generation != self.playback_generation:
            return False
        if response_id is not None:
            if response_id in self._cancelled_responses:
                return False
            if self.active_response_id != response_id:
                return False
        return True

    def start_response_checked(
        self, response_id: str, owner_epoch: int, playback_generation: int
    ) -> tuple[bool, str | None]:
        if self.owner is not ControlOwner.AI or owner_epoch != self.owner_epoch:
            return False, "stale_owner_epoch_fenced"
        if (
            playback_generation != self.playback_generation
            or response_id in self._cancelled_responses
            or response_id in self._completed_responses
        ):
            return False, "stale_response_ignored"
        existing_gen = self._response_generations.get(response_id)
        if existing_gen is not None and existing_gen != playback_generation:
            return False, "stale_response_ignored"
        if self.active_response_id is not None:
            if self.active_response_id == response_id:
                prev_state = self._active_state()
                if self.outcome == "completed" or (prev_state is not None and prev_state.terminal):
                    return False, "stale_response_ignored"
                return True, None
            prev_state = self._active_state()
            if self.outcome != "completed" or not self._is_response_playback_complete(prev_state):
                return False, "stale_response_ignored"
            self._completed_responses.add(self.active_response_id)
            self.xoff_paused = False
        self.active_response_id = response_id
        self._response_generations[response_id] = playback_generation
        key = (response_id, playback_generation)
        if key not in self._response_states:
            self._response_states[key] = _ResponsePlaybackState(
                response_id=response_id,
                playback_generation=playback_generation,
            )
        self.confirmed_audio_ms = None
        self.outcome = "playing"
        return True, None

    def start_response(self, response_id: str, owner_epoch: int, playback_generation: int | None = None) -> bool:
        gen = self.playback_generation if playback_generation is None else playback_generation
        started, _ = self.start_response_checked(response_id, owner_epoch, gen)
        return started

    def write_audio_chunk(
        self,
        *,
        response_id: str,
        duration_ms: int,
        playback_generation: int,
        owner_epoch: int,
    ) -> Literal["sent", "queued", "fenced"]:
        if type(duration_ms) is not int or duration_ms < 0:
            raise MediaContractError("MEDIA_CHUNK_INVALID", "duration_ms must be a non-negative integer")
        if (
            self.owner is not ControlOwner.AI
            or owner_epoch != self.owner_epoch
            or playback_generation != self.playback_generation
            or self.active_response_id != response_id
        ):
            return "fenced"
        state = self._response_states.get((response_id, playback_generation))
        if state is not None and (state.audio_output_done or state.terminal):
            return "fenced"
        if state is None:
            state = _ResponsePlaybackState(
                response_id=response_id,
                playback_generation=playback_generation,
            )
            self._response_states[(response_id, playback_generation)] = state
        state.generated_audio_ms += duration_ms
        self.generated_audio_ms += duration_ms
        self.playback_sequence += 1
        self.outcome = "playing"
        if self.xoff_paused:
            state.queued_chunks_ms.append(duration_ms)
            self.queued_audio_ms += duration_ms
            return "queued"
        state.sent_audio_ms += duration_ms
        self.sent_audio_ms += duration_ms
        return "sent"

    def apply_media_xoff(self) -> None:
        self.xoff_paused = True

    def apply_media_xon(
        self,
        *,
        response_id: str | None = None,
        playback_generation: int | None = None,
    ) -> int:
        target_gen = self.playback_generation if playback_generation is None else playback_generation
        if target_gen != self.playback_generation:
            return 0
        target_resp = self.active_response_id if response_id is None else response_id
        if target_resp is None or target_resp != self.active_response_id:
            if response_id is None:
                self.xoff_paused = False
            return 0
        self.xoff_paused = False
        state = self._response_states.get((target_resp, target_gen))
        if state is None:
            return 0
        flushed = sum(state.queued_chunks_ms)
        state.queued_chunks_ms.clear()
        state.sent_audio_ms += flushed
        self.queued_audio_ms = max(0, self.queued_audio_ms - flushed)
        self.sent_audio_ms += flushed
        if flushed > 0:
            self.outcome = "playing"
        return flushed

    def mark_audio_output_done(
        self,
        *,
        response_id: str | None,
        playback_generation: int,
        owner_epoch: int,
    ) -> tuple[bool, str | None]:
        if owner_epoch != self.owner_epoch:
            return False, "stale_owner_epoch_fenced"
        if self.active_response_id is None or not self.is_current_playback_scope(
            response_id=response_id,
            playback_generation=playback_generation,
        ):
            return False, "stale_response_ignored"
        state = self._active_state()
        if state is None or state.audio_output_done or state.terminal:
            return False, "stale_response_ignored"
        state.audio_output_done = True
        return True, None

    def mark_response_terminal(
        self,
        *,
        response_id: str | None,
        playback_generation: int,
        owner_epoch: int,
    ) -> tuple[bool, str | None]:
        if owner_epoch != self.owner_epoch:
            return False, "stale_owner_epoch_fenced"
        if self.active_response_id is None or not self.is_current_playback_scope(
            response_id=response_id,
            playback_generation=playback_generation,
        ):
            return False, "stale_response_ignored"
        state = self._active_state()
        if state is None or state.terminal:
            return False, "stale_response_ignored"
        state.audio_output_done = True
        state.terminal = True
        # Zero-audio terminal response has no audio to confirm; close it cleanly
        # without fabricating confirmed_audio_ms so the next response can start.
        if state.generated_audio_ms == 0 and state.sent_audio_ms == 0 and state.queued_audio_ms == 0:
            self._completed_responses.add(self.active_response_id)
            self.active_response_id = None
            self.xoff_paused = False
            self.outcome = "idle" if state.confirmed_audio_ms is None else "completed"
        return True, None

    def mark_playback_confirmed(
        self,
        *,
        response_id: str,
        confirmed_ms: int,
        playback_generation: int,
    ) -> bool:
        if playback_generation != self.playback_generation or self.active_response_id != response_id:
            return False
        state = self._response_states.get((response_id, playback_generation))
        response_sent_ms = state.sent_audio_ms if state is not None else 0
        if type(confirmed_ms) is not int or not (0 <= confirmed_ms <= response_sent_ms):
            raise MediaContractError(
                "PLAYBACK_CURSOR_INVALID",
                f"confirmed_ms={confirmed_ms} must be within 0..response_sent_audio_ms({response_sent_ms})",
            )
        if state is not None and state.confirmed_audio_ms is not None and confirmed_ms < state.confirmed_audio_ms:
            return False
        if state is not None:
            state.confirmed_audio_ms = confirmed_ms
        self.confirmed_audio_ms = confirmed_ms
        if self._is_response_playback_complete(state):
            self.outcome = "completed"
        else:
            self.outcome = "playing"
        return True

    def flush_for_barge_in(
        self,
        reason: str,
        *,
        target_response_id: str | None = None,
        advance_barge_in_floor: bool = False,
    ) -> dict[str, Any]:
        previous_generation = self.playback_generation
        previous_response = self.active_response_id
        previous_state = (
            self._response_states.get((previous_response, previous_generation))
            if previous_response is not None
            else None
        )
        discarded_ms = sum(previous_state.queued_chunks_ms) if previous_state is not None else 0
        if previous_state is not None:
            previous_state.queued_chunks_ms.clear()
        previous_confirmed_ms = (
            previous_state.confirmed_audio_ms if previous_state is not None else self.confirmed_audio_ms
        )
        if previous_response is not None:
            self._cancelled_responses[previous_response] = previous_generation
        if target_response_id is not None:
            self._cancelled_responses[target_response_id] = previous_generation
        self.queued_audio_ms = 0
        self.xoff_paused = False
        self.confirmed_audio_ms = None
        self.playback_generation += 1
        self.active_response_id = None
        self.outcome = "cleared"
        if advance_barge_in_floor:
            self.min_valid_playback_generation = self.playback_generation
        return {
            "reason": reason,
            "previous_response_id": previous_response,
            "previous_generation": previous_generation,
            "new_generation": self.playback_generation,
            "discarded_queued_audio_ms": discarded_ms,
            "sent_audio_ms": self.sent_audio_ms,
            "confirmed_audio_ms": previous_confirmed_ms,
        }

    def apply_playback_control(
        self,
        *,
        kind: str,
        response_id: str | None,
        playback_generation: int,
        owner_epoch: int,
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        """Apply barge_in_truncated / playback_flushed / response_cancelled only for active response & generation."""
        if owner_epoch != self.owner_epoch:
            return False, "stale_owner_epoch_fenced", None
        if not self.is_current_playback_scope(
            response_id=response_id,
            playback_generation=playback_generation,
        ):
            return False, "stale_response_ignored", None
        flush_info = self.flush_for_barge_in(
            kind,
            target_response_id=response_id,
            advance_barge_in_floor=True,
        )
        return True, None, flush_info

    def fence_for_owner_change(self, new_owner: ControlOwner, new_owner_epoch: int) -> dict[str, Any]:
        if new_owner_epoch <= self.owner_epoch:
            raise MediaContractError(
                "OWNER_EPOCH_REGRESSION",
                f"new_owner_epoch={new_owner_epoch} must exceed {self.owner_epoch}",
            )
        result = self.flush_for_barge_in(f"owner_changed:{new_owner.value}")
        self.owner = new_owner
        self.owner_epoch = new_owner_epoch
        return result

    def snapshot(self) -> PlaybackTimingEvidence:
        return PlaybackTimingEvidence(
            playback_generation=self.playback_generation,
            playback_sequence=self.playback_sequence,
            outcome=self.outcome,
            generated_audio_ms=self.generated_audio_ms,
            sent_audio_ms=self.sent_audio_ms,
            queued_audio_ms=self.queued_audio_ms,
            confirmed_audio_ms=self.confirmed_audio_ms,
            recorded_audio_ms=self.recorded_audio_ms,
        )


class ReplayGuard:
    """Per-session duplicate/tamper event guard and at-most-once tool result tracker."""

    def __init__(self) -> None:
        self._event_ids: dict[tuple[str, str, str], str] = {}
        self._source_event_ids: dict[tuple[str, str, str], str] = {}
        self._submitted_results: dict[tuple[str, str, int, str], tuple[str, str | None, str, str]] = {}

    def check_event(
        self,
        event: MediaEventEnvelope,
        *,
        verified_payload_hash: str | None = None,
    ) -> Literal["ACCEPT", "DUPLICATE"]:
        if verified_payload_hash is None:
            try:
                payload_snapshot = deep_snapshot_dict(event.payload)
            except Exception as exc:
                raise MediaContractError(
                    "PAYLOAD_INVALID",
                    "event payload must be a strictly JSON-representable object without circular references",
                ) from exc
            computed_hash = canonical_json_hash(payload_snapshot)
        else:
            computed_hash = verified_payload_hash
        if not isinstance(event.payload_hash, str) or not hmac.compare_digest(computed_hash, event.payload_hash):
            raise MediaContractError(
                "PAYLOAD_HASH_MISMATCH",
                "event payload_hash does not match canonical SHA-256 digest of event payload",
            )
        ekey = (event.tenant_id, event.voice_session_id, event.event_id)
        skey = (event.tenant_id, event.voice_session_id, event.source_event_id)
        seen_e = self._event_ids.get(ekey)
        seen_s = self._source_event_ids.get(skey)
        if seen_e is not None:
            if seen_e != computed_hash:
                raise MediaContractError(
                    "REPLAY_PAYLOAD_CONFLICT",
                    f"event_id {event.event_id} replayed with different payload_hash",
                )
            return "DUPLICATE"
        if seen_s is not None:
            if seen_s != computed_hash:
                raise MediaContractError(
                    "REPLAY_PAYLOAD_CONFLICT",
                    f"source_event_id {event.source_event_id} replayed with different payload_hash",
                )
            return "DUPLICATE"
        self._event_ids[ekey] = computed_hash
        self._source_event_ids[skey] = computed_hash
        return "ACCEPT"

    def get_tool_call_binding(
        self,
        tenant_id: str,
        voice_session_id: str,
        connection_generation: int,
        call_id: str,
    ) -> tuple[str, str | None, str, str] | None:
        return self._submitted_results.get((tenant_id, voice_session_id, connection_generation, call_id))

    def bind_tool_call(
        self,
        tenant_id: str,
        voice_session_id: str,
        connection_generation: int,
        call_id: str,
        binding: tuple[str, str | None, str, str],
    ) -> Literal["BOUND", "MATCHED", "CONFLICT"]:
        key = (tenant_id, voice_session_id, connection_generation, call_id)
        existing = self._submitted_results.get(key)
        if existing is None:
            self._submitted_results[key] = binding
            return "BOUND"
        if existing == binding:
            return "MATCHED"
        return "CONFLICT"

    def submit_tool_result_once(
        self,
        tenant_id: str,
        voice_session_id: str,
        connection_generation: int,
        call_id: str,
    ) -> bool:
        key = (tenant_id, voice_session_id, connection_generation, call_id)
        if key in self._submitted_results:
            return False
        self._submitted_results[key] = ("", None, "", "")
        return True
