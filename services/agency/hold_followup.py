"""依 aggregate_itinerary 的分段投影產生可去重的跟催／逾期查核工作。

本模組只消費 #43 的 ItineraryState，不另存分段狀態、不自建排程。
- plan_work / reconcile_work 為純函式：以固定時鐘重播得到同一組 WorkSpec，並防止版本倒退。
- 識別採用無歧義結構編碼並綁定完整 scope（tenant_id, case_id, work_id, quote_id）。
- persist_work / cancel_stale 只經既有 db.repository.execution_repository 寫入
  execution_task，沿用 (tenant, operation, business_key) 唯一約束去重；
  唯一衝突後僅接受查得且 request_hash／scope 相符的勝者；
  若同鍵工作係尚未派送（無租約且無 execution_attempt）的 CANCELLED 列，
  於重新生效時安全轉回 NEW 並保留原 task_id。
- 不呼叫供應商、不通知、不取消、不訂位；「聯絡已送」不代表供應確認。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Iterable, Mapping
from uuid import NAMESPACE_URL, uuid5

from services.agency.itinerary_state import ItineraryState, Scope, Segment

FOLLOWUP_OPERATION = "agency.hold_followup"
CHECK_OPERATION = "agency.hold_expiry_check"
_KINDS = {"FOLLOWUP": FOLLOWUP_OPERATION, "CHECK": CHECK_OPERATION}
HOLD_OPERATIONS = frozenset(_KINDS.values())
_KIND_ORDER = {"FOLLOWUP": 1, "CHECK": 2}
KEY_VERSION = "hold-followup-v3"
POSTCONDITION_VERSION = "hold-followup-v1"
# 只取消尚未被執行層領取的工作；其餘（含在途）不改寫。
CANCELLABLE_STATUS = frozenset({"NEW", "READY"})


def _require_non_empty(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"缺少或無效的{label}")
    return value


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("時間必須含時區")
    return value.astimezone(timezone.utc)


def _validate_scope(scope: Scope) -> Scope:
    _require_non_empty(scope.tenant_id, "租戶")
    _require_non_empty(scope.work_id, "工作")
    _require_non_empty(scope.quote_id, "報價")
    return scope


def _state_scope(state: ItineraryState) -> Scope:
    if not state.segments:
        raise ValueError("缺少分段觀察")
    scopes = {seg.source.scope for seg in state.segments.values()}
    if len(scopes) != 1:
        raise ValueError("分段屬於不同範圍")
    return _validate_scope(next(iter(scopes)))


@dataclass(frozen=True)
class ProjectionVersion:
    """權威投影版本快照，用於防止舊報價、舊觀察、舊期限或舊排程重播造成狀態倒退。"""

    scope: Scope
    segment_revisions: Mapping[str, int]
    segment_risk_at: Mapping[str, datetime | None] | None = None
    segment_hold_until: Mapping[str, datetime | None] | None = None

    def __post_init__(self) -> None:
        _validate_scope(self.scope)
        normalized: dict[str, int] = {}
        for item, rev in sorted(self.segment_revisions.items()):
            _require_non_empty(item, "分段")
            if type(rev) is not int or rev < 1:
                raise ValueError(f"分段 {item} 的權威版本無效")
            normalized[item] = rev
        object.__setattr__(self, "segment_revisions", MappingProxyType(normalized))
        normalized_risks: dict[str, datetime | None] | None = None
        if self.segment_risk_at is not None:
            normalized_risks = {}
            for item, risk in sorted(self.segment_risk_at.items()):
                _require_non_empty(item, "分段")
                if item not in normalized:
                    raise ValueError(f"分段 {item} 缺少權威版本")
                normalized_risks[item] = _utc(risk) if risk is not None else None
            object.__setattr__(
                self, "segment_risk_at", MappingProxyType(normalized_risks)
            )
        normalized_holds: dict[str, datetime | None] | None = None
        if self.segment_hold_until is not None:
            normalized_holds = {}
            for item, hold in sorted(self.segment_hold_until.items()):
                _require_non_empty(item, "分段")
                if item not in normalized:
                    raise ValueError(f"分段 {item} 缺少權威版本")
                normalized_holds[item] = _utc(hold) if hold is not None else None
            object.__setattr__(
                self, "segment_hold_until", MappingProxyType(normalized_holds)
            )
        if normalized_risks is not None and normalized_holds is not None:
            for item in set(normalized_risks) & set(normalized_holds):
                risk = normalized_risks[item]
                hold = normalized_holds[item]
                if hold is None and risk is not None:
                    raise ValueError(f"分段 {item} 無權威期限卻有風險時點")
                if hold is not None and risk is not None and risk >= hold:
                    raise ValueError(f"分段 {item} 的權威風險時點必須早於期限")


def projection_version(state: ItineraryState) -> ProjectionVersion:
    """由當前最新 ItineraryState 萃取權威投影版本。"""
    scope = _state_scope(state)
    revs = {item: seg.source.revision for item, seg in sorted(state.segments.items())}
    holds = {
        item: (
            _utc(seg.source.hold_until)
            if seg.source.status == "HELD" and seg.source.hold_until is not None
            else None
        )
        for item, seg in sorted(state.segments.items())
    }
    risks = {
        item: (
            _utc(seg.risk_at)
            if seg.source.status == "HELD"
            and seg.source.hold_until is not None
            and seg.risk_at is not None
            else None
        )
        for item, seg in sorted(state.segments.items())
    }
    return ProjectionVersion(
        scope=scope,
        segment_revisions=revs,
        segment_risk_at=risks,
        segment_hold_until=holds,
    )


def _auth_segment_schedule(
    authoritative: ProjectionVersion | None, item: str, revision: int
) -> tuple[bool, datetime | None, bool, datetime | None]:
    if authoritative is None or revision != authoritative.segment_revisions.get(item, 0):
        return False, None, False, None
    has_auth_hold = (
        authoritative.segment_hold_until is not None
        and item in authoritative.segment_hold_until
    )
    auth_hold = (
        authoritative.segment_hold_until[item]
        if has_auth_hold and authoritative.segment_hold_until is not None
        else None
    )
    has_auth_risk = (
        authoritative.segment_risk_at is not None
        and item in authoritative.segment_risk_at
    )
    auth_risk = (
        authoritative.segment_risk_at[item]
        if has_auth_risk and authoritative.segment_risk_at is not None
        else None
    )
    return has_auth_hold, auth_hold, has_auth_risk, auth_risk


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

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError(f"不支援的工作類型: {self.kind!r}")
        _require_non_empty(self.tenant_id, "租戶")
        _require_non_empty(self.case_id, "案件")
        _require_non_empty(self.work_id, "工作")
        _require_non_empty(self.quote_id, "報價")
        _require_non_empty(self.item, "分段")
        _require_non_empty(self.origin_operation, "原操作識別")
        if type(self.observation_revision) is not int or self.observation_revision < 1:
            raise ValueError("觀察版本必須為正整數")
        if not isinstance(self.contact_sent, bool):
            raise ValueError("contact_sent 必須為布林值")
        hold_utc = _utc(self.hold_until)
        run_utc = _utc(self.run_at)
        if self.kind == "CHECK" and run_utc != hold_utc:
            raise ValueError("CHECK 工作的 run_at 必須等於 hold_until")
        if self.kind == "FOLLOWUP" and run_utc >= hold_utc:
            raise ValueError("FOLLOWUP 工作的 run_at 必須早於 hold_until")
        object.__setattr__(self, "hold_until", hold_utc)
        object.__setattr__(self, "run_at", run_utc)

    @property
    def operation(self) -> str:
        return _KINDS[self.kind]

    @property
    def _identity_canonical(self) -> str:
        # 結構化序列不可由使用者欄位含分隔符造成碰撞。
        return json.dumps(
            [
                KEY_VERSION,
                self.operation,
                self.tenant_id,
                self.case_id,
                self.work_id,
                self.quote_id,
                self.item,
                self.origin_operation,
                self.observation_revision,
                self.hold_until.isoformat(),
                self.run_at.isoformat(),
                self.kind,
            ],
            separators=(",", ":"),
            ensure_ascii=False,
        )

    @property
    def business_key(self) -> str:
        digest = hashlib.sha256(self._identity_canonical.encode("utf-8")).hexdigest()
        return f"agency.hold.{self.kind.lower()}:v3:{digest}"

    @property
    def identity_key(self) -> tuple[str, str]:
        return (self.operation, self.business_key)

    @property
    def task_id(self) -> str:
        # 決定性 id：並發喚醒算出同一 id，不依賴隨機值。
        return str(uuid5(NAMESPACE_URL, self._identity_canonical))

    @property
    def snapshot(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "work_id": self.work_id,
            "case_id": self.case_id,
            "quote_id": self.quote_id,
            "kind": self.kind,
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
        body = json.dumps(
            self.snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _holds(state: ItineraryState) -> Iterable[tuple[str, Segment]]:
    for item, seg in sorted(state.segments.items()):
        if seg.source.status == "HELD" and seg.source.hold_until is not None:
            yield item, seg


def _spec(
    kind: str,
    tenant_id: str,
    case_id: str,
    seg: Segment,
    item: str,
    origins: Mapping[str, str],
    run_at: datetime,
) -> WorkSpec:
    row = seg.source
    origin = (origins.get(item) or "").strip()
    if not origin:
        raise ValueError(f"分段 {item} 缺少原操作識別")
    return WorkSpec(
        kind,
        tenant_id,
        case_id,
        row.scope.work_id,
        row.scope.quote_id,
        item,
        origin,
        row.revision,
        _utc(row.hold_until),  # type: ignore[arg-type]
        _utc(run_at),
        row.contact_sent,
    )


def _validate_authoritative(
    authoritative: ProjectionVersion | None, scope: Scope
) -> None:
    if authoritative is None:
        return
    if (
        authoritative.scope.tenant_id != scope.tenant_id
        or authoritative.scope.work_id != scope.work_id
    ):
        raise ValueError("權威投影版本不屬同租戶或工作")


def plan_work(
    state: ItineraryState,
    *,
    case_id: str,
    origins: Mapping[str, str],
    now: datetime,
    authoritative: ProjectionVersion | None = None,
) -> list[WorkSpec]:
    """目前時點應存在的工作：風險後到期前＝跟催，到期當刻起＝原操作查核。

    提供 authoritative 時，舊報價或低於權威版本的分段不產生工作。
    """
    now = _utc(now)
    _require_non_empty(case_id, "案件")
    scope = _state_scope(state)
    _validate_authoritative(authoritative, scope)
    if authoritative is not None and authoritative.scope.quote_id != scope.quote_id:
        return []

    out: list[WorkSpec] = []
    for item, seg in _holds(state):
        row = seg.source
        auth_rev = (
            authoritative.segment_revisions.get(item, 0)
            if authoritative is not None
            else 0
        )
        if authoritative is not None and row.revision < auth_rev:
            continue
        has_auth_hold, auth_hold, has_auth_risk, auth_risk = _auth_segment_schedule(
            authoritative, item, row.revision
        )
        deadline = _utc(row.hold_until)  # type: ignore[arg-type]
        if has_auth_hold and (auth_hold is None or deadline != auth_hold):
            continue
        if has_auth_risk and auth_risk is None:
            continue
        if seg.risk_at is not None and seg.risk_at <= now < deadline:
            if has_auth_risk and _utc(seg.risk_at) != auth_risk:
                continue
            out.append(
                _spec(
                    "FOLLOWUP",
                    row.scope.tenant_id,
                    case_id,
                    seg,
                    item,
                    origins,
                    seg.risk_at,
                )
            )
        elif now >= deadline:
            out.append(
                _spec(
                    "CHECK",
                    row.scope.tenant_id,
                    case_id,
                    seg,
                    item,
                    origins,
                    deadline,
                )
            )
    return out


def next_wakeup(state: ItineraryState, *, now: datetime) -> datetime | None:
    """下一個需要重新投影的時點（僅供耐久排程設定 next_run_at 使用）。"""
    now = _utc(now)
    points = []
    for _, seg in _holds(state):
        deadline = _utc(seg.source.hold_until)  # type: ignore[arg-type]
        points += [p for p in (seg.risk_at, deadline) if p is not None and p > now]
    return min(points, default=None)


def is_actionable(
    spec: WorkSpec,
    state: ItineraryState,
    *,
    case_id: str,
    origins: Mapping[str, str],
    now: datetime,
    authoritative: ProjectionVersion | None = None,
) -> bool:
    """執行前再核對：完整 scope、權威版本、改期、撤回、已確認或時點不符皆回傳 False。"""
    now = _utc(now)
    _require_non_empty(case_id, "案件")
    scope = _state_scope(state)
    _validate_authoritative(authoritative, scope)
    if (spec.tenant_id, spec.work_id, spec.quote_id, spec.case_id) != (
        scope.tenant_id,
        scope.work_id,
        scope.quote_id,
        case_id,
    ):
        return False
    if authoritative is not None:
        if authoritative.scope != scope:
            return False
        if spec.observation_revision < authoritative.segment_revisions.get(spec.item, 0):
            return False
        has_auth_hold, auth_hold, has_auth_risk, auth_risk = _auth_segment_schedule(
            authoritative, spec.item, spec.observation_revision
        )
        if has_auth_hold and (auth_hold is None or spec.hold_until != auth_hold):
            return False
        if has_auth_risk:
            if auth_risk is None:
                return False
            if spec.kind == "FOLLOWUP" and spec.run_at != auth_risk:
                return False
    planned = plan_work(
        state, case_id=case_id, origins=origins, now=now, authoritative=authoritative
    )
    return any(
        p.identity_key == spec.identity_key
        and p.request_hash == spec.request_hash
        and p == spec
        for p in planned
    )


def reconcile_work(
    state: ItineraryState,
    existing: Iterable[WorkSpec],
    *,
    case_id: str,
    origins: Mapping[str, str],
    now: datetime,
    authoritative: ProjectionVersion | None = None,
) -> tuple[list[WorkSpec], list[WorkSpec]]:
    """回傳 (需建立, 已失效)。

    - 相同觀察重播不再建立。
    - 同報價若既有工作或 authoritative 顯示分段已有更高版本，舊版投影不會補建舊工作，
      也不會把水位以上的新版工作列為 stale；低於水位的舊工作仍可列為 stale。
    - 若 authoritative 指向其他報價，舊報價重播不建立亦不撤銷新報價工作。
    - 跨報價升級或期限／版本推進時，舊工作列為 stale。
    """
    now = _utc(now)
    _require_non_empty(case_id, "案件")
    scope = _state_scope(state)
    _validate_authoritative(authoritative, scope)

    have: dict[tuple[str, str], WorkSpec] = {}
    for spec in existing:
        if (spec.tenant_id, spec.work_id, spec.case_id) != (
            scope.tenant_id,
            scope.work_id,
            case_id,
        ):
            raise ValueError("既有工作不屬同租戶、工作或案件")
        prev = have.get(spec.identity_key)
        if prev is not None and prev != spec:
            raise ValueError("既有工作識別衝突")
        have[spec.identity_key] = spec

    if authoritative is not None and authoritative.scope.quote_id != scope.quote_id:
        return [], []

    watermark: dict[str, int] = (
        dict(authoritative.segment_revisions) if authoritative is not None else {}
    )
    existing_max_kind: dict[tuple[str, int, datetime], int] = {}
    for spec in have.values():
        if spec.quote_id == scope.quote_id:
            prev_rev = watermark.get(spec.item, 0)
            if spec.observation_revision > prev_rev:
                watermark[spec.item] = spec.observation_revision
            slot = (spec.item, spec.observation_revision, spec.hold_until)
            existing_max_kind[slot] = max(
                existing_max_kind.get(slot, 0), _KIND_ORDER[spec.kind]
            )

    regressed_items = {
        item
        for item, seg in state.segments.items()
        if seg.source.revision < watermark.get(item, 0)
    }

    stale_hold_items: set[str] = set()
    stale_risk_items: set[str] = set()
    if authoritative is not None:
        for item, seg in state.segments.items():
            if item in regressed_items:
                continue
            has_auth_hold, auth_hold, has_auth_risk, auth_risk = _auth_segment_schedule(
                authoritative, item, seg.source.revision
            )
            seg_hold = (
                _utc(seg.source.hold_until)
                if seg.source.status == "HELD" and seg.source.hold_until is not None
                else None
            )
            seg_risk = (
                _utc(seg.risk_at)
                if seg.source.status == "HELD"
                and seg.source.hold_until is not None
                and seg.risk_at is not None
                else None
            )
            if has_auth_hold and seg_hold != auth_hold:
                stale_hold_items.add(item)
            if has_auth_risk and seg_risk != auth_risk:
                stale_risk_items.add(item)
    stale_schedule_items = stale_hold_items | stale_risk_items

    wanted: dict[tuple[str, str], WorkSpec] = {}
    for spec in plan_work(
        state, case_id=case_id, origins=origins, now=now, authoritative=authoritative
    ):
        if spec.item in regressed_items:
            continue
        slot = (spec.item, spec.observation_revision, spec.hold_until)
        if _KIND_ORDER[spec.kind] < existing_max_kind.get(slot, 0):
            continue
        if spec.identity_key in wanted:
            raise ValueError("規劃工作識別衝突")
        wanted[spec.identity_key] = spec

    for key, spec in wanted.items():
        existing_spec = have.get(key)
        if existing_spec is not None and (
            existing_spec.request_hash != spec.request_hash or existing_spec != spec
        ):
            raise ValueError("既有工作與規劃工作同鍵異內容衝突")

    create = [spec for key, spec in wanted.items() if key not in have]

    stale: list[WorkSpec] = []
    for key, spec in have.items():
        if key in wanted:
            continue
        if spec.quote_id == scope.quote_id:
            seg = state.segments.get(spec.item)
            state_rev = seg.source.revision if seg is not None else 0
            if (
                spec.item in regressed_items
                and spec.observation_revision >= watermark.get(spec.item, 0)
            ):
                continue
            slot = (spec.item, spec.observation_revision, spec.hold_until)
            has_auth_hold, auth_hold, has_auth_risk, auth_risk = _auth_segment_schedule(
                authoritative, spec.item, spec.observation_revision
            )
            if (
                spec.item in stale_schedule_items
                and authoritative is not None
                and spec.observation_revision == state_rev
                and spec.origin_operation == (origins.get(spec.item) or "").strip()
                and _KIND_ORDER[spec.kind] >= existing_max_kind.get(slot, 0)
            ):
                hold_matches = (
                    (auth_hold is not None and spec.hold_until == auth_hold)
                    if has_auth_hold
                    else (
                        seg is not None
                        and seg.source.status == "HELD"
                        and seg.source.hold_until is not None
                        and spec.hold_until == _utc(seg.source.hold_until)
                    )
                )
                if hold_matches:
                    if (
                        spec.kind == "FOLLOWUP"
                        and (
                            (auth_risk is not None and spec.run_at == auth_risk)
                            if has_auth_risk
                            else True
                        )
                        and now < spec.hold_until
                    ):
                        continue
                    if spec.kind == "CHECK" and (
                        not has_auth_risk or auth_risk is not None
                    ):
                        continue
            expected_run_at = (
                _utc(seg.risk_at)
                if spec.kind == "FOLLOWUP" and seg is not None and seg.risk_at is not None
                else (
                    _utc(seg.source.hold_until)
                    if seg is not None and seg.source.hold_until is not None
                    else None
                )
            )
            if (
                seg is not None
                and seg.source.status == "HELD"
                and seg.source.hold_until is not None
                and spec.item not in stale_hold_items
                and spec.observation_revision == state_rev
                and spec.hold_until == _utc(seg.source.hold_until)
                and spec.origin_operation == (origins.get(spec.item) or "").strip()
                and expected_run_at == spec.run_at
                and _KIND_ORDER[spec.kind] >= existing_max_kind.get(slot, 0)
                and now < spec.run_at
                and not (
                    spec.item in stale_risk_items
                    and (
                        spec.kind == "FOLLOWUP"
                        or (has_auth_risk and auth_risk is None)
                    )
                )
            ):
                continue
        stale.append(spec)

    return create, stale


def spec_from_task(row: Mapping[str, Any]) -> WorkSpec:
    """由 execution_task 列還原 WorkSpec，並核對關鍵欄位一致，供 reconcile_work 比對既有工作。"""
    snap = row["request_snapshot"]
    kind = {v: k for k, v in _KINDS.items()}[row["operation"]]
    tenant_id = str(row["tenant_id"])
    work_id = str(row["work_id"])
    if "tenant_id" in snap and str(snap["tenant_id"]) != tenant_id:
        raise ValueError("task 快照 tenant_id 不一致")
    if "work_id" in snap and str(snap["work_id"]) != work_id:
        raise ValueError("task 快照 work_id 不一致")
    if "kind" in snap and snap["kind"] != kind:
        raise ValueError("task 快照 kind 不一致")
    contact_sent = snap.get("contact_sent", False)
    if not isinstance(contact_sent, bool):
        raise ValueError("task 快照 contact_sent 必須為布林值")
    if snap.get("supply_confirmed", False) is not False:
        raise ValueError("task 快照 supply_confirmed 不可為 True")
    if snap.get("external_side_effects", False) is not False:
        raise ValueError("task 快照 external_side_effects 不可為 True")
    spec = WorkSpec(
        kind,
        tenant_id,
        snap["case_id"],
        work_id,
        snap["quote_id"],
        snap["item"],
        snap["origin_operation"],
        snap["observation_revision"],
        datetime.fromisoformat(snap["hold_until"]),
        datetime.fromisoformat(snap["run_at"]),
        contact_sent,
    )
    if "business_key" in row and row["business_key"] != spec.business_key:
        raise ValueError("task business_key 與工作識別不一致")
    if "request_hash" in row and row["request_hash"] != spec.request_hash:
        raise ValueError("task request_hash 與快照不一致")
    return spec


# --- 耐久寫入：沿用 db.repository.execution_repository -----------------------


def _matches_stored_row(spec: WorkSpec, row: Mapping[str, Any]) -> bool:
    return (
        str(row["tenant_id"]) == spec.tenant_id
        and str(row["work_id"]) == spec.work_id
        and row["operation"] == spec.operation
        and row["business_key"] == spec.business_key
        and row["request_hash"] == spec.request_hash
    )


def _reactivate_cancelled_task(
    conn, repo, spec: WorkSpec, row: Mapping[str, Any]
) -> dict[str, Any]:
    """將尚未派送（無租約、無 attempt）且範圍與 request_hash 相符的 CANCELLED 列轉回 NEW。"""
    from db.repository.errors import IdempotencyConflict, VersionConflict

    details: Mapping[str, Any] = row
    if "lease_fence_token" not in row and hasattr(repo, "get_execution_task"):
        fetched = repo.get_execution_task(
            conn, tenant_id=spec.tenant_id, task_id=row["id"]
        )
        if fetched is None or not _matches_stored_row(spec, fetched):
            raise IdempotencyConflict(
                f"business_key {spec.business_key!r} does not match stored task request_hash or scope"
            )
        details = fetched
    if details["status"] != "CANCELLED":
        return dict(details)
    if (
        details.get("lease_fence_token") is not None
        or details.get("lease_holder") is not None
        or details.get("lease_until") is not None
    ):
        raise IdempotencyConflict(
            f"business_key {spec.business_key!r} was leased before cancellation and cannot be reactivated"
        )
    if (
        hasattr(repo, "next_attempt_no")
        and repo.next_attempt_no(conn, tenant_id=spec.tenant_id, task_id=details["id"])
        > 1
    ):
        raise IdempotencyConflict(
            f"business_key {spec.business_key!r} already has execution attempts and cannot be reactivated"
        )
    try:
        return repo.update_task_status(
            conn,
            tenant_id=spec.tenant_id,
            task_id=details["id"],
            expected_revision=details["revision"],
            new_status="NEW",
            next_run_at=None,
        )
    except VersionConflict:
        current = repo.get_execution_task_by_business_key(
            conn,
            tenant_id=spec.tenant_id,
            operation=spec.operation,
            business_key=spec.business_key,
        )
        if (
            current is not None
            and _matches_stored_row(spec, current)
            and current["status"] != "CANCELLED"
        ):
            return current
        raise


def persist_work(conn, specs: Iterable[WorkSpec], *, repo=None) -> list[dict[str, Any]]:
    """以既有 create_execution_task 建立工作。需在 tenant_transaction 內呼叫。

    - 同 key 同內容且非 CANCELLED 者（含在途與 DONE/FAILED）直接回傳既有列，不改寫狀態。
    - 並發競爭落敗者遇唯一約束時，回頭依 (tenant_id, operation, business_key) 查核勝者。
      僅當確實查得該列且 scope 與 request_hash 完全相符時才視為等冪重播；內容不同或查無對應列
      皆必須拒絕，不可吞掉 UniqueViolation。
    - 若同 key 同內容的既有列處於 CANCELLED，僅在未曾取得租約（lease_* 皆為 NULL）且無
      execution_attempt（next_attempt_no == 1）時，透過樂觀版本鎖安全轉回 NEW，保留原 task_id。
    """
    if repo is None:
        from db.repository import execution_repository as repo
    import psycopg
    from db.repository.errors import IdempotencyConflict

    rows: list[dict[str, Any]] = []
    for spec in specs:
        try:
            with conn.transaction():  # savepoint：唯一衝突不污染外層交易
                row = repo.create_execution_task(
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
                    postcondition={
                        "requires": "readback" if spec.kind == "CHECK" else "contact_logged"
                    },
                    deadline=spec.hold_until.isoformat(),
                )
                if not _matches_stored_row(spec, row):
                    raise IdempotencyConflict(
                        f"business_key {spec.business_key!r} already bound to a different request_hash"
                    )
                if row.get("status") == "CANCELLED":
                    row = _reactivate_cancelled_task(conn, repo, spec, row)
                rows.append(row)
        except psycopg.errors.UniqueViolation as exc:
            winner = repo.get_execution_task_by_business_key(
                conn,
                tenant_id=spec.tenant_id,
                operation=spec.operation,
                business_key=spec.business_key,
            )
            if winner is None:
                raise
            if not _matches_stored_row(spec, winner):
                raise IdempotencyConflict(
                    f"business_key {spec.business_key!r} already bound to a different request_hash"
                ) from exc
            if winner.get("status") == "CANCELLED":
                winner = _reactivate_cancelled_task(conn, repo, spec, winner)
            rows.append(winner)
    return rows


def cancel_stale(conn, stale: Iterable[WorkSpec], *, repo=None) -> dict[str, list[str]]:
    """只取消尚未領取的失效工作；在途 execution 不改寫，回報供執行前核對攔截。"""
    if repo is None:
        from db.repository import execution_repository as repo
    from db.repository.errors import IdempotencyConflict

    result: dict[str, list[str]] = {"cancelled": [], "left_in_flight": [], "missing": []}
    for spec in stale:
        row = repo.get_execution_task_by_business_key(
            conn,
            tenant_id=spec.tenant_id,
            operation=spec.operation,
            business_key=spec.business_key,
        )
        if row is None:
            result["missing"].append(spec.business_key)
            continue
        if not _matches_stored_row(spec, row):
            raise IdempotencyConflict(
                f"business_key {spec.business_key!r} does not match stale spec request_hash or scope"
            )
        if row["status"] in CANCELLABLE_STATUS:
            repo.update_task_status(
                conn,
                tenant_id=spec.tenant_id,
                task_id=row["id"],
                expected_revision=row["revision"],
                new_status="CANCELLED",
                next_run_at=None,
            )
            result["cancelled"].append(spec.business_key)
        elif row["status"] not in {"DONE", "FAILED", "CANCELLED"}:
            result["left_in_flight"].append(spec.business_key)
    return result
