"""work.taken_over 本人原操作的唯讀核對。

共用問題 thread-lease-operation-evidence。併入 Work（take-over）的回應中斷後，頁面沒有
操作鍵可查，改以送出時的 Thread、Case、Work、handoff attempt 與 owner_epoch 找回原事件。

只在既有 app_role 據點交易內讀取，不寫入，也不觸發任何操作。操作人一律取自連線的
``app.actor_id``，不接受呼叫端指定，因此不能代查他人的操作。同一個 owner_epoch 至多
併入一次（見 services.execution.engine.take_over_work 的 Thread 鎖與接手版本），缺漏、
重複或任一欄位不符都回報未驗證，不以目前的 owner 反推。
"""
from __future__ import annotations

import psycopg

from services.conversations.lease_operation_evidence import _require_tenant_actor
from services.delivery.receipt_replay import _uuid


def read_work_takeover_evidence(
    conn: psycopg.Connection, *, tenant_id: str, thread_id: str, case_id: str, work_id: str,
    attempt_id: str, owner_epoch: int,
) -> bool:
    """本次連線的員工是否已用這份租約把 Work 併入。``owner_epoch`` 是接手（CLAIM）後的值。"""
    for value in (thread_id, case_id, work_id, attempt_id):
        if not isinstance(value, str) or _uuid(value) != value:
            raise ValueError("lowercase UUID string required")
    if type(owner_epoch) is not int or owner_epoch < 1:
        raise ValueError("owner_epoch must be a positive int")
    actor_id = _require_tenant_actor(conn, tenant_id)

    # 找出這個 Case 在同一 Thread、同一 epoch 的所有接手事件，不先限定 work_id，才看得到
    # 另一個 Work 也宣稱同一次接手的矛盾。payload 以 jsonb 等價比較，不轉型，格式不符只會
    # 不相等，不會中止交易。
    rows = conn.execute(
        """SELECT e.work_id::text, e.resource_revision, e.payload,
                  l.state, l.owner_id::text, l.handoff_attempt::text
           FROM work_event e
           JOIN work w ON w.tenant_id = e.tenant_id AND w.id = e.work_id
           JOIN thread_case t ON t.tenant_id = w.tenant_id AND t.case_id = w.case_id AND t.thread_id = %s
           JOIN reply_lease l ON l.tenant_id = t.tenant_id AND l.thread_id = t.thread_id AND l.owner_epoch = %s
           WHERE e.tenant_id = %s AND w.case_id = %s AND e.event_type = 'work.taken_over'
             AND e.payload #>> '{thread,id}' = %s AND e.payload -> 'owner_epoch' = to_jsonb(%s::numeric)
           LIMIT 2""",
        (thread_id, owner_epoch, tenant_id, case_id, thread_id, owner_epoch),
    ).fetchall()
    if len(rows) != 1:
        return False
    event_work, revision, payload, state, owner, attempt = rows[0]
    return (
        event_work == work_id
        and payload.get("new_owner") == {"actor_kind": "EMPLOYEE", "actor_id": actor_id}
        and payload.get("thread") == {"tenant_id": tenant_id, "id": thread_id}
        and payload.get("handoff_attempt") == {"tenant_id": tenant_id, "id": attempt_id}
        and type(payload.get("owner_epoch")) is int
        and type(payload.get("owner_revision")) is int and payload["owner_revision"] == revision
        # 事件本身之外，不可變的租約歷史也必須是本人在同一次 handoff 的接手。
        and (state, owner, attempt) == ("HUMAN_ACTIVE", actor_id, attempt_id)
    )
