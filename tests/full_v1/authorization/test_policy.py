from copy import deepcopy

import pytest

from services.authorization.errors import AuthorizationError
from services.authorization.policy import Authority, covers, validate_evidence


@pytest.fixture
def consent():
    return dict(tenant_id="tenant", case_id="case", subject={"actor_kind": "CUSTOMER", "actor_id": "guest"},
                target_type="QUOTE", target_id="quote", target_revision=1, target_hash="quoted",
                purpose="BOOK", confirmation_nonce_id="nonce", evidence_ref="protected",
                issued_at="2026-01-01T00:00:00Z", expires_at="2026-01-02T00:00:00Z")


@pytest.mark.parametrize("method", ["TEXT_CONFIRMATION", "VOICE_CONFIRMATION"])
def test_explicit_consent_only(consent, method):
    proof = dict(consent, method=method, response="EXPLICIT_ACCEPT", readback_hash="quoted", utterance_ref="audio")
    now = "2026-01-01T10:00:00Z"
    validate_evidence(proof, consent, now)
    for change in [dict(response="SILENCE"), dict(method="OAUTH"), dict(method="MODEL"),
                   dict(target_revision=2), dict(target_hash="different"), dict(tenant_id="other")]:
        with pytest.raises(AuthorizationError):
            validate_evidence(dict(proof, **change), consent, now)
    if method == "VOICE_CONFIRMATION":
        with pytest.raises(AuthorizationError):
            validate_evidence(dict(proof, readback_hash="old"), consent, now)
    with pytest.raises(AuthorizationError):
        validate_evidence(proof, consent, consent["expires_at"])


def test_confirmation_only_cannot_approve_or_dispatch(consent):
    class GuestEvidence(Authority):
        def confirmation(self, tenant, evidence_ref):
            if (tenant, evidence_ref) == (consent["tenant_id"], consent["evidence_ref"]):
                return consent

    authority = GuestEvidence()
    assert authority.confirmation("tenant", "protected") == consent
    assert authority.confirmation("another", "protected") is None
    assert authority.confirmation("tenant", "another") is None
    assert authority.current("tenant", "work", "key") is None
    for action in ("approve_decision", "retain_approval", "execute"):
        assert not authority.permits("tenant", consent["subject"], action, "protected", "quote")


def test_policy_caps_total_and_currency():
    principal = dict(actor_kind="AI_AGENT")
    item = dict(operation="refund.create", purpose="REFUND", channel="bank", account="original",
                amount=dict(currency="TWD", currency_scale_ref="v1", amount_minor_units="100"))
    policy = dict(principal_kind="AI_AGENT", operation=item["operation"], purpose=item["purpose"],
                  data_purpose="return", target_type="ORDER", service_or_policy_version="v1", manifest_items=[item])
    current = deepcopy(policy)
    assert covers(policy, current, principal)
    current["manifest_items"] *= 2
    assert not covers(policy, current, principal)
    current["manifest_items"][0]["amount"]["amount_minor_units"] = "50"
    assert covers(policy, current, principal)
    current["manifest_items"][0]["amount"]["currency"] = "USD"
    assert not covers(policy, current, principal)
