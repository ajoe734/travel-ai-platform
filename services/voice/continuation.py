"""只回報原任務與下一步。外部查核沿用執行層及原操作識別。"""
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from db.repository import case_repository, outbox_inbox_repository, voice_repository
from .errors import VoiceSessionNotFound
from .transfer_followup import GrantLookup, reply_plan


def action_summary(action: dict[str, Any]) -> dict[str, Any]:
    status = action["status"]
    if status in {"NEW", "VALIDATING", "READY"}:
        step, text = "REVALIDATE", "尚未送出，須重新核對需求及授權。"
    elif status == "WAITING":
        step, text = "WAIT_SOURCE", "等待來源回覆，請勿重送。"
    elif status == "DONE":
        step, text = "READ_RESULT", "操作已完成，請讀取原結果。"
    elif status in {"FAILED", "CANCELLED"}:
        step, text = "READ_RESULT", "操作失敗。" if status == "FAILED" else "操作已取消。"
    else:
        step, text = "RECONCILE", "正在核對原操作結果，請勿重送。"
    return dict(action, next_step=step, text=text)


def continuation(conn: Any, session: dict[str, Any], reason: str, lookup: GrantLookup | None):
    tenant, case_id, sid = session["tenant_id"], session["case_id"], session["id"]
    case = case_repository.get_case(conn, tenant_id=tenant, case_id=case_id)
    if case is None:
        raise VoiceSessionNotFound("case not found")
    actions = [action_summary(row) for row in voice_repository.case_actions(
        conn, tenant_id=tenant, case_id=case_id,
    )]
    grant = lookup(tenant, case_id, sid) if lookup else None
    now = datetime.now(timezone.utc)
    plan = reply_plan(grant, tenant_id=tenant, case_id=case_id, session_id=sid, now=now)
    summary = dict(case_id=case_id, session_id=sid, demand_revision=case["demand_revision"],
                   owner_revision=case["owner_revision"], responsible=case["current_owner"],
                   actions=actions, reply_plan=plan, reason=reason, next_step=case["next_step"])
    if actions and reason != "RESUMED":
        outbox_inbox_repository.append_outbox_event(
            conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="VoiceContinuation",
            aggregate_id=str(uuid4()), sequence=1, event_type="VoiceContinuationRequested",
            schema_version="1", correlation_id=sid, resource_revision=case["demand_revision"],
            occurred_at=now.isoformat(), payload=summary,
        )
    return summary
