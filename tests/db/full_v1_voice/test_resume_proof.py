"""以合成 WEBRTC 斷線會話驗證續接證明。"""
from hashlib import sha256
from uuid import uuid4

import pytest

from db.repository import db, voice_repository
from services.voice.errors import ResumeChallengeRejected
from tests.db.full_v1_voice.test_connected_receipt_replay import compete
from tests.db.full_v1_voice.test_playback_start_guard import queued, state
from tests.db.full_v1_voice.test_session_activation import evidence


@pytest.mark.parametrize("invalid", ["", " \t\n\u3000", None, 42, b"x"],
                         ids=["empty", "spaces", "null", "number", "bytes"])
def test_reject_issue(conn, tenant_a, queued, invalid):
    voice, _, scope, _ = queued
    with db.tenant_transaction(conn, tenant_a):
        voice.disconnect_session(conn, **scope)
        with pytest.raises(ResumeChallengeRejected):
            voice.issue_resume_challenge(conn, **scope, proof=invalid, expires_at="infinity")
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            "SELECT count(*) FROM voice_resume_challenge WHERE tenant_id=%s AND session_id=%s",
            (tenant_a, scope["session_id"]),
        ).fetchone() == (0,)


@pytest.mark.parametrize("blank", ["", "\t\u3000 "], ids=["empty", "spaces"])
def test_legacy_blank(conn, tenant_a, queued, blank):
    voice, _, scope, key = queued
    challenge = str(uuid4())
    with db.tenant_transaction(conn, tenant_a):
        voice.disconnect_session(conn, **scope)
        # 只植入舊版可寫入的摘要，續接走正式交易。
        conn.execute(
            """INSERT INTO voice_resume_challenge (tenant_id,id,session_id,proof_hash,expires_at)
               VALUES (%s,%s,%s,%s,'infinity')""",
            (tenant_a, challenge, scope["session_id"], sha256(blank.encode()).hexdigest()),
        )
    for attempt, invalid in enumerate([blank, None, 42, b"x", blank], 1):
        with db.tenant_transaction(conn, tenant_a):
            result = voice.resume_session(conn, **scope, challenge_id=challenge, proof=invalid)
            assert result is None
        with db.tenant_transaction(conn, tenant_a):
            assert evidence(conn, scope, challenge) == (attempt, attempt == 5, False)
            assert voice_repository.get_session(conn, **scope)["status"] == "DISCONNECTED"
            assert voice_repository.resume_count(conn, **scope) == 0
            assert state(conn, key) == "QUEUED"
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(ResumeChallengeRejected):
            voice.issue_resume_challenge(conn, **scope, proof=str(uuid4()), expires_at="infinity")


def test_exact_proof_race(conn, tenant_a, app_database_url, queued):
    voice, _, scope, key = queued
    proof = " " + str(uuid4()) + "\u3000"
    with db.tenant_transaction(conn, tenant_a):
        transfer = voice.request_transfer(conn, **scope, destination_ref="desk")
        voice.disconnect_session(conn, **scope)
        challenge = voice.issue_resume_challenge(conn, **scope, proof=proof, expires_at="infinity")
        assert voice.resume_session(conn, **scope, challenge_id=challenge, proof=proof.strip()) is None

    def resume(worker):
        return voice.resume_session(worker, **scope, challenge_id=challenge, proof=proof)

    def first(worker):
        assert resume(worker)["status"] == "TRANSFERRING"

    assert compete(conn, app_database_url, tenant_a, first, resume) is None
    with db.tenant_transaction(conn, tenant_a):
        assert state(conn, key) == "INTERRUPTED"
        assert evidence(conn, scope, challenge) == (1, False, True)
        assert voice_repository.resume_count(conn, **scope) == 1
        assert conn.execute(
            "SELECT id::text FROM voice_transfer WHERE tenant_id=%s AND session_id=%s",
            (tenant_a, scope["session_id"]),
        ).fetchall() == [(transfer,)]
        voice.disconnect_session(conn, **scope)
        assert resume(conn) is None
        assert voice_repository.get_session(conn, **scope)["status"] == "DISCONNECTED"
