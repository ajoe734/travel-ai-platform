"""應用層分租戶／分渠道 canary 閘門，不繞過授權與 RLS。"""
from __future__ import annotations

from collections.abc import Callable
import logging
from typing import TYPE_CHECKING

from services.ops.canary import CanaryDecision, CanaryRegistry
from services.ops.telemetry import observe_cross_tenant_rejection, otel_log_record

if TYPE_CHECKING:
    from services.application.http import AuthenticatedContext

CANARY_LOGGER = "services.ops.canary"
_logger = logging.getLogger(CANARY_LOGGER)


class CanaryBlockedError(PermissionError):
    """canary 開關阻擋請求時拋出，保留去識別化判定結果供 HTTP 層轉換。"""

    def __init__(self, decision: CanaryDecision) -> None:
        self.decision = decision
        super().__init__(decision.reason)


class CanaryGate:
    """逐次核對 tenant／channel／environment 開關與跨租戶範圍。"""

    def __init__(
        self,
        registry: CanaryRegistry | Callable[[], CanaryRegistry],
        *,
        environment: str,
    ) -> None:
        self._registry = registry
        self.environment = environment

    def _current_registry(self) -> CanaryRegistry:
        return self._registry() if callable(self._registry) else self._registry

    def check(
        self,
        context: AuthenticatedContext,
        *,
        channel: str,
        action_kind: str = "MUTATION",
        target_tenant_id: str | None = None,
        thread_id: str | None = None,
        case_id: str | None = None,
        channel_session_id: str | None = None,
        event_id: str | None = None,
        owner_epoch: int | None = None,
        operation_ref: str | None = None,
    ) -> CanaryDecision:
        if target_tenant_id is not None and target_tenant_id != context.tenant_id:
            observe_cross_tenant_rejection(
                context.tenant_id,
                outcome="CROSS_TENANT_SCOPE_DENIED",
                thread_id=thread_id,
                case_id=case_id,
                channel_session_id=channel_session_id,
                event_id=event_id,
                owner_epoch=owner_epoch,
                operation_ref=operation_ref,
            )
            raise PermissionError("cross-tenant canary scope denied")

        decision = self._current_registry().evaluate(
            context.tenant_id,
            channel,
            environment=self.environment,
            action_kind=action_kind,
            thread_id=thread_id,
            case_id=case_id,
            channel_session_id=channel_session_id,
            event_id=event_id,
            owner_epoch=owner_epoch,
            operation_ref=operation_ref,
        )
        try:
            _logger.info(
                otel_log_record(
                    event_name="canary.gate",
                    severity_text="INFO" if decision.allowed else "WARN",
                    **decision.log,
                )
            )
        except Exception:
            # 觀測失敗不可繞過開關判定或污染錯誤語意。
            pass
        if not decision.allowed:
            raise CanaryBlockedError(decision)
        return decision
