"""PostgreSQL coverage for verified text ingress commit, ACK, and replay boundaries.

This deliberately enters through ``receive_verified_text_inbound``.  It does
not replace the shared inbox transaction: every acknowledgement opens a fresh
application connection and proves that the committed inbox result is readable
before the acknowledgement leaves this process.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier, Lock
from uuid import uuid4

import pytest

from connectors.messaging import TextChannelAdapter, VerifiedInboundTextEnvelope, default_text_capabilities
from db.repository import db
from services.conversations.identity_resolution import CaseView, Subject
from services.conversations.ingress import VerifiedTextIngress, receive_verified_text_inbound
from services.conversations.text import TextThreadBinding


NOW = "2026-12-21T10:00:00Z"


@dataclass
class StaticVerifier:
    ingress: VerifiedTextIngress

    def verify_inbound(self, raw_event: object) -> VerifiedTextIngress:
        return self.ingress


class CountingResolver:
    """Read-only continuation resolver with a thread-safe call trace."""

    def __init__(self, tenant_id: str, case_id: str, account_id: str):
        self.subject = Subject(tenant_id, f"WEB:{account_id}:MOCK", "external-user")
        self.view = CaseView(tenant_id, case_id, "traveler-1", ("order-1",), ("work-1",))
        self.calls: list[str] = []
        self._lock = Lock()

    def resolve(self, message):
        assert message.subject == self.subject
        with self._lock:
            self.calls.append(message.source_event_id)
        return self.view


class RejectingResolver:
    def resolve(self, message):
        raise RuntimeError("continuation apply failed")


def _ingress(tenant_id: str, *, account_id: str | None = None, source: str = "source-1", raw=None):
    account_id = account_id or str(uuid4())
    case_id = str(uuid4())
    adapter = TextChannelAdapter(
        tenant_id=tenant_id,
        account_id=account_id,
        environment="MOCK",
        channel_type="WEB",
        producer="trusted-web",
        capabilities=default_text_capabilities("WEB"),
    )
    envelope = VerifiedInboundTextEnvelope(
        tenant_id=tenant_id,
        account_id=account_id,
        environment="MOCK",
        channel_type="WEB",
        producer="trusted-web",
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
        content_ref_id=str(uuid4()),
    )
    binding = TextThreadBinding(
        tenant_id=tenant_id,
        environment="MOCK",
        thread_id=str(uuid4()),
        conversation_id=str(uuid4()),
        session_id=str(uuid4()),
        actor_id=str(uuid4()),
        correlation_id=str(uuid4()),
        case_id=case_id,
    )
    return StaticVerifier(VerifiedTextIngress(adapter, envelope, binding, account_id)), case_id, account_id


def _ack_after_committed_read(app_database_url, tenant_id, source_event_id, acknowledgements):
    def acknowledge(receipt):
        # ACK is intentionally outside ingress's transaction.  A new session
        # must see the durable result, rather than relying on the sender's
        # transaction-local visibility.
        with db.connect(app_database_url) as reader:
            with db.tenant_transaction(reader, tenant_id):
                row = reader.execute(
                    """SELECT id::text, processing_status FROM inbox_event
                       WHERE tenant_id=%s AND producer='trusted-web' AND source_event_id=%s""",
                    (tenant_id, source_event_id),
                ).fetchone()
        assert row is not None and row[1] == "PROCESSED"
        acknowledgements.append(receipt.outcome)

    return acknowledge


def _receive(conn, verifier, resolver, *, inbox_event_id, acknowledge):
    return receive_verified_text_inbound(
        conn,
        verifier=verifier,
        raw_event={"opaque": "provider-body"},
        resolver=resolver,
        inbox_event_id=inbox_event_id,
        processed_at=NOW,
        acknowledge=acknowledge,
        event_id=str(uuid4()),
    )


def _inbox_rows(conn, tenant_id):
    with db.tenant_transaction(conn, tenant_id):
        return conn.execute(
            "SELECT id::text, raw_hash, processing_status FROM inbox_event WHERE tenant_id=%s ORDER BY id",
            (tenant_id,),
        ).fetchall()


def test_concurrent_same_verified_source_continues_once_and_ack_reads_committed_result(
    conn, app_database_url, tenant_a,
):
    verifier, case_id, account_id = _ingress(tenant_a)
    resolver = CountingResolver(tenant_a, case_id, account_id)
    event_ids = [str(uuid4()), str(uuid4())]
    acknowledgements: list[str] = []
    barrier = Barrier(2)

    def submit(event_id):
        with db.connect(app_database_url) as worker:
            barrier.wait(timeout=10)
            return _receive(
                worker,
                verifier,
                resolver,
                inbox_event_id=event_id,
                acknowledge=_ack_after_committed_read(app_database_url, tenant_a, "source-1", acknowledgements),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit, event_id) for event_id in event_ids]
        results = [future.result(timeout=20) for future in futures]

    assert sorted(result.receipt.outcome for result in results) == ["CREATED", "DUPLICATE"]
    assert sum(result.continuation is not None for result in results) == 1
    assert resolver.calls == ["source-1"]
    assert sorted(acknowledgements) == ["CREATED", "DUPLICATE"]
    rows = _inbox_rows(conn, tenant_a)
    assert len(rows) == 1 and rows[0][2] == "PROCESSED"


def test_apply_failure_rolls_back_formal_submission_and_never_acknowledges(conn, app_database_url, tenant_a):
    verifier, _, _ = _ingress(tenant_a)
    acknowledgements: list[str] = []
    event_id = str(uuid4())

    with pytest.raises(RuntimeError, match="continuation apply failed"):
        _receive(
            conn,
            verifier,
            RejectingResolver(),
            inbox_event_id=event_id,
            acknowledge=lambda receipt: acknowledgements.append(receipt.outcome),
        )

    assert acknowledgements == []
    # A different real connection proves rollback left no retry-looking row.
    with db.connect(app_database_url) as reader:
        with db.tenant_transaction(reader, tenant_a):
            assert reader.execute(
                "SELECT id FROM inbox_event WHERE tenant_id=%s AND id=%s", (tenant_a, event_id)
            ).fetchone() is None


def test_ack_loss_reopens_connection_reacks_durable_duplicate_without_second_continuation(
    app_database_url, tenant_a,
):
    verifier, case_id, account_id = _ingress(tenant_a)
    resolver = CountingResolver(tenant_a, case_id, account_id)
    first_event_id, retry_event_id = str(uuid4()), str(uuid4())
    acknowledgements: list[str] = []

    def lost_ack(receipt):
        _ack_after_committed_read(app_database_url, tenant_a, "source-1", acknowledgements)(receipt)
        raise ConnectionError("provider ACK timed out")

    with db.connect(app_database_url) as first:
        with pytest.raises(ConnectionError, match="ACK timed out"):
            _receive(first, verifier, resolver, inbox_event_id=first_event_id, acknowledge=lost_ack)

    # Simulate reconnect: the original process connection was closed before
    # the transport retried the same verified source envelope.
    with db.connect(app_database_url) as retry:
        result = _receive(
            retry,
            verifier,
            resolver,
            inbox_event_id=retry_event_id,
            acknowledge=_ack_after_committed_read(app_database_url, tenant_a, "source-1", acknowledgements),
        )

    assert result.receipt.outcome == "DUPLICATE" and result.continuation is None
    assert resolver.calls == ["source-1"]
    assert acknowledgements == ["CREATED", "DUPLICATE"]


def test_changed_same_key_keeps_conflict_evidence_without_ack_or_overwrite(conn, app_database_url, tenant_a):
    first_verifier, case_id, account_id = _ingress(tenant_a, source="same-source", raw={"body": "original"})
    changed_verifier, _, _ = _ingress(
        tenant_a, account_id=account_id, source="same-source", raw={"body": "changed"},
    )
    resolver = CountingResolver(tenant_a, case_id, account_id)
    acknowledgements: list[str] = []
    first_id, conflict_id = str(uuid4()), str(uuid4())
    first = _receive(
        conn,
        first_verifier,
        resolver,
        inbox_event_id=first_id,
        acknowledge=_ack_after_committed_read(app_database_url, tenant_a, "same-source", acknowledgements),
    )
    conflict = _receive(
        conn,
        changed_verifier,
        resolver,
        inbox_event_id=conflict_id,
        acknowledge=lambda receipt: acknowledgements.append(receipt.outcome),
    )

    assert first.receipt.outcome == "CREATED"
    assert conflict.receipt.outcome == "CONFLICT" and not conflict.acknowledged
    assert acknowledgements == ["CREATED"] and resolver.calls == ["same-source"]
    with db.tenant_transaction(conn, tenant_a):
        stored = conn.execute(
            "SELECT id::text, raw_hash, processing_status FROM inbox_event WHERE tenant_id=%s", (tenant_a,)
        ).fetchall()
        evidence = conn.execute(
            "SELECT id::text, inbox_event_id::text, conflicting_hash FROM inbox_event_conflict WHERE tenant_id=%s",
            (tenant_a,),
        ).fetchall()
    assert stored == [(first_id, first.mapped.capture.raw_hash, "QUARANTINED")]
    assert evidence == [(conflict_id, first_id, conflict.mapped.capture.raw_hash)]


def test_same_source_isolated_by_tenant_and_each_ack_reads_its_own_commit(
    conn, app_database_url, tenant_a, tenant_b,
):
    acknowledgements: list[str] = []
    for tenant_id in (tenant_a, tenant_b):
        verifier, case_id, account_id = _ingress(tenant_id, source="shared-source", raw={"body": "same"})
        event_id = str(uuid4())
        result = _receive(
            conn,
            verifier,
            CountingResolver(tenant_id, case_id, account_id),
            inbox_event_id=event_id,
            acknowledge=_ack_after_committed_read(app_database_url, tenant_id, "shared-source", acknowledgements),
        )
        assert result.receipt.outcome == "CREATED"
        assert _inbox_rows(conn, tenant_id) == [(event_id, result.mapped.capture.raw_hash, "PROCESSED")]
    assert acknowledgements == ["CREATED", "CREATED"]
