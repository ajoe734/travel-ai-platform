"""J-09 已驗證觀察值的唯讀投影。無外部操作、排程或授權能力。"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    work_id: str
    quote_id: str


@dataclass(frozen=True)
class Line:
    item: str
    kind: str
    currency: str
    amount_minor: int
    terms_hash: str


@dataclass(frozen=True)
class Quote:
    scope: Scope
    revision: int
    content_hash: str
    lines: frozenset[Line]


@dataclass(frozen=True)
class Observation:
    scope: Scope
    item: str
    revision: int
    status: str
    owner: str
    due_at: datetime
    connection_impact: str
    cancellation_impact: str
    depends_on: frozenset[str] = frozenset()
    hold_until: datetime | None = None
    evidence_ref: str | None = None
    contact_sent: bool = False


@dataclass(frozen=True)
class Segment:
    source: Observation
    effective_status: str
    next_action: str | None
    risk_at: datetime | None


@dataclass(frozen=True)
class LineDifference:
    before: Line
    after: Line


@dataclass(frozen=True)
class ItineraryState:
    segments: dict[str, Segment]
    supply_label: str
    earliest_hold: datetime | None
    changed: frozenset[str]
    affected: frozenset[str]
    required_consent: Quote | None
    delta_minor: dict[str, int]
    line_differences: dict[str, LineDifference] = field(default_factory=dict)


_ACTIONS = {
    "REQUESTED": "等待",
    "PENDING": "等待",
    "UNKNOWN": "查核",
    "HELD": "等待",
    "EXPIRED": "重查",
    "CONFIRMED": None,
    "CANCELLED": "評估取消影響",
    "DECLINED": "評估替代方案",
}
_EVIDENCED = {"CONFIRMED", "HELD", "CANCELLED", "DECLINED", "EXPIRED"}


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("時間必須含時區")
    return value.astimezone(timezone.utc)


def _lines(quote: Quote) -> dict[str, Line]:
    lines = {line.item: line for line in quote.lines}
    if (
        len(quote.lines) != 4
        or len(lines) != 4
        or {line.kind for line in quote.lines} != {"住宿", "接送", "體驗", "票券"}
        or type(quote.revision) is not int
        or quote.revision < 1
        or not quote.content_hash.strip()
        or not all(
            v.strip()
            for v in (quote.scope.tenant_id, quote.scope.work_id, quote.scope.quote_id)
        )
    ):
        raise ValueError("需同案四段完整報價")
    for line in lines.values():
        if (
            not line.item.strip()
            or not line.terms_hash.strip()
            or len(line.currency) != 3
            or not line.currency.isascii()
            or not line.currency.isalpha()
            or not line.currency.isupper()
            or type(line.amount_minor) is not int
            or line.amount_minor < 0
        ):
            raise ValueError("無效分項或金額")
    return lines


def _latest(
    observations: Iterable[Observation], scope: Scope, items: set[str]
) -> dict[str, Observation]:
    seen = {}
    latest = {}
    for row in observations:
        if (
            row.scope != scope
            or row.item not in items
            or type(row.revision) is not int
            or row.revision < 1
            or row.status not in _ACTIONS
            or not row.depends_on <= items - {row.item}
            or not all(
                v.strip()
                for v in (row.owner, row.connection_impact, row.cancellation_impact)
            )
        ):
            raise ValueError("無效分段、責任或關聯")
        _utc(row.due_at)
        if (row.status == "HELD") != (row.hold_until is not None):
            raise ValueError("只有保留中必須提供期限")
        if row.hold_until is not None:
            _utc(row.hold_until)
        if row.status in _EVIDENCED and not (row.evidence_ref or "").strip():
            raise ValueError("缺少供應結果證據")
        if seen.setdefault((row.item, row.revision), row) != row:
            raise ValueError("同版觀察衝突")
        if row.item not in latest or latest[row.item].revision < row.revision:
            latest[row.item] = row
    if latest.keys() != items:
        raise ValueError("缺少分段觀察")
    return latest


def aggregate_itinerary(
    observations: Iterable[Observation],
    *,
    quote: Quote,
    now: datetime,
    lead: timedelta,
    previous: Quote | None = None,
    valid_consent: Quote | None = None,
) -> ItineraryState:
    """依分段版本重播。valid_consent 僅接受可信流程已驗證的完整報價快照。"""
    now = _utc(now)
    if lead <= timedelta(0):
        raise ValueError("提前量必須為正")
    lines = _lines(quote)
    if valid_consent is not None:
        _lines(valid_consent)
    rows = _latest(observations, quote.scope, set(lines))
    differences = {}
    if previous is not None:
        old = _lines(previous)
        if (
            previous.scope != quote.scope
            or previous.revision >= quote.revision
            or old.keys() != lines.keys()
            or previous.content_hash == quote.content_hash
            or any(old[i].kind != lines[i].kind for i in lines)
        ):
            raise ValueError("須為同案同分項的新版報價")
        differences = {
            item: LineDifference(old[item], lines[item])
            for item in sorted(lines)
            if old[item] != lines[item]
        }

    changed = frozenset(differences)
    delta = {}
    for diff in differences.values():
        for line, sign in ((diff.before, -1), (diff.after, 1)):
            delta[line.currency] = delta.get(line.currency, 0) + sign * line.amount_minor

    segments = {}
    holds = []
    affected = set(changed)
    for item, row in sorted(rows.items()):
        status = row.status
        action = _ACTIONS[status]
        risk_at = None
        if row.hold_until is not None:
            deadline = _utc(row.hold_until)
            risk_at = deadline - lead
            if now >= deadline:
                status = "EXPIRED"
                action = _ACTIONS[status]
            else:
                holds.append(deadline)
                if now >= risk_at:
                    action = "跟催"
        if status != "CONFIRMED":
            affected.add(item)
        segments[item] = Segment(row, status, action, risk_at)

    # 僅擴展需要評估的銜接範圍，不改寫供應結果。循環相依亦會收斂。
    while (
        downstream := {i for i, row in rows.items() if row.depends_on & affected}
        - affected
    ):
        affected.update(downstream)
    confirmed = sum(s.effective_status == "CONFIRMED" for s in segments.values())
    label = "全部確認" if confirmed == 4 else "部分確認" if confirmed else "未確認"
    return ItineraryState(
        segments,
        label,
        min(holds, default=None),
        changed,
        frozenset(affected),
        None if valid_consent == quote else quote,
        delta,
        differences,
    )
