"""持久化語音轉接可信接通證據的唯讀組裝入口（FV1-INTERACTION-TIMELINE-DEV-2）。

只在呼叫端既有、已釘選 ``app.tenant_id`` 的 ``app_role`` tenant transaction 內，
逐筆重讀 ``voice_transfer``、``voice_session``、``VoiceTransferConnected``
outbox 事件及其 Case 與 ``correlation_id``，核對一致後才組出
``services.conversations.timeline_projection.ConnectionEvidence``
（``verified=True``）。既有接通入口遇到任何一項缺漏、空白、時間超前、事件缺失、重複/衝突快照
或歸屬不一致，都只回傳未驗證、其餘欄位皆為 ``None`` 的證據；呼叫者不得自行
宣告 ``verified=True``，本模組也不嘗試修復或臆測缺漏欄位。

``voice_transfer``／``voice_session`` 之間有正式外鍵，但 ``outbox_event`` 與
轉接紀錄之間沒有外鍵保證，只能靠業務欄位（``aggregate_id``、
``correlation_id``、``payload``）自行核對；本模組不信任單純的 join 結果。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus

from services.conversations.timeline_projection import ConnectionEvidence, _TransferHistory
from services.delivery.receipt_replay import _uuid


def _require_tenant_transaction(conn: Any, tenant_id: str) -> None:
    """只允許 app_role 已釘選的 tenant transaction 進行讀取。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller tenant transaction required")
    current = conn.execute("SELECT current_setting('app.tenant_id', true) WHERE current_user = 'app_role'").fetchone()
    if current != (tenant_id,) or _uuid(tenant_id) != tenant_id:
        raise ValueError("tenant mismatch")


def _unverified(tenant_id: str, session_id: str) -> ConnectionEvidence:
    return ConnectionEvidence(
        tenant_id=tenant_id, session_id=session_id,
        evidence_ref=None, provider_result_ref=None, connected_at=None, verified=False,
    )


@dataclass(frozen=True)
class TransferAttemptEvidence:
    """指定轉接的持久化狀態。只有可信接通才附歷史收據。"""

    transfer_id: str
    status: str
    connection: ConnectionEvidence | None


def read_transfer_attempt_evidence(
    conn: psycopg.Connection, *, tenant_id: str, thread_id: str, case_id: str,
    session_id: str, transfer_id: str,
) -> TransferAttemptEvidence | None:
    """查核單次轉接。歸屬不符、找不到、供應商是否受理不明或接通證據有矛盾時一律回傳 None。"""
    scope = (thread_id, case_id, session_id)
    if any(not isinstance(key, str) or _uuid(key) != key for key in scope):
        raise ValueError("thread_id, case_id and session_id must be lowercase UUID strings")
    status, connection = _read_attempt(conn, tenant_id, transfer_id, scope)
    if status is None or status == "REQUESTED" and read_unlinked_dispatch(
            conn, tenant_id=tenant_id, session_id=session_id, transfer_id=transfer_id):
        return None
    return TransferAttemptEvidence(transfer_id, status, connection if connection.verified else None)


def read_unlinked_dispatch(
    conn: psycopg.Connection, *, tenant_id: str, session_id: str, transfer_id: str | None = None,
) -> dict[str, Any] | None:
    """已提交外呼意圖、但還沒有供應商編號的轉接，回傳當時提交的完整操作。

    可能尚未送達、還在處理，或已受理而結果沒有落帳。本地無從分辨，只能以原鍵向供應商查核。
    沒有意圖事件的轉接不在此列，沿用原有狀態。
    """
    _require_tenant_transaction(conn, tenant_id)
    rows = conn.execute(
        """SELECT d.payload FROM voice_transfer t
           JOIN outbox_event d ON (d.tenant_id,d.aggregate_id)=(t.tenant_id,t.session_id)
                AND d.aggregate_type='VoiceGatewayTransfer'
                AND d.event_type='VoiceGateway.TransferDispatching' AND d.payload->>'local'=t.id::text
           WHERE t.tenant_id=%s AND t.session_id=%s AND t.status='REQUESTED'
             AND (%s::uuid IS NULL OR t.id=%s) AND NOT EXISTS (
                 SELECT 1 FROM outbox_event m WHERE (m.tenant_id,m.aggregate_id)=(t.tenant_id,t.session_id)
                 AND m.aggregate_type='VoiceGatewayTransfer'
                 AND m.event_type='VoiceGateway.TransferRequested' AND m.payload->>'local'=t.id::text)
           LIMIT 2""",
        (tenant_id, session_id, transfer_id, transfer_id),
    ).fetchall()
    if len(rows) > 1:
        raise PermissionError("ambiguous transfer dispatch")
    return rows[0][0] if rows else None


def read_transfer_connection_evidence(
    conn: psycopg.Connection, *, tenant_id: str, transfer_id: str,
) -> ConnectionEvidence:
    """保留既有未綁定 Thread 的語音歷史讀取契約。"""
    _, connection = _read_attempt(conn, tenant_id, transfer_id, None)
    return connection


def _read_attempt(
    conn: psycopg.Connection, tenant_id: str, transfer_id: str,
    scope: tuple[str, str, str] | None,
) -> tuple[str | None, ConnectionEvidence]:
    """同一 SQL 快照核對歸屬，最多取兩筆以偵測重複事件。"""
    _require_tenant_transaction(conn, tenant_id)
    if not isinstance(transfer_id, str) or _uuid(transfer_id) != transfer_id:
        raise ValueError("transfer_id must be a lowercase UUID string")

    thread_id, case_id, session_id = scope or (None, None, None)
    rows = conn.execute(
        """SELECT t.session_id::text, t.status, t.provider_result_ref,
                  s.case_id::text, s.status, s.case_owner_revision, s.provider_session_ref,
                  c.owner_revision, c.current_owner,
                  e.sequence, e.schema_version, e.correlation_id::text, e.payload,
                  e.occurred_at, clock_timestamp(),
                  EXISTS (
                      SELECT 1 FROM reply_lease h
                      JOIN reply_lease p USING (tenant_id, thread_id)
                      JOIN reply_lease a USING (tenant_id, thread_id)
                      WHERE (h.tenant_id,h.thread_id)=(ch.tenant_id,ch.thread_id)
                        AND h.state='HUMAN_ACTIVE' AND h.handoff_attempt=t.id
                        AND h.connected_evidence::text=t.provider_result_ref
                        AND p.owner_epoch=h.owner_epoch+1 AND p.state='AI_RESUME_PENDING'
                        AND p.handoff_attempt=t.id AND p.connected_evidence=h.connected_evidence
                        AND p.owner_id=h.owner_id
                        AND a.owner_epoch=h.owner_epoch+2 AND a.state='AI_ACTIVE'
                  )
           FROM voice_transfer t
           JOIN voice_session s ON (s.tenant_id,s.id)=(t.tenant_id,t.session_id)
           JOIN case_record c ON (c.tenant_id,c.id)=(s.tenant_id,s.case_id)
           LEFT JOIN channel_session ch ON (ch.tenant_id,ch.voice_id,ch.case_id,ch.provider_ref)
                =(s.tenant_id,s.id,s.case_id,s.provider_session_ref) AND ch.channel='VOICE'
           LEFT JOIN outbox_event e ON e.tenant_id=t.tenant_id AND e.aggregate_id=t.id
                AND e.aggregate_type='VoiceTransfer' AND e.event_type='VoiceTransferConnected'
           WHERE t.tenant_id=%s AND t.id=%s
             AND (%s::uuid IS NULL OR (ch.thread_id,s.case_id,s.id)=(%s,%s,%s))
           LIMIT 2""",
        (tenant_id, transfer_id, thread_id, thread_id, case_id, session_id),
    ).fetchall()
    if not rows:
        return None, _unverified(tenant_id, transfer_id)
    rejected = _unverified(tenant_id, rows[0][0])
    if len(rows) != 1:
        return None, rejected
    (session_id, status, result_ref, case_id, session_status, snapshot, provider_session,
     current, owner, sequence, version, correlation, payload, occurred, now, handed_back) = rows[0]
    if status in ("REQUESTED", "RINGING", "FAILED"):
        # LEFT JOIN 的 sequence 只有在沒有接通事件時才為空。
        return (status if sequence is None else None), rejected
    if (
        status != "CONNECTED" or not isinstance(result_ref, str) or not result_ref.strip()
        or sequence != 1 or version != "1" or correlation != session_id
        or not isinstance(payload, dict) or payload.get("session_id") != session_id
        or payload.get("case_id") != case_id or occurred is None or occurred > now
    ):
        return None, rejected

    # set_transfer_status 在鎖內保存接管前版本，_transfer_result 成功接管才加一。
    initial = payload.get("case_owner_revision")
    observed = payload.get("owner_revision")
    if type(initial) is not int or type(observed) is not int or not 0 <= initial <= observed <= current:
        return None, rejected
    if payload.get("ownership") == "SKIPPED_OWNER_CHANGED":
        if observed == initial or initial != snapshot or session_status != "CLOSED":
            return None, rejected
    elif payload.get("ownership") == "TRANSFERRED":
        if observed != initial or current <= observed:
            return None, rejected
        if snapshot == initial:
            if session_status != "CLOSED":
                return None, rejected
            if current == observed + 1 and owner != {
                "actor_kind": "HUMAN_MERCHANT", "actor_id": "transfer:" + transfer_id,
            }:
                return None, rejected
        # GatewayStore.handback 再加一並更新 session 快照，必須另有交還紀錄。
        elif (not handed_back or snapshot != observed + 2 or snapshot > current
              or session_status not in ("ACTIVE", "CLOSED")):
            return None, rejected
    else:
        return None, rejected

    return status, _TransferHistory(
        tenant_id=tenant_id, session_id=session_id, case_id=case_id,
        provider_session_ref=provider_session,
        evidence_ref={"tenant_id": tenant_id, "id": transfer_id},
        provider_result_ref=result_ref, connected_at=occurred.isoformat(), verified=True,
    )
