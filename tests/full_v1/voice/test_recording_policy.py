"""僅模擬資料庫回傳，經服務與 repository 執行正式判斷。"""
from unittest.mock import Mock

import pytest

from db.repository import voice_repository
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService


@pytest.mark.parametrize("policy", [
    None, [], True, "true", {"recording": None}, {"recording": 1},
    {"recording": "true"}, {"recording": "false"}, {"recording": {"enabled": True}},
    {"recording": True, "notice_version": " "}, {"recording": True, "consent_required": True},
])
def test_unreadable_policy_cannot_authorize(policy):
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = ("NOTICE_GIVEN", policy)
    with pytest.raises(VoiceStateConflict, match="not authorized"):
        VoiceService().set_recording_status(conn, tenant_id="t", session_id="s", status="RECORDING")
    conn.execute.assert_called_once()


def test_cannot_insert_recording_directly():
    conn = Mock()
    with pytest.raises(RuntimeError, match="initial recording"):
        voice_repository.create_session(
            conn, tenant_id="t", session_id="s", case_id="c", transport="WEBRTC",
            provider_session_ref="ref", recording_policy={"recording": True},
            recording_status="RECORDING", case_owner_revision=1,
        )
    conn.execute.assert_not_called()
