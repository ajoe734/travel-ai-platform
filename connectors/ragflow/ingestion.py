"""RAGFlow v1.1.0 租戶隔離文件同步與生命週期管理連接器（僅使用標準函式庫與既有 Connector 契約）。

對應 ``RAG-ENGINE-01``（``[dataset_isolation]``、UCV-09、ADR 0008）：
- ``POST /api/v1/datasets``（``parse_type: 1``，不使用 1.x 已拒收之建立期 ``chunk_method``）
- ``GET /api/v1/datasets?name={name}``（建立回應遺失後依完整名稱唯讀查詢）
- ``POST /api/v1/datasets/{dataset_id}/documents``（``type=local`` multipart / ``type=web`` 防 SSRF）
- ``PATCH /api/v1/datasets/{dataset_id}/documents/{document_id}``（``meta_fields``、``enabled``）
- ``GET /api/v1/datasets/{dataset_id}/documents?id={document_id}``（索引狀態輪詢）
- ``DELETE /api/v1/datasets/{dataset_id}/documents``（撤回刪除傳播）
- ``POST /api/v1/datasets/{dataset_id}/chunks`` / ``DELETE /api/v1/datasets/{dataset_id}/chunks``
- ``GET /api/v1/system/healthz``

本模組不實作任何分段、embedding、向量索引或 reranker；外部逾時／5xx 一律回傳
明確 ``UNKNOWN`` 結果而不冒稱成功。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from http import client as http_client
import ipaddress
import json
import math
import re
from typing import Any, Protocol
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID, uuid4

from connectors.base import Connector
from connectors.ragflow.pin import (
    EnginePinManifest,
    RAGFLOW_V1_1_0_PIN,
    normalize_ragflow_base_url,
)
from connectors.ragflow.request_limits import open_with_limit
from connectors.types import (
    AuthorizationState,
    CapabilityDescriptor,
    ConnectorMode,
    MerchantConsentState,
    OperationalAvailability,
    SideEffect,
    SupportLevel,
)

CAPABILITY_KNOWLEDGE_SYNC = "knowledge.sync"
SUPPORTED_ISOLATION_MODES = frozenset({"DEDICATED_DATASET", "DEDICATED_INSTANCE"})
SUPPORTED_PARSER_IDS = frozenset(
    {
        "general",
        "qa",
        "manual",
        "table",
        "paper",
        "book",
        "laws",
        "presentation",
        "picture",
        "one",
        "audio",
        "email",
    }
)
RAGFLOW_V1_1_0_INGESTION_STATUSES = frozenset(
    {
        "UNSTART",
        "CREATED",
        "SCHEDULED",
        "RUNNING",
        "STOPPING",
        "STOPPED",
        "COMPLETED",
        "FAILED",
    }
)
_LEGACY_RUN_TO_INGESTION_STATUS: dict[str, str] = {
    **{status: status for status in RAGFLOW_V1_1_0_INGESTION_STATUSES},
    "DONE": "COMPLETED",
    "0": "UNSTART",
    "1": "RUNNING",
    "2": "STOPPED",
    "3": "COMPLETED",
    "4": "FAILED",
    "CANCEL": "STOPPED",
    "FAIL": "FAILED",
}
_INGESTION_STATUS_TO_INDEX_STATE: dict[str, str] = {
    "COMPLETED": "INDEXED",
    "UNSTART": "PENDING",
    "CREATED": "PENDING",
    "SCHEDULED": "PENDING",
    "RUNNING": "PENDING",
    "STOPPING": "LAGGING",
    "STOPPED": "LAGGING",
    "FAILED": "FAILED",
}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
# v1.1.0 接受的單頁上限（internal/common/pagination.go 的 MaxPageSize）。
_DATASET_PAGE_SIZE = 100


@dataclass(frozen=True)
class NormalizedIngestionStatus:
    """RAGFlow v1.1.0 ``docs[].ingestion_status`` 與舊版 ``run`` 正規化結果。"""

    ingestion_status: str  # RAGFLOW_V1_1_0_INGESTION_STATUSES | "UNKNOWN"
    index_state: str  # "INDEXED" | "PENDING" | "LAGGING" | "FAILED"
    raw_status: str
    status_source: str  # "ingestion_status" | "run" | "missing"


def normalize_ingestion_status_value(
    value: Any,
    *,
    allow_legacy_aliases: bool = True,
) -> NormalizedIngestionStatus:
    """正規化單一狀態值；未知、空值或非預期型別一律對應 ``UNKNOWN``／``LAGGING``。"""
    if value is None:
        return NormalizedIngestionStatus("UNKNOWN", "LAGGING", "", "missing")
    source = "run" if allow_legacy_aliases else "ingestion_status"
    if allow_legacy_aliases:
        if type(value) is int:
            token = str(value)
        elif isinstance(value, str):
            token = value.strip().upper()
            if not token:
                return NormalizedIngestionStatus("UNKNOWN", "LAGGING", "", "missing")
        else:
            return NormalizedIngestionStatus("UNKNOWN", "LAGGING", "", source)
        canonical = _LEGACY_RUN_TO_INGESTION_STATUS.get(token)
        if canonical is None:
            return NormalizedIngestionStatus("UNKNOWN", "LAGGING", token, source)
        return NormalizedIngestionStatus(
            canonical, _INGESTION_STATUS_TO_INDEX_STATE[canonical], token, source
        )
    if not isinstance(value, str):
        return NormalizedIngestionStatus("UNKNOWN", "LAGGING", "", source)
    token = value.strip().upper()
    if token not in RAGFLOW_V1_1_0_INGESTION_STATUSES:
        return NormalizedIngestionStatus("UNKNOWN", "LAGGING", token, source)
    return NormalizedIngestionStatus(
        token, _INGESTION_STATUS_TO_INDEX_STATE[token], token, source
    )


def normalize_document_ingestion_status(doc: Mapping[str, Any]) -> NormalizedIngestionStatus:
    """依 v1.1.0 權威順序正規化文件狀態：``ingestion_status`` 優先於舊版 ``run``。

    一旦 ``ingestion_status`` 鍵存在且非 ``None``（即使為空字串、未知值或錯誤型別），
    絕不回退至 ``run``，防止過期或衝突的 ``run="DONE"`` 誤判完成。
    亦不採信原始回傳中的任何 ``status_source`` 欄位。
    """
    if "ingestion_status" in doc and doc.get("ingestion_status") is not None:
        return normalize_ingestion_status_value(
            doc.get("ingestion_status"), allow_legacy_aliases=False
        )
    if "run" in doc and doc.get("run") is not None:
        norm = normalize_ingestion_status_value(doc.get("run"), allow_legacy_aliases=True)
        if norm.status_source == "missing":
            return NormalizedIngestionStatus("UNKNOWN", "LAGGING", "", "run")
        return norm
    return NormalizedIngestionStatus("UNKNOWN", "LAGGING", "", "missing")


class RagflowIngestionError(RuntimeError):
    """RAGFlow 文件同步與生命週期操作錯誤。"""


class UnsafeSourceUrlError(ValueError, RagflowIngestionError):
    """來源 URL 違反 SSRF／安全協議白名單。"""


class UnverifiedWebSnapshotError(ValueError, RagflowIngestionError):
    """網頁來源缺少與 ``source_hash`` 一致之已驗證快照內容。"""


def _require_non_empty(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必須為非空字串")
    return value.strip()


def _require_full_embedding_model(value: Any) -> str:
    """要求引擎清單顯示的完整模型名稱：``模型@實例@供應商``，內建模型為 ``模型@Builtin``。

    ``v1.1.0`` 建立時也接受省略實例的名稱，但會改用 ``default`` 實例，清單則一律顯示實例，
    建立後便無法以原名稱確認。名稱由右側切分，因為模型名稱可含斜線與 ``@``。
    """
    name = _require_non_empty(value, "embedding_model")
    parts = name.rsplit("@", 2)
    if not all(part and part == part.strip() for part in parts) or not (
        len(parts) == 3 or (len(parts) == 2 and parts[1].lower() == "builtin")
    ):
        raise ValueError("embedding_model 必須為完整名稱 模型@實例@供應商；內建模型為 模型@Builtin")
    return name


def _require_uuid(value: Any, field: str) -> str:
    raw = _require_non_empty(value, field)
    parsed = UUID(raw)
    if str(parsed) != raw.lower():
        raise ValueError(f"{field} 必須為標準 UUID")
    return str(parsed)


def _validate_base_url(url: Any) -> str:
    return normalize_ragflow_base_url(url)


def validate_external_web_url(url: Any) -> str:
    """驗證 ``type=web`` 來源 URL，阻擋內網、loopback、link-local 與 metadata 位址。"""
    raw = _require_non_empty(url, "web_url")
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UnsafeSourceUrlError("web_url 僅允許 http 或 https")
    if parsed.username or parsed.password:
        raise UnsafeSourceUrlError("web_url 不得內嵌認證資訊")
    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "metadata.google.internal", "metadata.goog") or host.endswith(".local"):
        raise UnsafeSourceUrlError(f"拒絕存取本地或內部主機: {host}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return raw
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise UnsafeSourceUrlError(f"拒絕存取非公網 IP 位址: {host}")
    return raw


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"JSON 不得含非有限數值: {token}")


def build_remote_document_name(document_name: str, operation_key: str) -> str:
    """產生綁定穩定 ``operation_key`` 之遠端檔名（保留副檔名供 RAGFlow 解析器識別）。"""
    clean_name = _require_non_empty(document_name, "document_name")
    clean_op_key = _require_non_empty(operation_key, "operation_key")
    safe_name = (
        clean_name.replace("\\", "_")
        .replace("/", "_")
        .replace('"', "_")
        .replace("\r", "")
        .replace("\n", "")
        .strip()
    )
    if not safe_name:
        raise ValueError("document_name 不可為空")
    op_tag = sha256(clean_op_key.encode("utf-8")).hexdigest()[:24]
    dot_idx = safe_name.rfind(".")
    if 0 < dot_idx < len(safe_name) - 1:
        candidate_ext = safe_name[dot_idx:]
        if len(candidate_ext) <= 16 and not any(ch.isspace() for ch in candidate_ext):
            stem = safe_name[:dot_idx]
            ext = candidate_ext
        else:
            stem = safe_name
            ext = ""
    else:
        stem = safe_name
        ext = ""
    if len(stem) > 80:
        stem = stem[:80]
    return f"{stem}__op-{op_tag}{ext}"


def _encode_multipart_file(filename: str, content: bytes, content_type: str = "application/octet-stream") -> tuple[bytes, str]:
    safe_name = filename.replace("\\", "_").replace("/", "_").replace('"', "_").replace("\r", "").replace("\n", "")
    if not safe_name:
        raise ValueError("document_name 不可為空")
    boundary = f"----TravelRagflow{uuid4().hex}"
    body = b"".join(
        [
            f"--{boundary}\r\n".encode("ascii"),
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'.encode("utf-8"),
            f"Content-Type: {content_type}\r\n\r\n".encode("ascii"),
            content,
            f"\r\n--{boundary}--\r\n".encode("ascii"),
        ]
    )
    return body, f"multipart/form-data; boundary={boundary}"


def default_sync_capability(
    *,
    authorization_state: AuthorizationState = AuthorizationState.ACTIVE,
    merchant_consent: MerchantConsentState = MerchantConsentState.GRANTED,
    operational_availability: OperationalAvailability = OperationalAvailability.AVAILABLE,
    mode: ConnectorMode = ConnectorMode.SYNC,
) -> CapabilityDescriptor:
    return CapabilityDescriptor(
        capability_key=CAPABILITY_KNOWLEDGE_SYNC,
        support=SupportLevel.SUPPORTED,
        authorization_state=authorization_state,
        merchant_consent=merchant_consent,
        operational_availability=operational_availability,
        mode=mode,
        inventory_model="KNOWLEDGE_INDEX",
        side_effect=SideEffect.WRITE,
        restrictions=("RAGFlow v1.1.0 tenant-isolated dataset/document sync API",),
    )


@dataclass(frozen=True)
class SyncHttpRequest:
    method: str
    url: str
    headers: Mapping[str, str]
    body: bytes | None
    timeout_seconds: float


@dataclass(frozen=True)
class SyncHttpResponse:
    status_code: int
    body: bytes
    headers: Mapping[str, str] = ()  # type: ignore[assignment]


class SyncHttpTransport(Protocol):
    def send(self, request: SyncHttpRequest) -> SyncHttpResponse: ...


class UrllibSyncTransport:
    """預設標準函式庫 HTTP 傳輸（供真實連線使用；測試可注入假傳輸）。

    ``timeout_seconds`` 限制整次請求，任何階段逾時都拋出 ``TimeoutError``。
    """

    def send(self, request: SyncHttpRequest) -> SyncHttpResponse:
        req = urllib_request.Request(
            request.url,
            data=request.body,
            headers=dict(request.headers),
            method=request.method,
        )
        try:
            try:
                resp = open_with_limit(req, request.timeout_seconds)
            except urllib_error.HTTPError as exc:
                resp = exc
            with resp:
                return SyncHttpResponse(
                    status_code=int(resp.getcode()),
                    body=resp.read(),
                    headers={k.lower(): v for k, v in resp.headers.items()},
                )
        except urllib_error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise TimeoutError("RAGFlow request timed out") from exc
            raise
        except http_client.HTTPException as exc:
            # 回應中途斷線或格式無效時遠端可能已生效。轉成 OSError 子類別，由呼叫端回 UNKNOWN。
            raise ConnectionError("RAGFlow transport error") from exc


@dataclass(frozen=True)
class TenantInstanceBoundary:
    """單一租戶與 RAGFlow 實例／資料集之可信伺服器邊界。

    ``upload_timeout_seconds`` 只用於 ``upload_document``，其他操作使用 ``timeout_seconds``。
    """

    tenant_id: str
    instance_id: str
    dataset_id: str
    base_url: str
    api_key: str
    credential_ref: str
    isolation_mode: str = "DEDICATED_DATASET"
    timeout_seconds: float = 10.0
    upload_timeout_seconds: float = 120.0
    engine_pin: EnginePinManifest = RAGFLOW_V1_1_0_PIN

    def __post_init__(self) -> None:
        object.__setattr__(self, "tenant_id", _require_uuid(self.tenant_id, "tenant_id"))
        object.__setattr__(self, "instance_id", _require_non_empty(self.instance_id, "instance_id"))
        object.__setattr__(self, "dataset_id", _require_non_empty(self.dataset_id, "dataset_id"))
        object.__setattr__(self, "base_url", _validate_base_url(self.base_url))
        object.__setattr__(self, "api_key", _require_non_empty(self.api_key, "api_key"))
        object.__setattr__(self, "credential_ref", _require_non_empty(self.credential_ref, "credential_ref"))
        if self.isolation_mode not in SUPPORTED_ISOLATION_MODES:
            raise ValueError(f"不支援的 isolation_mode: {self.isolation_mode}")
        for field in ("timeout_seconds", "upload_timeout_seconds"):
            seconds = getattr(self, field)
            if (
                not isinstance(seconds, (int, float))
                or isinstance(seconds, bool)
                or not math.isfinite(seconds)
                or seconds <= 0
            ):
                raise ValueError(f"{field} 必須為正有限數")
            object.__setattr__(self, field, float(seconds))

    def __repr__(self) -> str:
        return (
            f"TenantInstanceBoundary(tenant_id={self.tenant_id!r}, instance_id={self.instance_id!r}, "
            f"dataset_id={self.dataset_id!r}, base_url={self.base_url!r}, "
            f"credential_ref={self.credential_ref!r}, isolation_mode={self.isolation_mode!r}, "
            f"api_key='***REDACTED***', release={self.engine_pin.release!r})"
        )


@dataclass(frozen=True)
class DocumentPayload:
    """上傳至 RAGFlow 的單一來源文件負載（local 檔案或經 SSRF 檢查之 web URL）。"""

    document_name: str
    source_uri: str
    source_hash: str
    mode: str = "local"
    content_bytes: bytes | None = None
    content_type: str = "application/octet-stream"
    web_url: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "document_name", _require_non_empty(self.document_name, "document_name"))
        object.__setattr__(self, "source_uri", _require_non_empty(self.source_uri, "source_uri"))
        if not isinstance(self.source_hash, str) or not _SHA256_RE.fullmatch(self.source_hash):
            raise ValueError("source_hash 必須為 64 碼小寫 SHA-256")
        if self.mode == "local":
            if self.web_url is not None:
                raise ValueError("local 模式不得指定 web_url")
            if not isinstance(self.content_bytes, (bytes, bytearray)) or not self.content_bytes:
                raise ValueError("local 模式必須提供非空 content_bytes")
            actual = sha256(bytes(self.content_bytes)).hexdigest()
            if actual != self.source_hash:
                raise ValueError("content_bytes 與 source_hash 不一致")
            object.__setattr__(self, "content_bytes", bytes(self.content_bytes))
        elif self.mode == "web":
            clean_url = validate_external_web_url(self.web_url)
            if self.source_uri != clean_url:
                raise ValueError("web 模式之 source_uri 必須與 web_url 完全一致")
            object.__setattr__(self, "web_url", clean_url)
            if self.content_bytes is not None:
                if not isinstance(self.content_bytes, (bytes, bytearray)) or not self.content_bytes:
                    raise ValueError("web 模式快照 content_bytes 必須為非空位元組")
                actual = sha256(bytes(self.content_bytes)).hexdigest()
                if actual != self.source_hash:
                    raise ValueError("web 模式快照 content_bytes 與 source_hash 不一致")
                object.__setattr__(self, "content_bytes", bytes(self.content_bytes))
        else:
            raise ValueError(f"不支援的 upload mode: {self.mode}")

    @property
    def snapshot_verified(self) -> bool:
        return self.content_bytes is not None

    @property
    def content_size(self) -> int | None:
        return len(self.content_bytes) if self.content_bytes is not None else None

    @property
    def effective_source_uri(self) -> str:
        if self.mode == "web" and self.web_url is not None:
            return self.web_url
        return self.source_uri


@dataclass(frozen=True)
class SyncOperationResult:
    """同步／狀態查詢／刪除操作之結構化結果（絕不將 UNKNOWN 誤報為成功）。"""

    status: str  # "SUCCEEDED" | "FAILED" | "UNKNOWN"
    reason: str
    retryable: bool
    data: Mapping[str, Any] = ()  # type: ignore[assignment]
    http_status: int | None = None

    def __post_init__(self) -> None:
        if self.status not in ("SUCCEEDED", "FAILED", "UNKNOWN"):
            raise ValueError(f"不支援的 status: {self.status}")
        object.__setattr__(self, "data", dict(self.data) if isinstance(self.data, Mapping) else {})


@dataclass(frozen=True)
class DeletePropagationReceipt:
    """撤回刪除傳播回執，區分已停用且刪除與僅停用／刪除未知。"""

    status: str  # "DISABLED_AND_DELETED" | "DISABLED_DELETE_FAILED" | "FAILED"
    dataset_id: str
    document_ids: tuple[str, ...]
    disabled_document_ids: tuple[str, ...]
    deleted: bool
    reason: str
    receipt_ref: str
    retryable: bool


class RagflowIngestionConnector(Connector):
    """對齊 RAGFlow ``v1.1.0`` REST API v1 的租戶隔離文件同步連接器。"""

    def __init__(
        self,
        boundary: TenantInstanceBoundary,
        *,
        transport: SyncHttpTransport | None = None,
        capability: CapabilityDescriptor | None = None,
    ) -> None:
        self._boundary = boundary
        self._transport: SyncHttpTransport = transport or UrllibSyncTransport()
        self._capability = capability or default_sync_capability()
        super().__init__({self._capability.capability_key: self._capability})

    @property
    def boundary(self) -> TenantInstanceBoundary:
        return self._boundary

    def __repr__(self) -> str:
        return f"RagflowIngestionConnector(boundary={self._boundary!r})"

    def _assert_dataset_allowed(self, dataset_id: str) -> str:
        ds = _require_non_empty(dataset_id, "dataset_id")
        if ds != self._boundary.dataset_id:
            raise PermissionError("dataset_id 與伺服器租戶邊界不符")
        return ds

    def _require_sync_capability(self) -> None:
        self.ensure_capability(CAPABILITY_KNOWLEDGE_SYNC, SideEffect.WRITE)

    def _send_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
        extra_headers: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> SyncOperationResult:
        headers = {"Authorization": f"Bearer {self._boundary.api_key}"}
        if extra_headers:
            for key, value in extra_headers.items():
                if not isinstance(key, str) or key.lower() == "authorization":
                    raise ValueError("不得覆寫 Authorization 標頭")
                headers[key] = str(value)
        body: bytes | None = raw_body
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = content_type
        elif raw_body is not None:
            headers["Content-Type"] = content_type
        req = SyncHttpRequest(
            method=method,
            url=f"{self._boundary.base_url}{path}",
            headers=headers,
            body=body,
            timeout_seconds=self._boundary.timeout_seconds if timeout_seconds is None else timeout_seconds,
        )
        try:
            resp = self._transport.send(req)
        except TimeoutError:
            return SyncOperationResult("UNKNOWN", "TIMEOUT", True)
        except OSError:
            return SyncOperationResult("UNKNOWN", "TRANSPORT_ERROR", True)
        if type(resp.status_code) is not int:
            return SyncOperationResult("UNKNOWN", "INVALID_HTTP_STATUS", True)
        if resp.status_code >= 500 or resp.status_code in (408, 429):
            return SyncOperationResult("UNKNOWN", f"HTTP_{resp.status_code}", True, http_status=resp.status_code)
        if 400 <= resp.status_code < 500:
            return SyncOperationResult("FAILED", f"HTTP_{resp.status_code}", False, http_status=resp.status_code)
        if not (200 <= resp.status_code < 300):
            return SyncOperationResult("UNKNOWN", f"HTTP_{resp.status_code}", True, http_status=resp.status_code)
        if not isinstance(resp.body, (bytes, bytearray)) or not resp.body:
            return SyncOperationResult("UNKNOWN", "EMPTY_RESPONSE", True, http_status=resp.status_code)
        try:
            payload = json.loads(resp.body.decode("utf-8"), parse_constant=_reject_non_finite)
        except (UnicodeDecodeError, ValueError):
            return SyncOperationResult("UNKNOWN", "INVALID_JSON", True, http_status=resp.status_code)
        if not isinstance(payload, Mapping):
            return SyncOperationResult("UNKNOWN", "INVALID_ENVELOPE", True, http_status=resp.status_code)
        if "code" not in payload:
            return SyncOperationResult("UNKNOWN", "MISSING_CODE", True, http_status=resp.status_code)
        code = payload["code"]
        if type(code) is not int:
            return SyncOperationResult("UNKNOWN", "INVALID_CODE_TYPE", True, http_status=resp.status_code)
        if code != 0:
            raw_msg = payload.get("message")
            msg = raw_msg.strip() if isinstance(raw_msg, str) and raw_msg.strip() else f"RAGFLOW_CODE_{code}"
            return SyncOperationResult("FAILED", msg, False, http_status=resp.status_code)
        data = payload.get("data")
        return SyncOperationResult(
            "SUCCEEDED",
            "OK",
            False,
            data={"raw_data": data},
            http_status=resp.status_code,
        )

    def create_dataset(
        self,
        name: str,
        *,
        embedding_model: str,
        parser_id: str = "general",
        language: str = "Chinese",
        permission: str = "me",
    ) -> SyncOperationResult:
        self._require_sync_capability()
        clean_name = _require_non_empty(name, "name")
        clean_model = _require_full_embedding_model(embedding_model)
        if parser_id not in SUPPORTED_PARSER_IDS:
            raise ValueError(f"不支援的 parser_id: {parser_id}")
        if permission not in ("me", "team"):
            raise ValueError("permission 僅允許 me 或 team")
        # v1.1.0 要求 parse_type=1 且禁用 chunk_method 於建立端點。
        return self._send_json(
            "POST",
            "/api/v1/datasets",
            json_body={
                "name": clean_name,
                "language": _require_non_empty(language, "language"),
                "embedding_model": clean_model,
                "permission": permission,
                "parse_type": 1,
                "parser_id": parser_id,
            },
        )

    def find_datasets_by_name(self, name: str) -> SyncOperationResult:
        """依完整名稱查詢 dataset（唯讀），供建立回應遺失後確認引擎是否已建立。

        只有 ``SUCCEEDED`` 是確定的答案，``reason`` 為 ``DATASET_FOUND``、``DATASET_NAME_AMBIGUOUS`` 或
        ``DATASET_NOT_FOUND``。其他狀態都表示查詢未確認，不得當成查無。
        共用實例的 API key 看得到其他租戶的 dataset，且引擎比對名稱不分大小寫，因此名稱不完全相同的項目一律捨棄。
        """
        self._require_sync_capability()
        clean_name = _require_non_empty(name, "name")
        query = urlencode({"name": clean_name, "page": 1, "page_size": _DATASET_PAGE_SIZE})
        result = self._send_json("GET", f"/api/v1/datasets?{query}")
        if result.status != "SUCCEEDED":
            return result

        def unconfirmed(reason: str) -> SyncOperationResult:
            return SyncOperationResult("UNKNOWN", reason, True, http_status=result.http_status)

        rows = result.data.get("raw_data")
        if not isinstance(rows, list):
            return unconfirmed("INVALID_DATASET_LIST")
        if len(rows) >= _DATASET_PAGE_SIZE:
            return unconfirmed("INCOMPLETE_DATASET_LIST")
        datasets: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping) or not isinstance(row.get("name"), str):
                return unconfirmed("INVALID_DATASET_ROW")
            if row["name"] != clean_name:
                continue
            dataset_id, model, documents = (row.get(key) for key in ("id", "embedding_model", "document_count"))
            if (
                not isinstance(dataset_id, str)
                or not dataset_id.strip()
                or not isinstance(model, str)
                or type(documents) is not int
                or documents < 0
            ):
                return unconfirmed("INVALID_DATASET_ROW")
            datasets.append(
                {"dataset_id": dataset_id, "name": clean_name, "embedding_model": model, "document_count": documents}
            )
        if len(datasets) > 1:
            reason = "DATASET_NAME_AMBIGUOUS"
        else:
            reason = "DATASET_FOUND" if datasets else "DATASET_NOT_FOUND"
        return SyncOperationResult(
            "SUCCEEDED", reason, False, data={"datasets": datasets}, http_status=result.http_status
        )

    def resolve_created_dataset(self, name: str, *, embedding_model: str) -> SyncOperationResult:
        """建立回應遺失後，取得可交給 ``register_tenant_dataset`` 的 ``dataset_id``（唯讀，不登記也不重送建立）。

        名稱必須唯一、嵌入模型的完整名稱（含實例與供應商）完全相同且尚無文件，否則回 ``FAILED``。
        查詢未確認時原樣回傳查詢結果。
        無法得知 dataset 是否已屬於其他租戶，須由登記時的資料庫唯一約束阻擋。
        """
        clean_model = _require_full_embedding_model(embedding_model)
        found = self.find_datasets_by_name(name)
        if found.status != "SUCCEEDED":
            return found
        reason = found.reason
        if reason == "DATASET_FOUND":
            [dataset] = found.data["datasets"]
            if dataset["embedding_model"] != clean_model:
                reason = "EMBEDDING_MODEL_MISMATCH"
            elif dataset["document_count"]:
                reason = "DATASET_NOT_EMPTY"
            else:
                return SyncOperationResult(
                    "SUCCEEDED", "OK", False, data={"dataset_id": dataset["dataset_id"]}, http_status=found.http_status
                )
        return SyncOperationResult("FAILED", reason, False, http_status=found.http_status)

    def upload_document(
        self,
        dataset_id: str,
        payload: DocumentPayload,
        *,
        operation_key: str | None = None,
    ) -> SyncOperationResult:
        self._require_sync_capability()
        ds = self._assert_dataset_allowed(dataset_id)
        if operation_key is not None:
            clean_op_key = _require_non_empty(operation_key, "operation_key")
            upload_name = build_remote_document_name(payload.document_name, clean_op_key)
            extra_headers: dict[str, str] | None = {"X-Idempotency-Key": clean_op_key}
        else:
            upload_name = payload.document_name
            extra_headers = None
        if payload.mode == "local":
            assert payload.content_bytes is not None
            body, content_type = _encode_multipart_file(
                upload_name, payload.content_bytes, payload.content_type
            )
            return self._send_json(
                "POST",
                f"/api/v1/datasets/{quote(ds, safe='')}/documents",
                raw_body=body,
                content_type=content_type,
                extra_headers=extra_headers,
                timeout_seconds=self._boundary.upload_timeout_seconds,
            )
        if not payload.snapshot_verified or payload.content_bytes is None:
            raise UnverifiedWebSnapshotError(
                "web 來源必須提供與 source_hash 一致之已驗證快照 content_bytes，禁止未核實遠端即時抓取"
            )
        # 以已通過 SHA-256 驗證之快照位元組走 multipart 上傳，避免 RAGFlow 遠端自行即時抓取未核實內容。
        body, content_type = _encode_multipart_file(
            upload_name, payload.content_bytes, payload.content_type
        )
        return self._send_json(
            "POST",
            f"/api/v1/datasets/{quote(ds, safe='')}/documents",
            raw_body=body,
            content_type=content_type,
            extra_headers=extra_headers,
            timeout_seconds=self._boundary.upload_timeout_seconds,
        )

    def update_document_metadata(
        self,
        dataset_id: str,
        document_id: str,
        *,
        meta_fields: Mapping[str, Any] | None = None,
        enabled: int | None = None,
        name: str | None = None,
    ) -> SyncOperationResult:
        self._require_sync_capability()
        ds = self._assert_dataset_allowed(dataset_id)
        doc_id = _require_non_empty(document_id, "document_id")
        body: dict[str, Any] = {}
        if meta_fields is not None:
            body["meta_fields"] = dict(meta_fields)
        if enabled is not None:
            if enabled not in (0, 1) or isinstance(enabled, bool):
                raise ValueError("enabled 必須為 0 或 1")
            body["enabled"] = enabled
        if name is not None:
            body["name"] = _require_non_empty(name, "name")
        if not body:
            raise ValueError("至少須指定一個更新欄位")
        return self._send_json(
            "PATCH",
            f"/api/v1/datasets/{quote(ds, safe='')}/documents/{quote(doc_id, safe='')}",
            json_body=body,
        )

    def trigger_parse(self, dataset_id: str, document_ids: Sequence[str]) -> SyncOperationResult:
        self._require_sync_capability()
        ds = self._assert_dataset_allowed(dataset_id)
        ids = [_require_non_empty(doc_id, "document_id") for doc_id in document_ids]
        if not ids:
            raise ValueError("document_ids 不可為空")
        return self._send_json(
            "POST",
            f"/api/v1/datasets/{quote(ds, safe='')}/chunks",
            json_body={"document_ids": ids},
        )

    def stop_parse(self, dataset_id: str, document_ids: Sequence[str]) -> SyncOperationResult:
        self._require_sync_capability()
        ds = self._assert_dataset_allowed(dataset_id)
        ids = [_require_non_empty(doc_id, "document_id") for doc_id in document_ids]
        if not ids:
            raise ValueError("document_ids 不可為空")
        return self._send_json(
            "DELETE",
            f"/api/v1/datasets/{quote(ds, safe='')}/chunks",
            json_body={"document_ids": ids},
        )

    def list_documents(
        self,
        dataset_id: str,
        *,
        name: str | None = None,
        keywords: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> SyncOperationResult:
        """查詢 dataset 文件清單（供上傳回應遺失／``UNKNOWN`` 對帳使用，絕不盲目重傳）。"""
        self._require_sync_capability()
        ds = self._assert_dataset_allowed(dataset_id)
        params: dict[str, str] = {}
        if name is not None:
            params["name"] = _require_non_empty(name, "name")
        if keywords is not None:
            params["keywords"] = _require_non_empty(keywords, "keywords")
        if page is not None:
            if type(page) is not int or page < 1:
                raise ValueError("page 必須為正整數")
            params["page"] = str(page)
        if page_size is not None:
            if type(page_size) is not int or page_size < 1:
                raise ValueError("page_size 必須為正整數")
            params["page_size"] = str(page_size)
        query = f"?{urlencode(params)}" if params else ""
        result = self._send_json(
            "GET",
            f"/api/v1/datasets/{quote(ds, safe='')}/documents{query}",
        )
        if result.status != "SUCCEEDED":
            return result
        raw_data = result.data.get("raw_data")
        docs = raw_data.get("docs") if isinstance(raw_data, Mapping) else None
        if not isinstance(docs, list):
            return SyncOperationResult(
                "UNKNOWN", "INVALID_DOCUMENT_LIST", True, http_status=result.http_status
            )
        normalized_docs: list[dict[str, Any]] = []
        for item in docs:
            if not isinstance(item, Mapping):
                return SyncOperationResult(
                    "UNKNOWN", "INVALID_DOCUMENT_ROW", True, http_status=result.http_status
                )
            norm = normalize_document_ingestion_status(item)
            row = dict(item)
            row["ingestion_status"] = norm.ingestion_status
            row["raw_ingestion_status"] = norm.raw_status
            row["status_source"] = norm.status_source
            row["run"] = norm.ingestion_status if norm.ingestion_status != "UNKNOWN" else ""
            row["index_state"] = norm.index_state
            normalized_docs.append(row)
        return SyncOperationResult(
            "SUCCEEDED",
            "OK",
            False,
            data={"docs": normalized_docs},
            http_status=result.http_status,
        )

    def get_document_status(self, dataset_id: str, document_id: str) -> SyncOperationResult:
        self._require_sync_capability()
        ds = self._assert_dataset_allowed(dataset_id)
        doc_id = _require_non_empty(document_id, "document_id")
        result = self._send_json(
            "GET",
            f"/api/v1/datasets/{quote(ds, safe='')}/documents?id={quote(doc_id, safe='')}",
        )
        if result.status != "SUCCEEDED":
            return result
        raw_data = result.data.get("raw_data")
        docs = raw_data.get("docs") if isinstance(raw_data, Mapping) else None
        if not isinstance(docs, list):
            return SyncOperationResult(
                "UNKNOWN", "INVALID_DOCUMENT_LIST", True, http_status=result.http_status
            )
        if not docs:
            return SyncOperationResult("FAILED", "DOCUMENT_NOT_FOUND", False, http_status=result.http_status)
        doc = docs[0]
        if not isinstance(doc, Mapping):
            return SyncOperationResult("UNKNOWN", "INVALID_DOCUMENT_ROW", True, http_status=result.http_status)
        norm = normalize_document_ingestion_status(doc)
        canonical_run = norm.ingestion_status if norm.ingestion_status != "UNKNOWN" else ""
        raw_doc_id = doc.get("id")
        raw_ds = doc.get("dataset_id") if doc.get("dataset_id") is not None else doc.get("kb_id")
        enabled_val = doc.get("status") if "status" in doc else doc.get("enabled")
        source_type = doc.get("source_type") if "source_type" in doc else doc.get("type")
        content_sha256 = doc.get("content_sha256") if "content_sha256" in doc else doc.get("sha256")
        return SyncOperationResult(
            "SUCCEEDED",
            "OK",
            False,
            data={
                "document_id": str(raw_doc_id) if raw_doc_id is not None else "",
                "dataset_id": str(raw_ds) if raw_ds is not None else "",
                "document_name": str(doc.get("name", "")),
                "ingestion_status": norm.ingestion_status,
                "raw_ingestion_status": norm.raw_status,
                "status_source": norm.status_source,
                "run": canonical_run,
                "index_state": norm.index_state,
                "enabled": enabled_val,
                "chunk_count": doc.get("chunk_count", 0),
                "size": doc.get("size"),
                "source_type": source_type,
                "content_sha256": content_sha256,
                "meta_fields": dict(doc.get("meta_fields") or {})
                if isinstance(doc.get("meta_fields"), Mapping)
                else {},
            },
            http_status=result.http_status,
        )

    def disable_and_delete_documents(
        self,
        dataset_id: str,
        document_ids: Sequence[str],
    ) -> DeletePropagationReceipt:
        """先停用再刪除，明確區分完全傳播與部分失敗（絕不假報刪除成功）。"""
        self._require_sync_capability()
        ds = self._assert_dataset_allowed(dataset_id)
        ids = tuple(_require_non_empty(doc_id, "document_id") for doc_id in document_ids)
        if not ids:
            raise ValueError("document_ids 不可為空")
        disabled: list[str] = []
        for doc_id in ids:
            res = self.update_document_metadata(ds, doc_id, enabled=0)
            if res.status != "SUCCEEDED":
                return DeletePropagationReceipt(
                    status="FAILED",
                    dataset_id=ds,
                    document_ids=ids,
                    disabled_document_ids=tuple(disabled),
                    deleted=False,
                    reason=f"DISABLE_FAILED:{res.reason}",
                    receipt_ref=f"ragflow-del-pending:{uuid4().hex}",
                    retryable=True,
                )
            disabled.append(doc_id)
        delete_res = self._send_json(
            "DELETE",
            f"/api/v1/datasets/{quote(ds, safe='')}/documents",
            json_body={"ids": list(ids)},
        )
        if delete_res.status != "SUCCEEDED":
            return DeletePropagationReceipt(
                status="DISABLED_DELETE_FAILED",
                dataset_id=ds,
                document_ids=ids,
                disabled_document_ids=tuple(disabled),
                deleted=False,
                reason=f"DELETE_{delete_res.status}:{delete_res.reason}",
                receipt_ref=f"ragflow-del-pending:{uuid4().hex}",
                retryable=True,
            )
        return DeletePropagationReceipt(
            status="DISABLED_AND_DELETED",
            dataset_id=ds,
            document_ids=ids,
            disabled_document_ids=tuple(disabled),
            deleted=True,
            reason="OK",
            receipt_ref=f"ragflow-del:{uuid4().hex}",
            retryable=False,
        )

    def healthz(self) -> SyncOperationResult:
        headers = {"Authorization": f"Bearer {self._boundary.api_key}"}
        req = SyncHttpRequest(
            method="GET",
            url=f"{self._boundary.base_url}/api/v1/system/healthz",
            headers=headers,
            body=None,
            timeout_seconds=self._boundary.timeout_seconds,
        )
        try:
            resp = self._transport.send(req)
        except TimeoutError:
            return SyncOperationResult("UNKNOWN", "TIMEOUT", True)
        except OSError:
            return SyncOperationResult("UNKNOWN", "TRANSPORT_ERROR", True)
        if type(resp.status_code) is not int:
            return SyncOperationResult("UNKNOWN", "INVALID_HTTP_STATUS", True)
        if resp.status_code == 200:
            return SyncOperationResult("SUCCEEDED", "HEALTHY", False, http_status=200)
        if resp.status_code >= 500:
            return SyncOperationResult("UNKNOWN", f"HTTP_{resp.status_code}", True, http_status=resp.status_code)
        return SyncOperationResult("FAILED", f"HTTP_{resp.status_code}", False, http_status=resp.status_code)


__all__ = [
    "CAPABILITY_KNOWLEDGE_SYNC",
    "DeletePropagationReceipt",
    "DocumentPayload",
    "NormalizedIngestionStatus",
    "RAGFLOW_V1_1_0_INGESTION_STATUSES",
    "RagflowIngestionConnector",
    "RagflowIngestionError",
    "SUPPORTED_ISOLATION_MODES",
    "SUPPORTED_PARSER_IDS",
    "SyncHttpRequest",
    "SyncHttpResponse",
    "SyncHttpTransport",
    "SyncOperationResult",
    "TenantInstanceBoundary",
    "UnsafeSourceUrlError",
    "UnverifiedWebSnapshotError",
    "UrllibSyncTransport",
    "build_remote_document_name",
    "default_sync_capability",
    "normalize_document_ingestion_status",
    "normalize_ingestion_status_value",
    "normalize_ragflow_base_url",
    "validate_external_web_url",
]
