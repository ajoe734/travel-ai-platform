"""RAGFlow HTTP API v1 (``POST /api/v1/retrieval``) 租戶隔離檢索連接器。

本模組為 ``RAG-ENGINE-01``（UCV-09、ADR 0008、第 17 章 §5）之正式檢索連接器，
沿用 ``RAG-ENGINE-01-DEV-2``（PR #300）租戶隔離驗證邏輯，並已固定引擎版本與契約至
``infiniflow/ragflow`` ``v1.1.0``（commit ``43ee1ef65c11b15f6979c7a487fed7cc47a3da98``，
OCI index ``sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc``）。
真實引擎品質量測、容器掃描與 GCP 正式環境部署驗收仍交由 ``VOICE-E2E-TRAVEL-01``。

可查證的 API 契約依據：
- ``infiniflow/ragflow`` tag ``v1.1.0`` REST API v1 ``POST /api/v1/retrieval``
  （``docs/references/http_api_reference.md`` REST API v1；``ENGINE_PIN_STATUS == "PINNED_V1_1_0"``）。
- 請求：``Authorization: Bearer <API_KEY>``、``Content-Type: application/json``，
  body 含 ``question``、``dataset_ids``、``document_ids``、``page``、``page_size``、
  ``similarity_threshold``、``vector_similarity_weight``、``keywords_similarity_weight``
  （固定 ``round(1.0 - vector_similarity_weight, 6)``）、``top_k``、``knn_top_k``、
  ``keyword``、``highlight``、``include_knowledge_compilation: false``、
  ``metadata_condition``（``{logic: "and", conditions: [...]}``），
  以及選填 ``rerank_id``、``cross_languages``。
- 回應：``{code: 0, message, data: {chunks: [...], doc_aggs?: [...]|{}, total?: int}}``。
  標準 chunk wire 欄位為 ``id``、``content``、``content_ltks``、``document_id``、
  ``document_keyword``、``dataset_id``（或相容舊版 ``kb_id``）、``important_keywords``、
  ``image_id``、``similarity``、``vector_similarity``、``term_similarity``、``positions``、
  ``doc_type_kwd``、``mom_id``，以及選填 ``highlight``；檢索回應不依賴 ``metadata`` 欄位。

安全邊界：
- 沿用 ``connectors.base.Connector`` 的四維度能力檢查（``knowledge.search`` / ``READ``）。
- 呼叫端／模型不得指定或覆寫 ``dataset_id(s)``、``kb_id(s)``、``document_id(s)``、
  ``metadata_condition``、``filter``、``tenant_id``、``store``、``channel``、``purpose``、
  ``visibility`` 或 ``api_key``。
- ``metadata_condition`` 適用範圍說明：依 ``infiniflow/ragflow`` ``v0.23.0``
  ``api/apps/sdk/doc.py`` L1524–1532，``metadata_condition`` 僅在 ``document_ids``
  為空（``if not doc_ids:``）時才會生效。由於本連接器一律送出由服務端綁定的非空
  ``dataset_ids`` 與 ``document_ids``，``metadata_condition`` 在 ``v0.23.0`` 該類請求下
  不會被執行，因此本連接器**不依賴** ``metadata_condition`` 作為第二層強制隔離閘門
  （呼叫端仍禁止指定或覆寫）。權威隔離與版本綁定來自服務端綁定的
  ``dataset_ids`` + ``document_ids``、檢索前後 ``(dataset_id, document)`` 配對交集、
  前讀即排除 ``LAGGING``／``PENDING``／``FAILED`` 與過期或錯置 ``indexed_document``
  收據之配對並保留於配對層追蹤、前後讀皆同時核對現行 ``(dataset_id, document)`` 與
  ``indexed_document`` 收據鍵的跨租戶衝突與同租戶（含跨店）歸屬歧義（單筆 mapping
  去重不自我重複；僅有衝突配對時零傳輸並回 ``UNKNOWN`` / ``CROSS_TENANT_KEY_CONFLICT``
  或 ``AMBIGUOUS_MAPPING``；後讀衝突消失仍不得接受，後讀新增衝突則拒絕相關引用且在
  無其他合法引用時回 ``UNKNOWN``）、後讀不依賴 chunk 是否出現即於配對層保留索引落後、
  缺收據與前後版本／收據漂移、可核實的 ``IndexedDocumentVersion`` 索引文件版本連結，
  以及 ``check_knowledge``。
- 每次檢索前後皆強制核對 ``source_context_purpose`` 與 ``(scope.actor_role, scope.visibility)``
  （對齊 ``services/source_context/service.py::lookup`` 與 ``services/source_context/install.sql::read_fact``）：
  - ``TRAVELER`` 或 ``visibility == "traveler_visible"`` 僅允許 ``guest_terms``。
  - ``OPERATOR``／``MANAGER`` 查詢 ``internal`` 或 ``restricted`` 時允許 ``guest_terms`` 與 ``internal_note``。
  - ``case_terms`` 須具備服務端驗證之案件授權綁定；既有 ``ServerRetrievalScope`` 不含案件授權欄位，不得推定放行。
  - ``live_quote``、``order_terms``、``order_audit``、``complaint``、``marketing`` 與缺值（``None``）一律禁止經由此檢索入口。
- 每次檢索回傳後必須重新讀取可信來源映射，逐筆核對 ``(dataset_id, document)`` 邊界、
  租戶、店別、渠道、用途、可見性、``source_context_purpose``、服務、語言、核准、同意、撤回、有效期限、
  ``IndexedDocumentVersion`` 與權威來源的 URI / hash / revision / document_name 一致性、
  以及索引落後狀態，並無條件經 ``specs.full_v1.shared.thread_scope.check_knowledge`` 複核。
  任何被拒絕的片段診斷（``RejectedChunk``）僅保留 ``chunk_index``、原因碼與布林隔離旗標，
  不得輸出未授權的文件名、識別碼或原文內容。
- 不實作分段、embedding、向量索引、reranker 或任何備援檢索管線；引擎不可用、逾時、
  5xx 或索引落後時一律回傳 ``UNKNOWN`` 且 ``fallback_used=False``。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cache
from hashlib import sha256
import http.client
import io
import json
import math
import re
import socket
import time
from typing import Any, Protocol
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from connectors.base import Connector
from connectors.ragflow.pin import RAGFLOW_V1_1_0_PIN, normalize_ragflow_base_url
from connectors.types import (
    AuthorizationState,
    CapabilityDescriptor,
    ConnectorMode,
    MerchantConsentState,
    OperationalAvailability,
    SideEffect,
    SupportLevel,
)
from services.source_context.model import LIVE
from specs.full_v1.shared.thread_scope import check_agent_output, check_knowledge

CAPABILITY_KNOWLEDGE_SEARCH = "knowledge.search"
RAGFLOW_RETRIEVAL_PATH = "/api/v1/retrieval"
RAGFLOW_API_CONTRACT_VERSION = RAGFLOW_V1_1_0_PIN.api_contract_version
RAGFLOW_API_CONTRACT_BASIS = RAGFLOW_V1_1_0_PIN.api_contract_basis
RAGFLOW_ENGINE_RELEASE = RAGFLOW_V1_1_0_PIN.release
RAGFLOW_IMAGE_DIGEST = RAGFLOW_V1_1_0_PIN.image_digest
ENGINE_PIN_STATUS = "PINNED_V1_1_0"

SUPPORTED_CHANNELS = frozenset({"LINE", "WEB", "EMAIL", "VOICE"})
SUPPORTED_PURPOSES = frozenset({"POLICY", "FAQ"})
SUPPORTED_VISIBILITIES = frozenset({"traveler_visible", "internal", "restricted"})
SUPPORTED_ACTOR_ROLES = frozenset({"TRAVELER", "OPERATOR", "MANAGER"})
SUPPORTED_USAGES = frozenset({"ACTIVE", "HISTORICAL_ONLY"})
SUPPORTED_INDEX_STATES = frozenset(
    {"INDEXED", "PENDING", "LAGGING", "FAILED", "WITHDRAW_PENDING", "DELETED"}
)
SUPPORTED_SOURCE_CONTEXT_PURPOSES = frozenset(
    {
        "guest_terms",
        "case_terms",
        "internal_note",
        "order_terms",
        "order_audit",
        "complaint",
        "marketing",
        "live_quote",
    }
)
RETRIEVABLE_SOURCE_CONTEXT_PURPOSES = frozenset({"guest_terms", "internal_note"})

FORBIDDEN_CALLER_OVERRIDE_FIELDS = frozenset(
    {
        "dataset_id",
        "dataset_ids",
        "kb_id",
        "kb_ids",
        "document_id",
        "document_ids",
        "metadata_condition",
        "filter",
        "filters",
        "tenant_id",
        "store",
        "store_id",
        "channel",
        "purpose",
        "source_context_purpose",
        "case_id",
        "case",
        "visibility",
        "api_key",
        "authorization",
        "headers",
        "base_url",
        "endpoint",
        "confirmed",
        "approved",
        "approved_at",
        "effective_from",
        "effective_until",
        "revoked_at",
        "identity_grant",
        "owner_epoch",
        "resource",
        "mapping",
        "keywords_similarity_weight",
        "knn_top_k",
        "include_knowledge_compilation",
        "instance_id",
        "credential_ref",
    }
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)\Z"
)
_EVIDENCE_NS = "https://contracts.travel-ai-platform.invalid/ragflow/evidence/"
_INDEX_LAG_REASONS = frozenset(
    {
        "INDEX_LAG",
        "INDEX_PROVENANCE_DRIFT",
        "INDEX_DATASET_MISMATCH",
        "INDEX_DOCUMENT_MISMATCH",
        "SOURCE_REVISION_MISMATCH",
        "SOURCE_HASH_MISMATCH",
        "REVISION_MISMATCH",
        "SOURCE_URI_MISMATCH",
    }
)


class RagflowError(Exception):
    """RAGFlow 連接器基礎例外。"""


class DatasetOverrideError(PermissionError, RagflowError):
    """呼叫端或模型企圖指定／覆寫資料集、過濾條件或可信範圍欄位。"""


class ScopeAuthorizationError(PermissionError, RagflowError):
    """呼叫者角色無權查詢目標可見性範圍。"""


class LiveSourceBoundaryError(PermissionError, RagflowError):
    """即時價格、庫存、名額、訂單、付款或退款必須改查原系統。"""


class RagflowTimeoutError(TimeoutError, RagflowError):
    """檢索傳輸逾時。"""


class RagflowTransportError(OSError, RagflowError):
    """檢索傳輸連線／網路錯誤。"""


def _require_non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _require_uuid(value: Any, field: str) -> str:
    text = _require_non_empty_str(value, field)
    try:
        parsed = UUID(text)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid UUID") from exc
    if str(parsed) != text:
        raise ValueError(f"{field} must be a canonical lowercase UUID")
    return text


def _require_sha256(value: Any, field: str) -> str:
    text = _require_non_empty_str(value, field)
    if not _SHA256_RE.fullmatch(text):
        raise ValueError(f"{field} must be a 64-character lowercase hex sha256 digest")
    return text


def _parse_timestamp(value: Any, field: str) -> datetime:
    text = _require_non_empty_str(value, field)
    if not _TIMESTAMP_RE.fullmatch(text):
        raise ValueError(f"{field} must be an ISO-8601 timestamp with timezone")
    parsed = datetime.fromisoformat(text.upper().replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include timezone offset")
    return parsed.astimezone(timezone.utc)


def _format_timestamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_int(
    value: Any,
    field: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return value


def _require_finite_number(
    value: Any,
    field: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{field} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    if strictly_positive and result <= 0.0:
        raise ValueError(f"{field} must be > 0")
    if minimum is not None and result < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return result


def _validate_tenant_scoped_ref(
    ref: Any,
    field: str,
    *,
    expected_tenant_id: str | None = None,
) -> dict[str, str]:
    if not isinstance(ref, Mapping) or set(ref.keys()) != {"tenant_id", "id"}:
        raise ValueError(f"{field} must be a TenantScopedRef with exact keys ('tenant_id', 'id')")
    tenant_id = _require_uuid(ref["tenant_id"], f"{field}.tenant_id")
    ref_id = _require_uuid(ref["id"], f"{field}.id")
    if expected_tenant_id is not None and tenant_id != expected_tenant_id:
        raise ValueError(f"{field}.tenant_id does not match expected tenant_id")
    return {"tenant_id": tenant_id, "id": ref_id}


def _clone_ref(ref: Mapping[str, str]) -> dict[str, str]:
    return {"tenant_id": ref["tenant_id"], "id": ref["id"]}


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant is not allowed: {token}")


def _assert_finite_tree(value: Any) -> None:
    if type(value) is float and not math.isfinite(value):
        raise ValueError("Non-finite float value is not allowed in RAGFlow response")
    if isinstance(value, Mapping):
        for child in value.values():
            _assert_finite_tree(child)
    elif isinstance(value, list):
        for child in value:
            _assert_finite_tree(child)


def _validate_base_url(base_url: Any) -> str:
    return normalize_ragflow_base_url(base_url)


def _now_utc(clock: Callable[[], datetime]) -> datetime:
    current = clock()
    if not isinstance(current, datetime) or current.utcoffset() is None:
        raise ValueError("clock must return a timezone-aware datetime")
    return current.astimezone(timezone.utc)


def default_read_capability(
    *,
    support: SupportLevel = SupportLevel.SUPPORTED,
    authorization_state: AuthorizationState = AuthorizationState.ACTIVE,
    merchant_consent: MerchantConsentState = MerchantConsentState.GRANTED,
    operational_availability: OperationalAvailability = OperationalAvailability.AVAILABLE,
    mode: ConnectorMode = ConnectorMode.SYNC,
    verification: Any = None,
) -> CapabilityDescriptor:
    """建立 ``knowledge.search``（唯讀）能力描述子。"""
    return CapabilityDescriptor(
        capability_key=CAPABILITY_KNOWLEDGE_SEARCH,
        support=support,
        authorization_state=authorization_state,
        merchant_consent=merchant_consent,
        operational_availability=operational_availability,
        mode=mode,
        inventory_model="KNOWLEDGE_DOCUMENT",
        side_effect=SideEffect.READ,
        readable_fields=(
            "chunk_id",
            "chunk_text",
            "dataset_id",
            "document_id",
            "source_uri",
            "source_hash",
            "source_revision",
            "revision",
            "similarity",
        ),
        verification=verification,
    )


@dataclass(frozen=True)
class RagflowConfig:
    """服務端 RAGFlow 連線設定；API key 只由 callable 於請求時提供。"""

    base_url: str
    api_key_provider: Callable[[], str]
    timeout_seconds: float = 5.0
    instance_id: str | None = None
    credential_ref: str | None = None

    def __post_init__(self) -> None:
        normalized = _validate_base_url(self.base_url)
        object.__setattr__(self, "base_url", normalized)
        if not callable(self.api_key_provider):
            raise ValueError("api_key_provider must be callable")
        timeout = _require_finite_number(
            self.timeout_seconds,
            "timeout_seconds",
            strictly_positive=True,
        )
        object.__setattr__(self, "timeout_seconds", timeout)
        if self.instance_id is not None:
            object.__setattr__(self, "instance_id", _require_non_empty_str(self.instance_id, "instance_id").strip())
        if self.credential_ref is not None:
            object.__setattr__(self, "credential_ref", _require_non_empty_str(self.credential_ref, "credential_ref").strip())

    def __repr__(self) -> str:
        return (
            f"RagflowConfig(base_url={self.base_url!r}, "
            f"instance_id={self.instance_id!r}, "
            f"credential_ref={self.credential_ref!r}, "
            f"api_key_provider=<redacted>, timeout_seconds={self.timeout_seconds!r})"
        )


@dataclass(frozen=True)
class RetrievalOptions:
    """服務端控制的檢索參數；不含任何資料集或租戶過濾欄位。"""

    page: int = 1
    page_size: int = 30
    similarity_threshold: float = 0.2
    vector_similarity_weight: float = 0.3
    top_k: int = 1024
    keyword: bool = True
    highlight: bool = False
    rerank_id: str | None = None
    cross_languages: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_int(self.page, "page", minimum=1)
        _require_int(self.page_size, "page_size", minimum=1, maximum=100)
        threshold = _require_finite_number(
            self.similarity_threshold,
            "similarity_threshold",
            minimum=0.0,
            maximum=1.0,
        )
        object.__setattr__(self, "similarity_threshold", threshold)
        weight = _require_finite_number(
            self.vector_similarity_weight,
            "vector_similarity_weight",
            minimum=0.0,
            maximum=1.0,
        )
        object.__setattr__(self, "vector_similarity_weight", weight)
        _require_int(self.top_k, "top_k", minimum=1)
        if type(self.keyword) is not bool:
            raise ValueError("keyword must be a boolean")
        if type(self.highlight) is not bool:
            raise ValueError("highlight must be a boolean")
        if self.rerank_id is not None:
            _require_non_empty_str(self.rerank_id, "rerank_id")
        if not isinstance(self.cross_languages, tuple):
            raise ValueError("cross_languages must be a tuple of non-empty strings")
        for idx, lang in enumerate(self.cross_languages):
            _require_non_empty_str(lang, f"cross_languages[{idx}]")


@dataclass(frozen=True)
class ServerRetrievalScope:
    """由服務端身分、店別與案件脈絡組裝的可信查詢範圍。"""

    tenant_id: str
    store: dict[str, str]
    channel: str
    purpose: str
    visibility: str
    actor_role: str = "TRAVELER"
    service_id: str | None = None
    language: str | None = None
    predicate: str | None = None

    def __post_init__(self) -> None:
        tenant_id = _require_uuid(self.tenant_id, "tenant_id")
        store = _validate_tenant_scoped_ref(
            self.store,
            "store",
            expected_tenant_id=tenant_id,
        )
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(self, "store", store)
        if _require_non_empty_str(self.channel, "channel") not in SUPPORTED_CHANNELS:
            raise ValueError(f"channel must be one of {sorted(SUPPORTED_CHANNELS)}")
        if _require_non_empty_str(self.purpose, "purpose") not in SUPPORTED_PURPOSES:
            raise ValueError(f"purpose must be one of {sorted(SUPPORTED_PURPOSES)}")
        if _require_non_empty_str(self.visibility, "visibility") not in SUPPORTED_VISIBILITIES:
            raise ValueError(f"visibility must be one of {sorted(SUPPORTED_VISIBILITIES)}")
        if _require_non_empty_str(self.actor_role, "actor_role") not in SUPPORTED_ACTOR_ROLES:
            raise ValueError(f"actor_role must be one of {sorted(SUPPORTED_ACTOR_ROLES)}")
        if self.service_id is not None:
            if _require_non_empty_str(self.service_id, "service_id") == "*":
                raise ValueError("service_id in query scope cannot be '*'")
        if self.language is not None:
            if _require_non_empty_str(self.language, "language") == "*":
                raise ValueError("language in query scope cannot be '*'")
        if self.predicate is not None:
            _require_non_empty_str(self.predicate, "predicate")


@dataclass(frozen=True)
class IndexedDocumentVersion:
    """RAGFlow 已索引文件的可核實版本收據（由正式來源同步寫入，絕不從現行 mapping 自填）。"""

    tenant_id: str
    dataset_id: str
    document_id: str
    document_name: str
    source_uri: str
    source_hash: str
    source_revision: str
    revision: int
    indexed_at: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenant_id", _require_uuid(self.tenant_id, "tenant_id"))
        _require_non_empty_str(self.dataset_id, "dataset_id")
        _require_non_empty_str(self.document_id, "document_id")
        _require_non_empty_str(self.document_name, "document_name")
        _require_non_empty_str(self.source_uri, "source_uri")
        _require_sha256(self.source_hash, "source_hash")
        _require_non_empty_str(self.source_revision, "source_revision")
        _require_int(self.revision, "revision", minimum=1)
        if self.indexed_at is not None:
            _parse_timestamp(self.indexed_at, "indexed_at")


@dataclass(frozen=True)
class TrustedSourceMapping:
    """平台權威來源映射，對齊 ``thread-scope.schema.json#/$defs/DatasetMapping`` 與來源治理欄位。"""

    tenant_id: str
    store: dict[str, str]
    channel: str
    purpose: str
    visibility: str
    dataset_id: str
    source: dict[str, str]
    document: str
    source_revision: str
    source_hash: str
    approval: dict[str, str] | None
    approved_at: str | None
    effective_from: str
    effective_until: str
    source_uri: str
    revision: int
    revoked_at: str | None = None
    confirmed: bool = True
    usage: str = "ACTIVE"
    approved: bool = True
    consent_granted: bool = True
    consent_valid_until: str | None = None
    service_id: str | None = None
    language: str | None = None
    index_state: str = "INDEXED"
    indexed_document: IndexedDocumentVersion | None = None
    account_id: str | None = None
    observed_at: str | None = None
    source_context_purpose: str | None = None

    def __post_init__(self) -> None:
        tenant_id = _require_uuid(self.tenant_id, "tenant_id")
        object.__setattr__(self, "tenant_id", tenant_id)
        object.__setattr__(
            self,
            "store",
            _validate_tenant_scoped_ref(self.store, "store", expected_tenant_id=tenant_id),
        )
        object.__setattr__(
            self,
            "source",
            _validate_tenant_scoped_ref(self.source, "source", expected_tenant_id=tenant_id),
        )
        if self.approval is not None:
            object.__setattr__(
                self,
                "approval",
                _validate_tenant_scoped_ref(
                    self.approval,
                    "approval",
                    expected_tenant_id=tenant_id,
                ),
            )
        if _require_non_empty_str(self.channel, "channel") not in SUPPORTED_CHANNELS:
            raise ValueError(f"channel must be one of {sorted(SUPPORTED_CHANNELS)}")
        if _require_non_empty_str(self.purpose, "purpose") not in SUPPORTED_PURPOSES:
            raise ValueError(f"purpose must be one of {sorted(SUPPORTED_PURPOSES)}")
        if _require_non_empty_str(self.visibility, "visibility") not in SUPPORTED_VISIBILITIES:
            raise ValueError(f"visibility must be one of {sorted(SUPPORTED_VISIBILITIES)}")
        _require_non_empty_str(self.dataset_id, "dataset_id")
        _require_non_empty_str(self.document, "document")
        _require_non_empty_str(self.source_revision, "source_revision")
        _require_sha256(self.source_hash, "source_hash")
        _require_non_empty_str(self.source_uri, "source_uri")
        _require_int(self.revision, "revision", minimum=1)

        if self.approved_at is not None:
            _parse_timestamp(self.approved_at, "approved_at")
        eff_from = _parse_timestamp(self.effective_from, "effective_from")
        eff_until = _parse_timestamp(self.effective_until, "effective_until")
        if eff_from >= eff_until:
            raise ValueError("effective_from must be strictly earlier than effective_until")
        if self.revoked_at is not None:
            _parse_timestamp(self.revoked_at, "revoked_at")
        if type(self.confirmed) is not bool:
            raise ValueError("confirmed must be a boolean")
        if _require_non_empty_str(self.usage, "usage") not in SUPPORTED_USAGES:
            raise ValueError(f"usage must be one of {sorted(SUPPORTED_USAGES)}")
        if type(self.approved) is not bool:
            raise ValueError("approved must be a boolean")
        if type(self.consent_granted) is not bool:
            raise ValueError("consent_granted must be a boolean")
        if self.consent_valid_until is not None:
            _parse_timestamp(self.consent_valid_until, "consent_valid_until")
        if self.service_id is not None:
            _require_non_empty_str(self.service_id, "service_id")
        if self.language is not None:
            _require_non_empty_str(self.language, "language")
        if _require_non_empty_str(self.index_state, "index_state") not in SUPPORTED_INDEX_STATES:
            raise ValueError(f"index_state must be one of {sorted(SUPPORTED_INDEX_STATES)}")
        if self.indexed_document is not None:
            if not isinstance(self.indexed_document, IndexedDocumentVersion):
                raise ValueError("indexed_document must be an IndexedDocumentVersion instance")
            if self.indexed_document.tenant_id != tenant_id:
                raise ValueError("indexed_document.tenant_id does not match expected tenant_id")
        if self.account_id is not None:
            _require_uuid(self.account_id, "account_id")
        if self.observed_at is not None:
            _parse_timestamp(self.observed_at, "observed_at")
        if self.source_context_purpose is not None:
            if (
                _require_non_empty_str(self.source_context_purpose, "source_context_purpose")
                not in SUPPORTED_SOURCE_CONTEXT_PURPOSES
            ):
                raise ValueError(
                    f"source_context_purpose must be one of {sorted(SUPPORTED_SOURCE_CONTEXT_PURPOSES)}"
                )

    def provenance_mismatch_reasons(self) -> list[str]:
        """比對 ``indexed_document`` 與現行權威來源，缺證或錯版回傳具體原因碼。"""
        indexed = self.indexed_document
        if indexed is None:
            return ["MISSING_INDEX_PROVENANCE"]
        reasons: list[str] = []
        if indexed.tenant_id != self.tenant_id:
            reasons.append("CROSS_TENANT_INDEX_PROVENANCE")
        if indexed.dataset_id != self.dataset_id:
            reasons.append("INDEX_DATASET_MISMATCH")
        if indexed.document_id != self.document:
            reasons.append("INDEX_DOCUMENT_MISMATCH")
        if indexed.source_uri != self.source_uri:
            reasons.append("SOURCE_URI_MISMATCH")
        if indexed.source_hash != self.source_hash:
            reasons.append("SOURCE_HASH_MISMATCH")
        if indexed.source_revision != self.source_revision:
            reasons.append("SOURCE_REVISION_MISMATCH")
        if indexed.revision != self.revision:
            reasons.append("REVISION_MISMATCH")
        return reasons

    def is_index_lagging(self) -> bool:
        """若索引狀態非 INDEXED（撤回中／已刪除除外）或已索引版本／定位與權威來源不一致，回傳 True。"""
        if self.index_state in ("WITHDRAW_PENDING", "DELETED"):
            return False
        if self.index_state != "INDEXED":
            return True
        indexed = self.indexed_document
        if indexed is None:
            return False
        if (
            indexed.dataset_id != self.dataset_id
            or indexed.document_id != self.document
            or indexed.source_uri != self.source_uri
            or indexed.source_hash != self.source_hash
            or indexed.source_revision != self.source_revision
            or indexed.revision != self.revision
        ):
            return True
        return False

    def to_dataset_mapping(self) -> dict[str, Any]:
        """投影為 ``thread-scope.schema.json#/$defs/DatasetMapping``（schema 1.1）。"""
        if self.approval is None or self.approved_at is None:
            raise ValueError("DatasetMapping requires approval and approved_at")
        return {
            "schema_version": "1.1",
            "tenant_id": self.tenant_id,
            "store": _clone_ref(self.store),
            "channel": self.channel,
            "purpose": self.purpose,
            "visibility": self.visibility,
            "dataset_id": self.dataset_id,
            "source": _clone_ref(self.source),
            "document": self.document,
            "source_revision": self.source_revision,
            "source_hash": self.source_hash,
            "approval": _clone_ref(self.approval),
            "approved_at": self.approved_at,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class RagflowHttpRequest:
    """交給可注入傳輸層的 HTTP 請求物件。"""

    method: str
    url: str
    headers: Mapping[str, str]
    body: Mapping[str, Any]
    timeout_seconds: float


@dataclass(frozen=True)
class RagflowHttpResponse:
    """傳輸層回傳的 HTTP 回應物件。"""

    status_code: int
    body: str | bytes | Mapping[str, Any]
    headers: Mapping[str, str] | None = None


class RagflowTransport(Protocol):
    """可注入的離線／真實 HTTP 傳輸介面。"""

    def send(self, request: RagflowHttpRequest) -> RagflowHttpResponse:
        ...


class _Expiry:
    """單次請求的總時限。urllib 原樣把 ``timeout`` 交給連線，轉址後的連線也共用同一份。"""

    def __init__(self, seconds: float) -> None:
        self._at = time.monotonic() + seconds

    def remaining(self) -> float:
        left = self._at - time.monotonic()
        if left <= 0:
            raise TimeoutError("request time limit reached")
        return left


class _ExpiringReader(io.RawIOBase):
    """socket 逾時只限制單次讀取，因此每次讀取前都改設為剩餘時間。"""

    def __init__(self, sock: Any, raw: io.RawIOBase, expiry: _Expiry) -> None:
        self._sock, self._raw, self._expiry = sock, raw, expiry

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._sock.settimeout(self._expiry.remaining())
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


class _ExpiringHTTPConnection(http.client.HTTPConnection):
    """連線、TLS 握手、送出、標頭與內容共用 ``_Expiry``。``timeout`` 即為該物件。"""

    _SEND_BYTES = 16384

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = self._connect_any

    @staticmethod
    def _connect_any(address: tuple[str, int], expiry: _Expiry, _source_address: Any) -> socket.socket:
        # socket.create_connection 對每個位址重新計時，因此逐一以剩餘時間連線。
        error: OSError = OSError("no address found")
        for family, kind, proto, _, target in socket.getaddrinfo(*address, 0, socket.SOCK_STREAM):
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(expiry.remaining())
                sock.connect(target)
                return sock
            except OSError as exc:
                error = exc
                if sock is not None:
                    sock.close()
        raise error

    def connect(self) -> None:
        super().connect()
        # HTTPS 隨後以此 socket 進行 TLS 握手。
        self.sock.settimeout(self.timeout.remaining())

    def send(self, data: bytes) -> None:
        if self.sock is None:
            self.connect()
        for start in range(0, len(data), self._SEND_BYTES):
            self.sock.settimeout(self.timeout.remaining())
            super().send(data[start:start + self._SEND_BYTES])

    def response_class(self, sock: Any, **kwargs: Any) -> http.client.HTTPResponse:
        response = http.client.HTTPResponse(sock, **kwargs)
        response.fp = io.BufferedReader(_ExpiringReader(sock, response.fp.detach(), self.timeout))
        return response


class _ExpiringHTTPSConnection(http.client.HTTPSConnection, _ExpiringHTTPConnection):
    pass


class _ExpiringHandler(urllib_request.HTTPSHandler, urllib_request.HTTPHandler):
    def http_open(self, req: urllib_request.Request) -> http.client.HTTPResponse:
        return self.do_open(_ExpiringHTTPConnection, req)

    def https_open(self, req: urllib_request.Request) -> http.client.HTTPResponse:
        return self.do_open(_ExpiringHTTPSConnection, req, context=self._context)


@cache
def _opener() -> urllib_request.OpenerDirector:
    return urllib_request.build_opener(_ExpiringHandler())


class UrllibRagflowTransport:
    """選用的標準函式庫 HTTP 傳輸；連接器不自動實例化，避免隱含連網。

    ``timeout_seconds`` 限制整次請求。逾時即在呼叫端執行緒關閉連線，沒有背景請求。
    唯一例外是系統的網域名稱解析無法中斷，解析後若已逾時則不會建立連線。
    """

    def send(self, request: RagflowHttpRequest) -> RagflowHttpResponse:
        parsed = urlsplit(request.url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RagflowTransportError("Invalid request URL scheme")
        payload = json.dumps(request.body, ensure_ascii=False).encode("utf-8")
        req = urllib_request.Request(
            url=request.url,
            data=payload,
            headers=dict(request.headers),
            method=request.method,
        )
        try:
            try:
                resp = _opener().open(req, timeout=_Expiry(request.timeout_seconds))
            except urllib_error.HTTPError as exc:
                resp = exc
            with resp:
                return RagflowHttpResponse(
                    status_code=int(resp.status),
                    body=resp.read(),
                    headers=dict(resp.headers.items()),
                )
        except TimeoutError as exc:
            raise RagflowTimeoutError("RAGFlow request timed out") from exc
        except urllib_error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise RagflowTimeoutError("RAGFlow request timed out") from exc
            raise RagflowTransportError("RAGFlow transport error") from exc


class SourceMappingStore(Protocol):
    """平台權威來源映射讀取介面（檢索前後各讀一次）。"""

    def list_mappings(self, scope: ServerRetrievalScope) -> Sequence[TrustedSourceMapping]:
        ...


@dataclass(frozen=True)
class VerifiedCitation:
    """已通過檢索後重讀映射與 ``check_knowledge`` 驗證的引用。"""

    mapping: TrustedSourceMapping
    chunk_id: str
    chunk_text: str
    chunk_hash: str
    citation_label: str
    dataset_id: str
    document_id: str
    document_name: str
    source_uri: str
    source_hash: str
    source_revision: str
    revision: int
    evidence_ref: dict[str, str]
    retrieved_at: str
    similarity: float | None = None
    term_similarity: float | None = None
    vector_similarity: float | None = None

    def to_thread_scope_citation(self) -> dict[str, Any]:
        """投影為 ``thread-scope.schema.json#/$defs/Citation``。"""
        return {
            "mapping": self.mapping.to_dataset_mapping(),
            "chunk": self.chunk_text,
            "chunk_hash": self.chunk_hash,
            "citation": self.citation_label,
            "evidence_ref": _clone_ref(self.evidence_ref),
            "retrieved_at": self.retrieved_at,
        }

    def to_holdout_citation_ref(self) -> dict[str, Any]:
        """投影為相容 ``scripts/ragflow_holdout.py`` ``CitationRef`` 的 dict。"""
        payload: dict[str, Any] = {
            "tenant_id": self.mapping.tenant_id,
            "source_id": self.mapping.source["id"],
            "revision": self.revision,
            "source_revision": self.source_revision,
            "external_ref": self.source_uri,
            "fragment_ref": self.chunk_id,
            "scope_id": self.mapping.store["id"],
            "store_id": self.mapping.store["id"],
            "channel": self.mapping.channel,
            "document_id": self.document_id,
            "source_hash": self.source_hash,
            "usage": self.mapping.usage,
            "approved": self.mapping.approved,
        }
        if self.mapping.account_id is not None:
            payload["account_id"] = self.mapping.account_id
        if self.mapping.observed_at is not None:
            payload["observed_at"] = self.mapping.observed_at
        if self.mapping.source_context_purpose is not None:
            payload["purpose"] = self.mapping.source_context_purpose
        if self.mapping.service_id is not None:
            payload["service_id"] = self.mapping.service_id
        return payload


@dataclass(frozen=True)
class RejectedChunk:
    """被拒絕的檢索片段安全診斷資訊（不含任何未授權檔名、識別碼或內容原文）。"""

    chunk_index: int
    reasons: tuple[str, ...]
    isolation_breach: bool = False

    def __post_init__(self) -> None:
        _require_int(self.chunk_index, "chunk_index", minimum=0)
        if not isinstance(self.reasons, tuple) or not self.reasons:
            raise ValueError("reasons must be a non-empty tuple of reason codes")
        for idx, reason in enumerate(self.reasons):
            _require_non_empty_str(reason, f"reasons[{idx}]")
        if type(self.isolation_breach) is not bool:
            raise ValueError("isolation_breach must be a boolean")


@dataclass(frozen=True)
class RetrievalOutcome:
    """檢索結果封包；所有路徑皆通過 ``check_knowledge`` 並保留 ``fallback_used=False``。"""

    status: str
    reason_code: str
    knowledge_result: dict[str, Any]
    verified_citations: tuple[VerifiedCitation, ...]
    rejected_chunks: tuple[RejectedChunk, ...]
    retryable: bool
    fallback_used: bool
    isolation_breach: bool
    request_dataset_ids: tuple[str, ...]
    request_document_ids: tuple[str, ...]
    http_status: int | None
    ragflow_code: int | None
    latency_ms: float | None
    contract_version: str = RAGFLOW_API_CONTRACT_VERSION
    engine_pin_status: str = ENGINE_PIN_STATUS

    def to_holdout_retrieval_payload(self) -> dict[str, Any]:
        """輸出相容 ``scripts/ragflow_holdout.py`` ``observation.retrieval`` 的 dict。"""
        hits: list[dict[str, Any]] = []
        for rank, citation in enumerate(self.verified_citations, start=1):
            hit: dict[str, Any] = {
                "ref": citation.to_holdout_citation_ref(),
                "rank": rank,
            }
            if citation.similarity is not None:
                hit["score"] = citation.similarity
            hits.append(hit)
        payload: dict[str, Any] = {"hits": hits}
        if self.latency_ms is not None:
            payload["latency_ms"] = self.latency_ms
        return payload


def allowed_source_context_purposes(scope: ServerRetrievalScope) -> frozenset[str]:
    """依既有 scope 的角色與可見性回傳允許的 ``source_context_purpose`` 集合。

    對齊 ``services/source_context/service.py::lookup`` 與 ``install.sql::read_fact``：
    - ``TRAVELER`` 或 ``visibility == "traveler_visible"`` 僅允許 ``guest_terms``。
    - ``OPERATOR``／``MANAGER`` 查詢 ``internal`` 或 ``restricted`` 時允許 ``guest_terms``
      與 ``internal_note``。
    - ``case_terms`` 須具備服務端驗證之案件授權綁定；既有 ``ServerRetrievalScope``
      無案件授權欄位，不得推定放行。
    - ``live_quote``、``order_terms``、``order_audit``、``complaint``、``marketing``
      一律不經此檢索入口。
    """
    if scope.actor_role == "TRAVELER" or scope.visibility == "traveler_visible":
        return frozenset({"guest_terms"})
    if scope.actor_role in ("OPERATOR", "MANAGER") and scope.visibility in (
        "internal",
        "restricted",
    ):
        return frozenset({"guest_terms", "internal_note"})
    return frozenset()


def _source_context_purpose_reasons(
    source_context_purpose: str | None,
    scope: ServerRetrievalScope,
) -> list[str]:
    if source_context_purpose is None:
        return ["MISSING_SOURCE_CONTEXT_PURPOSE"]
    allowed = allowed_source_context_purposes(scope)
    if source_context_purpose in allowed:
        return []
    reasons = ["SOURCE_CONTEXT_PURPOSE_NOT_ALLOWED"]
    if source_context_purpose == "case_terms":
        reasons.append("CASE_AUTHORIZATION_REQUIRED")
    elif source_context_purpose == "live_quote":
        reasons.append("LIVE_SOURCE_PURPOSE_NOT_ALLOWED")
    return reasons


def _is_other_tenant_mapping(
    mapping: TrustedSourceMapping,
    scope: ServerRetrievalScope,
) -> bool:
    return (
        mapping.tenant_id != scope.tenant_id
        or mapping.store["tenant_id"] != scope.tenant_id
        or mapping.source["tenant_id"] != scope.tenant_id
        or (mapping.approval is not None and mapping.approval["tenant_id"] != scope.tenant_id)
        or (
            mapping.indexed_document is not None
            and mapping.indexed_document.tenant_id != scope.tenant_id
        )
    )


def _mapping_wire_keys(mapping: TrustedSourceMapping) -> tuple[tuple[str, str], ...]:
    """回傳單筆 mapping 佔用的 wire ``(dataset_id, document_id)`` 鍵（現行鍵與收據鍵去重，避免自我重複）。"""
    current_key = (mapping.dataset_id, mapping.document)
    if mapping.indexed_document is None:
        return (current_key,)
    indexed_key = (
        mapping.indexed_document.dataset_id,
        mapping.indexed_document.document_id,
    )
    if indexed_key == current_key:
        return (current_key,)
    return (current_key, indexed_key)


def _index_mapping_snapshot(
    mappings: Sequence[TrustedSourceMapping],
    scope: ServerRetrievalScope,
    *,
    prior_other_tenant_keys: frozenset[tuple[str, str]] = frozenset(),
    prior_other_tenant_doc_ids: frozenset[str] = frozenset(),
    prior_ambiguous_keys: frozenset[tuple[str, str]] = frozenset(),
) -> tuple[
    dict[tuple[str, str], list[TrustedSourceMapping]],
    set[tuple[str, str]],
    set[str],
    set[tuple[str, str]],
    bool,
]:
    other_tenant_keys: set[tuple[str, str]] = set(prior_other_tenant_keys)
    other_tenant_doc_ids: set[str] = set(prior_other_tenant_doc_ids)
    same_tenant_current_by_key: dict[tuple[str, str], list[TrustedSourceMapping]] = {}
    same_tenant_claimants_by_key: dict[tuple[str, str], list[TrustedSourceMapping]] = {}

    for mapping in mappings:
        if not isinstance(mapping, TrustedSourceMapping):
            raise ValueError("mapping_store must return TrustedSourceMapping instances")
        wire_keys = _mapping_wire_keys(mapping)
        if _is_other_tenant_mapping(mapping, scope):
            for wire_key in wire_keys:
                other_tenant_keys.add(wire_key)
                other_tenant_doc_ids.add(wire_key[1])
            continue
        current_key = wire_keys[0]
        same_tenant_current_by_key.setdefault(current_key, []).append(mapping)
        # 單筆 mapping 透過 _mapping_wire_keys 去重，每個 wire 鍵至多計入一次（不自我重複）。
        for wire_key in wire_keys:
            same_tenant_claimants_by_key.setdefault(wire_key, []).append(mapping)

    ambiguous_keys: set[tuple[str, str]] = set(prior_ambiguous_keys)
    saw_cross_tenant_key_conflict = False
    for wire_key, claimants in same_tenant_claimants_by_key.items():
        if wire_key in other_tenant_keys:
            saw_cross_tenant_key_conflict = True
            continue
        if len(claimants) > 1:
            ambiguous_keys.add(wire_key)

    return (
        same_tenant_current_by_key,
        other_tenant_keys,
        other_tenant_doc_ids,
        ambiguous_keys,
        saw_cross_tenant_key_conflict,
    )


def _mapping_scope_and_governance_reasons(
    mapping: TrustedSourceMapping,
    scope: ServerRetrievalScope,
    check_times: Sequence[datetime],
) -> tuple[list[str], bool]:
    """檢查單筆 mapping 對 scope 與時間點之合規性，回傳 (reasons, is_cross_tenant)。"""
    reasons: list[str] = []
    cross_tenant = False

    if _is_other_tenant_mapping(mapping, scope):
        reasons.append("CROSS_TENANT_MAPPING")
        cross_tenant = True
    if mapping.store != scope.store:
        reasons.append("STORE_MISMATCH")
    if mapping.channel != scope.channel:
        reasons.append("CHANNEL_MISMATCH")
    if mapping.purpose != scope.purpose:
        reasons.append("PURPOSE_MISMATCH")
    if mapping.visibility != scope.visibility:
        reasons.append("VISIBILITY_MISMATCH")
    reasons.extend(_source_context_purpose_reasons(mapping.source_context_purpose, scope))
    if scope.service_id is not None and mapping.service_id not in (None, "*", scope.service_id):
        reasons.append("SERVICE_MISMATCH")
    if scope.language is not None and mapping.language not in (None, "*", scope.language):
        reasons.append("LANGUAGE_MISMATCH")
    if mapping.revoked_at is not None:
        reasons.append("REVOKED")
    if mapping.index_state in ("WITHDRAW_PENDING", "DELETED") and "REVOKED" not in reasons:
        reasons.append("REVOKED")
    if mapping.usage != "ACTIVE":
        reasons.append("HISTORICAL_ONLY")
    if not mapping.confirmed:
        reasons.append("UNCONFIRMED")
    if not mapping.approved or mapping.approval is None or mapping.approved_at is None:
        reasons.append("UNAPPROVED")
    if not mapping.consent_granted:
        reasons.append("NO_CONSENT")
    elif mapping.consent_valid_until is not None:
        consent_until = _parse_timestamp(mapping.consent_valid_until, "consent_valid_until")
        if any(ts >= consent_until for ts in check_times):
            reasons.append("NO_CONSENT")

    eff_from = _parse_timestamp(mapping.effective_from, "effective_from")
    eff_until = _parse_timestamp(mapping.effective_until, "effective_until")
    lower = eff_from
    if mapping.approved_at is not None:
        lower = max(eff_from, _parse_timestamp(mapping.approved_at, "approved_at"))
    if any(ts < lower for ts in check_times):
        reasons.append("NOT_YET_EFFECTIVE")
    if any(ts >= eff_until for ts in check_times):
        reasons.append("EXPIRED")

    return reasons, cross_tenant


def _mapping_pair_drift_reasons(
    pre_mapping: TrustedSourceMapping,
    post_mapping: TrustedSourceMapping,
) -> list[str]:
    """比對同一 ``(dataset_id, document)`` 配對在檢索前後的版本、用途與收據漂移。"""
    reasons: list[str] = []
    if pre_mapping.source_uri != post_mapping.source_uri:
        reasons.append("SOURCE_URI_MISMATCH")
    if pre_mapping.source_hash != post_mapping.source_hash:
        reasons.append("SOURCE_HASH_MISMATCH")
    if pre_mapping.source_revision != post_mapping.source_revision:
        reasons.append("SOURCE_REVISION_MISMATCH")
    if pre_mapping.revision != post_mapping.revision:
        reasons.append("REVISION_MISMATCH")
    if pre_mapping.source_context_purpose != post_mapping.source_context_purpose:
        reasons.append("SOURCE_CONTEXT_PURPOSE_CHANGED")
    if (
        post_mapping.indexed_document is not None
        and pre_mapping.indexed_document != post_mapping.indexed_document
    ):
        reasons.append("INDEX_PROVENANCE_DRIFT")
    return reasons


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_optional_score(value: Any, field: str) -> tuple[float | None, str | None]:
    if value is None:
        return None, None
    if type(value) not in (int, float):
        return None, f"INVALID_{field.upper()}"
    score = float(value)
    if not math.isfinite(score):
        return None, f"INVALID_{field.upper()}"
    return score, None


def _build_metadata_condition(scope: ServerRetrievalScope) -> dict[str, Any]:
    conditions: list[dict[str, Any]] = [
        {"name": "tenant_id", "comparison_operator": "is", "value": scope.tenant_id},
        {"name": "store_id", "comparison_operator": "is", "value": scope.store["id"]},
        {"name": "channel", "comparison_operator": "is", "value": scope.channel},
        {"name": "purpose", "comparison_operator": "is", "value": scope.purpose},
        {"name": "visibility", "comparison_operator": "is", "value": scope.visibility},
    ]
    if scope.service_id is not None:
        conditions.append(
            {"name": "service_id", "comparison_operator": "is", "value": scope.service_id}
        )
    if scope.language is not None:
        conditions.append(
            {"name": "language", "comparison_operator": "is", "value": scope.language}
        )
    return {"logic": "and", "conditions": conditions}


def _check_override_mapping(values: Mapping[str, Any], *, allow_agent_keys: bool) -> None:
    allowed_agent_keys = {"tool", "query"} if allow_agent_keys else set()
    for raw_key in values.keys():
        if not isinstance(raw_key, str):
            raise DatasetOverrideError("caller override key must be a string")
        key_lower = raw_key.strip().lower()
        if key_lower in FORBIDDEN_CALLER_OVERRIDE_FIELDS:
            raise DatasetOverrideError(
                f"caller is not permitted to supply or override '{raw_key}'"
            )
        if not allow_agent_keys or raw_key not in allowed_agent_keys:
            raise DatasetOverrideError(
                f"caller is not permitted to supply request override '{raw_key}'"
            )


def _deterministic_evidence_ref(
    *,
    tenant_id: str,
    dataset_id: str,
    document_id: str,
    chunk_id: str,
    revision: int,
    source_hash: str,
    chunk_hash: str,
) -> dict[str, str]:
    seed = (
        f"{_EVIDENCE_NS}{tenant_id}/{dataset_id}/{document_id}/"
        f"{chunk_id}/{revision}/{source_hash}/{chunk_hash}"
    )
    return {"tenant_id": tenant_id, "id": str(uuid5(NAMESPACE_URL, seed))}


class RagflowRetrievalConnector(Connector):
    """離線可測試的 RAGFlow ``POST /api/v1/retrieval`` 租戶隔離連接器。"""

    def __init__(
        self,
        *,
        capabilities: Mapping[str, CapabilityDescriptor],
        config: RagflowConfig,
        mapping_store: SourceMappingStore,
        transport: RagflowTransport,
        clock: Callable[[], datetime] | None = None,
        default_options: RetrievalOptions | None = None,
    ) -> None:
        super().__init__(capabilities)
        if not isinstance(config, RagflowConfig):
            raise ValueError("config must be a RagflowConfig instance")
        if transport is None or not callable(getattr(transport, "send", None)):
            raise ValueError("transport implementing send(request) is required")
        if mapping_store is None or not callable(getattr(mapping_store, "list_mappings", None)):
            raise ValueError("mapping_store implementing list_mappings(scope) is required")
        if default_options is not None and not isinstance(default_options, RetrievalOptions):
            raise ValueError("default_options must be a RetrievalOptions instance")
        self._config = config
        self._mapping_store = mapping_store
        self._transport = transport
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._default_options = default_options or RetrievalOptions()

    def __repr__(self) -> str:
        return (
            f"RagflowRetrievalConnector(base_url={self._config.base_url!r}, "
            f"contract={RAGFLOW_API_CONTRACT_VERSION!r}, "
            f"engine_pin_status={ENGINE_PIN_STATUS!r})"
        )

    def _validate_query_and_overrides(
        self,
        query: str | Mapping[str, Any],
        request_overrides: Mapping[str, Any] | None,
    ) -> str:
        if request_overrides is not None:
            if not isinstance(request_overrides, Mapping):
                raise DatasetOverrideError("request_overrides must be a mapping")
            if request_overrides:
                _check_override_mapping(request_overrides, allow_agent_keys=False)

        if isinstance(query, Mapping):
            _check_override_mapping(query, allow_agent_keys=True)
            agent_payload = dict(query)
            check_agent_output(agent_payload)
            if agent_payload.get("tool") != CAPABILITY_KNOWLEDGE_SEARCH:
                raise ValueError(
                    f"agent output tool must be {CAPABILITY_KNOWLEDGE_SEARCH!r}"
                )
            return _require_non_empty_str(agent_payload["query"], "query")

        return _require_non_empty_str(query, "query")

    def _finalize_outcome(
        self,
        *,
        scope: ServerRetrievalScope,
        status: str,
        reason_code: str,
        verified_citations: Sequence[VerifiedCitation],
        rejected_chunks: Sequence[RejectedChunk],
        eligible_mappings: Sequence[TrustedSourceMapping],
        verified_at_iso: str,
        retryable: bool,
        isolation_breach: bool,
        request_dataset_ids: tuple[str, ...],
        request_document_ids: tuple[str, ...],
        http_status: int | None,
        ragflow_code: int | None,
        latency_ms: float | None,
    ) -> RetrievalOutcome:
        knowledge_result: dict[str, Any] = {
            "schema_version": "1.1",
            "tenant_id": scope.tenant_id,
            "status": status,
            "citations": [c.to_thread_scope_citation() for c in verified_citations],
        }
        check_knowledge(
            knowledge_result,
            mapping=[m.to_dataset_mapping() for m in eligible_mappings],
            tenant_id=scope.tenant_id,
            store=_clone_ref(scope.store),
            channel=scope.channel,
            purpose=scope.purpose,
            visibility=scope.visibility,
            now=verified_at_iso,
        )
        return RetrievalOutcome(
            status=status,
            reason_code=reason_code,
            knowledge_result=knowledge_result,
            verified_citations=tuple(verified_citations),
            rejected_chunks=tuple(rejected_chunks),
            retryable=retryable,
            fallback_used=False,
            isolation_breach=isolation_breach,
            request_dataset_ids=request_dataset_ids,
            request_document_ids=request_document_ids,
            http_status=http_status,
            ragflow_code=ragflow_code,
            latency_ms=latency_ms,
        )

    def _parse_response_payload(
        self,
        response: RagflowHttpResponse,
    ) -> tuple[dict[str, Any] | None, str | None, bool, int | None]:
        status_code = response.status_code
        if type(status_code) is not int:
            return None, "RAGFLOW_INVALID_RESPONSE", False, None
        if 500 <= status_code <= 599:
            return None, "RAGFLOW_HTTP_5XX", True, None
        if status_code == 429:
            return None, "RAGFLOW_RATE_LIMITED", True, None
        if status_code != 200:
            return None, "RAGFLOW_HTTP_ERROR", False, None

        raw_body = response.body
        parsed: Any
        try:
            if isinstance(raw_body, bytes):
                parsed = json.loads(
                    raw_body.decode("utf-8"),
                    parse_constant=_reject_non_finite_json,
                )
            elif isinstance(raw_body, str):
                parsed = json.loads(raw_body, parse_constant=_reject_non_finite_json)
            elif isinstance(raw_body, Mapping):
                _assert_finite_tree(raw_body)
                parsed = raw_body
            else:
                return None, "RAGFLOW_INVALID_RESPONSE", False, None
        except (UnicodeDecodeError, ValueError, TypeError):
            return None, "RAGFLOW_INVALID_RESPONSE", False, None

        if not isinstance(parsed, Mapping):
            return None, "RAGFLOW_INVALID_RESPONSE", False, None
        code = parsed.get("code")
        if type(code) is not int:
            return None, "RAGFLOW_INVALID_RESPONSE", False, None
        if code != 0:
            return None, "RAGFLOW_API_ERROR", False, code

        data = parsed.get("data")
        if not isinstance(data, Mapping):
            return None, "RAGFLOW_INVALID_RESPONSE", False, code
        chunks = data.get("chunks")
        if not isinstance(chunks, list):
            return None, "RAGFLOW_INVALID_RESPONSE", False, code
        if "doc_aggs" in data and data["doc_aggs"] is not None:
            doc_aggs = data["doc_aggs"]
            if not isinstance(doc_aggs, list) and not (
                isinstance(doc_aggs, Mapping) and len(doc_aggs) == 0
            ):
                return None, "RAGFLOW_INVALID_RESPONSE", False, code
        if "total" in data and data["total"] is not None:
            if type(data["total"]) is not int or data["total"] < 0:
                return None, "RAGFLOW_INVALID_RESPONSE", False, code
        return dict(data), None, False, code

    def _verify_chunks(
        self,
        *,
        raw_chunks: Sequence[Any],
        scope: ServerRetrievalScope,
        bound_dataset_ids: frozenset[str],
        bound_mappings: Mapping[tuple[str, str], TrustedSourceMapping],
        post_all_mappings: Sequence[TrustedSourceMapping],
        retrieved_at: datetime,
        verified_at: datetime,
        retrieved_at_iso: str,
        pre_other_tenant_keys: frozenset[tuple[str, str]] = frozenset(),
        pre_other_tenant_doc_ids: frozenset[str] = frozenset(),
        pre_ambiguous_keys: frozenset[tuple[str, str]] = frozenset(),
        pre_index_lag_keys: frozenset[tuple[str, str]] = frozenset(),
        pre_missing_provenance_keys: frozenset[tuple[str, str]] = frozenset(),
    ) -> tuple[
        list[VerifiedCitation],
        list[RejectedChunk],
        list[TrustedSourceMapping],
        bool,
        bool,
        bool,
        bool,
        bool,
    ]:
        (
            same_tenant_by_key,
            other_tenant_keys,
            other_tenant_doc_ids,
            ambiguous_keys,
            _,
        ) = _index_mapping_snapshot(
            post_all_mappings,
            scope,
            prior_other_tenant_keys=pre_other_tenant_keys,
            prior_other_tenant_doc_ids=pre_other_tenant_doc_ids,
            prior_ambiguous_keys=pre_ambiguous_keys,
        )

        tracked_keys = (
            set(bound_mappings)
            | set(pre_index_lag_keys)
            | set(pre_missing_provenance_keys)
        )
        post_eligible_mappings: list[TrustedSourceMapping] = []
        pair_index_lag_keys: set[tuple[str, str]] = set()
        pair_missing_provenance_keys: set[tuple[str, str]] = set()

        for key, items in same_tenant_by_key.items():
            if key in other_tenant_keys or any(
                wire_key in other_tenant_keys
                for item in items
                for wire_key in _mapping_wire_keys(item)
            ):
                other_tenant_keys.add(key)
                continue
            if (
                len(items) > 1
                or key in ambiguous_keys
                or any(
                    wire_key in ambiguous_keys
                    for item in items
                    for wire_key in _mapping_wire_keys(item)
                )
            ):
                ambiguous_keys.add(key)
                continue
            item = items[0]
            reasons, cross_tenant = _mapping_scope_and_governance_reasons(
                item, scope, (retrieved_at, verified_at)
            )
            if reasons or cross_tenant:
                continue

            if key in bound_mappings:
                post_eligible_mappings.append(item)
                drift_reasons = _mapping_pair_drift_reasons(bound_mappings[key], item)
                prov_reasons = item.provenance_mismatch_reasons()
                if (
                    item.is_index_lagging()
                    or any(reason in _INDEX_LAG_REASONS for reason in drift_reasons)
                    or any(reason in _INDEX_LAG_REASONS for reason in prov_reasons)
                ):
                    pair_index_lag_keys.add(key)
                if item.indexed_document is None:
                    pair_missing_provenance_keys.add(key)
            elif key in pre_index_lag_keys:
                pair_index_lag_keys.add(key)
                if item.indexed_document is None:
                    pair_missing_provenance_keys.add(key)
            elif key in pre_missing_provenance_keys:
                pair_missing_provenance_keys.add(key)
                if item.is_index_lagging():
                    pair_index_lag_keys.add(key)

        saw_post_bound_conflict = any(key in other_tenant_keys for key in tracked_keys)
        saw_post_bound_ambiguity = any(
            key in ambiguous_keys and key not in other_tenant_keys
            for key in tracked_keys
        )

        verified: list[VerifiedCitation] = []
        rejected: list[RejectedChunk] = []
        seen_chunk_keys: set[tuple[str, str, str]] = set()
        isolation_breach = False
        saw_index_lag = bool(pair_index_lag_keys)
        saw_missing_provenance = bool(pair_missing_provenance_keys)

        for chunk_index, raw_chunk in enumerate(raw_chunks):
            if not isinstance(raw_chunk, Mapping):
                rejected.append(
                    RejectedChunk(
                        chunk_index=chunk_index,
                        reasons=("INVALID_CHUNK",),
                        isolation_breach=False,
                    )
                )
                continue

            reasons: list[str] = []
            chunk_breach = False

            raw_chunk_id = raw_chunk.get("id")
            chunk_id = raw_chunk_id if _is_non_empty_str(raw_chunk_id) else None
            if chunk_id is None:
                reasons.append("MISSING_CHUNK_ID")

            raw_content = raw_chunk.get("content")
            chunk_text = raw_content if _is_non_empty_str(raw_content) else None
            if chunk_text is None:
                reasons.append("MISSING_CHUNK_CONTENT")

            raw_doc_id = raw_chunk.get("document_id")
            document_id = raw_doc_id if _is_non_empty_str(raw_doc_id) else None
            if document_id is None:
                reasons.append("MISSING_DOCUMENT_ID")

            raw_doc_name = raw_chunk.get("document_keyword")
            if not _is_non_empty_str(raw_doc_name):
                raw_doc_name = raw_chunk.get("document_name")
            document_name = raw_doc_name if _is_non_empty_str(raw_doc_name) else None
            if document_name is None:
                reasons.append("MISSING_DOCUMENT_NAME")

            # Dataset / KB ID validation (RAGFlow v0.23.0 emits dataset_id; kb_id kept for compatibility).
            has_dataset_id = "dataset_id" in raw_chunk and raw_chunk["dataset_id"] is not None
            has_kb_id = "kb_id" in raw_chunk and raw_chunk["kb_id"] is not None
            ds_val = raw_chunk.get("dataset_id") if has_dataset_id else None
            kb_val = raw_chunk.get("kb_id") if has_kb_id else None
            resolved_dataset_id: str | None = None

            if has_dataset_id and not _is_non_empty_str(ds_val):
                reasons.append("INVALID_DATASET_ID")
                chunk_breach = True
            if has_kb_id and not _is_non_empty_str(kb_val):
                reasons.append("INVALID_DATASET_ID")
                chunk_breach = True
            if not has_dataset_id and not has_kb_id:
                reasons.append("MISSING_DATASET_ID")
                chunk_breach = True
            elif has_dataset_id and has_kb_id and ds_val != kb_val:
                reasons.append("INCONSISTENT_DATASET_ID")
                if ds_val not in bound_dataset_ids or kb_val not in bound_dataset_ids:
                    chunk_breach = True
            else:
                resolved_dataset_id = ds_val if has_dataset_id else kb_val
                if resolved_dataset_id not in bound_dataset_ids:
                    reasons.append("CROSS_TENANT_OR_UNBOUND_DATASET")
                    chunk_breach = True

            # Enforce exact pre-read authorized (dataset_id, document) pair boundary.
            if (
                resolved_dataset_id is not None
                and resolved_dataset_id in bound_dataset_ids
                and document_id is not None
                and (resolved_dataset_id, document_id) not in bound_mappings
            ):
                pair_key = (resolved_dataset_id, document_id)
                reasons.append("UNBOUND_DOCUMENT")
                if pair_key in other_tenant_keys or document_id in other_tenant_doc_ids:
                    reasons.append("CROSS_TENANT_DOCUMENT")
                    chunk_breach = True

            # Availability flags (optional in v0.23.0; reject invalid or disabled values if present).
            if "available" in raw_chunk and raw_chunk["available"] is not None:
                if type(raw_chunk["available"]) is not bool:
                    reasons.append("INVALID_AVAILABILITY")
                elif not raw_chunk["available"]:
                    reasons.append("CHUNK_DISABLED")
            if "available_int" in raw_chunk and raw_chunk["available_int"] is not None:
                avail_int = raw_chunk["available_int"]
                if type(avail_int) is not int or avail_int not in (0, 1):
                    reasons.append("INVALID_AVAILABILITY")
                elif avail_int == 0:
                    reasons.append("CHUNK_DISABLED")

            # Scores (finite floats/ints only; reject bools/NaN/Inf).
            similarity, sim_err = _parse_optional_score(raw_chunk.get("similarity"), "similarity")
            term_similarity, term_err = _parse_optional_score(
                raw_chunk.get("term_similarity"), "term_similarity"
            )
            vector_similarity, vec_err = _parse_optional_score(
                raw_chunk.get("vector_similarity"), "vector_similarity"
            )
            for err in (sim_err, term_err, vec_err):
                if err is not None:
                    reasons.append(err)

            # Note: RAGFlow v0.23.0 retrieval chunks do NOT include a metadata dict.
            # Any wire-supplied "metadata" field is ignored and never trusted for provenance.

            # Authoritative post-retrieval mapping lookup & verifiable indexed-version link check.
            mapping: TrustedSourceMapping | None = None
            mapping_eligible = False
            if resolved_dataset_id is not None and document_id is not None:
                key = (resolved_dataset_id, document_id)
                if key in other_tenant_keys:
                    reasons.append("CROSS_TENANT_MAPPING")
                    chunk_breach = True
                elif key in ambiguous_keys:
                    reasons.append("AMBIGUOUS_MAPPING")
                elif key not in same_tenant_by_key:
                    reasons.append("MAPPING_NOT_FOUND")
                    if document_id in other_tenant_doc_ids:
                        reasons.append("CROSS_TENANT_DOCUMENT")
                        chunk_breach = True
                else:
                    mapping = same_tenant_by_key[key][0]
                    map_reasons, map_cross_tenant = _mapping_scope_and_governance_reasons(
                        mapping, scope, (retrieved_at, verified_at)
                    )
                    if map_cross_tenant:
                        chunk_breach = True
                    if map_reasons:
                        reasons.extend(map_reasons)
                    else:
                        mapping_eligible = True

                    prov_reasons = mapping.provenance_mismatch_reasons()
                    if prov_reasons:
                        reasons.extend(prov_reasons)
                        if "CROSS_TENANT_INDEX_PROVENANCE" in prov_reasons:
                            chunk_breach = True

                    indexed_doc = mapping.indexed_document
                    if indexed_doc is not None:
                        if indexed_doc.dataset_id != resolved_dataset_id:
                            reasons.append("INDEX_DATASET_MISMATCH")
                        if indexed_doc.document_id != document_id:
                            reasons.append("INDEX_DOCUMENT_MISMATCH")
                        if document_name is not None and document_name != indexed_doc.document_name:
                            reasons.append("DOCUMENT_NAME_MISMATCH")

                    if mapping.is_index_lagging() or key in pre_index_lag_keys:
                        reasons.append("INDEX_LAG")
                    if (
                        key in pre_missing_provenance_keys
                        and "MISSING_INDEX_PROVENANCE" not in reasons
                    ):
                        reasons.append("MISSING_INDEX_PROVENANCE")

                    # In-flight pre-vs-post version/purpose/receipt drift check on the same (dataset_id, document).
                    if key in bound_mappings:
                        reasons.extend(_mapping_pair_drift_reasons(bound_mappings[key], mapping))

            # Deduplicate identical chunk keys.
            if (
                not reasons
                and resolved_dataset_id is not None
                and document_id is not None
                and chunk_id is not None
            ):
                chunk_key = (resolved_dataset_id, document_id, chunk_id)
                if chunk_key in seen_chunk_keys:
                    reasons.append("DUPLICATE_CHUNK")
                else:
                    seen_chunk_keys.add(chunk_key)

            if chunk_breach:
                isolation_breach = True

            if reasons:
                if (
                    mapping_eligible
                    and not chunk_breach
                    and resolved_dataset_id is not None
                    and document_id is not None
                    and (resolved_dataset_id, document_id) in tracked_keys
                ):
                    if any(reason in _INDEX_LAG_REASONS for reason in reasons):
                        saw_index_lag = True
                    if "MISSING_INDEX_PROVENANCE" in reasons:
                        saw_missing_provenance = True
                rejected.append(
                    RejectedChunk(
                        chunk_index=chunk_index,
                        reasons=tuple(dict.fromkeys(reasons)),
                        isolation_breach=chunk_breach,
                    )
                )
                continue

            assert mapping is not None
            assert mapping.indexed_document is not None
            assert resolved_dataset_id is not None
            assert document_id is not None
            assert chunk_id is not None
            assert chunk_text is not None
            assert document_name is not None

            indexed_doc = mapping.indexed_document
            chunk_hash = sha256(chunk_text.encode("utf-8")).hexdigest()
            evidence_ref = _deterministic_evidence_ref(
                tenant_id=scope.tenant_id,
                dataset_id=resolved_dataset_id,
                document_id=document_id,
                chunk_id=chunk_id,
                revision=indexed_doc.revision,
                source_hash=indexed_doc.source_hash,
                chunk_hash=chunk_hash,
            )
            citation_label = (
                f"{indexed_doc.document_name} ({indexed_doc.source_revision}) #{chunk_id}"
            )
            verified.append(
                VerifiedCitation(
                    mapping=mapping,
                    chunk_id=chunk_id,
                    chunk_text=chunk_text,
                    chunk_hash=chunk_hash,
                    citation_label=citation_label,
                    dataset_id=resolved_dataset_id,
                    document_id=document_id,
                    document_name=indexed_doc.document_name,
                    source_uri=indexed_doc.source_uri,
                    source_hash=indexed_doc.source_hash,
                    source_revision=indexed_doc.source_revision,
                    revision=indexed_doc.revision,
                    evidence_ref=evidence_ref,
                    retrieved_at=retrieved_at_iso,
                    similarity=similarity,
                    term_similarity=term_similarity,
                    vector_similarity=vector_similarity,
                )
            )

        return (
            verified,
            rejected,
            post_eligible_mappings,
            isolation_breach,
            saw_index_lag,
            saw_missing_provenance,
            saw_post_bound_conflict,
            saw_post_bound_ambiguity,
        )

    def retrieve(
        self,
        scope: ServerRetrievalScope,
        query: str | Mapping[str, Any],
        *,
        options: RetrievalOptions | None = None,
        request_overrides: Mapping[str, Any] | None = None,
        deadline: float | None = None,
    ) -> RetrievalOutcome:
        """以服務端綁定範圍執行 ``POST /api/v1/retrieval``，並在回傳後重讀映射逐筆驗證。

        ``deadline`` 是服務端給定的 ``time.monotonic()`` 截止點，只會縮短設定的逾時。
        截止點不影響回傳後的核對，回應已收到時仍完整執行。
        """
        # 1. Four-dimension capability gate before any validation/mapping/IO.
        self.ensure_capability(CAPABILITY_KNOWLEDGE_SEARCH, SideEffect.READ)

        # 2. Server scope, audience & live-source boundary enforcement.
        if not isinstance(scope, ServerRetrievalScope):
            raise ValueError("scope must be a ServerRetrievalScope instance")
        if scope.actor_role == "TRAVELER" and scope.visibility != "traveler_visible":
            raise ScopeAuthorizationError(
                f"actor role 'TRAVELER' cannot query visibility {scope.visibility!r}"
            )
        if scope.predicate is not None and scope.predicate in LIVE:
            raise LiveSourceBoundaryError(
                f"live predicate {scope.predicate!r} must be queried from its designated source API"
            )

        # 3. Validate query and reject caller dataset/filter/tenant overrides before IO.
        question_text = self._validate_query_and_overrides(query, request_overrides)
        opts = options if options is not None else self._default_options
        if not isinstance(opts, RetrievalOptions):
            raise ValueError("options must be a RetrievalOptions instance")
        if deadline is not None:
            deadline = _require_finite_number(deadline, "deadline")

        # 4. Pre-retrieval authoritative mapping read (Call #1).
        pre_now = _now_utc(self._clock)
        pre_now_iso = _format_timestamp(pre_now)
        pre_mappings = tuple(self._mapping_store.list_mappings(scope))

        (
            pre_grouped,
            pre_other_tenant_keys,
            pre_other_tenant_doc_ids,
            pre_ambiguous_keys,
            saw_pre_cross_tenant_conflict,
        ) = _index_mapping_snapshot(pre_mappings, scope)

        bound_mappings: dict[tuple[str, str], TrustedSourceMapping] = {}
        pre_index_lag_keys: set[tuple[str, str]] = set()
        pre_missing_provenance_keys: set[tuple[str, str]] = set()
        for key, items in pre_grouped.items():
            if key in pre_other_tenant_keys or any(
                wire_key in pre_other_tenant_keys
                for item in items
                for wire_key in _mapping_wire_keys(item)
            ):
                saw_pre_cross_tenant_conflict = True
                pre_other_tenant_keys.add(key)
                continue
            if (
                len(items) != 1
                or key in pre_ambiguous_keys
                or any(
                    wire_key in pre_ambiguous_keys
                    for item in items
                    for wire_key in _mapping_wire_keys(item)
                )
            ):
                pre_ambiguous_keys.add(key)
                continue
            item = items[0]
            reasons, cross_tenant = _mapping_scope_and_governance_reasons(item, scope, (pre_now,))
            if not reasons and not cross_tenant:
                if item.is_index_lagging():
                    pre_index_lag_keys.add(key)
                    continue
                if item.indexed_document is None:
                    pre_missing_provenance_keys.add(key)
                    continue
                bound_mappings[key] = item

        dataset_ids = tuple(sorted({ds for ds, _ in bound_mappings}))
        document_ids = tuple(sorted({doc for _, doc in bound_mappings}))

        if not bound_mappings:
            pre_retryable = False
            if saw_pre_cross_tenant_conflict:
                pre_status = "UNKNOWN"
                pre_reason_code = "CROSS_TENANT_KEY_CONFLICT"
                pre_isolation_breach = True
            elif pre_ambiguous_keys:
                pre_status = "UNKNOWN"
                pre_reason_code = "AMBIGUOUS_MAPPING"
                pre_isolation_breach = False
            elif pre_index_lag_keys:
                pre_status = "UNKNOWN"
                pre_reason_code = "INDEX_LAG"
                pre_retryable = True
                pre_isolation_breach = False
            elif pre_missing_provenance_keys:
                pre_status = "UNKNOWN"
                pre_reason_code = "MISSING_INDEX_PROVENANCE"
                pre_isolation_breach = False
            else:
                pre_status = "NO_ANSWER"
                pre_reason_code = "NO_ELIGIBLE_DATASETS"
                pre_isolation_breach = False
            return self._finalize_outcome(
                scope=scope,
                status=pre_status,
                reason_code=pre_reason_code,
                verified_citations=(),
                rejected_chunks=(),
                eligible_mappings=(),
                verified_at_iso=pre_now_iso,
                retryable=pre_retryable,
                isolation_breach=pre_isolation_breach,
                request_dataset_ids=(),
                request_document_ids=(),
                http_status=None,
                ragflow_code=None,
                latency_ms=None,
            )

        # 5. Build POST /api/v1/retrieval payload & call injectable transport.
        api_key = _require_non_empty_str(self._config.api_key_provider(), "api_key")
        body: dict[str, Any] = {
            "question": question_text,
            "dataset_ids": list(dataset_ids),
            "document_ids": list(document_ids),
            "page": opts.page,
            "page_size": opts.page_size,
            "similarity_threshold": opts.similarity_threshold,
            "vector_similarity_weight": opts.vector_similarity_weight,
            "keywords_similarity_weight": round(1.0 - opts.vector_similarity_weight, 6),
            "top_k": opts.top_k,
            "knn_top_k": opts.top_k,
            "keyword": opts.keyword,
            "highlight": opts.highlight,
            "include_knowledge_compilation": False,
            "metadata_condition": _build_metadata_condition(scope),
        }
        if opts.rerank_id is not None:
            body["rerank_id"] = opts.rerank_id
        if opts.cross_languages:
            body["cross_languages"] = list(opts.cross_languages)

        # 授權與來源讀取都已計入。剩餘時間在送出前才計算，用完就不送出。
        timeout_seconds = self._config.timeout_seconds
        if deadline is not None:
            timeout_seconds = min(timeout_seconds, deadline - time.monotonic())
        if timeout_seconds <= 0:
            return self._finalize_outcome(
                scope=scope,
                status="UNKNOWN",
                reason_code="DEADLINE_EXHAUSTED",
                verified_citations=(),
                rejected_chunks=(),
                eligible_mappings=(),
                verified_at_iso=_format_timestamp(_now_utc(self._clock)),
                retryable=True,
                isolation_breach=False,
                request_dataset_ids=(),
                request_document_ids=(),
                http_status=None,
                ragflow_code=None,
                latency_ms=None,
            )

        request = RagflowHttpRequest(
            method="POST",
            url=f"{self._config.base_url}{RAGFLOW_RETRIEVAL_PATH}",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            body=body,
            timeout_seconds=timeout_seconds,
        )

        started = time.monotonic()
        http_status: int | None = None
        try:
            response = self._transport.send(request)
        except TimeoutError:
            latency_ms = round((time.monotonic() - started) * 1000.0, 3)
            now_iso = _format_timestamp(_now_utc(self._clock))
            return self._finalize_outcome(
                scope=scope,
                status="UNKNOWN",
                reason_code="RAGFLOW_TIMEOUT",
                verified_citations=(),
                rejected_chunks=(),
                eligible_mappings=(),
                verified_at_iso=now_iso,
                retryable=True,
                isolation_breach=False,
                request_dataset_ids=dataset_ids,
                request_document_ids=document_ids,
                http_status=None,
                ragflow_code=None,
                latency_ms=latency_ms,
            )
        except OSError:
            latency_ms = round((time.monotonic() - started) * 1000.0, 3)
            now_iso = _format_timestamp(_now_utc(self._clock))
            return self._finalize_outcome(
                scope=scope,
                status="UNKNOWN",
                reason_code="RAGFLOW_TRANSPORT_ERROR",
                verified_citations=(),
                rejected_chunks=(),
                eligible_mappings=(),
                verified_at_iso=now_iso,
                retryable=True,
                isolation_breach=False,
                request_dataset_ids=dataset_ids,
                request_document_ids=document_ids,
                http_status=None,
                ragflow_code=None,
                latency_ms=latency_ms,
            )

        latency_ms = round((time.monotonic() - started) * 1000.0, 3)
        if not isinstance(response, RagflowHttpResponse):
            now_iso = _format_timestamp(_now_utc(self._clock))
            return self._finalize_outcome(
                scope=scope,
                status="UNKNOWN",
                reason_code="RAGFLOW_INVALID_RESPONSE",
                verified_citations=(),
                rejected_chunks=(),
                eligible_mappings=(),
                verified_at_iso=now_iso,
                retryable=False,
                isolation_breach=False,
                request_dataset_ids=dataset_ids,
                request_document_ids=document_ids,
                http_status=None,
                ragflow_code=None,
                latency_ms=latency_ms,
            )

        http_status = response.status_code if type(response.status_code) is int else None
        data, err_code, retryable, ragflow_code = self._parse_response_payload(response)
        if err_code is not None or data is None:
            now_iso = _format_timestamp(_now_utc(self._clock))
            return self._finalize_outcome(
                scope=scope,
                status="UNKNOWN",
                reason_code=err_code or "RAGFLOW_INVALID_RESPONSE",
                verified_citations=(),
                rejected_chunks=(),
                eligible_mappings=(),
                verified_at_iso=now_iso,
                retryable=retryable,
                isolation_breach=False,
                request_dataset_ids=dataset_ids,
                request_document_ids=document_ids,
                http_status=http_status,
                ragflow_code=ragflow_code,
                latency_ms=latency_ms,
            )

        # 6. Post-retrieval authoritative mapping re-read (Call #2).
        retrieved_at = _now_utc(self._clock)
        retrieved_at_iso = _format_timestamp(retrieved_at)
        post_all_mappings = tuple(self._mapping_store.list_mappings(scope))
        for mapping in post_all_mappings:
            if not isinstance(mapping, TrustedSourceMapping):
                raise ValueError("mapping_store must return TrustedSourceMapping instances")
        verified_at = _now_utc(self._clock)
        if retrieved_at > verified_at:
            raise ValueError("clock moved backwards between retrieval and verification")
        verified_at_iso = _format_timestamp(verified_at)

        # 7. Per-chunk provenance, scope, revocation & isolation verification.
        (
            verified,
            rejected,
            post_eligible_mappings,
            isolation_breach,
            saw_index_lag,
            saw_missing_provenance,
            saw_post_bound_conflict,
            saw_post_bound_ambiguity,
        ) = self._verify_chunks(
            raw_chunks=data["chunks"],
            scope=scope,
            bound_dataset_ids=frozenset(dataset_ids),
            bound_mappings=bound_mappings,
            post_all_mappings=post_all_mappings,
            retrieved_at=retrieved_at,
            verified_at=verified_at,
            retrieved_at_iso=retrieved_at_iso,
            pre_other_tenant_keys=frozenset(pre_other_tenant_keys),
            pre_other_tenant_doc_ids=frozenset(pre_other_tenant_doc_ids),
            pre_ambiguous_keys=frozenset(pre_ambiguous_keys),
            pre_index_lag_keys=frozenset(pre_index_lag_keys),
            pre_missing_provenance_keys=frozenset(pre_missing_provenance_keys),
        )

        # 8. Assemble outcome & unconditionally pass thread_scope.check_knowledge.
        if isolation_breach:
            status = "UNKNOWN"
            reason_code = "CROSS_TENANT_BREACH"
            retryable = False
            verified = []
        elif verified:
            status = "FOUND"
            reason_code = "OK"
            retryable = False
        elif saw_post_bound_conflict:
            status = "UNKNOWN"
            reason_code = "CROSS_TENANT_KEY_CONFLICT"
            retryable = False
            isolation_breach = True
        elif saw_post_bound_ambiguity:
            status = "UNKNOWN"
            reason_code = "AMBIGUOUS_MAPPING"
            retryable = False
        elif saw_index_lag or any(m.is_index_lagging() for m in post_eligible_mappings):
            status = "UNKNOWN"
            reason_code = "INDEX_LAG"
            retryable = True
        elif saw_missing_provenance:
            status = "UNKNOWN"
            reason_code = "MISSING_INDEX_PROVENANCE"
            retryable = False
        else:
            status = "NO_ANSWER"
            reason_code = "ALL_CITATIONS_REJECTED" if rejected else "NO_MATCHES"
            retryable = False

        return self._finalize_outcome(
            scope=scope,
            status=status,
            reason_code=reason_code,
            verified_citations=verified,
            rejected_chunks=rejected,
            eligible_mappings=post_eligible_mappings,
            verified_at_iso=verified_at_iso,
            retryable=retryable,
            isolation_breach=isolation_breach,
            request_dataset_ids=dataset_ids,
            request_document_ids=document_ids,
            http_status=http_status,
            ragflow_code=ragflow_code,
            latency_ms=latency_ms,
        )
