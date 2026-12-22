"""UCV-12 OTel 相容遙測、跨店拒絕觀測、雙回覆異常偵測與告警判定。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import re
from typing import Any

import psycopg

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
CROSS_TENANT_LOGGER = "services.ops.cross_tenant_metrics"
CROSS_TENANT_OUTCOMES = frozenset({
    "CROSS_TENANT_REFERENCE_REJECTED",
    "CROSS_TENANT_SCOPE_DENIED",
    "CROSS_TENANT_CHANNEL_MISMATCH",
})
_SEVERITIES = frozenset({"DEBUG", "INFO", "WARN", "ERROR"})
_SPAN_STATUSES = frozenset({"UNSET", "OK", "ERROR"})
_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*")
_HEX_RE = re.compile(r"[0-9a-f]+")

_cross_tenant_logger = logging.getLogger(CROSS_TENANT_LOGGER)


def _valid_hex_id(value: str, length: int) -> bool:
    return (
        type(value) is str
        and len(value) == length
        and _HEX_RE.fullmatch(value) is not None
        and value != ("0" * length)
    )


def _to_unix_nano(instant: datetime) -> int:
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValueError("時間戳記必須包含時區")
    utc = instant.astimezone(timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = utc - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _prefixed_attributes(fields: Mapping[str, Any]) -> dict[str, Any]:
    sanitized = structured_operation_log(**fields)
    return {f"{OTEL_ATTRIBUTE_PREFIX}{key}": value for key, value in sanitized.items()}


def otel_log_record(
    *,
    event_name: str,
    severity_text: str = "INFO",
    trace_id: str | None = None,
    span_id: str | None = None,
    observed_at: datetime | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """產出 OTLP 相容的去識別化日誌紀錄，絕不夾帶自由文字、個資、音檔或模型原文。"""
    if type(event_name) is not str or _TOKEN_RE.fullmatch(event_name) is None:
        raise ValueError("event_name 格式無效")
    if severity_text not in _SEVERITIES:
        raise ValueError(f"severity_text 須為：{sorted(_SEVERITIES)}")
    if trace_id is not None and not _valid_hex_id(trace_id, 32):
        raise ValueError("trace_id 須為非全零的 32 位小寫十六進位字串")
    if span_id is not None and not _valid_hex_id(span_id, 16):
        raise ValueError("span_id 須為非全零的 16 位小寫十六進位字串")
    ts = observed_at if observed_at is not None else datetime.now(timezone.utc)
    return {
        "event_name": event_name,
        "severity_text": severity_text,
        "time_unix_nano": _to_unix_nano(ts),
        "trace_id": trace_id,
        "span_id": span_id,
        "attributes": _prefixed_attributes(fields),
    }


def otel_span(
    *,
    name: str,
    trace_id: str,
    span_id: str,
    start_time: datetime,
    end_time: datetime,
    parent_span_id: str | None = None,
    status_code: str = "OK",
    **fields: Any,
) -> dict[str, Any]:
    """產出 OTLP 相容的去識別化 span 結構，嚴格驗證 W3C trace/span 識別碼與時間順序。"""
    if type(name) is not str or _TOKEN_RE.fullmatch(name) is None:
        raise ValueError("span name 格式無效")
    if not _valid_hex_id(trace_id, 32):
        raise ValueError("trace_id 須為非全零的 32 位小寫十六進位字串")
    if not _valid_hex_id(span_id, 16):
        raise ValueError("span_id 須為非全零的 16 位小寫十六進位字串")
    if parent_span_id is not None and not _valid_hex_id(parent_span_id, 16):
        raise ValueError("parent_span_id 須為非全零的 16 位小寫十六進位字串")
    if status_code not in _SPAN_STATUSES:
        raise ValueError(f"status_code 須為：{sorted(_SPAN_STATUSES)}")
    start_ns = _to_unix_nano(start_time)
    end_ns = _to_unix_nano(end_time)
    if end_ns < start_ns:
        raise ValueError("end_time 不得早於 start_time")
    return {
        "name": name,
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "start_time_unix_nano": start_ns,
        "end_time_unix_nano": end_ns,
        "status_code": status_code,
        "attributes": _prefixed_attributes(fields),
    }


def observe_cross_tenant_rejection(
    tenant_id: str,
    *,
    outcome: str = "CROSS_TENANT_REFERENCE_REJECTED",
    trace_id: str | None = None,
    span_id: str | None = None,
    **correlation: Any,
) -> dict[str, Any] | None:
    """記錄單一租戶被拒的跨租戶存取事件；不記錄他店識別碼、個資或原始負載。"""
    try:
        if outcome not in CROSS_TENANT_OUTCOMES:
            return None
        safe_fields = dict(correlation)
        safe_fields["tenant_id"] = tenant_id
        safe_fields["event"] = "security.cross_tenant_rejected"
        safe_fields["outcome"] = outcome
        record = otel_log_record(
            event_name="security.cross_tenant_rejected",
            severity_text="WARN",
            trace_id=trace_id,
            span_id=span_id,
            **safe_fields,
        )
        if f"{OTEL_ATTRIBUTE_PREFIX}tenant_id" not in record["attributes"]:
            return None
        _cross_tenant_logger.warning(record)
        return record
    except Exception:
        # 遙測失敗不得干擾既有授權拒絕。
        return None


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
    """從執行期／日誌彙總的去識別化計數（不含任何識別碼或原文）。"""

    inbound_created: int = 0
    inbound_duplicates: int = 0
    inbound_continued: int = 0
    inbound_not_continued: int = 0
    stale_epoch_fenced: int = 0
    human_handling_fenced: int = 0
    stale_version_fenced: int = 0
    cross_tenant_rejections: int = 0

    def __post_init__(self) -> None:
        for name in (
            "inbound_created",
            "inbound_duplicates",
            "inbound_continued",
            "inbound_not_continued",
            "stale_epoch_fenced",
            "human_handling_fenced",
            "stale_version_fenced",
            "cross_tenant_rejections",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} 須為非負整數")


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
    task_ids: Iterable[str] = (),
    unknown_task_ids: Iterable[str] = (),
    runtime: RuntimeTelemetryCounters | None = None,
) -> TenantTelemetrySnapshot:
    """整合既有唯讀 metrics 與雙回覆異常偵測，在既有 tenant_transaction 內讀取。"""
    _require_tenant_transaction(conn, tenant_id)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("now 必須包含時區")
    observed_at = now.astimezone(timezone.utc)
    reconciliations: list[ReconciliationMetrics] = []
    for task_id in unknown_task_ids:
        metric = measure_reconciliation(conn, tenant_id=tenant_id, task_id=task_id, now=observed_at)
        if metric is not None:
            reconciliations.append(metric)
    return TenantTelemetrySnapshot(
        tenant_id=tenant_id,
        observed_at=observed_at,
        identity=measure_identity_link_metrics(conn, tenant_id=tenant_id),
        transfers=measure_transfer_metrics(conn, tenant_id=tenant_id),
        delivery=measure_delivery_metrics(conn, tenant_id=tenant_id),
        operations=measure_operation_metrics(conn, tenant_id=tenant_id, task_ids=task_ids),
        reconciliations=tuple(reconciliations),
        dual_reply=detect_dual_reply_anomalies(conn, tenant_id=tenant_id),
        runtime=runtime if runtime is not None else RuntimeTelemetryCounters(),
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

    # 7. UNKNOWN 等待時間與數量
    open_waits = [m.open_wait_seconds for m in snapshot.reconciliations if m.open_wait_seconds is not None]
    resolved_count = sum(len(m.resolved) for m in snapshot.reconciliations)
    points.append(_metric_point("travel.reconciliation.unknown_open_count", "{task}", len(open_waits), ts, tid))
    points.append(_metric_point("travel.reconciliation.unknown_resolved_count", "{resolution}", resolved_count, ts, tid))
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
            event_name=f"canary.alert.{code.lower()}",
            severity_text="ERROR" if severity == "CRITICAL" else "WARN",
            observed_at=snapshot.observed_at,
            tenant_id=snapshot.tenant_id,
            event=f"canary.alert.{code.lower()}",
            outcome=code,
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
