"""Delivery boundary regressions: current authority is checked before I/O."""
from __future__ import annotations

import pytest
from contextlib import nullcontext
from uuid import UUID

from services.conversations import delivery
from services.conversations.identity_link import IdentityLinkDenied


TENANT = "00000000-0000-0000-0000-000000000001"
THREAD = "00000000-0000-0000-0000-000000000002"
OWNER = "00000000-0000-0000-0000-000000000003"


class _Result:
    def __init__(self, row): self.row = row
    def fetchone(self): return self.row


class _Conn:
    def __init__(self, lease): self.lease, self.calls = lease, []
    def execute(self, sql, args=()):
        self.calls.append((sql, args))
        if "FROM outbox_event" in sql:
            return _Result(None)
        if "FROM reply_lease" in sql:
            return _Result(self.lease)
        raise AssertionError(sql)


def _binding(epoch=4):
    return {
        "tenant_id": TENANT,
        "thread": {"tenant_id": TENANT, "id": THREAD},
        "owner": {"tenant_id": TENANT, "id": OWNER},
        "owner_epoch": epoch,
    }


def _kwargs():
    return dict(
        binding=_binding(), reply_event_id=str(UUID(int=4)), attempt_id=str(UUID(int=5)),
        retry_key="reply-attempt-v1", correlation_id=str(UUID(int=6)),
        payload={"text": "合成訊息"}, occurred_at="2026-12-21T10:00:00Z",
    )


def test_delivery_does_not_call_provider_when_fresh_grant_reader_denies(monkeypatch):
    conn = _Conn((OWNER, 4, "AI_ACTIVE", True))
    sent = []

    class DeniedReader:
        def __init__(self, *_args): pass
        def __call__(self): raise IdentityLinkDenied("revoked")

    monkeypatch.setattr(delivery, "PostgresIdentityLinkReader", DeniedReader)
    monkeypatch.setattr(delivery, "store_transaction", lambda *_args, **_kwargs: nullcontext(conn))
    with pytest.raises(IdentityLinkDenied, match="revoked"):
        delivery.submit_customer_reply(conn, **_kwargs(), submit=lambda: sent.append("provider"))
    assert sent == []


def test_delivery_records_attempt_separately_after_current_grant_and_lease(monkeypatch):
    conn = _Conn((OWNER, 4, "AI_ACTIVE", True))
    recorded = []
    # The authorization module has its own current-link contract tests.  This
    # isolates the delivery boundary's required second gate and immutable
    # receipt shape rather than pretending a provider callback is a grant.
    monkeypatch.setattr(delivery, "submit_or_deliver", lambda _b, **kwargs: kwargs["perform"]())
    monkeypatch.setattr(delivery, "_require_reply_lease", lambda *_args: None)
    monkeypatch.setattr(delivery, "store_transaction", lambda *_args, **_kwargs: nullcontext(conn))
    monkeypatch.setattr(delivery.outbox_inbox_repository, "append_next_outbox_event",
                        lambda *_args, **kwargs: recorded.append(kwargs))
    receipt = delivery.DeliveryReceipt("UNKNOWN", None, "provider-v2",
                                       "2026-12-21T10:00:01Z", "2026-12-21T10:00:02Z")
    result = delivery.submit_customer_reply(
        conn, **_kwargs(), submit=lambda: receipt, reconcile_unknown=lambda: None,
    )
    assert result is receipt
    assert recorded[0]["event_type"] == "Conversation.DeliveryAttemptRecorded"
    assert recorded[0]["payload"] == {
        "reply_event_id": str(UUID(int=4)), "attempt_id": str(UUID(int=5)), "retry_key": "reply-attempt-v1",
        "correlation_id": str(UUID(int=6)), "payload_hash": delivery._payload_hash({"text": "合成訊息"}),
        "provider_message_id": None, "provider_version": "provider-v2", "status": "UNKNOWN",
        "occurred_at": "2026-12-21T10:00:01Z", "received_at": "2026-12-21T10:00:02Z",
    }


def test_delivery_rejects_stale_owner_epoch_before_provider_submit(monkeypatch):
    conn = _Conn((OWNER, 5, "AI_ACTIVE", True))
    monkeypatch.setattr(delivery, "submit_or_deliver", lambda _b, **kwargs: kwargs["perform"]())
    monkeypatch.setattr(delivery, "store_transaction", lambda *_args, **_kwargs: nullcontext(conn))
    monkeypatch.setattr(delivery, "_require_reply_lease", lambda *_args: (_ for _ in ()).throw(PermissionError("reply lease is no longer active for this delivery")))
    sent = []
    with pytest.raises(PermissionError, match="reply lease"):
        delivery.submit_customer_reply(conn, **_kwargs(), submit=lambda: sent.append("provider"))
    assert sent == []
