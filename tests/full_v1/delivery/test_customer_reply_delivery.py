"""Pure parsing checks; formal delivery authority is covered by app-role DB tests."""
from __future__ import annotations

import pytest

from services.conversations import delivery


class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _AttemptReader:
    """Repository-shaped receipt reader, without mocking authorization or I/O."""

    def __init__(self, row):
        self.row = row

    def execute(self, sql, args=()):
        assert "WHERE tenant_id=%s AND id=%s" in sql
        assert args == ("tenant", "attempt")
        return _Result(self.row)


def _payload():
    return {"text": "合成訊息"}


def _receipt_payload(*, reply_event_id="reply"):
    return {
        "reply_event_id": reply_event_id, "attempt_id": "attempt", "retry_key": "retry-key",
        "correlation_id": "correlation", "payload_hash": delivery._payload_hash(_payload()),
        "status": "DELIVERED", "occurred_at": "2026-12-21T10:00:01Z",
        "received_at": "2026-12-21T10:00:02Z",
    }


def test_attempt_id_replay_conflict_is_decided_before_delivery_boundary():
    row = ("CustomerReplyDelivery", "other-reply", "Conversation.DeliveryAttemptRecorded",
           _receipt_payload(reply_event_id="other-reply"))
    with pytest.raises(ValueError, match="delivery attempt replay conflict"):
        delivery._recorded_attempt(
            _AttemptReader(row), tenant_id="tenant", attempt_id="attempt", reply_event_id="reply",
            retry_key="retry-key", correlation_id="correlation", payload=_payload(),
        )


@pytest.mark.parametrize("status", ["READ", "SENT", "DELIVERED "])
def test_delivery_receipt_never_infers_read_or_unknown_status(status):
    with pytest.raises(ValueError, match="unsupported delivery receipt status"):
        delivery._validate_receipt(delivery.DeliveryReceipt(
            status, None, "mock-v1", "2026-12-21T10:00:01Z", "2026-12-21T10:00:02Z",
        ))


def test_delivery_receipt_requires_timezone_bearing_timestamps():
    with pytest.raises(ValueError, match="receipt occurred_at must include timezone"):
        delivery._validate_receipt(delivery.DeliveryReceipt(
            "DELIVERED", "provider-message", "mock-v1", "2026-12-21T10:00:01", "2026-12-21T10:00:02Z",
        ))


def test_psycopg_uuid_aggregate_matches_json_reply_id():
    from uuid import uuid4

    reply = uuid4()
    row = ("CustomerReplyDelivery", reply, "Conversation.DeliveryAttemptRecorded",
           _receipt_payload(reply_event_id=str(reply)))
    receipt = delivery._recorded_attempt(
        _AttemptReader(row), tenant_id="tenant", attempt_id="attempt", reply_event_id=str(reply),
        retry_key="retry-key", correlation_id="correlation", payload=_payload(),
    )
    assert receipt.status == "DELIVERED"
