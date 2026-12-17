from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from services.voice.transfer_followup import ContactGrant, reply_plan


NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)
SCOPE = dict(tenant_id="tenant", case_id="case", session_id="call")
GRANT = ContactGrant(**SCOPE, channel="CALLBACK", contact_ref="contact-1",
                     grant_ref="grant-1", expires_at=NOW + timedelta(minutes=5))


@pytest.mark.parametrize("channel", ["CALLBACK", "MESSAGE"])
def test_plan_only_keeps_granted_channel(channel):
    assert reply_plan(replace(GRANT, channel=channel), **SCOPE, now=NOW) == {
        "mode": channel, "contact_ref": "contact-1", "grant_ref": "grant-1",
        "expires_at": GRANT.expires_at.isoformat(),
    }


@pytest.mark.parametrize("grant", [
    None, replace(GRANT, tenant_id="other"), replace(GRANT, case_id="other"),
    replace(GRANT, session_id="other"), replace(GRANT, channel="MARKETING"),
    replace(GRANT, expires_at=NOW), replace(GRANT, expires_at=NOW.replace(tzinfo=None)),
    replace(GRANT, contact_ref=" "), replace(GRANT, grant_ref=""),
])
def test_no_external_contact_without_scoped_grant(grant):
    assert reply_plan(grant, **SCOPE, now=NOW) == {"mode": "IN_SESSION_ONLY"}
