"""唯讀檢查單組或整批租戶、渠道及盤點批次的退役證據。結果只供覆核。"""
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True, kw_only=True)
class RetirementEvidence:
    tenant_id: str
    channel: str
    # 批次綁定部署版本、環境、觀測窗口及該渠道的完整入口清單。
    assessment_id: str
    remaining_callers: int | None = None
    traffic_source: str | None = None
    runtime_ref: str | None = None
    calls: int | None = None
    in_flight: int | None = None
    pending: int | None = None
    unknown: int | None = None
    writes_stopped: bool | None = None
    migration_verified: bool | None = None
    replay_verified: bool | None = None
    rollback_verified: bool | None = None


@dataclass(frozen=True)
class RetirementReview:
    blockers: tuple[str, ...]

    @property
    def ready_for_review(self) -> bool:
        return not self.blockers


def is_identifier(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip()


def count_blockers(row: object, names: Iterable[str]) -> list[str]:
    """缺值、非整數與非零都阻塞。退役與回退共用。"""
    blockers = []
    for name in names:
        count = getattr(row, name)
        if count is None:
            blockers.append(f"MISSING_{name.upper()}")
        elif type(count) is not int or count < 0:
            blockers.append(f"INVALID_{name.upper()}")
        elif count:
            blockers.append(name.upper())
    return blockers


def assess_retirement(evidence: Iterable[RetirementEvidence], *, tenant_id: str,
                      channel: str, assessment_id: str) -> RetirementReview:
    """只採信同一批次的唯一完整快照，不跨列拼接、不以缺列補零。"""
    scope = tenant_id, channel, assessment_id
    if not all(map(is_identifier, scope)):
        return RetirementReview(("INVALID_SCOPE",))
    matches = [row for row in evidence
               if (row.tenant_id, row.channel, row.assessment_id) == scope]
    if not matches:
        return RetirementReview(("MISSING_SNAPSHOT",))
    if len(matches) != 1:
        return RetirementReview(("AMBIGUOUS_SNAPSHOT",))

    row = matches[0]
    blockers = []
    if row.traffic_source != "RUNTIME" or not is_identifier(row.runtime_ref):
        blockers.append("MISSING_RUNTIME_EVIDENCE")
    blockers += count_blockers(row, ("remaining_callers", "calls", "in_flight", "pending", "unknown"))
    for name in ("writes_stopped", "migration_verified", "replay_verified", "rollback_verified"):
        verified = getattr(row, name)
        if verified is not True:
            prefix = "MISSING" if verified is None else "UNCONFIRMED"
            blockers.append(f"{prefix}_{name.upper()}")
    return RetirementReview(tuple(blockers))


# 鍵順序與單組判定一致：tenant_id、channel、assessment_id。
RetirementScope = tuple[str, str, str]


@dataclass(frozen=True)
class RetirementInventoryReview:
    blockers: tuple[str, ...]
    groups: tuple[tuple[RetirementScope, RetirementReview], ...]

    @property
    def ready_for_review(self) -> bool:
        return bool(self.groups) and not self.blockers and all(
            review.ready_for_review for _, review in self.groups
        )


def assess_retirement_inventory(
    evidence: Iterable[RetirementEvidence], *, expected: Iterable[RetirementScope],
) -> RetirementInventoryReview:
    """以獨立部署清冊核對整批快照。無效鍵不參與分組，整批保留阻塞。"""
    blockers = set()
    scopes = set()
    duplicates = set()
    for key in expected:
        if not isinstance(key, tuple) or len(key) != 3 or not all(map(is_identifier, key)):
            blockers.add("INVALID_SCOPE")
            continue
        if key in scopes:
            duplicates.add(key)
        scopes.add(key)
    if not scopes and not blockers:
        blockers.add("EMPTY_INVENTORY")

    snapshots: dict[RetirementScope, list[RetirementEvidence]] = {}
    for row in evidence:
        key = row.tenant_id, row.channel, row.assessment_id
        if not all(map(is_identifier, key)):
            blockers.add("INVALID_SNAPSHOT_SCOPE")
            continue
        snapshots.setdefault(key, []).append(row)

    groups = []
    for key in sorted(scopes):
        tenant_id, channel, assessment_id = key
        review = assess_retirement(
            snapshots.pop(key, ()), tenant_id=tenant_id,
            channel=channel, assessment_id=assessment_id,
        )
        if key in duplicates:
            review = RetirementReview(("DUPLICATE_EXPECTED_SCOPE", *review.blockers))
        groups.append((key, review))
    for key in sorted(snapshots):
        groups.append((key, RetirementReview(("UNEXPECTED_SNAPSHOT",))))
    return RetirementInventoryReview(tuple(sorted(blockers)), tuple(groups))
