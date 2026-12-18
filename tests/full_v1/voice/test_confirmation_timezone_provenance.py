"""以可載入的 TZif 驗證覆誦與同版報價同意的時區來源。"""
from datetime import datetime, timedelta, timezone
from importlib.resources import files
from pathlib import Path
from unittest.mock import patch
import zoneinfo

import pytest

from connectors.idempotency import request_hash
from services.voice.consent import Attestation, consent_evidence, quote_target
from services.voice.errors import VoiceStateConflict
from services.voice.service import VoiceService


ALIASES = ("localtime", "posixrules", "posix/localtime", "right/posixrules",
           "nested/zone/LocalTime", "posix/POSIXRULES")
VALID = ("Asia/Taipei", "UTC")


@pytest.fixture(params=ALIASES + VALID)
def zone(request, tmp_path):
    key = request.param
    original = zoneinfo.TZPATH
    source_key = key if key in VALID else "UTC"
    source = next((Path(root, source_key) for root in original
                   if Path(root, source_key).is_file()), None)
    if source is None:
        source = files("tzdata.zoneinfo").joinpath(*source_key.split("/"))
    target = tmp_path / key
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source.read_bytes())
    zoneinfo.ZoneInfo.clear_cache(only_keys=[key])
    try:
        zoneinfo.reset_tzpath([tmp_path])
        assert zoneinfo.ZoneInfo(key).key == key
        yield key
    finally:
        zoneinfo.reset_tzpath(original)
        zoneinfo.ZoneInfo.clear_cache(only_keys=[key])


@pytest.fixture
def confirmation(zone):
    now = datetime.now(timezone.utc)
    fields = dict(service_date="2027-01-01", timezone=zone, party_size=2,
                  amount_minor_units=1800, currency="TWD")
    content = dict(service_date=fields["service_date"], timezone=zone, party_size=2,
                   offer="tour", service_version="v1", source_ref="catalog:1",
                   terms="可退", quote_revision=3, demand_revision=1)
    quote = dict(tenant_id="t", case_id="c", id="q", content=content,
                 content_hash=request_hash(content), total_amount_minor_units="1800",
                 total_currency="TWD", total_currency_scale_ref="scale",
                 expires_at=now + timedelta(minutes=10))
    proof = Attestation("t", "c", "s", 1, 1, 0, quote_target(quote), "replay", "answer",
                        "EXPLICIT_ACCEPT", 0.95, now + timedelta(minutes=5))
    return dict(quote=quote, proof=proof, now=now, minimum_confidence=0.9,
                turn=dict(id="turn", tenant_id="t", session_id="s", turn_no=1,
                          demand_revision=1, status="CONFIRMED", transcript_ref="answer",
                          confirmed_fields=fields),
                session=dict(id="s", tenant_id="t", case_id="c", status="ACTIVE",
                             case_owner_revision=0),
                case=dict(id="c", tenant_id="t", demand_revision=1, owner_revision=0))


def test_consent_evidence(zone, confirmation):
    evidence = consent_evidence(**confirmation)
    if zone in ALIASES:
        assert evidence is None
    else:
        assert evidence["target_hash"] == confirmation["proof"].target_hash
        assert evidence["quote_revision"] == 3


def test_record_turn(zone, confirmation):
    service = VoiceService(consent_verifier=lambda *_: confirmation["proof"],
                           minimum_confidence=0.9)
    args = dict(tenant_id="t", session_id="s", status="CONFIRMED",
                expected_demand_revision=1, expected_owner_revision=0,
                confirmed_fields=confirmation["turn"]["confirmed_fields"],
                transcript_ref="answer", quote_id="q")
    with patch("services.voice.service.voice_repository") as repo, patch(
        "services.voice.service.fulfillment_repository.get_quote_snapshot",
        return_value=confirmation["quote"],
    ):
        repo.lock_session_and_case.return_value = confirmation["session"], confirmation["case"]
        repo.latest_turn.return_value = None
        if zone in ALIASES:
            with pytest.raises(VoiceStateConflict, match="IANA timezone"):
                service.record_turn(None, **args)
            repo.lock_session_and_case.assert_not_called()
            repo.append_turn.assert_not_called()
        else:
            turn_id = service.record_turn(None, **args)
            repo.append_turn.assert_called_once()
            evidence = repo.append_turn.call_args.kwargs["consent"]
            assert evidence["turn_id"] == turn_id
            assert evidence["target_hash"] == confirmation["proof"].target_hash
