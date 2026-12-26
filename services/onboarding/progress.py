"""FV1-ONBOARD 的導入游標與快照。由服務端提供已核對的商家及適用範圍。

每份快照對應一個適用範圍（渠道、方案、期間等的引用）。只記錄來源責任與
已理解的欄位，不保存憑證。正式執行仍須重新取得能力、政策及同意。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Sequence

from connectors.types import (
    AuthorizationState, CapabilityDescriptor, MerchantConsentState,
    OperationalAvailability, SupportLevel,
)
from .verticals import (
    BUILTIN_LIVE_FIELDS,
    BUILTIN_VERTICALS,
    COMMON_FIELDS,
    DraftConflict,
    Scope,
    VerticalConfig,
    _names,
    _text,
)


class Milestone(str, Enum):
    SCOPE = "SCOPE"
    SOURCES = "SOURCES"
    DIFFERENCES = "DIFFERENCES"
    POLICY = "POLICY"
    REHEARSAL = "REHEARSAL"


class ReadState(str, Enum):
    READING = "READING"
    READ = "READ"
    READ_FAILED = "READ_FAILED"
    PARTIAL = "PARTIAL"
    MISSING_AUTHORIZATION = "MISSING_AUTHORIZATION"


@dataclass(frozen=True)
class CapabilityObservation:
    """來自連接器的當時觀察，僅供說明缺件，不可當作啟用依據。"""
    capability_key: str
    support: SupportLevel
    authorization_state: AuthorizationState
    merchant_consent: MerchantConsentState
    operational_availability: OperationalAvailability

    @classmethod
    def observe(cls, descriptor: CapabilityDescriptor) -> CapabilityObservation:
        return cls(descriptor.capability_key, descriptor.support, descriptor.authorization_state,
                   descriptor.merchant_consent, descriptor.operational_availability)

    def __post_init__(self):
        _text(self.capability_key)
        for name, kind in (("support", SupportLevel), ("authorization_state", AuthorizationState),
                           ("merchant_consent", MerchantConsentState),
                           ("operational_availability", OperationalAvailability)):
            object.__setattr__(self, name, kind(getattr(self, name)))

    @property
    def gaps(self) -> tuple[str, ...]:
        reasons = []
        if self.support != SupportLevel.SUPPORTED:
            reasons.append(self.support.value)
        if self.authorization_state != AuthorizationState.ACTIVE:
            reasons.append("AUTHORIZATION_" + self.authorization_state.value)
        if self.merchant_consent != MerchantConsentState.GRANTED:
            reasons.append("CONSENT_" + self.merchant_consent.value)
        if self.operational_availability != OperationalAvailability.AVAILABLE:
            reasons.append(self.operational_availability.value)
        return tuple(reasons)


@dataclass(frozen=True)
class Source:
    scope: Scope
    ref: str
    version: str
    observed_at: str
    applies_to: str
    state: ReadState
    fields: tuple[str, ...] = ()  # 已理解的一般資訊，部分讀取時只列成功部分
    operations: tuple[str, ...] = ()  # 由來源責任契約提供，不能從文件內容推論
    capability: CapabilityObservation | None = None
    reason: str | None = None
    vertical: str | None = None

    def __post_init__(self):
        _text(self.ref, self.version, self.observed_at, self.applies_to)
        if datetime.fromisoformat(self.observed_at).tzinfo is None:
            raise ValueError("來源時間須含時區")
        if not isinstance(self.scope, Scope) or not isinstance(self.state, ReadState):
            raise ValueError("來源範圍或讀取狀態錯誤")
        _names(self.fields)
        _names(self.operations)
        if self.reason is not None:
            _text(self.reason)
        if self.vertical is not None:
            _text(self.vertical)
            if self.vertical.strip() != self.vertical or self.vertical == "*":
                raise ValueError("來源業態名稱不合法")
        if self.capability is not None and not isinstance(self.capability, CapabilityObservation):
            raise ValueError("能力觀察格式錯誤")

    @property
    def gaps(self) -> tuple[str, ...]:
        read = () if self.state == ReadState.READ else (self.state.value,)
        if self.capability:
            return read + self.capability.gaps
        return read + (("UNVERIFIED",) if self.operations else ())


_QUESTIONS = {name: set(cfg.clarification_fields) for name, cfg in BUILTIN_VERTICALS.items()}
_COMMON = set(COMMON_FIELDS)
_LIVE = set(BUILTIN_LIVE_FIELDS)


@dataclass(frozen=True)
class Progress:
    scope: Scope
    services: tuple[str, ...]
    work: tuple[str, ...]  # 只列本次工作需要釐清的項目
    applies_to: str
    milestone: Milestone = Milestone.SCOPE
    sources: tuple[Source, ...] = ()
    confirmations: tuple[tuple[str, str], ...] = ()
    selections: tuple[tuple[str, str], ...] = ()
    rehearsals: tuple[str, ...] = ()
    vertical_configs: tuple[VerticalConfig, ...] = ()

    def __post_init__(self):
        if not isinstance(self.scope, Scope) or not isinstance(self.milestone, Milestone):
            raise ValueError("商家或里程碑錯誤")
        _text(self.applies_to)
        _names(self.services)
        _names(self.work)
        # 演練以修訂序號區分，補齊缺口後可重跑同一份輸入。
        if not isinstance(self.rehearsals, tuple):
            raise ValueError("演練紀錄格式錯誤")
        _text(*self.rehearsals)
        if not isinstance(self.vertical_configs, tuple) or not all(
            isinstance(vc, VerticalConfig) for vc in self.vertical_configs
        ):
            raise ValueError("業態設定格式錯誤")
        custom_map: dict[str, VerticalConfig] = {}
        for vc in self.vertical_configs:
            if vc.is_builtin:
                raise ValueError("不可在自訂業態清單中放入內建業態")
            if vc.name in custom_map:
                raise ValueError("重複的業態設定")
            if vc.owner_scope != self.scope:
                raise ValueError("業態設定不適用於目前商家")
            if vc.name not in self.services:
                raise ValueError("業態設定未包含於服務範圍")
            custom_map[vc.name] = vc
        resolved = []
        for service_name in self.services:
            if service_name in BUILTIN_VERTICALS:
                resolved.append(BUILTIN_VERTICALS[service_name])
            elif service_name in custom_map:
                resolved.append(custom_map[service_name])
            else:
                raise ValueError("服務範圍錯誤")
        allowed = _COMMON.union(*(v.clarification_fields for v in resolved))
        if not self.work or not set(self.work) <= allowed:
            raise ValueError("工作不適用於目前服務")
        if not isinstance(self.sources, tuple) or not all(isinstance(s, Source) for s in self.sources):
            raise ValueError("來源序列格式錯誤")
        if self.rehearsals and self.milestone != Milestone.REHEARSAL:
            raise ValueError("演練紀錄與里程碑不符")
        for s in self.sources:
            if s.scope != self.scope or s.applies_to != self.applies_to:
                raise ValueError("來源不適用於目前商家或工作範圍")
            if s.vertical is not None and s.vertical not in self.services:
                raise ValueError("來源業態不適用於目前服務")
        _names(tuple(s.ref for s in self.sources))
        for pairs in (self.confirmations, self.selections):
            if not isinstance(pairs, tuple) or any(not isinstance(pair, tuple) for pair in pairs):
                raise ValueError("確認紀錄格式錯誤")
            _names(tuple(k for k, v in pairs))
            for k, v in pairs:
                _text(k, v)
        for key, ref in self.selections:
            if key not in self.work or ref not in self._candidates(key):
                raise ValueError("指定的操作來源不適用")
        live = self.live_fields
        for key, _ in self.confirmations:
            if key not in (*self.work, "policy") or key in live:
                raise ValueError("此項目不能以一般回答確認")

    @property
    def custom_live_fields(self) -> frozenset[str]:
        return frozenset().union(*(vc.live_fields for vc in self.vertical_configs)) if self.vertical_configs else frozenset()

    @property
    def live_fields(self) -> frozenset[str]:
        return BUILTIN_LIVE_FIELDS | self.custom_live_fields

    @property
    def draft_conflicts(self) -> dict[str, tuple[DraftConflict, ...]]:
        grouped: dict[str, list[DraftConflict]] = {}
        for vc in self.vertical_configs:
            for conflict in vc.conflicts:
                grouped.setdefault(conflict.field, []).append(conflict)
        return {k: tuple(v) for k, v in grouped.items()}

    def update_vertical(self, config: VerticalConfig, *, add_work: Sequence[str] = ()) -> Progress:
        if not isinstance(config, VerticalConfig) or config.is_builtin:
            raise ValueError("需要有效的自訂業態設定")
        if config.owner_scope != self.scope or config.name not in self.services:
            raise ValueError("業態設定不適用於目前商家或服務範圍")
        updated = tuple(config if vc.name == config.name else vc for vc in self.vertical_configs)
        if all(vc.name != config.name for vc in updated):
            updated = (*updated, config)
        new_work = tuple(dict.fromkeys((*self.work, *add_work))) if add_work else self.work
        return replace(self, vertical_configs=updated, work=new_work)

    def advance(self) -> Progress:
        """移動導入畫面，允許略過缺項；不代表授權或正式完成。"""
        stages = list(Milestone)
        if self.milestone == stages[-1]:
            raise ValueError("正式啟用由外部服務另行處理")
        return replace(self, milestone=stages[stages.index(self.milestone) + 1])

    def confirm(self, key: str, answer_ref: str) -> Progress:
        answers = dict(self.confirmations)
        answers[key] = answer_ref
        return replace(self, confirmations=tuple(answers.items()))

    def rehearse(self, scenario_ref: str) -> Progress:
        if self.milestone != Milestone.REHEARSAL:
            raise ValueError("尚未進入演練")
        return replace(self, rehearsals=(*self.rehearsals, scenario_ref))

    def add_source(self, source: Source) -> Progress:
        """同一引用重讀時替換觀察，只有責任來源集合改變才重問該欄位。"""
        sources = {s.ref: s for s in self.sources}
        old = sources.get(source.ref)
        if old == source:
            return self
        if old and datetime.fromisoformat(source.observed_at) < datetime.fromisoformat(old.observed_at):
            raise ValueError("不可用過期觀察覆寫來源")
        affected = set(source.operations)
        if old:
            affected.symmetric_difference_update(old.operations)
        sources[source.ref] = source
        return replace(self, sources=tuple(sources.values()),
                       selections=tuple(pair for pair in self.selections if pair[0] not in affected))

    def _candidates(self, key: str) -> tuple[str, ...]:
        return tuple(s.ref for s in self.sources if key in s.operations)

    def select_source(self, key: str, ref: str) -> Progress:
        return replace(self, selections=tuple({**dict(self.selections), key: ref}.items()))

    def operation_source(self, key: str) -> str | None:
        """僅回傳責任來源引用。離線或未授權不構成改選另一來源的理由。"""
        if key not in self.work:
            return None
        refs = self._candidates(key)
        return refs[0] if len(refs) == 1 else dict(self.selections).get(key)

    @property
    def conflicts(self) -> dict[str, tuple[str, ...]]:
        return {k: refs for k in self.work if len(refs := self._candidates(k)) > 1
                and k not in dict(self.selections)}

    @property
    def gaps(self) -> dict[str, tuple[str, ...]]:
        return {s.ref: s.gaps for s in self.sources if s.gaps}

    def uncovered_document_verticals(
        self,
        field: str,
        *,
        non_setting_fields: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]:
        """依適用業態判定文件／設定欄位尚未被來源涵蓋的業態。"""
        if field in dict(self.confirmations):
            return ()
        config_by_name = {
            svc: BUILTIN_VERTICALS[svc] for svc in self.services if svc in BUILTIN_VERTICALS
        }
        for vc in self.vertical_configs:
            config_by_name[vc.name] = vc
        if field in COMMON_FIELDS:
            targets = self.services
        else:
            matched = tuple(
                svc for svc in self.services
                if svc in config_by_name and field in config_by_name[svc].clarification_fields
            )
            targets = matched if matched else self.services
        if field in non_setting_fields:
            return targets
        covered: set[str] = set()
        for s in self.sources:
            if s.state not in (ReadState.READ, ReadState.PARTIAL) or field not in s.fields:
                continue
            if s.vertical is None:
                covered.update(targets)
            elif s.vertical in targets:
                covered.add(s.vertical)
        return tuple(svc for svc in targets if svc not in covered)

    @property
    def pending(self) -> tuple[str, ...]:
        live = self.live_fields
        draft_conflicts = self.draft_conflicts
        missing = []
        for key in self.work:
            if key in draft_conflicts:
                missing.append(key)
            elif key in live or self._candidates(key):
                if self.operation_source(key) is None:
                    missing.append(key)
            elif self.uncovered_document_verticals(key):
                missing.append(key)
        return tuple(missing)

    @property
    def faq_prepared(self) -> bool:
        return "faq" in self.work and "faq" not in self.pending and (
            "faq" in dict(self.confirmations) or not self.uncovered_document_verticals("faq")
        )

    def snapshot(self) -> str:
        payload = asdict(self)
        for item in payload["sources"]:
            if item.get("vertical") is None:
                item.pop("vertical", None)
        if not self.vertical_configs:
            payload.pop("vertical_configs", None)
        else:
            payload["vertical_configs"] = [vc.to_dict() for vc in self.vertical_configs]
        return json.dumps({"schema_version": 1, **payload}, ensure_ascii=False, sort_keys=True)

    @classmethod
    def restore(cls, payload: str, expected_scope: Scope) -> Progress:
        """僅供服務端讀取可信儲存，expected_scope 須來自當次已驗證的請求。"""
        try:
            data = json.loads(payload)
            if type(data["schema_version"]) is not int or data.pop("schema_version") != 1:
                raise ValueError("未知快照版本")
            data["scope"] = Scope(**data["scope"])
            if data["scope"] != expected_scope:
                raise ValueError("快照商家不符")
            data["milestone"] = Milestone(data["milestone"])
            for key in ("services", "work", "rehearsals", "sources", "confirmations", "selections"):
                if not isinstance(data[key], list):
                    raise ValueError("快照序列格式錯誤")
                data[key] = tuple(data[key])
            for key in ("confirmations", "selections"):
                if any(not isinstance(pair, list) for pair in data[key]):
                    raise ValueError("快照參照格式錯誤")
                data[key] = tuple(map(tuple, data[key]))
            raw_verticals = data.pop("vertical_configs", None)
            vertical_configs = ()
            if raw_verticals is not None:
                if not isinstance(raw_verticals, list):
                    raise ValueError("快照業態設定格式錯誤")
                parsed = []
                for item in raw_verticals:
                    vc = VerticalConfig.from_dict(item)
                    if vc.owner_scope != expected_scope:
                        raise ValueError("業態設定商家不符")
                    parsed.append(vc)
                vertical_configs = tuple(parsed)
            sources = []
            for item in data["sources"]:
                item["scope"] = Scope(**item["scope"])
                item["state"] = ReadState(item["state"])
                for key in ("fields", "operations"):
                    if not isinstance(item[key], list):
                        raise ValueError("來源欄位格式錯誤")
                    item[key] = tuple(item[key])
                if item["capability"] is not None:
                    item["capability"] = CapabilityObservation(**item["capability"])
                sources.append(Source(**item))
            return cls(**{**data, "sources": tuple(sources), "vertical_configs": vertical_configs})
        except (KeyError, TypeError) as exc:
            raise ValueError("快照結構錯誤") from exc
