"""耐久 Work 命令：分項彙整、停止、接手、交還重讀、inbox 事件套用、排程重驗與逾期升級。

所有寫入都在呼叫端提供的短交易內執行，不在資料庫交易中進行任何外部 I/O。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any, Callable, Mapping

from . import policy

_NOTIFICATION_PREFIX = "notification."
SYSTEM_ACTOR = {"actor_kind": "SYSTEM", "actor_id": "00000000-0000-4000-8000-000000000099"}
VERIFIER_VERSION = "execution-aggregate-v1"

_EVENT_BY_WORK_STATUS = {
    "WAITING_EXTERNAL": "work.waiting",
    "COMPLETED": "work.completed",
    "PARTIAL": "work.partial",
    "FAILED": "work.failed",
    "CANCELLED": "work.cancelled",
}


def _repos():
    from db.repository import (
        approval_repository,
        case_repository,
        db,
        execution_repository,
        full_v1,
        outbox_inbox_repository,
        work_repository,
    )
    from db.repository.errors import VersionConflict
    return {
        "approval": approval_repository,
        "case": case_repository,
        "db": db,
        "execution": execution_repository,
        "full_v1": full_v1,
        "outbox_inbox": outbox_inbox_repository,
        "work": work_repository,
        "VersionConflict": VersionConflict,
    }


def _canonical_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _failure_reasons_from_events(events: list[dict[str, Any]]) -> dict[str, str]:
    reasons: dict[str, str] = {}
    for ev in events:
        payload = ev.get("payload") or {}
        tid = payload.get("task_id")
        if tid and payload.get("fail_reason"):
            reasons[str(tid)] = str(payload["fail_reason"])
    return reasons


def _children(tasks: list[dict[str, Any]], fail_reasons: dict[str, str] | None = None) -> list[dict[str, Any]]:
    reasons = fail_reasons or {}
    out = []
    for task in tasks:
        if task["kind"] != "ACTION":
            continue
        snap = task.get("request_snapshot") or {}
        label = snap.get("channel") or task["business_key"]
        tid = str(task["id"])
        out.append({
            "id": tid,
            "status": task["status"],
            "label": label,
            "required": (task.get("postcondition") or {}).get("required", True),
            "notification": task["operation"].startswith(_NOTIFICATION_PREFIX),
            "reason": reasons.get(tid),
        })
    return out


def _obligation_items(obligations: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for n in obligations.get("notifications", []):
        items.append({
            "id": str(n["id"]),
            "status": n["status"],
            "label": f"notification:{n['condition_id']}",
            "reason": f"必要通知 {n['condition_id']} 狀態為 {n['status']}",
            "required": True,
        })
    for s in obligations.get("supply_items", []):
        raw = str(s["status"]).upper()
        mapped = "UNKNOWN" if raw == "UNKNOWN" else ("FAILED" if raw in ("DECLINED", "EXPIRED") else "WAITING")
        items.append({
            "id": str(s["id"]),
            "status": mapped,
            "label": f"supply:{s['external_ref']}",
            "reason": f"供應項目 {s['external_ref']} 狀態為 {raw}",
            "required": True,
        })
    return items


def _append_work_outbox(conn, *, tenant_id: str, work_id: str, event_type: str, payload: dict[str, Any], now: str, resource_revision: int | None = None) -> None:
    r = _repos()
    r["outbox_inbox"].append_next_outbox_event(
        conn,
        tenant_id=tenant_id,
        event_id=str(uuid.uuid4()),
        aggregate_type="WORK",
        aggregate_id=work_id,
        event_type=event_type,
        schema_version="1.0",
        payload=payload,
        occurred_at=now,
        resource_revision=resource_revision,
    )


def _task_item_id(task: Mapping[str, Any]) -> str | None:
    """Resolve a task's manifest item_id, failing closed on snapshot/postcondition mismatch."""
    raw_pc = (task.get("postcondition") or {}).get("item_id")
    raw_snap = (task.get("request_snapshot") or {}).get("item_id")
    pc_item = raw_pc.strip() if isinstance(raw_pc, str) and raw_pc.strip() else None
    snap_item = raw_snap.strip() if isinstance(raw_snap, str) and raw_snap.strip() else None
    if pc_item is not None and snap_item is not None and pc_item != snap_item:
        return None
    return pc_item if pc_item is not None else snap_item


def _sync_completion_conditions(
    work: dict[str, Any],
    tasks: list[dict[str, Any]],
    valid_evidence: list[dict[str, Any]],
    *,
    target_work_status: str | None = None,
) -> list[dict[str, Any]] | None:
    conditions = work.get("completion_conditions")
    if not isinstance(conditions, list) or not conditions:
        return None
    evidence_by_task = {
        str(e["task_id"]): str(e["id"]) for e in valid_evidence if e.get("task_id") is not None
    }
    required_actions = [
        task
        for task in tasks
        if task.get("kind") == "ACTION" and (task.get("postcondition") or {}).get("required", True)
    ]

    def _is_verified_done(task: Mapping[str, Any]) -> bool:
        return task.get("status") == "DONE" and str(task["id"]) in evidence_by_task

    tasks_by_item: dict[str, list[dict[str, Any]]] = {}
    tasks_by_channel_cond: dict[str, list[dict[str, Any]]] = {}
    for task in required_actions:
        item_id = _task_item_id(task)
        if item_id is not None:
            tasks_by_item.setdefault(item_id, []).append(task)
        ch = (task.get("request_snapshot") or {}).get("channel")
        if isinstance(ch, str) and ch.strip():
            tasks_by_channel_cond.setdefault(f"channel_{ch.strip().lower()}_live", []).append(task)

    all_required_verified = (
        target_work_status == "COMPLETED"
        and bool(required_actions)
        and all(_is_verified_done(t) for t in required_actions)
    )
    single_condition = len(conditions) == 1
    updated = []
    changed = False
    for cond in conditions:
        c = dict(cond)
        cid = c.get("condition_id")
        condition_satisfied = False
        evidence_ref: str | None = None
        if isinstance(cid, str) and cid.startswith("item:"):
            item_key = cid[len("item:"):]
            matched_tasks = tasks_by_item.get(item_key, [])
            if matched_tasks:
                item_verified = all(_is_verified_done(t) for t in matched_tasks)
                if single_condition and len(required_actions) > len(matched_tasks):
                    condition_satisfied = item_verified and all_required_verified
                else:
                    condition_satisfied = item_verified
                    if condition_satisfied and len(matched_tasks) == 1:
                        evidence_ref = evidence_by_task[str(matched_tasks[0]["id"])]
            elif single_condition and all_required_verified:
                condition_satisfied = True
                if len(required_actions) == 1:
                    evidence_ref = evidence_by_task[str(required_actions[0]["id"])]
        elif isinstance(cid, str) and cid in tasks_by_channel_cond:
            matched_tasks = tasks_by_channel_cond[cid]
            if all(_is_verified_done(t) for t in matched_tasks):
                condition_satisfied = True
                if len(matched_tasks) == 1:
                    evidence_ref = evidence_by_task[str(matched_tasks[0]["id"])]
        elif single_condition and all_required_verified:
            condition_satisfied = True
            if len(required_actions) == 1:
                evidence_ref = evidence_by_task[str(required_actions[0]["id"])]

        if condition_satisfied:
            if not c.get("satisfied"):
                c["satisfied"] = True
                changed = True
            if evidence_ref is not None and c.get("evidence_ref") != evidence_ref:
                c["evidence_ref"] = evidence_ref
                changed = True
        updated.append(c)
    return updated if changed else None


_TRUSTED_CORRELATION_EVENTS = policy.TRUSTED_CORRELATION_EVENTS

_UNTRUSTED_OR_UNATTRIBUTED_REASONS = frozenset({
    "SOURCE_ACCOUNT_MISMATCH",
    "ENVIRONMENT_MISMATCH",
    "MISSING_SOURCE_ACCOUNT",
    "OPERATION_CORRELATION_MISMATCH",
    "MISSING_OPERATION_CORRELATION",
    "INVALID_OPERATION_CORRELATION",
    "INVALID_EXTERNAL_REF",
    "INVALID_LISTING_ID",
    "LISTING_ID_MISMATCH",
    "EXTERNAL_REF_MISMATCH",
    "RECONCILIATION_TOKEN_MISMATCH",
    "INVALID_RECONCILIATION_TOKEN",
    "CHANNEL_MISMATCH",
    "MISSING_CHANNEL",
})


def _task_expected_account_and_env(
    conn,
    *,
    tenant_id: str,
    work_id: str,
    task_id: str,
    events: list[dict[str, Any]] | None = None,
    extracted_ctx: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    env_row = conn.execute("SELECT environment FROM tenant WHERE id = %s", (tenant_id,)).fetchone()
    tenant_env = str(env_row[0]).upper() if env_row is not None and env_row[0] else None
    sched_row = conn.execute(
        """
        SELECT v.account_id
        FROM operation_schedule s
        JOIN source_version v
          ON (s.tenant_id, s.source_version_id, s.source_version_revision)
           = (v.tenant_id, v.id, v.revision)
        WHERE s.tenant_id = %s AND s.task_id = %s
        """,
        (tenant_id, task_id),
    ).fetchone()
    expected_account = str(sched_row[0]) if sched_row is not None and sched_row[0] is not None else None
    expected_env = policy.normalize_evidence_environment(tenant_env)
    ctx = extracted_ctx
    if ctx is None and events:
        ctx = policy.extract_task_correlation_context(target_task_id=task_id, events=events)
    if ctx:
        if expected_account is None and ctx.get("bound_account_id"):
            expected_account = str(ctx["bound_account_id"])
        if ctx.get("bound_environment"):
            ev_env = policy.normalize_evidence_environment(ctx["bound_environment"])
            if ev_env is not None:
                expected_env = ev_env
    return expected_account, expected_env


def _task_correlation_context(
    conn,
    *,
    tenant_id: str,
    work_id: str,
    task: dict[str, Any],
    events: list[dict[str, Any]] | None = None,
    trusted_obs_refs: dict[str, list[str]] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    r = _repos()
    task_id = str(task["id"])
    ev_list = events if events is not None else r["work"].list_work_events(conn, tenant_id=tenant_id, work_id=work_id)
    obs_refs = (
        trusted_obs_refs
        if trusted_obs_refs is not None
        else r["execution"].list_trusted_external_refs_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    )
    ev_rows = evidence if evidence is not None else r["work"].list_completion_evidence(conn, tenant_id=tenant_id, work_id=work_id)
    extracted = policy.extract_task_correlation_context(
        target_task_id=task_id,
        events=ev_list,
        trusted_obs_refs=obs_refs,
        evidence_rows=ev_rows,
    )
    exp_acc, exp_env = _task_expected_account_and_env(
        conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id, events=ev_list, extracted_ctx=extracted
    )
    return {
        "expected_account_id": exp_acc,
        "expected_environment": exp_env,
        "expected_external_ref": extracted["external_reference"],
        "expected_reconciliation_token": extracted["reconciliation_token"],
        "expected_business_key": task.get("business_key"),
        "other_task_external_refs": extracted["other_task_external_refs"],
        "other_task_reconciliation_tokens": extracted["other_task_reconciliation_tokens"],
        "allowed_mapped_external_refs": extracted["allowed_mapped_external_refs"],
    }


def get_task_reconciliation_context(
    conn, *, tenant_id: str, work_id: str, task_id: str
) -> dict[str, Any]:
    """Build reconciliation context from trusted events, observations, and evidence only.

    Rejected clues (``execution.verification_incomplete`` or unverified observations)
    and conflicting cross-task tokens/refs are excluded so they can never overwrite or
    rebind a task's correlation anchor.
    """
    r = _repos()
    events = r["work"].list_work_events(conn, tenant_id=tenant_id, work_id=work_id)
    obs_refs = r["execution"].list_trusted_external_refs_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    ev_rows = r["work"].list_completion_evidence(conn, tenant_id=tenant_id, work_id=work_id)
    extracted = policy.extract_task_correlation_context(
        target_task_id=str(task_id),
        events=events,
        trusted_obs_refs=obs_refs,
        evidence_rows=ev_rows,
    )
    ctx: dict[str, Any] = {}
    for key in (
        "external_reference",
        "reconciliation_token",
        "waiting_on",
        "bound_account_id",
        "bound_environment",
        "bound_contract_version",
        "bound_api_product_version",
    ):
        if extracted.get(key) is not None:
            ctx[key] = extracted[key]
    ctx["other_task_external_refs"] = extracted["other_task_external_refs"]
    ctx["other_task_reconciliation_tokens"] = extracted["other_task_reconciliation_tokens"]
    ctx["external_reference_verified"] = extracted["external_reference_verified"]
    ctx["reconciliation_token_verified"] = extracted["reconciliation_token_verified"]
    ctx["external_ref_owners"] = extracted["external_ref_owners"]
    ctx["verified_external_ref_tasks"] = extracted["verified_external_ref_tasks"]
    return ctx


def aggregate_work(
    conn,
    *,
    tenant_id: str,
    work_id: str,
    now: str,
    responsible: dict[str, Any] | None = None,
    stopped: bool | None = None,
) -> dict[str, Any]:
    """讀回全部子任務、完成證據與未履行責任，套 policy.aggregate_children，寫入 Work/GROUP 狀態與 outbox。

    終態 Work 不重寫；完成只在全部必要項 DONE（含必要通知與完成證據）時發生。
    """
    r = _repos()
    work = r["work"].get_work(conn, tenant_id=tenant_id, work_id=work_id)
    if work is None:
        raise LookupError(f"work {work_id} not found")
    if work["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
        return work

    tasks = r["execution"].list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    evidence = r["work"].list_completion_evidence(conn, tenant_id=tenant_id, work_id=work_id)
    obligations = r["work"].list_outstanding_obligations(conn, tenant_id=tenant_id, work_id=work_id)
    events = r["work"].list_work_events(conn, tenant_id=tenant_id, work_id=work_id)
    fail_reasons = _failure_reasons_from_events(events)

    children = _children(tasks, fail_reasons)
    ob_items = _obligation_items(obligations)
    is_stopped = stopped if stopped is not None else any(ev.get("event_type") == "work.stop_requested" for ev in events)
    agg = policy.aggregate_children(children, outstanding_obligations=ob_items, stopped=is_stopped)

    target_work_status = agg.work_status
    target_group_status = agg.group_status

    # SD-W-10 / §7：不得在缺少符合 postcondition 的正式 CompletionEvidence 時把 Work 標為 COMPLETED。
    tasks_by_id = {str(t["id"]): t for t in tasks if t["kind"] == "ACTION"}
    trusted_obs_refs = r["execution"].list_trusted_external_refs_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    valid_evidence: list[dict[str, Any]] = []
    valid_task_ids: set[str] = set()
    for ev in evidence:
        tid = str(ev["task_id"]) if ev.get("task_id") is not None else None
        if tid is None or tid not in tasks_by_id:
            valid_evidence.append(ev)
            continue
        task_row = tasks_by_id[tid]
        corr = _task_correlation_context(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            task=task_row,
            events=events,
            trusted_obs_refs=trusted_obs_refs,
            evidence=evidence,
        )
        ok, _reasons = policy.verify_stored_completion_evidence(
            task=task_row,
            evidence=ev,
            expected_account_id=corr["expected_account_id"],
            expected_environment=corr["expected_environment"],
            expected_external_ref=corr["expected_external_ref"],
            other_task_external_refs=corr["other_task_external_refs"],
            allowed_mapped_external_refs=corr["allowed_mapped_external_refs"],
        )
        if ok:
            valid_evidence.append(ev)
            valid_task_ids.add(tid)

    if target_work_status == "COMPLETED":
        required_done_tasks = {c["id"] for c in children if c.get("required", True) and c["status"] == "DONE"}
        missing_evidence = required_done_tasks - valid_task_ids
        if not valid_evidence or missing_evidence:
            target_work_status = "VERIFYING"
            target_group_status = "VERIFYING"

    group_task = next((t for t in tasks if t["kind"] == "GROUP"), None)
    if group_task is not None and group_task["status"] != target_group_status:
        r["execution"].update_task_status(
            conn,
            tenant_id=tenant_id,
            task_id=str(group_task["id"]),
            expected_revision=group_task["revision"],
            new_status=target_group_status,
        )

    if target_work_status == work["status"] and target_work_status == "RUNNING":
        return work

    synced_conditions = _sync_completion_conditions(
        work, tasks, valid_evidence, target_work_status=target_work_status,
    )

    if target_work_status == work["status"] and target_work_status == "VERIFYING" and synced_conditions is None:
        return work

    payload: dict[str, Any] = {}
    if target_work_status == "WAITING_EXTERNAL":
        known_task_ids = {str(t["id"]) for t in tasks}
        waiting_ids = [tid for tid in agg.waiting_task_ids if tid in known_task_ids]
        if not waiting_ids:
            waiting_ids = [str(t["id"]) for t in tasks if t["kind"] == "ACTION"][:1] or [str(t["id"]) for t in tasks][:1]
        if not waiting_ids and agg.waiting_task_ids:
            waiting_ids = [agg.waiting_task_ids[0]]
        effective_responsible = responsible or (work.get("waiting_external") or {}).get("responsible")
        if effective_responsible is None:
            case = r["case"].get_case(conn, tenant_id=tenant_id, case_id=str(work["case_id"]))
            effective_responsible = (case or {}).get("current_owner") or SYSTEM_ACTOR
        waiting_payload: dict[str, Any] = {
            "task_refs": [{"tenant_id": tenant_id, "id": t} for t in waiting_ids],
            "waiting_reason": agg.waiting_reason or "KNOWN_PENDING",
            "responsible": effective_responsible,
        }
        next_checks = [
            _iso(t["next_run_at"])
            for t in tasks
            if t["status"] in ("WAITING", "UNKNOWN", "EXECUTING") and t.get("next_run_at") is not None
        ]
        if next_checks:
            waiting_payload["next_check_at"] = min(next_checks)
        payload["waiting_external"] = waiting_payload
    elif target_work_status == "PARTIAL":
        payload["partial_summary"] = {
            "completed_items": list(agg.completed),
            "incomplete_items": [{"item": i, "reason": r_txt} for i, r_txt in agg.incomplete],
            "as_of": now,
        }
    elif target_work_status == "FAILED":
        payload["failure"] = {
            "reason": "; ".join(f"{i}: {r_txt}" for i, r_txt in agg.incomplete) or "必要子項均失敗",
            "irreversible_effects_resolved": True,
        }
    elif target_work_status == "CANCELLED":
        payload["cancellation"] = {"reason": "未送出的子項已停止"}
    elif target_work_status == "COMPLETED":
        payload["completion_record"] = {
            "evidence_refs": [{"tenant_id": tenant_id, "id": str(e["id"])} for e in valid_evidence],
            "verifier_version": VERIFIER_VERSION,
            "completed_at": now,
            "completion_contract_version": work["completion_contract_version"],
        }

    previous_status = work["status"]
    updated = r["work"].update_work_status(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        expected_revision=work["revision"],
        new_status=target_work_status,
        completion_conditions=synced_conditions,
        **payload,
    )
    event_name = _EVENT_BY_WORK_STATUS.get(target_work_status)
    if event_name and (previous_status != target_work_status or target_work_status in {"COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}):
        event_payload = {
            "work_id": work_id,
            "status": target_work_status,
            "previous_status": previous_status,
        }
        if target_work_status == "WAITING_EXTERNAL":
            event_payload["waiting_reason"] = payload["waiting_external"]["waiting_reason"]
            event_payload["task_refs"] = payload["waiting_external"]["task_refs"]
        elif target_work_status == "PARTIAL":
            event_payload["partial_summary"] = payload["partial_summary"]
        elif target_work_status == "COMPLETED":
            event_payload["completion_record"] = payload["completion_record"]
        r["work"].append_work_event(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type=event_name,
            schema_version="1.0",
            payload=event_payload,
            occurred_at=now,
            resource_revision=updated["revision"],
        )
        _append_work_outbox(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type=event_name,
            payload=event_payload,
            now=now,
            resource_revision=updated["revision"],
        )
    return updated


def stop_work(conn, *, tenant_id: str, work_id: str, reason: str, now: str) -> dict[str, Any]:
    """停止：未送出者以條件式寫入取消；已送出者不動，仍待查核。

    回傳 {"cancelled": [...], "reconcile": [...], "work": <Work row>}。
    與派送競爭輸掉的任務（cancel 回 None）改列入 reconcile，不重送也不標失敗。
    """
    r = _repos()
    tasks = r["execution"].list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    plan = policy.plan_stop(tasks_as_dicts(tasks))
    cancelled, reconcile = [], list(plan.reconcile)
    for task_id in plan.cancel:
        if r["execution"].cancel_unsent_task(conn, tenant_id=tenant_id, task_id=task_id) is None:
            reconcile.append(task_id)
        else:
            cancelled.append(task_id)
            conn.execute(
                """
                UPDATE operation_schedule SET state = 'CANCELLED'
                WHERE tenant_id = %s AND task_id = %s AND state = 'SCHEDULED'
                """,
                (tenant_id, task_id),
            )
    stop_payload = {"reason": reason, "cancelled": cancelled, "reconcile": reconcile}
    r["work"].append_work_event(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type="work.stop_requested",
        schema_version="1.0",
        payload=stop_payload,
        occurred_at=now,
    )
    _append_work_outbox(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type="work.stop_requested",
        payload=stop_payload,
        now=now,
    )
    try:
        work = aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=now, stopped=True)
    except r["VersionConflict"]:
        work = r["work"].get_work(conn, tenant_id=tenant_id, work_id=work_id)
    return {"cancelled": cancelled, "reconcile": reconcile, "work": work}


def take_over_work(
    conn,
    *,
    tenant_id: str,
    case_id: str,
    work_id: str,
    new_owner: dict[str, Any],
    reason: str,
    now: str,
    at_takeover_snapshot: dict[str, Any] | None = None,
    cancel_unsent: bool = True,
    expected_thread: dict[str, Any] | None = None,
    expected_attempt: dict[str, Any] | None = None,
    expected_epoch: int | None = None,
) -> dict[str, Any]:
    """原子接手：同一交易取得 REPLY 與 EXECUTION 控制權、增加 owner_revision，取消未送出任務並保留已送出查核。

    ``expected_thread``／``expected_attempt``／``expected_epoch``（FV1-INTERACTION-TIMELINE）：
    呼叫端若回報自己原本查核／送出那次 claim 當時使用的 Thread、handoff attempt 與
    owner_epoch，在這把鎖內與目前鎖到的租約核對——只核對「目前 owner 剛好是同一個
    actor」不足以證明這是呼叫端原本那次查核所對應的轉移，同一個 actor 之後可能已經
    用別的 attempt 重新接手了同一個 Case；三者任一回報值與目前租約不符即拒絕，不接受
    以「目前狀態看起來像誰」反推成功。三者全部省略（皆 ``None``）時不核對，維持既有
    呼叫端（例如尚未補上這項查核的入口）既有行為——但只要呼叫端傳入了任一個預期值，
    這個 Case 卻完全沒有鎖到任何 Thread 租約可核對（``lock_case_leases()`` 回傳空
    列），同樣視為不符而拒絕，不把「有預期值、但剛好查無租約列」悄悄當成「沒有預期
    值」的既有無租約相容路徑而放行。

    租約或接手版本不符一律是 LeaseConflictError（409），呼叫端重新讀取即可。只有身分不是
    本次連線的員工，或 Case 不在本店，才是 PermissionError（403）。
    """
    from services.workbench.errors import LeaseConflictError

    r = _repos()
    leases = r["work"].lock_case_leases(conn, tenant_id, case_id)
    if leases:
        from services.conversations.ownership import database_now
        from specs.full_v1.shared.thread_scope import check_lease
        from services.conversations.handoff import HandoffEvent, apply_event
        from services.conversations.durable import read_handoff_state

        lease = leases[0]
        if (new_owner.get("actor_kind") != "EMPLOYEE"
                or conn.execute("SELECT current_setting('app.actor_id',true)").fetchone()[0] != new_owner.get("actor_id")):
            raise PermissionError("verified employee required")
        try:
            check_lease(lease, tenant_id=tenant_id, now=database_now(conn))
        except ValueError as exc:
            raise LeaseConflictError("租約已到期或不完整，請重新讀取") from exc
        if (len(leases) != 1 or lease["state"] != "HUMAN_ACTIVE"
                or lease["owner"]["id"] != new_owner["actor_id"]):
            raise LeaseConflictError("目前不是由您接手，請重新讀取")
        if (expected_thread is not None and lease["thread"] != expected_thread
                or expected_attempt is not None and lease["handoff_attempt"] != expected_attempt
                or expected_epoch is not None and lease["owner_epoch"] != expected_epoch):
            raise LeaseConflictError("租約已變動，請重新讀取")
        state = read_handoff_state(conn, tenant_id=tenant_id, case_id=case_id, for_update=True)
        event = HandoffEvent(tenant_id, case_id, lease["handoff_attempt"]["id"], "TAKEOVER", state.version)
        if apply_event(state, event).outcome != "APPLIED":
            raise LeaseConflictError("案件已由真人接手，請重新讀取")
    elif expected_thread is not None or expected_attempt is not None or expected_epoch is not None:
        # 呼叫端明確回報了它原本查核／送出那次 claim 當時使用的租約，但這個 Case
        # 目前完全沒有鎖到任何 Thread 租約（lock_case_leases() 回傳空列）——不是
        # 「沒有租約可核對，維持既有無租約行為」，是呼叫端的預期與目前狀態本身就不符，
        # 必須拒絕；不能因為沒有租約列可比對，就把「有預期值」悄悄降級成「沒有預期值」
        # 的既有相容路徑而放行續辦。
        if r["case"].get_case(conn, tenant_id=tenant_id, case_id=case_id) is None:
            raise PermissionError("case not in store")
        raise LeaseConflictError("租約已變動，請重新讀取")
    org_row = conn.execute("SELECT organization_id FROM tenant WHERE id = %s", (tenant_id,)).fetchone()
    if org_row is not None and org_row[0] is not None:
        new_rev = r["full_v1"].take_over(
            conn, tenant_id=tenant_id, case_id=case_id, work_id=work_id, owner=new_owner
        )
    else:
        new_rev = r["case"].take_over_ownership(
            conn, tenant_id=tenant_id, case_id=case_id, new_owner=new_owner
        )

    tasks = r["execution"].list_tasks_for_work(conn, tenant_id=tenant_id, work_id=work_id)
    plan = policy.plan_stop(tasks_as_dicts(tasks))
    cancelled: list[str] = []
    reconcile = list(plan.reconcile)
    if cancel_unsent:
        for task_id in plan.cancel:
            if r["execution"].cancel_unsent_task(conn, tenant_id=tenant_id, task_id=task_id) is None:
                reconcile.append(task_id)
            else:
                cancelled.append(task_id)
                conn.execute(
                    """
                    UPDATE operation_schedule SET state = 'CANCELLED'
                    WHERE tenant_id = %s AND task_id = %s AND state = 'SCHEDULED'
                    """,
                    (tenant_id, task_id),
                )

    event_payload = {
        "owner_revision": new_rev,
        "new_owner": new_owner,
        **({"thread": lease["thread"], "owner_epoch": lease["owner_epoch"],
            "handoff_attempt": lease["handoff_attempt"]} if leases else {}),
        "scopes": ["REPLY", "EXECUTION"],
        "reason": reason,
        "at_takeover_snapshot": dict(at_takeover_snapshot or {}),
        "cancelled": cancelled,
        "reconcile": reconcile,
    }
    r["work"].append_work_event(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type="work.taken_over",
        schema_version="1.0",
        payload=event_payload,
        occurred_at=now,
        resource_revision=new_rev,
    )
    _append_work_outbox(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type="work.taken_over",
        payload=event_payload,
        now=now,
        resource_revision=new_rev,
    )
    work = r["work"].get_work(conn, tenant_id=tenant_id, work_id=work_id)
    if tasks and work and work["status"] not in {"COMPLETED", "FAILED", "CANCELLED", "WAITING_INPUT", "WAITING_DECISION"}:
        work = aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=now, responsible=new_owner)
    return {
        "owner_revision": new_rev,
        "scopes": ("REPLY", "EXECUTION"),
        "cancelled": cancelled,
        "reconcile": reconcile,
        "work": work,
    }


def assert_ai_reply_allowed(
    conn, *, tenant_id: str, case_id: str, request_owner_revision: int
) -> bool:
    """檢查過期 AI 回合不得於真人接手後送出（SD-W-05）。"""
    r = _repos()
    if r["work"].lock_case_leases(conn, tenant_id, case_id):
        # 沒有擬稿 epoch 的舊入口無法授予主線回覆權。
        return False
    case = r["case"].get_case(conn, tenant_id=tenant_id, case_id=case_id)
    if case is None:
        return False
    owner_kind = (case.get("current_owner") or {}).get("actor_kind")
    if owner_kind != "AI_AGENT":
        return False
    return policy.may_emit_reply(
        case_owner_revision=case["owner_revision"],
        request_owner_revision=request_owner_revision,
    )


def return_work_to_ai(
    conn_factory: Callable[[], Any],
    *,
    tenant_id: str,
    case_id: str,
    work_id: str,
    ai_owner: dict[str, Any],
    source_reader: Callable[[], dict[str, Any]],
    ai_proposal: dict[str, Any],
    now: str,
    actor_id: str | None = None,
    expected_thread: dict[str, Any] | None = None,
    expected_attempt: dict[str, Any] | None = None,
    expected_epoch: int | None = None,
) -> dict[str, Any]:
    """交還重讀：TX1 讀接手快照 -> 交易外重讀原來源 -> 純規則比對 -> TX2 更新歸屬並寫入交還事件。

    ``expected_thread``／``expected_attempt``／``expected_epoch``：見 take_over_work() 的
    同名參數說明，這裡核對的是呼叫端原本查核／送出那次 release 當時使用的 Thread、
    handoff attempt 與 owner_epoch，必須與這把鎖目前鎖到的（AI_RESUME_PENDING）租約一致，
    不接受以「目前 owner 剛好是同一個 actor」反推成功。租約不符同樣是 LeaseConflictError。
    """
    from services.workbench.errors import LeaseConflictError

    r = _repos()

    def _open_tx(conn):
        if actor_id is not None:
            return r["full_v1"].store_transaction(conn, tenant_id=tenant_id, actor_id=actor_id)
        return r["db"].tenant_transaction(conn, tenant_id)

    with conn_factory() as conn:
        with _open_tx(conn):
            case = r["case"].get_case(conn, tenant_id=tenant_id, case_id=case_id)
            if case is None:
                raise LookupError(f"case {case_id} not found")
            leases = r["work"].lock_case_leases(conn, tenant_id, case_id)
            if leases:
                from services.conversations.ownership import database_now
                from specs.full_v1.shared.thread_scope import check_lease

                pending = leases[0]
                if ai_owner.get("actor_kind") != "AI_AGENT":
                    raise PermissionError("AI owner required")
                try:
                    check_lease(pending, tenant_id=tenant_id, now=database_now(conn))
                except ValueError as exc:
                    raise LeaseConflictError("租約已到期或不完整，請重新讀取") from exc
                if (len(leases) != 1 or pending["state"] != "AI_RESUME_PENDING"
                        or pending["owner"]["id"] != actor_id
                        or case["current_owner"] != {"actor_kind": "EMPLOYEE", "actor_id": actor_id}):
                    raise LeaseConflictError("目前沒有等待您交還的工作，請重新讀取")
                if (expected_thread is not None and pending["thread"] != expected_thread
                        or expected_attempt is not None and pending["handoff_attempt"] != expected_attempt
                        or expected_epoch is not None and pending["owner_epoch"] != expected_epoch):
                    raise LeaseConflictError("租約已變動，請重新讀取")
            elif expected_thread is not None or expected_attempt is not None or expected_epoch is not None:
                # 同 take_over_work()：呼叫端明確回報了原本查核／送出那次 release 使用的
                # 租約，但這個 Case 目前完全沒有鎖到任何 Thread 租約，不能把「有預期值」
                # 悄悄降級成既有無租約相容路徑而放行續辦。
                raise LeaseConflictError("租約已變動，請重新讀取")
            takeover_rev = case["owner_revision"]
            taken_events = r["work"].list_work_events(
                conn, tenant_id=tenant_id, work_id=work_id, event_type="work.taken_over"
            )
            taken = taken_events[-1]["payload"] if taken_events else {}
            if leases and (taken.get("owner_revision") != takeover_rev
                           or taken.get("thread") != pending["thread"]
                           or taken.get("handoff_attempt") != pending["handoff_attempt"]
                           or taken.get("owner_epoch") != pending["owner_epoch"] - 1):
                raise LeaseConflictError("接手紀錄與目前租約不符，請重新讀取")
            at_takeover = taken.get("at_takeover_snapshot") or {}

    # 外部讀取必須在資料庫交易外進行。
    human_current = source_reader()
    plan = policy.plan_return_to_ai(
        at_takeover=at_takeover,
        human_current=human_current,
        ai_proposal=ai_proposal,
    )

    with conn_factory() as conn:
        with _open_tx(conn):
            r["approval"].lock_authority(conn, tenant_id)
            if r["work"].lock_case_leases(conn, tenant_id, case_id) != leases:
                raise LeaseConflictError("交還期間租約已變動，請重新讀取")
            locked = conn.execute(
                """
                SELECT owner_revision
                FROM case_record
                WHERE tenant_id = %s AND id = %s
                FOR UPDATE
                """,
                (tenant_id, case_id),
            ).fetchone()
            if locked is None or locked[0] != takeover_rev:
                raise r["VersionConflict"](
                    f"case {case_id} owner_revision changed during return_to_ai"
                )
            resume = {}
            if leases:
                from services.conversations.ownership import LeaseEvent, apply_thread_event

                snapshot = r["work"].resume_snapshot(conn, tenant_id, case_id, pending["thread"]["id"])
                if not human_current:
                    raise ValueError("source read required")
                refs = {}

                def record_read(name, thread, epoch):
                    ref = {"tenant_id": tenant_id, "id": str(uuid.uuid4())}
                    refs[name] = ref
                    return ref

                resumed = apply_thread_event(conn, LeaseEvent(
                    event_id=str(uuid.uuid4()), thread=pending["thread"], kind="RESUME",
                    actor={"tenant_id": tenant_id, "id": ai_owner["actor_id"]},
                    attempt=pending["handoff_attempt"], expected_epoch=pending["owner_epoch"]),
                    resume_reader=record_read)
                resume = {"owner_epoch": resumed["owner_epoch"], "reads": refs, "snapshot": snapshot}
            updated_case = conn.execute(
                """
                UPDATE case_record
                SET owner_revision = owner_revision + 1, current_owner = %s
                WHERE tenant_id = %s AND id = %s AND owner_revision = %s
                RETURNING owner_revision
                """,
                (json.dumps(ai_owner), tenant_id, case_id, takeover_rev),
            ).fetchone()
            if updated_case is None:
                raise r["VersionConflict"](
                    f"case {case_id} owner_revision changed during return_to_ai"
                )
            new_rev = updated_case[0]
            org_row = conn.execute("SELECT organization_id FROM tenant WHERE id = %s", (tenant_id,)).fetchone()
            if org_row is not None and org_row[0] is not None:
                conn.execute(
                    """
                    INSERT INTO ownership (tenant_id, case_id, work_id, scope, owner_revision, actor_kind, actor_id)
                    VALUES (%s, %s, NULL, 'REPLY', %s, %s, %s),
                           (%s, %s, %s, 'EXECUTION', %s, %s, %s)
                    """,
                    (
                        tenant_id, case_id, new_rev, ai_owner["actor_kind"], ai_owner["actor_id"],
                        tenant_id, case_id, work_id, new_rev, ai_owner["actor_kind"], ai_owner["actor_id"],
                    ),
                )

            payload = {
                "owner_revision": new_rev,
                **resume,
                "ai_owner": ai_owner,
                "human_current": dict(human_current),
                "merged": plan.merged,
                "conflicts": list(plan.conflicts),
                "reread_required": plan.reread_required,
            }
            r["work"].append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="work.returned_to_ai",
                schema_version="1.0",
                payload=payload,
                occurred_at=now,
                resource_revision=new_rev,
            )
            _append_work_outbox(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="work.returned_to_ai",
                payload=payload,
                now=now,
                resource_revision=new_rev,
            )
    return {
        "owner_revision": new_rev,
        **resume,
        "merged": plan.merged,
        "conflicts": plan.conflicts,
        "reread_required": plan.reread_required,
        "human_current": dict(human_current),
    }


def _normalize_inbound_outcome(outcome: str) -> str:
    upper = outcome.upper()
    if upper in ("CONFIRMED", "LIVE_VERIFIED", "SUCCEEDED"):
        return "SUCCEEDED"
    if upper in ("REJECTED", "FAILED"):
        return "FAILED"
    if upper in ("PENDING", "WAITING"):
        return "PENDING"
    if upper == "UNKNOWN":
        return "UNKNOWN"
    if upper == "CANCELLED":
        return "CANCELLED"
    raise ValueError(f"unsupported inbound outcome: {outcome!r}")


def process_inbound_event(
    conn,
    *,
    tenant_id: str,
    task_id: str,
    event_id: str,
    source_event_id: str,
    producer: str,
    outcome: str,
    now: str,
    external_ref: str | None = None,
    source_sequence: int | None = None,
    source_revision: str | None = None,
    environment: str = "MOCK",
    connector_account_id: str | None = None,
    waiting_on: str | None = None,
    next_check_at: str | None = None,
    fail_reason: str | None = None,
    evidence_type: str | None = None,
    escalation_owner: dict[str, Any] | None = None,
    observed_sales_state: str | None = None,
    channel: str | None = None,
    listing_id: str | None = None,
    observed_payload: dict[str, Any] | None = None,
    submission_ref: str | None = None,
    reconciliation_token: str | None = None,
    business_key: str | None = None,
) -> dict[str, Any]:
    """透過 inbox 去重/衝突隔離、序列檢查、來源與操作關聯、postcondition 證據驗證及 lease/fence 套用外部事件。"""
    r = _repos()
    norm_outcome = _normalize_inbound_outcome(outcome)
    inbox_env = policy.normalize_evidence_environment(environment)
    raw_payload = {
        "task_id": task_id,
        "outcome": norm_outcome,
        "connector_account_id": connector_account_id,
        "environment": environment,
        "external_ref": external_ref,
        "listing_id": listing_id,
        "source_sequence": source_sequence,
        "source_revision": source_revision,
        "observed_sales_state": observed_sales_state,
        "channel": channel,
        "evidence_type": evidence_type,
        "observed_payload": dict(observed_payload) if isinstance(observed_payload, Mapping) else observed_payload,
        "waiting_on": waiting_on,
    }
    if submission_ref is not None:
        raw_payload["submission_ref"] = submission_ref
    if reconciliation_token is not None:
        raw_payload["reconciliation_token"] = reconciliation_token
    if business_key is not None:
        raw_payload["business_key"] = business_key
    raw_hash = _canonical_hash(raw_payload)
    inbox_result = r["outbox_inbox"].record_inbound_event(
        conn,
        tenant_id=tenant_id,
        event_id=event_id,
        connector_account_id=connector_account_id,
        environment=inbox_env,
        producer=producer,
        source_event_id=source_event_id,
        raw_hash=raw_hash,
        raw_payload=raw_payload,
    )
    if inbox_result.outcome == r["outbox_inbox"].InboxOutcome.CONFLICT:
        return {"inbox_outcome": inbox_result.outcome, "applied": False, "classification": "CONFLICT"}
    if inbox_result.outcome == r["outbox_inbox"].InboxOutcome.DUPLICATE:
        if inbox_result.row is None or inbox_result.row["processing_status"] != "RECEIVED":
            return {"inbox_outcome": inbox_result.outcome, "applied": False, "classification": "DUPLICATE"}
        inbox_event_id = str(inbox_result.row["id"])
    else:
        inbox_event_id = event_id

    task = r["execution"].get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
    if task is None:
        r["outbox_inbox"].mark_inbox_processed(conn, tenant_id=tenant_id, event_id=inbox_event_id, processed_at=now)
        return {"inbox_outcome": inbox_result.outcome, "applied": False, "classification": "TASK_NOT_FOUND"}

    work_id = str(task["work_id"])
    last_seq = r["execution"].get_last_applied_event_sequence(
        conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id
    )
    classification = policy.classify_event(
        task["status"], event_outcome=norm_outcome, event_sequence=source_sequence, last_sequence=last_seq
    )
    if classification == "STALE":
        r["work"].append_work_event(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type="execution.inbound_event_ignored_stale",
            schema_version="1.0",
            payload={
                "task_id": task_id,
                "inbox_event_id": inbox_event_id,
                "source_sequence": source_sequence,
                "last_sequence": last_seq,
                "outcome": norm_outcome,
            },
            occurred_at=now,
        )
        r["outbox_inbox"].mark_inbox_processed(conn, tenant_id=tenant_id, event_id=inbox_event_id, processed_at=now)
        return {"inbox_outcome": inbox_result.outcome, "applied": False, "classification": "STALE"}

    if classification == "CONTRADICTION":
        esc, esc_created = r["work"].create_escalation_if_absent(
            conn,
            tenant_id=tenant_id,
            escalation_id=str(uuid.uuid4()),
            work_id=work_id,
            task_id=task_id,
            reason=f"任務 {task_id} 已終態 ({task['status']}) 但收到矛盾事件 {norm_outcome}",
            owner=escalation_owner or SYSTEM_ACTOR,
            due_at=now,
        )
        contradiction_payload = {
            "task_id": task_id,
            "inbox_event_id": inbox_event_id,
            "task_status": task["status"],
            "outcome": norm_outcome,
            "source_sequence": source_sequence,
            "escalation_id": str(esc["id"]),
        }
        r["work"].append_work_event(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type="execution.inbound_event_contradiction",
            schema_version="1.0",
            payload=contradiction_payload,
            occurred_at=now,
        )
        _append_work_outbox(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type="execution.contradiction_detected",
            payload=contradiction_payload,
            now=now,
        )
        r["outbox_inbox"].mark_inbox_processed(conn, tenant_id=tenant_id, event_id=inbox_event_id, processed_at=now)
        return {
            "inbox_outcome": inbox_result.outcome,
            "applied": False,
            "classification": "CONTRADICTION",
            "escalation": esc,
            "escalation_created": esc_created,
        }

    if task["status"] in policy.UNSENT:
        r["work"].append_work_event(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type="execution.inbound_event_ignored_unsent",
            schema_version="1.0",
            payload={"task_id": task_id, "inbox_event_id": inbox_event_id, "outcome": norm_outcome},
            occurred_at=now,
        )
        r["outbox_inbox"].mark_inbox_processed(conn, tenant_id=tenant_id, event_id=inbox_event_id, processed_at=now)
        return {"inbox_outcome": inbox_result.outcome, "applied": False, "classification": "IGNORED_UNSENT"}

    events = r["work"].list_work_events(conn, tenant_id=tenant_id, work_id=work_id)
    corr = _task_correlation_context(conn, tenant_id=tenant_id, work_id=work_id, task=task, events=events)

    verification_reasons: tuple[str, ...] = ()
    verified: policy.PostconditionVerification | None = None
    if norm_outcome == "SUCCEEDED":
        verified = policy.verify_completion_postcondition(
            operation=str(task.get("operation") or ""),
            postcondition=task.get("postcondition") or {},
            request_snapshot=task.get("request_snapshot") or {},
            evidence_type=evidence_type,
            source_account=connector_account_id,
            environment=environment,
            external_ref=external_ref,
            listing_id=listing_id,
            source_revision=source_revision,
            observed_sales_state=observed_sales_state,
            channel=channel,
            observed_payload=observed_payload,
            expected_account_id=corr["expected_account_id"],
            expected_environment=corr["expected_environment"],
            submission_ref=submission_ref,
            reconciliation_token=reconciliation_token,
            business_key=business_key,
            expected_external_ref=corr["expected_external_ref"],
            expected_reconciliation_token=corr["expected_reconciliation_token"],
            expected_business_key=corr["expected_business_key"],
            other_task_external_refs=corr["other_task_external_refs"],
            other_task_reconciliation_tokens=corr["other_task_reconciliation_tokens"],
        )
        if not verified.valid:
            verification_reasons = verified.reasons
    else:
        verification_reasons = policy.verify_inbound_source_and_correlation(
            operation=str(task.get("operation") or ""),
            postcondition=task.get("postcondition") or {},
            request_snapshot=task.get("request_snapshot") or {},
            source_account=connector_account_id,
            environment=environment,
            external_ref=external_ref,
            listing_id=listing_id,
            submission_ref=submission_ref,
            reconciliation_token=reconciliation_token,
            business_key=business_key,
            channel=channel,
            observed_payload=observed_payload,
            expected_account_id=corr["expected_account_id"],
            expected_environment=corr["expected_environment"],
            expected_external_ref=corr["expected_external_ref"],
            expected_reconciliation_token=corr["expected_reconciliation_token"],
            expected_business_key=corr["expected_business_key"],
            other_task_external_refs=corr["other_task_external_refs"],
            other_task_reconciliation_tokens=corr["other_task_reconciliation_tokens"],
        )

    lease = r["execution"].acquire_lease(
        conn,
        tenant_id=tenant_id,
        task_id=task_id,
        holder=f"inbox:{producer}",
        now=now,
        lease_until=next_check_at or now,
        allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN", "VERIFYING"),
    )
    if lease is None:
        return {"inbox_outcome": inbox_result.outcome, "applied": False, "classification": "LEASE_CONTENDED"}

    fence = lease["lease_fence_token"]
    attempt_id = str(uuid.uuid4())
    r["execution"].record_attempt(
        conn,
        tenant_id=tenant_id,
        attempt_id=attempt_id,
        task_id=task_id,
        attempt_no=r["execution"].next_attempt_no(conn, tenant_id=tenant_id, task_id=task_id),
        attempt_kind="VERIFY",
        fence_token=fence,
        request_hash=lease["request_hash"],
        started_at=now,
        request_ref=inbox_event_id,
    )

    if verification_reasons:
        untrusted_source = bool(set(verification_reasons) & _UNTRUSTED_OR_UNATTRIBUTED_REASONS)
        safe_ext_ref = None if untrusted_source else policy.validate_external_id(external_ref)
        if norm_outcome == "SUCCEEDED" and not untrusted_source and lease["status"] != "UNKNOWN":
            new_task_status = "VERIFYING"
        elif lease["status"] in ("UNKNOWN", "WAITING", "VERIFYING"):
            new_task_status = lease["status"]
        else:
            new_task_status = "VERIFYING"
        obs_outcome = "UNKNOWN" if new_task_status == "UNKNOWN" else "PENDING"
        r["execution"].append_observation(
            conn,
            tenant_id=tenant_id,
            attempt_id=attempt_id,
            sequence=1,
            observed_at=now,
            transport_result="RESPONSE_RECEIVED",
            outcome=obs_outcome,
            external_ref=safe_ext_ref,
            evidence_ref=None,
        )
        next_run = next_check_at or now
        updated_task = r["execution"].update_task_status(
            conn,
            tenant_id=tenant_id,
            task_id=task_id,
            expected_revision=lease["revision"],
            new_status=new_task_status,
            fence_token=fence,
            next_run_at=next_run,
        )
        sched_state = "UNKNOWN" if new_task_status == "UNKNOWN" else "PENDING"
        conn.execute(
            """
            UPDATE operation_schedule SET state = %s
            WHERE tenant_id = %s AND task_id = %s AND state NOT IN ('DONE', 'CANCELLED')
            """,
            (sched_state, tenant_id, task_id),
        )
        verify_payload = {
            "task_id": task_id,
            "inbox_event_id": inbox_event_id,
            "source_sequence": source_sequence,
            "outcome": norm_outcome,
            "external_ref": safe_ext_ref,
            "verification_reasons": list(verification_reasons),
            "requires_reconcile": True,
        }
        r["work"].append_work_event(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type="execution.inbound_verification_required",
            schema_version="1.0",
            payload=verify_payload,
            occurred_at=now,
        )
        _append_work_outbox(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            event_type="execution.inbound_verification_required",
            payload=verify_payload,
            now=now,
        )
        r["outbox_inbox"].mark_inbox_processed(conn, tenant_id=tenant_id, event_id=inbox_event_id, processed_at=now)
        r["execution"].release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
        work = aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=now)
        return {
            "inbox_outcome": inbox_result.outcome,
            "applied": False,
            "classification": "NEEDS_VERIFICATION",
            "verification_reasons": verification_reasons,
            "task": updated_task,
            "work": work,
            "evidence": None,
        }

    obs_outcome = "SUCCEEDED" if norm_outcome == "SUCCEEDED" else ("FAILED" if norm_outcome in ("FAILED", "CANCELLED") else norm_outcome)
    evidence_obj = None
    evidence_ref_str = None
    resolved_external_ref = external_ref
    if norm_outcome == "SUCCEEDED" and verified is not None:
        ev_id = str(uuid.uuid4())
        resolved_external_ref = verified.external_ref
        evidence_obj = r["work"].create_completion_evidence(
            conn,
            tenant_id=tenant_id,
            evidence_id=ev_id,
            work_id=work_id,
            task_id=task_id,
            evidence_type=verified.evidence_type or "CHANNEL_PUBLICATION_READBACK",
            source_account=verified.source_account,
            environment=verified.environment or "MOCK",
            external_ref=verified.external_ref or "",
            source_revision=verified.source_revision,
            observed_at=now,
            verified_at=now,
            payload_ref=f"inbox:{inbox_event_id}",
            payload_hash=raw_hash,
            verifier_version="execution-inbound-v1",
        )
        evidence_ref_str = ev_id

    r["execution"].append_observation(
        conn,
        tenant_id=tenant_id,
        attempt_id=attempt_id,
        sequence=1,
        observed_at=now,
        transport_result="RESPONSE_RECEIVED",
        outcome=obs_outcome,
        external_ref=resolved_external_ref,
        evidence_ref=evidence_ref_str,
    )

    new_task_status = {
        "SUCCEEDED": "DONE",
        "FAILED": "FAILED",
        "CANCELLED": "FAILED",
        "PENDING": "WAITING",
        "UNKNOWN": "UNKNOWN",
    }[norm_outcome]
    next_run = None if new_task_status in policy.TERMINAL else (next_check_at or now)
    updated_task = r["execution"].update_task_status(
        conn,
        tenant_id=tenant_id,
        task_id=task_id,
        expected_revision=lease["revision"],
        new_status=new_task_status,
        fence_token=fence,
        next_run_at=next_run,
    )
    sched_state = {
        "DONE": "DONE",
        "FAILED": "CANCELLED",
        "WAITING": "PENDING",
        "UNKNOWN": "UNKNOWN",
    }[new_task_status]
    conn.execute(
        """
        UPDATE operation_schedule SET state = %s
        WHERE tenant_id = %s AND task_id = %s AND state NOT IN ('DONE', 'CANCELLED')
        """,
        (sched_state, tenant_id, task_id),
    )

    applied_payload = {
        "task_id": task_id,
        "inbox_event_id": inbox_event_id,
        "source_sequence": source_sequence,
        "outcome": norm_outcome,
        "external_ref": resolved_external_ref,
        "waiting_on": waiting_on,
        "fail_reason": fail_reason or ("external rejected" if new_task_status == "FAILED" else None),
    }
    recorded_sub_ref = policy.extract_submission_ref(
        observed_payload if isinstance(observed_payload, Mapping) else None,
        submission_ref=submission_ref,
    )
    if recorded_sub_ref is not None:
        applied_payload["submission_ref"] = recorded_sub_ref
    elif external_ref is not None and resolved_external_ref is not None and external_ref != resolved_external_ref:
        applied_payload["submission_ref"] = policy.validate_external_id(external_ref) or external_ref
    r["work"].append_work_event(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type="execution.inbound_event_applied",
        schema_version="1.0",
        payload=applied_payload,
        occurred_at=now,
    )
    _append_work_outbox(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type="execution.verified" if new_task_status == "DONE" else "execution.inbound_event_applied",
        payload=applied_payload,
        now=now,
    )
    r["outbox_inbox"].mark_inbox_processed(conn, tenant_id=tenant_id, event_id=inbox_event_id, processed_at=now)
    r["execution"].release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
    work = aggregate_work(conn, tenant_id=tenant_id, work_id=work_id, now=now)
    return {
        "inbox_outcome": inbox_result.outcome,
        "applied": True,
        "classification": "APPLY",
        "task": updated_task,
        "work": work,
        "evidence": evidence_obj,
    }


def _extract_scoped_ref_id(ref: Any, *, tenant_id: str) -> str | None:
    if isinstance(ref, dict):
        ref_tenant = ref.get("tenant_id")
        if ref_tenant is not None and str(ref_tenant) != str(tenant_id):
            return None
        raw = ref.get("id")
    else:
        raw = ref
    if raw is None:
        return None
    try:
        return str(uuid.UUID(str(raw)))
    except ValueError:
        return None


def _default_schedule_auth_check(
    conn,
    *,
    tenant_id: str,
    work: dict[str, Any],
    task: dict[str, Any],
    as_of: str,
    authorization_factory: Callable[[Any, str], Any] | None = None,
    check_task_binding: bool = False,
) -> tuple[bool, bool]:
    """Fail-closed 授權與批准內容核對：缺 authorization、跨租戶、過期、撤回或內容不符皆拒絕。

    ``check_task_binding`` 供執行層派送使用。發布排程傳入自行組出的渠道單項，不適用任務綁定。
    """
    from services.authorization import canonical_json
    from services.authorization.temporal import is_at_or_before

    r = _repos()
    auth_ctx = work.get("authority_context") or {}
    auth_ref = auth_ctx.get("execution_authorization_id")
    if not auth_ref:
        return False, False
    auth_id = _extract_scoped_ref_id(auth_ref, tenant_id=tenant_id)
    if auth_id is None:
        return False, False
    row = conn.execute(
        """
        SELECT work_id, capabilities, approval_refs, grant_refs, expiry, manifest_hash, policy_versions
        FROM execution_authorization
        WHERE tenant_id = %s AND id = %s
        """,
        (tenant_id, auth_id),
    ).fetchone()
    if row is None:
        return False, False
    auth_work_id, capabilities, approval_refs, grant_refs, expiry, _manifest_hash, policy_versions = row
    if str(auth_work_id) != str(work["id"]):
        return False, False
    if not isinstance(capabilities, list) or task.get("operation") not in capabilities:
        return False, False
    approval_list = list(approval_refs or [])
    grant_list = list(grant_refs or [])
    if not approval_list and not grant_list:
        return False, False
    if expiry is not None and is_at_or_before(_iso(expiry), as_of):
        return False, True

    snapshot = task.get("request_snapshot")
    if not isinstance(snapshot, dict):
        return True, False
    if canonical_json.payload_hash(snapshot) != task.get("request_hash"):
        return True, False
    if snapshot.get("expires_at") is not None and is_at_or_before(_iso(snapshot["expires_at"]), as_of):
        return False, True
    if policy_versions and snapshot.get("service_or_policy_version") is not None:
        if snapshot["service_or_policy_version"] not in policy_versions:
            return False, False

    # 暫停、撤回、到期、批准人權限與適用範圍一律由授權模組判斷，與 mark_dispatched 同一套規則。
    if any(_extract_scoped_ref_id(ref, tenant_id=tenant_id) is None for ref in approval_list + grant_list):
        return False, True
    if authorization_factory is not None:
        authorization_service = authorization_factory(conn, tenant_id)
    else:
        from services.authorization.repository import PostgresAuthorizationRepository
        from services.authorization.service import AuthorizationService
        from services.workbench.repository import WorkbenchAuthority

        authorization_service = AuthorizationService(
            PostgresAuthorizationRepository(conn, tenant_id=tenant_id, authority=WorkbenchAuthority(conn, tenant_id))
        )
    if not authorization_service.is_execution_authorization_effective(
        tenant_id=tenant_id,
        authorization_id=auth_id,
        now=as_of,
        child_task_id={"tenant_id": tenant_id, "id": str(task["id"])} if check_task_binding else None,
        check_task_binding=check_task_binding,
    ):
        return False, True

    if approval_list:
        for ref in approval_list:
            ref_id = _extract_scoped_ref_id(ref, tenant_id=tenant_id)
            if ref_id is None:
                return False, False
            approval = r["approval"].get_approval_record(conn, tenant_id=tenant_id, approval_id=ref_id)
            if approval is None:
                return False, False
            scope_manifest = approval.get("scope_manifest")
            if isinstance(scope_manifest, list) and scope_manifest and isinstance(scope_manifest[0], dict):
                if task.get("kind") == "GROUP":
                    if task.get("request_hash") != approval.get("payload_hash"):
                        return True, False
                else:
                    allowed_hashes = {canonical_json.payload_hash(item) for item in scope_manifest}
                    if task.get("request_hash") not in allowed_hashes:
                        return True, False
            else:
                return False, False
    return True, True


def _resolve_target_account_id(
    *, tenant_id: str, task: dict[str, Any], schedule_account_id: str | None = None
) -> str | None:
    snapshot = task.get("request_snapshot")
    snap_account_id: str | None = None
    if isinstance(snapshot, dict):
        raw_account = None
        for key in ("account", "account_id", "source_account_id"):
            if key in snapshot and snapshot.get(key) is not None:
                raw_account = snapshot.get(key)
                break
        if raw_account is not None:
            snap_account_id = _extract_scoped_ref_id(raw_account, tenant_id=tenant_id)
            if snap_account_id is None:
                return None
    sched_id: str | None = None
    if schedule_account_id is not None:
        sched_id = _extract_scoped_ref_id(schedule_account_id, tenant_id=tenant_id)
        if sched_id is None:
            return None
    if snap_account_id is not None and sched_id is not None and snap_account_id != sched_id:
        return None
    return snap_account_id or sched_id


def _default_capability_check(
    conn,
    *,
    tenant_id: str,
    work: dict[str, Any],
    task: dict[str, Any],
    as_of: str,
    schedule_account_id: str | None = None,
) -> bool:
    """Fail-closed 能力證據核對：依租戶、目標帳號、操作、環境、適用版本與 checked_at<=as_of 查詢，缺證據一律拒絕。"""
    target_account_id = _resolve_target_account_id(
        tenant_id=tenant_id, task=task, schedule_account_id=schedule_account_id
    )
    if target_account_id is None:
        return False

    snapshot = task.get("request_snapshot") if isinstance(task.get("request_snapshot"), dict) else {}
    contract_version = (
        snapshot.get("contract_version")
        or snapshot.get("service_or_policy_version")
        or task.get("postcondition_version")
    )
    if not isinstance(contract_version, str) or not contract_version.strip():
        return False
    api_product_version = snapshot.get("api_product_version")
    if api_product_version is not None and (not isinstance(api_product_version, str) or not api_product_version.strip()):
        return False

    env_row = conn.execute("SELECT environment FROM tenant WHERE id = %s", (tenant_id,)).fetchone()
    if env_row is None or not env_row[0]:
        return False
    tenant_env = str(env_row[0]).upper()

    row = conn.execute(
        """
        SELECT support, authorization_state, merchant_consent, operational_availability,
               production_enabled, environment, evidence_ref
        FROM capability_evidence
        WHERE tenant_id = %s
          AND account_id = %s
          AND operation = %s
          AND environment = %s
          AND contract_version = %s
          AND checked_at <= %s
          AND (%s::text IS NULL OR api_product_version = %s)
        ORDER BY checked_at DESC
        LIMIT 1
        """,
        (
            tenant_id,
            target_account_id,
            task["operation"],
            tenant_env,
            contract_version,
            as_of,
            api_product_version,
            api_product_version,
        ),
    ).fetchone()
    if row is None:
        return False
    support, auth_state, consent, availability, prod_enabled, env, evidence_ref = row
    if (support, auth_state, consent, availability) != ("SUPPORTED", "ACTIVE", "GRANTED", "AVAILABLE"):
        return False
    if not evidence_ref or not str(evidence_ref).strip():
        return False
    if str(env).upper() == "PRODUCTION" and not bool(prod_enabled):
        return False
    return True


def _record_gate_event(
    conn,
    *,
    tenant_id: str,
    work_id: str,
    event_type: str,
    payload: dict[str, Any],
    occurred_at: str,
) -> None:
    r = _repos()
    r["work"].append_work_event(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type=event_type,
        schema_version="1.0",
        payload=payload,
        occurred_at=occurred_at,
    )
    _append_work_outbox(
        conn,
        tenant_id=tenant_id,
        work_id=work_id,
        event_type=event_type,
        payload=payload,
        now=occurred_at,
    )


def record_schedule_blocked(
    conn,
    *,
    tenant_id: str,
    work_id: str,
    task_id: str,
    business_key: str,
    reasons: tuple[str, ...],
    occurred_at: str,
    escalation_owner: dict[str, Any] | None = None,
) -> None:
    """記錄閘道和閘道後授權拒絕共用的可下游消費結果。"""
    r = _repos()
    _record_gate_event(
        conn, tenant_id=tenant_id, work_id=work_id,
        event_type="execution.schedule_blocked",
        payload={"task_id": task_id, "business_key": business_key, "action": "BLOCK", "reasons": list(reasons)},
        occurred_at=occurred_at,
    )
    if escalation_owner is not None:
        r["work"].create_escalation_if_absent(
            conn, tenant_id=tenant_id, escalation_id=str(uuid.uuid4()), work_id=work_id,
            task_id=task_id, reason=f"排程任務 {business_key} 因 {','.join(reasons)} 停止自動派送",
            owner=escalation_owner, due_at=occurred_at,
        )


def validate_dispatch_preconditions(
    conn,
    *,
    tenant_id: str,
    work: dict[str, Any],
    task: dict[str, Any],
    now: str,
    as_of: str | None = None,
    auth_checker: Callable[[dict[str, Any], dict[str, Any]], tuple[bool, bool]] | None = None,
    capability_checker: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
    escalation_owner: dict[str, Any] | None = None,
    lock_rows: bool = True,
    record_events: bool = True,
    authorization_factory: Callable[[Any, str], Any] | None = None,
) -> dict[str, Any]:
    """共同派送前驗證閘道（TX1 與排程重驗共用）。

    驗證順序：
    1. （lock_rows=True 時）取得 tenant authorization advisory lock 並重讀 task/work，
       避免與並發派送或撤權產生 TOCTOU 與錯誤鎖序。
    2. 終態回 NONE，已送出（EXECUTING/WAITING/UNKNOWN/VERIFYING）一律回 RECONCILE。
    3. 確認 task.next_run_at <= as_of。
    4. 若有 operation_schedule（不鎖排程列以免與 stop_work 死鎖），確認 state/due_at 與最新有效 source_version。
    5. 核對 Case owner_revision（lock_rows=True 時 FOR SHARE）。
    6. 核對授權/批准內容 hash 與目標帳號+版本 capability_evidence（缺證據一律 fail-closed）。
    """
    from services.authorization.temporal import is_at_or_before

    r = _repos()
    effective_as_of = as_of or now
    task_id = str(task["id"])
    work_id = str(work["id"])

    if lock_rows:
        r["approval"].lock_authority(conn, tenant_id)
        reloaded_task = r["execution"].get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
        if reloaded_task is None:
            return {"action": "NONE", "outcome": "TASK_NOT_FOUND", "reasons": ("TASK_NOT_FOUND",), "task": task}
        task = reloaded_task
        reloaded_work = r["work"].get_work(conn, tenant_id=tenant_id, work_id=work_id)
        if reloaded_work is None:
            return {"action": "NONE", "outcome": "WORK_NOT_FOUND", "reasons": ("WORK_NOT_FOUND",), "task": task}
        work = reloaded_work

    if task["status"] in policy.TERMINAL:
        return {"action": "NONE", "outcome": f"ALREADY_{task['status']}", "reasons": (), "task": task}
    if task["status"] in policy.SENT_OPEN:
        return {"action": "RECONCILE", "outcome": "RECONCILE", "reasons": (), "task": task}

    next_run_at = _iso(task.get("next_run_at"))
    if next_run_at is not None and not is_at_or_before(next_run_at, effective_as_of):
        return {"action": "NOT_DUE", "outcome": "NOT_DUE", "reasons": ("NOT_DUE",), "task": task}

    sched_row = conn.execute(
        """
        SELECT s.state, s.due_at, v.account_id, v.usage, v.confirmed, v.valid_until, v.observed_at,
               EXISTS (
                   SELECT 1 FROM source_version n
                   WHERE n.tenant_id = v.tenant_id AND n.id = v.id AND n.revision > v.revision
               ) AS has_newer_version
        FROM operation_schedule s
        JOIN source_version v
          ON (s.tenant_id, s.source_version_id, s.source_version_revision)
           = (v.tenant_id, v.id, v.revision)
        WHERE s.tenant_id = %s AND s.task_id = %s
        """,
        (tenant_id, task_id),
    ).fetchone()

    schedule_state = "SCHEDULED"
    source_ok = True
    schedule_account_id: str | None = None
    if sched_row is not None:
        s_state, s_due_at, v_account_id, v_usage, v_confirmed, v_valid_until, v_observed_at, has_newer = sched_row
        schedule_state = str(s_state)
        schedule_account_id = str(v_account_id)
        if schedule_state in ("DONE", "CANCELLED"):
            return {"action": "NONE", "outcome": f"SCHEDULE_{schedule_state}", "reasons": (), "task": task}
        if schedule_state != "SCHEDULED":
            return {"action": "RECONCILE", "outcome": "RECONCILE", "reasons": (), "task": task}
        due_iso = _iso(s_due_at)
        if due_iso is not None and not is_at_or_before(due_iso, effective_as_of):
            return {"action": "NOT_DUE", "outcome": "NOT_DUE", "reasons": ("NOT_DUE",), "task": task}
        valid_until_iso = _iso(v_valid_until)
        observed_iso = _iso(v_observed_at)
        source_ok = (
            v_usage == "ACTIVE"
            and bool(v_confirmed)
            and (valid_until_iso is None or not is_at_or_before(valid_until_iso, effective_as_of))
            and (observed_iso is None or is_at_or_before(observed_iso, effective_as_of))
            and not bool(has_newer)
        )

    case_id = str(work["case_id"])
    try:
        r["work"].check_work_fence(conn, tenant_id, work_id)
    except PermissionError:
        return {"action": "BLOCK", "outcome": "STALE_OWNER", "reasons": ("REPLY_LEASE",), "task": task}
    if lock_rows:
        case_row = conn.execute(
            """
            SELECT owner_revision
            FROM case_record
            WHERE tenant_id = %s AND id = %s
            FOR SHARE
            """,
            (tenant_id, case_id),
        ).fetchone()
        case_rev = case_row[0] if case_row is not None else None
    else:
        case = r["case"].get_case(conn, tenant_id=tenant_id, case_id=case_id)
        case_rev = case["owner_revision"] if case is not None else None

    owner_ok = case_rev is not None and case_rev == task["owner_revision"]
    if auth_checker is not None:
        auth_ok, hash_ok = auth_checker(task, work)
    else:
        auth_ok, hash_ok = _default_schedule_auth_check(
            conn, tenant_id=tenant_id, work=work, task=task, as_of=effective_as_of,
            authorization_factory=authorization_factory,
            check_task_binding=True,
        )
    if capability_checker is not None:
        cap_ok = bool(capability_checker(task, work))
    else:
        cap_ok = _default_capability_check(
            conn,
            tenant_id=tenant_id,
            work=work,
            task=task,
            as_of=effective_as_of,
            schedule_account_id=schedule_account_id,
        )

    decision = policy.revalidate_schedule(
        task_status=task["status"],
        schedule_state=schedule_state,
        authorization_valid=auth_ok,
        approval_hash_matches=hash_ok,
        source_revision_current=source_ok,
        owner_revision_matches=owner_ok,
        capability_available=cap_ok,
    )

    if decision.action == "REASSESS":
        if record_events:
            _record_gate_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="execution.schedule_reassess_required",
                payload={
                    "task_id": task_id,
                    "business_key": task["business_key"],
                    "action": decision.action,
                    "reasons": list(decision.reasons),
                },
                occurred_at=effective_as_of,
            )
        return {"action": "REASSESS", "outcome": "REASSESS_REQUIRED", "reasons": decision.reasons, "task": task}

    if decision.action == "BLOCK":
        reasons = set(decision.reasons)
        if "OWNER_REVISION_STALE" in reasons:
            outcome = "BLOCKED_OWNER_CHANGED"
        elif reasons & {"AUTHORIZATION_INVALID", "APPROVAL_CONTENT_CHANGED"}:
            outcome = "BLOCKED_AUTHORIZATION"
        else:
            outcome = "BLOCKED_CAPABILITY"
        if record_events:
            if "OWNER_REVISION_STALE" in reasons:
                r["work"].append_work_event(
                    conn,
                    tenant_id=tenant_id,
                    work_id=work_id,
                    event_type="execution.blocked_owner_changed",
                    schema_version="1.0",
                    payload={
                        "task_id": task_id,
                        "case_owner_revision": case_rev,
                        "task_owner_revision": task["owner_revision"],
                    },
                    occurred_at=effective_as_of,
                )
            record_schedule_blocked(
                conn, tenant_id=tenant_id, work_id=work_id, task_id=task_id,
                business_key=task["business_key"], reasons=tuple(decision.reasons),
                occurred_at=effective_as_of, escalation_owner=escalation_owner,
            )
        return {"action": "BLOCK", "outcome": outcome, "reasons": decision.reasons, "task": task}

    return {
        "action": decision.action,
        "outcome": decision.action,
        "reasons": decision.reasons,
        "owner_revision": case_rev,
        "task": task,
    }


def evaluate_due_schedules(
    conn,
    *,
    tenant_id: str,
    as_of: str,
    auth_checker: Callable[[dict[str, Any], dict[str, Any]], tuple[bool, bool]] | None = None,
    capability_checker: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
    escalation_owner: dict[str, Any] | None = None,
    authorization_factory: Callable[[Any, str], Any] | None = None,
) -> list[dict[str, Any]]:
    """對 operation_schedule 到期項目重新驗證授權、owner_revision、目標帳號與版本能力及來源版本。"""
    r = _repos()
    due_rows = r["full_v1"].due_operations(conn, as_of=as_of)
    decisions: list[dict[str, Any]] = []
    for row in due_rows:
        task_id = str(row["task_id"])
        work_id = str(row["work_id"])
        task = r["execution"].get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
        work = r["work"].get_work(conn, tenant_id=tenant_id, work_id=work_id)
        if task is None or work is None:
            continue
        gate = validate_dispatch_preconditions(
            conn,
            tenant_id=tenant_id,
            work=work,
            task=task,
            now=as_of,
            as_of=as_of,
            auth_checker=auth_checker,
            capability_checker=capability_checker,
            escalation_owner=escalation_owner,
            lock_rows=False,
            record_events=True,
            authorization_factory=authorization_factory,
        )
        decisions.append({
            "task_id": task_id,
            "work_id": work_id,
            "business_key": task["business_key"],
            "action": gate["action"],
            "reasons": gate["reasons"],
        })
    return decisions


def check_overdue_deadlines(
    conn,
    *,
    tenant_id: str,
    now: str,
    owner: dict[str, Any],
    escalation_due_at: str | None = None,
) -> list[dict[str, Any]]:
    """逾期仍為 WAITING／UNKNOWN 的任務建立冪等 Escalation，不直接改成 FAILED。"""
    r = _repos()
    created: list[dict[str, Any]] = []
    for task in r["execution"].list_tasks_overdue_for_escalation(conn, tenant_id=tenant_id, now=now):
        esc, is_new = r["work"].create_escalation_if_absent(
            conn,
            tenant_id=tenant_id,
            escalation_id=str(uuid.uuid4()),
            work_id=str(task["work_id"]),
            task_id=str(task["id"]),
            reason=f"{task['operation']} 已超過查核期限 {task['deadline']}，目前仍為 {task['status']}",
            owner=owner,
            due_at=escalation_due_at or now,
        )
        if is_new:
            created.append(esc)
    return created


def tasks_as_dicts(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"id": str(t["id"]), "status": t["status"], "kind": t["kind"]} for t in tasks]
