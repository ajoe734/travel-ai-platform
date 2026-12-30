"""工作台由受信任登入建立 store_transaction。用途由服務端操作決定，引用只供定位。

逐次查核 PG 的據點成員、事件級授權、同意與保留期限。拒絕或缺件一律回傳
None。播放端僅能串流當次取得的位元組，不產生可重用網址，不快取授權結果。
"""
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import wave

from connectors.voice_gateway.types import (
    GATEWAY_SCHEMA_VERSION, RecordingConsentRecord, RecordingDecision, RecordingProofKind, VerificationTier,
)
from db.repository.conversation_content_repository import (
    ContentKey, _read_authorized, _readable_event_ids, resolve_content_key, store_content,
)
from db.repository.voice_repository import _recording_permitted


CASE_REVIEW = "CASE_REVIEW"


@dataclass(frozen=True, kw_only=True)
class RetainedRecording:
    """受管目錄已核對本回合的錄音與當前同意。原始內容不放入事件、日誌或收據。"""
    key: ContentKey
    turn_id: str
    consent: RecordingConsentRecord
    tier: VerificationTier
    retain_until: datetime
    wav: bytes = field(repr=False)

    def valid_for(self, key, turn_id, provider_ref, manifest, environment):
        if (self.key != key or self.turn_id != turn_id
                or not isinstance(self.tier, VerificationTier)
                or environment not in {"MOCK", "SANDBOX", "PRODUCTION"}
                or (environment == "PRODUCTION" and self.tier is not VerificationTier.REAL_MEDIA_CARRIER)):
            return False
        grant = self.consent
        return (type(grant) is RecordingConsentRecord and grant.schema_version == GATEWAY_SCHEMA_VERSION
                and grant.tenant_id == key.tenant_id and grant.catalog_id == "travel"
                and grant.voice_session_id == provider_ref and grant.manifest_ref == manifest
                and all(type(v) is str and v.strip() for v in (
                    grant.consent_id, grant.notice_ref, grant.notice_played_evidence_ref))
                and grant.notice_ref is not None and grant.notice_ref.startswith(f"{grant.catalog_id}:")
                and grant.decision is RecordingDecision.GRANTED and grant.recording_active is True
                and (grant.channel_proof is RecordingProofKind.DTMF
                     or grant.channel_proof is RecordingProofKind.SPOKEN_ATTESTATION))


RetentionPolicy = Callable[[object, ContentKey, str], datetime | None]
RecordingSource = Callable[[object, ContentKey, str, str], RetainedRecording | None]


def playable_wav(audio: bytes) -> bool:
    """保存與播放共用 PCM WAV 檢查，最後一個樣本框也必須讀得到。"""
    try:
        # 直接以 Wave_read 解析記憶體 BytesIO，不經由檔案路徑或 open()。
        with wave.Wave_read(BytesIO(audio)) as stream:
            stream.setpos(stream.getnframes() - 1)
            return (stream.getframerate() > 0
                    and len(stream.readframes(1)) == stream.getnchannels() * stream.getsampwidth())
    except (wave.Error, EOFError, ValueError, OverflowError):
        return False


def _retain_recording(conn, source: RecordingSource, key: ContentKey, turn_id: str, provider_ref: str,
                      media, environment):
    refs = [ref for ref in media if ref["purpose"] == CASE_REVIEW]
    if len(refs) != 1 or refs[0]["retention"] != "RETAINED":
        return
    ref = refs[0]
    recording = source(conn, key, turn_id, ref["content_ref"])
    if (type(recording) is not RetainedRecording
            or not recording.valid_for(key, turn_id, provider_ref, ref["content_ref"], environment)
            or type(recording.retain_until) is not datetime or recording.retain_until.utcoffset() is None):
        return
    if (type(recording.wav) is bytes and sha256(recording.wav).hexdigest() == ref["content_hash"]
            and playable_wav(recording.wav)
            and recording.retain_until > conn.execute("SELECT clock_timestamp()").fetchone()[0]):
        store_content(conn, key, content=recording.wav, retain_until=recording.retain_until)


def retain_content(conn, *, policy: RetentionPolicy | None, tenant_id, thread_id, event, text, attachments=(),
                   recording: RecordingSource | None = None, media=(), environment=None):
    """只在建立事件的原交易內呼叫。文字與錄音分開判定，兩者均不能核發讀取權。"""
    if not isinstance(event, dict):
        return
    kind = event.get("event_type")
    keep_text = policy is not None and isinstance(text, str) and bool(text.strip())
    keep_audio = kind == "TRANSCRIPT" and recording is not None and bool(media)
    if (not (keep_text or keep_audio)
            or kind not in {"INBOUND_MESSAGE", "AI_RESPONSE", "HUMAN_RESPONSE", "TRANSCRIPT"}
            or event.get("retention") != "RETAINED" or not event.get("case") or not event.get("content_ref")):
        return
    key = resolve_content_key(conn, tenant_id=tenant_id, thread_id=thread_id, event_id=event["event_id"],
                              case_id=event["case"]["id"], session_id=event["session"]["id"],
                              content_ref=event["content_ref"]["id"], content_hash=event["content_hash"])
    if key is None:
        return
    if kind == "TRANSCRIPT":
        turn = event["segment"]["turn"]
        if turn["tenant_id"] != tenant_id:
            return
        row = conn.execute("""
            SELECT t.transcript_ref,v.recording_status,v.recording_policy,v.provider_session_ref
            FROM voice_turn t JOIN voice_session v ON (v.tenant_id,v.id)=(t.tenant_id,t.session_id)
            JOIN channel_session s ON (s.tenant_id,s.voice_id)=(v.tenant_id,v.id)
            WHERE t.tenant_id=%s AND v.case_id=%s AND s.id=%s AND t.id=%s
              AND s.channel='VOICE' AND s.provider_ref=v.provider_session_ref
              AND t.status IN ('FINAL','CONFIRMED')
              AND v.recording_status<>'REDACTED' FOR SHARE OF t,v""",
            (tenant_id, key.case_id, key.session_id, turn["id"])).fetchone()
        if not row:
            return
        transcript_ref, status, flags, provider_ref = row
        if recording is not None and status == "RECORDING" and _recording_permitted(flags):
            _retain_recording(conn, recording, key, turn["id"], provider_ref, media, environment)
        # 回合可使用獨立的辨識參照。只有相符的逐字稿引用才允許繼續判定文字保存。
        if transcript_ref != key.content_ref:
            return
    if not keep_text or policy is None:
        return
    deadline = policy(conn, key, kind)
    if deadline is None:
        return
    if type(deadline) is not datetime or deadline.utcoffset() is None:
        raise ValueError("invalid content retention deadline")
    if deadline > conn.execute("SELECT clock_timestamp()").fetchone()[0]:
        store_content(conn, key, content=text, retain_until=deadline, attachments=attachments)


def readable_text_events(conn, *, tenant_id: str, thread_id: str, event_ids,
                         purpose: str = CASE_REVIEW) -> frozenset[str]:
    """回傳當前檢視者在本次交易內有權讀取文字的事件 ID，不回傳任何原文。"""
    return _readable_event_ids(
        conn, tenant_id=tenant_id, thread_id=thread_id,
        event_ids=tuple(event_ids), kind="TEXT", purpose=purpose,
    )


def readable_audio_events(conn, *, tenant_id: str, thread_id: str, event_ids,
                          purpose: str = CASE_REVIEW) -> frozenset[str]:
    """回傳當前檢視者在本次交易內有權播放錄音的事件 ID，不回傳任何音訊。"""
    return _readable_event_ids(
        conn, tenant_id=tenant_id, thread_id=thread_id,
        event_ids=tuple(event_ids), kind="AUDIO", purpose=purpose,
    )


def _read(conn, key, kind, purpose):
    if (type(key) is not ContentKey or not key.valid() or type(purpose) is not str
            or not purpose.strip() or "\x00" in purpose):
        return None
    return _read_authorized(conn, key, kind, purpose)


def read_text(conn, key: ContentKey, *, purpose: str) -> str | None:
    payload = _read(conn, key, "TEXT", purpose)
    return payload.decode("utf-8") if payload is not None else None


def play_audio(conn, key: ContentKey, *, purpose: str) -> bytes | None:
    return _read(conn, key, "AUDIO", purpose)
