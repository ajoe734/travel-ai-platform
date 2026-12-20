"""Unit regression tests for the durable inbound boundary.

The database suite exercises the repository and production migration.  These
tests intentionally call ``receive_inbound_message`` itself so validation and
the rollback-safe resolver boundary cannot be left unexecuted locally.
"""
from __future__ import annotations

import pytest

from db.repository import outbox_inbox_repository
from services.conversations.identity_resolution import CaseView, IdentityResolver, Message, Subject, VerifiedLink
from services.conversations.inbound import _canonical_hash, receive_inbound_message


SUBJECT = Subject("tenant", "web-account", "web-user")
MESSAGE = Message(SUBJECT, "evt-1", "thread-1", "Same", "hello", "case-1")
VIEW = CaseView("tenant", "case-1", "traveler-1", ("order-1",), ("work-1",))


def _payload(message=MESSAGE, source=None):
    return {
        "source": {"event": "one"} if source is None else source,
        "receipt": {
            "tenant_id": message.subject.tenant_id,
            "channel": message.subject.channel,
            "subject_id": message.subject.subject_id,
            "source_event_id": message.source_event_id,
            "conversation_id": message.conversation_id,
            "case_id": message.case_id,
        },
        "inbox_event_id": "inbox-1",
        "processed_at": "2026-12-20T00:00:00+00:00",
    }


def _resolver():
    link = VerifiedLink(SUBJECT, "traveler-1", "proof-1")
    return IdentityResolver(lambda subject: link if subject == SUBJECT else None, lambda *scope: VIEW if scope == ("tenant", "case-1", "traveler-1") else None)


def _receive(monkeypatch, *, result, mark=None, message=MESSAGE, payload=None, environment="MOCK", producer="web"):
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", lambda *args, **kwargs: result)
    if mark is not None:
        monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", mark)
    payload = _payload(message) if payload is None else payload
    return receive_inbound_message(
        object(), resolver=_resolver(), message=message, inbox_event_id="inbox-1",
        connector_account_id=None, environment=environment, producer=producer,
        raw_hash=_canonical_hash(payload), raw_payload=payload,
        processed_at="2026-12-20T00:00:00+00:00",
    )


def test_receipt_validates_schema_environment_hash_and_subject_binding(monkeypatch):
    created = outbox_inbox_repository.InboxOutcome("created", {"id": "inbox-1", "processing_status": "RECEIVED"})
    payload = _payload()
    with pytest.raises(ValueError, match="environment"):
        _receive(monkeypatch, result=created, environment="TEST")
    with pytest.raises(ValueError, match="raw_hash"):
        receive_inbound_message(object(), resolver=_resolver(), message=MESSAGE, inbox_event_id="inbox-1", connector_account_id=None, environment="MOCK", producer="web", raw_hash="0" * 64, raw_payload=payload, processed_at="2026-12-20T00:00:00+00:00")
    changed = Message(Subject("tenant", "web-account", "other-user"), "evt-1", "thread-1", "Same", "hello", "case-1")
    with pytest.raises(ValueError, match="binding"):
        _receive(monkeypatch, result=created, message=changed, payload=payload)
    changed_route = Message(SUBJECT, "evt-1", "other-thread", "Same", "hello", "case-1")
    with pytest.raises(ValueError, match="binding"):
        _receive(monkeypatch, result=created, message=changed_route, payload=payload)
    changed_case = Message(SUBJECT, "evt-1", "thread-1", "Same", "hello", "other-case")
    with pytest.raises(ValueError, match="binding"):
        _receive(monkeypatch, result=created, message=changed_case, payload=payload)
    with pytest.raises(ValueError, match="processed_at"):
        receive_inbound_message(object(), resolver=_resolver(), message=MESSAGE, inbox_event_id="inbox-1", connector_account_id=None, environment="MOCK", producer="web", raw_hash=_canonical_hash(payload), raw_payload=payload, processed_at="")


def test_mark_failure_does_not_mutate_resolver_and_received_replay_recovers(monkeypatch):
    created = outbox_inbox_repository.InboxOutcome("created", {"id": "inbox-1", "processing_status": "RECEIVED"})
    resolver = _resolver()
    payload = _payload()
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", lambda *args, **kwargs: created)
    monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("rollback")))
    with pytest.raises(RuntimeError, match="rollback"):
        receive_inbound_message(object(), resolver=resolver, message=MESSAGE, inbox_event_id="inbox-1", connector_account_id=None, environment="MOCK", producer="web", raw_hash=_canonical_hash(payload), raw_payload=payload, processed_at="2026-12-20T00:00:00+00:00")
    assert resolver.history(SUBJECT) == ()

    received = outbox_inbox_repository.InboxOutcome("duplicate", {"id": "inbox-1", "processing_status": "RECEIVED"})
    marked = []
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", lambda *args, **kwargs: received)
    monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", lambda *args, **kwargs: marked.append(kwargs["event_id"]))
    recovered = receive_inbound_message(object(), resolver=resolver, message=MESSAGE, inbox_event_id="inbox-1", connector_account_id=None, environment="MOCK", producer="web", raw_hash=_canonical_hash(payload), raw_payload=payload, processed_at="2026-12-20T00:00:00+00:00")
    assert recovered.outcome == "CREATED" and recovered.continuation == VIEW
    assert marked == ["inbox-1"]


def test_quarantined_replay_is_conflict_not_duplicate(monkeypatch):
    quarantined = outbox_inbox_repository.InboxOutcome("duplicate", {"id": "inbox-1", "processing_status": "QUARANTINED"})
    result = _receive(monkeypatch, result=quarantined)
    assert result.outcome == "CONFLICT" and result.continuation is None
