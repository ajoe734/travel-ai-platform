"""原案接續只記錄聯絡安排，不發出外呼或通知。"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from db.repository import case_repository, work_repository


@dataclass(frozen=True)
class ContactGrant:
    """本地授權來源查得的有效回覆範圍，不接受工具傳入。"""
    tenant_id: str
    case_id: str
    session_id: str
    channel: str
    contact_ref: str
    grant_ref: str
    expires_at: datetime


GrantLookup = Callable[[str, str, str], ContactGrant | None]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def reply_plan(lookup: GrantLookup | None, *, tenant_id: str, case_id: str, session_id: str,
               clock: Callable[[], datetime]) -> tuple[datetime, dict[str, str]]:
    """查回授權後才取時，回覆安排與其事件沿用同一時間。"""
    grant = lookup(tenant_id, case_id, session_id) if lookup is not None else None
    now = clock()
    if (isinstance(grant, ContactGrant)
            and (grant.tenant_id, grant.case_id, grant.session_id) == (tenant_id, case_id, session_id)
            and grant.channel in ("CALLBACK", "MESSAGE")
            and isinstance(grant.contact_ref, str) and grant.contact_ref.strip()
            and isinstance(grant.grant_ref, str) and grant.grant_ref.strip()
            and isinstance(grant.expires_at, datetime) and grant.expires_at.utcoffset() is not None
            and grant.expires_at > now):
        return now, {"mode": grant.channel, "contact_ref": grant.contact_ref,
                     "grant_ref": grant.grant_ref, "expires_at": grant.expires_at.isoformat()}
    return now, {"mode": "IN_SESSION_ONLY"}


def retain_followup(conn: Any, *, tenant_id: str, case_id: str, session_id: str,
                    transfer_id: str, reason: str, provider_result_ref: str | None,
                    lookup: GrantLookup | None, clock: Callable[[], datetime]) -> None:
    # 呼叫端已鎖住 transfer、session 與原案。以同一識別對應唯一 Work。
    case = case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id)
    if case is None:
        raise RuntimeError("transfer case unavailable")
    now, plan = reply_plan(lookup, tenant_id=tenant_id, case_id=case_id, session_id=session_id, clock=clock)
    work_repository.create_work(
        conn, tenant_id=tenant_id, work_id=transfer_id, case_id=case_id,
        work_type="VOICE_TRANSFER_FOLLOWUP", objective="接續原案並確認旅客收到回覆",
        principal=case["current_owner"], completion_contract_version="voice-followup.v1",
        completion_conditions=[{"condition_id": "reply_delivered", "description": "取得原案回覆送達證據"}],
    )
    work_repository.append_work_event(
        conn, tenant_id=tenant_id, work_id=transfer_id, event_type="VoiceTransferFollowupRequested",
        schema_version="1", correlation_id=session_id, causation_id=transfer_id,
        occurred_at=now.isoformat(), resource_revision=1,
        payload={"case_id": case_id, "session_id": session_id, "transfer_id": transfer_id,
                 "case_type": case["case_type"], "demand_revision": case["demand_revision"],
                 "owner_revision": case["owner_revision"], "next_step": case["next_step"],
                 "responsible": case["current_owner"], "reason": reason,
                 "provider_result_ref": provider_result_ref, "reply_plan": plan},
    )
