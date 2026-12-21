"""Shared ingress regressions that exercise the formal receiver, not a transport flag."""
from __future__ import annotations

from uuid import UUID

import pytest

from services.conversations.identity_resolution import IdentityResolver, Message, Subject
from services.conversations.ingress import ChannelAccount, NormalizedInbound, receive_verified_inbound
from services.conversations.inbound import InboundReceipt, _canonical_hash, receive_inbound_message


def uid(value: int) -> str:
    return str(UUID(int=value))


class _Adapter:
    """One synthetic TEXT/VOICE adapter; only the receiver decides ACK order."""

    def __init__(self, *, channel: str, tenant_id: str, actor_id: str):
        self.channel, self.tenant_id, self.actor_id = channel, tenant_id, actor_id
        self.acks: list[str] = []

    def verify_signature(self, raw_event):
        if raw_event != {"provider": "verified"}:
            raise PermissionError("signature")
        return raw_event

    def normalize_event(self, _verified):
        message = Message(Subject(self.tenant_id, self.channel, "subject"), "provider-event",
                          uid(30), "traveler", "message", None)
        payload = {"source": {"channel": self.channel}, "retention": "METADATA_ONLY",
                   "receipt": {"tenant_id": self.tenant_id, "channel": self.channel,
                               "subject_id": "subject", "source_event_id": "provider-event",
                               "conversation_id": uid(30), "case_id": None}}
        return NormalizedInbound(message, payload, _canonical_hash(payload),
                                 "2026-12-21T09:00:00Z", "2026-12-21T09:01:00Z")

    def resolve_channel_account(self, _normalized):
        return ChannelAccount(self.tenant_id, None, "MOCK", f"ingress-{self.channel}", self.actor_id)

    def persist_inbound(self, conn, *, normalized, account, resolver, inbox_event_id):
        return receive_inbound_message(
            conn, resolver=resolver, message=normalized.message, inbox_event_id=inbox_event_id,
            connector_account_id=account.connector_account_id, environment=account.environment,
            producer=account.producer, raw_hash=normalized.raw_hash,
            raw_payload=normalized.raw_payload, processed_at=normalized.received_at,
        )

    def acknowledge_provider(self, receipt):
        self.acks.append(receipt.outcome)


def test_shared_receiver_rejects_untrusted_transport_before_adapter_persistence():
    adapter = _Adapter(channel="VOICE", tenant_id=uid(1), actor_id=uid(2))
    with pytest.raises(PermissionError, match="signature"):
        receive_verified_inbound(None, adapter=adapter, raw_event={"provider": "forged"},
                                 resolver=IdentityResolver(lambda _: None, lambda *_: None),
                                 inbox_event_id=uid(3))
    assert adapter.acks == []


@pytest.mark.parametrize("change", [
    {}, {"content_ref": " "}, {"purpose": ""}, {"content_hash": "not-a-hash"},
    {"content_hash": "A" * 64}, {"retention": "BOGUS"},
])
def test_shared_receiver_checks_media_even_when_capture_and_hash_agree(change):
    from dataclasses import replace
    from tests.full_v1.delivery.test_verified_ingress import ObservableConnection, resolver, SharedAdapter

    class AudioAdapter(SharedAdapter):
        def normalize_event(self, verified):
            data = super().normalize_event(verified)
            media = dict(content_ref="mock:audio", content_hash="a" * 64, purpose="TRANSCRIPT",
                         retention="METADATA_ONLY") | change
            capture = dict(data.raw_payload, media=[media])
            return replace(data, raw_payload=capture, raw_hash=_canonical_hash(capture),
                           media_references=(media,))

    adapter = AudioAdapter(channel="VOICE")

    def receive():
        return receive_verified_inbound(ObservableConnection(), adapter=adapter, raw_event={"untrusted": True},
                                        resolver=resolver(), inbox_event_id=uid(76))

    if change:
        with pytest.raises(ValueError, match="invalid metadata"):
            receive()
        assert adapter.calls == ["verify", "normalize", "account"]
    else:
        assert receive().outcome == "CREATED"
        assert adapter.calls[-2:] == ["persist", "ack:CREATED"]
