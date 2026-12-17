"""合成通話透過 app_role 與正式 migration 驗證錄音政策。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db, voice_repository
from services.voice.errors import VoiceSessionNotFound, VoiceStateConflict
from services.voice.service import VoiceService


@pytest.fixture
def open_call(conn, tenant_a, case_factory):
    def create(policy, notice=True):
        case_id = case_factory(tenant_a)
        voice = VoiceService()
        with db.tenant_transaction(conn, tenant_a):
            session = voice.create_session(
                conn, tenant_id=tenant_a, case_id=case_id, transport="WEBRTC",
                provider_session_ref=str(uuid4()), recording_policy=policy,
                recording_notice_given=notice,
            )
            scope = dict(tenant_id=tenant_a, session_id=session["id"])
            assert session["status"] == "CONNECTING"
            assert voice.start_session(conn, **scope)["status"] == "ACTIVE"
        return voice, scope
    return create


@pytest.mark.parametrize("policy", [{"recording": False}, {}, {"notice_version": "v1"}])
def test_notice_alone_cannot_start(conn, tenant_a, open_call, policy):
    voice, scope = open_call(policy)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_recording_status(conn, **scope, status="RECORDING")
        session = voice_repository.get_session(conn, **scope)
        assert (session["status"], session["recording_status"]) == ("ACTIVE", "NOTICE_GIVEN")


@pytest.mark.parametrize("terminal", ["DECLINED", "REDACTED"])
def test_notice_required_and_terminal_states(conn, tenant_a, open_call, terminal):
    voice, scope = open_call({"recording": True, "notice_version": "v1"}, notice=False)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_recording_status(conn, **scope, status="RECORDING")
        voice.set_recording_status(conn, **scope, status="NOTICE_GIVEN")
        if terminal == "REDACTED":
            voice.set_recording_status(conn, **scope, status="RECORDING")
            assert voice_repository.get_session(conn, **scope)["recording_status"] == "RECORDING"
        voice.set_recording_status(conn, **scope, status=terminal)
        for target in ("NOTICE_GIVEN", "RECORDING"):
            with pytest.raises(VoiceStateConflict):
                voice.set_recording_status(conn, **scope, status=target)
        assert voice_repository.get_session(conn, **scope)["recording_status"] == terminal


def test_other_tenant_cannot_record(conn, tenant_a, tenant_b, open_call):
    voice, scope = open_call({"recording": True})
    with db.tenant_transaction(conn, tenant_b):
        for tenant in (tenant_a, tenant_b):
            with pytest.raises(VoiceSessionNotFound):
                voice.set_recording_status(conn, tenant_id=tenant, session_id=scope["session_id"],
                                           status="RECORDING")
    with db.tenant_transaction(conn, tenant_a):
        assert voice_repository.get_session(conn, **scope)["recording_status"] == "NOTICE_GIVEN"


@pytest.mark.parametrize("first", ["disable", "decline", "record"])
def test_waiter_checks_committed_row(conn, tenant_a, app_database_url, open_call, first):
    voice, scope = open_call({"recording": True})

    def contender(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '10s'")
            voice.set_recording_status(other, **scope, status="RECORDING")

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            if first == "disable":
                conn.execute(
                    """UPDATE voice_session SET recording_policy='{"recording":false}'
                       WHERE tenant_id=%s AND id=%s""", (tenant_a, scope["session_id"]),
                )
                expected = "NOTICE_GIVEN"
            else:
                expected = "DECLINED" if first == "decline" else "RECORDING"
                voice.set_recording_status(conn, **scope, status=expected)
            pending = pool.submit(contender, other)
            deadline = monotonic() + 5
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (other.info.backend_pid,),
            ).fetchone()[0]:
                assert monotonic() < deadline, "第二條連線沒有等待錄音鎖"
                sleep(0.01)
        with pytest.raises(VoiceStateConflict):
            pending.result(timeout=10)
        with db.tenant_transaction(other, tenant_a):
            assert voice_repository.get_session(other, **scope)["recording_status"] == expected


def test_disabled_recording_allows_audio_message(conn, tenant_a, open_call):
    voice, scope = open_call({"recording": False})
    with db.tenant_transaction(conn, tenant_a):
        session = voice_repository.get_session(conn, **scope)
        event_id = str(uuid4())
        assert voice.receive_asynchronous_media(
            conn, tenant_id=tenant_a, case_id=session["case_id"], producer_ref="line",
            source_event_id=event_id, media_kind="AUDIO_MESSAGE", asset_ref="quarantine://" + event_id,
        )
        intake_id = conn.execute(
            "SELECT id FROM asynchronous_media_intake WHERE tenant_id=%s AND source_event_id=%s",
            (tenant_a, event_id),
        ).fetchone()[0]
        for status in ("SCANNING", "READY"):
            voice.set_media_status(conn, tenant_id=tenant_a, intake_id=intake_id, status=status)
        assert conn.execute(
            "SELECT status FROM asynchronous_media_intake WHERE tenant_id=%s AND id=%s",
            (tenant_a, intake_id),
        ).fetchone() == ("READY",)
        assert voice_repository.get_session(conn, **scope)["recording_status"] == "NOTICE_GIVEN"


@pytest.mark.parametrize("notice", ["false", 1, None])
def test_invalid_notice_does_not_count(conn, tenant_a, open_call, notice):
    voice, scope = open_call({"recording": True}, notice=notice)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            voice.set_recording_status(conn, **scope, status="RECORDING")
        assert voice_repository.get_session(conn, **scope)["recording_status"] == "NOT_REQUESTED"
