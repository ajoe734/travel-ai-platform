"""Trusted text-channel ingress over the shared durable inbox.

The transport-facing caller supplies an opaque provider event to a trusted
verifier.  It must not construct ``VerifiedInboundTextEnvelope`` from a
provider-controlled ``signature_verified`` flag.  Once verification has
selected the account and routing binding, this module maps the event with the
existing text adapter, submits its capture to the shared inbox, and only then
permits an acknowledgement to leave the process.

This is deliberately an orchestration boundary: it neither defines a webhook
signature scheme nor owns another inbox or continuation state.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from psycopg.pq import TransactionStatus

from connectors.messaging.text import (
    EnvelopeValidationError,
    ReplayConflictError,
    ScopeMismatchError,
    TextChannelAdapter,
    VerifiedInboundTextEnvelope,
)
from db.repository import db
from services.conversations.identity_resolution import CaseView, IdentityResolver
from services.conversations.inbound import InboundReceipt, receive_inbound_message
from services.conversations.text import TextInboundResult, TextThreadBinding, ingest_text_inbound


@dataclass(frozen=True)
class VerifiedTextIngress:
    """Server-side verification result for exactly one text source event.

    Only a trusted verifier may construct this result from a provider request.
    The ingress API intentionally accepts ``raw_event`` plus a verifier rather
    than accepting an envelope from the transport handler, so an untrusted
    request cannot promote its own verification flag or account scope.
    """

    adapter: TextChannelAdapter
    envelope: VerifiedInboundTextEnvelope
    binding: TextThreadBinding
    connector_account_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.adapter, TextChannelAdapter):
            raise EnvelopeValidationError("verified ingress requires a TextChannelAdapter")
        if not isinstance(self.envelope, VerifiedInboundTextEnvelope):
            raise EnvelopeValidationError("verified ingress requires a verified text envelope")
        if not isinstance(self.binding, TextThreadBinding):
            raise EnvelopeValidationError("verified ingress requires a trusted text binding")
        if self.envelope.signature_verified is not True:
            raise EnvelopeValidationError("verified ingress requires server-side signature verification")
        if self.connector_account_id != self.adapter.account_id:
            raise ScopeMismatchError("trusted connector account does not match adapter account")
        if self.binding.tenant_id != self.adapter.tenant_id:
            raise ScopeMismatchError("trusted binding tenant does not match adapter")
        if self.binding.environment != self.adapter.environment:
            raise ScopeMismatchError("trusted binding environment does not match adapter")
        # ``map_inbound`` performs the complete envelope/account/channel/
        # producer scope check before any durable write.  Check the cheap
        # fields here as well so an invalid verifier result has zero submits.
        if (
            self.envelope.tenant_id != self.adapter.tenant_id
            or self.envelope.account_id != self.adapter.account_id
            or self.envelope.environment != self.adapter.environment
            or self.envelope.channel_type.strip().upper() != self.adapter.channel_type
            or self.envelope.producer != self.adapter.producer
        ):
            raise ScopeMismatchError("trusted envelope does not match adapter scope")


class TrustedTextIngressVerifier(Protocol):
    """Server-owned verifier for a provider's opaque inbound request."""

    def verify_inbound(self, raw_event: object) -> VerifiedTextIngress:
        """Verify signature and route tenant/account/binding without trusting input flags."""


@dataclass(frozen=True)
class VerifiedIngressResult:
    """Durable ingress result returned after the optional ACK was emitted."""

    receipt: InboundReceipt
    mapped: TextInboundResult
    continuation: CaseView | None
    acknowledged: bool


Acknowledgement = Callable[[InboundReceipt], None]


def receive_verified_text_inbound(
    conn: Any,
    *,
    verifier: TrustedTextIngressVerifier,
    raw_event: object,
    resolver: IdentityResolver,
    inbox_event_id: str,
    processed_at: str,
    acknowledge: Acknowledgement,
    previous_thread: dict[str, Any] | None = None,
    event_id: str | None = None,
) -> VerifiedIngressResult:
    """Verify, durably submit, then acknowledge one inbound text event.

    ``resolver`` is deliberately passed only to ``receive_inbound_message``.
    ``ingest_text_inbound`` is used for its canonical mapping and capture with
    ``resolver=None``; this prevents a pre-persistence continuation lookup and
    ensures a duplicate inbox replay cannot resume a Case again.  A supplied
    ``previous_thread`` remains authoritative for conversation/session scope
    validation and for a legitimate projection append.  Only its in-memory
    changed-content replay result yields to the durable inbox, which records
    the canonical source-key/raw-hash conflict.

    ``acknowledge`` runs for both a newly submitted event and a same-content
    durable duplicate.  If it fails, the durable submission remains available
    for a provider retry, which will re-ACK without re-running continuation.
    Conflicts are quarantined by the shared inbox and are never acknowledged.
    """
    # Protocols are intentionally structural here; retain an explicit boundary
    # error rather than reading a provider field as verification.
    if not callable(getattr(verifier, "verify_inbound", None)):
        raise TypeError("verifier must provide verify_inbound(raw_event)")
    if not callable(acknowledge):
        raise TypeError("acknowledge must be callable")

    verified = verifier.verify_inbound(raw_event)
    if not isinstance(verified, VerifiedTextIngress):
        raise TypeError("trusted verifier must return VerifiedTextIngress")

    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("verified text ingress requires an idle connection for durable submission")

    # This invokes adapter scope/capability checks and produces the immutable
    # capture consumed by the pre-existing durable inbox boundary.  It never
    # resolves a Case before that submission succeeds.
    projection_conflict: ReplayConflictError | None = None
    try:
        mapped = ingest_text_inbound(
            adapter=verified.adapter,
            envelope=verified.envelope,
            binding=verified.binding,
            event_id=event_id or inbox_event_id,
            previous_thread=previous_thread,
            resolver=None,
        )
    except ReplayConflictError as exc:
        # Scope validation above must not be bypassed.  The sole exception is
        # an in-memory changed-content replay: remap its trusted capture with
        # no prior projection so the shared durable inbox can quarantine the
        # source-key/raw-hash conflict under its transaction.
        projection_conflict = exc
        mapped = ingest_text_inbound(
            adapter=verified.adapter,
            envelope=verified.envelope,
            binding=verified.binding,
            event_id=event_id or inbox_event_id,
            previous_thread=None,
            resolver=None,
        )
    resolver_for_submission = resolver
    if projection_conflict is not None:
        # ``receive_inbound_message`` is also responsible for recovering a
        # durable RECEIVED event.  Do not let an already-rejected projection
        # reach that recovery path: for a new/RECEIVED same-hash capture this
        # raises inside the outer transaction and rolls back the attempted
        # insert or status transition.  A different raw capture is returned
        # as a durable CONFLICT before ``resolve`` is called, so its evidence
        # and quarantine still commit.
        class RejectProjectionContinuation:
            def resolve(self, message: object) -> CaseView:
                raise projection_conflict

        resolver_for_submission = RejectProjectionContinuation()  # type: ignore[assignment]
    # ``tenant_transaction`` must be the outer transaction.  Its nested
    # savepoint would only RELEASE and cannot make a provider ACK safe.
    with db.tenant_transaction(conn, verified.adapter.tenant_id):
        receipt = receive_inbound_message(
            conn,
            resolver=resolver_for_submission,
            message=mapped.capture.message,
            inbox_event_id=inbox_event_id,
            connector_account_id=verified.connector_account_id,
            environment=verified.adapter.environment,
            producer=verified.adapter.producer,
            raw_hash=mapped.capture.raw_hash,
            raw_payload=mapped.capture.raw_payload,
            processed_at=processed_at,
        )
    if receipt.outcome == "CONFLICT":
        return VerifiedIngressResult(receipt, mapped, None, False)
    if projection_conflict is not None:
        # The durable inbox can only compare its capture hash.  A changed
        # message text or binding may retain that hash, yet still conflict
        # with the known conversation projection.  Preserve that formal
        # mapping rejection rather than turning it into a durable duplicate
        # response (and ACK).  Different raw content has already returned
        # above through the shared inbox conflict/quarantine path.
        raise projection_conflict

    # The shared inbox has either committed this source event or proven it is
    # the same durable event.  Only now may the transport response be sent.
    acknowledge(receipt)
    return VerifiedIngressResult(receipt, mapped, receipt.continuation, True)
