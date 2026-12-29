from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from db.repository import case_repository, outbox_inbox_repository, voice_repository
from services.voice.continuation import continuation
from services.voice.errors import VoiceSessionNotFound
from services.voice.transfer_followup import ContactGrant, reply_plan


NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)
SCOPE = dict(tenant_id="tenant", case_id="case", session_id="call")
SESSION = dict(tenant_id="tenant", case_id="case", id="call")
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


@pytest.mark.parametrize("reason", ["CORRECTED", "DISCONNECTED", "RESUMED"])
def test_missing_case_stops_followup_before_grant_lookup(monkeypatch, reason):
    get_case = Mock(return_value=None)
    actions = Mock(return_value=[])
    lookup = Mock(return_value=None)
    emit = Mock()
    monkeypatch.setattr(case_repository, "get_case", get_case)
    monkeypatch.setattr(voice_repository, "case_actions", actions)
    monkeypatch.setattr(outbox_inbox_repository, "append_outbox_event", emit)

    with pytest.raises(VoiceSessionNotFound):
        continuation(None, SESSION, reason, lookup)

    get_case.assert_called_once_with(None, tenant_id="tenant", case_id="case")
    actions.assert_not_called()
    lookup.assert_not_called()
    emit.assert_not_called()


@pytest.mark.parametrize("reason,channel,has_action,should_emit", [
    ("CORRECTED", None, True, True),
    ("DISCONNECTED", "CALLBACK", True, True),
    ("DISCONNECTED", "MESSAGE", False, False),
    ("RESUMED", "MESSAGE", True, False),
])
def test_continuation_uses_original_case_and_grant(monkeypatch, reason, channel, has_action, should_emit):
    case = dict(demand_revision=4, owner_revision=2, current_owner={"actor_id": "agent"},
                next_step={"summary": "查核原訂位"})
    original = dict(task_id="task", business_key="booking.create:original", status="UNKNOWN", dispatched=True)
    actions = Mock(return_value=[original] if has_action else [])
    emit = Mock()
    monkeypatch.setattr(case_repository, "get_case", Mock(return_value=case))
    monkeypatch.setattr(voice_repository, "case_actions", actions)
    monkeypatch.setattr(outbox_inbox_repository, "append_outbox_event", emit)
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    lookup = Mock(return_value=replace(GRANT, channel=channel, expires_at=expires)) if channel else None

    summary = continuation(None, SESSION, reason, lookup)

    actions.assert_called_once_with(None, tenant_id="tenant", case_id="case")
    assert dict(case_id="case", session_id="call", reason=reason, demand_revision=4, owner_revision=2,
                responsible=case["current_owner"], next_step=case["next_step"]).items() <= summary.items()
    if lookup:
        lookup.assert_called_once_with("tenant", "case", "call")
        assert summary["reply_plan"] == dict(mode=channel, contact_ref="contact-1",
                                             grant_ref="grant-1", expires_at=expires.isoformat())
    else:
        assert summary["reply_plan"] == {"mode": "IN_SESSION_ONLY"}
    if has_action:
        action, = summary["actions"]
        assert original.items() <= action.items()
        assert action["next_step"] == "RECONCILE"
    else:
        assert summary["actions"] == []
    if should_emit:
        emit.assert_called_once()
        assert dict(tenant_id="tenant", event_type="VoiceContinuationRequested", correlation_id="call",
                    resource_revision=4, payload=summary).items() <= emit.call_args.kwargs.items()
    else:
        emit.assert_not_called()
