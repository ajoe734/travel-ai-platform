"""受控渠道組裝。只接受伺服器目錄選出的帳號與對應的 verifier。"""
from collections.abc import Callable
from dataclasses import dataclass

from connectors.messaging import RawWebhookRequest, SignedTextWebhookVerifier
from services.conversations.ingress import ChannelAccount, receive_verified_text_inbound


@dataclass(frozen=True)
class SignedTextRoute:
    account: ChannelAccount
    channel: str
    verifier: SignedTextWebhookVerifier
    identity_ids: Callable
    acknowledge_provider: Callable

    def receive(self, conn, *, thread, provider, payload, signature, timestamp, now, resolver, inbox_id,
                retain_until=None):
        prefix = {"LINE": "Line", "EMAIL": "Email", "WEB": "Webhook"}[self.channel]
        headers = {f"X-{prefix}-Signature": signature}
        if timestamp:
            headers[f"X-{prefix}-Timestamp"] = timestamp
        request = RawWebhookRequest(self.channel, provider, headers, payload.encode("utf-8"), now)
        route = self

        class BoundVerifier:
            def verify_inbound(self, raw):
                verified = route.verifier.verify_inbound(raw)
                adapter = verified.adapter
                if (verified.binding.thread_id != thread or adapter.channel_type != route.channel
                        or ChannelAccount(adapter.tenant_id, adapter.account_id, adapter.environment,
                                          adapter.producer, verified.binding.actor_id) != route.account):
                    raise PermissionError
                return verified

        return receive_verified_text_inbound(
            conn, verifier=BoundVerifier(), raw_event=request, resolver=resolver,
            inbox_event_id=inbox_id, processed_at=now, acknowledge=self.acknowledge_provider,
            retain_until=retain_until,
        ).receipt


@dataclass(frozen=True)
class KnowledgeRoute:
    """正式 RegisteredRetrieval 與同一 StoreSession 的已授權回覆生成器。"""
    connector: object
    predicate: str
    judge_evidence: Callable
    response: Callable
