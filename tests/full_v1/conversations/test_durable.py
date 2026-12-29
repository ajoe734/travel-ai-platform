"""Unit regressions for the durable adapter; SQL semantics are covered by DB acceptance."""
from __future__ import annotations

from contextlib import nullcontext
import json

import pytest

from services.conversations import delivery
from services.conversations.durable import (
    IdentityIds, PersistentIdentityResolver, append_verified_identity, apply_handoff,
    queue_customer_reply, read_handoff_state, read_order_terms, resume_after_return, revoke_identity,
)
from services.conversations.handoff import AiOutput, ContextItem, HandoffEvent, HandoffState, ResumePlan
from services.conversations.identity_resolution import Message, Subject


class _Result:
    def __init__(self, one=None, many=()): self.one, self.many = one, many
    def fetchone(self): return self.one
    def fetchall(self): return self.many


class _Conn:
    def __init__(self): self.calls = []
    def execute(self, sql, args=()):
        self.calls.append((sql, args))
        if "SELECT status, proof_id" in sql:
            return _Result(("VERIFIED", "proof"))
        if "identity_link" in sql and "ORDER BY revision" in sql:
            return _Result((1,))
        if "FROM case_record" in sql: return _Result(("t", "c", 1, "BOOKING", "OPEN", 1, 0, {"actor_kind": "AI_AGENT"}, {}, None, None))
        if "case_conversation" in sql and "SELECT" in sql: return _Result((1,))
        if "order_record" in sql or "FROM work" in sql: return _Result(many=())
        return _Result((0,))


def test_persistent_resolver_rejects_conversation_or_proof_mismatch():
    subject = Subject("t", "web", "u")
    ids = IdentityIds("link", "conv", "channel", "subject", "traveler", "proof")
    resolver = PersistentIdentityResolver(_Conn(), lambda value: ids if value == subject else None)
    assert resolver.resolve(Message(subject, "e", "other", "", "", "c")) is None
    assert resolver.resolve(Message(subject, "e", "conv", "", "", "c")) is not None


def test_identity_append_requires_separate_proof(monkeypatch):
    conn = _Conn()
    subject_ids = IdentityIds("link", "conv", "channel", "subject", "traveler")
    try:
        append_verified_identity(conn, tenant_id="t", case_id="c", ids=subject_ids)
    except ValueError as exc:
        assert "proof" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("proof must not be replaced by traveler id")
    written = []
    monkeypatch.setattr("services.conversations.durable.full_v1.append_identity", lambda *args, **kwargs: written.append(args[1]))
    append_verified_identity(conn, tenant_id="t", case_id="c", ids=IdentityIds("link", "conv", "channel", "subject", "traveler", "proof"))
    assert written[0]["proof"]["id"] == "proof"
    assert written[0]["subject"]["id"] == "subject"


def test_revoke_uses_latest_locked_revision(monkeypatch):
    conn = _Conn()
    written = []
    monkeypatch.setattr("services.conversations.durable.full_v1.append_identity", lambda *args, **kwargs: written.append(args[1]))
    revoke_identity(conn, tenant_id="t", case_id="c", ids=IdentityIds("link", "conv", "channel", "subject", "traveler", "proof"), revocation_id="revoke")
    assert written[0]["status"] == "REVOKED"
    assert any("FOR UPDATE" in sql for sql, _ in conn.calls)


def test_durable_handoff_writes_ownership_and_outbox(monkeypatch):
    conn = _Conn()
    case = {"owner_revision": 0, "current_owner": {"actor_kind": "AI_AGENT"}}
    written = []
    monkeypatch.setattr("services.conversations.durable.case_repository.get_case", lambda *args, **kwargs: case)
    monkeypatch.setattr("services.conversations.durable.case_repository.take_over_ownership", lambda *args, **kwargs: 1)
    monkeypatch.setattr("services.conversations.durable.outbox_inbox_repository.append_next_outbox_event", lambda *args, **kwargs: written.append(kwargs))
    state = apply_handoff(conn, event=HandoffEvent("t", "c", "take", "TAKEOVER", 0), work_id="w",
                          owner={"actor_kind": "HUMAN", "actor_id": "staff"}, occurred_at="now")
    assert state == HandoffState("t", "c", "HUMAN", 1, frozenset({"take"}))
    assert written[0]["event_type"] == "Conversation.TAKEOVER"
    assert any("INSERT INTO ownership" in sql for sql, _ in conn.calls)


def test_durable_handoff_rejects_wrong_return_owner_or_blank_actor(monkeypatch):
    conn = _Conn()
    case = {"owner_revision": 1, "current_owner": {"actor_kind": "HUMAN"}}
    monkeypatch.setattr("services.conversations.durable.case_repository.get_case", lambda *args, **kwargs: case)
    event = HandoffEvent("t", "c", "return", "RETURN", 1)
    for owner in ({"actor_kind": "SYSTEM", "actor_id": "bot"},
                  {"actor_kind": "AI_AGENT", "actor_id": "  "}):
        try:
            apply_handoff(conn, event=event, work_id="w", owner=owner, occurred_at="now")
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError("invalid durable handoff owner was accepted")


def test_handoff_state_is_read_from_case_and_durable_event_ids(monkeypatch):
    conn = _Conn()
    calls = []
    monkeypatch.setattr("services.conversations.durable.case_repository.get_case", lambda *args, **kwargs:
                        calls.append(kwargs) or {"owner_revision": 3, "current_owner": {"actor_kind": "HUMAN"}})
    state = read_handoff_state(conn, tenant_id="t", case_id="c", for_update=True)
    assert state == HandoffState("t", "c", "HUMAN", 3, frozenset())
    assert calls == [{"tenant_id": "t", "case_id": "c", "for_update": True}]


def test_durable_reply_is_blocked_by_human(monkeypatch):
    conn = _Conn()
    human = {"owner_revision": 1, "current_owner": {"actor_kind": "HUMAN"}}
    monkeypatch.setattr("services.conversations.durable.case_repository.get_case", lambda *args, **kwargs: human)
    monkeypatch.setattr("services.conversations.durable.prepare_reply", lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not render while human owns reply")))
    output = AiOutput("t", "c", "REPLY", "turn", 1)
    assert queue_customer_reply(conn, subject=Subject("t", "web", "u"), output=output,
                                resolver=object(), event_id="reply",
                                occurred_at="now", reply_kwargs={}) is None


def test_durable_reply_requires_current_grant_before_it_can_queue_public_text(monkeypatch):
    conn = _Conn()
    ai = {"owner_revision": 1, "current_owner": {"actor_kind": "AI_AGENT"}}
    monkeypatch.setattr("services.conversations.durable.case_repository.get_case", lambda *args, **kwargs: ai)
    monkeypatch.setattr("services.conversations.durable.outbox_inbox_repository.append_next_outbox_event", lambda *args, **kwargs: None)
    captured = []

    def rendered(**kwargs):
        captured.append(kwargs)
        return "public reply"

    monkeypatch.setattr("services.conversations.durable.prepare_reply", rendered)
    monkeypatch.setattr("services.conversations.durable.read_order_terms", lambda *args: "server terms")
    output = AiOutput("t", "c", "REPLY", "turn", 1)
    for purpose in ("ORDER_TERMS", "COMPLAINT"):
        with pytest.raises(PermissionError, match="reply binding"):
            queue_customer_reply(
                conn, subject=Subject("t", "web", "u"), output=output, resolver=object(), event_id=f"reply-{purpose}",
                occurred_at="now", reply_kwargs={"purpose": purpose, "read_terms": lambda *_: "untrusted"},
            )
    assert [entry["read_terms"]("t", "c", "traveler", "order") for entry in captured] == ["server terms", "server terms"]


def test_order_terms_are_loaded_from_matching_accepted_snapshot():
    class TermsConn:
        def execute(self, sql, args=()):
            assert "JOIN quote_snapshot" in sql
            assert args == ("t", "c", "o")
            return _Result(("c", "o", "2480", "TWD", "scale", {
                "service_date": "2026-12-22", "timezone": "Asia/Taipei",
                "meeting_point": "LOBBY", "restrictions": ["NO_MEALS"],
            }, "2480", "TWD", "scale"))

    terms = read_order_terms(TermsConn(), "t", "c", "traveler", "o")
    assert terms is not None and terms.total["amount_minor_units"] == "2480"
    assert terms.traveler_id == "traveler"


def test_order_terms_fail_closed_when_order_and_quote_money_differ():
    class TermsConn:
        def execute(self, sql, args=()):
            return _Result(("c", "o", "2480", "TWD", "scale", {
                "service_date": "2026-12-22", "timezone": "Asia/Taipei",
                "meeting_point": "LOBBY", "restrictions": ["NO_MEALS"],
            }, "2481", "TWD", "scale"))

    assert read_order_terms(TermsConn(), "t", "c", "traveler", "o") is None


def test_resume_after_return_requires_durable_unknown_reconciliation(monkeypatch):
    conn = _Conn()
    case = {"owner_revision": 2, "current_owner": {"actor_kind": "AI_AGENT"}}
    subject = Subject("t", "web", "u")
    monkeypatch.setattr("services.conversations.durable.case_repository.get_case", lambda *args, **kwargs: case)
    monkeypatch.setattr("services.conversations.durable.resume_plan", lambda state, items, unknown, view:
                        ResumePlan(items, tuple(sorted(unknown))))
    # This isolates the repository query boundary: the resolver is not asked to
    # infer unknown operations from a message or model state.  The actual SQL
    # must follow execution_task.work_id to work.case_id and yield business keys.
    def execute(sql, args=()):
        conn.calls.append((sql, args))
        return _Result(many=(("booking:unknown",),))
    conn.execute = execute
    result = resume_after_return(conn, subject=subject, case_id="c", resolver=object(),
                                 items=(ContextItem("note", "NOTE", True),))
    assert result == ResumePlan((ContextItem("note", "NOTE", True),), ("booking:unknown",))
    sql, args = conn.calls[-1]
    assert "JOIN work w" in sql and "t.business_key" in sql and "w.case_id=%s" in sql
    assert args == ("t", "c")


@pytest.mark.parametrize("mismatch", [None, "subject", "conversation"])
def test_reply_intent_binds_resolved_subject_and_conversation(monkeypatch, mismatch):
    from services.conversations import durable, ownership
    from tests.full_v1.authorization.test_identity_link import Authority, END, NOW, TENANT, binding, identity_link, ref

    grant = binding()
    authority = Authority(identity_link())
    lease = dict(schema_version="1.1", tenant_id=TENANT, thread=grant["thread"], owner=grant["owner"],
                 owner_epoch=grant["owner_epoch"], state="AI_ACTIVE", expires_at=END,
                 handoff_attempt=None, accepted_evidence=None, connected_evidence=None)
    conn, events = _Conn(), []
    ids = IdentityIds(*(ref(i)["id"] for i in (2, 3, 5, 4, 20, 6)))
    subject = Subject(TENANT, "web", ref(99)["id"] if mismatch == "subject" else ids.subject_id)
    if mismatch == "conversation":
        grant["conversation"] = ref(99)
    # Substitute storage reads/writes only. Rendering, identity authorization,
    # commit_ai_reply and the lease/Case decisions run in production code.
    monkeypatch.setattr(durable, "PostgresIdentityLinkReader", lambda *_: authority.read)
    monkeypatch.setattr(ownership, "locked_lease", lambda *_: lease)
    monkeypatch.setattr(ownership, "database_now", lambda _: NOW)
    monkeypatch.setattr(durable.outbox_inbox_repository, "append_next_outbox_event",
                        lambda _, **event: events.append(event))

    def queue():
        return queue_customer_reply(
            conn, subject=subject, output=AiOutput(TENANT, grant["case"]["id"], "REPLY", ref(22)["id"], 0),
            resolver=PersistentIdentityResolver(conn, lambda _: ids), event_id=ref(23)["id"], occurred_at=NOW,
            reply_kwargs=dict(locale="zh-TW", purpose="COMPLAINT", scale_for=lambda *_: 0), reply_binding=grant,
        )

    if mismatch:
        with pytest.raises(PermissionError, match="subject or conversation"):
            queue()
        assert events == []
    else:
        text = queue()
        assert text and authority.reads == 1 and len(events) == 1
        assert events[0]["event_type"] == "Conversation.CustomerReplyRequested"
        assert events[0]["payload"]["identity_grant_id"] == grant["identity_grant"]["id"]
        assert events[0]["payload"]["text"] == text


def _reply_history(monkeypatch, stage, *, orphan=False):
    """只替換 outbox 讀寫、交易與供應商，從正式入口重播單一 attempt。"""
    from tests.full_v1.authorization.test_identity_link import NOW, TENANT, binding, ref

    request = {"reply_event_id": ref(20)["id"], "attempt_id": ref(21)["id"],
               "correlation_id": ref(22)["id"], "retry_key": "reply-1"}
    payload = {"text": "合成客服回覆"}
    started = dict(request, payload_hash=delivery._payload_hash(payload), occurred_at=NOW, received_at=NOW)
    receipt = delivery.DeliveryReceipt("DELIVERED", "mock-1", "v1", NOW, NOW)
    recorded = dict(started, status="UNKNOWN")
    if stage == "Recorded":
        recorded.update(vars(receipt))
    reconciled = dict(attempt_id=request["attempt_id"], **vars(receipt))
    prior = {"Started": started, "Recorded": recorded, "Reconciled": reconciled}[stage]
    resolved = reconciled if stage == "Reconciled" else None
    calls = []

    def execute(sql, args):
        if "pg_advisory_xact_lock" in sql:
            return _Result()
        assert args[0] == TENANT
        if "Conversation.DeliveryAttemptReconciled" in sql:
            if resolved is None:
                return _Result()
            return _Result((json.dumps(resolved), request["attempt_id"], request["correlation_id"]))
        if "Conversation.DeliveryAttemptStarted" in sql:
            assert args == (TENANT, request["attempt_id"])
            return _Result((started,)) if stage == "Started" else _Result()
        assert "WHERE tenant_id=%s AND id=%s" in sql and args == (TENANT, request["attempt_id"])
        if stage == "Started" or orphan:
            return _Result()
        return _Result(("CustomerReplyDelivery", request["reply_event_id"],
                        "Conversation.DeliveryAttemptRecorded", recorded))

    def append(_conn, **event):
        nonlocal resolved
        assert resolved is None and event["event_type"] == "Conversation.DeliveryAttemptReconciled"
        assert (event["tenant_id"], event["aggregate_id"]) == (TENANT, request["reply_event_id"])
        assert event["causation_id"] == request["attempt_id"] == event["payload"]["attempt_id"]
        assert event["correlation_id"] == request["correlation_id"]
        resolved = event["payload"]

    conn = _Conn()
    conn.execute = execute
    monkeypatch.setattr(delivery, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(delivery.outbox_inbox_repository, "append_next_outbox_event", append)

    def replay(*, lookup_result=None, **changes):
        def lookup():
            calls.append("lookup")
            return lookup_result

        return delivery.submit_customer_reply(
            conn, binding=binding(), **(request | changes), payload=payload, occurred_at=NOW,
            submit=lambda: calls.append("submit"), reconcile_unknown=lookup,
        )

    return replay, prior, receipt, calls


@pytest.mark.parametrize("stage", ["Recorded", "Reconciled"])
@pytest.mark.parametrize(("change", "error"), [
    ({"status": "READ"}, "unsupported delivery receipt status"),
    ({"received_at": "2026-12-20T11:00:00"}, "receipt received_at must include timezone"),
    ({"provider_message_id": 7}, "provider_message_id must be a string"),
    ({"provider_version": False}, "provider_version must be a string"),
    ({"occurred_at": "bad-date"}, "receipt occurred_at must be an RFC3339 timestamp"),
    ({"status": []}, "unsupported delivery receipt status"),
])
def test_reply_replay_checks_recorded_evidence_without_dispatch(monkeypatch, stage, change, error):
    replay, prior, receipt, calls = _reply_history(monkeypatch, stage)
    assert replay() == receipt
    assert calls == []
    prior.update(change)
    with pytest.raises(ValueError, match=error):
        replay()
    assert calls == []


@pytest.mark.parametrize("stage", ["Started", "Recorded", "Reconciled"])
@pytest.mark.parametrize("field", ["occurred_at", "received_at"])
def test_reply_replay_rejects_missing_or_naive_times_before_lookup(monkeypatch, stage, field):
    replay, prior, _, calls = _reply_history(monkeypatch, stage)
    prior.pop(field)
    with pytest.raises(ValueError, match="receipt"):
        replay()
    assert calls == []
    prior[field] = "2026-12-20T11:00:00"
    with pytest.raises(ValueError, match="timezone"):
        replay()
    assert calls == []


@pytest.mark.parametrize("stage", ["Started", "Recorded"])
def test_unknown_reply_replay_only_looks_up_the_original_attempt(monkeypatch, stage):
    replay, prior, receipt, calls = _reply_history(monkeypatch, stage)
    if stage == "Recorded":
        prior["status"] = "UNKNOWN"
        del prior["provider_version"], prior["provider_message_id"]
    with pytest.raises(ValueError, match="replay conflict"):
        replay(retry_key="different-key")
    assert calls == []
    assert replay() == delivery.DeliveryReceipt("UNKNOWN", None, None, receipt.occurred_at, receipt.received_at)
    assert calls == ["lookup"]
    with pytest.raises(ValueError, match="unsupported delivery receipt status"):
        replay(lookup_result=delivery.DeliveryReceipt("UNKNOWN", None, None, receipt.occurred_at, receipt.received_at))
    assert calls == ["lookup", "lookup"]
    assert replay(lookup_result=receipt) == receipt
    assert calls == ["lookup"] * 3
    assert replay() == receipt
    assert calls == ["lookup"] * 3


@pytest.mark.parametrize("stage", ["Recorded", "Reconciled"])
@pytest.mark.parametrize("status", ["QUEUED", "ACCEPTED", "DELIVERED", "FAILED"])
def test_reply_replay_accepts_legacy_receipts_without_optional_provider_fields(monkeypatch, stage, status):
    replay, prior, receipt, calls = _reply_history(monkeypatch, stage)
    prior["status"] = status
    del prior["provider_message_id"], prior["provider_version"]
    assert replay() == delivery.DeliveryReceipt(status, None, None, receipt.occurred_at, receipt.received_at)
    assert calls == []
    del prior["status"]
    with pytest.raises(ValueError, match="receipt"):
        replay()
    assert calls == []


@pytest.mark.parametrize(("stage", "change"), [
    ("Started", {"status": "DELIVERED"}),
    ("Started", {"provider_message_id": 7}),
    ("Reconciled", {"status": "UNKNOWN"}),
    ("Reconciled", {"attempt_id": "different-attempt"}),
])
def test_reply_replay_rejects_evidence_from_wrong_stage_or_attempt(monkeypatch, stage, change):
    replay, prior, _, calls = _reply_history(monkeypatch, stage)
    prior.update(change)
    with pytest.raises(ValueError, match="receipt|conflict"):
        replay()
    assert calls == []


def test_reconciliation_without_original_attempt_cannot_authorize_a_new_dispatch(monkeypatch):
    replay, _, _, calls = _reply_history(monkeypatch, "Reconciled", orphan=True)
    with pytest.raises(ValueError, match="no matching attempt"):
        replay()
    assert calls == []
