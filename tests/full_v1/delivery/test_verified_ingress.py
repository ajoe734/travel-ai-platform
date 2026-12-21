"""Regression coverage for trusted text ingress submission and ACK ordering."""
from __future__ import annotations

from dataclasses import dataclass, replace
from uuid import UUID

import pytest

from connectors.messaging import (
    ScopeMismatchError,
    TextChannelAdapter,
    VerifiedInboundTextEnvelope,
    default_text_capabilities,
)
from db.repository import outbox_inbox_repository
from services.conversations.identity_resolution import CaseView, IdentityResolver, Subject, VerifiedLink
from services.conversations.ingress import (
    VerifiedTextIngress,
    receive_verified_text_inbound,
)
from services.conversations.text import TextThreadBinding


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


def created(event_id: str = "inbox-1"):
    return outbox_inbox_repository.InboxOutcome(
        "created", {"id": event_id, "processing_status": "RECEIVED"}
    )


def duplicate(event_id: str = "inbox-1"):
    return outbox_inbox_repository.InboxOutcome(
        "duplicate", {"id": event_id, "processing_status": "PROCESSED"}
    )


def conflict(event_id: str = "inbox-1"):
    return outbox_inbox_repository.InboxOutcome(
        "conflict", {"id": event_id, "processing_status": "QUARANTINED"}
    )


def verified(channel: TextChannelAdapter | None = None, **kwargs) -> VerifiedTextIngress:
    channel = channel or adapter()
    return VerifiedTextIngress(
        adapter=channel,
        envelope=envelope(channel, **kwargs),
        binding=binding(),
        connector_account_id=channel.account_id,
    )


def receive(verifier, *, acknowledge, inbox_event_id="inbox-1", resolver_instance=None):
    return receive_verified_text_inbound(
        object(),
        verifier=verifier,
        raw_event={"signature_verified": True, "tenant_id": "attacker-controlled"},
        resolver=resolver_instance or resolver(),
        inbox_event_id=inbox_event_id,
        processed_at=NOW,
        acknowledge=acknowledge,
        event_id=uid(11),
    )


def test_submission_precedes_ack_and_continuation_is_not_resolved_before_inbox(monkeypatch):
    calls: list[object] = []
    verifier = Verifier(verified(), [])
    monkeypatch.setattr(
        outbox_inbox_repository,
        "record_inbound_event",
        lambda *args, **kwargs: calls.append(("submit", kwargs["connector_account_id"])) or created(),
    )
    monkeypatch.setattr(
        outbox_inbox_repository,
        "mark_inbox_processed",
        lambda *args, **kwargs: calls.append(("processed", kwargs["event_id"])),
    )

    result = receive(verifier, acknowledge=lambda receipt: calls.append(("ack", receipt.outcome)))

    assert result.receipt.outcome == "CREATED"
    assert result.continuation == CaseView(TENANT, CASE, "traveler-1", ("order-1",), ("work-1",))
    assert result.mapped.continuation is None
    assert result.acknowledged is True
    assert calls == [("submit", ACCOUNT_A), ("processed", "inbox-1"), ("ack", "CREATED")]


def test_forged_transport_flag_and_wrong_trusted_scope_have_zero_submission_or_ack(monkeypatch):
    attempted: list[object] = []
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", lambda *a, **k: attempted.append(k))
    acked: list[object] = []

    with pytest.raises(PermissionError, match="signature"):
        receive(Verifier(PermissionError("signature not verified"), []), acknowledge=acked.append)
    assert attempted == acked == []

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
    assert attempted == acked == []


def test_submit_failure_never_acknowledges_and_ack_loss_retries_without_continuation(monkeypatch):
    verifier = Verifier(verified(), [])
    acked: list[str] = []
    monkeypatch.setattr(
        outbox_inbox_repository,
        "record_inbound_event",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database unavailable")),
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        receive(verifier, acknowledge=lambda receipt: acked.append(receipt.outcome))
    assert acked == []

    outcomes = iter((created(), duplicate()))
    resolved: list[str] = []
    actual = resolver()
    original_resolve = actual.resolve
    actual.resolve = lambda message: resolved.append(message.source_event_id) or original_resolve(message)  # type: ignore[method-assign]
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", lambda *a, **k: next(outcomes))
    monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", lambda *a, **k: None)

    def lost_ack(receipt):
        assert receipt.outcome == "CREATED"
        raise ConnectionError("provider did not receive ACK")

    # The initial submit did complete, but the response was lost.  A provider
    # retry must re-ACK the durable duplicate without resolving the Case again.
    with pytest.raises(ConnectionError, match="did not receive ACK"):
        receive(verifier, acknowledge=lost_ack, resolver_instance=actual)
    retry = receive(verifier, acknowledge=lambda receipt: acked.append(receipt.outcome), resolver_instance=actual)
    assert retry.receipt.outcome == "DUPLICATE" and retry.continuation is None
    assert resolved == ["evt-1"]
    assert acked == ["DUPLICATE"]


def test_conflict_is_not_acknowledged_and_account_scope_isolated(monkeypatch):
    account_b = adapter(ACCOUNT_B)
    verifiers = [Verifier(verified(), []), Verifier(verified(account_b), []), Verifier(verified(raw={"provider_event": "changed"}), [])]
    outcomes = iter((created("inbox-a"), created("inbox-b"), conflict("inbox-a")))
    submissions: list[str] = []
    acknowledgements: list[str] = []
    monkeypatch.setattr(
        outbox_inbox_repository,
        "record_inbound_event",
        lambda *a, **k: submissions.append(k["connector_account_id"]) or next(outcomes),
    )
    monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", lambda *a, **k: None)

    assert receive(verifiers[0], acknowledge=lambda receipt: acknowledgements.append(receipt.outcome)).acknowledged
    assert receive(verifiers[1], acknowledge=lambda receipt: acknowledgements.append(receipt.outcome)).acknowledged
    quarantined = receive(verifiers[2], acknowledge=lambda receipt: acknowledgements.append(receipt.outcome))
    assert quarantined.receipt.outcome == "CONFLICT" and not quarantined.acknowledged
    assert submissions == [ACCOUNT_A, ACCOUNT_B, ACCOUNT_A]
    assert acknowledgements == ["CREATED", "CREATED"]
