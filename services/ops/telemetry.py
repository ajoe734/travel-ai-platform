"""UCV-12 遙測：把既有觀測日誌與唯讀量測轉為 OTel 相容結構，並判定 canary 告警。

不自行連線匯出。部署端以 TelemetryHandler(export).attach() 接上收集器。
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
import logging
import re
from typing import Any
from uuid import uuid4

import psycopg

from db.repository.ops_repository import recovery_backlog
from services.ops.delivery_metrics import (
    DeliveryMetrics,
    _require_tenant_transaction,
    measure_delivery_metrics,
)
from services.ops.identity_metrics import IdentityLinkMetrics, measure_identity_link_metrics
from services.ops.logging import structured_operation_log
from services.ops.operation_metrics import OperationMetrics, measure_operation_metrics
from services.ops.reconciliation_metrics import ReconciliationMetrics, measure_reconciliation
from services.ops.transfer_metrics import TransferMetrics, measure_transfer_metrics

OTEL_ATTRIBUTE_PREFIX = "travel."
_SPAN_NAME = re.compile(r"[a-z][a-z0-9_.-]*")
_trace: ContextVar[tuple[str, str] | None] = ContextVar("ops_trace", default=None)
_span_logger = logging.getLogger("services.ops.request_trace")


def _to_unix_nano(instant: datetime) -> int:
    if instant.utcoffset() is None:
        raise ValueError("時間戳記必須包含時區")
    delta = instant.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _attributes(values: Mapping[str, Any]) -> dict[str, Any]:
    return {f"{OTEL_ATTRIBUTE_PREFIX}{key}": value for key, value in structured_operation_log(**values).items()}


def otel_log_record(values: Mapping[str, Any], *, severity_text: str = "INFO",
                    observed_at: datetime | None = None) -> dict[str, Any]:
    """欄位一律再經 structured_operation_log 白名單。trace 取自目前請求。"""
    trace_id, span_id = _trace.get() or (None, None)
    return {
        "event_name": values["event"],
        "severity_text": severity_text,
        "time_unix_nano": _to_unix_nano(observed_at or datetime.now(timezone.utc)),
        "trace_id": trace_id,
        "span_id": span_id,
        "attributes": _attributes(values),
    }


@contextmanager
def request_span(name: str, *, trace_id: str):
    """量測一次請求。呼叫端把結果欄位放進回傳的 dict，結束時才輸出 span。

    trace_id 沿用回應標頭 X-Trace-Id 的 UUID，期間的日誌共用同一 trace。
    """
    values: dict[str, Any] = {}
    trace, span, started = trace_id.replace("-", ""), uuid4().hex[:16], datetime.now(timezone.utc)
    token = _trace.set((trace, span))
    status = "ERROR"
    try:
        yield values
        status = values.pop("status", "OK")
    finally:
        _trace.reset(token)
        try:
            if _SPAN_NAME.fullmatch(name):
                _span_logger.info({
                    "name": name, "trace_id": trace, "span_id": span, "status_code": status,
                    "start_time_unix_nano": _to_unix_nano(started),
                    "end_time_unix_nano": max(_to_unix_nano(started), _to_unix_nano(datetime.now(timezone.utc))),
                    "attributes": _attributes(values),
                })
        except Exception:
            # 觀測失敗不改變已完成的回應。
            pass


@dataclass(frozen=True)
class DualReplyAnomalyMetrics:
    """偵測 AI 在非 AI_ACTIVE 租約回覆，或同一 owner_epoch 同時出現 AI 與真人回覆。"""

    ai_reply_non_ai_lease: int = 0
    same_epoch_ai_and_human_replies: int = 0

    @property
    def total_anomalies(self) -> int:
        return self.ai_reply_non_ai_lease + self.same_epoch_ai_and_human_replies


def detect_dual_reply_anomalies(
    conn: psycopg.Connection, *, tenant_id: str
) -> DualReplyAnomalyMetrics:
    """在既有 app_role tenant_transaction 內唯讀查核異常回覆，不修改資料。"""
    _require_tenant_transaction(conn, tenant_id)
    non_ai = conn.execute(
        """
        SELECT count(*)
        FROM conversation_event e
        LEFT JOIN reply_lease l
          ON l.tenant_id = e.tenant_id
         AND l.thread_id = e.thread_id
         AND (e.envelope->>'owner_epoch') ~ '^[0-9]+$'
         AND l.owner_epoch = (e.envelope->>'owner_epoch')::bigint
        WHERE e.tenant_id = %s
          AND e.event_type = 'AI_RESPONSE'
          AND (l.state IS NULL OR l.state <> 'AI_ACTIVE')
        """,
        (tenant_id,),
    ).fetchone()[0]
    same_epoch = conn.execute(
        """
        SELECT count(*)
        FROM (
            SELECT thread_id, (envelope->>'owner_epoch')::bigint AS epoch
            FROM conversation_event
            WHERE tenant_id = %s
              AND event_type IN ('AI_RESPONSE', 'HUMAN_RESPONSE')
              AND (envelope->>'owner_epoch') ~ '^[0-9]+$'
            GROUP BY thread_id, (envelope->>'owner_epoch')::bigint
            HAVING count(DISTINCT event_type) > 1
        ) dual
        """,
        (tenant_id,),
    ).fetchone()[0]
    return DualReplyAnomalyMetrics(
        ai_reply_non_ai_lease=int(non_ai),
        same_epoch_ai_and_human_replies=int(same_epoch),
    )


@dataclass(frozen=True)
class RuntimeTelemetryCounters:
    """單一觀測窗口內由執行期日誌彙總的次數，不含識別碼或原文。"""

    inbound_created: int = 0
    inbound_duplicates: int = 0
    inbound_continued: int = 0
    inbound_not_continued: int = 0
    stale_epoch_fenced: int = 0
    human_handling_fenced: int = 0
    stale_version_fenced: int = 0
    cross_tenant_rejections: int = 0
    scope_denied: int = 0

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{item.name} 須為非負整數")


_COUNTED = {
    ("verified_text_inbound", "CREATED"): "inbound_created",
    ("verified_text_inbound", "DUPLICATE"): "inbound_duplicates",
    ("verified_text_continuation", "CONTINUED"): "inbound_continued",
    ("verified_text_continuation", "NOT_CONTINUED"): "inbound_not_continued",
    ("ai_reply_fence", "STALE_OWNER_EPOCH"): "stale_epoch_fenced",
    ("ai_reply_fence", "HUMAN_HANDLING"): "human_handling_fenced",
    ("ai_reply_fence", "STALE_VERSION"): "stale_version_fenced",
    ("scope_rejection", "CROSS_TENANT_REFERENCE_REJECTED"): "cross_tenant_rejections",
    ("scope_rejection", "SCOPE_DENIED"): "scope_denied",
}


class TelemetryHandler(logging.Handler):
    """接上既有觀測 logger，依租戶計數，並把紀錄以 OTel 相容結構交給 export。

    只涵蓋本程序，重啟即歸零。多副本須由收集器彙總，計數不可當作耐久稽核。
    """

    LOGGERS = (
        "services.ops.inbound_metrics",
        "services.ops.inbound_continuation_metrics",
        "services.ops.reply_fence_metrics",
        "services.ops.cross_tenant_metrics",
        "services.ops.operation_metrics",
        "services.ops.canary",
        "services.ops.request_trace",
    )

    def __init__(self, export: Callable[[dict[str, Any]], None] | None = None) -> None:
        super().__init__(logging.INFO)
        self._export = export
        self._counts: dict[str, Counter[str]] = {}
        self.export_failures = 0

    def attach(self) -> TelemetryHandler:
        for name in self.LOGGERS:
            logger = logging.getLogger(name)
            logger.setLevel(logging.INFO)
            logger.addHandler(self)
        return self

    def close(self) -> None:
        for name in self.LOGGERS:
            logging.getLogger(name).removeHandler(self)
        super().close()

    def emit(self, record: logging.LogRecord) -> None:
        values = record.msg
        if not isinstance(values, dict):
            return
        counter = _COUNTED.get((values.get("event"), values.get("outcome")))
        if counter:
            self._counts.setdefault(values["tenant_id"], Counter())[counter] += 1
        if self._export is None:
            return
        try:
            self._export(values if "start_time_unix_nano" in values else otel_log_record(values))
        except Exception:
            # 收集器中斷不影響業務路徑，但要看得出觀測有缺口。
            self.export_failures += 1

    def drain(self, tenant_id: str) -> RuntimeTelemetryCounters:
        """取走該租戶自上次讀取後的計數，作為下一個觀測窗口的起點。"""
        with self.lock:
            return RuntimeTelemetryCounters(**self._counts.pop(tenant_id, {}))


@dataclass(frozen=True)
class TenantTelemetrySnapshot:
    """單一租戶在某一觀測時點的完整 UCV-12 遙測快照。"""

    tenant_id: str
    observed_at: datetime
    identity: IdentityLinkMetrics = field(default_factory=IdentityLinkMetrics)
    transfers: TransferMetrics = field(default_factory=TransferMetrics)
    delivery: DeliveryMetrics = field(default_factory=DeliveryMetrics)
    operations: OperationMetrics = field(default_factory=lambda: OperationMetrics(0, 0, 0, 0))
    reconciliations: tuple[ReconciliationMetrics, ...] = ()
    dual_reply: DualReplyAnomalyMetrics = field(default_factory=DualReplyAnomalyMetrics)
    runtime: RuntimeTelemetryCounters = field(default_factory=RuntimeTelemetryCounters)


def collect_tenant_telemetry(
    conn: psycopg.Connection,
    *,
    tenant_id: str,
    now: datetime,
    task_ids: Iterable[str],
    runtime: RuntimeTelemetryCounters,
) -> TenantTelemetrySnapshot:
    """在既有 tenant_transaction 內唯讀彙整。

    task_ids 是要核對重複派送的觀測範圍。未結任務一律由復原責任清單補入，
    呼叫端漏列時仍會量到 UNKNOWN 等待。
    """
    _require_tenant_transaction(conn, tenant_id)
    observed_at = now.astimezone(timezone.utc)
    backlog = [str(row["task_id"]) for row in recovery_backlog(conn, tenant_id=tenant_id)]
    tasks = list(dict.fromkeys([*map(str, task_ids), *backlog]))
    waits = (measure_reconciliation(conn, tenant_id=tenant_id, task_id=task, now=observed_at) for task in tasks)
    return TenantTelemetrySnapshot(
        tenant_id=tenant_id,
        observed_at=observed_at,
        identity=measure_identity_link_metrics(conn, tenant_id=tenant_id),
        transfers=measure_transfer_metrics(conn, tenant_id=tenant_id),
        delivery=measure_delivery_metrics(conn, tenant_id=tenant_id),
        operations=measure_operation_metrics(conn, tenant_id=tenant_id, task_ids=tasks),
        reconciliations=tuple(wait for wait in waits if wait is not None),
        dual_reply=detect_dual_reply_anomalies(conn, tenant_id=tenant_id),
        runtime=runtime,
    )


def _metric_point(
    name: str,
    unit: str,
    value: int | float,
    time_unix_nano: int,
    tenant_id: str,
    **labels: str,
) -> dict[str, Any]:
    attrs: dict[str, Any] = {f"{OTEL_ATTRIBUTE_PREFIX}tenant_id": tenant_id}
    for key, val in labels.items():
        attrs[f"{OTEL_ATTRIBUTE_PREFIX}{key}"] = val
    return {
        "name": name,
        "unit": unit,
        "value": value,
        "time_unix_nano": time_unix_nano,
        "attributes": attrs,
    }


def to_otel_metrics(snapshot: TenantTelemetrySnapshot) -> list[dict[str, Any]]:
    """將快照轉為 OTLP 相容低基數 metric points，涵蓋全部 8 項 UCV-12 指標家族。"""
    ts = _to_unix_nano(snapshot.observed_at)
    tid = snapshot.tenant_id
    points: list[dict[str, Any]] = []

    # 1. 身分驗證與跨渠道接續
    for status, value in (
        ("unverified", snapshot.identity.unverified_identity_links),
        ("verified", snapshot.identity.verified_identity_links),
        ("revoked", snapshot.identity.revoked_identity_links),
        ("unreadable", snapshot.identity.unreadable_identity_links),
    ):
        points.append(_metric_point("travel.identity_links", "{link}", value, ts, tid, status=status))
    for outcome, value in (
        ("CONTINUED", snapshot.runtime.inbound_continued),
        ("NOT_CONTINUED", snapshot.runtime.inbound_not_continued),
    ):
        points.append(_metric_point("travel.inbound.continuation", "{event}", value, ts, tid, outcome=outcome))

    # 2. 重送與通知補送
    for outcome, value in (
        ("CREATED", snapshot.runtime.inbound_created),
        ("DUPLICATE", snapshot.runtime.inbound_duplicates),
    ):
        points.append(_metric_point("travel.inbound.events", "{event}", value, ts, tid, outcome=outcome))
    for kind, value in (
        ("initial", snapshot.delivery.initial_dispatches),
        ("resend", snapshot.delivery.resends),
    ):
        points.append(_metric_point("travel.delivery.dispatches", "{dispatch}", value, ts, tid, kind=kind))

    # 3. 晚到攔截與雙回覆異常
    for outcome, value in (
        ("STALE_OWNER_EPOCH", snapshot.runtime.stale_epoch_fenced),
        ("HUMAN_HANDLING", snapshot.runtime.human_handling_fenced),
        ("STALE_VERSION", snapshot.runtime.stale_version_fenced),
    ):
        points.append(_metric_point("travel.reply_fence.rejections", "{rejection}", value, ts, tid, outcome=outcome))
    for kind, value in (
        ("ai_reply_non_ai_lease", snapshot.dual_reply.ai_reply_non_ai_lease),
        ("same_epoch_ai_and_human", snapshot.dual_reply.same_epoch_ai_and_human_replies),
    ):
        points.append(_metric_point("travel.reply.dual_reply_anomalies", "{anomaly}", value, ts, tid, kind=kind))

    # 4. 人工轉接
    for status, value in (
        ("requested", snapshot.transfers.requested_transfers),
        ("ringing", snapshot.transfers.ringing_transfers),
        ("failed", snapshot.transfers.failed_transfers),
        ("connected", snapshot.transfers.connected_transfers),
        ("insufficient_evidence", snapshot.transfers.insufficient_evidence_transfers),
        ("unreadable", snapshot.transfers.unreadable_transfers),
    ):
        points.append(_metric_point("travel.voice.transfers", "{transfer}", value, ts, tid, status=status))

    # 5. 重複操作派送
    for kind, value in (
        ("initial", snapshot.operations.initial_dispatches),
        ("additional", snapshot.operations.additional_dispatches),
        ("unavailable", snapshot.operations.unavailable_tasks),
        ("without_dispatch", snapshot.operations.tasks_without_dispatch),
    ):
        points.append(_metric_point("travel.operations.dispatches", "{dispatch}", value, ts, tid, kind=kind))

    # 6. 跨店拒絕
    points.append(
        _metric_point(
            "travel.security.cross_tenant_rejections",
            "{rejection}",
            snapshot.runtime.cross_tenant_rejections,
            ts,
            tid,
        )
    )
    points.append(_metric_point("travel.security.scope_denied", "{rejection}", snapshot.runtime.scope_denied, ts, tid))

    # 7. UNKNOWN 等待時間與數量
    open_waits = [m.open_wait_seconds for m in snapshot.reconciliations if m.open_wait_seconds is not None]
    resolved_count = sum(len(m.resolved) for m in snapshot.reconciliations)
    points.append(_metric_point("travel.reconciliation.unknown_open_count", "{task}", len(open_waits), ts, tid))
    points.append(_metric_point("travel.reconciliation.unknown_resolved_count", "{resolution}", resolved_count, ts, tid))
    # 尚無觀察的任務沒有等待可量，其餘無法判讀的列須另外揭露。
    unreadable = sum(m.unreadable_reason not in (None, "missing_observations") for m in snapshot.reconciliations)
    points.append(_metric_point("travel.reconciliation.unreadable_count", "{task}", unreadable, ts, tid))
    if open_waits:
        points.append(
            _metric_point(
                "travel.reconciliation.unknown_open_max_wait_seconds",
                "s",
                max(open_waits),
                ts,
                tid,
            )
        )

    # 8. 投遞延遲（無有效樣本時不填 0.0，避免違反 V1-AT-048）
    points.append(
        _metric_point("travel.delivery.valid_samples", "{sample}", snapshot.delivery.valid_delivery_samples, ts, tid)
    )
    avg_latency = snapshot.delivery.average_delivery_latency_seconds
    if avg_latency is not None:
        points.append(_metric_point("travel.delivery.latency_avg_seconds", "s", avg_latency, ts, tid))
    avg_delay = snapshot.delivery.average_receipt_observation_delay_seconds
    if avg_delay is not None:
        points.append(
            _metric_point("travel.delivery.observation_delay_avg_seconds", "s", avg_delay, ts, tid)
        )

    return points


@dataclass(frozen=True)
class AlertThresholds:
    """預設從嚴的 canary 告警門檻。"""

    max_unknown_wait_seconds: float = 300.0
    max_stale_epoch_fenced: int = 0
    max_stuck_publications: int = 0


@dataclass(frozen=True)
class CanaryAlert:
    """可定位責任邊界與是否停寫的告警紀錄。"""

    code: str
    severity: str
    stop_rollout: bool
    owner_domain: str
    tenant_id: str
    observed_value: int | float
    threshold: int | float
    otel_log: dict[str, Any]


def evaluate_canary_alerts(
    snapshot: TenantTelemetrySnapshot,
    *,
    thresholds: AlertThresholds = AlertThresholds(),
    operational_alerts: Mapping[str, list[dict[str, Any]]] | None = None,
) -> tuple[CanaryAlert, ...]:
    """判定 canary 停止條件與責任域；所有輸出皆經去識別化處理。"""
    alerts: list[CanaryAlert] = []

    def emit(
        code: str,
        severity: str,
        stop_rollout: bool,
        owner_domain: str,
        observed: int | float,
        threshold: int | float,
    ) -> None:
        log = otel_log_record(
            dict(event=f"canary.alert.{code.lower()}", tenant_id=snapshot.tenant_id, outcome=code),
            severity_text="ERROR" if severity == "CRITICAL" else "WARN",
            observed_at=snapshot.observed_at,
        )
        alerts.append(
            CanaryAlert(
                code=code,
                severity=severity,
                stop_rollout=stop_rollout,
                owner_domain=owner_domain,
                tenant_id=snapshot.tenant_id,
                observed_value=observed,
                threshold=threshold,
                otel_log=log,
            )
        )

    if snapshot.dual_reply.total_anomalies > 0:
        emit(
            "DUAL_REPLY_DETECTED",
            "CRITICAL",
            True,
            "conversation_ownership",
            snapshot.dual_reply.total_anomalies,
            0,
        )
    if snapshot.runtime.cross_tenant_rejections > 0:
        emit(
            "CROSS_TENANT_REJECTION",
            "CRITICAL",
            True,
            "tenant_isolation_boundary",
            snapshot.runtime.cross_tenant_rejections,
            0,
        )
    if snapshot.operations.additional_dispatches > 0:
        emit(
            "DUPLICATE_OPERATION_DISPATCH",
            "CRITICAL",
            True,
            "execution_idempotency",
            snapshot.operations.additional_dispatches,
            0,
        )
    open_waits = [m.open_wait_seconds for m in snapshot.reconciliations if m.open_wait_seconds is not None]
    if open_waits and max(open_waits) >= thresholds.max_unknown_wait_seconds:
        emit(
            "UNKNOWN_OPERATION_OVERDUE",
            "CRITICAL",
            True,
            "reconciliation_ops",
            max(open_waits),
            thresholds.max_unknown_wait_seconds,
        )
    if snapshot.runtime.stale_epoch_fenced > thresholds.max_stale_epoch_fenced:
        emit(
            "STALE_OWNER_EPOCH_FENCED",
            "WARNING",
            False,
            "conversation_ownership",
            snapshot.runtime.stale_epoch_fenced,
            thresholds.max_stale_epoch_fenced,
        )

    if snapshot.runtime.scope_denied > 0:
        emit("SCOPE_DENIED", "WARNING", False, "tenant_isolation_boundary", snapshot.runtime.scope_denied, 0)

    if operational_alerts is not None:
        overdue = len(operational_alerts.get("overdue_reconciliation") or ())
        if overdue > 0:
            emit("OVERDUE_RECONCILIATION", "CRITICAL", True, "reconciliation_ops", overdue, 0)
        inbox_exc = len(operational_alerts.get("inbox_exceptions") or ())
        if inbox_exc > 0:
            emit("INBOX_EXCEPTION", "CRITICAL", True, "ingress_projection", inbox_exc, 0)
        expired_lease = len(operational_alerts.get("expired_execution_lease") or ())
        if expired_lease > 0:
            emit("EXPIRED_EXECUTION_LEASE", "CRITICAL", True, "reconciliation_ops", expired_lease, 0)
        stuck_pub = len(operational_alerts.get("stuck_publications") or ())
        if stuck_pub > thresholds.max_stuck_publications:
            emit(
                "STUCK_PUBLICATION",
                "WARNING",
                False,
                "publication_delivery",
                stuck_pub,
                thresholds.max_stuck_publications,
            )

    return tuple(alerts)
