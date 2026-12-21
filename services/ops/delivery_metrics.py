"""從正式通知回執重播量測去識別化派送次數與投遞延遲，完全唯讀。"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus

from services.delivery.receipt_replay import _uuid, replay_notification


@dataclass(frozen=True)
class DeliveryMetrics:
    """單一租戶的彙總；不輸出通知、attempt、receipt 或收件人識別。"""

    notifications_considered: int = 0
    valid_delivery_samples: int = 0
    delivery_latency_seconds_total: float = 0
    receipt_observation_delay_seconds_total: float = 0
    exclusions: tuple[tuple[str, int], ...] = ()
    initial_dispatches: int = 0
    resends: int = 0

    @property
    def average_delivery_latency_seconds(self) -> float | None:
        if not self.valid_delivery_samples:
            return None
        return self.delivery_latency_seconds_total / self.valid_delivery_samples

    @property
    def average_receipt_observation_delay_seconds(self) -> float | None:
        if not self.valid_delivery_samples:
            return None
        return self.receipt_observation_delay_seconds_total / self.valid_delivery_samples


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _require_tenant_transaction(conn: Any, tenant_id: str) -> None:
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller tenant transaction required")
    current = conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
    if current != tenant_id or _uuid(tenant_id) != tenant_id:
        raise ValueError("tenant mismatch")


def _receipt_rows(conn: Any, tenant_id: str, receipt_ids: tuple[str, ...]) -> list[tuple[Any, ...]]:
    if not receipt_ids:
        return []
    return conn.execute(
        """
        SELECT id, raw_payload, received_at
        FROM inbox_event
        WHERE tenant_id = %s AND id = ANY(%s::uuid[])
        """,
        (tenant_id, list(receipt_ids)),
    ).fetchall()


def _delivery_sample(conn: Any, tenant_id: str, replay: Any) -> tuple[float, float] | str:
    """從已採信的 DELIVERED receipt 求一個通知的一筆樣本，絕不猜測。"""
    if replay.unlinked:
        return "unlinked_receipt"
    if replay.quarantined:
        return "quarantined_receipt"
    delivered = [
        receipt_id for receipt_id in replay.applied_receipts
        if replay.state.receipts.get(receipt_id, (None, None))[1] == "DELIVERED"
    ]
    if not delivered:
        return "accepted_only" if any(
            kind == "ACCEPTED" for _, kind in replay.state.receipts.values()
        ) else "missing_delivery_evidence"
    rows = _receipt_rows(conn, tenant_id, tuple(delivered))
    if len(rows) != len(delivered):
        return "missing_delivery_evidence"

    candidates: list[tuple[str, datetime, datetime]] = []
    for receipt_id, payload, received_at in rows:
        if not isinstance(payload, dict) or not isinstance(received_at, datetime) or received_at.utcoffset() is None:
            return "missing_timestamp"
        attempted, kind = replay.state.receipts.get(str(receipt_id), (None, None))
        if kind != "DELIVERED" or attempted is None:
            return "missing_delivery_evidence"
        delivered_at = _timestamp(payload.get("delivered_at"))
        if delivered_at is None:
            return "missing_delivery_timestamp"
        candidates.append((attempted, delivered_at, received_at.astimezone(timezone.utc)))

    # 同一業務通知只能有一個已驗證送達 attempt；同 attempt 的重複收據必須證明同一瞬間。
    attempts = {attempt for attempt, _, _ in candidates}
    delivered_times = {delivered_at for _, delivered_at, _ in candidates}
    if len(attempts) != 1 or len(delivered_times) != 1:
        return "ambiguous_delivery_evidence"
    attempt_id, delivered_at, observed_at = min(candidates, key=lambda item: item[2])
    started = conn.execute(
        """
        SELECT started_at FROM execution_attempt
        WHERE tenant_id = %s AND id = %s
        """,
        (tenant_id, attempt_id),
    ).fetchone()
    if started is None or not isinstance(started[0], datetime) or started[0].utcoffset() is None:
        return "missing_dispatch_timestamp"
    sent_at = started[0].astimezone(timezone.utc)
    if delivered_at < sent_at or observed_at < delivered_at:
        return "time_inversion"
    return ((delivered_at - sent_at).total_seconds(), (observed_at - delivered_at).total_seconds())


def measure_delivery_metrics(conn: psycopg.Connection, *, tenant_id: str) -> DeliveryMetrics:
    """在既有 tenant_transaction 中從正式 replay 量測該租戶，且不寫入任何資料表。

    每筆通知的首個已核對 DISPATCH 計為首次派送，其餘各計一次補送。
    派送次數不受延遲樣本資格影響。
    發送時間以已綁定 dispatch attempt 的 ``started_at`` 為準；實際送達時間只採
    已採信 ``DELIVERED`` receipt 的 ``delivered_at``；回執觀測延遲是 inbox 的
    ``received_at - delivered_at``。缺少任一時間、未歸屬／隔離、重複 attempt 或時間
    倒置時，不形成樣本，只在彙總的 exclusion 原因中計數。
    """
    _require_tenant_transaction(conn, tenant_id)
    notifications = conn.execute(
        """
        SELECT DISTINCT aggregate_id
        FROM outbox_event
        WHERE tenant_id = %s AND aggregate_type = 'notification'
        ORDER BY aggregate_id
        """,
        (tenant_id,),
    ).fetchall()
    exclusions: Counter[str] = Counter()
    latency_total = observation_total = 0.0
    initial_dispatches = resends = 0
    valid = 0
    for (notification_id,) in notifications:
        try:
            replay = replay_notification(conn, tenant_id=tenant_id, notification_id=notification_id)
            attempts = len(replay.state.attempts)
            if attempts:
                initial_dispatches += 1
                resends += attempts - 1
            sample = _delivery_sample(conn, tenant_id, replay)
        except ValueError:
            exclusions["unreadable_replay"] += 1
            continue
        if isinstance(sample, str):
            exclusions[sample] += 1
            continue
        delivery_latency, observation_delay = sample
        valid += 1
        latency_total += delivery_latency
        observation_total += observation_delay
    return DeliveryMetrics(
        notifications_considered=len(notifications),
        initial_dispatches=initial_dispatches,
        resends=resends,
        valid_delivery_samples=valid,
        delivery_latency_seconds_total=latency_total,
        receipt_observation_delay_seconds_total=observation_total,
        exclusions=tuple(sorted(exclusions.items())),
    )
