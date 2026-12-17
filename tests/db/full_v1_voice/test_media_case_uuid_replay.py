"""以正式 VoiceService 及 PostgreSQL 驗證案件 UUID 重播。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
import pytest

from db.repository import db, voice_repository
from db.repository.errors import IdempotencyConflict
from services.voice.service import VoiceService


@pytest.fixture
def event(tenant_a, case_factory):
    return dict(tenant_id=tenant_a, case_id=case_factory(tenant_a), producer_ref="line",
                source_event_id=str(uuid4()), media_kind="AUDIO_MESSAGE",
                asset_ref="quarantine://audio/1")


def receipt(conn, event):
    (row,) = conn.execute(
        """SELECT id, case_id, asset_ref, media_kind, payload_hash, status, created_at
           FROM asynchronous_media_intake WHERE producer_ref=%s AND source_event_id=%s""",
        (event["producer_ref"], event["source_event_id"]),
    ).fetchall()
    return row


@pytest.mark.parametrize("variant", [str.upper, lambda value: UUID(value).hex], ids=["upper", "compact"])
def test_replay(conn, tenant_a, event, variant):
    voice = VoiceService()
    with db.tenant_transaction(conn, tenant_a):
        assert voice.receive_asynchronous_media(conn, **event) is True
        before = receipt(conn, event)
        replay = dict(event, case_id=variant(event["case_id"]))
        assert voice.receive_asynchronous_media(conn, **replay) is False
        assert receipt(conn, event) == before
