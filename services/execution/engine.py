"""耐久 Work 命令：停止與分項彙整，全部走既有 PostgreSQL repository。

沒有程序內狀態；每個方法只在呼叫端提供的短交易內讀寫列，外部 I/O 不在此發生
（派送與查核仍由 services/fulfillment 的 worker 在自己的短交易外呼叫）。
"""
from __future__ import annotations

from typing import Any

from db.repository import execution_repository, work_repository
from db.repository.errors import VersionConflict

from . import policy

_NOTIFICATION_PREFIX = "notification."


def _children(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for task in tasks:
        if task["kind"] != "ACTION":
            continue
        out.append({
            "id": str(task["id"]),
            "status": task["status"],
            "label": task["business_key"],
            "required": (task.get("postcondition") or {}).get("required", True),
            "notification": task["operation"].startswith(_NOTIFICATION_PREFIX),
        })
    return out


def aggregate_work(conn, *, tenant_id: str, work_id: str, now: str) -> dict[str, Any]:
    """讀回全部子任務，套 policy.aggregate_children，寫入 Work 狀態。

    終態 Work 不重寫；完成只在全部必要項 DONE（含必要通知）時發生。
    """
    work = work_repository.get_work(conn, tenant_id=tenant_id, work_id=work_id)
    if work is None:
        raise LookupError(f"work {work_id} not found")
    if work["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
        return work
    tasks = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    agg = policy.aggregate_children(_children(tasks))
    if agg.work_status == work["status"] and agg.work_status in {"RUNNING"}:
        return work
    payload: dict[str, Any] = {}
    if agg.work_status == "WAITING_EXTERNAL":
        payload["waiting_external"] = {
            "task_refs": [{"tenant_id": tenant_id, "id": t} for t in agg.waiting_task_ids],
            "waiting_reason": agg.waiting_reason,
            "responsible": {"actor_kind": "SYSTEM", "actor_id": "00000000-0000-4000-8000-000000000099"},
        }
    elif agg.work_status == "PARTIAL":
        payload["partial_summary"] = {
            "completed_items": list(agg.completed),
            "incomplete_items": [{"item": i, "reason": r} for i, r in agg.incomplete],
            "as_of": now,
        }
    elif agg.work_status == "FAILED":
        payload["failure"] = {"reason": "必要子項均失敗", "irreversible_effects_resolved": True}
    elif agg.work_status == "CANCELLED":
        payload["cancellation"] = {"reason": "未送出的子項已停止"}
    elif agg.work_status == "COMPLETED":
        payload["completion_record"] = {
            "verifier_version": "execution-aggregate-v1",
            "completed_at": now,
            "completion_contract_version": work["completion_contract_version"],
        }
    return work_repository.update_work_status(
        conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"],
        new_status=agg.work_status, **payload,
    )


def stop_work(conn, *, tenant_id: str, work_id: str, reason: str, now: str) -> dict[str, Any]:
    """停止：未送出者以條件式寫入取消；已送出者不動，仍待查核。

    回傳 {"cancelled": [...], "reconcile": [...], "work": <Work row>}。
    與派送競爭輸掉的任務（cancel 回 None）改列入 reconcile，不重送也不標失敗。
    """
    tasks = execution_repository.list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    plan = policy.plan_stop(tasks_as_dicts(tasks))
    cancelled, reconcile = [], list(plan.reconcile)
    for task_id in plan.cancel:
        if execution_repository.cancel_unsent_task(conn, tenant_id=tenant_id, task_id=task_id) is None:
            reconcile.append(task_id)
        else:
            cancelled.append(task_id)
    work_repository.append_work_event(
        conn, tenant_id=tenant_id, work_id=work_id, event_type="work.stop_requested",
        schema_version="1.0", payload={"reason": reason, "cancelled": cancelled, "reconcile": reconcile},
        occurred_at=now,
    )
    try:
        work = aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=now)
    except VersionConflict:
        work = work_repository.get_work(conn, tenant_id=tenant_id, work_id=work_id)
    return {"cancelled": cancelled, "reconcile": reconcile, "work": work}


def tasks_as_dicts(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"id": str(t["id"]), "status": t["status"], "kind": t["kind"]} for t in tasks]
