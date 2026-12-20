"""通知補送的唯讀判定。正式呼叫端只經 replay_notification 取得結果。"""

from dataclasses import dataclass
from typing import Any

# 既有政策及提醒寫入端使用相同串流識別及歷史檢查。
from services.delivery.dispatch_policy import _history as _history, _stream_id as _stream_id, dispatch_denial
from services.delivery.notification_state import NotificationState


@dataclass(frozen=True)
class ResendTarget:
    tenant_id: str
    notification_id: str
    transaction_id: str
    voucher_ref: str
    subject_id: str
    channel_id: str
    purpose: str
    source: tuple[str, str, str]
    failed_attempt_id: str


@dataclass(frozen=True)
class ResendDecision:
    action: str
    reason: str
    target: ResendTarget | None = None
    evidence: tuple[str, ...] = ()


def _decide_resend(conn: Any, state: NotificationState, results: list[dict],
                   sources: dict[str, tuple[str, str, str]], unresolved: bool) -> ResendDecision:
    if state.status != "FAILED":
        return ResendDecision(state.next_action, state.status)
    if unresolved:
        return ResendDecision("RECONCILE", "UNRESOLVED_RECEIPT")
    evidence: list[str] = []

    def hold(reason: str) -> ResendDecision:
        return ResendDecision("REVIEW_ALTERNATIVE", reason, evidence=tuple(evidence))

    route = results[0].get("route")
    if not isinstance(route, dict) or any(row.get("route") != route for row in results):
        return hold("MISSING_OR_CONFLICTING_ROUTE")
    attempt = next(reversed(state.attempts))
    source = sources[attempt]
    if any(value != source for value in sources.values()):
        return hold("CHANNEL_CHANGED")
    tenant = state.tenant_id
    reason = dispatch_denial(conn, tenant=tenant, notification_id=state.notification_id,
                             transaction_id=state.transaction_id, route=route,
                             source=source, evidence=evidence)
    if reason:
        return hold(reason)
    subject, channel, purpose = (route[k] for k in ("subject_id", "channel_id", "purpose"))
    target = ResendTarget(tenant, state.notification_id, state.transaction_id, state.voucher_ref,
                          subject, channel, purpose, source, attempt)
    return ResendDecision("RESEND_NOTIFICATION", "VERIFIED_FAILURE", target, tuple(evidence))
