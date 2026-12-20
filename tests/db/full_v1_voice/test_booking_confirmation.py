"""使用正式報價、決策與 CustomerConsent，只有來源讀值與口語證詞為合成。"""
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

from connectors.mocks.experience_reservation import ExperienceReservationMock
from db.repository import approval_repository, db
from scripts.full_v1_recovery import synthetic_booking_expiry
from services.authorization.repository import PostgresAuthorizationRepository
from services.authorization.service import AuthorizationService
from services.fulfillment.service import FulfillmentService
from services.voice.booking import booking_confirmation
from services.voice.consent import BookingAttestation, quote_target
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_voice_event_ordering import call
from tests.db.test_fulfillment_workflow import SESSION_ID
from tests.full_v1.booking.test_quote_availability import NOW, account, catalog_for


def test_phone_to_customer_consent(conn, tenant_a, call):
    _, scope, case = call
    connector = ExperienceReservationMock({SESSION_ID: 10})
    connector.account = account(tenant_a)
    terms = dict(shared=[], service_date="2027-01-10", timezone="Asia/Taipei")
    catalog = catalog_for(tenant_a, connector, SESSION_ID, terms=terms)
    customer = dict(actor_kind="CUSTOMER", actor_id=str(uuid4()))
    with db.tenant_transaction(conn, tenant_a):
        result = FulfillmentService(connector, catalog=catalog).accept_order(
            conn, tenant_id=tenant_a, case_id=case["id"], product_id=SESSION_ID, party_size=2,
            principal=customer, decision_expires_at=synthetic_booking_expiry(catalog), now=NOW,
        )
        decision_id = result["decision_id"]
        decision = approval_repository.get_decision_request(conn, tenant_id=tenant_a, decision_id=decision_id)
        quote = result["quote"]
        digest = decision["display_payload"]["confirmation_target_hash"]
        proof = BookingAttestation(
            tenant_a, case["id"], scope["session_id"], 1, 1, 0, quote_target(quote), "read", "answer",
            "EXPLICIT_ACCEPT", 1, quote["expires_at"], decision_id, digest, datetime.now(timezone.utc),
        )
        voice = VoiceService(consent_verifier=lambda *_: proof)
        turn = voice.record_turn(
            conn, **scope, status="CONFIRMED", expected_owner_revision=0, expected_demand_revision=1,
            quote_id=quote["id"], transcript_ref="answer",
            confirmed_fields=dict(service_date=terms["service_date"], timezone=terms["timezone"],
                                  party_size=2, amount_minor_units=200000, currency="TWD"),
        )

    class Authority:
        def confirmation(self, tenant, evidence_ref):
            return booking_confirmation(conn, voice, tenant_id=tenant, session_id=scope["session_id"],
                                        decision_id=decision_id, evidence_ref=evidence_ref)

    authority = Authority()
    auth = AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant_a, authority=authority))
    consent = auth.record_customer_consent(tenant_id=tenant_a, evidence_ref=turn)
    assert consent["target_hash"] == digest and consent["subject"] == customer
    assert auth.record_customer_consent(tenant_id=tenant_a, evidence_ref=turn)["id"] == consent["id"]
    with db.tenant_transaction(conn, tenant_a):
        proof = replace(proof, readback_hash="0" * 64)
        assert authority.confirmation(tenant_a, turn) is None
        proof = replace(proof, readback_hash=digest)
        assert authority.confirmation(tenant_a, turn)["method"] == "VOICE_CONFIRMATION"
        voice.interrupt_for_correction(conn, **scope, expected_demand_revision=1)
        assert authority.confirmation(tenant_a, turn) is None
