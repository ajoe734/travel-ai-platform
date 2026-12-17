"""模擬鎖定後的資料列，驗證正式播放入口。"""
from unittest.mock import patch

import pytest

from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService


@pytest.mark.parametrize("status,owner,revision", [
    ("ACTIVE", 1, 1), ("ACTIVE", 2, 2), ("DISCONNECTED", 1, 2),
])
def test_late_enqueue_rejected(status, owner, revision):
    locked = (dict(status=status, case_owner_revision=1),
              dict(owner_revision=owner, demand_revision=2))
    with patch("services.voice.service.voice_repository") as repo:
        repo.lock_session_and_case.return_value = locked
        with pytest.raises(VoiceStateConflict):
            VoiceService().create_playback(None, tenant_id="t", session_id="s",
                                           demand_revision=revision)
        repo.create_playback.assert_not_called()
