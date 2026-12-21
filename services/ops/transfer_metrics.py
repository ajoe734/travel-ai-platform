"""從持久化語音轉接收據量測每租戶結果，完全唯讀。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus

from services.delivery.receipt_replay import _uuid


@dataclass(frozen=True)
class TransferMetrics:
    """單一租戶的去識別化轉接彙總；絕不輸出目的地或供應商回執。"""

    transfers_considered: int = 0
    requested_transfers: int = 0
    ringing_transfers: int = 0
    failed_transfers: int = 0
    connected_transfers: int = 0
    insufficient_evidence_transfers: int = 0
    unreadable_transfers: int = 0

    @property
    def pending_transfers(self) -> int:
        """REQUESTED 和 RINGING 仍未有終態結果，不能被視為已接通。"""
        return self.requested_transfers + self.ringing_transfers

    @property
    def empty_sample(self) -> bool:
        """和有資料但無法判讀的樣本分開表示。"""
        return self.transfers_considered == 0 and self.unreadable_transfers == 0


def _require_tenant_transaction(conn: Any, tenant_id: str) -> None:
    """只允許 app_role 已釘選的 tenant transaction 進行讀取。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller tenant transaction required")
    current = conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
    if current != tenant_id or _uuid(tenant_id) != tenant_id:
        raise ValueError("tenant mismatch")


def _summarize_transfer_rows(rows: list[tuple[Any, ...]]) -> TransferMetrics:
    """以 ``(tenant_id, transfer_id)`` 的唯一 transfer ID 作為分母。

    SQL migration 以主鍵與外鍵保證這些列唯一且有 session；此防禦性投影仍將
    不一致列留在 unreadable，而非以響鈴、空回執或 session 推測外部接通。
    """
    snapshots: dict[str, tuple[Any, ...]] = {}
    unreadable = 0
    for row in rows:
        if len(row) != 5:
            unreadable += 1
            continue
        transfer_id = _uuid(row[0])
        if transfer_id is None:
            unreadable += 1
            continue
        prior = snapshots.get(transfer_id)
        if prior is None:
            snapshots[transfer_id] = row[1:]
        elif prior != row[1:]:
            # 同一業務識別有衝突快照時，分母只算一次且不採信任一結果。
            snapshots[transfer_id] = ()

    counts = {
        "requested_transfers": 0,
        "ringing_transfers": 0,
        "failed_transfers": 0,
        "connected_transfers": 0,
        "insufficient_evidence_transfers": 0,
    }
    for snapshot in snapshots.values():
        if not snapshot:
            unreadable += 1
            continue
        status, provider_result_ref, session_id, session_status = snapshot
        if status == "REQUESTED":
            counts["requested_transfers"] += 1
        elif status == "RINGING":
            counts["ringing_transfers"] += 1
        elif status == "FAILED":
            counts["failed_transfers"] += 1
        elif status == "CONNECTED":
            # CONNECTED 是持久終態，但仍需可信供應商結果和正式 service 收尾。
            if (_uuid(session_id) is not None and session_status == "CLOSED"
                    and isinstance(provider_result_ref, str) and provider_result_ref.strip()):
                counts["connected_transfers"] += 1
            else:
                counts["insufficient_evidence_transfers"] += 1
        else:
            unreadable += 1
    return TransferMetrics(
        transfers_considered=len(snapshots), unreadable_transfers=unreadable, **counts,
    )


def measure_transfer_metrics(conn: psycopg.Connection, *, tenant_id: str) -> TransferMetrics:
    """在既有 app_role tenant transaction 中量測持久化轉接，且不寫入任何資料表。

    只讀 ``voice_transfer`` 與它的 ``voice_session``。CONNECTED 僅在終態、非空
    provider result reference 與 CLOSED session 三者都存在時列為可信接通；這不
    表示 Case 已由真人接管，該語意仍只屬 VoiceService 的獨立 ownership 事件。
    """
    _require_tenant_transaction(conn, tenant_id)
    rows = conn.execute(
        """
        SELECT t.id, t.status, t.provider_result_ref, s.id, s.status
        FROM voice_transfer AS t
        LEFT JOIN voice_session AS s
          ON s.tenant_id = t.tenant_id AND s.id = t.session_id
        WHERE t.tenant_id = %s
        ORDER BY t.id
        """,
        (tenant_id,),
    ).fetchall()
    return _summarize_transfer_rows(rows)
