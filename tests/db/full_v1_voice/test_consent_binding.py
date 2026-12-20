"""正式 PG 與服務，僅以合成證詞代替受信任的電話確認來源。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from connectors.idempotency import request_hash
from db.repository import case_repository, db, fulfillment_repository, voice_repository
from services.voice.consent import Attestation, quote_target
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService
from tests.db.full_v1_voice.test_voice_event_ordering import call


def offer(conn, tenant_id, case_id, terms="可退", revision=1):
    content = dict(offer="tour", service_version="v1", terms=terms, quote_revision=revision,
                   demand_revision=1, source_ref="catalog:1", service_date="2027-01-01",
                   timezone="Asia/Taipei", party_size=2)
    return fulfillment_repository.create_quote_snapshot(
        conn, tenant_id=tenant_id, case_id=case_id, quote_id=str(uuid4()),
        content=content, content_hash=request_hash(content), total_amount_minor_units="1800",
        total_currency="TWD", total_currency_scale_ref="iso4217-minor-unit-2",
        expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
    )


@pytest.fixture
def binding(conn, tenant_a, call):
    _, scope, case = call
    with db.tenant_transaction(conn, tenant_a):
        quote = offer(conn, tenant_a, case["id"])
    proof = Attestation(tenant_a, case["id"], scope["session_id"], 1, 1, 0, quote_target(quote),
                        "replay", "answer", "EXPLICIT_ACCEPT", 0.96, quote["expires_at"])
    records = {(tenant_a, "answer"): proof}
    voice = VoiceService(consent_verifier=lambda tenant, ref: records.get((tenant, ref)),
                         minimum_confidence=0.9)
    fields = dict(service_date="2027-01-01", timezone="Asia/Taipei", party_size=2,
                  amount_minor_units=1800, currency="TWD")
    params = dict(scope, status="CONFIRMED", expected_demand_revision=1, expected_owner_revision=0,
                  transcript_ref="answer", confirmed_fields=fields, quote_id=quote["id"])
    check = dict(scope, case_id=case["id"], current_quote_id=quote["id"])
    return voice, params, check, records


def test_recheck_current_quote_and_scope(conn, tenant_a, tenant_b, case_factory, binding):
    voice, params, check, records = binding
    other = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        check["turn_id"] = voice.record_turn(conn, **params)
    with db.tenant_transaction(conn, tenant_a):
        evidence = voice.verify_consent(conn, **check)
        assert evidence["turn_id"] == check["turn_id"]
        assert evidence["target_hash"] == records[tenant_a, "answer"].target_hash
        assert VoiceService().verify_consent(conn, **check) is None
        for quote in (offer(conn, tenant_a, check["case_id"], "不可退"),
                      offer(conn, tenant_a, check["case_id"], revision=2)):
            assert voice.verify_consent(conn, **dict(check, current_quote_id=quote["id"])) is None
        assert voice.verify_consent(conn, **dict(check, case_id=other)) is None
        assert voice.verify_consent(conn, **dict(check, turn_id=str(uuid4()))) is None
    with db.tenant_transaction(conn, tenant_b):
        assert voice.verify_consent(conn, **dict(check, tenant_id=tenant_b)) is None
    with db.tenant_transaction(conn, tenant_a):
        assert voice.verify_consent(conn, **check) == evidence
        records.clear()
        assert voice.verify_consent(conn, **check) is None


@pytest.mark.parametrize("change", [dict(response="SILENCE"), dict(confidence=0.3),
                                    dict(turn_no=2), dict(tenant_id="wrong"), dict(case_id="wrong")])
def test_unverified_replay_never_upgraded(conn, tenant_a, binding, change):
    voice, params, check, records = binding
    original = records[tenant_a, "answer"]
    records[tenant_a, "answer"] = replace(original, **change)
    with db.tenant_transaction(conn, tenant_a):
        check["turn_id"] = voice.record_turn(conn, **params)
        records[tenant_a, "answer"] = original
        assert voice.verify_consent(conn, **check) is None
        turn = voice_repository.latest_turn(conn, tenant_id=tenant_a, session_id=params["session_id"])
        assert turn["confirmed_fields"] == params["confirmed_fields"]


@pytest.mark.parametrize("event", ["correction", "takeover", "ordinary"])
def test_invalidation(conn, tenant_a, binding, event):
    voice, params, check, _ = binding
    scope = dict(tenant_id=tenant_a, session_id=params["session_id"])
    with db.tenant_transaction(conn, tenant_a):
        check["turn_id"] = voice.record_turn(conn, **params)
        assert voice.verify_consent(conn, **check)
        if event == "correction":
            assert voice.interrupt_for_correction(conn, **scope, expected_resume_count=0, expected_demand_revision=1) == 2
            updated = voice.record_turn(conn, **dict(params, expected_demand_revision=2))
            assert voice.verify_consent(conn, **dict(check, turn_id=updated)) is None
            with pytest.raises(VoiceStateConflict):
                voice.record_turn(conn, **params)
            assert voice_repository.latest_turn(conn, **scope)["id"] == updated
        elif event == "takeover":
            case_repository.take_over_ownership(conn, tenant_id=tenant_a, case_id=check["case_id"],
                                                new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": str(uuid4())})
            with pytest.raises(VoiceStateConflict):
                voice.record_turn(conn, **params)
            with pytest.raises(VoiceStateConflict):
                voice.interrupt_for_correction(conn, **scope, expected_resume_count=0, expected_demand_revision=1)
        else:
            ordinary = voice.record_turn(conn, **dict(params, quote_id=None))
            assert voice.verify_consent(conn, **dict(check, turn_id=ordinary)) is None
        assert voice.verify_consent(conn, **check) is None


def test_foreign_quote_even_with_matching_target(conn, tenant_a, case_factory, binding):
    voice, params, check, records = binding
    other = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        foreign = offer(conn, tenant_a, other)
        records[tenant_a, "answer"] = replace(records[tenant_a, "answer"], target_hash=quote_target(foreign))
        check["turn_id"] = voice.record_turn(conn, **dict(params, quote_id=foreign["id"]))
        assert voice.verify_consent(conn, **dict(check, current_quote_id=foreign["id"])) is None
