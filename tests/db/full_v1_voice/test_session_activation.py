"""透過正式服務與 app_role 驗證會話啟動邊界。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db, voice_repository
from services.voice.errors import ResumeChallengeRejected, VoiceSessionNotFound, VoiceStateConflict
from services.voice.service import VoiceService


@pytest.fixture
def call(conn, tenant_a, case_factory):
    voice = VoiceService(transfer_destinations={"desk"})
    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, tenant_id=tenant_a, case_id=case_id, transport="WEBRTC",
            provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        assert session["status"] == "CONNECTING"
        assert voice.start_session(conn, **scope)["status"] == "ACTIVE"
    return voice, scope


@pytest.mark.parametrize("state", ["DISCONNECTED", "TRANSFERRING", "ACTIVE", "CLOSED"])
def test_start_only_connecting(conn, tenant_a, call, state):
    voice, scope = call
    with db.tenant_transaction(conn, tenant_a):
        if state == "DISCONNECTED":
            voice.disconnect_session(conn, **scope)
        elif state == "TRANSFERRING":
            voice.request_transfer(conn, **scope, destination_ref="desk")
        elif state == "CLOSED":
            voice.close_session(conn, **scope)
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict):
            result = voice.start_session(conn, **scope)
            pytest.fail(f"unexpected {state} -> {result['status']}")
        assert voice_repository.get_session(conn, **scope)["status"] == state


@pytest.fixture
def challenge(conn, tenant_a, call):
    voice, scope = call
    with db.tenant_transaction(conn, tenant_a):
        voice.disconnect_session(conn, **scope)
        return voice.issue_resume_challenge(
            conn, **scope, proof="valid", expires_at="infinity",
        )


def evidence(conn, scope, challenge):
    return conn.execute(
        """SELECT failed_attempts, locked_at IS NOT NULL, consumed_at IS NOT NULL
           FROM voice_resume_challenge WHERE tenant_id=%s AND session_id=%s AND id=%s""",
        (scope["tenant_id"], scope["session_id"], challenge),
    ).fetchone()


def test_scope_and_expiry(conn, app_database_url, tenant_a, tenant_b, case_factory, call, challenge):
    voice, scope = call
    other_case = case_factory(tenant_a)
    with db.connect(app_database_url) as other:
        with db.tenant_transaction(other, tenant_b):
            for tenant in (tenant_a, tenant_b):
                with pytest.raises(VoiceSessionNotFound):
                    voice.resume_session(other, tenant_id=tenant, session_id=scope["session_id"],
                                         challenge_id=challenge, proof="valid")
            assert evidence(other, scope, challenge) is None
        with db.tenant_transaction(conn, tenant_a):
            session = voice.create_session(
                conn, tenant_id=tenant_a, case_id=other_case, transport="WEBRTC",
                provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=False,
            )
            second = dict(tenant_id=tenant_a, session_id=session["id"])
            voice.start_session(conn, **second)
            voice.disconnect_session(conn, **second)
            assert voice.resume_session(conn, **second, challenge_id=challenge, proof="valid") is None
            assert voice_repository.get_session(conn, **second)["status"] == "DISCONNECTED"
            # 交易開始後才到期，沿用 now() 將誤判為有效。
            expiry = conn.execute("SELECT clock_timestamp()").fetchone()[0]
            expired = voice.issue_resume_challenge(conn, **scope, proof="valid", expires_at=expiry.isoformat())
            assert voice.resume_session(conn, **scope, challenge_id=expired, proof="valid") is None
        with db.tenant_transaction(other, tenant_a):
            assert evidence(other, scope, challenge) == evidence(other, scope, expired) == (0, False, False)
            assert voice_repository.get_session(other, **scope)["status"] == "DISCONNECTED"


@pytest.mark.parametrize("first", ["resume", "close", "wrong"])
def test_contended_resume(conn, app_database_url, tenant_a, call, challenge, first):
    voice, scope = call

    def resume(connection, proof="valid"):
        return voice.resume_session(connection, **scope, challenge_id=challenge, proof=proof)

    def contender(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '10s'")
            return resume(other, "wrong" if first == "wrong" else "valid")

    if first == "wrong":
        for _ in range(3):
            with db.tenant_transaction(conn, tenant_a):
                assert resume(conn, "wrong") is None

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            if first == "close":
                assert voice.close_session(conn, **scope)["status"] == "CLOSED"
            elif first == "resume":
                assert resume(conn)["status"] == "ACTIVE"
            else:
                assert resume(conn, "wrong") is None
            pid = other.info.backend_pid
            pending = pool.submit(contender, other)
            deadline = monotonic() + 5
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,),
            ).fetchone()[0]:
                assert monotonic() < deadline, "第二條連線沒有等待會話鎖"
                sleep(0.01)
        assert pending.result(timeout=10) is None

        with db.tenant_transaction(other, tenant_a):
            expected = {"close": "CLOSED", "resume": "ACTIVE", "wrong": "DISCONNECTED"}
            assert voice_repository.get_session(other, **scope)["status"] == expected[first]
            assert evidence(other, scope, challenge) == (
                5 if first == "wrong" else 0, first == "wrong", first == "resume",
            )
            if first == "resume":
                voice.disconnect_session(other, **scope)
            if first == "wrong":
                with pytest.raises(ResumeChallengeRejected):
                    voice.issue_resume_challenge(other, **scope, proof="new", expires_at="infinity")
            assert resume(other) is None
            assert voice_repository.get_session(other, **scope)["status"] == (
                "CLOSED" if first == "close" else "DISCONNECTED"
            )
