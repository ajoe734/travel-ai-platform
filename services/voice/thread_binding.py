"""可信 Voice gateway 與 canonical Conversation Thread 的原子接點。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

from db.repository import conversation_repository, voice_repository

if TYPE_CHECKING:
    from .service import VoiceService


@dataclass(frozen=True)
class TrustedVoiceBinding:
    """已由受信任渠道 adapter 解析的不可猜測識別字。

    此值物件不是身份驗證器；adapter 必須先以自身驗證的帳號／路由結果建立它。
    不接受電話號碼、顯示名稱或模型推測的 Case。
    """

    tenant_id: str
    thread_id: str
    conversation_id: str
    account_id: str
    external_ref: str
    case_id: str
    provider_ref: str


def _existing_session(conn: Any, binding: TrustedVoiceBinding, provider_session_ref: str) -> dict[str, Any] | None:
    rows = conn.execute(
        """SELECT s.id::text,s.thread_id::text,s.conversation_id::text,s.account_id::text,
                  s.case_id::text,s.provider_ref,c.external_ref,s.voice_id::text,
                  v.id::text,v.case_id::text,v.provider_session_ref
             FROM channel_session s
             JOIN channel_conversation c ON (c.tenant_id,c.id)=(s.tenant_id,s.conversation_id)
             LEFT JOIN voice_session v ON (v.tenant_id,v.id)=(s.tenant_id,s.voice_id)
            WHERE s.tenant_id=%s AND s.provider_ref=%s
              AND s.channel='VOICE'""",
        (binding.tenant_id, provider_session_ref),
    ).fetchall()
    if not rows:
        return None
    # 0015's unique key includes account_id while 0006's includes transport.
    # Old concurrent writers may therefore have recorded more than one Voice
    # session for one provider reference.  There is no safe canonical row to
    # replay in that state: accepting whichever row fetchone() returns would
    # make later retries nondeterministic.
    if len(rows) != 1:
        raise ValueError("ambiguous trusted voice provider binding")
    row = rows[0]
    (session_id, thread_id, conversation_id, account_id, case_id, provider_ref,
     external_ref, voice_id, voice_session_id, voice_case_id, voice_provider_ref) = map(str, row)
    actual = (thread_id, conversation_id, account_id, case_id, provider_ref, external_ref,
              voice_id, voice_session_id, voice_case_id, voice_provider_ref)
    expected = (binding.thread_id, binding.conversation_id, binding.account_id, binding.case_id,
                provider_session_ref, binding.external_ref, session_id, session_id,
                binding.case_id, provider_session_ref)
    if actual != expected:
        raise ValueError("trusted voice binding does not match existing channel session")
    voice = voice_repository.get_session(conn, tenant_id=binding.tenant_id, session_id=session_id)
    if voice is None:
        raise ValueError("channel session has no voice session")
    return voice


def bind_voice_session(
        conn: Any, *, voice_service: VoiceService, binding: TrustedVoiceBinding,
        transport: str, provider_session_ref: str, recording_policy: dict[str, Any],
        recording_notice_given: bool,
) -> dict[str, Any]:
    """以既有 repository 的 Thread 鎖序，建立一對一 Voice/Channel session。"""
    if not all(isinstance(value, str) and value.strip() for value in (
            binding.tenant_id, binding.thread_id, binding.conversation_id, binding.account_id,
            binding.external_ref, binding.case_id, binding.provider_ref, provider_session_ref)):
        raise ValueError("trusted voice binding requires non-blank identifiers")
    if binding.provider_ref != provider_session_ref:
        raise ValueError("trusted voice provider reference mismatch")
    # 重播也必須先遵守 create_session 的 transport 邊界，不能因已有 session
    # 而把 SIP 或未知值靜默視為先前的 WEBRTC。
    voice_service._validate_transport(transport)
    tenant_id, _environment = conversation_repository.lock_thread(conn, binding.thread_id)
    if tenant_id != binding.tenant_id:
        raise PermissionError("trusted voice binding tenant mismatch")
    # Preserve the canonical Thread lock order, then serialize the broader
    # provider identity.  A provider ref can legitimately arrive through a
    # different trusted account/Thread, while 0006 and 0015 do not share one
    # database uniqueness key for that identity.  This transaction-scoped lock
    # makes lookup and creation agree with the sequential rejection behaviour.
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (f"voice-provider:{tenant_id}:{provider_session_ref}",),
    )
    existing = _existing_session(conn, binding, provider_session_ref)
    if existing is not None:
        if existing["transport"] != transport:
            raise ValueError("trusted voice binding transport does not match existing voice session")
        return existing
    session = voice_service.create_session(
        conn, tenant_id=binding.tenant_id, case_id=binding.case_id, transport=transport,
        provider_session_ref=provider_session_ref, recording_policy=recording_policy,
        recording_notice_given=recording_notice_given,
    )
    # register_session repeats the same advisory lock (transaction-scoped and reentrant),
    # and supplies the FK/RLS-backed canonical ChannelSession rather than a parallel store.
    conversation_repository.register_session(
        conn, thread_id=binding.thread_id, conversation_id=binding.conversation_id,
        session_id=session["id"], account_id=binding.account_id, channel="VOICE",
        external_ref=binding.external_ref, provider_ref=provider_session_ref,
        case_ids=[binding.case_id], session_case=binding.case_id, status=session["status"],
    )
    return session
