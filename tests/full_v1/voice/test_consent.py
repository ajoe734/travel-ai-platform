from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from connectors.idempotency import request_hash
from services.voice.consent import Attestation, consent_evidence, quote_target


@pytest.fixture
def context():
    now = datetime.now(timezone.utc)
    content = dict(service_date="2027-01-01", timezone="Asia/Taipei", party_size=2,
                   terms="可退", offer="tour", service_version="v1", source_ref="catalog:1",
                   quote_revision=1, demand_revision=1, fees={"tax": "included"})
    quote = dict(tenant_id="t", case_id="c", id="q", content=content, content_hash=request_hash(content),
                 total_amount_minor_units="1800", total_currency="TWD", total_currency_scale_ref="scale",
                 expires_at=now + timedelta(minutes=10))
    fields = dict(service_date="2027-01-01", timezone="Asia/Taipei", party_size=2,
                  amount_minor_units=1800, currency="TWD")
    turn = dict(tenant_id="t", session_id="s", id="turn", turn_no=2, status="CONFIRMED",
                demand_revision=1, transcript_ref="answer", confirmed_fields=fields)
    proof = Attestation("t", "c", "s", 2, 1, 0, quote_target(quote), "replay", "answer",
                        "EXPLICIT_ACCEPT", 0.95, now + timedelta(minutes=5))
    return dict(proof=proof, quote=quote, turn=turn, now=now, minimum_confidence=0.9,
                case=dict(tenant_id="t", id="c", owner_revision=0, demand_revision=1),
                session=dict(id="s", tenant_id="t", case_id="c", case_owner_revision=0, status="ACTIVE"))


def test_expiry_is_exclusive(context):
    evidence = consent_evidence(**context)
    assert evidence["expires_at"] == context["proof"].expires_at.isoformat()
    context["now"] = context["proof"].expires_at
    assert consent_evidence(**context) is None
    context["proof"] = replace(context["proof"], expires_at=context["now"] + timedelta(hours=1))
    assert consent_evidence(**context)["expires_at"] == context["quote"]["expires_at"].isoformat()
    context["now"] = context["quote"]["expires_at"]
    assert consent_evidence(**context) is None


@pytest.mark.parametrize("change", [
    dict(response="SILENCE"), dict(response="嗯"), dict(response="REJECT"),
    dict(confidence=0.89), dict(confidence=True), dict(confidence=float("nan")),
    dict(replay_ref=" "), dict(transcript_ref="other"), dict(tenant_id="other"),
    dict(case_id="other"), dict(session_id="other"), dict(turn_no=1),
    dict(owner_revision=1), dict(demand_revision=2), dict(target_hash="wrong"),
])
def test_untrusted_or_misdirected(context, change):
    context["proof"] = replace(context["proof"], **change)
    assert consent_evidence(**context) is None


@pytest.mark.parametrize("change", [
    dict(terms="不可退"), dict(quote_revision=2), dict(service_version="v2"),
    dict(fees={"tax": "excluded"}), dict(source_ref="catalog:2"),
])
def test_same_date_and_total_different_offer(context, change):
    quote = context["quote"]
    assert consent_evidence(**context)
    quote["content"].update(change)
    assert consent_evidence(**context) is None
    quote["content_hash"] = request_hash(quote["content"])
    assert consent_evidence(**context) is None


@pytest.mark.parametrize("change", [
    dict(terms=""), dict(quote_revision=True), dict(demand_revision=2), dict(party_size=3),
    dict(timezone="UTC"), dict(service_date="2027-01-02"),
])
def test_even_attested_incomplete_or_inconsistent_quote_fails(context, change):
    quote = context["quote"]
    quote["content"].update(change)
    quote["content_hash"] = request_hash(quote["content"])
    context["proof"] = replace(context["proof"], target_hash=quote_target(quote))
    assert consent_evidence(**context) is None


def test_case_must_belong_to_same_tenant(context):
    context["case"]["tenant_id"] = "other"
    assert consent_evidence(**context) is None


@pytest.mark.parametrize("boundary", ["proof", "quote", "replay"])
def test_recheck_uses_service_time_after_reading_evidence_without_mutating_turn(context, monkeypatch, boundary):
    from db.repository import fulfillment_repository, voice_repository
    from services.voice.service import VoiceService

    if boundary == "quote":
        context["proof"] = replace(context["proof"], expires_at=context["now"] + timedelta(hours=1))
    stored = consent_evidence(**context)
    stored["utterance_ref"] = stored.pop("transcript_ref")
    fields = dict(context["turn"]["confirmed_fields"], consent=stored)
    saved = dict(context["turn"], transcript_ref=None, confirmed_fields=fields)
    reads = []
    monkeypatch.setattr(voice_repository, "lock_session_and_case", lambda *a, **kw: (context["session"], context["case"]))
    monkeypatch.setattr(voice_repository, "ai_owns_case", lambda case: True)
    monkeypatch.setattr(voice_repository, "case_actions", lambda *a, **kw: [])
    monkeypatch.setattr(voice_repository, "latest_turn", lambda *a, **kw: saved)

    def current_quote(conn, *, tenant_id, quote_id):
        assert (tenant_id, quote_id) == ("t", "q")
        reads.append("quote")
        return context["quote"]

    def clock():
        assert reads[-1] == "quote"
        reads.append("time")
        return context["now"] if boundary == "replay" else datetime.fromisoformat(stored["expires_at"])

    monkeypatch.setattr(fulfillment_repository, "get_quote_snapshot", current_quote)
    service = VoiceService(clock=clock, minimum_confidence=0.9, consent_verifier=lambda *_: context["proof"])
    for _ in range(2):
        evidence = service.verify_consent(None, tenant_id="t", case_id="c", session_id="s",
                                          turn_id="turn", current_quote_id="q")
        assert evidence == (stored if boundary == "replay" else None)
        assert saved["confirmed_fields"]["consent"] == stored and saved["transcript_ref"] is None
    assert reads == ["quote", "time"] * 2
