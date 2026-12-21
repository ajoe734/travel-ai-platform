"""FV1-RECOVERY-CANARY 以正式觀測量測 UNKNOWN 區段，無外部呼叫。"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg

from db.repository import ops_repository


@dataclass(frozen=True)
class Resolution:
    outcome: str
    wait_seconds: float


@dataclass(frozen=True)
class ReconciliationMetrics:
    resolved: tuple[Resolution, ...] = ()
    open_wait_seconds: float | None = None
    unreadable_reason: str | None = None

    @property
    def sample_count(self) -> int:
        return len(self.resolved) + int(self.open_wait_seconds is not None)


def measure_observations(rows: list[dict[str, Any]], *, now: datetime) -> ReconciliationMetrics:
    """依 assemble_trace 順序量測。資料不完整時整筆任務排除，避免跨缺口推算。"""
    if not rows:
        return ReconciliationMetrics(unreadable_reason="missing_observations")
    if now.utcoffset() is None:
        raise ValueError("now 必須包含時區")
    now = now.astimezone(timezone.utc)
    previous = start = None
    attempt = sequence = 0
    resolved = []
    for row in rows:
        number, index = row.get("attempt_no"), row.get("observation_sequence")
        if type(number) is not int or type(index) is not int:
            return ReconciliationMetrics(unreadable_reason="missing_sequence")
        if number == attempt + 1:
            attempt, sequence = number, 0
        if not attempt or number != attempt or index != sequence + 1:
            return ReconciliationMetrics(unreadable_reason="inconsistent_sequence")
        sequence = index
        observed = row.get("observed_at")
        if not isinstance(observed, datetime) or observed.utcoffset() is None:
            return ReconciliationMetrics(unreadable_reason="missing_timestamp")
        observed = observed.astimezone(timezone.utc)
        if observed > now or (previous is not None and observed < previous):
            return ReconciliationMetrics(unreadable_reason="inconsistent_time")
        previous = observed
        outcome = row.get("outcome")
        if outcome == "UNKNOWN":
            if start is None:
                start = observed
        elif outcome not in ("PENDING", "SUCCEEDED", "FAILED"):
            return ReconciliationMetrics(unreadable_reason="invalid_outcome")
        elif start is not None:
            # PENDING 解除不確定性，並不代表業務成功。
            resolved.append(Resolution(outcome, (observed - start).total_seconds()))
            start = None
    return ReconciliationMetrics(tuple(resolved), (now - start).total_seconds() if start else None)


def measure_reconciliation(
    conn: psycopg.Connection, *, tenant_id: str, task_id: str, now: datetime
) -> ReconciliationMetrics | None:
    """在呼叫端的 tenant_transaction 內唯讀量測，查無可見任務回傳 None。"""
    trace = ops_repository.assemble_trace(conn, tenant_id=tenant_id, task_id=task_id)
    if trace is None:
        return None
    return measure_observations(trace["attempt_observations"], now=now)
