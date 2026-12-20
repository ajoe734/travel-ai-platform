"""以正式語音命令及提交後的交接紀錄核對會話邊界。"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from db.repository import case_repository, db
from services.voice.errors import PaymentHandoffOwnershipRejected
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_case_wide_correction import active, run_contended


LINK = "payment-link://checkout/synthetic"


def count(conn, scope):
    return conn.execute(
        "SELECT count(*) FROM voice_payment_handoff WHERE tenant_id=%s AND session_id=%s",
        (scope["tenant_id"], scope["session_id"]),
    ).fetchone()[0]


def test_terminal_handoff(conn, tenant_a, case_factory):
    voice = VoiceService()
    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, tenant_a, case_id)
        voice.create_payment_link_handoff(conn, **scope, payment_link_ref=LINK)

    results = {}
    for command in (voice.disconnect_session, voice.close_session):
        with db.tenant_transaction(conn, tenant_a):
            status = command(conn, **scope)["status"]
        with db.tenant_transaction(conn, tenant_a):
            before = count(conn, scope)
            try:
                voice.create_payment_link_handoff(conn, **scope, payment_link_ref=LINK)
            except PaymentHandoffOwnershipRejected:
                outcome = "rejected"
            else:
                outcome = "accepted"
        with db.tenant_transaction(conn, tenant_a):
            results[status] = (outcome, count(conn, scope) - before)
    assert results == {"DISCONNECTED": ("rejected", 0), "CLOSED": ("rejected", 0)}


def test_disconnect_commits_before_waiting_handoff(conn, tenant_a, case_factory, app_database_url):
    voice = VoiceService()
    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, tenant_a, case_id)

    def disconnect(connection):
        assert voice.disconnect_session(connection, **scope)["status"] == "DISCONNECTED"

    def handoff(other):
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '10s'")
            with pytest.raises(PaymentHandoffOwnershipRejected):
                voice.create_payment_link_handoff(other, **scope, payment_link_ref=LINK)

    run_contended(conn, tenant_a, app_database_url, disconnect, handoff)
    with db.tenant_transaction(conn, tenant_a):
        assert count(conn, scope) == 0


def test_resume_rechecks_order(conn, tenant_a, tenant_b, case_factory, payment_chain_factory):
    voice = VoiceService()
    case_id = case_factory(tenant_a)
    order = payment_chain_factory(tenant_a, case_id, 100)["order_id"]
    unrelated = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    foreign = payment_chain_factory(tenant_b, case_factory(tenant_b), 100)["order_id"]
    with db.tenant_transaction(conn, tenant_a):
        scope = active(voice, conn, tenant_a, case_id)
        voice.disconnect_session(conn, **scope)
        challenge = voice.issue_resume_challenge(
            conn, **scope, proof="otp",
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )
        assert voice.resume_session(conn, **scope, challenge_id=challenge, proof="wrong") is None
        with pytest.raises(PaymentHandoffOwnershipRejected):
            voice.create_payment_link_handoff(conn, **scope, payment_link_ref=LINK, order_id=order)
    with db.tenant_transaction(conn, tenant_a):
        resumed = voice.resume_session(conn, **scope, challenge_id=challenge, proof="otp")
        assert (resumed["status"], str(resumed["case_id"])) == ("ACTIVE", case_id)
        for invalid in (unrelated, foreign, str(uuid4())):
            with pytest.raises(PaymentHandoffOwnershipRejected):
                voice.create_payment_link_handoff(conn, **scope, payment_link_ref=LINK, order_id=invalid)
        assert count(conn, scope) == 0
        handoff = voice.create_payment_link_handoff(conn, **scope, payment_link_ref=LINK, order_id=order)
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(PaymentHandoffOwnershipRejected):
            voice.create_payment_link_handoff(
                conn, tenant_id=tenant_b, session_id=scope["session_id"], payment_link_ref=LINK,
            )
        assert count(conn, scope) == 0
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            """SELECT id::text,order_id::text,payment_link_ref FROM voice_payment_handoff
               WHERE tenant_id=%s AND session_id=%s""", (tenant_a, scope["session_id"]),
        ).fetchall() == [(handoff, order, LINK)]


@pytest.mark.parametrize("change", ["new_ai", "human_redial", "pending_transfer"])
def test_resume_does_not_grant_authority(conn, tenant_a, case_factory, change):
    voice = VoiceService(transfer_destinations={"desk"})
    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        if change == "human_redial":
            case_repository.take_over_ownership(
                conn, tenant_id=tenant_a, case_id=case_id,
                new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk"},
            )
        scope = active(voice, conn, tenant_a, case_id)
        if change == "pending_transfer":
            voice.request_transfer(conn, **scope, destination_ref="desk")
        voice.disconnect_session(conn, **scope)
        challenge = voice.issue_resume_challenge(
            conn, **scope, proof="otp",
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )
        if change == "new_ai":
            case_repository.take_over_ownership(
                conn, tenant_id=tenant_a, case_id=case_id,
                new_owner={"actor_kind": "AI_AGENT", "actor_id": str(uuid4())},
            )
        resumed = voice.resume_session(conn, **scope, challenge_id=challenge, proof="otp")
        assert resumed["status"] == ("TRANSFERRING" if change == "pending_transfer" else "ACTIVE")
        with pytest.raises(PaymentHandoffOwnershipRejected):
            voice.create_payment_link_handoff(conn, **scope, payment_link_ref=LINK)
    with db.tenant_transaction(conn, tenant_a):
        assert count(conn, scope) == 0
