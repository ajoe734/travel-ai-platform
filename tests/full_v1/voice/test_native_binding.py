"""以合成 repository 回應檢查可信入口，實際落庫另由 PG 驗證。"""
from unittest.mock import MagicMock

import pytest

from db.repository import case_repository, conversation_repository, voice_repository
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding


@pytest.mark.parametrize("transport", ["SIP_TRUNK", "PBX_ARI_EXTERNAL_MEDIA"])
def test_native_transport_requires_binding_and_replays_original(monkeypatch, transport):
    voice = VoiceService()
    conn = MagicMock()
    binding = TrustedVoiceBinding("tenant", "thread", "conversation", "account", "external", "case", "provider")
    options = dict(provider_session_ref=binding.provider_ref, recording_policy={}, recording_notice_given=False)
    with pytest.raises(ValueError, match="WEBRTC"):
        voice.create_session(conn, tenant_id="tenant", case_id="case", transport=transport, **options)
    conn.execute.assert_not_called()

    monkeypatch.setattr(conversation_repository, "lock_thread", lambda *_: ("tenant", "test"))
    register = MagicMock()
    monkeypatch.setattr(conversation_repository, "register_session", register)
    monkeypatch.setattr(case_repository, "get_case", lambda *a, **kw: {"id": "case", "owner_revision": 1})
    insert = MagicMock(side_effect=lambda conn, **kw: dict(id=kw["session_id"], status="CONNECTING", **kw))
    monkeypatch.setattr(voice_repository, "create_session", insert)
    conn.execute.return_value.fetchall.return_value = []

    def bind(kind):
        return voice.create_thread_bound_session(conn, binding=binding, transport=kind, **options)

    first = bind(transport)
    sid = first["id"]
    assert first["transport"] == transport
    assert register.call_args.kwargs["session_id"] == sid
    conn.execute.return_value.fetchall.return_value = [
        (sid, "thread", "conversation", "account", "case", "provider", "external", sid, sid, "case", "provider")
    ]
    monkeypatch.setattr(voice_repository, "get_session", lambda *a, **kw: first)
    assert bind(transport)["id"] == sid
    for other in {"WEBRTC", "SIP_TEST", "SIP_TRUNK", "PBX_ARI_EXTERNAL_MEDIA"} - {transport}:
        with pytest.raises(ValueError, match="transport does not match"):
            bind(other)
    insert.assert_called_once()
    register.assert_called_once()
