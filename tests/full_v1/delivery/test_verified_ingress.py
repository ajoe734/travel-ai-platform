"""Regression coverage for trusted text ingress submission and ACK ordering."""
from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from types import SimpleNamespace
from uuid import UUID

import pytest
from psycopg.pq import TransactionStatus

from connectors.messaging import (
    ReplayConflictError,
    ScopeMismatchError,
    TextChannelAdapter,
    VerifiedInboundTextEnvelope,
    default_text_capabilities,
)
from db.repository import db, outbox_inbox_repository
from services.conversations.identity_resolution import CaseView, IdentityResolver, Message, Subject, VerifiedLink
from services.conversations.ingress import (
    ChannelAccount,
    NormalizedInbound,
    VerifiedTextIngress,
    receive_verified_inbound,
    receive_verified_text_inbound,
)
from services.conversations.inbound import InboundReceipt, _canonical_hash, receive_inbound_message
from services.conversations.text import TextThreadBinding, ingest_text_inbound


def uid(number: int) -> str:
    return str(UUID(int=number))


TENANT = uid(1)
ACCOUNT_A = uid(2)
ACCOUNT_B = uid(3)
THREAD = uid(4)
CONVERSATION = uid(5)
SESSION = uid(6)
ACTOR = uid(7)
CORRELATION = uid(8)
CASE = uid(9)
NOW = "2026-12-21T10:00:00Z"


class QueryResult:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row

    def __iter__(self):
        return iter(self.row or ())


class ObservableTransaction(AbstractContextManager):
    def __init__(self, conn, *, fail_commit=False):
        self.conn = conn
        self.fail_commit = fail_commit
        self.before = None

    def __enter__(self):
        self.before = (dict(self.conn.inbox), list(self.conn.events))
        self.conn.info.transaction_status = TransactionStatus.INTRANS
        return self.conn

    def __exit__(self, exc_type, exc, traceback):
        self.conn.info.transaction_status = TransactionStatus.IDLE
        if exc_type is not None:
            self.conn.inbox, self.conn.events = self.before
            self.conn.calls.append("ROLLBACK")
            return False
        self.conn.calls.append("COMMIT")
        if self.fail_commit:
            self.conn.inbox, self.conn.events = self.before
            raise RuntimeError("commit failed")
        return False


class ObservableConnection:
    """Minimal formal-repository connection; its SQL trace is assertion evidence."""

    def __init__(self, *, fail_commit=False):
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        self.fail_commit = fail_commit
        self.calls: list[str] = []
        self.inbox: dict[tuple[str, str | None, str | None, str, str], tuple] = {}
        self.events: list[dict] = []

    def transaction(self):
        return ObservableTransaction(self, fail_commit=self.fail_commit)

    def execute(self, sql, args=()):
        normalized = " ".join(sql.split())
        if normalized.startswith("SELECT set_config"):
            self.calls.append("SELECT")
            return QueryResult()
        # ``store_transaction`` is part of the production ingress boundary.
        # The synthetic connection models its app-role membership check rather
        # than bypassing it, so the test cannot accidentally regress to an
        # unscoped ``tenant_transaction``.
        if normalized.startswith("SELECT organization_id FROM tenant"):
            return QueryResult((uid(12),))
        if normalized.startswith("SELECT id::text,CASE environment"):
            return QueryResult((TENANT, "MOCK"))
        if normalized.startswith("SELECT pg_advisory_xact_lock"):
            return QueryResult()
        if normalized.startswith("INSERT INTO inbox_event "):
            self.calls.append("INSERT")
            tenant, event_id, account, environment, producer, source, raw_hash, raw_payload = args
            key = (tenant, account, environment, producer, source)
            if key in self.inbox:
                return QueryResult()
            row = (*args, NOW, "RECEIVED", None)
            self.inbox[key] = row
            return QueryResult(row)
        if "FROM inbox_event" in normalized and "FOR UPDATE" in normalized:
            self.calls.append("SELECT")
            tenant, account, environment, producer, source = args
            return QueryResult(self.inbox[(tenant, account, environment, producer, source)])
        if normalized.startswith("SELECT id::text,connector_account_id::text,environment,producer"):
            tenant, inbox_id = args
            for row in self.inbox.values():
                if row[0] == tenant and row[1] == inbox_id:
                    return QueryResult((row[1], row[2], row[3], row[4], row[5], row[6], row[9]))
            return QueryResult()
        if normalized.startswith("SELECT 1 FROM conversation_event"):
            return QueryResult()
        if normalized.startswith("SELECT case_id FROM thread_case"):
            return QueryResult([(CASE,)])
        if normalized.startswith("SELECT id,account_id,channel,external_ref FROM channel_conversation"):
            return QueryResult([(CONVERSATION, ACCOUNT_A, "WEB", "external-room")])
        if normalized.startswith("SELECT s.id,s.conversation_id,s.provider_ref"):
            return QueryResult([(SESSION, CONVERSATION, "provider-session", "ACTIVE", CASE, None)])
        if normalized.startswith("SELECT envelope FROM conversation_event"):
            return QueryResult([(row,) for row in self.events])
        if normalized.startswith("INSERT INTO conversation_event"):
            self.events.append(args[-1].obj)
            return QueryResult()
        if normalized.startswith("INSERT INTO outbox_event"):
            return QueryResult()
        if normalized.startswith("INSERT INTO inbox_event_conflict"):
            self.calls.append("CONFLICT")
            return QueryResult()
        if normalized.startswith("UPDATE inbox_event SET processing_status = 'QUARANTINED'"):
            self.calls.append("QUARANTINE")
            tenant, event_id = args
            for key, row in self.inbox.items():
                if key[0] == tenant and row[1] == event_id:
                    self.inbox[key] = (*row[:9], "QUARANTINED", row[10])
                    break
            return QueryResult()
        if normalized.startswith("UPDATE inbox_event SET processing_status = 'PROCESSED'"):
            self.calls.append("UPDATE")
            processed_at, tenant, event_id = args
            for key, row in self.inbox.items():
                if key[0] == tenant and row[1] == event_id:
                    self.inbox[key] = (*row[:9], "PROCESSED", processed_at)
                    break
            return QueryResult()
        raise AssertionError(f"unexpected SQL: {normalized}")


def adapter(account: str = ACCOUNT_A) -> TextChannelAdapter:
    return TextChannelAdapter(
        tenant_id=TENANT,
        account_id=account,
        environment="MOCK",
        channel_type="WEB",
        producer="trusted-web",
        capabilities=default_text_capabilities("WEB"),
    )


def envelope(channel: TextChannelAdapter, *, source: str = "evt-1", raw: dict | None = None):
    return VerifiedInboundTextEnvelope(
        tenant_id=channel.tenant_id,
        account_id=channel.account_id,
        environment=channel.environment,
        channel_type=channel.channel_type,
        producer=channel.producer,
        source_event_id=source,
        external_conversation_ref="external-room",
        provider_session_ref="provider-session",
        external_actor_ref="external-user",
        occurred_at=NOW,
        received_at=NOW,
        text="請協助查詢",
        raw_source=raw or {"provider_event": source},
        signature_verified=True,
        signature_ref="verifier:receipt-1",
        content_ref_id=uid(10),
    )


def binding() -> TextThreadBinding:
    return TextThreadBinding(
        tenant_id=TENANT,
        environment="MOCK",
        thread_id=THREAD,
        conversation_id=CONVERSATION,
        session_id=SESSION,
        actor_id=ACTOR,
        correlation_id=CORRELATION,
        case_id=CASE,
    )


@dataclass
class Verifier:
    verified: VerifiedTextIngress | Exception
    requests: list[object]

    def verify_inbound(self, raw_event: object) -> VerifiedTextIngress:
        self.requests.append(raw_event)
        if isinstance(self.verified, Exception):
            raise self.verified
        return self.verified


def resolver() -> IdentityResolver:
    subject = Subject(TENANT, f"WEB:{ACCOUNT_A}:MOCK", "external-user")
    view = CaseView(TENANT, CASE, "traveler-1", ("order-1",), ("work-1",))
    return IdentityResolver(
        lambda value: VerifiedLink(subject, "traveler-1", "verified-link") if value == subject else None,
        lambda *scope: view if scope == (TENANT, CASE, "traveler-1") else None,
    )


def verified(channel: TextChannelAdapter | None = None, **kwargs) -> VerifiedTextIngress:
    channel = channel or adapter()
    return VerifiedTextIngress(
        adapter=channel,
        envelope=envelope(channel, **kwargs),
        binding=binding(),
        connector_account_id=channel.account_id,
    )


def receive(
    verifier, *, acknowledge, conn=None, inbox_event_id="inbox-1", resolver_instance=None,
    previous_thread=None, event_id=uid(11),
):
    return receive_verified_text_inbound(
        conn or ObservableConnection(),
        verifier=verifier,
        raw_event={"signature_verified": True, "tenant_id": "attacker-controlled"},
        resolver=resolver_instance or resolver(),
        inbox_event_id=inbox_event_id,
        processed_at=NOW,
        acknowledge=acknowledge,
        previous_thread=previous_thread,
        event_id=event_id,
    )


class SharedAdapter:
    """Synthetic TEXT/VOICE adapter: the shared receiver owns ACK ordering."""

    def __init__(self, *, channel: str, source_body: str = "original"):
        self.channel, self.source_body = channel, source_body
        self.calls: list[str] = []

    def verify_signature(self, raw_event):
        self.calls.append("verify")
        assert raw_event == {"untrusted": True}
        return {"server_verified": True}

    def normalize_event(self, verified_event):
        self.calls.append("normalize")
        assert verified_event == {"server_verified": True}
        message = Message(Subject(TENANT, f"{self.channel}:trusted", "customer"), "shared-event",
                          CONVERSATION, "customer", "合成測試", None)
        raw_payload = {
            "source": {"channel": self.channel, "body": self.source_body},
            "retention": "METADATA_ONLY",
            "receipt": {"tenant_id": TENANT, "channel": message.subject.channel,
                        "subject_id": "customer", "source_event_id": "shared-event",
                        "conversation_id": CONVERSATION, "case_id": None},
        }
        return NormalizedInbound(message, raw_payload, _canonical_hash(raw_payload),
                                 "2026-12-21T09:59:00Z", NOW)

    def resolve_channel_account(self, normalized):
        self.calls.append("account")
        return ChannelAccount(TENANT, ACCOUNT_A, "MOCK", f"trusted-{self.channel.lower()}", ACTOR)

    def persist_inbound(self, conn, *, normalized, account, resolver, inbox_event_id):
        self.calls.append("persist")
        assert account.producer == f"trusted-{self.channel.lower()}"
        assert normalized.occurred_at < normalized.received_at
        return receive_inbound_message(
            conn, resolver=resolver, message=normalized.message, inbox_event_id=inbox_event_id,
            connector_account_id=account.connector_account_id, environment=account.environment,
            producer=account.producer, raw_hash=normalized.raw_hash,
            raw_payload=normalized.raw_payload, processed_at=normalized.received_at,
        )

    def acknowledge_provider(self, receipt):
        self.calls.append(f"ack:{receipt.outcome}")


@pytest.mark.parametrize("channel", ["TEXT", "VOICE"])
def test_shared_channel_adapter_orders_verify_persist_then_ack_for_text_and_voice(channel):
    adapter = SharedAdapter(channel=channel)
    result = receive_verified_inbound(ObservableConnection(), adapter=adapter,
                                      raw_event={"untrusted": True}, resolver=resolver(),
                                      inbox_event_id=uid(61 if channel == "TEXT" else 62))
    assert result.outcome == "CREATED"
    assert adapter.calls == ["verify", "normalize", "account", "persist", "ack:CREATED"]


def test_shared_channel_adapter_conflict_is_durable_but_never_acknowledged():
    # Drive an actual changed-payload conflict through the common receiver.
    # The adapter must not manufacture a CONFLICT receipt itself: doing that
    # would bypass durable inbox conflict evidence and ACK ordering.
    conn = ObservableConnection()
    first = SharedAdapter(channel="VOICE", source_body="original")
    changed = SharedAdapter(channel="VOICE", source_body="changed")
    assert receive_verified_inbound(conn, adapter=first,
                                    raw_event={"untrusted": True}, resolver=resolver(),
                                    inbox_event_id=uid(63)).outcome == "CREATED"
    result = receive_verified_inbound(conn, adapter=changed,
                                      raw_event={"untrusted": True}, resolver=resolver(),
                                      inbox_event_id=uid(64))
    assert result.outcome == "CONFLICT"
    assert first.calls == ["verify", "normalize", "account", "persist", "ack:CREATED"]
    assert changed.calls == ["verify", "normalize", "account", "persist"]


def _captured_media(normalized, reference):
    payload = {**normalized.raw_payload, "media": [dict(reference)]}
    return replace(normalized, media_references=(dict(reference),), raw_payload=payload,
                   raw_hash=_canonical_hash(payload))


@pytest.mark.parametrize(
    ("mutate", "error"),
    (
        (lambda normalized: replace(normalized, message={}), "message must be a Message"),
        (lambda normalized: replace(normalized, retention="RETAINED"), "retention must be bound"),
        (lambda normalized: replace(normalized, media_references=({"content_ref": uid(64)},)),
         "media references must be bound"),
        (lambda normalized: (lambda payload: replace(
            normalized, media_references=({"content_ref": uid(66), "content_hash": "a" * 64,
                                            "purpose": "TRANSCRIBE", "retention": "METADATA_ONLY"},),
            raw_payload=payload, raw_hash=_canonical_hash(payload),
        ))({**normalized.raw_payload, "media": None}), "media references must be bound"),
        (lambda normalized: _captured_media(normalized, {
            "content_ref": "", "content_hash": "not-a-hash", "purpose": "", "retention": "BOGUS",
        }), "media references contain invalid metadata"),
    ),
)
def test_shared_receiver_rejects_unbound_normalized_capture_before_persistence_or_ack(mutate, error):
    adapter = SharedAdapter(channel="VOICE")
    original = adapter.normalize_event
    adapter.normalize_event = lambda verified_event: mutate(original(verified_event))

    with pytest.raises((TypeError, ValueError), match=error):
        receive_verified_inbound(ObservableConnection(), adapter=adapter,
                                 raw_event={"untrusted": True}, resolver=resolver(),
                                 inbox_event_id=uid(65))
    assert adapter.calls == ["verify", "normalize", "account"]


def mapped_capture() -> object:
    ingress = verified()
    return ingest_text_inbound(
        adapter=ingress.adapter,
        envelope=ingress.envelope,
        binding=ingress.binding,
        event_id=uid(11),
        resolver=None,
    )


def seed_received(conn: ObservableConnection, mapped) -> None:
    with db.tenant_transaction(conn, TENANT):
        outbox_inbox_repository.record_inbound_event(
            conn,
            tenant_id=TENANT,
            event_id=uid(51),
            connector_account_id=ACCOUNT_A,
            environment="MOCK",
            producer="trusted-web",
            source_event_id="evt-1",
            raw_hash=mapped.capture.raw_hash,
            raw_payload=mapped.capture.raw_payload,
        )


def test_submission_commits_before_ack_and_continuation_is_not_resolved_before_inbox():
    conn = ObservableConnection()
    verifier = Verifier(verified(), [])
    result = receive(
        verifier,
        conn=conn,
        acknowledge=lambda receipt: conn.calls.append(f"ACK:{receipt.outcome}"),
    )

    assert result.receipt.outcome == "CREATED"
    assert result.continuation == CaseView(TENANT, CASE, "traveler-1", ("order-1",), ("work-1",))
    assert result.mapped.continuation is None
    assert result.acknowledged is True
    assert conn.calls == ["SELECT", "SELECT", "INSERT", "UPDATE", "COMMIT", "ACK:CREATED"]


def test_forged_transport_flag_and_wrong_trusted_scope_have_zero_submission_or_ack():
    conn = ObservableConnection()
    acked: list[object] = []

    with pytest.raises(PermissionError, match="signature"):
        receive(Verifier(PermissionError("signature not verified"), []), conn=conn, acknowledge=acked.append)
    assert conn.calls == acked == []

    base = verified()
    for field, value in (
        ("tenant_id", uid(99)),
        ("account_id", ACCOUNT_B),
        ("environment", "SANDBOX"),
        ("producer", "untrusted-source"),
    ):
        with pytest.raises(ScopeMismatchError):
            VerifiedTextIngress(
                adapter=base.adapter,
                envelope=replace(base.envelope, **{field: value}),
                binding=base.binding,
                connector_account_id=ACCOUNT_A,
            )
    with pytest.raises(ScopeMismatchError, match="connector account"):
        replace(base, connector_account_id=ACCOUNT_B)
    assert conn.calls == acked == []


def test_nested_transaction_is_rejected_before_any_inbox_write_or_ack():
    conn = ObservableConnection()
    conn.info.transaction_status = TransactionStatus.INTRANS
    acknowledged: list[str] = []

    with pytest.raises(RuntimeError, match="idle connection"):
        receive(Verifier(verified(), []), conn=conn, acknowledge=lambda receipt: acknowledged.append(receipt.outcome))

    assert conn.calls == acknowledged == []

def test_commit_failure_never_acknowledges_and_ack_loss_retries_without_continuation():
    verifier = Verifier(verified(), [])
    acked: list[str] = []
    failed_commit = ObservableConnection(fail_commit=True)
    with pytest.raises(RuntimeError, match="commit failed"):
        receive(verifier, conn=failed_commit, acknowledge=lambda receipt: acked.append(receipt.outcome))
    assert acked == []
    assert failed_commit.calls == ["SELECT", "SELECT", "INSERT", "UPDATE", "COMMIT"]

    conn = ObservableConnection()
    resolved: list[str] = []
    actual = resolver()
    original_resolve = actual.resolve
    actual.resolve = lambda message: resolved.append(message.source_event_id) or original_resolve(message)  # type: ignore[method-assign]
    def lost_ack(receipt):
        assert receipt.outcome == "CREATED"
        raise ConnectionError("provider did not receive ACK")

    # The initial submit did complete, but the response was lost.  A provider
    # retry must re-ACK the durable duplicate without resolving the Case again.
    with pytest.raises(ConnectionError, match="did not receive ACK"):
        receive(verifier, conn=conn, acknowledge=lost_ack, resolver_instance=actual)
    retry = receive(verifier, conn=conn, acknowledge=lambda receipt: acked.append(receipt.outcome), resolver_instance=actual)
    assert retry.receipt.outcome == "DUPLICATE" and retry.continuation is None
    assert resolved == ["evt-1"]
    assert acked == ["DUPLICATE"]


def test_changed_replay_is_durably_quarantined_without_ack_and_account_scope_isolated():
    account_b = adapter(ACCOUNT_B)
    verifiers = [Verifier(verified(), []), Verifier(verified(account_b), []), Verifier(verified(raw={"provider_event": "changed"}), [])]
    conn = ObservableConnection()
    acknowledgements: list[str] = []
    first = receive(verifiers[0], conn=conn, inbox_event_id="inbox-a", acknowledge=lambda receipt: acknowledgements.append(receipt.outcome))
    assert first.acknowledged
    # A different account cannot claim the same persisted session/thread
    # binding.  It needs its own trusted session before entering the shared
    # canonical projection; no ACK is allowed for this mismatch.
    with pytest.raises(ValueError, match="account"):
        receive(verifiers[1], conn=conn, inbox_event_id="inbox-b", acknowledge=lambda receipt: acknowledgements.append(receipt.outcome))
    quarantined = receive(
        verifiers[2], conn=conn, inbox_event_id="inbox-c",
        previous_thread=first.mapped.thread,
        acknowledge=lambda receipt: acknowledgements.append(receipt.outcome),
    )
    assert quarantined.receipt.outcome == "CONFLICT" and not quarantined.acknowledged
    assert acknowledgements == ["CREATED"]
    assert conn.calls[-5:] == ["SELECT", "INSERT", "SELECT", "CONFLICT", "QUARANTINE", "COMMIT"][-5:]


def test_previous_thread_appends_for_same_account_but_rejects_cross_account_before_sql_or_ack():
    conn = ObservableConnection()
    acknowledgements: list[str] = []
    resolved: list[str] = []
    actual = resolver()
    original_resolve = actual.resolve
    actual.resolve = lambda message: resolved.append(message.source_event_id) or original_resolve(message)  # type: ignore[method-assign]

    first = receive(
        Verifier(verified(source="evt-1"), []),
        conn=conn,
        inbox_event_id="inbox-a",
        event_id=uid(11),
        resolver_instance=actual,
        acknowledge=lambda receipt: acknowledgements.append(receipt.outcome),
    )
    second = receive(
        Verifier(verified(source="evt-2"), []),
        conn=conn,
        inbox_event_id="inbox-b",
        event_id=uid(12),
        previous_thread=first.mapped.thread,
        resolver_instance=actual,
        acknowledge=lambda receipt: acknowledgements.append(receipt.outcome),
    )

    assert second.receipt.outcome == "CREATED"
    assert second.mapped.thread["revision"] == 2
    assert second.mapped.event["sequence"] == second.mapped.event["channel_sequence"] == 2
    assert acknowledgements == ["CREATED", "CREATED"]
    assert resolved == ["evt-1", "evt-2"]

    conn.calls.clear()
    acknowledgements.clear()
    resolved.clear()
    with pytest.raises(ScopeMismatchError):
        receive(
            Verifier(verified(adapter(ACCOUNT_B), source="evt-3"), []),
            conn=conn,
            inbox_event_id="inbox-c",
            event_id=uid(13),
            previous_thread=first.mapped.thread,
            resolver_instance=actual,
            acknowledge=lambda receipt: acknowledgements.append(receipt.outcome),
        )
    assert conn.calls == acknowledgements == resolved == []


@pytest.mark.parametrize(
    "changed",
    (
        lambda ingress: replace(ingress, envelope=replace(ingress.envelope, text="不同文字")),
        lambda ingress: replace(ingress, binding=replace(ingress.binding, actor_id=uid(75))),
    ),
    ids=("different-text", "different-actor"),
)
def test_projection_conflict_with_same_capture_hash_rolls_back_empty_or_received_inbox(changed):
    conn = ObservableConnection()
    acknowledged: list[str] = []
    resolved: list[str] = []
    mapped = mapped_capture()
    actual = resolver()
    original_resolve = actual.resolve
    actual.resolve = lambda message: resolved.append(message.source_event_id) or original_resolve(message)  # type: ignore[method-assign]
    conn.calls.clear()

    with pytest.raises(ReplayConflictError, match="same source_event_id replayed"):
        receive(
            Verifier(changed(verified()), []),
            conn=conn,
            inbox_event_id=uid(52),
            event_id=uid(11),
            previous_thread=mapped.thread,
            resolver_instance=actual,
            acknowledge=lambda receipt: acknowledged.append(receipt.outcome),
        )

    assert acknowledged == []
    assert resolved == []
    assert conn.calls == ["SELECT", "SELECT", "INSERT", "ROLLBACK"]
    assert conn.inbox == {}


@pytest.mark.parametrize(
    "changed",
    (
        lambda ingress: replace(ingress, envelope=replace(ingress.envelope, text="不同文字")),
        lambda ingress: replace(ingress, binding=replace(ingress.binding, actor_id=uid(75))),
    ),
    ids=("different-text", "different-actor"),
)
def test_projection_conflict_with_same_capture_hash_leaves_received_event_recoverable(changed):
    conn = ObservableConnection()
    acknowledged: list[str] = []
    resolved: list[str] = []
    mapped = mapped_capture()
    seed_received(conn, mapped)
    conn.calls.clear()
    actual = resolver()
    original_resolve = actual.resolve
    actual.resolve = lambda message: resolved.append(message.source_event_id) or original_resolve(message)  # type: ignore[method-assign]

    with pytest.raises(ReplayConflictError, match="same source_event_id replayed"):
        receive(
            Verifier(changed(verified()), []),
            conn=conn,
            inbox_event_id=uid(52),
            event_id=uid(11),
            previous_thread=mapped.thread,
            resolver_instance=actual,
            acknowledge=lambda receipt: acknowledged.append(receipt.outcome),
        )

    assert acknowledged == []
    assert resolved == []
    assert conn.calls == ["SELECT", "SELECT", "INSERT", "SELECT", "ROLLBACK"]
    assert next(iter(conn.inbox.values()))[9] == "RECEIVED"


def test_received_event_with_matching_projection_recovers_and_acknowledges():
    conn = ObservableConnection()
    acknowledged: list[str] = []
    resolved: list[str] = []
    mapped = mapped_capture()
    seed_received(conn, mapped)
    conn.calls.clear()
    actual = resolver()
    original_resolve = actual.resolve
    actual.resolve = lambda message: resolved.append(message.source_event_id) or original_resolve(message)  # type: ignore[method-assign]

    recovered = receive(
        Verifier(verified(), []),
        conn=conn,
        inbox_event_id=uid(52),
        event_id=uid(12),
        previous_thread=mapped.thread,
        resolver_instance=actual,
        acknowledge=lambda receipt: acknowledged.append(receipt.outcome),
    )

    assert recovered.receipt.outcome == "CREATED" and recovered.acknowledged
    assert resolved == ["evt-1"] and acknowledged == ["CREATED"]
    assert conn.calls == ["SELECT", "SELECT", "INSERT", "SELECT", "UPDATE", "COMMIT"]
    assert next(iter(conn.inbox.values()))[9] == "PROCESSED"


@pytest.mark.parametrize(
    "changed",
    (
        lambda ingress: replace(ingress, envelope=replace(ingress.envelope, text="不同文字")),
        lambda ingress: replace(ingress, binding=replace(ingress.binding, actor_id=uid(75))),
    ),
    ids=("different-text", "different-actor"),
)
def test_processed_projection_conflict_with_same_capture_hash_is_not_acknowledged(changed):
    """A known processed projection conflict is never downgraded to an ACKed duplicate."""
    conn = ObservableConnection()
    acknowledged: list[str] = []
    resolved: list[str] = []
    actual = resolver()
    original_resolve = actual.resolve
    actual.resolve = lambda message: resolved.append(message.source_event_id) or original_resolve(message)  # type: ignore[method-assign]
    first = receive(
        Verifier(verified(), []),
        conn=conn,
        inbox_event_id=uid(51),
        event_id=uid(11),
        resolver_instance=actual,
        acknowledge=lambda receipt: acknowledged.append(receipt.outcome),
    )
    inbox_before = dict(conn.inbox)
    conn.calls.clear()
    acknowledged.clear()
    resolved.clear()

    with pytest.raises(ReplayConflictError, match="same source_event_id replayed"):
        receive(
            Verifier(changed(verified()), []),
            conn=conn,
            inbox_event_id=uid(52),
            event_id=uid(12),
            previous_thread=first.mapped.thread,
            resolver_instance=actual,
            acknowledge=lambda receipt: acknowledged.append(receipt.outcome),
        )

    assert acknowledged == []
    assert resolved == []
    assert conn.calls == ["SELECT", "SELECT", "INSERT", "SELECT", "COMMIT"]
    assert conn.inbox == inbox_before


def test_same_content_replay_acknowledges_durable_duplicate_without_continuation():
    conn = ObservableConnection()
    acknowledged: list[str] = []
    first = receive(
        Verifier(verified(), []),
        conn=conn,
        inbox_event_id=uid(51),
        event_id=uid(11),
        acknowledge=lambda receipt: acknowledged.append(receipt.outcome),
    )
    conn.calls.clear()

    replay = receive(
        Verifier(verified(), []),
        conn=conn,
        inbox_event_id=uid(52),
        event_id=uid(12),
        previous_thread=first.mapped.thread,
        acknowledge=lambda receipt: acknowledged.append(receipt.outcome),
    )

    assert replay.receipt.outcome == "DUPLICATE"
    assert replay.continuation is None and replay.acknowledged
    assert acknowledged == ["CREATED", "DUPLICATE"]
    assert conn.calls == ["SELECT", "SELECT", "INSERT", "SELECT", "COMMIT"]
