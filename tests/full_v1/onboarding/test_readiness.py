from dataclasses import replace
from datetime import datetime

import pytest

from connectors.mocks.account import MockAccount
from connectors.mocks.channels import MessagingMock
from connectors.mocks.pms_nightly import PmsNightlyMock
from connectors.types import AuthorizationState, MerchantConsentState, OperationalAvailability, SupportLevel
from services.onboarding.progress import Progress, ReadState, Scope, Source
from services.onboarding.readiness import inspect_operation, evaluate

AT = "2026-01-01T00:00:00Z"
NOW = datetime.fromisoformat(AT)
ACCOUNT = MockAccount("north", "pms", AT)
SHOP = Scope("north", "north")
FIELDS = ("booking", "room_availability", "phone")
SOURCE = Source(SHOP, "pms", "v1", AT, "OTA", ReadState.READ, operations=FIELDS)
PLAN = Progress(SHOP, ("lodging",), FIELDS, "OTA").add_source(SOURCE)


def test_read_only_and_designated_fallback():
    pms = PmsNightlyMock({}, account=ACCOUNT)
    pms.configure("booking.create", support=SupportLevel.UNSUPPORTED)
    conflict = PLAN.add_source(replace(SOURCE, ref="sync"))
    assert inspect_operation(conflict, "booking", "booking.create", pms, NOW)["gaps"] == ["CONFLICT"]
    chosen = conflict.select_source("booking", "pms")
    write = inspect_operation(chosen, "booking", "booking.create", pms, NOW)
    assert write["next_step"] == "USE_DESIGNATED_SOURCE" and write["account"] == "pms"
    assert not inspect_operation(chosen, "booking", "booking.lookup", pms, NOW)["gaps"]
    with pytest.raises(ValueError):
        inspect_operation(PLAN, "booking", "availability.read", pms, NOW)


def test_activation_requires_current_proof_and_policy():
    pms = PmsNightlyMock({}, account=ACCOUNT)

    def check(connector):
        return inspect_operation(PLAN, "room_availability", "availability.read", connector, NOW)

    item = check(pms)
    policy = {"version": 1}
    binding = dict(item=item, policy=policy)
    assert evaluate(item, policy, None)["state"] == "READY"
    assert evaluate(item, policy, binding)["state"] == "ACTIVE_SIMULATION"
    assert evaluate(item, policy, "PAUSED")["state"] == "PAUSED"
    assert evaluate(item, None, binding)["state"] == "BLOCKED"
    assert evaluate(item, {"version": 2}, binding)["state"] == "READY"
    assert evaluate(check(PmsNightlyMock({})), policy, binding)["state"] == "BLOCKED"
    for account in (replace(ACCOUNT, tenant_id="other"), replace(ACCOUNT, account_id="other")):
        with pytest.raises(PermissionError):
            check(PmsNightlyMock({}, account=account))
    for change in (dict(authorization=AuthorizationState.REVOKED),
                   dict(consent=MerchantConsentState.WITHDRAWN),
                   dict(health=OperationalAvailability.DEGRADED)):
        connector = PmsNightlyMock({}, account=ACCOUNT)
        connector.configure("availability.read", **change)
        assert evaluate(check(connector), policy, binding)["state"] == "BLOCKED"


def test_media_have_separate_evidence():
    connector = MessagingMock(ACCOUNT, {})
    rows = [inspect_operation(PLAN, "phone", key, connector, NOW) for key in
            ("telephone.transfer", "web_voice.transfer", "audio_message.read", "audio_message.transfer")]
    assert all(not row["gaps"] for row in rows[:3])
    assert len({row["verification"]["sandbox_evidence"] for row in rows[:3]}) == 3
    assert "UNSUPPORTED" in rows[3]["gaps"]


def test_repeat_rehearsal_after_restoring_same_input():
    plan = PLAN
    for _ in range(4):
        plan = plan.advance()
    restored = Progress.restore(plan.rehearse("scenario").snapshot(), SHOP)
    assert restored.rehearse("scenario").rehearsals == ("scenario", "scenario")
