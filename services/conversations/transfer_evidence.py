"""持久化語音轉接可信接通證據的唯讀組裝入口（FV1-INTERACTION-TIMELINE-DEV-2）。

只在呼叫端既有、已釘選 ``app.tenant_id`` 的 ``app_role`` tenant transaction 內，
逐筆重讀 ``voice_transfer``、``voice_session``、``VoiceTransferConnected``
outbox 事件及其 Case 與 ``correlation_id``，核對一致後才組出
``services.conversations.timeline_projection.ConnectionEvidence``
（``verified=True``）。任何一項缺漏、空白、時間超前、事件缺失、重複/衝突快照
或歸屬不一致，都只回傳未驗證、其餘欄位皆為 ``None`` 的證據；呼叫者不得自行
宣告 ``verified=True``，本模組也不嘗試修復或臆測缺漏欄位。

``voice_transfer``／``voice_session`` 之間有正式外鍵，但 ``outbox_event`` 與
轉接紀錄之間沒有外鍵保證，只能靠業務欄位（``aggregate_id``、
``correlation_id``、``payload``）自行核對；本模組不信任單純的 join 結果。
"""
from __future__ import annotations

from typing import Any

import psycopg
from psycopg.pq import TransactionStatus

from services.conversations.timeline_projection import ConnectionEvidence
from services.delivery.receipt_replay import _uuid


def _require_tenant_transaction(conn: Any, tenant_id: str) -> None:
    """只允許 app_role 已釘選的 tenant transaction 進行讀取。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller tenant transaction required")
    current = conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
    if current != tenant_id or _uuid(tenant_id) != tenant_id:
        raise ValueError("tenant mismatch")


def _unverified(tenant_id: str, session_id: str) -> ConnectionEvidence:
    return ConnectionEvidence(
        tenant_id=tenant_id, session_id=session_id,
        evidence_ref=None, provider_result_ref=None, connected_at=None, verified=False,
    )


def read_transfer_connection_evidence(
    conn: psycopg.Connection, *, tenant_id: str, transfer_id: str,
) -> ConnectionEvidence:
    """重讀單筆持久化轉接，逐項核對通過才回傳可信接通證據。

    核對鏈：``voice_transfer`` 終態與非空 ``provider_result_ref`` →
    ``voice_session`` 確實已 ``CLOSED`` → 該 session 的 Case 仍存在 →
    恰好一筆 ``VoiceTransferConnected`` outbox 事件，且其 ``correlation_id``
    與 payload 的 ``session_id``／``case_id``／owner revision 鏈與目前重讀的
    session、Case 一致 → 該事件發生時間不晚於資料庫目前時鐘。任一項不成立都
    回傳未驗證證據，不猜測、不半信任。

    找不到該 ``transfer_id``（不存在或屬於其他租戶、已被 RLS 擋下）時，回傳
    與「存在但未接通」相同的未驗證證據，避免以是否拋出例外洩漏其他租戶資料
    是否存在。
    """
    _require_tenant_transaction(conn, tenant_id)
    if _uuid(transfer_id) != transfer_id:
        raise ValueError("transfer_id must be a lowercase UUID string")

    transfer = conn.execute(
        """SELECT session_id::text, status, provider_result_ref
           FROM voice_transfer WHERE tenant_id = %s AND id = %s""",
        (tenant_id, transfer_id),
    ).fetchone()
    if transfer is None:
        return _unverified(tenant_id, transfer_id)
    session_id, transfer_status, provider_result_ref = transfer
    if transfer_status != "CONNECTED":
        return _unverified(tenant_id, session_id)
    if not isinstance(provider_result_ref, str) or not provider_result_ref.strip():
        return _unverified(tenant_id, session_id)

    session = conn.execute(
        """SELECT case_id::text, status, case_owner_revision
           FROM voice_session WHERE tenant_id = %s AND id = %s""",
        (tenant_id, session_id),
    ).fetchone()
    if session is None or session[1] != "CLOSED":
        return _unverified(tenant_id, session_id)
    case_id, _session_status, session_case_owner_revision = session

    case = conn.execute(
        """SELECT owner_revision FROM case_record WHERE tenant_id = %s AND id = %s""",
        (tenant_id, case_id),
    ).fetchone()
    if case is None:
        return _unverified(tenant_id, session_id)
    (case_owner_revision_now,) = case

    events = conn.execute(
        """SELECT correlation_id::text, payload, occurred_at
           FROM outbox_event
           WHERE tenant_id = %s AND aggregate_type = 'VoiceTransfer' AND aggregate_id = %s
             AND event_type = 'VoiceTransferConnected'
           ORDER BY sequence""",
        (tenant_id, transfer_id),
    ).fetchall()
    if len(events) != 1:
        # 缺事件、或同一轉接出現超過一筆接通事件都無法核對為單一可信結果；
        # append-only 保證資料未被竄改，但重複／缺漏一律視為不可信，不採信
        # 任一筆。
        return _unverified(tenant_id, session_id)
    correlation_id, payload, occurred_at = events[0]
    if correlation_id != session_id:
        return _unverified(tenant_id, session_id)
    if (
        not isinstance(payload, dict)
        or payload.get("session_id") != session_id
        or payload.get("case_id") != case_id
        or payload.get("ownership") not in ("TRANSFERRED", "SKIPPED_OWNER_CHANGED")
    ):
        return _unverified(tenant_id, session_id)

    owner_revision = payload.get("owner_revision")
    case_owner_revision = payload.get("case_owner_revision")
    ownership = payload.get("ownership")
    if (
        type(owner_revision) is not int
        or type(case_owner_revision) is not int
        # 不能只憑大小關係採信：event 宣稱的 case_owner_revision 必須與該
        # session 建立時實際持久化的快照逐筆相等，單純 <= 的大小判斷無法擋下
        # 數值上「合理」但與持久化版本對不上的偽造或損壞事件。
        or case_owner_revision != session_case_owner_revision
        or owner_revision > case_owner_revision_now
        # ownership 標記不可單憑自身宣告採信：TRANSFERRED 必須對應沒有權屬
        # 變動（兩個 revision 相等），SKIPPED_OWNER_CHANGED 必須對應確實已經
        # 變動（owner_revision 嚴格大於快照），接通不得推定接管。
        or (ownership == "TRANSFERRED") != (owner_revision == case_owner_revision)
    ):
        # Case 權屬只會單調遞增；事件當下的 revision 鏈與目前重讀的 Case 對不
        # 上即視為歸屬衝突，不代表接管成功，也不能被信任為接通歷史。
        return _unverified(tenant_id, session_id)

    (now,) = conn.execute("SELECT clock_timestamp()").fetchone()
    if occurred_at > now:
        return _unverified(tenant_id, session_id)

    return ConnectionEvidence(
        tenant_id=tenant_id, session_id=session_id,
        evidence_ref={"tenant_id": tenant_id, "id": transfer_id},
        provider_result_ref=provider_result_ref,
        connected_at=occurred_at.isoformat(),
        verified=True,
    )
