"""預設關閉的分租戶、分渠道放量開關，以及回退前的未決操作核對。

開關只管新操作。讀取、租約控制與原鍵查核仍走既有授權，不因停寫中斷。
政策由部署端以不可變的 CanaryRegistry 整份替換，本模組不寫入資料庫。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
import logging

import psycopg

from db.repository.ops_repository import recovery_backlog
from services.delivery.receipt_replay import RECEIPT_SCHEMA
from services.ops.delivery_metrics import _require_tenant_transaction
from services.ops.logging import ENVIRONMENTS, structured_operation_log
from services.ops.retirement import count_blockers, is_identifier
from services.ops.transfer_metrics import measure_transfer_metrics

CANARY_MODES = frozenset({"DISABLED", "ENABLED", "STOPPED"})
# 與 0015 channel_conversation 的渠道約束一致。
CANARY_CHANNELS = frozenset({"LINE", "WEB", "EMAIL", "VOICE"})

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChannelFlag:
    """單一 (tenant_id, channel) 的設定。啟用前須由部署端確認單一 owner。"""

    tenant_id: str
    channel: str
    environment: str
    mode: str = "DISABLED"
    single_owner: bool = False
    policy_version: str = "v1"

    def __post_init__(self) -> None:
        if not is_identifier(self.tenant_id) or not is_identifier(self.policy_version):
            raise ValueError("tenant_id 與 policy_version 須為無首尾空白的非空字串")
        for name, allowed in (("channel", CANARY_CHANNELS), ("environment", ENVIRONMENTS),
                              ("mode", CANARY_MODES)):
            value = getattr(self, name)
            if type(value) is not str or value not in allowed:
                raise ValueError(f"{name} 須為：{sorted(allowed)}")
        if type(self.single_owner) is not bool:
            raise ValueError("single_owner 須為布林值")
        if self.mode == "ENABLED" and not self.single_owner:
            raise ValueError("啟用 canary 前必須確認單一 owner")


@dataclass(frozen=True)
class CanaryDecision:
    allowed: bool
    reason: str
    policy_version: str | None = None


@dataclass(frozen=True)
class UnresolvedOperations:
    """租戶內仍未決的操作數。任務沒有對話渠道欄位，不能據此宣稱單一渠道已排空。"""

    pending: int
    unknown: int
    in_flight: int


def measure_unresolved(conn: psycopg.Connection, *, tenant_id: str) -> UnresolvedOperations:
    """在既有 tenant_transaction 內唯讀計數。

    涵蓋復原責任清單、客戶回覆投遞、語音轉接，以及已收未投影（RECEIVED）的收件。
    通知回執由重播器直接讀取，會一直停在 RECEIVED，未決與否由責任清單的通知狀態計數。
    隔離與死信收件、進行中的通話、媒體處理及其他 outbox 事件不在此計數，須依手冊另查。
    """
    _require_tenant_transaction(conn, tenant_id)
    counts = dict(pending=0, unknown=0, in_flight=0)
    for row in recovery_backlog(conn, tenant_id=tenant_id):
        states = {row["status"], row["refund"], row["notification"]}
        if "UNKNOWN" in states:
            counts["unknown"] += 1
        elif states & {"WAITING", "PENDING", "QUEUED", "ACCEPTED"}:
            counts["pending"] += 1
        else:
            counts["in_flight"] += 1
    # 已開始但沒有紀錄，或結果 UNKNOWN 而未補查，都不能視為已送達或失敗。
    counts["unknown"] += conn.execute(
        """
        SELECT count(*) FROM outbox_event s
        LEFT JOIN outbox_event r ON r.tenant_id = s.tenant_id AND r.id = s.aggregate_id
             AND r.event_type = 'Conversation.DeliveryAttemptRecorded'
        WHERE s.tenant_id = %s AND s.event_type = 'Conversation.DeliveryAttemptStarted'
          AND (r.id IS NULL OR r.payload->>'status' = 'UNKNOWN')
          AND NOT EXISTS (
              SELECT FROM outbox_event d
              WHERE d.tenant_id = s.tenant_id
                AND d.event_type = 'Conversation.DeliveryAttemptReconciled'
                AND d.payload->>'attempt_id' = s.aggregate_id::text)
        """,
        (tenant_id,),
    ).fetchone()[0]
    counts["pending"] += conn.execute(
        """SELECT count(*) FROM outbox_event WHERE tenant_id = %s
           AND event_type = 'Conversation.CustomerReplyRequested' AND published_at IS NULL""",
        (tenant_id,),
    ).fetchone()[0]
    transfers = measure_transfer_metrics(conn, tenant_id=tenant_id)
    counts["pending"] += transfers.pending_transfers
    # 接通證據不足或無法判讀，都不能視為已有結果。
    counts["unknown"] += transfers.insufficient_evidence_transfers + transfers.unreadable_transfers
    counts["pending"] += conn.execute(
        """SELECT count(*) FROM inbox_event WHERE tenant_id = %s AND processing_status = 'RECEIVED'
           AND raw_payload->>'schema' IS DISTINCT FROM %s""",
        (tenant_id, RECEIPT_SCHEMA),
    ).fetchone()[0]
    return UnresolvedOperations(**counts)


@dataclass(frozen=True)
class RollbackAssessment:
    """BLOCKED 續查，FORWARD_FIX_REQUIRED 只能向前修復，ROLLBACK_READY 才可回退。"""

    flag: ChannelFlag
    action: str
    blockers: tuple[str, ...] = ()


def assess_rollback_readiness(
    flag: ChannelFlag, *, unresolved: UnresolvedOperations,
    schema_compatible: bool | None, external_committed: bool | None,
) -> RollbackAssessment:
    """先停寫並排空，再核對舊版相容與外部成交。缺證據一律阻塞。"""
    blockers = [] if flag.mode == "STOPPED" else ["MUTATIONS_NOT_STOPPED"]
    blockers += count_blockers(unresolved, ("pending", "unknown", "in_flight"))
    for name, value in (("SCHEMA_COMPATIBLE", schema_compatible), ("EXTERNAL_COMMITTED", external_committed)):
        if type(value) is not bool:
            blockers.append(f"MISSING_{name}")
    if blockers:
        return RollbackAssessment(flag, "BLOCKED", tuple(blockers))
    if not schema_compatible:
        blockers.append("SCHEMA_INCOMPATIBLE")
    if external_committed:
        blockers.append("EXTERNAL_COMMITTED")
    return RollbackAssessment(flag, "FORWARD_FIX_REQUIRED" if blockers else "ROLLBACK_READY", tuple(blockers))


class CanaryRegistry:
    """不可變登錄表。未登錄、環境不符、停用與停寫都不接受新操作。"""

    def __init__(self, flags: Iterable[ChannelFlag] = ()) -> None:
        self._flags: dict[tuple[str, str], ChannelFlag] = {}
        for flag in flags:
            key = flag.tenant_id, flag.channel
            if key in self._flags:
                raise ValueError(f"重複的 (tenant_id, channel) 開關設定：{key}")
            self._flags[key] = flag

    def flag(self, tenant_id: str, channel: str) -> ChannelFlag:
        return self._flags[tenant_id, channel]

    def evaluate(self, tenant_id: str, channel: str, *, environment: str) -> CanaryDecision:
        flag = self._flags.get((tenant_id, channel))
        if flag is None:
            return CanaryDecision(False, "DEFAULT_DISABLED")
        if flag.environment != environment:
            return CanaryDecision(False, "ENVIRONMENT_MISMATCH", flag.policy_version)
        reason = {"ENABLED": "ENABLED", "STOPPED": "MUTATIONS_STOPPED", "DISABLED": "CHANNEL_DISABLED"}[flag.mode]
        return CanaryDecision(flag.mode == "ENABLED", reason, flag.policy_version)

    def with_flag(self, flag: ChannelFlag) -> CanaryRegistry:
        return CanaryRegistry((self._flags | {(flag.tenant_id, flag.channel): flag}).values())

    def stop_mutations(self, tenant_id: str, channel: str, *, policy_version: str) -> CanaryRegistry:
        return self.with_flag(replace(self.flag(tenant_id, channel), mode="STOPPED", policy_version=policy_version))

    def rollback(self, assessment: RollbackAssessment, *, policy_version: str) -> CanaryRegistry:
        """只接受針對目前設定的判定。設定在判定後變更時須重新核對。"""
        flag = assessment.flag
        if self.flag(flag.tenant_id, flag.channel) != flag:
            raise ValueError("開關已變更，須重新判定")
        if assessment.action != "ROLLBACK_READY":
            raise ValueError(f"尚未符合回退條件：{assessment.action} {assessment.blockers}")
        return self.with_flag(replace(flag, mode="DISABLED", policy_version=policy_version))


def observe_decision(tenant_id: str, channel: str, environment: str, decision: CanaryDecision,
                     **correlation: object) -> None:
    """記錄放行與拒絕。只留關聯識別碼，不含訊息、收件人或模型內容。"""
    try:
        _logger.info(structured_operation_log(
            event="canary_gate", tenant_id=tenant_id, channel=channel, environment=environment,
            outcome=decision.reason, policy_version=decision.policy_version, **correlation))
    except Exception:
        # 觀測失敗不改變開關判定。
        return


class CanaryClosed(Exception):
    """開關關閉且本次操作確定未送出。不繼承 OSError，避免被當成來源讀取失敗而降為 UNKNOWN。"""

    code = "CAPABILITY_UNAVAILABLE"

    def __init__(self) -> None:
        super().__init__("此據點與渠道目前未開放新操作")


def canary_open(conn: psycopg.Connection, canary: Callable[[], CanaryRegistry] | None, *, tenant_id: str,
                environment: str, thread_id: str, session_id: str | None = None, account_id: str | None = None,
                **correlation: object) -> bool:
    """對話入口與語音閘道共用的新操作判定。

    每次都重讀登錄表。渠道取自本店資料列，不採信請求或 provider 自報。
    沒有設定登錄表時，只有 MOCK 測試組裝不設限。
    """
    if canary is None and environment == "MOCK":
        return True
    if session_id:
        row = conn.execute("SELECT channel FROM channel_session WHERE tenant_id=%s AND thread_id=%s AND id=%s",
                           (tenant_id, thread_id, session_id)).fetchone()
    else:
        row = conn.execute("SELECT channel FROM source_account WHERE tenant_id=%s AND id=%s",
                           (tenant_id, account_id)).fetchone()
    if row is None:
        raise PermissionError
    registry = canary() if canary else CanaryRegistry()
    decision = registry.evaluate(tenant_id, row[0], environment=environment)
    observe_decision(tenant_id, row[0], environment, decision,
                     thread_id=thread_id, channel_session_id=session_id, **correlation)
    return decision.allowed
