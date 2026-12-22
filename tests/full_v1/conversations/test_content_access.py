"""正式文字 adapter、投影及受管服務。只模擬 DB-API 邊界，RLS 另由 PG16 驗收。"""
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from db.repository.conversation_content_repository import ContentKey, store_content
from services.conversations.content_access import play_audio, read_text
from services.conversations.text import ingest_text_inbound
from services.conversations.timeline_projection import ViewerAccess, project_workbench_timeline
from tests.full_v1.conversations.test_text_mapping import (
    ACTOR_HUMAN, CASE_ID, LATER, TENANT, THREAD_ID, _adapter, _binding, _envelope, uid,
)


@pytest.fixture
def capture():
    adapter = _adapter("WEB", 202)
    envelope = _envelope(adapter)
    result = ingest_text_inbound(adapter=adapter, envelope=envelope,
                                 binding=_binding(conversation_num=101, session_num=301), event_id=uid(401))
    key = ContentKey(tenant_id=TENANT, thread_id=THREAD_ID, case_id=CASE_ID, session_id=uid(301),
                     event_id=uid(401), content_ref=envelope.content_ref_id,
                     content_hash=result.event["content_hash"])
    return result, envelope.text, key


def test_reference_projection_and_adapter_hash(capture):
    result, body, key = capture
    timeline = project_workbench_timeline(result.thread, environment="MOCK", now=LATER,
                                          viewer=ViewerAccess(tenant_id=TENANT, viewer_id=ACTOR_HUMAN))
    assert timeline["events"][0]["content_ref"]["id"] == key.content_ref
    assert body not in repr((result.event, timeline))
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = ("INBOUND_MESSAGE", "traveler_visible",
                                                       result.capture.raw_hash)
    conn.execute.return_value.rowcount = 1
    expiry = datetime(2099, 1, 1, tzinfo=timezone.utc)
    assert store_content(conn, key, content=body, retain_until=expiry)
    assert conn.execute.call_args.args[1][3] == body.encode()
    with pytest.raises(ValueError, match="hash"):
        store_content(conn, key, content=body + "!", retain_until=expiry)
    with pytest.raises(ValueError, match="recording"):
        store_content(conn, key, content=b"audio", retain_until=expiry)


@pytest.mark.parametrize("read", [read_text, play_audio])
def test_no_frontend_authority(capture, read):
    _, _, key = capture
    conn = Mock()
    for bad in [replace(key, content_hash=""), replace(key, content_ref="https://private.invalid"),
                replace(key, case_id=None), dict(vars(key), can_play_audio=True)]:
        assert read(conn, bad, purpose="AUDIT") is None
    for bad in [" ", True, None, "bad\x00purpose"]:
        assert read(conn, key, purpose=bad) is None
    with pytest.raises(TypeError):
        read(conn, key, purpose="AUDIT", can_read=True)
    conn.execute.assert_not_called()
    conn.execute.return_value.fetchone.return_value = ("repeatable read",)
    assert read(conn, key, purpose="AUDIT") is None
    assert conn.execute.call_count == 1
