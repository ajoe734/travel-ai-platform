"""FV1-RECOVERY-CANARY 的 UCV-12 telemetry，量測派送嘗試並記錄對話交易收據。"""
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import logging
from typing import Any

import psycopg

from db.repository import ops_repository
from services.ops.delivery_metrics import _require_tenant_transaction
from services.ops.logging import structured_operation_log

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OperationMetrics:
    """額外派送無法證明外部重複成交。輸出僅含次數。"""

    initial_dispatches: int
    additional_dispatches: int
    unavailable_tasks: int
    tasks_without_dispatch: int


def measure_operation_metrics(
    conn: psycopg.Connection, *, tenant_id: str, task_ids: Iterable[str]
) -> OperationMetrics:
    """在既有 tenant_transaction 內量測，查無與不可見任務合併計數。

    LEFT JOIN 即使尚無 observation 也保留 attempt。每個業務操作的首次
    派送只計一次，其餘不同派送各計一次，不依查詢順序或外部結果判定。
    """
    _require_tenant_transaction(conn, tenant_id)
    # 只轉型參數，不讀表。沿用 PostgreSQL 對 UUID 拼法與無效輸入的判定。
    ids = list(task_ids)
    if any(task_id is None for task_id in ids):
        raise ValueError("task_id cannot be null")
    task_keys = conn.execute("SELECT %s::uuid[]", (ids,)).fetchone()[0] if ids else []
    groups: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    unavailable = without_dispatch = 0
    for task_key in dict.fromkeys(task_keys):
        trace = ops_repository.assemble_trace(conn, tenant_id=tenant_id, task_id=str(task_key))
        if trace is None:
            unavailable += 1
            continue
        attempts = {
            row["attempt_id"] for row in trace["attempt_observations"]
            if row["attempt_kind"] == "DISPATCH" and row.get("attempt_id")
        }
        if not attempts:
            without_dispatch += 1
            continue
        groups[tenant_id, trace["operation"], trace["business_key"]].update(attempts)

    return OperationMetrics(
        initial_dispatches=len(groups),
        additional_dispatches=sum(len(ids) - 1 for ids in groups.values()),
        unavailable_tasks=unavailable,
        tasks_without_dispatch=without_dispatch,
    )


def observe_operation_receipt(result: Mapping[str, Any]) -> None:
    """交易收據提交後，串起主線、案件、連線、收據與租約版本。操作參照即收據識別碼。"""
    try:
        binding, receipt = result["binding"], result["receipt"]["id"]
        _logger.info(structured_operation_log(
            event="conversation_operation", outcome=result["status"], tenant_id=binding["tenant_id"],
            thread_id=binding["thread"]["id"], case_id=binding["case"]["id"],
            channel_session_id=binding["session"]["id"], owner_epoch=binding["owner_epoch"],
            event_id=receipt, operation_ref=receipt, task_id=result["task"]["id"]))
    except Exception:
        # 收據已提交，觀測失敗不可讓呼叫端誤判結果。
        return
