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
    now, plan = reply_plan(lambda *_: replace(GRANT, channel=channel), **SCOPE, clock=lambda: NOW)
    assert now == NOW
    assert plan == {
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
    assert reply_plan(lambda *_: grant, **SCOPE, clock=lambda: NOW) == (NOW, {"mode": "IN_SESSION_ONLY"})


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


@pytest.mark.parametrize("reason", ["DISCONNECTED", "RESUMED", "TRANSFER_FAILED"])
@pytest.mark.parametrize("valid", [True, False])
def test_lookup_precedes_single_service_clock_read_for_reply_and_event(monkeypatch, reason, valid):
    from unittest.mock import MagicMock

    from db.repository import work_repository
    from services.voice.service import VoiceService

    case = dict(demand_revision=2, owner_revision=1, current_owner={"actor_id": "agent"},
                next_step={"summary": "核對原案"}, case_type="INQUIRY")
    event = Mock()
    monkeypatch.setattr(case_repository, "get_case", Mock(return_value=case))
    monkeypatch.setattr(voice_repository, "case_actions", Mock(return_value=[dict(status="UNKNOWN")]))
    monkeypatch.setattr(voice_repository, "apply_session_command", Mock(return_value=SESSION))
    monkeypatch.setattr(voice_repository, "resume_with_challenge", Mock(return_value=SESSION))
    monkeypatch.setattr(voice_repository, "set_transfer_status", Mock(return_value=dict(
        status="FAILED", changed=True, case_id="case", session_id="call", provider_result_ref="result")))
    monkeypatch.setattr(work_repository, "create_work", Mock())
    monkeypatch.setattr(work_repository, "append_work_event", event)
    monkeypatch.setattr(outbox_inbox_repository, "append_outbox_event", event)
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    grant = replace(GRANT, expires_at=expires)
    observed = expires - timedelta(microseconds=1) if valid else expires
    calls = []

    def lookup(tenant, case, session):
        calls.append((tenant, case, session))
        return grant

    def clock():
        calls.append("clock")
        return observed

    service = VoiceService(contact_grant_lookup=lookup, clock=clock)
    conn = MagicMock()
    if reason == "TRANSFER_FAILED":
        service.apply_transfer_result(conn, tenant_id="tenant", transfer_id="transfer", status="FAILED",
                                      provider_result_ref="result")
        summary = event.call_args.kwargs["payload"]
    elif reason == "RESUMED":
        summary = service.resume_session(conn, tenant_id="tenant", session_id="call",
                                         challenge_id="challenge", proof="synthetic")["continuation"]
    else:
        summary = service.disconnect_session(conn, tenant_id="tenant", session_id="call")["continuation"]
        assert summary["actions"][0]["next_step"] == "RECONCILE"
    assert summary["reply_plan"] == (dict(mode="CALLBACK", contact_ref="contact-1", grant_ref="grant-1",
                                          expires_at=expires.isoformat()) if valid else {"mode": "IN_SESSION_ONLY"})
    assert calls == [("tenant", "case", "call"), "clock"]
    if reason == "RESUMED":
        event.assert_not_called()
    else:
        event.assert_called_once()
        assert event.call_args.kwargs["occurred_at"] == observed.isoformat()
