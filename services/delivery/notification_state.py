"""從已驗證、依 aggregate sequence 排序的事件重建通知，不執行 I/O。"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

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
    attempts: Mapping[str, str]
    receipts: Mapping[str, tuple[str, str]]
    read: bool

    @property
    def status(self) -> str:
        return _status(self.attempts)

    @property
    def requirement_met(self) -> bool:
        return not self.required or self.status == "DELIVERED"

    @property
    def next_action(self) -> str:
        return {
            "PENDING": "CHECK_INITIAL_POLICY",
            "UNKNOWN": "RECONCILE",
            "ACCEPTED": "WAIT",
            "FAILED": "CHECK_RESEND_POLICY",
            "DELIVERED": "NONE",
        }[self.status]


def _status(attempts: Mapping[str, str]) -> str:
    if "DELIVERED" in attempts.values():
        return "DELIVERED"
    return attempts[next(reversed(attempts))] if attempts else "PENDING"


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
        if any(key in event for key in ("transaction_id", "voucher_ref", "required")):
            raise ValueError("only RESULT may specify the original snapshot")
        if kind == "READ":
            read = True
            continue
        attempt = _text(event.get("attempt_id"))
        if kind == "DISPATCH":
            if attempt in attempts:
                continue
            if _status(attempts) not in ("PENDING", "FAILED"):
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
    return NotificationState(
        *scope, *result, MappingProxyType(attempts), MappingProxyType(receipts), read
    )


@dataclass(frozen=True)
class Reminder:
    tenant_id: str
    transaction_id: str
    purpose: str
    revision: int
    notification_id: str
    due_at: str


def current_reminder(
    events: Iterable[Event], *, tenant_id: str, transaction_id: str, purpose: str
) -> Reminder | None:
    """每個訂單用途僅保留最新正式版本的排程，取消版本也參與比較。"""
    scope = (_text(tenant_id), _text(transaction_id), _text(purpose))
    revisions: dict[int, Reminder | None] = {}
    identities: dict[str, int] = {}
    for event in events:
        if (event.get("tenant_id"), event.get("transaction_id"), event.get("purpose")) != scope:
            raise ValueError("reminder scope mismatch")
        revision = event.get("resource_revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("invalid order revision")
        kind = event.get("event_type")
        if kind == "CANCELLED":
            reminder = None
        elif kind in ("SCHEDULED", "RESCHEDULED"):
            identity = _text(event.get("notification_id"))
            if identities.setdefault(identity, revision) != revision:
                raise ValueError("cannot reuse previous notification")
            reminder = Reminder(*scope, revision, identity, _text(event.get("due_at")))
        else:
            raise ValueError("unexpected reminder event")
        if revisions.setdefault(revision, reminder) != reminder:
            raise ValueError("conflicting order revision")
    return revisions[max(revisions)] if revisions else None
