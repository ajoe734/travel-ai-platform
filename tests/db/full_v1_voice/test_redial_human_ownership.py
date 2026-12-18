"""真人先接手，再以同一案件建立合成 WEBRTC 通話。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.voice.errors import TransferDestinationRejected, VoiceSessionNotFound, VoiceStateConflict
from services.voice.service import VoiceService


def active(voice, conn, case):
    session = voice.create_session(
        conn, **case, transport="WEBRTC", provider_session_ref=str(uuid4()),
        recording_policy={}, recording_notice_given=False,
    )
    scope = dict(tenant_id=case["tenant_id"], session_id=session["id"])
    voice.start_session(conn, **scope)
    return scope


def snapshot(conn, scope):
    params = (scope["tenant_id"], scope["session_id"])
    plays = conn.execute(
        "SELECT status FROM voice_playback WHERE tenant_id=%s AND session_id=%s", params,
    ).fetchall()
    events = conn.execute(
        """SELECT event_type FROM outbox_event WHERE tenant_id=%s AND correlation_id=%s
           AND aggregate_type='VoiceQuery' ORDER BY sequence""", params,
    ).fetchall()
    return plays, events


@pytest.fixture
def redial(conn, tenant_a, case_factory, app_database_url):
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    voice = VoiceService(transfer_destinations={"desk"})
    with db.tenant_transaction(conn, tenant_a):
        original = case_repository.get_case(conn, **case)["current_owner"]
        first = active(voice, conn, case)
        voice.disconnect_session(conn, **first)
    with db.connect(app_database_url) as other, db.tenant_transaction(other, tenant_a):
        revision = case_repository.take_over_ownership(
            other, **case, new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk"},
        )
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, case)
        assert voice_repository.get_session(conn, **scope)["case_owner_revision"] == revision
        assert case_repository.get_case(conn, **case)["owner_revision"] == revision
    return voice, scope, case, original


def test_redial_queue(conn, tenant_a, redial):
    voice, scope, _, _ = redial
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.create_playback(conn, **scope, demand_revision=1)
        assert snapshot(conn, scope) == ([], [])


@pytest.mark.parametrize("audio", [True, False])
def test_redial_wait(conn, tenant_a, redial, audio):
    _, scope, _, _ = redial
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    voice = VoiceService(clock=lambda: now)
    query = dict(**scope, demand_revision=1, query_id="price", audio_available=audio)
    with db.tenant_transaction(conn, tenant_a):
        assert voice.query_progress(conn, **query, event="STARTED") is None
        now += timedelta(seconds=3)
        prompt = voice.query_progress(conn, **query, event="WAITING")
        assert (prompt, snapshot(conn, scope)) == (None, ([], []))


def legacy_queue(conn, scope):
    # 模擬修正前已提交的同版排隊列，獨立測起播入口。
    key = dict(tenant_id=scope["tenant_id"], playback_id=str(uuid4()))
    voice_repository.create_playback(conn, **key, session_id=scope["session_id"], demand_revision=1)
    return key


def test_legacy_start_and_handback(conn, tenant_a, redial):
    voice, scope, case, original = redial
    with db.tenant_transaction(conn, tenant_a):
        key = legacy_queue(conn, scope)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **key, status="PLAYING")
        assert snapshot(conn, scope) == ([("QUEUED",)], [])
        case_repository.take_over_ownership(conn, **case, new_owner=original)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **key, status="PLAYING")
        with pytest.raises(VoiceStateConflict):
            voice.create_playback(conn, **scope, demand_revision=1)
        fresh = active(voice, conn, case)
        pid = voice.create_playback(conn, **fresh, demand_revision=1)
        voice.set_playback_status(conn, tenant_id=tenant_a, playback_id=pid, status="PLAYING")
        assert snapshot(conn, fresh) == ([("PLAYING",)], [])
        assert snapshot(conn, scope) == ([("QUEUED",)], [])


@pytest.mark.parametrize("owner", [
    {"actor_kind": kind, "actor_id": str(uuid4())}
    for kind in ("EMPLOYEE", "SYSTEM", "CUSTOMER", "CHANNEL_PRINCIPAL", "UNKNOWN")
] + [{}, {"actor_kind": "AI_AGENT"}, {"actor_kind": "AI_AGENT", "actor_id": "invalid"}, None])
def test_only_ai_actor_can_speak(conn, tenant_a, case_factory, owner):
    voice = VoiceService()
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        case_repository.take_over_ownership(conn, **case, new_owner=owner)
        scope = active(voice, conn, case)
        with pytest.raises(VoiceStateConflict):
            voice.create_playback(conn, **scope, demand_revision=1)
        key = legacy_queue(conn, scope)
        with pytest.raises(VoiceStateConflict):
            voice.set_playback_status(conn, **key, status="PLAYING")
        assert snapshot(conn, scope) == ([("QUEUED",)], [])


def test_redial_transfer_and_tenant_boundary(conn, tenant_a, tenant_b, redial):
    voice, scope, case, _ = redial
    foreign = dict(tenant_id=tenant_b, session_id=scope["session_id"])
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VoiceSessionNotFound):
            voice.create_playback(conn, **foreign, demand_revision=1)
        with pytest.raises(VoiceSessionNotFound):
            voice.query_progress(conn, **foreign, demand_revision=1, query_id="q", event="STARTED")
        with pytest.raises(VoiceSessionNotFound):
            voice.request_transfer(conn, **foreign, destination_ref="desk")
    with db.tenant_transaction(conn, tenant_a):
        session = voice_repository.get_session(conn, **scope)
        revision = session["case_owner_revision"]
        assert session["status"] == "ACTIVE"
        with pytest.raises(TransferDestinationRejected):
            voice.request_transfer(conn, **scope, destination_ref="desk")
    with db.tenant_transaction(conn, tenant_a):
        owner = case_repository.get_case(conn, **case)
        assert owner["current_owner"] == {"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk"}
        assert owner["owner_revision"] == revision
        assert voice_repository.get_session(conn, **scope)["status"] == "ACTIVE"
        assert conn.execute(
            "SELECT id FROM voice_transfer WHERE tenant_id=%s AND session_id=%s",
            (tenant_a, scope["session_id"]),
        ).fetchall() == []
        assert snapshot(conn, scope) == ([], [])


def test_query_completion_after_disconnect(conn, tenant_a, case_factory):
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    voice = VoiceService(clock=lambda: now)
    case = dict(tenant_id=tenant_a, case_id=case_factory(tenant_a))
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, case)
        query = dict(**scope, demand_revision=1, query_id="price")
        voice.query_progress(conn, **query, event="STARTED")
        now += timedelta(seconds=3)
        prompt = voice.query_progress(conn, **query, event="WAITING")
        voice.set_playback_status(conn, tenant_id=tenant_a, playback_id=prompt["playback_id"], status="PLAYING")
        voice.disconnect_session(conn, **scope)
    with db.tenant_transaction(conn, tenant_a):
        assert voice.query_progress(conn, **query, event="COMPLETED") is None
        assert snapshot(conn, scope) == (
            [("INTERRUPTED",)], [("VoiceQueryStarted",), ("VoiceQueryWaiting",), ("VoiceQueryCompleted",)],
        )
