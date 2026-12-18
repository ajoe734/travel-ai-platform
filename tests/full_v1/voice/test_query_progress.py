"""模擬鎖定後的資料列，驗證正式播放入口。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from uuid import uuid4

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


@pytest.mark.parametrize("audio", [True, False])
def test_wait_clock_and_retries(audio):
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = None
    scope = dict(tenant_id=str(uuid4()), session_id=str(uuid4()), query_id="availability",
                 demand_revision=1)

    def emit(event):
        return VoiceService(clock=lambda: now).query_progress(
            conn, **scope, event=event, audio_available=audio,
        )

    def store_event(conn, **data):
        conn.execute.return_value.fetchone.return_value = (
            data["sequence"], data["event_type"], datetime.fromisoformat(data["occurred_at"]),
            data["payload"],
        )

    with patch("services.voice.service.voice_repository") as repo, patch(
        "services.voice.query_progress.outbox_inbox_repository.append_outbox_event", store_event
    ):
        repo.lock_session_and_case.return_value = (
            dict(status="ACTIVE", case_owner_revision=1), dict(owner_revision=1, demand_revision=1),
        )
        assert emit("WAITING") is None
        assert emit("STARTED") is None
        now += timedelta(milliseconds=1999)
        assert emit("STARTED") is None
        assert emit("WAITING") is None
        now += timedelta(milliseconds=1)
        prompt = emit("WAITING")
        assert prompt["text"] == "正在查詢，請稍候。"
        assert prompt["speech"] == (prompt["text"] if audio else None)
        assert prompt["playback_id"] == (
            repo.create_playback.call_args.kwargs["playback_id"] if audio else None
        )
        assert emit("WAITING") is None
        assert repo.create_playback.call_count == int(audio)
