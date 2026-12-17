"""依 aggregate_itinerary 的分段投影產生可去重的跟催／逾期查核工作。

本模組只消費 #43 的 ItineraryState，不另存分段狀態、不自建排程。
- plan_work / reconcile_work 為純函式：以固定時鐘重播得到同一組 WorkSpec。
- persist_work / cancel_stale 只經既有 db.repository.execution_repository 寫入
  execution_task，沿用 (tenant, operation, business_key) 唯一約束去重。
- 不呼叫供應商、不通知、不取消、不訂位；「聯絡已送」不代表供應確認。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from uuid import NAMESPACE_URL, uuid5

from services.agency.itinerary_state import ItineraryState, Segment

FOLLOWUP_OPERATION = "agency.hold_followup"
CHECK_OPERATION = "agency.hold_expiry_check"
_KINDS = {"FOLLOWUP": FOLLOWUP_OPERATION, "CHECK": CHECK_OPERATION}
POSTCONDITION_VERSION = "hold-followup-v1"
# 只取消尚未被執行層領取的工作；其餘（含在途）不改寫。
CANCELLABLE_STATUS = frozenset({"NEW", "READY"})


@dataclass(frozen=True)
class WorkSpec:
    kind: str  # FOLLOWUP | CHECK
    tenant_id: str
    case_id: str
    work_id: str
    quote_id: str
    item: str
    origin_operation: str
    observation_revision: int
    hold_until: datetime  # UTC
    run_at: datetime  # UTC；跟催為 risk_at，查核為 hold_until
    contact_sent: bool = False

    @property
    def operation(self) -> str:
        return _KINDS[self.kind]

    @property
    def business_key(self) -> str:
        return "|".join(
            (
                self.tenant_id,
                self.case_id,
                self.work_id,
                self.item,
                self.origin_operation,
                f"rev{self.observation_revision}",
                self.hold_until.isoformat(),
                self.kind,
            )
        )

    @property
    def task_id(self) -> str:
        # 決定性 id：並發喚醒算出同一 id，不依賴隨機值。
        return str(uuid5(NAMESPACE_URL, f"{self.operation}:{self.business_key}"))

    @property
    def snapshot(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "quote_id": self.quote_id,
            "item": self.item,
            "origin_operation": self.origin_operation,
            "observation_revision": self.observation_revision,
            "hold_until": self.hold_until.isoformat(),
            "run_at": self.run_at.isoformat(),
            # 僅記錄事實；查核工作不得把聯絡已送視為供應確認。
            "contact_sent": self.contact_sent,
            "supply_confirmed": False,
            "external_side_effects": False,
        }

    @property
    def request_hash(self) -> str:
        body = json.dumps(self.snapshot, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(body.encode()).hexdigest()


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("時間必須含時區")
    return value.astimezone(timezone.utc)


def _holds(state: ItineraryState) -> Iterable[tuple[str, Segment]]:
    for item, seg in sorted(state.segments.items()):
        if seg.source.status == "HELD" and seg.source.hold_until is not None:
            yield item, seg


def _spec(kind, tenant_id, case_id, seg: Segment, item, origins, run_at) -> WorkSpec:
    row = seg.source
    origin = (origins.get(item) or "").strip()
    if not origin:
        raise ValueError(f"分段 {item} 缺少原操作識別")
    return WorkSpec(
        kind, tenant_id, case_id, row.scope.work_id, row.scope.quote_id, item,
        origin, row.revision, _utc(row.hold_until), _utc(run_at), row.contact_sent,
    )


def plan_work(
    state: ItineraryState,
    *,
    case_id: str,
    origins: Mapping[str, str],
    now: datetime,
) -> list[WorkSpec]:
    """目前時點應存在的工作：風險後到期前＝跟催，到期當刻起＝原操作查核。"""
    now = _utc(now)
    if not case_id.strip():
        raise ValueError("缺少案件")
    out = []
    for item, seg in _holds(state):
        row = seg.source
        deadline = _utc(row.hold_until)
        if seg.risk_at is not None and seg.risk_at <= now < deadline:
            out.append(_spec("FOLLOWUP", row.scope.tenant_id, case_id, seg, item, origins, seg.risk_at))
        elif now >= deadline:
            out.append(_spec("CHECK", row.scope.tenant_id, case_id, seg, item, origins, deadline))
    return out


def next_wakeup(state: ItineraryState, *, now: datetime) -> datetime | None:
    """下一個需要重新投影的時點（僅供耐久排程設定 next_run_at 使用）。"""
    now = _utc(now)
    points = []
    for _, seg in _holds(state):
        deadline = _utc(seg.source.hold_until)
        points += [p for p in (seg.risk_at, deadline) if p is not None and p > now]
    return min(points, default=None)


def is_actionable(
    spec: WorkSpec, state: ItineraryState, *, case_id: str, origins: Mapping[str, str], now: datetime
) -> bool:
    """執行前再核對：改期、撤回、已確認、時點不符的舊工作回傳 False。"""
    keys = {s.business_key for s in plan_work(state, case_id=case_id, origins=origins, now=now)}
    return spec.business_key in keys


def reconcile_work(
    state: ItineraryState,
    existing: Iterable[WorkSpec],
    *,
    case_id: str,
    origins: Mapping[str, str],
    now: datetime,
) -> tuple[list[WorkSpec], list[WorkSpec]]:
    """回傳 (需建立, 已失效)。相同觀察重播不再建立；版本或期限改變者列為失效。"""
    wanted = {s.business_key: s for s in plan_work(state, case_id=case_id, origins=origins, now=now)}
    have = {s.business_key: s for s in existing}
    create = [s for k, s in wanted.items() if k not in have]
    stale = [s for k, s in have.items() if k not in wanted]
    return create, stale


def spec_from_task(row: Mapping[str, Any]) -> WorkSpec:
    """由 execution_task 列還原 WorkSpec，供 reconcile_work 比對既有工作。"""
    snap = row["request_snapshot"]
    kind = {v: k for k, v in _KINDS.items()}[row["operation"]]
    return WorkSpec(
        kind, str(row["tenant_id"]), snap["case_id"], str(row["work_id"]), snap["quote_id"],
        snap["item"], snap["origin_operation"], snap["observation_revision"],
        datetime.fromisoformat(snap["hold_until"]), datetime.fromisoformat(snap["run_at"]),
        snap.get("contact_sent", False),
    )


# --- 耐久寫入：沿用 db.repository.execution_repository -----------------------


def persist_work(conn, specs: Iterable[WorkSpec], *, repo=None) -> list[dict[str, Any]]:
    """以既有 create_execution_task 建立工作。需在 tenant_transaction 內呼叫。

    同 key 同內容回傳既有列；並發競爭落敗者遇唯一約束，回頭讀取勝者。
    """
    if repo is None:
        from db.repository import execution_repository as repo
    import psycopg

    rows = []
    for spec in specs:
        try:
            with conn.transaction():  # savepoint：唯一衝突不污染外層交易
                rows.append(
                    repo.create_execution_task(
                        conn,
                        tenant_id=spec.tenant_id,
                        task_id=spec.task_id,
                        work_id=spec.work_id,
                        kind="ACTION",
                        operation=spec.operation,
                        business_key=spec.business_key,
                        request_hash=spec.request_hash,
                        request_snapshot=spec.snapshot,
                        postcondition_version=POSTCONDITION_VERSION,
                        postcondition={"requires": "readback" if spec.kind == "CHECK" else "contact_logged"},
                        deadline=spec.hold_until.isoformat(),
                    )
                )
        except psycopg.errors.UniqueViolation:
            rows.append(
                repo.get_execution_task_by_business_key(
                    conn, tenant_id=spec.tenant_id, operation=spec.operation,
                    business_key=spec.business_key,
                )
            )
    return rows


def cancel_stale(conn, stale: Iterable[WorkSpec], *, repo=None) -> dict[str, list[str]]:
    """只取消尚未領取的失效工作；在途 execution 不改寫，回報供執行前核對攔截。"""
    if repo is None:
        from db.repository import execution_repository as repo
    result = {"cancelled": [], "left_in_flight": [], "missing": []}
    for spec in stale:
        row = repo.get_execution_task_by_business_key(
            conn, tenant_id=spec.tenant_id, operation=spec.operation,
            business_key=spec.business_key,
        )
        if row is None:
            result["missing"].append(spec.business_key)
        elif row["status"] in CANCELLABLE_STATUS:
            repo.update_task_status(
                conn, tenant_id=spec.tenant_id, task_id=row["id"],
                expected_revision=row["revision"], new_status="CANCELLED", next_run_at=None,
            )
            result["cancelled"].append(spec.business_key)
        elif row["status"] not in {"DONE", "FAILED", "CANCELLED"}:
            result["left_in_flight"].append(spec.business_key)
    return result
