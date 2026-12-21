"""Thread.LeaseEvent 本人原始接管／交還操作的唯讀核對入口。

共用問題 thread-lease-operation-evidence；FV1-INTERACTION-DESIGN 保留原交付與
外部驗收，本模組只做可獨立驗證的唯讀查核，交回 FV1-INTERACTION-TIMELINE 由
時間軸與 application 唯一寫入者接入。

只在既有 app_role tenant transaction 內，依呼叫端已知的原始操作鍵
（``event_id``）、Thread、CLAIM／RETURN 動作、原 ``attempt`` 與預期
``expected_epoch``，逐筆重讀持久化的 ``Thread.LeaseEvent`` outbox 事件及其
前後兩筆 ``reply_lease`` 歷史列，核對一致後才回報已驗證的轉移結果。
``actor`` 一律取自本次連線 session 已授權的 ``app.actor_id``（與
``services.conversations.ownership.apply_thread_event`` 的 RETURN 分支及
``services.application.threads.ThreadRuntime.workbench`` 產生 CLAIM／RETURN
事件時使用的 actor 相同來源），不接受呼叫端另外指定，查核才不會淪為代查
他人操作的管道。任何缺漏、重複、歸屬不符或與呼叫端參數矛盾，一律回傳
``verified=False``、其餘欄位皆為 ``None`` 的未驗證證據；本模組不嘗試修復或
臆測缺漏欄位，不鎖 Thread，也不寫入或觸發任何操作或外部副作用，連續以
相同參數查核只會得到相同結果。

``reply_lease`` 是 append-only 的不可變歷史（每個 ``owner_epoch`` 各一
列），``outbox_event`` 與 ``reply_lease`` 之間沒有正式外鍵保證，只能靠業務
欄位（``aggregate_id``、``payload->>'event_id'``、``payload->>'owner_epoch'``)
自行核對；本模組不信任單純的 join 結果，比照
``services.conversations.transfer_evidence`` 的既有慣例。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus

from services.delivery.receipt_replay import _uuid

_CLAIM_WAITING_STATES = ("HUMAN_REQUESTED", "HUMAN_QUEUED")


def _require_tenant_actor(conn: Any, tenant_id: str) -> str:
    """只允許 app_role 已釘選的 tenant transaction 進行讀取，回傳 session 授權的 actor_id。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller tenant transaction required")
    row = conn.execute(
        """SELECT current_setting('app.tenant_id', true), current_setting('app.actor_id', true)
           WHERE current_user = 'app_role'"""
    ).fetchone()
    current, actor_id = row if row else (None, None)
    if current != tenant_id or _uuid(tenant_id) != tenant_id or _uuid(actor_id) != actor_id:
        raise ValueError("tenant or actor mismatch")
    return actor_id


def _ref(tenant_id: str, value: str | None) -> dict | None:
    return None if value is None else {"tenant_id": tenant_id, "id": value}


@dataclass(frozen=True)
class LeaseOperationEvidence:
    """單一 CLAIM／RETURN 操作的唯讀核對結果。``verified=False`` 時其餘欄位皆為 ``None``。"""

    tenant_id: str
    thread_id: str
    event_id: str
    verified: bool
    kind: str | None = None
    actor: dict | None = None
    attempt: dict | None = None
    expected_epoch: int | None = None
    resulting_epoch: int | None = None
    state: str | None = None


def _unverified(tenant_id: str, thread_id: str, event_id: str) -> LeaseOperationEvidence:
    return LeaseOperationEvidence(tenant_id, thread_id, event_id, False)


def read_lease_operation_evidence(
    conn: psycopg.Connection, *, tenant_id: str, thread_id: str, event_id: str,
    kind: str, attempt: dict, expected_epoch: int,
) -> LeaseOperationEvidence:
    """核對本人（session 的 ``app.actor_id``）聲稱完成的 CLAIM／RETURN 是否確實持久化。

    ``event_id``、``attempt`` 與 ``expected_epoch`` 必須是發起該次操作時使用的
    原始值，呼叫端自行保留；本函式不接受以「目前狀態看起來像誰」反推成功，
    也不會因為另一位 actor 之後取得相同狀態值就誤判為本人成功。
    """
    if kind not in ("CLAIM", "RETURN"):
        raise ValueError("kind must be CLAIM or RETURN")
    if not isinstance(thread_id, str) or _uuid(thread_id) != thread_id:
        raise ValueError("thread_id must be a lowercase UUID string")
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event_id required")
    if type(expected_epoch) is not int or expected_epoch < 1:
        raise ValueError("expected_epoch must be a positive int")

    actor_id = _require_tenant_actor(conn, tenant_id)
    if (not isinstance(attempt, dict) or set(attempt) != {"tenant_id", "id"}
            or attempt["tenant_id"] != tenant_id or _uuid(attempt["id"]) != attempt["id"]):
        raise ValueError("attempt must be a tenant-scoped ref")
    rejected = _unverified(tenant_id, thread_id, event_id)
    resulting_epoch = expected_epoch + 1

    # 用呼叫端已知的 expected_epoch／resulting_epoch 做 join 鍵，不對 payload 的
    # JSON 欄位直接 ::bigint；payload 本身的數值改在下方以純 Python 嚴格核對，
    # 格式不符只會回傳未驗證，不會讓目前交易因無效轉型而中止、無法續用。
    rows = conn.execute(
        """SELECT e.payload,
                  after.state, after.owner_id::text, after.handoff_attempt::text,
                  after.accepted_evidence::text, after.connected_evidence::text,
                  before.state, before.owner_id::text, before.handoff_attempt::text,
                  before.accepted_evidence::text, before.connected_evidence::text
           FROM outbox_event e
           LEFT JOIN reply_lease after
                ON after.tenant_id = e.tenant_id AND after.thread_id = e.aggregate_id
               AND after.owner_epoch = %s
           LEFT JOIN reply_lease before
                ON before.tenant_id = after.tenant_id AND before.thread_id = after.thread_id
               AND before.owner_epoch = %s
           WHERE e.tenant_id = %s AND e.aggregate_type = 'Thread' AND e.aggregate_id = %s
             AND e.event_type = 'Thread.LeaseEvent' AND e.payload ->> 'event_id' = %s
           LIMIT 2""",
        (resulting_epoch, expected_epoch, tenant_id, thread_id, event_id),
    ).fetchall()
    if len(rows) != 1:
        return rejected
    # reply_lease 的 owner_epoch 對同一 Thread 只會有一列，正常情況下只有造成
    # 該筆轉移的那一個操作鍵會以它為 resulting_epoch；若另一個不同的操作鍵
    # 也聲稱同一個 resulting_epoch，代表至少有一邊是冒用他人轉移的證據，兩邊
    # 皆不可信，一律回傳未驗證。BUSY／NO_ANSWER／DISCONNECT 在等待或持有期間
    # 本就不推進 epoch，會合法地回報與當時 current owner_epoch 相同的值（可能
    # 恰好等於另一次真正轉移的 resulting_epoch），排除在外才不會誤判為衝突。
    # jsonb 保留輸入時的數字格式（PostgreSQL 16 文件 §8.14.1），同一數值可能
    # 以 4 或 4.0 等不同字面出現；比對須按數值等價，不能用 ``payload ->> ...``
    # 的純文字比較，否則不同字面會被誤判為「沒有衝突」。改以 jsonb 本身的
    # 等價比較（``payload -> 'owner_epoch'`` 對 ``to_jsonb(...::numeric)``），
    # 不對不可信的 payload 文字做任何轉型；WHERE 子句求值順序不保證
    # （PostgreSQL 16 §4.2.14），用型別檢查「保護」文字轉型一樣可能先轉型而
    # 中止交易，這裡完全避開轉型，型別或數值不符時單純比較結果為 false。
    if conn.execute(
            """SELECT 1 FROM outbox_event
               WHERE tenant_id = %s AND aggregate_type = 'Thread' AND aggregate_id = %s
                 AND event_type = 'Thread.LeaseEvent' AND payload ->> 'event_id' <> %s
                 AND payload ->> 'kind' NOT IN ('BUSY', 'NO_ANSWER', 'DISCONNECT')
                 AND (payload -> 'owner_epoch') = to_jsonb(%s::numeric)
               LIMIT 1""",
            (tenant_id, thread_id, event_id, resulting_epoch),
    ).fetchone():
        return rejected
    (payload, after_state, after_owner, after_attempt, accepted, connected,
     before_state, before_owner, before_attempt, before_accepted, before_connected) = rows[0]
    actor = _ref(tenant_id, actor_id)
    # payload.owner_epoch 必須嚴格是 JSON 整數字面且數值等於 resulting_epoch；
    # Python 的 ``4.0 == 4`` 為 True，若只比對數值會接受 4.0 這種非整數字面，
    # 與上方衝突查詢（按 jsonb 數值等價核對任何字面）的判定基準不一致。
    if (not isinstance(payload, dict) or payload.get("event_id") != event_id
            or payload.get("kind") != kind or payload.get("actor") != actor
            or payload.get("attempt") != attempt
            or type(payload.get("owner_epoch")) is not int or payload.get("owner_epoch") != resulting_epoch
            or after_attempt != attempt["id"] or before_attempt != attempt["id"]
            or payload.get("state") != after_state
            or payload.get("accepted") != _ref(tenant_id, accepted)
            or payload.get("connected") != _ref(tenant_id, connected)):
        return rejected
    if kind == "CLAIM":
        # transition_lease 的 CLAIM 禁止 attempt 與 accepted／connected 同值
        # （冒用原 handoff attempt 當作接管證據），且若 before（等待狀態）已有
        # accepted_evidence，必須與這次 CLAIM 的 accepted 一致；否則即使
        # reply_lease 的轉移本身合法，證據來源也已矛盾，不可信。
        if (before_state not in _CLAIM_WAITING_STATES or after_state != "HUMAN_ACTIVE"
                or after_owner != actor_id or before_owner == actor_id
                or not accepted or not connected
                or attempt["id"] in (accepted, connected)
                or before_accepted not in (None, accepted)
                or payload.get("source") not in ("INBOX", "PBX")):
            return rejected
    else:
        # transition_lease 的 RETURN 只改 state 並推進 epoch，HUMAN_ACTIVE 的
        # accepted／connected 證據必須原樣保留到 AI_RESUME_PENDING，遺失
        # （被清成 NULL）或替換成別的值都代表持久化歷史與 CLAIM 當時不一致。
        if (before_state != "HUMAN_ACTIVE" or before_owner != actor_id
                or after_state != "AI_RESUME_PENDING" or after_owner != actor_id
                or not before_accepted or not before_connected
                or accepted != before_accepted or connected != before_connected):
            return rejected
    return LeaseOperationEvidence(
        tenant_id, thread_id, event_id, True, kind=kind, actor=actor,
        attempt=attempt, expected_epoch=expected_epoch, resulting_epoch=resulting_epoch, state=after_state,
    )
