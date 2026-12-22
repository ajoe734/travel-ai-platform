"""預設關閉的分租戶／分渠道放量開關與回退前查核閘門。"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from services.ops.logging import structured_operation_log

CANARY_MODES = frozenset({"DISABLED", "ENABLED", "STOPPED"})
CANARY_ENVIRONMENTS = frozenset({"TEST", "SANDBOX", "PRODUCTION"})
CANARY_ACTION_KINDS = frozenset({"MUTATION", "READ", "RECONCILE"})
CANARY_CHANNELS = frozenset({"LINE", "WEB", "EMAIL", "VOICE", "DIRECT"})


def _valid_identifier(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip()


@dataclass(frozen=True)
class ChannelFlag:
    """單一 (tenant_id, channel) 的不可變開關設定。預設關閉且啟用須滿足單一 owner。"""

    tenant_id: str
    channel: str
    environment: str
    mode: str = "DISABLED"
    single_owner: bool = True
    policy_version: str = "v1"

    def __post_init__(self) -> None:
        if not _valid_identifier(self.tenant_id) or not _valid_identifier(self.policy_version):
            raise ValueError("tenant_id 與 policy_version 須為無首尾空白的非空字串")
        if type(self.channel) is not str or self.channel not in CANARY_CHANNELS:
            raise ValueError(f"channel 須為受支援代碼：{sorted(CANARY_CHANNELS)}")
        if type(self.environment) is not str or self.environment not in CANARY_ENVIRONMENTS:
            raise ValueError(f"environment 須為：{sorted(CANARY_ENVIRONMENTS)}")
        if type(self.mode) is not str or self.mode not in CANARY_MODES:
            raise ValueError(f"mode 須為：{sorted(CANARY_MODES)}")
        if type(self.single_owner) is not bool:
            raise ValueError("single_owner 須為布林值")
        if self.mode == "ENABLED" and self.single_owner is not True:
            raise ValueError("啟用 canary 前必須確認單一 owner")


@dataclass(frozen=True)
class CanaryDecision:
    """單次開關判定結果與去識別化結構日誌。"""

    allowed: bool
    mode: str
    reason: str
    policy_version: str | None
    log: dict[str, Any]


@dataclass(frozen=True)
class RollbackAssessment:
    """回退前查核結果：區分可回退、阻擋與必須向前修復。"""

    tenant_id: str
    channel: str
    action: str
    blockers: tuple[str, ...]

    @property
    def can_rollback(self) -> bool:
        return self.action == "ROLLBACK_READY" and not self.blockers


def assess_rollback_readiness(
    *,
    tenant_id: str,
    channel: str,
    mode: str | None,
    pending_count: int | None,
    unknown_count: int | None,
    in_flight_count: int | None,
    schema_compatible: bool | None,
    external_committed: bool | None,
) -> RollbackAssessment:
    """回退前必須停寫、排空並核實 schema 相容與外部成交狀態（fail-closed）。"""
    if not _valid_identifier(tenant_id) or type(channel) is not str or channel not in CANARY_CHANNELS:
        return RollbackAssessment(
            tenant_id=tenant_id if isinstance(tenant_id, str) else "",
            channel=channel if isinstance(channel, str) else "",
            action="BLOCKED",
            blockers=("INVALID_SCOPE",),
        )

    blockers: list[str] = []
    if mode != "STOPPED":
        blockers.append("MUTATIONS_NOT_STOPPED")
    for name, value in (
        ("pending", pending_count),
        ("unknown", unknown_count),
        ("in_flight", in_flight_count),
    ):
        if value is None:
            blockers.append(f"MISSING_{name.upper()}")
        elif type(value) is not int or value < 0:
            blockers.append(f"INVALID_{name.upper()}")
        elif value > 0:
            blockers.append(f"{name.upper()}_ACTIVE")
    for name, value in (
        ("schema_compatible", schema_compatible),
        ("external_committed", external_committed),
    ):
        if type(value) is not bool:
            blockers.append(f"MISSING_{name.upper()}")

    if blockers:
        return RollbackAssessment(
            tenant_id=tenant_id,
            channel=channel,
            action="BLOCKED",
            blockers=tuple(blockers),
        )

    forward_reasons: list[str] = []
    if schema_compatible is False:
        forward_reasons.append("SCHEMA_INCOMPATIBLE")
    if external_committed is True:
        forward_reasons.append("EXTERNAL_COMMITTED")
    if forward_reasons:
        return RollbackAssessment(
            tenant_id=tenant_id,
            channel=channel,
            action="FORWARD_FIX_REQUIRED",
            blockers=tuple(forward_reasons),
        )
    return RollbackAssessment(
        tenant_id=tenant_id,
        channel=channel,
        action="ROLLBACK_READY",
        blockers=(),
    )


class CanaryRegistry:
    """不可變的分租戶／分渠道開關登錄表；未登錄一律視為預設關閉。"""

    def __init__(self, flags: Iterable[ChannelFlag] = ()) -> None:
        stored: dict[tuple[str, str], ChannelFlag] = {}
        for flag in flags:
            if not isinstance(flag, ChannelFlag):
                raise TypeError("flags 元素須為 ChannelFlag")
            key = (flag.tenant_id, flag.channel)
            if key in stored:
                raise ValueError(f"重複的 (tenant_id, channel) 開關設定：{key}")
            stored[key] = flag
        self._flags = stored

    def get(self, tenant_id: str, channel: str) -> ChannelFlag | None:
        return self._flags.get((tenant_id, channel))

    def _log(
        self,
        *,
        tenant_id: str,
        environment: str,
        outcome: str,
        thread_id: str | None = None,
        case_id: str | None = None,
        channel_session_id: str | None = None,
        event_id: str | None = None,
        owner_epoch: int | None = None,
        operation_ref: str | None = None,
    ) -> dict[str, Any]:
        return structured_operation_log(
            tenant_id=tenant_id,
            environment=environment,
            event="canary.flag",
            outcome=outcome,
            thread_id=thread_id,
            case_id=case_id,
            channel_session_id=channel_session_id,
            event_id=event_id,
            owner_epoch=owner_epoch,
            operation_ref=operation_ref,
        )

    def evaluate(
        self,
        tenant_id: str,
        channel: str,
        *,
        environment: str,
        action_kind: str = "MUTATION",
        thread_id: str | None = None,
        case_id: str | None = None,
        channel_session_id: str | None = None,
        event_id: str | None = None,
        owner_epoch: int | None = None,
        operation_ref: str | None = None,
    ) -> CanaryDecision:
        def decision(allowed: bool, mode: str, reason: str, policy_version: str | None) -> CanaryDecision:
            return CanaryDecision(
                allowed=allowed,
                mode=mode,
                reason=reason,
                policy_version=policy_version,
                log=self._log(
                    tenant_id=tenant_id,
                    environment=environment,
                    outcome=reason,
                    thread_id=thread_id,
                    case_id=case_id,
                    channel_session_id=channel_session_id,
                    event_id=event_id,
                    owner_epoch=owner_epoch,
                    operation_ref=operation_ref,
                ),
            )

        if (
            not _valid_identifier(tenant_id)
            or type(channel) is not str
            or channel not in CANARY_CHANNELS
            or type(environment) is not str
            or environment not in CANARY_ENVIRONMENTS
            or type(action_kind) is not str
            or action_kind not in CANARY_ACTION_KINDS
        ):
            return decision(False, "DISABLED", "INVALID_SCOPE", None)

        flag = self._flags.get((tenant_id, channel))
        if flag is None:
            return decision(False, "DISABLED", "DEFAULT_DISABLED", None)
        if flag.environment != environment:
            return decision(False, flag.mode, "ENVIRONMENT_MISMATCH", flag.policy_version)
        if flag.mode == "ENABLED":
            if flag.single_owner is not True:
                return decision(False, flag.mode, "SINGLE_OWNER_REQUIRED", flag.policy_version)
            return decision(True, flag.mode, "ENABLED", flag.policy_version)
        if flag.mode == "STOPPED":
            if action_kind == "MUTATION":
                return decision(False, flag.mode, "MUTATIONS_STOPPED", flag.policy_version)
            reason = "READ_ONLY_ALLOWED" if action_kind == "READ" else "RECONCILE_ALLOWED"
            return decision(True, flag.mode, reason, flag.policy_version)
        # DISABLED：關閉一般讀寫，但保留既有操作的查核路徑（RECONCILE）。
        if action_kind == "RECONCILE":
            return decision(True, flag.mode, "RECONCILE_ALLOWED", flag.policy_version)
        return decision(False, flag.mode, "CHANNEL_DISABLED", flag.policy_version)

    def is_enabled(self, tenant_id: str, channel: str, *, environment: str) -> bool:
        return self.evaluate(
            tenant_id, channel, environment=environment, action_kind="MUTATION"
        ).allowed

    def with_flag(self, flag: ChannelFlag) -> CanaryRegistry:
        if not isinstance(flag, ChannelFlag):
            raise TypeError("flag 須為 ChannelFlag")
        updated = dict(self._flags)
        updated[(flag.tenant_id, flag.channel)] = flag
        return CanaryRegistry(updated.values())

    def stop_mutations(self, tenant_id: str, channel: str, *, policy_version: str) -> CanaryRegistry:
        key = (tenant_id, channel)
        if key not in self._flags:
            raise KeyError(f"找不到開關設定：{key}")
        current = self._flags[key]
        return self.with_flag(replace(current, mode="STOPPED", policy_version=policy_version))

    def rollback(
        self,
        tenant_id: str,
        channel: str,
        *,
        assessment: RollbackAssessment,
        policy_version: str,
    ) -> CanaryRegistry:
        key = (tenant_id, channel)
        if key not in self._flags:
            raise KeyError(f"找不到開關設定：{key}")
        current = self._flags[key]
        if current.mode != "STOPPED":
            raise ValueError("回退前必須先停止新 mutation（mode=STOPPED）")
        if assessment.tenant_id != tenant_id or assessment.channel != channel:
            raise ValueError("RollbackAssessment 的 tenant_id／channel 與目標開關不符")
        if not assessment.can_rollback:
            raise ValueError(f"尚未符合回退條件：{assessment.action} {assessment.blockers}")
        return self.with_flag(replace(current, mode="DISABLED", policy_version=policy_version))
