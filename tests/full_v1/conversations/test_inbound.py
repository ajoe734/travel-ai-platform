"""Unit regression tests for the durable inbound boundary.

The database suite exercises the repository and production migration.  These
tests intentionally call ``receive_inbound_message`` itself so validation and
the rollback-safe resolver boundary cannot be left unexecuted locally.
"""
from __future__ import annotations

from unittest.mock import Mock
from uuid import UUID

import pytest

from db.repository import outbox_inbox_repository
from db.repository.rows import normalize
from services.conversations.identity_resolution import CaseView, IdentityResolver, Message, Subject, VerifiedLink
from services.conversations.inbound import _canonical_hash, receipt_payload_hash, receive_inbound_message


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


def _receive(monkeypatch, *, result, mark=None, message=MESSAGE, payload=None, environment="MOCK",
             producer="web", resolver=None, before_processed=None):
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", lambda *args, **kwargs: result)
    if mark is not None:
        monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", mark)
    payload = _payload(message) if payload is None else payload
    return receive_inbound_message(
        object(), resolver=_resolver() if resolver is None else resolver, message=message, inbox_event_id="inbox-1",
        connector_account_id=None, environment=environment, producer=producer,
        raw_hash=_canonical_hash(payload), raw_payload=payload,
        processed_at="2026-12-20T00:00:00+00:00", before_processed=before_processed,
    )


# 兩個正式入口共用。只在 repository 回傳邊界注入異常列，正常 UUID 由 driver 邊界轉字串。
STORED_ID = str(UUID(int=850))
_RECEIVED = normalize({"id": UUID(int=850), "processing_status": "RECEIVED"})
_NO_ID = "inbox receipt has no event id"
_INELIGIBLE = "inbox {} is not eligible for recovery"
inbox_replay_cases = pytest.mark.parametrize(("outcome", "row", "expected", "error"), [
    pytest.param("duplicate", None, None, _NO_ID, id="missing-row"),
    pytest.param("duplicate", {"processing_status": "RECEIVED"}, None, _NO_ID, id="missing-id"),
    pytest.param("duplicate", dict(_RECEIVED, id=None), None, _NO_ID, id="null-id"),
    pytest.param("duplicate", dict(_RECEIVED, id="  \t"), None, _NO_ID, id="blank-id"),
    pytest.param("duplicate", dict(_RECEIVED, id=UUID(int=850)), None, _NO_ID, id="raw-uuid"),
    pytest.param("created", dict(_RECEIVED, id=""), None, _NO_ID, id="created-empty-id"),
    pytest.param("conflict", None, None, _NO_ID, id="conflict-missing-row"),
    pytest.param("duplicate", {"id": None, "processing_status": "PROCESSED"}, None, _NO_ID, id="processed-null-id"),
    pytest.param("duplicate", {"id": " ", "processing_status": "QUARANTINED"}, None, _NO_ID, id="quarantined-blank-id"),
    pytest.param("duplicate", {"id": STORED_ID}, None, _INELIGIBLE, id="missing-status"),
    pytest.param("duplicate", dict(_RECEIVED, processing_status="DEAD_LETTER"), None, _INELIGIBLE, id="dead-letter"),
    pytest.param("duplicate", dict(_RECEIVED, processing_status="OTHER"), None, _INELIGIBLE, id="unknown-status"),
    pytest.param("created", dict(_RECEIVED, processing_status="OTHER"), None, _INELIGIBLE, id="invalid-created"),
    pytest.param("other", _RECEIVED, None, "unknown inbox outcome", id="unknown-outcome"),
    pytest.param("conflict", _RECEIVED, "CONFLICT", None, id="changed-capture"),
    pytest.param("duplicate", dict(_RECEIVED, processing_status="QUARANTINED"), "CONFLICT", None, id="quarantined"),
    pytest.param("duplicate", dict(_RECEIVED, processing_status="PROCESSED"), "DUPLICATE", None, id="processed"),
    pytest.param("duplicate", _RECEIVED, "APPLY", None, id="interrupted"),
    pytest.param("created", _RECEIVED, "APPLY", None, id="first"),
])


@inbox_replay_cases
def test_message_inbox_replay(monkeypatch, outcome, row, expected, error):
    resolver = Mock(wraps=_resolver())
    project, mark = Mock(), Mock()

    def submit(kind, stored):
        return _receive(
            monkeypatch, result=outbox_inbox_repository.InboxOutcome(kind, stored),
            resolver=resolver, before_processed=project, mark=mark,
        )

    if error:
        with pytest.raises(RuntimeError, match=error.format("event")):
            submit(outcome, row)
    else:
        result = submit(outcome, row)
        assert result.inbox_event_id == STORED_ID
        if expected == "APPLY":
            assert result.outcome == "CREATED" and result.continuation == VIEW
            replay = submit("duplicate", dict(row, processing_status="PROCESSED"))
            assert replay.outcome == "DUPLICATE" and replay.inbox_event_id == STORED_ID
            assert replay.continuation is None
            resolver.resolve.assert_called_once_with(MESSAGE)
            project.assert_called_once_with(result)
            mark.assert_called_once()
            assert mark.call_args.kwargs == dict(
                tenant_id=SUBJECT.tenant_id, event_id=STORED_ID, processed_at="2026-12-20T00:00:00+00:00",
            )
            return
        assert result.outcome == expected and result.continuation is None
    resolver.resolve.assert_not_called()
    project.assert_not_called()
    mark.assert_not_called()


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


@pytest.mark.parametrize("digest", [_canonical_hash, receipt_payload_hash])
def test_receipt_bytes_are_compatible_with_pre_unification_hashes(digest):
    # 4c1123bc 的兩份原始計算均產生下列固定值。排序僅適用於物件鍵。
    text = "中文\n換行\t\x01"
    original = "2904d345eb497b3920ebc43caa1afba7ea9db19fad32d861c112a75b8223a7bb"
    assert digest({"text": text, "nested": {"b": [1, 2], "a": True}}) == original
    assert digest({"nested": {"a": True, "b": [1, 2]}, "text": text}) == original
    assert digest({"nested": {"a": True, "b": [2, 1]}, "text": text}) == (
        "8b6d17e9bc6145bd013c1d89c453bf01896faefe09d663f21620e03a95c7cf65"
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), {"unsupported"}, object()])
def test_invalid_capture_rejected_before_inbox_write(bad):
    with pytest.raises(ValueError, match="raw_payload must be canonical JSON data"):
        receive_inbound_message(
            object(), resolver=_resolver(), message=MESSAGE, inbox_event_id="inbox-1",
            connector_account_id=None, environment="MOCK", producer="web", raw_hash="0" * 64,
            raw_payload=_payload(source={"nested": [bad]}), processed_at="2026-12-20T00:00:00Z",
        )


@pytest.mark.parametrize(("channel", "historical_hash"), [
    ("TEXT", "4ac53e95f8f452e0bca80ce8a760ac0f4ea15e5bafe08876ea328e309e4fa623"),
    ("VOICE", "59f7cfe9df148888d06e761316a32fcca7c8a8ad8e6d06fc70df92a04f9072e3"),
])
def test_verified_ingress_replays_fixed_capture_and_quarantines_changed_array(channel, historical_hash):
    from services.conversations.ingress import receive_verified_inbound
    from tests.full_v1.delivery.test_verified_ingress import ObservableConnection, SharedAdapter, resolver, uid

    conn = ObservableConnection()

    def receive(index, body):
        adapter = SharedAdapter(channel=channel, source_body=body)
        result = receive_verified_inbound(conn, adapter=adapter, raw_event={"untrusted": True},
                                          resolver=resolver(), inbox_event_id=uid(index))
        assert adapter.calls[-1] == ("persist" if result.outcome == "CONFLICT" else f"ack:{result.outcome}")
        return result

    text = "中文\n換行\t\x01"
    assert receive(61, {"text": text, "nested": {"b": [1, 2], "a": True}}).outcome == "CREATED"
    assert next(iter(conn.inbox.values()))[6] == historical_hash
    duplicate = receive(62, {"nested": {"a": True, "b": [1, 2]}, "text": text})
    assert duplicate.outcome == "DUPLICATE" and duplicate.inbox_event_id == uid(61)
    assert receive(63, {"nested": {"a": True, "b": [2, 1]}, "text": text}).outcome == "CONFLICT"
    assert len(conn.inbox) == 1 and conn.calls.count("QUARANTINE") == 1
