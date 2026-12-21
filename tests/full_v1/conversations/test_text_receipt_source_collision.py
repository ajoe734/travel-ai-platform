"""來源五元鍵不可跨入站、投遞與 READ 收據重用。"""
from __future__ import annotations

from copy import deepcopy

import pytest

from connectors.messaging import ReplayConflictError, TextChannelAdapter, default_text_capabilities

from test_text_read_replay import (
    REPLY,
    TENANT,
    adapter,
    apply,
    receipt,
    setup,
)


@pytest.mark.parametrize("source", ["delivery-1", "in-1"])
def test_read_rejects_source_key_already_owned_by_thread_event(source: str):
    channel, binding, thread = setup()
    delivered = apply(
        channel,
        binding,
        thread,
        receipt(channel, source="delivery-1", kind="DELIVERED"),
        event=410,
    )
    before = deepcopy(delivered.thread)

    with pytest.raises(ReplayConflictError) as exc_info:
        apply(
            channel,
            binding,
            delivered.thread,
            receipt(channel, source=source, kind="READ"),
            event=411,
        )

    assert exc_info.value.source_event_id == source
    assert delivered.thread == before
    assert not any(event["event_type"] == "READ" for event in delivered.thread["events"])


def test_delivery_rejects_source_key_already_owned_by_known_read_receipt():
    channel, binding, thread = setup()
    delivered = apply(
        channel,
        binding,
        thread,
        receipt(channel, source="delivery-1", kind="DELIVERED"),
        event=410,
    )
    read = receipt(channel, source="read-1", kind="READ")
    confirmed = apply(channel, binding, delivered.thread, read, event=411)
    key = (TENANT, channel.account_id, "MOCK", channel.producer, "read-1")
    before = deepcopy(delivered.thread)

    with pytest.raises(ReplayConflictError) as exc_info:
        apply(
            channel,
            binding,
            delivered.thread,
            receipt(channel, source="read-1", kind="DELIVERED", attempt=2),
            event=412,
            known_read_receipts={key: confirmed.read_replay},
        )

    assert exc_info.value.source_event_id == "read-1"
    assert delivered.thread == before
    assert all(event["event_id"] != REPLY or event["event_type"] == "HUMAN_RESPONSE" for event in before["events"])


def test_different_producer_source_key_can_confirm_and_replay_read():
    channel, binding, thread = setup()
    delivered = apply(
        channel,
        binding,
        thread,
        receipt(channel, source="delivery-1", kind="DELIVERED"),
        event=410,
    )
    other_producer = TextChannelAdapter(
        tenant_id=TENANT,
        account_id=channel.account_id,
        environment="MOCK",
        channel_type="WEB",
        producer="web-adapter-secondary",
        capabilities=default_text_capabilities("WEB"),
    )
    read = receipt(
        other_producer,
        source="read-1",
        kind="READ",
        producer=other_producer.producer,
    )
    confirmed = apply(other_producer, binding, delivered.thread, read, event=411)
    key = (TENANT, other_producer.account_id, "MOCK", other_producer.producer, "read-1")

    duplicate = apply(
        other_producer,
        binding,
        delivered.thread,
        deepcopy(read),
        event=412,
        known_read_receipts={key: confirmed.read_replay},
    )

    assert confirmed.read_evidence.status == "CONFIRMED"
    assert duplicate.outcome == "DUPLICATE"
    assert duplicate.thread == delivered.thread
