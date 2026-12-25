"""使用正式報價、決策與 CustomerConsent，只有來源讀值與口語證詞為合成。"""
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from time import monotonic, sleep
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from connectors.mocks.experience_reservation import ExperienceReservationMock
from connectors.types import Pending
from db.repository import approval_repository, case_repository, db, voice_repository
from scripts.full_v1_recovery import SyntheticBookingAuthority, synthetic_booking_expiry
from services.authorization.repository import PostgresAuthorizationRepository
from services.authorization.service import AuthorizationService
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.service import FulfillmentService
from services.voice.booking import booking_confirmation
from services.voice.consent import BookingAttestation, quote_target
from services.voice.media import MediaPolicy
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_voice_event_ordering import call
from tests.db.test_fulfillment_workflow import SESSION_ID
from tests.full_v1.booking.test_quote_availability import NOW, account, catalog_for


@pytest.fixture
def phone_booking(conn, tenant_a, call, app_database_url):
    _, scope, case = call
    connector = ExperienceReservationMock({SESSION_ID: 10}, account=account(tenant_a))
    terms = dict(shared=[], service_date="2027-01-10", timezone="Asia/Taipei")
    catalog = catalog_for(tenant_a, connector, SESSION_ID, terms=terms)
    customer = dict(actor_kind="CUSTOMER", actor_id=str(uuid4()))
    with db.tenant_transaction(conn, tenant_a):
        result = FulfillmentService(connector, catalog=catalog).accept_order(
            conn, tenant_id=tenant_a, case_id=case["id"], product_id=SESSION_ID, party_size=2,
            principal=customer, decision_expires_at=synthetic_booking_expiry(catalog), now=NOW,
            expected_demand_revision=1,
        )
        decision_id = result["decision_id"]
        decision = approval_repository.get_decision_request(conn, tenant_id=tenant_a, decision_id=decision_id)
        quote = result["quote"]
        digest = decision["display_payload"]["confirmation_target_hash"]
        proof = BookingAttestation(
            tenant_a, case["id"], scope["session_id"], 1, 1, 0, quote_target(quote), "read", "answer",
            "EXPLICIT_ACCEPT", 1, quote["expires_at"], decision_id, digest, datetime.now(timezone.utc),
        )
        voice = VoiceService(consent_verifier=lambda *_: proof,
                             media_policy_lookup=lambda *_: MediaPolicy(live=True))
        turn = voice.record_turn(
            conn, **scope, status="CONFIRMED", expected_owner_revision=0, expected_demand_revision=1,
            quote_id=quote["id"], confirmation_ref="answer", transcript_ref="private://discard",
            confirmed_fields=dict(service_date=terms["service_date"], timezone=terms["timezone"],
                                  party_size=2, amount_minor_units=200000, currency="TWD"),
        )

        saved = voice_repository.latest_turn(conn, **scope)
        assert saved["transcript_ref"] is None and "private://discard" not in repr(saved)

    class Authority(SyntheticBookingAuthority):
        connection = conn

        def confirmation(self, tenant, evidence_ref):
            return booking_confirmation(self.connection, voice, tenant_id=tenant, session_id=scope["session_id"],
                                        decision_id=decision_id, evidence_ref=evidence_ref)

    with db.tenant_transaction(conn, tenant_a):
        authority = Authority(conn, tenant_a, result, turn)

    def factory(connection, tenant):
        bound = copy(authority)
        bound.connection = connection
        return bound

    fulfillment = FulfillmentService(connector, catalog=catalog, authority_factory=factory,
                                     worker_connection_factory=lambda: db.connect(app_database_url))
    auth = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant_a, authority=authority))
    consent = auth.record_customer_consent(tenant_id=tenant_a, evidence_ref=turn)
    assert consent["target_hash"] == digest and consent["subject"] == customer
    assert auth.record_customer_consent(tenant_id=tenant_a, evidence_ref=turn)["id"] == consent["id"]
    with db.tenant_transaction(conn, tenant_a):
        proof = replace(proof, readback_hash="0" * 64)
        assert authority.confirmation(tenant_a, turn) is None
        proof = replace(proof, readback_hash=digest)
        assert authority.confirmation(tenant_a, turn)["method"] == "VOICE_CONFIRMATION"
        approved = fulfillment.approve_consent(
            conn, tenant_id=tenant_a, work_id=result["work"]["id"], decision_id=decision_id,
            expected_revision=1, selected_option_id="approve", approved_by=customer, verified_actor_ref=turn,
            scope_manifest=[{"item_id": "booking", "operation": "booking.create"}],
            approved_at=NOW, now=NOW,
        )
    dispatch = dict(tenant_id=tenant_a, task_id=approved["task"]["id"], holder="voice", now=NOW)
    return voice, authority, turn, connector, catalog, factory, fulfillment, dispatch


@pytest.mark.parametrize("correction", [True, False])
def test_phone_to_customer_consent(conn, tenant_a, call, phone_booking, correction):
    _, scope, case = call
    _, authority, turn, connector, _, _, fulfillment, dispatch = phone_booking
    with db.tenant_transaction(conn, tenant_a):
        if correction:
            # 其他入口先改了原案，即使通話尚未收到中斷，原 CONFIRMED 也不得派送。
            assert case_repository.revise_demand(conn, tenant_id=tenant_a, case_id=case["id"]) == 2
            assert voice_repository.latest_turn(conn, **scope)["status"] == "CONFIRMED"
            assert authority.confirmation(tenant_a, turn) is None
    if correction:
        with pytest.raises(WorkPhaseMismatchError, match="demand revision"):
            fulfillment.dispatch_booking(conn, **dispatch)
        assert connector.query_availability(SESSION_ID)["booked"] == 0
    else:
        assert fulfillment.dispatch_booking(conn, **dispatch)["outcome"] == "SUCCEEDED"
        assert connector.query_availability(SESSION_ID)["booked"] == 2


def confirm_after_revision(conn, voice, scope, quote, proof):
    """改需求後建立同版的 CONFIRMED 回合與證詞，報價與決策由呼叫端指定。"""
    fields = quote["content"]["terms"]
    return voice.record_turn(
        conn, **scope, status="CONFIRMED", expected_owner_revision=0, expected_demand_revision=2,
        quote_id=quote["id"], confirmation_ref=proof.transcript_ref,
        confirmed_fields=dict(service_date=fields["service_date"], timezone=fields["timezone"],
                              party_size=2, amount_minor_units=200000, currency="TWD"))


@pytest.mark.parametrize("renewed", [False, True], ids=["old_decision", "new_decision"])
def test_new_turn_cannot_confirm_old_decision(conn, tenant_a, call, renewed):
    """回合、證詞與案件都是新版本時，仍須核對決策當時的需求版本。"""
    _, scope, case = call
    connector = ExperienceReservationMock({SESSION_ID: 10}, account=account(tenant_a))
    catalog = catalog_for(tenant_a, connector, SESSION_ID, terms=dict(
        shared=[], service_date="2027-01-10", timezone="Asia/Taipei"))
    customer = dict(actor_kind="CUSTOMER", actor_id=str(uuid4()))

    def accept(revision):
        return FulfillmentService(connector, catalog=catalog).accept_order(
            conn, tenant_id=tenant_a, case_id=case["id"], product_id=SESSION_ID, party_size=2,
            principal=customer, decision_expires_at=synthetic_booking_expiry(catalog), now=NOW,
            expected_demand_revision=revision)

    with db.tenant_transaction(conn, tenant_a):
        result = accept(1)
        assert case_repository.revise_demand(conn, tenant_id=tenant_a, case_id=case["id"]) == 2
        if renewed:
            result = accept(2)
        decision_id, quote = result["decision_id"], result["quote"]
        shown = approval_repository.get_decision_request(
            conn, tenant_id=tenant_a, decision_id=decision_id)["display_payload"]
        proof = BookingAttestation(
            tenant_a, case["id"], scope["session_id"], 1, 2, 0, quote_target(quote), "read", "answer",
            "EXPLICIT_ACCEPT", 1, quote["expires_at"], decision_id, shown["confirmation_target_hash"],
            datetime.now(timezone.utc))
        voice = VoiceService(consent_verifier=lambda *_: proof, media_policy_lookup=lambda *_: MediaPolicy(live=True))
        turn = confirm_after_revision(conn, voice, scope, quote, proof)
        confirmed = booking_confirmation(conn, voice, tenant_id=tenant_a, session_id=scope["session_id"],
                                         decision_id=decision_id, evidence_ref=turn)
    assert (confirmed is not None) == renewed


def wait_for_blocker(owner, pid):
    deadline = monotonic() + 10
    while not owner.execute(
        "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,),
    ).fetchone()[0]:
        assert monotonic() < deadline, "另一交易未等候目前持有的鎖"
        sleep(0.01)


def test_dispatch_first(conn, tenant_a, call, phone_booking, app_database_url):
    _, scope, _ = call
    voice, _, _, connector, catalog, factory, _, dispatch = phone_booking
    pid = conn.info.backend_pid

    def correct():
        with db.tenant_transaction(conn, tenant_a):
            return voice.interrupt_for_correction(
                conn, **scope, expected_demand_revision=1, expected_resume_count=0,
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = None

        def after_resource_lock(worker, tenant):
            # TX1 已持有案件共享鎖，等待插話真正受阻才進入授權重驗。
            nonlocal pending
            assert pending is None
            pending = pool.submit(correct)
            wait_for_blocker(worker, pid)
            return factory(worker, tenant)

        service = FulfillmentService(
            connector, catalog=catalog, authority_factory=after_resource_lock,
            worker_connection_factory=lambda: db.connect(app_database_url),
        )
        # 固定停在 TX2 前，確保插話讀到已提交的 DISPATCH。
        with pytest.raises(RuntimeError, match="simulated process crash"):
            service.dispatch_booking(conn, **dispatch, simulate_crash_after_external=True)
        assert pending.result(timeout=10) == 2

    with db.tenant_transaction(conn, tenant_a):
        (payload,) = conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND correlation_id=%s
               AND event_type='VoiceContinuationRequested'""", (tenant_a, scope["session_id"]),
        ).fetchone()
        action, = payload["actions"]
        assert (action["task_id"], action["status"], action["dispatched"], action["next_step"]) == (
            dispatch["task_id"], "EXECUTING", True, "RECONCILE",
        )
    assert connector.query_availability(SESSION_ID)["booked"] == 2


def test_correction_first(conn, tenant_a, call, phone_booking, app_database_url):
    _, scope, _ = call
    voice, _, _, connector, catalog, factory, _, dispatch = phone_booking
    with db.connect(app_database_url) as worker, ThreadPoolExecutor(max_workers=1) as pool:
        service = FulfillmentService(connector, catalog=catalog, authority_factory=factory,
                                     worker_connection_factory=lambda: worker)
        pid = worker.info.backend_pid
        with db.tenant_transaction(conn, tenant_a):
            assert voice.interrupt_for_correction(
                conn, **scope, expected_demand_revision=1, expected_resume_count=0,
            ) == 2
            pending = pool.submit(service.dispatch_booking, conn, **dispatch)
            wait_for_blocker(conn, pid)
        with pytest.raises(WorkPhaseMismatchError, match="demand revision"):
            pending.result(timeout=10)
    assert connector.query_availability(SESSION_ID)["booked"] == 0


def test_concurrent_confirmation_readers(conn, tenant_a, phone_booking, app_database_url):
    _, authority, turn, _, _, factory, _, _ = phone_booking
    with db.connect(app_database_url) as other, db.tenant_transaction(conn, tenant_a):
        assert authority.confirmation(tenant_a, turn)
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL lock_timeout = '2s'")
            assert factory(other, tenant_a).confirmation(tenant_a, turn)["method"] == "VOICE_CONFIRMATION"


@pytest.mark.parametrize("status", ["EXECUTING", "UNKNOWN", "WAITING"])
def test_dispatched_consent_cannot_be_reused(conn, tenant_a, call, phone_booking, monkeypatch, status):
    _, scope, case = call
    voice, authority, turn, connector, _, _, fulfillment, dispatch = phone_booking
    with db.tenant_transaction(conn, tenant_a):
        quote_id = authority.confirmation(tenant_a, turn)["target_id"]
    if status == "EXECUTING":
        with pytest.raises(RuntimeError, match="simulated process crash"):
            fulfillment.dispatch_booking(conn, **dispatch, simulate_crash_after_external=True)
    else:
        if status == "WAITING":
            monkeypatch.setattr(connector, "create_booking", lambda *args: Pending(
                "provider-ref", "lookup-ref", "審核中", ("received",), NOW,
            ))
        result = fulfillment.dispatch_booking(conn, **dispatch, simulate_timeout=status == "UNKNOWN")
        assert result["task"]["status"] == status

    with db.tenant_transaction(conn, tenant_a):
        action, = voice_repository.case_actions(conn, tenant_id=tenant_a, case_id=case["id"])
        assert (action["task_id"], action["status"], action["dispatched"]) == (dispatch["task_id"], status, True)
        assert voice.verify_consent(
            conn, **scope, case_id=case["id"], turn_id=turn, current_quote_id=quote_id,
        ) is None
        assert authority.confirmation(tenant_a, turn) is None
