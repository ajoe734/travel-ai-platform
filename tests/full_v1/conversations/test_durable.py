"""Unit regressions for the durable adapter; SQL semantics are covered by DB acceptance."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import json

import pytest

from services.conversations import delivery
from services.conversations.durable import (
    IdentityIds, PersistentIdentityResolver, append_verified_identity, apply_handoff,
    queue_customer_reply, read_handoff_state, read_order_terms, resume_after_return, revoke_identity,
)
from services.conversations.handoff import AiOutput, ContextItem, HandoffEvent, HandoffState, ResumePlan
from services.conversations.identity_resolution import Message, Subject


# 4c1123bc 修前投遞與收件對 {"text": "合成客服回覆"} 的共同摘要。
REPLY_HASH = "8c6a9d85d7354303aa99c4edb8b5e311cf40f9403d3dcf7882a212041c7d21a9"


class _Result:
    def __init__(self, one=None, many=()): self.one, self.many = one, many
    def fetchone(self): return self.one
    def fetchall(self): return self.many


class _Conn:
    closed = False
    transaction = staticmethod(nullcontext)

    def __init__(self): self.calls = []
    def execute(self, sql, args=()):
        self.calls.append((sql, args))
        if "SELECT status, proof_id" in sql:
            return _Result(("VERIFIED", "proof"))
        if "identity_link" in sql and "ORDER BY revision" in sql:
            return _Result((1,))
        if "FROM case_record" in sql:
            return _Result(("t", "c", 1, "BOOKING", "OPEN", 1, 0, {"actor_kind": "AI_AGENT"}, {}, None, None))
        if "case_conversation" in sql and "SELECT" in sql:
            return _Result((1,))
        if "order_record" in sql or "FROM work" in sql:
            return _Result(many=())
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
    started = dict(request, payload_hash=REPLY_HASH, occurred_at=NOW, received_at=NOW)
    receipt = delivery.DeliveryReceipt("DELIVERED", "mock-1", "v1", NOW, NOW)
    recorded = dict(started, status="UNKNOWN")
    if stage == "Recorded":
        recorded.update(vars(receipt))
    reconciled = dict(attempt_id=request["attempt_id"], **vars(receipt))
    prior = {"Started": started, "Recorded": recorded, "Reconciled": reconciled}[stage]
    resolved = reconciled if stage == "Reconciled" else None
    calls = []

    def execute(sql, args):
        if "pg_try_advisory_lock" in sql or "pg_advisory_unlock" in sql:
            return _Result((True,))
        if "pg_advisory_xact_lock" in sql:
            return _Result()
        assert args[0] == TENANT
        if "Conversation.DeliveryAttemptReconciled" in sql:
            if resolved is None:
                return _Result()
            row = (json.dumps(resolved), request["attempt_id"], request["correlation_id"])
            return _Result(row, many=[row])
        if "Conversation.DeliveryAttemptStarted" in sql:
            assert args == (TENANT, request["attempt_id"])
            return _Result((started,), many=[(started, request["reply_event_id"], request["correlation_id"])]) if stage == "Started" else _Result()
        assert "WHERE tenant_id=%s AND id=%s" in sql and args == (TENANT, request["attempt_id"])
        if stage == "Started" or orphan:
            return _Result()
        return _Result(("CustomerReplyDelivery", request["reply_event_id"],
                        "Conversation.DeliveryAttemptRecorded", recorded,
                        request["reply_event_id"], request["correlation_id"]))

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


@pytest.mark.parametrize(("scope", "changes", "error"), [
    ({"tenant_id": "bad-id"}, {}, "tenant_id must be a UUID"),
    ({"owner": {"id": "bad-id"}}, {}, "owner id must be a UUID"),
    ({"thread": {"id": "bad-id"}}, {}, "thread id must be a UUID"),
    ({"session": {"id": "bad-id"}}, {}, "session id must be a UUID"),
    ({"session": {"id": " "}}, {}, "session id must be a UUID"),
    ({}, {"reply_event_id": "bad-id"}, "reply_event_id must be a UUID"),
    ({}, {"attempt_id": "bad-id"}, "attempt_id must be a UUID"),
    ({}, {"correlation_id": "bad-id"}, "correlation_id must be a UUID"),
    ({}, {"reply_event_id": " "}, "delivery identifiers must be non-blank"),
    ({}, {"retry_key": ""}, "delivery identifiers must be non-blank"),
    ({}, {"occurred_at": None}, "occurred_at must be an RFC3339 timestamp"),
    ({}, {"occurred_at": " "}, "occurred_at must be an RFC3339 timestamp"),
    ({}, {"occurred_at": "bad-date"}, "occurred_at must be an RFC3339 timestamp"),
    ({}, {"occurred_at": "2026-12-21T09:00:00"}, "occurred_at must include timezone"),
])
def test_invalid_reply_rejected_before_transaction_or_provider_io(scope, changes, error):
    from tests.full_v1.authorization.test_identity_link import NOW, binding, ref

    conn = _Conn()
    request = dict(binding=binding() | scope, reply_event_id=ref(20)["id"], attempt_id=ref(21)["id"],
                   correlation_id=ref(22)["id"], retry_key="reply-1", occurred_at=NOW,
                   payload={"text": "合成客服回覆"}, submit=lambda: pytest.fail("dispatched"),
                   reconcile_unknown=lambda: pytest.fail("looked up"))
    with pytest.raises(ValueError) as raised:
        delivery.submit_customer_reply(conn, **(request | changes))
    assert str(raised.value) == error
    assert not conn.calls


@pytest.fixture
def delivery_history(monkeypatch):
    """以 SQLite 記憶體執行正式 outbox 讀寫語句，僅驗證回放決策，不驗 PG 鎖、RLS 或交易。"""
    import sqlite3
    from pathlib import Path
    from types import SimpleNamespace
    from uuid import UUID

    from tests.full_v1.authorization.test_identity_link import NOW, TENANT, binding, ref

    migration = Path(__file__).resolve().parents[3] / "db/migrations/0005_idempotency_outbox_inbox.up.sql"
    ddl = migration.read_text().split("CREATE TABLE outbox_event", 1)[1].split(";", 1)[0]
    database = sqlite3.connect(":memory:")
    database.execute("CREATE TABLE outbox_event" + ddl.replace("now()", "CURRENT_TIMESTAMP"))
    channel_rows = []

    def parameter(value):
        # 模擬 PG 的 uuid 欄位以標準字串傳回。payload 內的原始 UUID 拼法保持不變。
        if isinstance(value, UUID) or (isinstance(value, str) and len(value) == 36 and value.count("-") == 4):
            return str(UUID(str(value)))
        return value

    occupied = set()
    locks = []

    def execute(sql, args=()):
        if "pg_try_advisory_lock" in sql:
            if args[0] in occupied:
                return _Result((False,))
            occupied.add(args[0])
            return _Result((True,))
        if "pg_advisory_unlock" in sql:
            occupied.remove(args[0])
            return _Result((True,))
        if "pg_advisory_xact_lock" in sql:
            locks.append(args[0])
            return _Result()
        if "UNION" in sql:
            assert args == (TENANT, reply, reply, TENANT, reply)
            assert f"delivery-reply:{TENANT}:{reply}" in locks
        if "FROM response_delivery" in sql:
            assert args == (correlation, TENANT, reply)
            return _Result(many=channel_rows)
        statement = sql.replace("%s", "?").replace("::text", "").replace("::uuid", "")
        return database.execute(statement, tuple(map(parameter, args)))

    conn = SimpleNamespace(execute=execute, transaction=nullcontext, closed=False)
    monkeypatch.setattr(delivery, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(delivery, "_authorize_delivery", lambda *_: None)
    monkeypatch.setattr(delivery, "database_now", lambda _: NOW)
    reply, first, retry, correlation = (ref(i)["id"] for i in range(160, 164))
    sent, policies = [], []

    def allow_retry(connection, claim):
        assert conn is connection
        policies.append(claim)
        return True

    def receipt(status, provider_id="mock-1"):
        return delivery.DeliveryReceipt(status, provider_id, "v1", NOW, NOW)

    def reconcile(status):
        delivery._append_reconciliation(
            conn, tenant_id=TENANT, attempt_id=first, reply_event_id=reply,
            correlation_id=correlation, receipt=receipt(status),
        )

    def submit(attempt, result="DELIVERED", lookup=None, **changes):
        def provider():
            sent.append(attempt)
            return result() if callable(result) else receipt(result)

        request = dict(binding=binding(), reply_event_id=reply, attempt_id=attempt,
                       retry_key="reply-1", correlation_id=correlation, payload={"text": "合成客服回覆"},
                       occurred_at=NOW, submit=provider, reconcile_unknown=lookup, check_resend_policy=allow_retry)
        return delivery.submit_customer_reply(conn, **(request | changes))

    def channel_receipt(status, number=1, *, session=ref(12)["id"], reply_session=ref(12)["id"],
                        reference="mock-1", source="PROCESSED"):
        # 主線與 inbox 的正式關聯由 test_text_channels_pg.py 驗證。
        channel_rows.append((session, number, status, reference, reply_session, source))

    def mismatched_start(**change):
        # 只用正式 writer 建立不可變的歷史紀錄，模擬舊資料各階段綁定不一致。
        claim = dict(reply_event_id=reply, attempt_id=first, correlation_id=correlation, retry_key="reply-1",
                     occurred_at=NOW, received_at=NOW, payload_hash=REPLY_HASH)
        for kind, event_id, aggregate, key, body in (
            ("Started", ref(164)["id"], "CustomerReplyDispatch", first, claim | change),
            ("Recorded", first, "CustomerReplyDelivery", reply, dict(claim, status="FAILED")),
        ):
            delivery.outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=TENANT, event_id=event_id, aggregate_type=aggregate, aggregate_id=key,
                event_type="Conversation.DeliveryAttempt" + kind, schema_version="1.0", payload=body,
                occurred_at=NOW, causation_id=reply, correlation_id=correlation,
            )

    def events():
        return [r[0] for r in database.execute("SELECT event_type FROM outbox_event ORDER BY rowid")]

    try:
        yield SimpleNamespace(channel_receipt=channel_receipt, submit=submit, reconcile=reconcile, receipt=receipt,
                              sent=sent, first=first, retry=retry, locks=locks, events=events, policies=policies,
                              mismatched_start=mismatched_start)
        assert not occupied
    finally:
        database.close()


@pytest.mark.parametrize("received_at", ["2026-12-21T09:00:00Z", "2026-12-21T08:59:59Z"])
def test_reply_replay_preserves_receipt_times_and_equivalent_uuid(delivery_history, received_at):
    # 投遞只驗證兩個必要時間，不套用收件的先後順序，也不改寫供應商原值。
    h = delivery_history
    receipt = replace(h.receipt("DELIVERED"), occurred_at="2026-12-21T17:00:00+08:00", received_at=received_at)
    assert h.submit(h.first.upper(), lambda: receipt, occurred_at=receipt.occurred_at) is receipt
    assert h.submit(h.first, occurred_at="2026-12-21T09:00:00Z") == receipt
    assert h.sent == [h.first.upper()]
    assert h.events() == ["Conversation.DeliveryAttemptStarted", "Conversation.DeliveryAttemptRecorded"]


@pytest.mark.parametrize(("change", "error"), [
    ({"occurred_at": " "}, "receipt occurred_at must be an RFC3339 timestamp"),
    ({"received_at": None}, "receipt received_at must be an RFC3339 timestamp"),
    ({"occurred_at": "2026-12-21T09:00:00"}, "receipt occurred_at must include timezone"),
    ({"received_at": "2026-12-21T09:00:00"}, "receipt received_at must include timezone"),
])
def test_invalid_provider_time_leaves_dispatch_unknown_without_resending(delivery_history, change, error):
    h = delivery_history
    with pytest.raises(ValueError) as raised:
        h.submit(h.first, lambda: replace(h.receipt("DELIVERED"), **change))
    assert str(raised.value) == error
    assert h.submit(h.first).status == "UNKNOWN"
    assert h.events() == ["Conversation.DeliveryAttemptStarted"]
    assert h.submit(h.first, lookup=lambda: h.receipt("DELIVERED")).status == "DELIVERED"
    assert h.sent == [h.first]


@pytest.mark.parametrize(("status", "reconciled", "change"), [
    ("STARTED", None, {}), ("UNKNOWN", None, {}), ("QUEUED", None, {}),
    ("ACCEPTED", None, {}), ("DELIVERED", None, {}), ("UNKNOWN", "DELIVERED", {}),
    ("DELIVERED", "FAILED", {}),
    ("FAILED", None, {"retry_key": "other"}), ("FAILED", None, {"payload": {"text": "改寫"}}),
    ("FAILED", None, {}), ("STARTED", "FAILED", {}), ("UNKNOWN", "FAILED", {}),
])
def test_new_attempt_for_same_reply_requires_confirmed_failure(delivery_history, status, reconciled, change):
    h = delivery_history
    if status == "STARTED":
        def lost():
            raise TimeoutError

        with pytest.raises(TimeoutError):
            h.submit(h.first, lost)
        status = "UNKNOWN"
    else:
        assert h.submit(h.first, status).status == status
    if reconciled:
        h.reconcile(reconciled)
    before = h.events()
    known = h.submit(h.first)
    assert known.status == (reconciled if status == "UNKNOWN" and reconciled else status)
    assert h.events() == before and h.sent == [h.first]
    h.locks.clear()
    if known.status == "FAILED" and not change:
        assert h.submit(h.retry).status == "DELIVERED"
        assert h.sent == [h.first, h.retry]
        assert h.events() == before + ["Conversation.DeliveryAttemptStarted", "Conversation.DeliveryAttemptRecorded"]
    else:
        with pytest.raises(ValueError, match="delivery attempt replay conflict"):
            h.submit(h.retry, **change)
        assert h.events() == before and h.sent == [h.first]


@pytest.mark.parametrize("orphan", [True, False])
def test_new_attempt_must_not_miss_delivered_reconciliation(delivery_history, orphan):
    history = delivery_history
    if not orphan:
        assert history.submit(history.first, "UNKNOWN").status == "UNKNOWN"
        history.reconcile("FAILED")
    history.reconcile("DELIVERED")
    with pytest.raises(ValueError):
        history.submit(history.retry)
    assert history.sent == ([] if orphan else [history.first])


@pytest.mark.parametrize("status", ["QUEUED", "ACCEPTED"])
def test_late_provider_acceptance_blocks_retry_after_early_failed_lookup(delivery_history, status):
    history = delivery_history

    def provider():
        history.reconcile("FAILED")
        return history.receipt(status)

    assert history.submit(history.first, provider).status != "FAILED"
    with pytest.raises(ValueError):
        history.submit(history.retry)
    assert history.sent == [history.first]


def test_late_delivered_lookup_cannot_be_lost_when_failure_commits_first(delivery_history):
    history = delivery_history
    assert history.submit(history.first, "UNKNOWN").status == "UNKNOWN"

    def lookup():
        # 查核在交易外執行。第二次查核先寫入 FAILED，第一次才取得送達證據。
        history.reconcile("FAILED")
        return history.receipt("DELIVERED")

    assert history.submit(history.first, lookup=lookup).status == "DELIVERED"
    assert history.submit(history.first).status == "DELIVERED"
    with pytest.raises(ValueError):
        history.submit(history.retry)
    assert history.sent == [history.first]


def test_new_attempt_accepts_confirmed_failure_with_normalized_uuid(delivery_history):
    history = delivery_history
    original = history.first.upper()
    assert original != history.first
    assert history.submit(original, "FAILED").status == "FAILED"
    assert history.submit(history.retry).status == "DELIVERED"
    assert history.sent == [original, history.retry]


@pytest.mark.parametrize("status", ["ACCEPTED", "QUEUED", "UNKNOWN", "DELIVERED"])
def test_channel_receipt_fences_redispatch_even_when_outbox_says_failed(delivery_history, status):
    h = delivery_history
    h.submit(h.first, "FAILED")
    h.channel_receipt(status)
    h.channel_receipt("FAILED", number=2)
    with pytest.raises(ValueError, match="replay conflict"):
        h.submit(h.retry)
    assert h.sent == [h.first]


def test_later_failed_channel_receipt_can_release_that_same_attempt(delivery_history):
    h = delivery_history
    h.submit(h.first, "FAILED")
    h.channel_receipt("QUEUED")
    h.channel_receipt("FAILED")
    assert h.submit(h.retry).status == "DELIVERED"
    assert h.sent == [h.first, h.retry]


@pytest.mark.parametrize("initial", ["QUEUED", "ACCEPTED", "UNKNOWN"])
def test_matching_terminal_channel_failure_allows_one_retry(delivery_history, initial):
    h = delivery_history
    lookup = (lambda: h.receipt("ACCEPTED")) if initial == "UNKNOWN" else None
    known = h.submit(h.first, initial, lookup=lookup)
    assert known.status == ("ACCEPTED" if lookup else initial)
    h.channel_receipt(known.status)
    with pytest.raises(ValueError, match="replay conflict"):
        h.submit(h.retry)
    h.channel_receipt("FAILED")
    assert h.submit(h.retry).status == "DELIVERED"
    assert h.submit(h.first) == known
    assert h.submit(h.retry).status == "DELIVERED"
    assert h.sent == [h.first, h.retry]


def test_unfinished_submit_cannot_trigger_lookup_or_second_submit(delivery_history):
    h = delivery_history
    lookups = []

    def send():
        assert h.submit(h.first, lookup=lambda: lookups.append("lookup") or h.receipt("FAILED")).status == "UNKNOWN"
        with pytest.raises(ValueError, match="replay conflict"):
            h.submit(h.retry)
        return h.receipt("DELIVERED")

    assert h.submit(h.first, send).status == "DELIVERED"
    assert h.sent == [h.first] and not lookups


def test_provider_error_releases_dispatch_but_does_not_clear_started(delivery_history):
    h = delivery_history

    def lost():
        raise TimeoutError("response lost")

    with pytest.raises(TimeoutError):
        h.submit(h.first, lost)
    with pytest.raises(ValueError, match="replay conflict"):
        h.submit(h.retry)
    assert h.submit(h.first, lookup=lambda: h.receipt("FAILED")).status == "FAILED"
    assert h.submit(h.retry).status == "DELIVERED"
    assert h.sent == [h.first, h.retry]

@pytest.mark.parametrize("change", [
    {"retry_key": "other"}, {"received_at": None}, {"status": "DELIVERED"}, {"payload_hash": "different"},
])
def test_recorded_failure_does_not_mask_a_conflicting_start(delivery_history, change):
    h = delivery_history
    h.mismatched_start(**change)
    for attempt in (h.first, h.retry):
        with pytest.raises(ValueError, match="replay conflict|receipt"):
            h.submit(attempt)
    assert not h.sent and len(h.events()) == 2


@pytest.mark.parametrize("change", [
    {"session": None}, {"reply_session": None}, {"number": 2}, {"source": "QUARANTINED"},
    {"source": None}, {"reference": None}, {"reference": "another-message"},
])
def test_unbound_channel_failure_cannot_release_accepted_reply(delivery_history, change):
    h = delivery_history
    h.submit(h.first, "ACCEPTED")
    h.channel_receipt("FAILED", **change)
    before = h.events()
    with pytest.raises(ValueError, match="replay conflict"):
        h.submit(h.retry)
    assert h.sent == [h.first] and h.events() == before and not h.policies


@pytest.mark.parametrize("decision", [None, False, 1, "true"])
def test_resend_requires_explicit_current_policy_approval(delivery_history, decision):
    h = delivery_history
    h.submit(h.first, "ACCEPTED")
    h.channel_receipt("ACCEPTED")
    h.channel_receipt("FAILED", reference=None)
    before = h.events()
    policy = None if decision is None else lambda _conn, _claim: decision
    with pytest.raises(PermissionError, match="resend policy"):
        h.submit(h.retry, check_resend_policy=policy)
    assert h.sent == [h.first] and h.events() == before
    assert h.submit(h.retry).status == "DELIVERED"
    assert h.policies[0]["failed_attempt_ids"] == (h.first,)
    assert h.policies[0]["attempt_id"] == h.retry
    assert h.policies[0]["payload_hash"] == REPLY_HASH
