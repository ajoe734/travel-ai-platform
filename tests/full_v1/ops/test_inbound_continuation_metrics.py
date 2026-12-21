"""以正式文字入口驗證接續觀測，模擬驗簽、連線及 ACK。"""
import logging
from dataclasses import replace

import pytest

from connectors.messaging.text import ReplayConflictError
from services.conversations.identity_resolution import CaseView, IdentityResolver
from tests.full_v1.delivery.test_verified_ingress import (
    CASE, TENANT, ObservableConnection, Verifier, receive, resolver, uid, verified,
)

LOGGER = "services.ops.inbound_continuation_metrics"


@pytest.fixture
def records(caplog):
    caplog.set_level(logging.INFO, logger="services.ops")
    return lambda name=LOGGER: [r.msg for r in caplog.records if r.name == name]


def test_created_with_and_without_continuation(records):
    for index, lookup in enumerate((resolver(), IdentityResolver(lambda _: None, lambda *_: None))):
        event = verified(source=f"source-{index}", raw={"audio": "private", "email": "private"})
        result = receive(Verifier(event, []), resolver_instance=lookup, acknowledge=lambda _: None)
        assert result.receipt.outcome == "CREATED"
        assert isinstance(result.continuation, CaseView) if index == 0 else result.continuation is None

    assert records("services.ops.inbound_metrics") == [
        {"event": "verified_text_inbound", "tenant_id": TENANT, "outcome": "CREATED"},
    ] * 2
    assert records() == [
        {"event": "verified_text_continuation", "tenant_id": TENANT, "outcome": outcome}
        for outcome in ("CONTINUED", "NOT_CONTINUED")
    ]
