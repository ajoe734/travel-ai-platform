"""正式文字入口，模擬可信驗簽結果、資料庫連線與供應商 ACK。"""
import logging
from dataclasses import replace

import pytest

from connectors.messaging.text import ReplayConflictError
from tests.full_v1.delivery.test_verified_ingress import (
    TENANT, ObservableConnection, Verifier, receive, verified,
)

LOGGER = "services.ops.inbound_metrics"


@pytest.fixture
def records(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    return lambda: [r.msg for r in caplog.records if r.name == LOGGER]


def test_replay_counts_attempts_without_provider_fields(records):
    conn = ObservableConnection()
    verifier = Verifier(verified(raw={"email": "synthetic@example.invalid", "token": "private"}), [])
    acks = []
    for outcome in ("CREATED", "DUPLICATE", "DUPLICATE"):
        result = receive(verifier, conn=conn, acknowledge=lambda r: acks.append(r.outcome))
        assert result.acknowledged and result.receipt.outcome == outcome
    assert acks == ["CREATED", "DUPLICATE", "DUPLICATE"]
    assert len(conn.events) == len(conn.inbox) == 1
    assert records() == [
        {"event": "verified_text_inbound", "tenant_id": TENANT, "outcome": outcome}
        for outcome in acks
    ]


def test_rejections_and_failed_commit_do_not_count_or_ack(records):
    conn = ObservableConnection()
    acks = []

    def ack(receipt):
        acks.append(receipt.outcome)

    with pytest.raises(ValueError, match="signature"):
        receive(Verifier(ValueError("invalid signature"), []), conn=conn, acknowledge=ack)
    assert not conn.calls
    base = verified()
    with pytest.raises(RuntimeError, match="commit failed"):
        receive(Verifier(base, []), conn=ObservableConnection(fail_commit=True), acknowledge=ack)
    assert records() == acks == []

    first = receive(Verifier(base, []), conn=conn, acknowledge=ack)
    changed = replace(base, envelope=replace(base.envelope, text="不同文字"))
    with pytest.raises(ReplayConflictError):
        receive(Verifier(changed, []), conn=conn, acknowledge=ack,
                previous_thread=first.mapped.thread, inbox_event_id="inbox-2")
    conflict = receive(Verifier(verified(raw={"provider_event": "changed"}), []),
                       conn=conn, acknowledge=ack, inbox_event_id="inbox-3")
    assert conflict.receipt.outcome == "CONFLICT" and not conflict.acknowledged
    assert "QUARANTINE" in conn.calls
    assert [r["outcome"] for r in records()] == acks == ["CREATED"]


def test_lost_ack_keeps_observation_and_retry_counts_once(records):
    conn = ObservableConnection()
    verifier = Verifier(verified(), [])

    def lost_ack(receipt):
        assert conn.calls[-1] == "COMMIT"
        assert [r["outcome"] for r in records()] == [receipt.outcome] == ["CREATED"]
        raise ConnectionError("lost ACK")

    with pytest.raises(ConnectionError, match="lost ACK"):
        receive(verifier, conn=conn, acknowledge=lost_ack)
    retry = receive(verifier, conn=conn, acknowledge=lambda r: None)
    assert retry.acknowledged and retry.continuation is None
    assert [r["outcome"] for r in records()] == ["CREATED", "DUPLICATE"]


@pytest.mark.parametrize("target", ["structured_operation_log", "_logger.info"])
def test_broken_metrics_preserve_commit_ack_and_ack_errors(monkeypatch, target):
    conn = ObservableConnection()
    verifier = Verifier(verified(), [])
    attempts = []
    acks = []

    def broken(*args, **kwargs):
        attempts.append(conn.calls[-1])
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr(f"{LOGGER}.{target}", broken)

    def ack(receipt):
        acks.append(receipt.outcome)
        if receipt.outcome == "DUPLICATE":
            raise ConnectionError("ACK failed")

    assert receive(verifier, conn=conn, acknowledge=ack).acknowledged
    with pytest.raises(ConnectionError, match="ACK failed"):
        receive(verifier, conn=conn, acknowledge=ack)
    assert attempts == ["COMMIT", "COMMIT"]
    assert acks == ["CREATED", "DUPLICATE"]
    assert len(conn.events) == len(conn.inbox) == 1
