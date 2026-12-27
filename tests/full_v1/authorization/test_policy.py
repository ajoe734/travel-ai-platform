from copy import deepcopy

import pytest

from services.authorization.errors import AuthorizationError
from services.authorization.policy import (
    Authority,
    covers,
    evaluate_standing_rule_effective,
    standing_rule_effective_expiry,
    standing_rule_status,
    standing_rules_conflict,
    standing_rules_overlap,
    validate_display,
    validate_evidence,
)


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


def test_standing_rule_status_precedence_and_historical_boundary():
    controls = [
        {"sequence": 1, "action": "PAUSE", "effective_at": "2026-12-01T01:00:00Z"},
        {"sequence": 2, "action": "RESUME", "effective_at": "2026-12-01T02:00:00Z"},
        {"sequence": 3, "action": "PAUSE", "effective_at": "2026-12-01T03:00:00Z"},
    ]
    expiry = "2026-12-01T04:00:00Z"
    assert standing_rule_status(expires_at=expiry, revoked=False, control_history=controls, now="2026-12-01T00:30:00Z") == "ACTIVE"
    assert standing_rule_status(expires_at=expiry, revoked=False, control_history=controls, now="2026-12-01T01:00:00Z") == "PAUSED"
    assert standing_rule_status(expires_at=expiry, revoked=False, control_history=controls, now="2026-12-01T02:30:00Z") == "ACTIVE"
    assert standing_rule_status(expires_at=expiry, revoked=False, control_history=controls, now="2026-12-01T03:30:00Z") == "PAUSED"
    # Expiry overrides PAUSED; REVOKED overrides both EXPIRED and PAUSED
    assert standing_rule_status(expires_at=expiry, revoked=False, control_history=controls, now=expiry) == "EXPIRED"
    assert standing_rule_status(expires_at=expiry, revoked=True, control_history=controls, now="2026-12-01T00:30:00Z") == "REVOKED"
    assert standing_rule_status(expires_at=expiry, revoked=True, control_history=controls, now="2026-12-01T05:00:00Z") == "REVOKED"

    # Unsorted controls still resolve by sequence
    assert standing_rule_status(
        expires_at=expiry, revoked=False, control_history=list(reversed(controls)), now="2026-12-01T02:30:00Z"
    ) == "ACTIVE"

    assert evaluate_standing_rule_effective("ACTIVE") == (True, None)
    assert evaluate_standing_rule_effective("PAUSED") == (False, "PAUSED")
    assert evaluate_standing_rule_effective("REVOKED") == (False, "REVOKED")
    assert evaluate_standing_rule_effective("EXPIRED") == (False, "EXPIRED")
    assert evaluate_standing_rule_effective("ACTIVE", approver_permitted=False) == (False, "APPROVER_AUTHORITY_REVOKED")
    assert evaluate_standing_rule_effective(
        "ACTIVE", approved_at="2026-12-01T01:00:00Z", now="2026-12-01T00:59:59Z"
    ) == (False, "NOT_YET_EFFECTIVE")

    assert standing_rule_effective_expiry(
        {"expires_at": "2026-12-01T05:00:00Z"},
        {"expires_at": "2026-12-01T04:00:00Z"},
    ) == "2026-12-01T04:00:00Z"


def test_standing_rules_overlap_and_conflict():
    item = {"channel": "psp", "account": "original", "resource_ref": {"tenant_id": "t", "id": "r1"}, "resource_revision": 1}
    base = {
        "operation": "refund.create",
        "purpose": "REFUND",
        "target_type": "ORDER",
        "principal_kind": "AI_AGENT",
        "service_or_policy_version": "returns-v1",
        "resource_scope": "RESOURCE_REVISION",
        "manifest_items": [item],
    }
    same_resource = deepcopy(base)
    same_resource["service_or_policy_version"] = "returns-v2"
    assert standing_rules_overlap(base, same_resource)
    assert not standing_rules_conflict(base, same_resource)

    diff_resource = deepcopy(base)
    diff_resource["manifest_items"][0]["resource_ref"] = {"tenant_id": "t", "id": "r2"}
    assert not standing_rules_overlap(base, diff_resource)
    assert standing_rules_conflict(base, diff_resource)

    tenant_wide = deepcopy(diff_resource)
    tenant_wide["resource_scope"] = "TENANT_TARGET_TYPE"
    assert standing_rules_overlap(base, tenant_wide)

    diff_account = deepcopy(tenant_wide)
    diff_account["manifest_items"][0]["account"] = "other"
    assert not standing_rules_overlap(base, diff_account)


def test_validate_display_rejects_mismatched_or_missing_fields():
    tenant = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    work_id = {"tenant_id": tenant, "id": "00000000-0000-4000-8000-000000002001"}
    target = {"tenant_id": tenant, "id": "00000000-0000-4000-8000-000000009001"}
    payload = {
        "schema_version": "1.0",
        "canonicalization_version": "travel-canonical-json-v1",
        "tenant_id": tenant,
        "purpose": "REFUND",
        "target_type": "ORDER",
        "target_id": target,
        "target_revision": 1,
        "work_id": work_id,
        "root_business_key": "policy:1",
        "operation": "refund.create",
        "service_or_policy_version": "v1",
        "expires_at": "2027-01-01T00:00:00Z",
        "data_purpose": "original payment",
        "manifest_items": [
            {
                "item_id": "limit-1",
                "operation": "refund.create",
                "purpose": "REFUND",
                "resource_ref": target,
                "resource_revision": 1,
                "expires_at": "2027-01-01T00:00:00Z",
            }
        ],
        "customer_impact": "cap",
        "required_consent_refs": [],
        "approval_option_id": "approve",
        "max_uses": 1,
        "principal_kind": "AI_AGENT",
    }

    def _decision(p):
        opt = p.get("approval_option_id")
        return {
            "tenant_id": tenant,
            "work_id": work_id,
            "decision_type": "AUTHORITY_GRANT",
            "options": [{"option_id": opt, "description": "ok"}] if opt else [],
            "display_payload": p,
            "target_revision": 1,
            "expires_at": p["expires_at"],
            "requested_role": "EMPLOYEE",
        }

    validate_display(_decision(payload))
    for mut in (
        lambda p: p["manifest_items"][0].__setitem__("expires_at", "2028-01-01T00:00:00Z"),
        lambda p: p["manifest_items"][0].__setitem__("operation", "booking.create"),
        lambda p: p.pop("approval_option_id"),
        lambda p: p.pop("root_business_key"),
    ):
        bad = deepcopy(payload)
        mut(bad)
        with pytest.raises(AuthorizationError) as exc:
            validate_display(_decision(bad))
        assert exc.value.code == "AUTHORIZATION_SCOPE_MISMATCH"
