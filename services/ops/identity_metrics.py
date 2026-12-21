"""從 ``identity_link`` 最新修訂量測每租戶身分連結狀態，完全唯讀。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus

from services.delivery.receipt_replay import _uuid


@dataclass(frozen=True)
class IdentityLinkMetrics:
    """單一租戶的去識別化身分連結彙總；不輸出連結、主體或證明內容。"""

    identity_links_considered: int = 0
    unverified_identity_links: int = 0
    verified_identity_links: int = 0
    revoked_identity_links: int = 0
    unreadable_identity_links: int = 0

    @property
    def empty_sample(self) -> bool:
        """空樣本和有列但資料無法判讀的樣本分開表示。"""
        return self.identity_links_considered == 0 and self.unreadable_identity_links == 0


def _require_tenant_transaction(conn: Any, tenant_id: str) -> None:
    """只允許 app_role 已釘選 tenant 的既有交易讀取。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("caller tenant transaction required")
    current = conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
    if current != tenant_id or _uuid(tenant_id) != tenant_id:
        raise ValueError("tenant mismatch")


def _summarize_latest_identity_links(rows: list[tuple[Any, ...]]) -> IdentityLinkMetrics:
    """將每個 link 的最新修訂分到唯一狀態，不由舊版推測目前身分。"""
    latest: dict[str, tuple[int, str]] = {}
    unreadable = 0
    for row in rows:
        if len(row) != 3:
            unreadable += 1
            continue
        link_id = _uuid(row[0])
        revision, status = row[1:]
        if link_id is None or type(revision) is not int or revision <= 0:
            unreadable += 1
            continue
        if status not in {"UNVERIFIED", "VERIFIED", "REVOKED"}:
            unreadable += 1
            continue
        previous = latest.get(link_id)
        if previous is None or revision > previous[0]:
            latest[link_id] = (revision, status)
        elif revision == previous[0] and status != previous[1]:
            # 正式 schema 不允許此情形；測量不可任選一個衝突快照。
            latest.pop(link_id, None)
            unreadable += 1

    counts = {
        "unverified_identity_links": 0,
        "verified_identity_links": 0,
        "revoked_identity_links": 0,
    }
    for _, status in latest.values():
        counts[f"{status.lower()}_identity_links"] += 1
    return IdentityLinkMetrics(
        identity_links_considered=len(latest), unreadable_identity_links=unreadable, **counts,
    )


def measure_identity_link_metrics(
    conn: psycopg.Connection, *, tenant_id: str
) -> IdentityLinkMetrics:
    """在既有 app_role tenant transaction 中量測最新身分連結修訂，不寫入資料。

    ``identity_link`` 是 append-only；因此 REVOKED 最新修訂取代同一連結的過去
    VERIFIED 修訂，而不是兩者各計一次。查詢只投影連結 ID、revision 和 status，
    回傳值不含任何主體、證明或撤銷參照。
    """
    _require_tenant_transaction(conn, tenant_id)
    rows = conn.execute(
        """
        SELECT DISTINCT ON (id) id, revision, status
        FROM identity_link
        WHERE tenant_id = %s
        ORDER BY id, revision DESC
        """,
        (tenant_id,),
    ).fetchall()
    return _summarize_latest_identity_links(rows)
