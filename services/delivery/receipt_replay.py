"""通知回執的持久化重播入口（唯讀）。

事實來源只有三處，且都由呼叫端的 tenant_transaction 以 RLS 限定租戶：
  * outbox_event：aggregate_type=notification、依持久 sequence 的 RESULT／DISPATCH。
  * execution_attempt：每個 DISPATCH 的正式嘗試，用來核對 outbox 的 attempt_id。
  * inbox_event：渠道驗證後以 record_inbound_event 落盤的回執，id 即 receipt_id。

本模組不寫入任何表、不呼叫渠道，也不另建狀態機；回執由
notification_state.project_notification 重建，補送另查 outbox 的授權、渠道與提醒。無法歸屬的回執保留在 inbox，
列入 ReplayResult.unlinked 等待查核，不猜測歸屬。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from services.delivery.notification_state import NotificationState, project_notification
from services.delivery.resend_policy import ResendDecision, _decide_resend
from services.delivery.result_snapshot import original_result, snapshot_from

OUTBOX_AGGREGATE = "notification"
OUTBOX_SCHEMA = "v1"
RECEIPT_SCHEMA = "notification.receipt.v1"
RECEIPT_KINDS = frozenset({"UNKNOWN", "ACCEPTED", "FAILED", "DELIVERED", "READ"})
NOTIFICATION_OPERATION = "notification.send"
TRUSTED_STATUSES = frozenset({"RECEIVED", "PROCESSED"})
ENVIRONMENTS = frozenset({"PRODUCTION", "SANDBOX", "MOCK"})
# DISPATCH 事件須載明該次正式嘗試預期的回執來源；inbox 欄位逐項相符才採信。
SOURCE_FIELDS = ("connector_account_id", "environment", "producer")


@dataclass(frozen=True)
class ReplayResult:
    state: NotificationState
    applied_receipts: tuple[str, ...]
    # 已落盤但無法歸屬於本通知已記錄嘗試的回執（inbox id），保留待查核。
    unlinked: tuple[str, ...]
    # 同識別不同內容而被隔離的 inbox 記錄；不參與判定。
    quarantined: tuple[str, ...]
    resend: ResendDecision


def _uuid(value: object) -> str | None:
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _outbox_events(conn: Any, tenant_id: str, notification_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT sequence, event_type, schema_version, payload
        FROM outbox_event
        WHERE tenant_id = %s AND aggregate_type = %s AND aggregate_id = %s
        ORDER BY sequence
        """,
        (tenant_id, OUTBOX_AGGREGATE, notification_id),
    ).fetchall()
    events: list[dict[str, Any]] = []
    for expected, (sequence, kind, schema, payload) in enumerate(rows, start=1):
        if sequence != expected:
            raise ValueError("notification outbox sequence gap")
        if schema != OUTBOX_SCHEMA or kind not in ("RESULT", "DISPATCH"):
            raise ValueError("unsupported notification outbox event")
        if not isinstance(payload, dict):
            raise ValueError("invalid notification outbox payload")
        body = {k: v for k, v in payload.items() if k != "tenant_id"}  # 租戶只取自資料列
        # 保留欄位只能來自資料列；payload 若自報衝突值即拒絕，不得改寫事件類型或歸屬。
        if "event_type" in body and body["event_type"] != kind:
            raise ValueError("outbox payload conflicts with reserved event_type")
        if "notification_id" in body and _uuid(body["notification_id"]) != notification_id:
            raise ValueError("outbox payload conflicts with reserved notification_id")
        events.append(
            {**body, "tenant_id": tenant_id, "notification_id": notification_id, "event_type": kind}
        )
    return events


def _expected_source(event: dict[str, Any]) -> tuple[str, str, str]:
    account = _uuid(event.get("connector_account_id"))
    environment, producer = event.get("environment"), event.get("producer")
    if account is None or not isinstance(environment, str) or environment not in ENVIRONMENTS:
        raise ValueError("dispatch lacks expected receipt source")
    if not isinstance(producer, str) or not producer.strip():
        raise ValueError("dispatch lacks expected receipt source")
    return account, environment, producer


def _verify_dispatch_attempts(
    conn: Any, tenant_id: str, notification_id: str, events: list[dict[str, Any]]
) -> dict[str, tuple[str, str, str]]:
    """核對 DISPATCH 與已落盤嘗試；回傳 attempt_id -> 預期回執來源。"""
    seen: set[str] = set()
    sources: dict[str, tuple[str, str, str]] = {}
    original = None
    for event in events:
        if event["event_type"] != "DISPATCH":
            continue
        attempt, task = _uuid(event.get("attempt_id")), _uuid(event.get("task_id"))
        if attempt is None or task is None:
            raise ValueError("dispatch lacks formal attempt reference")
        if attempt in seen:
            raise ValueError("duplicate dispatch attempt reference")
        seen.add(attempt)
        event["attempt_id"] = attempt
        found = conn.execute(
            """
            SELECT t.request_snapshot->'notification_id', t.request_snapshot - 'notification_id'
            FROM execution_attempt a
            JOIN execution_task t ON t.tenant_id = a.tenant_id AND t.id = a.task_id
            WHERE a.tenant_id = %s AND a.id = %s AND a.task_id = %s
              AND a.attempt_kind = 'DISPATCH' AND t.operation = %s
              AND t.kind = 'ACTION' AND a.request_hash = t.request_hash
              AND jsonb_typeof(t.request_snapshot) = 'object'
            """,
            (tenant_id, attempt, task, NOTIFICATION_OPERATION),
        ).fetchone()
        if found is None:
            raise ValueError("dispatch attempt is not a persisted notification attempt")
        # 同租戶也須核對持久歸屬：task 快照的 notification_id 必須就是本通知，否則保留待查。
        if _uuid(found[0]) != notification_id:
            raise ValueError("dispatch attempt belongs to another or unknown notification")
        expected = _expected_source(event)
        # 僅識別的歷史快照可略過。其餘快照不能從事件補齊來源或原結果。
        if any(found[1:]):
            snapshot = found[1]
            if _expected_source(snapshot) != expected:
                raise ValueError("dispatch conflicts with task snapshot source")
            if original is None:
                original = original_result(events)
            if snapshot_from(snapshot) != original:
                raise ValueError("dispatch conflicts with task snapshot result")
        sources[attempt] = expected
        for key in ("task_id", *SOURCE_FIELDS):
            event.pop(key, None)
    # 反向核對：此通知所有已落盤的 DISPATCH 嘗試都必須有 outbox DISPATCH；缺口不得當作尚未發送。
    persisted = conn.execute(
        """
        SELECT a.id, t.request_snapshot->>'notification_id'
        FROM execution_attempt a
        JOIN execution_task t ON t.tenant_id = a.tenant_id AND t.id = a.task_id
        WHERE a.tenant_id = %s AND a.attempt_kind = 'DISPATCH' AND t.operation = %s
        """,
        (tenant_id, NOTIFICATION_OPERATION),
    ).fetchall()
    # 僅反向查漏使用 ->>，讓同值數字快照也能觸發查核。此處不能建立派送歸屬或送達證據。
    missing = {_uuid(row[0]) for row in persisted if _uuid(row[1]) == notification_id} - seen
    if missing:
        raise ValueError("persisted notification attempt lacks dispatch outbox; reconcile required")
    return sources


def _interleave(events: list[dict[str, Any]], receipts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """依持久 sequence 排列 outbox；回執沒有領域 sequence，須排在其嘗試之後。

    未送達類回執（UNKNOWN／ACCEPTED／FAILED）緊接所屬 DISPATCH，讓下一次補送能依
    「確定失敗才可補送」判定；DELIVERED／READ 為可晚到的證據，統一排在最後，
    不因較新的補送嘗試而被拒或倒退。同組內依 inbox 接收順序，結果與順序無關。
    """
    early = ("UNKNOWN", "ACCEPTED", "FAILED")
    ordered: list[dict[str, Any]] = []
    for event in events:
        ordered.append(event)
        if event["event_type"] == "DISPATCH":
            ordered += [r for r in receipts
                        if r["attempt_id"] == event["attempt_id"] and r["event_type"] in early]
    return ordered + [r for r in receipts if r["event_type"] not in early]


def replay_notification(
    conn: Any, *, tenant_id: str | uuid.UUID, notification_id: str | uuid.UUID
) -> ReplayResult:
    """在呼叫端已設定 app.tenant_id 的交易內，從持久資料重建通知結果。"""
    tenant, notification = _uuid(tenant_id), _uuid(notification_id)
    if tenant is None or notification is None:
        raise ValueError("tenant_id and notification_id must be UUIDs")
    events = _outbox_events(conn, tenant, notification)
    if not events:
        raise ValueError("missing original result")
    sources = _verify_dispatch_attempts(conn, tenant, notification, events)
    attempts = set(sources)

    rows = conn.execute(
        """
        SELECT id, processing_status, raw_payload, connector_account_id, environment, producer
        FROM inbox_event
        WHERE tenant_id = %s AND raw_payload->>'schema' = %s
        ORDER BY received_at, id
        """,
        (tenant, RECEIPT_SCHEMA),
    ).fetchall()
    # 同上：以 _uuid 正規化後在 Python 篩選本通知相關的回執，避免大小寫不同被 SQL 文字等值漏掉。
    rows = [
        r for r in rows
        if isinstance(r[2], dict)
        and (_uuid(r[2].get("notification_id")) == notification or _uuid(r[2].get("attempt_id")) in attempts)
    ]

    receipts: list[dict[str, Any]] = []
    unlinked: list[str] = []
    quarantined: list[str] = []
    for inbox_id, status, payload, account, environment, producer in rows:
        inbox_id = str(inbox_id)
        if status == "QUARANTINED":
            quarantined.append(inbox_id)
            continue
        # 只採信已接收／已處理；DEAD_LETTER 等其他狀態保留待查，不當成證據。
        trusted = status in TRUSTED_STATUSES and isinstance(payload, dict)
        attempt = _uuid(payload.get("attempt_id")) if trusted else None
        kind = payload.get("receipt_kind") if trusted else None
        claimed = payload.get("tenant_id", tenant) if trusted else None
        linked = (
            trusted
            and attempt in attempts
            and isinstance(kind, str) and kind in RECEIPT_KINDS  # 先驗型別，避免不可雜湊值
            and _uuid(payload.get("notification_id")) == notification
            and _uuid(claimed) == tenant  # 外部自報不同租戶即拒絕
            # 來源逐項對照該次嘗試預期；inbox 欄位缺失（NULL）或不符皆留待查。
            and sources[attempt] == (_uuid(account), environment, producer)
        )
        if not linked:
            unlinked.append(inbox_id)
            continue
        receipts.append(
            {
                "tenant_id": tenant, "notification_id": notification, "event_type": kind,
                "attempt_id": attempt, "receipt_id": inbox_id,
            }
        )

    state = project_notification(
        _interleave(events, receipts), tenant_id=tenant, notification_id=notification
    )
    decision = _decide_resend(
        conn, state, [e for e in events if e["event_type"] == "RESULT"],
        sources, bool(unlinked or quarantined),
    )
    return ReplayResult(
        state, tuple(r["receipt_id"] for r in receipts), tuple(unlinked), tuple(quarantined), decision
    )
