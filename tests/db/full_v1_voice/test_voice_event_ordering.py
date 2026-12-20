"""合成通話經正式服務與 PostgreSQL，僅供應商使用既有 mock。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.mocks.experience_reservation import ExperienceReservationMock
from db.repository import case_repository, db, execution_repository, voice_repository, work_repository
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.service import FulfillmentService
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService
from tests.db.test_fulfillment_workflow import SESSION_ID, _accept_and_approve


@pytest.fixture
def call(conn, tenant_a, case_factory):
    case_id = case_factory(tenant_a)
    voice = VoiceService()
    with db.tenant_transaction(conn, tenant_a):
        case = case_repository.get_case(conn, tenant_id=tenant_a, case_id=case_id)
        session = voice.create_session(
            conn, tenant_id=tenant_a, case_id=case_id, transport="SIP_TEST",
            provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=False,
        )
        scope = {"tenant_id": tenant_a, "session_id": session["id"]}
        voice.start_session(conn, **scope)
    return voice, scope, case


def _check_call(conn, scope, original, revision, status="ACTIVE"):
    session = voice_repository.get_session(conn, **scope)
    assert (session["case_id"], session["status"]) == (original["id"], status)
    case = case_repository.get_case(conn, tenant_id=scope["tenant_id"], case_id=session["case_id"])
    assert case["demand_revision"] == revision
    assert case["current_owner"] == original["current_owner"]
    assert case["owner_revision"] == session["case_owner_revision"] == original["owner_revision"]


def test_late_confirmation_and_playback_after_correction(conn, tenant_a, call):
    voice, scope, case = call
    old = dict(service_date="2026-12-05", timezone="Asia/Taipei", party_size=2,
               amount_minor_units=1800, currency="TWD")
    corrected = dict(old, service_date="2026-12-06", party_size=3, amount_minor_units=2700)
    turn = dict(scope, status="CONFIRMED", expected_owner_revision=case["owner_revision"])
    params = (tenant_a, scope["session_id"])

    def playbacks():
        return conn.execute(
            """SELECT id::text, demand_revision, status FROM voice_playback
               WHERE tenant_id=%s AND session_id=%s ORDER BY id""", params,
        ).fetchall()

    def turns():
        return conn.execute(
            """SELECT demand_revision, status, confirmed_fields FROM voice_turn
               WHERE tenant_id=%s AND session_id=%s ORDER BY turn_no""", params,
        ).fetchall()

    with db.tenant_transaction(conn, tenant_a):
        voice.record_turn(conn, **turn, expected_demand_revision=1, confirmed_fields=old)
        playing = voice.create_playback(conn, **scope, demand_revision=1)
        queued = voice.create_playback(conn, **scope, demand_revision=1)
        voice.set_playback_status(conn, tenant_id=tenant_a, playback_id=playing, status="PLAYING")
        _check_call(conn, scope, case, 1)
        assert playbacks() == sorted([(playing, 1, "PLAYING"), (queued, 1, "QUEUED")])
        assert turns() == [(1, "CONFIRMED", old)]

    stopped = [(pid, 1, "INTERRUPTED") for pid in (playing, queued)]
    with db.tenant_transaction(conn, tenant_a):
        assert voice.interrupt_for_correction(conn, **scope, expected_resume_count=0, expected_demand_revision=1) == 2
        _check_call(conn, scope, case, 2)
        assert playbacks() == sorted(stopped)
        assert turns() == [(1, "SUPERSEDED", old)]
        voice.record_turn(conn, **turn, expected_demand_revision=2, confirmed_fields=corrected)
        current = voice.create_playback(conn, **scope, demand_revision=2)
        voice.set_playback_status(conn, tenant_id=tenant_a, playback_id=current, status="PLAYING")

    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(VoiceStateConflict, match="stale demand"):
            voice.record_turn(conn, **turn, expected_demand_revision=1, confirmed_fields=old)
        for pid, late_status in ((playing, "PLAYED"), (queued, "PLAYING")):
            with pytest.raises(VoiceStateConflict):
                voice.set_playback_status(conn, tenant_id=tenant_a, playback_id=pid, status=late_status)
        _check_call(conn, scope, case, 2)
        assert turns() == [(1, "SUPERSEDED", old), (2, "CONFIRMED", corrected)]
        assert playbacks() == sorted(stopped + [(current, 2, "PLAYING")])


def test_resume_unknown_booking_only_reconciles_original_dispatch(conn, tenant_a, call, app_database_url):
    voice, scope, case = call
    provider = Mock(wraps=ExperienceReservationMock({SESSION_ID: 10}))
    fulfillment = FulfillmentService(provider, worker_connection_factory=lambda: db.connect(app_database_url))
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case["id"])
    work_id = accepted["work"]["id"]
    task = approved["task"]
    dispatch = dict(tenant_id=tenant_a, task_id=task["id"], holder="voice-worker")
    result = fulfillment.dispatch_booking(
        conn, **dispatch, now="2026-12-01T00:10:00+00:00", simulate_timeout=True,
    )
    assert result["outcome"] == "UNKNOWN"

    def check_operation(status):
        work = work_repository.get_work(conn, tenant_id=tenant_a, work_id=work_id)
        assert work["case_id"] == case["id"]
        tasks = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_a, work_id=work_id)
        assert [(t["id"], t["business_key"], t["status"]) for t in tasks] == [
            (task["id"], task["business_key"], status)
        ]
        return conn.execute(
            """SELECT a.id, a.attempt_kind, o.transport_result, o.outcome
               FROM execution_attempt a LEFT JOIN execution_attempt_observation o
                 ON (o.tenant_id, o.attempt_id) = (a.tenant_id, a.id)
               WHERE a.tenant_id=%s AND a.task_id=%s ORDER BY a.attempt_no, o.sequence""",
            (tenant_a, task["id"]),
        ).fetchall()

    with db.tenant_transaction(conn, tenant_a):
        sent, = check_operation("UNKNOWN")
        assert sent[1:] == ("DISPATCH", "TIMEOUT", "UNKNOWN")
        disconnected = voice.disconnect_session(conn, **scope)
        summary = disconnected["continuation"]
        assert summary["reply_plan"] == {"mode": "IN_SESSION_ONLY"}
        original, = summary["actions"]
        assert original["task_id"] == task["id"] and original["next_step"] == "RECONCILE"
        assert original["business_key"] == task["business_key"]
        _check_call(conn, scope, case, 1, "DISCONNECTED")
        challenge = voice.issue_resume_challenge(
            conn, **scope, proof="synthetic", expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        )

    with db.tenant_transaction(conn, tenant_a):
        assert check_operation("UNKNOWN") == [sent]
        resumed = VoiceService().resume_session(conn, **scope, challenge_id=challenge, proof="synthetic")
        assert resumed["id"] == scope["session_id"]
        assert resumed["continuation"]["actions"] == [original]
        assert conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND correlation_id=%s
               AND event_type='VoiceContinuationRequested'""", (tenant_a, scope["session_id"]),
        ).fetchall() == [(summary,)]
        _check_call(conn, scope, case, 1)
        assert check_operation("UNKNOWN") == [sent]

    now = "2026-12-01T00:11:00+00:00"
    with pytest.raises(WorkPhaseMismatchError, match="UNKNOWN"):
        fulfillment.dispatch_booking(conn, **dispatch, now=now)
    assert fulfillment.reconcile_booking(conn, **dispatch, now=now)["outcome"] == "SUCCEEDED"
    with db.tenant_transaction(conn, tenant_a):
        _check_call(conn, scope, case, 1)
        first, lookup = check_operation("DONE")
        assert first == sent
        assert lookup[1:] == ("RECONCILE", "RESPONSE_RECEIVED", "SUCCEEDED")
    provider.create_booking.assert_called_once()
    provider.lookup_booking.assert_called_once_with(tenant_a, task["business_key"])
