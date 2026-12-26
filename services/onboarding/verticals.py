"""FV1-ONBOARD-DYNAMIC-VERTICAL: 有版本、租戶專屬、附依據的業態設定。

業態設定屬於導入規劃資料，不構成授權，也不能推定價格、名額或政策。
新業態草案只屬於建立它的商家；升級為全平台共用設定須另經審查且去識別化。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import re
from typing import Any, Callable, Mapping, Sequence


def _text(*values: Any) -> None:
    if any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("引用及欄位名稱不可空白")


def _names(values: Any) -> None:
    if not isinstance(values, tuple):
        raise ValueError("需要欄位序列")
    _text(*values)
    if len(set(values)) != len(values):
        raise ValueError("重複欄位")


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    merchant_id: str

    def __post_init__(self) -> None:
        _text(self.tenant_id, self.merchant_id)


SUPPORTED_CAPACITY_MODELS = frozenset({
    "ROOM_NIGHT",
    "MULTI_ROOM_NIGHT",
    "TIMESLOT",
    "TIMESLOT_SHARED",
    "DEPARTURE_SEAT_OR_VEHICLE",
    "TICKET_RESERVATION",
    "SUPPLIER_CONFIRMATION",
})

COMMON_DOCUMENT_FIELDS = (
    "analytics",
    "channel",
    "data_use",
    "escalation",
    "faq",
    "notification",
    "phone",
    "policy",
    "quiet_hours",
)
COMMON_LIVE_FIELDS = ("booking", "payment", "refund")
COMMON_FIELDS = frozenset(COMMON_DOCUMENT_FIELDS) | frozenset(COMMON_LIVE_FIELDS)

BUILTIN_LIVE_FIELDS = frozenset({
    "room_availability",
    "booking",
    "payment",
    "refund",
    "issuance",
    "redemption",
})

NEVER_DOCUMENT_FIELDS = BUILTIN_LIVE_FIELDS | frozenset({
    "price",
    "availability",
    "inventory",
    "order_status",
})

TRANSACTION_FIELDS = frozenset({
    "booking",
    "payment",
    "refund",
    "quote",
    "room_availability",
    "issuance",
    "redemption",
    "dispatch",
    "supplier_confirmation",
})

BUILTIN_VERTICAL_NAMES = frozenset({
    "lodging",
    "agency",
    "transport",
    "experience",
    "ticket",
})

_FORBIDDEN_DRAFTER_KEYS = frozenset({
    "authorized",
    "approved",
    "production_enabled",
    "confirmations",
    "policies",
    "prices",
    "quotas",
    "inventory_counts",
})


class VerticalStatus(str, Enum):
    BUILTIN = "BUILTIN"
    DRAFT = "DRAFT"
    CONFIRMED = "CONFIRMED"


class BasisSourceKind(str, Enum):
    BUILTIN_CATALOG = "BUILTIN_CATALOG"
    COMMON_DEFAULT = "COMMON_DEFAULT"
    MERCHANT_DESCRIPTION = "MERCHANT_DESCRIPTION"
    REGISTERED_SOURCE = "REGISTERED_SOURCE"
    MODEL_DRAFT = "MODEL_DRAFT"


_FIELD_BASIS_KEYS = frozenset({"field", "category", "source_kind", "evidence_ref", "rationale"})
_DRAFT_CONFLICT_KEYS = frozenset({"field", "reason", "evidence_refs", "detail"})
_VERTICAL_CONFIG_KEYS = frozenset({
    "name",
    "version",
    "clarification_fields",
    "document_fields",
    "live_fields",
    "owner_scope",
    "status",
    "capacity_model",
    "basis",
    "conflicts",
    "promotion_requires_review",
})


def _exact_keys(data: Any, expected: frozenset[str], label: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping) or set(data.keys()) != expected:
        raise ValueError(f"{label}結構錯誤")
    return data


@dataclass(frozen=True)
class FieldBasis:
    field: str
    category: str
    source_kind: BasisSourceKind
    evidence_ref: str
    rationale: str

    def __post_init__(self) -> None:
        _text(self.field, self.category, self.evidence_ref, self.rationale)
        if self.field.strip() != self.field or self.field == "*":
            raise ValueError("欄位名稱不合法")
        if self.category not in ("document", "live"):
            raise ValueError("欄位分類須為 document 或 live")
        object.__setattr__(self, "source_kind", BasisSourceKind(self.source_kind))
        if self.category == "document" and self.field in NEVER_DOCUMENT_FIELDS:
            raise ValueError("即時或交易欄位不可設為文件回答")

    def to_dict(self) -> dict[str, str]:
        return {
            "field": self.field,
            "category": self.category,
            "source_kind": self.source_kind.value,
            "evidence_ref": self.evidence_ref,
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, data: Any) -> FieldBasis:
        raw = _exact_keys(data, _FIELD_BASIS_KEYS, "欄位依據")
        return cls(
            field=raw["field"],
            category=raw["category"],
            source_kind=BasisSourceKind(raw["source_kind"]),
            evidence_ref=raw["evidence_ref"],
            rationale=raw["rationale"],
        )


@dataclass(frozen=True)
class DraftConflict:
    field: str
    reason: str
    evidence_refs: tuple[str, ...]
    detail: str

    def __post_init__(self) -> None:
        _text(self.field, self.reason, self.detail)
        _names(self.evidence_refs)
        if not self.evidence_refs:
            raise ValueError("衝突紀錄須附依據")

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "reason": self.reason,
            "evidence_refs": list(self.evidence_refs),
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Any) -> DraftConflict:
        raw = _exact_keys(data, _DRAFT_CONFLICT_KEYS, "業態草案衝突")
        refs = raw["evidence_refs"]
        if not isinstance(refs, list):
            raise ValueError("衝突依據須為序列")
        return cls(
            field=raw["field"],
            reason=raw["reason"],
            evidence_refs=tuple(refs),
            detail=raw["detail"],
        )


@dataclass(frozen=True)
class ClarificationPrompt:
    field: str
    reason: str
    evidence_refs: tuple[str, ...]
    detail: str

    def __post_init__(self) -> None:
        _text(self.field, self.reason, self.detail)
        if self.reason not in ("MISSING", "MISSING_LIVE_SOURCE", "CONFLICT"):
            raise ValueError("詢問原因不合法")
        if not isinstance(self.evidence_refs, tuple):
            raise ValueError("需要依據序列")
        _text(*self.evidence_refs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "reason": self.reason,
            "evidence_refs": list(self.evidence_refs),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class VerticalConfig:
    name: str
    version: str
    clarification_fields: tuple[str, ...]
    document_fields: tuple[str, ...]
    live_fields: tuple[str, ...]
    owner_scope: Scope | None = None
    status: VerticalStatus = VerticalStatus.DRAFT
    capacity_model: str | None = None
    basis: tuple[FieldBasis, ...] = ()
    conflicts: tuple[DraftConflict, ...] = ()
    promotion_requires_review: bool = True

    def __post_init__(self) -> None:
        _text(self.name, self.version)
        if self.name.strip() != self.name or self.name == "*":
            raise ValueError("業態名稱不合法")
        if self.version.strip() != self.version:
            raise ValueError("業態版本不合法")
        object.__setattr__(self, "status", VerticalStatus(self.status))
        if type(self.promotion_requires_review) is not bool:
            raise ValueError("升級審查旗標須為布林值")
        if self.status == VerticalStatus.BUILTIN:
            if self.owner_scope is not None:
                raise ValueError("內建業態不可綁定單一商家")
        else:
            if not isinstance(self.owner_scope, Scope):
                raise ValueError("自訂業態必須綁定單一商家")
            if self.name in BUILTIN_VERTICAL_NAMES:
                raise ValueError("內建業態名稱不可覆寫")
            if not self.promotion_requires_review:
                raise ValueError("自訂業態升級為共用設定必須經過審查")
        _names(self.clarification_fields)
        _names(self.document_fields)
        _names(self.live_fields)
        doc_set = set(self.document_fields)
        live_set = set(self.live_fields)
        clar_set = set(self.clarification_fields)
        if doc_set & live_set:
            raise ValueError("文件欄位與即時欄位不可重疊")
        if (doc_set | live_set) != clar_set:
            raise ValueError("需要釐清的項目必須等於文件與即時項目之聯集")
        if doc_set & NEVER_DOCUMENT_FIELDS:
            raise ValueError("即時或交易欄位不可設為文件回答")
        if self.capacity_model is not None and (
            not isinstance(self.capacity_model, str) or self.capacity_model not in SUPPORTED_CAPACITY_MODELS
        ):
            raise ValueError("不支援的容量模型")
        if not isinstance(self.basis, tuple) or not all(isinstance(b, FieldBasis) for b in self.basis):
            raise ValueError("欄位依據格式錯誤")
        if not isinstance(self.conflicts, tuple) or not all(isinstance(c, DraftConflict) for c in self.conflicts):
            raise ValueError("衝突紀錄格式錯誤")
        allowed_basis_fields = clar_set | COMMON_FIELDS
        for entry in self.basis:
            if entry.field not in allowed_basis_fields:
                raise ValueError(f"依據欄位不屬於此業態或共通項目：{entry.field}")
        for field in self.clarification_fields:
            expected_cat = "live" if field in live_set else "document"
            if not any(b.field == field and b.category == expected_cat for b in self.basis):
                raise ValueError(f"業態欄位缺少相符依據：{field}")

    @property
    def is_builtin(self) -> bool:
        return self.status == VerticalStatus.BUILTIN

    def belongs_to(self, scope: Scope) -> bool:
        return self.is_builtin or self.owner_scope == scope

    def confirm(
        self,
        new_version: str,
        *,
        capacity_model: str | None = None,
        resolved_conflicts: Sequence[str] = (),
    ) -> VerticalConfig:
        if self.is_builtin:
            raise ValueError("內建業態不需商家確認")
        _text(new_version)
        if new_version.strip() != new_version or new_version == self.version:
            raise ValueError("確認後必須建立新版本")
        if isinstance(resolved_conflicts, (str, bytes)):
            raise ValueError("resolved_conflicts 須為欄位序列")
        resolved = set(resolved_conflicts)
        remaining = tuple(c for c in self.conflicts if c.field not in resolved)
        if remaining:
            raise ValueError("尚有未解決的草案衝突：" + ", ".join(c.field for c in remaining))
        target_model = self.capacity_model if capacity_model is None else capacity_model
        return replace(
            self,
            version=new_version,
            status=VerticalStatus.CONFIRMED,
            capacity_model=target_model,
            conflicts=(),
            promotion_requires_review=True,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "clarification_fields": list(self.clarification_fields),
            "document_fields": list(self.document_fields),
            "live_fields": list(self.live_fields),
            "owner_scope": (
                None
                if self.owner_scope is None
                else {"tenant_id": self.owner_scope.tenant_id, "merchant_id": self.owner_scope.merchant_id}
            ),
            "status": self.status.value,
            "capacity_model": self.capacity_model,
            "basis": [b.to_dict() for b in self.basis],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "promotion_requires_review": self.promotion_requires_review,
        }

    @classmethod
    def from_dict(cls, data: Any, *, allow_builtin: bool = False) -> VerticalConfig:
        raw = _exact_keys(data, _VERTICAL_CONFIG_KEYS, "業態設定")
        status = VerticalStatus(raw["status"])
        if status == VerticalStatus.BUILTIN and not allow_builtin:
            raise ValueError("不可從租戶儲存載入內建業態")
        for key in ("clarification_fields", "document_fields", "live_fields", "basis", "conflicts"):
            if not isinstance(raw[key], list):
                raise ValueError(f"業態設定欄位格式錯誤：{key}")
        owner_raw = raw["owner_scope"]
        owner_scope = None
        if owner_raw is not None:
            if not isinstance(owner_raw, Mapping) or set(owner_raw.keys()) != {"tenant_id", "merchant_id"}:
                raise ValueError("業態歸屬範圍格式錯誤")
            owner_scope = Scope(owner_raw["tenant_id"], owner_raw["merchant_id"])
        return cls(
            name=raw["name"],
            version=raw["version"],
            clarification_fields=tuple(raw["clarification_fields"]),
            document_fields=tuple(raw["document_fields"]),
            live_fields=tuple(raw["live_fields"]),
            owner_scope=owner_scope,
            status=status,
            capacity_model=raw["capacity_model"],
            basis=tuple(FieldBasis.from_dict(item) for item in raw["basis"]),
            conflicts=tuple(DraftConflict.from_dict(item) for item in raw["conflicts"]),
            promotion_requires_review=raw["promotion_requires_review"],
        )


def _builtin(
    name: str,
    doc_fields: tuple[str, ...],
    live_fields: tuple[str, ...],
    capacity_model: str,
) -> VerticalConfig:
    clar = tuple(sorted(set(doc_fields) | set(live_fields)))
    basis = tuple(
        FieldBasis(
            field=f,
            category="live" if f in live_fields else "document",
            source_kind=BasisSourceKind.BUILTIN_CATALOG,
            evidence_ref=f"builtin:{name}:v1",
            rationale="既有五種內建業態設定",
        )
        for f in clar
    )
    return VerticalConfig(
        name=name,
        version="builtin-v1",
        clarification_fields=clar,
        document_fields=tuple(sorted(doc_fields)),
        live_fields=tuple(sorted(live_fields)),
        owner_scope=None,
        status=VerticalStatus.BUILTIN,
        capacity_model=capacity_model,
        basis=basis,
        conflicts=(),
        promotion_requires_review=False,
    )


BUILTIN_VERTICALS: dict[str, VerticalConfig] = {
    "lodging": _builtin("lodging", ("check_in", "housekeeping", "ota_sync", "transfer"), ("room_availability",), "ROOM_NIGHT"),
    "agency": _builtin("agency", ("collection", "deadline", "fulfillment", "partial_confirmation", "quote", "supplier_confirmation"), (), "SUPPLIER_CONFIRMATION"),
    "transport": _builtin("transport", ("dispatch", "flight_change", "notification", "pickup", "supplier_confirmation"), (), "DEPARTURE_SEAT_OR_VEHICLE"),
    "experience": _builtin("experience", ("equipment", "meeting", "minimum_group", "reschedule", "session", "weather"), (), "TIMESLOT"),
    "ticket": _builtin("ticket", ("cancellation", "collection", "resend", "validity"), ("issuance", "redemption"), "TICKET_RESERVATION"),
}


_DESCRIPTION_CUES: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (("裝備", "器材", "equipment", "gear"), "equipment", "document", "商家說明提及裝備或器材"),
    (("教練", "講師", "導覽", "instructor", "guide"), "instructor", "document", "商家說明提及教練或講師"),
    (("證照", "執照", "資格", "certification", "license"), "certification", "document", "商家說明提及證照或資格"),
    (("過敏原", "過敏", "飲食禁忌", "allergen"), "allergens", "document", "商家說明提及過敏原或飲食禁忌"),
    (("包廂", "private room", "private_room"), "private_room", "document", "商家說明提及包廂規則"),
    (("場次", "預約時段", "session", "timeslot"), "session", "document", "商家說明提及場次安排"),
    (("押金", "保證金", "deposit"), "deposit", "document", "商家說明提及押金規則"),
    (("安全須知", "安全說明", "safety"), "safety_briefing", "document", "商家說明提及安全須知"),
    (("桌位", "候位", "table"), "table_availability", "live", "商家說明提及即時桌位可用性"),
    (("營業時間", "開放時間", "business hours", "hours"), "business_hours", "document", "商家說明提及營業時間"),
)


_CANONICAL_VERSION_RE = re.compile(r"^v[1-9]\d*$")

TRUSTED_SHARED_FIELDS: frozenset[str] = frozenset(
    COMMON_FIELDS
    | NEVER_DOCUMENT_FIELDS
    | TRANSACTION_FIELDS
    | {f for vc in BUILTIN_VERTICALS.values() for f in vc.clarification_fields}
    | {cue[1] for cue in _DESCRIPTION_CUES}
)


@dataclass(frozen=True)
class VerticalDraftResult:
    config: VerticalConfig
    merged_work: tuple[str, ...]
    merged_basis: tuple[FieldBasis, ...]
    covered_fields: tuple[str, ...]
    questions_to_ask: tuple[ClarificationPrompt, ...]


def _extract_description_items(description: str) -> list[dict[str, Any]]:
    if not description or not description.strip():
        return []
    lowered = description.lower()
    items = []
    for keywords, field, category, rationale in _DESCRIPTION_CUES:
        if any(kw in lowered for kw in keywords):
            items.append({
                "field": field,
                "category": category,
                "source_kind": BasisSourceKind.MERCHANT_DESCRIPTION.value,
                "evidence_ref": "merchant_description",
                "rationale": rationale,
            })
    return items


def _verify_registered_source_evidence(
    field: str,
    category: str,
    evidence_ref: str,
    sources: Sequence[Any],
    *,
    allow_document_for_live: bool = False,
) -> tuple[bool, str | None]:
    """核對已登記來源的引用、版本與欄位是否確實存在且可用。"""
    matched = [s for s in sources if f"source:{s.ref}@{s.version}" == evidence_ref]
    if not matched:
        return False, "找不到相符的已登記來源或版本"
    for source in matched:
        state_val = source.state.value if isinstance(source.state, Enum) else source.state
        if category == "document":
            if state_val in ("READ", "PARTIAL") and field in source.fields:
                return True, None
        elif category == "live":
            if field in source.operations or (
                allow_document_for_live and state_val in ("READ", "PARTIAL") and field in source.fields
            ):
                return True, None
    return False, "已登記來源不含此欄位或尚未成功讀取"


def _basis_identity(entry: FieldBasis) -> tuple[str, str, BasisSourceKind, str]:
    return (entry.field, entry.category, entry.source_kind, entry.evidence_ref)


def _extract_registered_source_cues(
    source: Any,
    *,
    include_non_read_operations: bool,
) -> tuple[tuple[str, str, str, str], ...]:
    state_val = source.state.value if isinstance(source.state, Enum) else source.state
    is_readable = state_val in ("READ", "PARTIAL")
    if not is_readable and not include_non_read_operations:
        return ()
    evidence_ref = f"source:{source.ref}@{source.version}"
    cues: list[tuple[str, str, str, str]] = []
    if is_readable:
        for raw_field in source.fields:
            if not isinstance(raw_field, str) or not raw_field.strip():
                continue
            field = raw_field.strip()
            if field == "*" or field in COMMON_FIELDS:
                continue
            cues.append((
                field,
                "document",
                evidence_ref,
                f"已登記來源 {source.ref}（{state_val}）包含此欄位",
            ))
    for raw_op in source.operations:
        if not isinstance(raw_op, str) or not raw_op.strip():
            continue
        op = raw_op.strip()
        if op == "*" or op in COMMON_FIELDS:
            continue
        cues.append((
            op,
            "live",
            evidence_ref,
            f"已登記來源 {source.ref} 宣告操作責任",
        ))
    return tuple(cues)


def _apply_description_or_drafter(
    *,
    vertical_key: str,
    description: str,
    applicable_sources: Sequence[Any],
    drafter: Callable[..., Mapping[str, Any]] | None,
    on_cue: Callable[[str, str, BasisSourceKind, str, str], None],
    on_conflict: Callable[[str, str, tuple[str, ...], str], None],
) -> str | None:
    """解析商家說明或呼叫注入之 drafter，套用完整防護欄後回傳建議容量模型。"""
    proposed_capacity: str | None = None
    if drafter is not None:
        output = drafter(vertical_key=vertical_key, description=description, sources=applicable_sources)
        if not isinstance(output, Mapping):
            raise ValueError("業態草案產生器必須回傳物件")
        forbidden_present = sorted(_FORBIDDEN_DRAFTER_KEYS & set(output.keys()))
        if forbidden_present:
            on_conflict(
                vertical_key,
                "FORBIDDEN_MODEL_FIELD",
                ("model_draft",),
                "模型草案不可包含授權、價格、名額或政策結論：" + ", ".join(forbidden_present),
            )
        raw_model = output.get("capacity_model")
        if raw_model is not None:
            if isinstance(raw_model, str) and raw_model in SUPPORTED_CAPACITY_MODELS:
                proposed_capacity = raw_model
            else:
                on_conflict(
                    vertical_key,
                    "UNSUPPORTED_CAPACITY_MODEL",
                    ("model_draft",),
                    f"模型建議的容量模型不在支援清單內：{raw_model!r}",
                )
        raw_items = output.get("items", ())
        if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
            raise ValueError("業態草案 items 必須為序列")
        for item in raw_items:
            if not isinstance(item, Mapping):
                raise ValueError("業態草案項目必須為物件")
            f = item.get("field")
            cat = item.get("category")
            ev = item.get("evidence_ref")
            rat = item.get("rationale")
            if not isinstance(f, str) or not f.strip():
                continue
            if not isinstance(ev, str) or not ev.strip() or not isinstance(rat, str) or not rat.strip():
                on_conflict(
                    f.strip(),
                    "MISSING_EVIDENCE",
                    ("model_draft",),
                    "模型草案項目缺少依據或理由，未自動採用",
                )
                continue
            raw_kind = item.get("source_kind", BasisSourceKind.MODEL_DRAFT.value)
            if raw_kind == BasisSourceKind.BUILTIN_CATALOG.value:
                on_conflict(
                    f.strip(),
                    "FORBIDDEN_MODEL_FIELD",
                    ("model_draft",),
                    "模型草案不可偽稱內建業態依據",
                )
                kind = BasisSourceKind.MODEL_DRAFT
            else:
                try:
                    kind = BasisSourceKind(raw_kind)
                except ValueError:
                    on_conflict(
                        f.strip(),
                        "INVALID_SOURCE_KIND",
                        ("model_draft",),
                        f"不合法的依據來源類型：{raw_kind!r}",
                    )
                    continue
            cat_str = str(cat) if cat is not None else ""
            if kind == BasisSourceKind.REGISTERED_SOURCE:
                if cat_str not in ("document", "live"):
                    on_conflict(
                        f.strip(),
                        "INVALID_CATEGORY",
                        (ev.strip(),),
                        f"不合法的分類：{cat_str}",
                    )
                    continue
                ok, err = _verify_registered_source_evidence(
                    f.strip(), cat_str, ev.strip(), applicable_sources
                )
                if not ok:
                    on_conflict(
                        f.strip(),
                        "UNVERIFIED_SOURCE_BASIS",
                        ("model_draft",),
                        f"模型草案宣稱已登記來源 {ev.strip()}，但{err}，未標記為已登記來源",
                    )
                    continue
            elif kind == BasisSourceKind.COMMON_DEFAULT:
                if f.strip() not in COMMON_FIELDS or ev.strip() != "common:v1":
                    on_conflict(
                        f.strip(),
                        "UNVERIFIED_SOURCE_BASIS",
                        ("model_draft",),
                        "模型草案不可對非共通項目偽稱共通依據",
                    )
                    continue
            elif kind == BasisSourceKind.MERCHANT_DESCRIPTION:
                if not description.strip():
                    on_conflict(
                        f.strip(),
                        "UNVERIFIED_SOURCE_BASIS",
                        ("model_draft",),
                        "模型草案宣稱商家說明依據，但未提供商家說明，未自動採用",
                    )
                    continue
            on_cue(f.strip(), cat_str, kind, ev.strip(), rat.strip())
        for raw_conflict in output.get("conflicts", ()):
            if not isinstance(raw_conflict, Mapping):
                continue
            cf = raw_conflict.get("field")
            cr = raw_conflict.get("reason")
            cd = raw_conflict.get("detail")
            cevs = raw_conflict.get("evidence_refs", ())
            if (
                all(isinstance(v, str) and v.strip() for v in (cf, cr, cd))
                and isinstance(cevs, Sequence)
                and not isinstance(cevs, (str, bytes))
                and cevs
                and all(isinstance(e, str) and e.strip() for e in cevs)
            ):
                on_conflict(cf.strip(), cr.strip(), tuple(e.strip() for e in cevs), cd.strip())
    else:
        for item in _extract_description_items(description):
            on_cue(
                item["field"],
                item["category"],
                BasisSourceKind(item["source_kind"]),
                item["evidence_ref"],
                item["rationale"],
            )
    return proposed_capacity


def _capacity_model_conflict_refs(
    retained_model: str,
    incoming_source: str,
    proposed_model: str,
) -> tuple[str, str]:
    """為容量模型衝突產生不受 existing 狀態影響、且能區分不同來源與衝突模型的穩定依據。"""
    return (f"capacity_model:{retained_model}", f"{incoming_source}:{proposed_model}")


def _merge_description_into_state(
    *,
    vertical_key: str,
    description: str,
    applicable_sources: Sequence[Any],
    drafter: Callable[..., Mapping[str, Any]] | None,
    doc_fields: set[str],
    live_fields: set[str],
    basis_list: list[FieldBasis],
    seen_basis: set[tuple[str, str, BasisSourceKind, str]],
    conflicts: list[DraftConflict],
    seen_conflicts: set[tuple[str, str, tuple[str, ...]]],
    capacity_model: str | None,
) -> tuple[bool, str | None]:
    """將非空商家說明或注入 drafter 併入既有 DRAFT 狀態，保守保留即時分類與既有容量模型。"""
    if not isinstance(description, str):
        raise ValueError("商家說明必須為文字")
    if not description.strip():
        return False, capacity_model

    changed = False

    def add_basis(entry: FieldBasis) -> None:
        nonlocal changed
        key = _basis_identity(entry)
        if key not in seen_basis:
            seen_basis.add(key)
            basis_list.append(entry)
            changed = True

    def add_conflict(field: str, reason: str, evidence_refs: tuple[str, ...], detail: str) -> None:
        nonlocal changed
        refs = tuple(sorted(set(evidence_refs)))
        key = (field, reason, refs)
        if key not in seen_conflicts:
            seen_conflicts.add(key)
            conflicts.append(DraftConflict(field, reason, refs, detail))
            changed = True

    def has_category_conflict(field: str, evidence_ref: str) -> bool:
        return any(
            c.field == field and c.reason == "CONFLICTING_CATEGORY" and evidence_ref in c.evidence_refs
            for c in conflicts
        )

    def on_cue(
        field: str,
        category: str,
        source_kind: BasisSourceKind,
        evidence_ref: str,
        rationale: str,
    ) -> None:
        nonlocal changed
        if not all(isinstance(v, str) and v.strip() for v in (field, category, evidence_ref, rationale)):
            return
        field = field.strip()
        if field == "*":
            return
        if category not in ("document", "live"):
            add_conflict(field, "INVALID_CATEGORY", (evidence_ref,), f"不合法的分類：{category}")
            return
        if category == "document" and field in NEVER_DOCUMENT_FIELDS:
            add_conflict(
                field,
                "LIVE_FIELD_CANNOT_BE_DOCUMENT",
                (evidence_ref,),
                "即時或交易欄位不可降級為文件回答，已保留為即時欄位",
            )
            category = "live"
        if field in COMMON_FIELDS:
            add_basis(FieldBasis(field, category, source_kind, evidence_ref, rationale))
            return
        if category == "document":
            if field in live_fields:
                if not has_category_conflict(field, evidence_ref):
                    ev_refs = tuple(sorted({evidence_ref, *(b.evidence_ref for b in basis_list if b.field == field)}))
                    add_conflict(
                        field,
                        "CONFLICTING_CATEGORY",
                        ev_refs,
                        "不同來源對欄位應由文件回答或即時查詢產生衝突，暫以即時欄位處理",
                    )
                add_basis(FieldBasis(field, "live", source_kind, evidence_ref, rationale))
                return
            if field not in doc_fields:
                doc_fields.add(field)
                changed = True
            add_basis(FieldBasis(field, "document", source_kind, evidence_ref, rationale))
        else:
            if field in doc_fields:
                doc_fields.discard(field)
                live_fields.add(field)
                if not has_category_conflict(field, evidence_ref):
                    ev_refs = tuple(sorted({evidence_ref, *(b.evidence_ref for b in basis_list if b.field == field)}))
                    add_conflict(
                        field,
                        "CONFLICTING_CATEGORY",
                        ev_refs,
                        "不同來源對欄位應由文件回答或即時查詢產生衝突，暫以即時欄位處理",
                    )
                changed = True
            elif field not in live_fields:
                live_fields.add(field)
                changed = True
            add_basis(FieldBasis(field, "live", source_kind, evidence_ref, rationale))

    proposed_capacity = _apply_description_or_drafter(
        vertical_key=vertical_key,
        description=description,
        applicable_sources=applicable_sources,
        drafter=drafter,
        on_cue=on_cue,
        on_conflict=add_conflict,
    )
    if proposed_capacity is not None:
        if capacity_model is None:
            capacity_model = proposed_capacity
            changed = True
        elif proposed_capacity != capacity_model:
            add_conflict(
                vertical_key,
                "CONFLICTING_CAPACITY_MODEL",
                _capacity_model_conflict_refs(capacity_model, "model_draft", proposed_capacity),
                f"模型草案容量模型（{proposed_capacity}）與既有設定（{capacity_model}）衝突，已保留既有容量模型",
            )
    return changed, capacity_model


def draft_vertical_config(
    *,
    scope: Scope,
    vertical_key: str,
    description: str = "",
    sources: Sequence[Any] = (),
    version: str = "v1",
    drafter: Callable[..., Mapping[str, Any]] | None = None,
    common_work: Sequence[str] = ("faq", "policy", "booking", "payment", "refund"),
) -> VerticalDraftResult:
    """依商家說明與已登記來源建立專屬業態設定草案，並只列出缺漏或衝突項。"""
    if not isinstance(scope, Scope):
        raise ValueError("商家範圍錯誤")
    _text(vertical_key, version)
    if vertical_key.strip() != vertical_key or vertical_key == "*":
        raise ValueError("業態名稱不合法")
    if vertical_key in BUILTIN_VERTICAL_NAMES:
        raise ValueError("內建業態名稱不可覆寫")
    if version.strip() != version:
        raise ValueError("業態版本不合法")
    if not isinstance(description, str):
        raise ValueError("商家說明必須為文字")
    common_tuple = tuple(common_work)
    _names(common_tuple)
    if not set(common_tuple) <= COMMON_FIELDS:
        raise ValueError("共通項目包含不合法欄位")

    for source in sources:
        if source.scope != scope:
            raise ValueError("來源不適用於目前商家")
    applicable_sources = tuple(
        s for s in sources if getattr(s, "vertical", None) in (None, vertical_key)
    )

    candidates: dict[str, set[str]] = {}
    field_basis: list[FieldBasis] = []
    conflicts: list[DraftConflict] = []
    conflict_seen: set[tuple[str, str, tuple[str, ...]]] = set()

    def add_conflict(field: str, reason: str, evidence_refs: tuple[str, ...], detail: str) -> None:
        key = (field, reason, tuple(sorted(set(evidence_refs))))
        if key not in conflict_seen:
            conflict_seen.add(key)
            conflicts.append(DraftConflict(field, reason, key[2], detail))

    def record_candidate(
        field: str,
        category: str,
        source_kind: BasisSourceKind,
        evidence_ref: str,
        rationale: str,
    ) -> None:
        if not all(isinstance(v, str) and v.strip() for v in (field, category, evidence_ref, rationale)):
            return
        field = field.strip()
        if field == "*":
            return
        if category not in ("document", "live"):
            add_conflict(field, "INVALID_CATEGORY", (evidence_ref,), f"不合法的分類：{category}")
            return
        if category == "document" and field in NEVER_DOCUMENT_FIELDS:
            add_conflict(
                field,
                "LIVE_FIELD_CANNOT_BE_DOCUMENT",
                (evidence_ref,),
                "即時或交易欄位不可降級為文件回答，已保留為即時欄位",
            )
            category = "live"
        if field not in COMMON_FIELDS:
            candidates.setdefault(field, set()).add(category)
        field_basis.append(FieldBasis(field, category, source_kind, evidence_ref, rationale))

    # 1. Registered sources (only READ / PARTIAL contribute known field cues; operations are always live).
    read_states = {"READ", "PARTIAL"}
    for source in applicable_sources:
        for field, category, evidence_ref, rationale in _extract_registered_source_cues(
            source, include_non_read_operations=True
        ):
            record_candidate(
                field,
                category,
                BasisSourceKind.REGISTERED_SOURCE,
                evidence_ref,
                rationale,
            )

    # 2. Drafter (fake/real model) or deterministic description cue extractor.
    proposed_capacity = _apply_description_or_drafter(
        vertical_key=vertical_key,
        description=description,
        applicable_sources=applicable_sources,
        drafter=drafter,
        on_cue=record_candidate,
        on_conflict=add_conflict,
    )

    # 3. Resolve category conflicts conservatively to live.
    doc_fields: list[str] = []
    live_fields: list[str] = []
    for field in sorted(candidates):
        cats = candidates[field]
        if "document" in cats and "live" in cats:
            ev_refs = tuple(sorted({b.evidence_ref for b in field_basis if b.field == field}))
            add_conflict(
                field,
                "CONFLICTING_CATEGORY",
                ev_refs,
                "不同來源對欄位應由文件回答或即時查詢產生衝突，暫以即時欄位處理",
            )
            live_fields.append(field)
        elif "live" in cats:
            live_fields.append(field)
        else:
            doc_fields.append(field)

    clar_fields = tuple(sorted(set(doc_fields) | set(live_fields)))
    # Ensure VerticalConfig basis invariants hold after conservative downgrade to live.
    live_set = set(live_fields)
    config_basis: list[FieldBasis] = []
    for b in field_basis:
        if b.field in clar_fields or b.field in COMMON_FIELDS:
            if b.field in live_set and b.category != "live":
                config_basis.append(replace(b, category="live"))
            else:
                config_basis.append(b)
    # Deduplicate while preserving order.
    dedup_basis: list[FieldBasis] = []
    seen_basis: set[tuple[str, str, BasisSourceKind, str]] = set()
    for b in config_basis:
        key = _basis_identity(b)
        if key not in seen_basis:
            seen_basis.add(key)
            dedup_basis.append(b)

    # 4. Merge with common work items and keep per-item basis on the config itself.
    merged_work = tuple(dict.fromkeys((*common_tuple, *clar_fields)))
    common_basis = [
        FieldBasis(
            field=f,
            category="live" if f in COMMON_LIVE_FIELDS else "document",
            source_kind=BasisSourceKind.COMMON_DEFAULT,
            evidence_ref="common:v1",
            rationale="平台共通導入項目",
        )
        for f in common_tuple
    ]
    merged_basis_list = list(dedup_basis)
    for cb in common_basis:
        key = _basis_identity(cb)
        if key not in seen_basis:
            seen_basis.add(key)
            merged_basis_list.append(cb)
    merged_basis = tuple(merged_basis_list)

    config = VerticalConfig(
        name=vertical_key,
        version=version,
        clarification_fields=clar_fields,
        document_fields=tuple(doc_fields),
        live_fields=tuple(live_fields),
        owner_scope=scope,
        status=VerticalStatus.DRAFT,
        capacity_model=proposed_capacity,
        basis=merged_basis,
        conflicts=tuple(conflicts),
        promotion_requires_review=True,
    )

    # 5. Compute covered vs missing/conflicting questions (ask ONLY missing or conflicting items).
    all_live = BUILTIN_LIVE_FIELDS | live_set
    readable_fields: set[str] = set()
    op_sources: dict[str, list[str]] = {}
    for source in applicable_sources:
        state_val = source.state.value if isinstance(source.state, Enum) else source.state
        if state_val in read_states:
            readable_fields.update(source.fields)
        for op in source.operations:
            op_sources.setdefault(op, []).append(source.ref)

    conflicts_by_field: dict[str, list[DraftConflict]] = {}
    for c in config.conflicts:
        conflicts_by_field.setdefault(c.field, []).append(c)

    covered: list[str] = []
    prompts: list[ClarificationPrompt] = []
    asked_conflict_fields: set[str] = set()
    for field in merged_work:
        field_conflicts = conflicts_by_field.get(field, [])
        if field_conflicts:
            asked_conflict_fields.add(field)
            ev_refs = tuple(sorted({ref for c in field_conflicts for ref in c.evidence_refs}))
            prompts.append(ClarificationPrompt(
                field=field,
                reason="CONFLICT",
                evidence_refs=ev_refs,
                detail="；".join(c.detail for c in field_conflicts),
            ))
            continue
        if field in all_live or field in op_sources:
            refs = op_sources.get(field, [])
            if len(refs) == 1:
                covered.append(field)
            elif len(refs) > 1:
                prompts.append(ClarificationPrompt(
                    field=field,
                    reason="CONFLICT",
                    evidence_refs=tuple(sorted(refs)),
                    detail="多個已登記來源同時宣告此操作責任，請指定唯一來源",
                ))
            else:
                prompts.append(ClarificationPrompt(
                    field=field,
                    reason="MISSING_LIVE_SOURCE",
                    evidence_refs=(),
                    detail="尚未登記可負責此即時／交易項目的來源",
                ))
        elif field in readable_fields:
            covered.append(field)
        else:
            prompts.append(ClarificationPrompt(
                field=field,
                reason="MISSING",
                evidence_refs=(),
                detail="尚未從已登記來源或商家說明取得此項目",
            ))

    for field in sorted(conflicts_by_field):
        if field in asked_conflict_fields:
            continue
        field_conflicts = conflicts_by_field[field]
        ev_refs = tuple(sorted({ref for c in field_conflicts for ref in c.evidence_refs}))
        prompts.append(ClarificationPrompt(
            field=field,
            reason="CONFLICT",
            evidence_refs=ev_refs,
            detail="；".join(c.detail for c in field_conflicts),
        ))

    return VerticalDraftResult(
        config=config,
        merged_work=merged_work,
        merged_basis=merged_basis,
        covered_fields=tuple(covered),
        questions_to_ask=tuple(prompts),
    )


def _merge_registered_sources_into_state(
    applicable_sources: Sequence[Any],
    *,
    doc_fields: set[str],
    live_fields: set[str],
    basis_list: list[FieldBasis],
    seen_basis: set[tuple[str, str, BasisSourceKind, str]],
    conflicts: list[DraftConflict],
    seen_conflicts: set[tuple[str, str, tuple[str, ...]]],
    include_non_read_operations: bool = False,
) -> bool:
    """將適用已登記來源的欄位、操作責任、即時限制與衝突併入草案狀態。"""
    changed = False

    def add_basis(entry: FieldBasis) -> None:
        nonlocal changed
        key = _basis_identity(entry)
        if key not in seen_basis:
            seen_basis.add(key)
            basis_list.append(entry)
            changed = True

    def add_conflict(field: str, reason: str, evidence_refs: tuple[str, ...], detail: str) -> None:
        nonlocal changed
        refs = tuple(sorted(set(evidence_refs)))
        key = (field, reason, refs)
        if key not in seen_conflicts:
            seen_conflicts.add(key)
            conflicts.append(DraftConflict(field, reason, refs, detail))
            changed = True

    def has_category_conflict(field: str, evidence_ref: str) -> bool:
        return any(
            c.field == field and c.reason == "CONFLICTING_CATEGORY" and evidence_ref in c.evidence_refs
            for c in conflicts
        )

    for source in applicable_sources:
        for field, raw_category, evidence_ref, rationale in _extract_registered_source_cues(
            source, include_non_read_operations=include_non_read_operations
        ):
            if raw_category == "document":
                if field in NEVER_DOCUMENT_FIELDS:
                    add_conflict(
                        field,
                        "LIVE_FIELD_CANNOT_BE_DOCUMENT",
                        (evidence_ref,),
                        "即時或交易欄位不可降級為文件回答，已保留為即時欄位",
                    )
                    if field not in live_fields:
                        doc_fields.discard(field)
                        live_fields.add(field)
                        changed = True
                    add_basis(FieldBasis(
                        field=field,
                        category="live",
                        source_kind=BasisSourceKind.REGISTERED_SOURCE,
                        evidence_ref=evidence_ref,
                        rationale=rationale,
                    ))
                    continue
                if field in live_fields:
                    if not has_category_conflict(field, evidence_ref):
                        add_conflict(
                            field,
                            "CONFLICTING_CATEGORY",
                            tuple(sorted({evidence_ref, *(b.evidence_ref for b in basis_list if b.field == field)})),
                            "不同來源對欄位應由文件回答或即時查詢產生衝突，暫以即時欄位處理",
                        )
                    add_basis(FieldBasis(
                        field=field,
                        category="live",
                        source_kind=BasisSourceKind.REGISTERED_SOURCE,
                        evidence_ref=evidence_ref,
                        rationale=rationale,
                    ))
                    continue
                if field not in doc_fields:
                    doc_fields.add(field)
                    changed = True
                add_basis(FieldBasis(
                    field=field,
                    category="document",
                    source_kind=BasisSourceKind.REGISTERED_SOURCE,
                    evidence_ref=evidence_ref,
                    rationale=rationale,
                ))
            else:
                if field in doc_fields:
                    doc_fields.discard(field)
                    live_fields.add(field)
                    if not has_category_conflict(field, evidence_ref):
                        add_conflict(
                            field,
                            "CONFLICTING_CATEGORY",
                            tuple(sorted({evidence_ref, *(b.evidence_ref for b in basis_list if b.field == field)})),
                            "不同來源對欄位應由文件回答或即時查詢產生衝突，暫以即時欄位處理",
                        )
                    changed = True
                elif field not in live_fields:
                    live_fields.add(field)
                    changed = True
                add_basis(FieldBasis(
                    field=field,
                    category="live",
                    source_kind=BasisSourceKind.REGISTERED_SOURCE,
                    evidence_ref=evidence_ref,
                    rationale=rationale,
                ))
    return changed


def normalize_supplied_vertical_draft(
    config: VerticalConfig,
    *,
    scope: Scope,
    server_version: str,
    sources: Sequence[Any] = (),
    common_work: Sequence[str] = ("faq", "policy", "booking", "payment", "refund"),
    existing: VerticalConfig | None = None,
    description: str = "",
    drafter: Callable[..., Mapping[str, Any]] | None = None,
) -> VerticalConfig:
    """驗證外部送入的自訂業態草案，保留既有權威草案與未決衝突並合併適用已登記來源與本次商家說明。"""
    if not isinstance(scope, Scope):
        raise ValueError("商家範圍錯誤")
    if not isinstance(config, VerticalConfig):
        raise ValueError("需要業態設定物件")
    if not isinstance(description, str):
        raise ValueError("商家說明必須為文字")
    if config.is_builtin or config.owner_scope != scope:
        raise PermissionError("業態設定歸屬不符")
    if config.status != VerticalStatus.DRAFT:
        raise ValueError("不可由外部直接建立已確認的業態設定，請先建立草案再執行 CONFIRM_VERTICAL")
    if existing is not None:
        if not isinstance(existing, VerticalConfig) or existing.is_builtin or existing.owner_scope != scope or existing.name != config.name:
            raise PermissionError("業態設定歸屬不符")
        if existing.status != VerticalStatus.DRAFT:
            raise ValueError("業態設定已確認，須從權威紀錄取回")
    _text(server_version)
    if server_version.strip() != server_version:
        raise ValueError("業態版本不合法")
    common_tuple = tuple(common_work)
    _names(common_tuple)
    if not set(common_tuple) <= COMMON_FIELDS:
        raise ValueError("共通項目包含不合法欄位")
    for source in sources:
        if source.scope != scope:
            raise ValueError("來源不適用於目前商家")
    applicable_sources = tuple(
        s for s in sources if getattr(s, "vertical", None) in (None, config.name)
    )

    conflicts: list[DraftConflict] = list(existing.conflicts) if existing is not None else []
    seen_conflicts = {(c.field, c.reason, c.evidence_refs) for c in conflicts}

    def add_conflict(field: str, reason: str, evidence_refs: tuple[str, ...], detail: str) -> None:
        refs = tuple(sorted(set(evidence_refs)))
        key = (field, reason, refs)
        if key not in seen_conflicts:
            seen_conflicts.add(key)
            conflicts.append(DraftConflict(field, reason, refs, detail))

    for c in config.conflicts:
        add_conflict(c.field, c.reason, c.evidence_refs, c.detail)

    existing_registered_basis_keys = (
        {_basis_identity(b) for b in existing.basis if b.source_kind == BasisSourceKind.REGISTERED_SOURCE}
        if existing is not None
        else set()
    )

    kept_basis: list[FieldBasis] = []
    seen_supplied_basis: set[tuple[str, str, BasisSourceKind, str]] = set()
    for entry in config.basis:
        if entry.source_kind == BasisSourceKind.BUILTIN_CATALOG:
            add_conflict(
                entry.field,
                "FORBIDDEN_MODEL_FIELD",
                ("supplied_draft",),
                "外部草案不可偽稱內建業態依據",
            )
            continue
        if entry.source_kind == BasisSourceKind.REGISTERED_SOURCE:
            ok, err = _verify_registered_source_evidence(
                entry.field,
                entry.category,
                entry.evidence_ref,
                applicable_sources,
                allow_document_for_live=(entry.category == "live"),
            )
            if not ok and _basis_identity(entry) not in existing_registered_basis_keys:
                add_conflict(
                    entry.field,
                    "UNVERIFIED_SOURCE_BASIS",
                    ("supplied_draft",),
                    f"外部草案宣稱已登記來源 {entry.evidence_ref}，但{err}，未標記為已登記來源",
                )
                continue
        elif entry.source_kind == BasisSourceKind.COMMON_DEFAULT:
            if entry.field not in COMMON_FIELDS or entry.evidence_ref != "common:v1":
                add_conflict(
                    entry.field,
                    "UNVERIFIED_SOURCE_BASIS",
                    ("supplied_draft",),
                    "外部草案不可對非共通項目偽稱共通依據",
                )
                continue
        key = _basis_identity(entry)
        if key not in seen_supplied_basis:
            seen_supplied_basis.add(key)
            kept_basis.append(entry)

    supplied_docs = tuple(
        f for f in config.document_fields
        if any(b.field == f and b.category == "document" for b in kept_basis)
    )
    supplied_live = tuple(
        f for f in config.live_fields
        if any(b.field == f and b.category == "live" for b in kept_basis)
    )
    allowed_supplied_fields = set(supplied_docs) | set(supplied_live) | COMMON_FIELDS
    supplied_kept_basis = [b for b in kept_basis if b.field in allowed_supplied_fields]

    doc_fields = set(existing.document_fields) if existing is not None else set()
    live_fields = set(existing.live_fields) if existing is not None else set()
    basis_list: list[FieldBasis] = list(existing.basis) if existing is not None else []
    seen_basis: set[tuple[str, str, BasisSourceKind, str]] = {_basis_identity(b) for b in basis_list}

    if existing is None:
        merged_capacity_model = config.capacity_model
    elif config.capacity_model is None:
        merged_capacity_model = existing.capacity_model
    elif existing.capacity_model is None:
        merged_capacity_model = config.capacity_model
    elif config.capacity_model == existing.capacity_model:
        merged_capacity_model = existing.capacity_model
    else:
        merged_capacity_model = existing.capacity_model
        add_conflict(
            config.name,
            "CONFLICTING_CAPACITY_MODEL",
            _capacity_model_conflict_refs(existing.capacity_model, "supplied_draft", config.capacity_model),
            f"外部業態草案容量模型（{config.capacity_model}）與既有權威草案（{existing.capacity_model}）衝突，已保留既有容量模型",
        )

    def _category_conflict_covered(field: str, supplied_refs: set[str]) -> bool:
        existing_cat_conflicts = [c for c in conflicts if c.field == field and c.reason == "CONFLICTING_CATEGORY"]
        if not existing_cat_conflicts:
            return False
        if not supplied_refs:
            return True
        covered_refs = {r for c in existing_cat_conflicts for r in c.evidence_refs}
        return supplied_refs <= covered_refs

    for f in sorted(supplied_docs):
        if f in live_fields:
            supplied_refs = {b.evidence_ref for b in supplied_kept_basis if b.field == f}
            if not _category_conflict_covered(f, supplied_refs):
                ev_refs = tuple(sorted({b.evidence_ref for b in basis_list if b.field == f} | supplied_refs)) or ("supplied_draft",)
                add_conflict(
                    f,
                    "CONFLICTING_CATEGORY",
                    ev_refs,
                    "外部業態草案與既有權威草案對欄位分類產生衝突，暫以即時欄位處理",
                )
        else:
            doc_fields.add(f)

    for f in sorted(supplied_live):
        if f in doc_fields:
            doc_fields.discard(f)
            live_fields.add(f)
            supplied_refs = {b.evidence_ref for b in supplied_kept_basis if b.field == f}
            if not _category_conflict_covered(f, supplied_refs):
                ev_refs = tuple(sorted({b.evidence_ref for b in basis_list if b.field == f} | supplied_refs)) or ("supplied_draft",)
                add_conflict(
                    f,
                    "CONFLICTING_CATEGORY",
                    ev_refs,
                    "外部業態草案與既有權威草案對欄位分類產生衝突，暫以即時欄位處理",
                )
        else:
            live_fields.add(f)

    for b in supplied_kept_basis:
        entry = replace(b, category="live") if b.field in live_fields and b.category != "live" else b
        key = _basis_identity(entry)
        if key not in seen_basis:
            seen_basis.add(key)
            basis_list.append(entry)

    _merge_registered_sources_into_state(
        applicable_sources,
        doc_fields=doc_fields,
        live_fields=live_fields,
        basis_list=basis_list,
        seen_basis=seen_basis,
        conflicts=conflicts,
        seen_conflicts=seen_conflicts,
        include_non_read_operations=False,
    )

    _, merged_capacity_model = _merge_description_into_state(
        vertical_key=config.name,
        description=description,
        applicable_sources=applicable_sources,
        drafter=drafter,
        doc_fields=doc_fields,
        live_fields=live_fields,
        basis_list=basis_list,
        seen_basis=seen_basis,
        conflicts=conflicts,
        seen_conflicts=seen_conflicts,
        capacity_model=merged_capacity_model,
    )

    allowed_basis_fields = doc_fields | live_fields | COMMON_FIELDS
    final_basis: list[FieldBasis] = []
    seen_final: set[tuple[str, str, BasisSourceKind, str]] = set()
    for b in basis_list:
        if b.field not in allowed_basis_fields:
            continue
        entry = replace(b, category="live") if b.field in live_fields and b.category != "live" else b
        key = _basis_identity(entry)
        if key not in seen_final:
            seen_final.add(key)
            final_basis.append(entry)
    for field in common_tuple:
        cb = FieldBasis(
            field=field,
            category="live" if field in COMMON_LIVE_FIELDS else "document",
            source_kind=BasisSourceKind.COMMON_DEFAULT,
            evidence_ref="common:v1",
            rationale="平台共通導入項目",
        )
        key = _basis_identity(cb)
        if key not in seen_final:
            seen_final.add(key)
            final_basis.append(cb)

    sorted_docs = tuple(sorted(doc_fields))
    sorted_live = tuple(sorted(live_fields))
    sorted_clar = tuple(sorted(doc_fields | live_fields))
    final_basis_tuple = tuple(final_basis)
    final_conflicts_tuple = tuple(conflicts)

    if existing is not None and (
        sorted_clar,
        sorted_docs,
        sorted_live,
        merged_capacity_model,
        final_basis_tuple,
        final_conflicts_tuple,
    ) == (
        existing.clarification_fields,
        existing.document_fields,
        existing.live_fields,
        existing.capacity_model,
        existing.basis,
        existing.conflicts,
    ):
        return existing

    return VerticalConfig(
        name=config.name,
        version=server_version,
        clarification_fields=sorted_clar,
        document_fields=sorted_docs,
        live_fields=sorted_live,
        owner_scope=scope,
        status=VerticalStatus.DRAFT,
        capacity_model=merged_capacity_model,
        basis=final_basis_tuple,
        conflicts=final_conflicts_tuple,
        promotion_requires_review=True,
    )


def incorporate_sources_into_draft(
    config: VerticalConfig,
    sources: Sequence[Any],
    *,
    new_version: str,
    description: str = "",
    drafter: Callable[..., Mapping[str, Any]] | None = None,
) -> VerticalConfig | None:
    """將已登記來源與本次商家說明併入尚未確認的自訂業態草案；無實質變更時回傳 None。"""
    if not isinstance(config, VerticalConfig):
        raise ValueError("需要業態設定物件")
    if not isinstance(description, str):
        raise ValueError("商家說明必須為文字")
    if config.status != VerticalStatus.DRAFT:
        return None
    applicable: list[Any] = []
    for source in sources:
        if source.scope != config.owner_scope:
            raise ValueError("來源不適用於目前商家")
        source_vertical = getattr(source, "vertical", None)
        if source_vertical is not None and source_vertical != config.name:
            continue
        applicable.append(source)
    if not applicable and not description.strip():
        return None
    _text(new_version)
    if new_version.strip() != new_version:
        raise ValueError("業態版本不合法")

    doc_fields = set(config.document_fields)
    live_fields = set(config.live_fields)
    basis_list = list(config.basis)
    seen_basis = {_basis_identity(b) for b in basis_list}
    conflicts = list(config.conflicts)
    seen_conflicts = {(c.field, c.reason, c.evidence_refs) for c in conflicts}

    changed = _merge_registered_sources_into_state(
        applicable,
        doc_fields=doc_fields,
        live_fields=live_fields,
        basis_list=basis_list,
        seen_basis=seen_basis,
        conflicts=conflicts,
        seen_conflicts=seen_conflicts,
        include_non_read_operations=False,
    )
    desc_changed, merged_capacity_model = _merge_description_into_state(
        vertical_key=config.name,
        description=description,
        applicable_sources=applicable,
        drafter=drafter,
        doc_fields=doc_fields,
        live_fields=live_fields,
        basis_list=basis_list,
        seen_basis=seen_basis,
        conflicts=conflicts,
        seen_conflicts=seen_conflicts,
        capacity_model=config.capacity_model,
    )
    changed = changed or desc_changed

    if not changed:
        return None
    if new_version == config.version:
        raise ValueError("更新草案後必須建立新版本")

    normalized_basis: list[FieldBasis] = []
    seen_norm: set[tuple[str, str, BasisSourceKind, str]] = set()
    for b in basis_list:
        entry = replace(b, category="live") if b.field in live_fields and b.category != "live" else b
        key = _basis_identity(entry)
        if key not in seen_norm:
            seen_norm.add(key)
            normalized_basis.append(entry)

    sorted_docs = tuple(sorted(doc_fields))
    sorted_live = tuple(sorted(live_fields))
    return VerticalConfig(
        name=config.name,
        version=new_version,
        clarification_fields=tuple(sorted(doc_fields | live_fields)),
        document_fields=sorted_docs,
        live_fields=sorted_live,
        owner_scope=config.owner_scope,
        status=VerticalStatus.DRAFT,
        capacity_model=merged_capacity_model,
        basis=tuple(normalized_basis),
        conflicts=tuple(conflicts),
        promotion_requires_review=True,
    )


def incorporate_source_into_draft(
    config: VerticalConfig,
    source: Any,
    *,
    new_version: str,
) -> VerticalConfig | None:
    """將後補的已登記來源併入尚未確認的自訂業態草案；無實質變更時回傳 None。"""
    return incorporate_sources_into_draft(config, (source,), new_version=new_version)


def build_platform_promotion_proposal(config: VerticalConfig) -> dict[str, Any]:
    """產生去識別化的平台共用設定審查提案，僅保留可信共用詞彙或匿名代號。"""
    if not isinstance(config, VerticalConfig):
        raise ValueError("需要業態設定物件")
    if config.is_builtin:
        raise ValueError("內建業態已屬於全平台共用設定")

    redacted_attributes = ["vertical_key"]
    if _CANONICAL_VERSION_RE.fullmatch(config.version):
        source_version = config.version
    else:
        source_version = "REDACTED_VERSION"
        redacted_attributes.append("source_version")

    field_map: dict[str, str] = {}
    doc_idx = 0
    for field in sorted(config.document_fields):
        if field in TRUSTED_SHARED_FIELDS:
            field_map[field] = field
        else:
            doc_idx += 1
            field_map[field] = f"custom_document_field_{doc_idx}"
    live_idx = 0
    for field in sorted(config.live_fields):
        if field in TRUSTED_SHARED_FIELDS:
            field_map[field] = field
        else:
            live_idx += 1
            field_map[field] = f"custom_live_field_{live_idx}"
    if doc_idx or live_idx:
        redacted_attributes.append("custom_fields")

    sanitized_docs = sorted(field_map[f] for f in config.document_fields)
    sanitized_live = sorted(field_map[f] for f in config.live_fields)
    sanitized_clar = sorted(set(sanitized_docs) | set(sanitized_live))
    summary: list[dict[str, Any]] = []
    for field in sorted(config.clarification_fields):
        matching = [b for b in config.basis if b.field == field]
        summary.append({
            "field": field_map[field],
            "category": "live" if field in config.live_fields else "document",
            "source_kinds": sorted({b.source_kind.value for b in matching}),
        })
    return {
        "vertical_key": "REDACTED_CUSTOM_VERTICAL",
        "source_version": source_version,
        "clarification_fields": sanitized_clar,
        "document_fields": sanitized_docs,
        "live_fields": sanitized_live,
        "capacity_model": config.capacity_model,
        "basis_summary": summary,
        "redacted_attributes": redacted_attributes,
        "requires_platform_review": True,
        "platform_approved": False,
        "sanitized": True,
    }
