"""合成金流及訊息，無外部 I/O。"""

from ..types import Pending, SideEffect, Succeeded
from .account import MockAccount
from .operations import OperationMock, positive, rejected


class PaymentMock(OperationMock):
    def __init__(self, account: MockAccount):
        super().__init__(
            account,
            "PAYMENT",
            {
                "payment.capture": ("order_id", "amount_minor", "currency", "route"),
                "refund.create": ("order_id", "payment_id", "amount_minor"),
            },
            {},
        )
        self._payments = {}

    def capture(self, tenant_id, key, order_id, amount_minor, currency, route, now, *, lost=False):
        positive(amount_minor)
        if not all(value.strip() for value in (order_id, currency, route)):
            raise ValueError("missing payment details")
        payload = dict(order_id=order_id, amount_minor=amount_minor, currency=currency, route=route)

        def apply(ref):
            self._payments[ref] = {**payload, "remaining": amount_minor}
            return Succeeded(ref, payload, (ref + ":captured",), now)

        return self._dispatch(tenant_id, "payment.capture", key, payload, now, apply, lost)

    def refund(self, tenant_id, key, order_id, payment_id, amount_minor, now, *, lost=False):
        positive(amount_minor)
        payload = dict(order_id=order_id, payment_id=payment_id, amount_minor=amount_minor)

        def apply(ref):
            payment = self._payments.get(payment_id)
            if not payment or order_id != payment["order_id"]:
                return rejected("PAYMENT_MISMATCH", ref, now)
            if amount_minor > payment["remaining"]:
                return rejected("REFUND_EXCEEDED", ref, now)
            payment["remaining"] -= amount_minor
            data = dict(payload, route=payment["route"], currency=payment["currency"])
            return Succeeded(ref, data, (ref + ":refunded",), now)

        return self._dispatch(tenant_id, "refund.create", key, payload, now, apply, lost)


class MessagingMock(OperationMock):
    CHANNELS = ("telephone", "web_voice", "audio_message", "text_message")

    def __init__(self, account: MockAccount, inbound: dict[tuple[str, str], str]):
        writes = {channel + ".send": ("recipient", "content") for channel in self.CHANNELS}
        writes.update({channel + ".transfer": ("call_id", "destination") for channel in self.CHANNELS})
        super().__init__(
            account,
            "COMMUNICATION",
            writes,
            {channel + ".read": ("content",) for channel in self.CHANNELS},
            tuple(writes),
            unsupported=("audio_message.transfer", "text_message.transfer"),
        )
        self._inbound = dict(inbound)

    def read(self, tenant_id, channel, message_id, now):
        self._check_scope(tenant_id, message_id)
        self.ensure_capability(channel + ".read", SideEffect.READ)
        ref = self.account.reference(channel + ".read", message_id)
        return Succeeded(ref, self._inbound[channel, message_id], (ref + ":received",), now)

    def send(self, tenant_id, key, channel, recipient, content, now, *, lost=False):
        payload = dict(recipient=recipient, content=content)
        return self._submit(tenant_id, key, channel + ".send", payload, now, lost)

    def transfer(self, tenant_id, key, channel, call_id, destination, now, *, lost=False):
        payload = dict(call_id=call_id, destination=destination)
        return self._submit(tenant_id, key, channel + ".transfer", payload, now, lost)

    def _submit(self, tenant_id, key, operation, payload, now, lost):
        if not all(value.strip() for value in payload.values()):
            raise ValueError("missing channel details")

        def apply(ref):
            return Pending(ref, ref, "WAITING_RECEIPT", (ref + ":accepted",), now)

        return self._dispatch(tenant_id, operation, key, payload, now, apply, lost)

    def receipt(self, tenant_id, operation, key, delivered: bool, now):
        """合成渠道回執，與送出請求分開。"""
        self._check_scope(tenant_id, key)
        if type(delivered) is not bool:
            raise ValueError("explicit receipt required")
        with self._lock:
            pending = self._source[operation, key]
            if not isinstance(pending, Pending):
                raise ValueError("already resolved")
            ref = pending.external_reference
            state = "TRANSFERRED" if operation.endswith(".transfer") else "DELIVERED"
            self._source[operation, key] = (
                Succeeded(ref, state, (ref + ":" + state,), now)
                if delivered
                else rejected("NOT_DELIVERED", ref, now)
            )
