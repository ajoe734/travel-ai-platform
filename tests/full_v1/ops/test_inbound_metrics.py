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
