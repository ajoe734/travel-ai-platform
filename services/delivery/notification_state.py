"""從已驗證、依 aggregate sequence 排序的事件重建通知，不執行 I/O。"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

Event = Mapping[str, object]


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected non-empty text")
    return value


@dataclass(frozen=True)
class NotificationState:
    tenant_id: str
    notification_id: str
    transaction_id: str
    voucher_ref: str
    required: bool
    attempts: dict[str, str]
    receipts: dict[str, tuple[str, str]]
    read: bool

    @property
    def status(self) -> str:
        if "DELIVERED" in self.attempts.values():
            return "DELIVERED"
        return next(reversed(self.attempts.values()), "PENDING")

    @property
    def requirement_met(self) -> bool:
        return not self.required or self.status == "DELIVERED"

    @property
    def next_action(self) -> str:
        return {
            "PENDING": "SEND_NOTIFICATION",
            "UNKNOWN": "RECONCILE",
            "ACCEPTED": "WAIT",
            "FAILED": "RESEND_NOTIFICATION",
            "DELIVERED": "NONE",
        }[self.status]


# 同一次嘗試的確定結果優先於受理與未知，送達證據永遠保留。
_PRIORITY = ("UNKNOWN", "ACCEPTED", "FAILED", "DELIVERED")


def project_notification(
    events: Iterable[Event], *, tenant_id: str, notification_id: str
) -> NotificationState:
    scope = (_text(tenant_id), _text(notification_id))
    attempts: dict[str, str] = {}
    receipts: dict[str, tuple[str, str]] = {}
    result = None
    read = False
    for event in events:
        if (event.get("tenant_id"), event.get("notification_id")) != scope:
            raise ValueError("notification scope mismatch")
        kind = _text(event.get("event_type"))
        if kind == "RESULT":
            required = event.get("required")
            if not isinstance(required, bool):
                raise ValueError("missing delivery policy")
            snapshot = (_text(event.get("transaction_id")), _text(event.get("voucher_ref")), required)
            if result is not None and result != snapshot:
                raise ValueError("conflicting original result")
            result = snapshot
            continue
        if result is None:
            raise ValueError("missing original result")
        if kind == "READ":
            read = True
            continue
        attempt = _text(event.get("attempt_id"))
        if kind == "DISPATCH":
            if attempt in attempts:
                continue
            if "DELIVERED" in attempts.values() or next(reversed(attempts.values()), "FAILED") != "FAILED":
                raise ValueError("dispatch not allowed")
            attempts[attempt] = "UNKNOWN"
            continue
        if kind not in _PRIORITY or attempt not in attempts:
            raise ValueError("unexpected receipt")
        receipt = _text(event.get("receipt_id"))
        if receipt in receipts:
            if receipts[receipt] != (attempt, kind):
                raise ValueError("conflicting receipt")
            continue
        receipts[receipt] = (attempt, kind)
        attempts[attempt] = max(attempts[attempt], kind, key=_PRIORITY.index)

    if result is None:
        raise ValueError("missing original result")
    return NotificationState(*scope, *result, attempts, receipts, read)
