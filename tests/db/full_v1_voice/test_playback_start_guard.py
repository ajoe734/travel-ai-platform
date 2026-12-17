"""合成通話透過正式服務排隊，跨交易驗證起播及結果回報。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService


def active(voice, conn, case):
    session = voice.create_session(
        conn, **case, transport="WEBRTC", provider_session_ref=str(uuid4()),
        recording_policy={}, recording_notice_given=False,
    )
    scope = dict(tenant_id=case["tenant_id"], session_id=session["id"])
    voice.start_session(conn, **scope)
    return scope


def state(conn, key):
    return conn.execute(
        "SELECT status FROM voice_playback WHERE tenant_id=%s AND id=%s",
        (key["tenant_id"], key["playback_id"]),
    ).fetchone()[0]


@pytest.fixture
def queued(conn, tenant_a, case_factory):
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    voice = VoiceService(transfer_destinations={"desk"})
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, case)
        pid = voice.create_playback(conn, **scope, demand_revision=1)
        key = dict(tenant_id=tenant_a, playback_id=pid)
        assert state(conn, key) == "QUEUED"
    return voice, case, scope, key


def invalidate(voice, conn, case, scope, action):
    if action == "disconnect":
        assert voice.disconnect_session(conn, **scope)["status"] == "DISCONNECTED"
    elif action == "close":
        assert voice.close_session(conn, **scope)["status"] == "CLOSED"
    elif action == "transfer":
        voice.request_transfer(conn, **scope, destination_ref="desk")
        assert voice_repository.get_session(conn, **scope)["status"] == "TRANSFERRING"
    else:
        case_repository.take_over_ownership(
            conn, **case, new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk"},
        )


@pytest.mark.parametrize("action", ["disconnect", "close", "transfer", "takeover"])
def test_committed_change(conn, tenant_a, queued, action):
    voice, case, scope, key = queued
    with db.tenant_transaction(conn, tenant_a):
        invalidate(voice, conn, case, scope, action)
    with db.tenant_transaction(conn, tenant_a):
        rejected = False
        try:
            voice.set_playback_status(conn, **key, status="PLAYING")
        except VoiceStateConflict:
            rejected = True
    with db.tenant_transaction(conn, tenant_a):
        assert state(conn, key) == "QUEUED"
        assert rejected
