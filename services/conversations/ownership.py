"""Thread 回覆租約判定與交易入口。

事件由可信服務核實來源、角色及證據歸屬後封裝，不能由模型或渠道原文直接建構。
回覆租約不授權交易。已受理操作走 check_tool_result 與原鍵查核，
即使換手也不重新提交。
"""
from copy import deepcopy
from dataclasses import dataclass, replace

from services.ops.reply_fence_metrics import observe_rejection
from specs.full_v1.shared.thread_scope import _time, _validate, check_lease, check_proposal
from specs.full_v1.shared.validation import validate


@dataclass(frozen=True, kw_only=True)
class LeaseEvent:
    """證據須對應本事件的 tenant、Thread、attempt、actor 和 expected_epoch。

    CLAIM 由 inbox／PBX 提供已核實的認領及接通紀錄。RETURN 的 actor 是
    交還者，RESUME 的 actor 是重讀後可接續的 AI。event_id 由來源去重。
    """
    event_id: str
    thread: dict
    expected_epoch: int
    kind: str
    attempt: dict | None = None
    actor: dict | None = None
    source: str | None = None
    accepted_evidence: dict | None = None
    connected_evidence: dict | None = None
    updates_read: dict | None = None
    work_read: dict | None = None
    authorization_read: dict | None = None
    suspended_until: str | None = None


def _check_current(current, *, tenant_id, now, thread, expected_epoch, observe_reply=False):
    check_lease(current, tenant_id=tenant_id, now=now)
    if thread != current["thread"] or type(expected_epoch) is not int:
        raise ValueError("stale thread or epoch")
    if expected_epoch != current["owner_epoch"]:
        if observe_reply and 0 < expected_epoch < current["owner_epoch"]:
            observe_rejection(current["tenant_id"], "STALE_OWNER_EPOCH")
        raise ValueError("stale thread or epoch")


def _check_event_epoch(current, event, tenant_id, now):
    if event.kind != "EXPIRE":
        _check_current(current, tenant_id=tenant_id, now=now, thread=event.thread,
                       expected_epoch=event.expected_epoch)
        return
    _validate("OwnerLease", current, tenant_id)
    if (type(event.expected_epoch) is not int or current["owner_epoch"] != event.expected_epoch
            or event.thread != current["thread"] or _time(now) < _time(current["expires_at"])
            or not event.suspended_until):
        raise ValueError("expiry fence")


def transition_lease(current, event: LeaseEvent, *, tenant_id: str, now: str,
                     applied_event_ids: frozenset[str]) -> dict:
    """回傳待條件寫入的新 OwnerLease。忙線、未接與斷線維持原快照，不續期。"""
    _check_event_epoch(current, event, tenant_id, now)
    if (not isinstance(event.event_id, str) or not event.event_id.strip()
            or not isinstance(applied_event_ids, frozenset) or event.event_id in applied_event_ids):
        raise ValueError("invalid or replayed event")
    state, kind = current["state"], event.kind
    if state == "CLOSED":
        raise ValueError("closed")
    waiting = state in ("HUMAN_REQUESTED", "HUMAN_QUEUED")
    if kind != "REQUEST" and event.attempt != current["handoff_attempt"]:
        raise ValueError("handoff attempt")
    for ref in (event.actor, event.attempt, event.accepted_evidence, event.connected_evidence,
                event.updates_read, event.work_read, event.authorization_read):
        if ref is not None:
            _validate("TenantScopedRef", ref, tenant_id)

    result = dict(current, owner_epoch=event.expected_epoch + 1)
    if kind == "REQUEST" and state == "AI_ACTIVE" and event.attempt:
        result.update(state="HUMAN_REQUESTED", handoff_attempt=event.attempt,
                      accepted_evidence=None, connected_evidence=None)
    elif kind == "QUEUE" and state == "HUMAN_REQUESTED":
        result.update(state="HUMAN_QUEUED")
    elif kind == "CLAIM" and waiting:
        if (event.source not in ("INBOX", "PBX") or not event.actor
                or event.actor == current["owner"]
                or event.attempt in (event.accepted_evidence, event.connected_evidence)
                or current["accepted_evidence"] not in (None, event.accepted_evidence)
                or not event.accepted_evidence or not event.connected_evidence):
            raise ValueError("claim evidence")
        result.update(state="HUMAN_ACTIVE", owner=event.actor,
                      accepted_evidence=event.accepted_evidence,
                      connected_evidence=event.connected_evidence)
    elif (kind in ("BUSY", "NO_ANSWER") and waiting
          or kind == "DISCONNECT" and (waiting or state == "HUMAN_ACTIVE")):
        return current
    elif kind == "RETURN" and state == "HUMAN_ACTIVE" and event.actor == current["owner"]:
        result.update(state="AI_RESUME_PENDING")
    elif kind == "RESUME" and state == "AI_RESUME_PENDING":
        if (not event.actor or not current["handoff_attempt"] or not current["accepted_evidence"]
                or not current["connected_evidence"] or event.actor == current["owner"]
                or not (event.updates_read and event.work_read and event.authorization_read)):
            raise ValueError("resume evidence")
        result.update(state="AI_ACTIVE", owner=event.actor, handoff_attempt=None,
                      accepted_evidence=None, connected_evidence=None)
    elif kind == "EXPIRE":
        # 是否到期已由 _check_event_epoch 核對。停用期限也過期時，以新期限再次停用，之後才能關閉。
        result.update(state="SUSPENDED", expires_at=event.suspended_until)
    elif kind == "SUSPEND" and state != "SUSPENDED":
        result.update(state="SUSPENDED")
    elif kind == "CLOSE":
        result.update(state="CLOSED")
    else:
        raise ValueError("illegal lease transition")
    check_lease(result, previous=current, tenant_id=tenant_id, now=now)
    return deepcopy(result)


def check_ai_reply(current, *, tenant_id, now, thread, owner, expected_epoch, _observe_reply=False):
    """實際送出前核對伺服器保存的擬稿範圍。此檢查只涵蓋 Thread 回覆權。"""
    _check_current(current, tenant_id=tenant_id, now=now, thread=thread,
                   expected_epoch=expected_epoch, observe_reply=_observe_reply)
    if current["state"] != "AI_ACTIVE" or current["owner"] != owner:
        raise ValueError("AI reply owner")


def check_ai_submission(current, *, ownership, binding, tenant_id, environment, now):
    """提交前額外核對執行權。binding 取自已通過 check_proposal 的提案。

    不取代執行層的授權與批准檢查，不接受模型自行宣告的版本。
    """
    _validate("Binding", binding, tenant_id)
    check_ai_reply(current, tenant_id=tenant_id, now=now, thread=binding["thread"],
                   owner=binding["owner"], expected_epoch=binding["owner_epoch"])
    validate(ownership, tenant_id=tenant_id, environment=environment)
    if (binding["environment"] != environment or ownership.get("scope") != "EXECUTION"
            or ownership["owner"] != {"actor_kind": "AI_AGENT", "actor_id": binding["owner"]["id"]}
            or any(ownership[key] != binding[key] for key in ("case", "work", "owner_revision"))):
        raise ValueError("execution ownership")


def verified_claim(event: LeaseEvent, *, read_evidence):
    """由已驗簽的 inbox 或 PBX 紀錄核對完整認領，不能只信任來源字串。"""
    if event.kind != "CLAIM" or event.source not in ("INBOX", "PBX"):
        raise ValueError("claim source")
    record = read_evidence(event.source, event.event_id)
    expected = {
        "thread": event.thread, "attempt": event.attempt, "actor": event.actor,
        "expected_epoch": event.expected_epoch, "accepted": event.accepted_evidence,
        "connected": event.connected_evidence,
        "outcome": "CLAIMED" if event.source == "INBOX" else "BRIDGED",
    }
    if record != expected:
        raise PermissionError("unverified claim")


def locked_lease(conn, thread_id, *, required=True):
    """與 append_event、append_lease 使用同一把 Thread 交易鎖。"""
    from uuid import UUID
    from psycopg.rows import dict_row
    from db.repository.conversation_repository import lock_thread

    thread_id = str(UUID(str(thread_id)))

    tenant, _ = lock_thread(conn, thread_id)
    with conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """SELECT owner_epoch, owner_id AS owner, state, expires_at, handoff_attempt,
                      accepted_evidence, connected_evidence FROM reply_lease
               WHERE tenant_id=%s AND thread_id=%s ORDER BY owner_epoch DESC LIMIT 1""",
            (tenant, thread_id)).fetchone()
    if not row:
        if not required:
            return None
        raise ValueError("missing lease")
    row.update(schema_version="1.1", tenant_id=tenant, thread=thread_id,
               expires_at=row["expires_at"].isoformat())
    for key in ("thread", "owner", "handoff_attempt", "accepted_evidence", "connected_evidence"):
        if row[key] is not None:
            row[key] = dict(tenant_id=tenant, id=str(row[key]))
    return row


def database_now(conn):
    return conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()


def commit_ai_reply(conn, *, output, thread, owner, expected_epoch, enqueue):
    """僅在 store_transaction 內提交本地 outbox；enqueue 不可執行外部 I/O。"""
    from services.conversations.durable import read_handoff_state
    from services.conversations.handoff import decide_output

    tenant = output.tenant_id
    lease = locked_lease(conn, thread["id"])
    if not output.is_plain_reply or not conn.execute(
            "SELECT 1 FROM thread_case WHERE tenant_id=%s AND thread_id=%s AND case_id=%s",
            (tenant, thread["id"], output.case_id)).fetchone():
        raise PermissionError("reply scope")
    state = read_handoff_state(conn, tenant_id=tenant, case_id=output.case_id, for_update=True)
    if not state:
        raise PermissionError("case reply")
    verdict = decide_output(state, output)
    if not verdict.allowed:
        if tenant == lease["tenant_id"] and thread == lease["thread"]:
            observe_rejection(lease["tenant_id"], verdict.reason)
        raise PermissionError("case reply")
    check_ai_reply(lease, tenant_id=tenant, now=database_now(conn), thread=thread,
                   owner=owner, expected_epoch=expected_epoch, _observe_reply=True)
    return enqueue(conn, output)


def read_resume_evidence(event, reader):
    """reader 只讀可信本地投影，空清單仍需有讀取紀錄。"""
    if reader is None:
        raise ValueError("resume reader")
    reads = {}
    for name in ("updates", "sources", "authorization", "work", "receipts"):
        evidence = reader(name, deepcopy(event.thread), event.expected_epoch)
        _validate("TenantScopedRef", evidence, event.thread["tenant_id"])
        reads[name] = evidence
    return reads


def apply_thread_event(conn, event: LeaseEvent, *, read_evidence=None, resume_reader=None):
    """在 store_transaction 內依序核實、轉移並記錄。reader 由服務注入，禁止外部 I/O。"""
    from uuid import uuid4

    from db.repository.full_v1.thread_scope import append_lease
    from db.repository.outbox_inbox_repository import append_next_outbox_event

    thread_id = event.thread["id"]
    current = locked_lease(conn, thread_id)
    tenant = current["tenant_id"]
    _check_event_epoch(current, event, tenant, database_now(conn))
    if conn.execute(
            """SELECT 1 FROM outbox_event WHERE tenant_id=%s AND aggregate_type='Thread'
               AND aggregate_id=%s AND event_type='Thread.LeaseEvent'
               AND payload->>'event_id'=%s""", (tenant, thread_id, event.event_id)).fetchone():
        raise ValueError("replayed event")
    reads = None
    if event.kind == "REQUEST" and event.attempt and conn.execute(
            """SELECT 1 FROM reply_lease WHERE tenant_id=%s AND thread_id=%s AND handoff_attempt=%s""",
            (tenant, thread_id, event.attempt["id"])).fetchone():
        raise ValueError("replayed attempt")
    if event.kind == "CLAIM":
        if read_evidence is None:
            raise PermissionError("claim evidence required")
        verified_claim(event, read_evidence=read_evidence)
    elif event.kind == "RETURN":
        actor = conn.execute("SELECT current_setting('app.actor_id',true)").fetchone()[0]
        if current["owner"]["id"] != actor:
            raise PermissionError("return owner")
    elif event.kind == "RESUME":
        if current["state"] != "AI_RESUME_PENDING" or event.attempt != current["handoff_attempt"]:
            raise ValueError("resume state")
        reads = read_resume_evidence(event, resume_reader)
        event = replace(event, updates_read=reads["updates"], work_read=reads["work"],
                        authorization_read=reads["authorization"])
    now = database_now(conn)
    result = transition_lease(current, event, tenant_id=tenant, now=now, applied_event_ids=frozenset())
    if result != current:
        append_lease(conn, result, expected_epoch=event.expected_epoch)
    append_next_outbox_event(
        conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="Thread", aggregate_id=thread_id,
        event_type="Thread.LeaseEvent", schema_version="1.1", occurred_at=now,
        payload=dict(event_id=event.event_id, kind=event.kind, source=event.source, attempt=event.attempt,
                     actor=event.actor, owner_epoch=result["owner_epoch"], state=result["state"],
                     accepted=result["accepted_evidence"], connected=result["connected_evidence"], reads=reads))
    return result


def commit_ai_tool(conn, *, proposal, reload_authority, submit):
    """確認與工具提交共用。鎖內重建提案、身分、Work 與執行權，submit 負責批准及原鍵寫入。"""
    from db.repository.approval_repository import lock_authority
    from db.repository.conversation_repository import scope

    tenant, environment = scope(conn)
    lock_authority(conn, tenant)
    binding = proposal["binding"]
    current = locked_lease(conn, binding["thread"]["id"])
    authority = reload_authority(conn, deepcopy(binding))
    now = database_now(conn)
    check_proposal(proposal, current=authority["proposal"], context=authority["context"],
                   lease=current, link=authority["link"], tenant_id=tenant, environment=environment, now=now)
    check_ai_submission(current, ownership=authority["ownership"], binding=binding,
                        tenant_id=tenant, environment=environment, now=now)
    return submit(conn, proposal)
