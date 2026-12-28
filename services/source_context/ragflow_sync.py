"""RAGFlow v1.1.0 租戶隔離來源同步、對帳、撤回與共用檢索入口（``RAG-ENGINE-01``）。

本模組串接既有 ``StoreSession``／``ExecutionContext``、``source_version``、
``source_allowed(...)``、``ragflow_source_index_allowed(...)``、``approval_record``、
``context_fact``、``services.data_governance.access`` 以及
``connectors.ragflow``（``ingestion`` 與 ``retrieval``），遵守以下邊界：
- 不於模組頂層匯入 ``psycopg``，可於無 PostgreSQL 環境進行離線邏輯驗證。
- 所有 ``ctx.audit(action, subject, **detail)`` 之 ``subject`` 必為合法 UUID，
  對齊 ``services/organization/install.sql`` 的 ``scope_event.subject uuid NOT NULL``。
- 不直接查詢 ``source_consent``（其 SELECT RLS 限 ``MANAGER``）；寫入與對帳一律經
  ``source_allowed(id, revision, purpose, 'DERIVE')`` 驗證衍生索引同意，檢索端經
  ``source_allowed(..., 'READ')`` 與 ``SECURITY DEFINER`` 函式
  ``ragflow_source_index_allowed(...)`` 複核。
- 讀、寫、對帳、撤回與重試刪除皆嚴格綁定 ``ragflow_tenant_dataset`` 登記的
  ``instance_id``、``dataset_id``、``base_url``、``credential_ref`` 與 ``isolation_mode``；
  任一不符立即拒絕且零外送。
- 同步前必須驗證可查核之 ``approval_record``（未撤銷、未取代、``payload_hash`` 與
  完整執行內容相符）及 ``context_fact`` 的渠道、服務與有效期間。
- 寫入、對帳、撤回與重試刪除一律採三段式 ``StoreSession`` 交易邊界：
  TX1 持久化意圖（``DISPATCHING`` / ``WITHDRAW_PENDING``）並提交 → 連線 ``IDLE`` 執行外部 I/O →
  TX2 重開 ``session.command(scope)`` 複核身分與權限後回寫結果。
- 首次外部上傳即以綁定 ``operation_key`` 之遠端檔名（``build_remote_document_name``）與
  ``X-Idempotency-Key`` 外送；結果 ``UNKNOWN`` 時僅以確證歸屬對帳，單次清單缺席或同名異件一律維持
  ``UNKNOWN``／``WITHDRAW_PENDING``，禁止重送、改寫、刪除或宣稱已刪。
- ``reconcile_document_index`` 必須驗證遠端啟用狀態與完整 ``meta_fields``（含 ``operation_key``）／
  綁定遠端檔名證據；缺失、停用或漂移時清除 8 欄 ``indexed_*`` provenance 並設為 ``LAGGING``，
  禁止引用。
- 撤回時立即寫入 ``revoked_at`` 與 ``index_state='WITHDRAW_PENDING'`` 阻擋檢索，
  再執行遠端停用與刪除，並複查文件已消失才結案；已成交條件（``order_terms``）與稽核證據（``historical_evidence``）
  不受撤回影響。
- 引擎還原舊備份後，``DELETED`` 紀錄對應的文件可能重新出現；一律以
  ``reconcile_deleted_document`` 查引擎清單並嚴格確認歸屬後，才轉回 ``WITHDRAW_PENDING`` 刪除。
- ``knowledge_search`` 為文字（``LINE``/``WEB``/``EMAIL``）與語音（``VOICE``）共用唯讀
  入口，嚴格防止 ``ctx.role`` 向上提權。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from connectors.ragflow import (
    CAPABILITY_KNOWLEDGE_SEARCH,
    DeletePropagationReceipt,
    DocumentPayload,
    IndexedDocumentVersion,
    NormalizedIngestionStatus,
    RAGFLOW_V1_1_0_INGESTION_STATUSES,
    RAGFLOW_V1_1_0_PIN,
    RagflowConfig,
    RagflowHttpRequest,
    RagflowHttpResponse,
    RagflowIngestionConnector,
    RagflowRetrievalConnector,
    RagflowTransport,
    RETRIEVABLE_SOURCE_CONTEXT_PURPOSES,
    RetrievalOptions,
    RetrievalOutcome,
    SUPPORTED_CHANNELS,
    SUPPORTED_ISOLATION_MODES,
    SUPPORTED_PURPOSES,
    SUPPORTED_VISIBILITIES,
    ScopeAuthorizationError,
    ServerRetrievalScope,
    SyncHttpTransport,
    TrustedSourceMapping,
    UnsafeSourceUrlError,
    UrllibRagflowTransport,
    build_remote_document_name,
    default_read_capability,
    normalize_document_ingestion_status,
    normalize_ingestion_status_value,
    normalize_ragflow_base_url,
    validate_external_web_url,
)
from services.authorization.canonical_json import payload_hash as canonical_payload_hash
from services.source_context.model import STATIC

RAGFLOW_SYNC_DECISION_TYPE = "KNOWLEDGE_INDEX_SYNC"
RAGFLOW_SYNC_POLICY_VERSION = "ragflow-index-v1"
RAGFLOW_SYNC_OPERATION = "ragflow.document.sync"
_SYNC_INDEX_STATE_RANK: dict[str, int] = {
    "FAILED": 0,
    "LAGGING": 1,
    "PENDING": 2,
    "INDEXED": 3,
}
_PARSE_STATE_RANK: dict[str, int] = {
    "NOT_REQUESTED": 0,
    "FAILED": 1,
    "DISPATCHING": 2,
    "UNKNOWN": 3,
    "SCHEDULED": 4,
    "DONE": 5,
}
_SUPPORTED_SOURCE_MODES = frozenset({"local", "web"})

_REQUIRED_REMOTE_META_FIELDS = (
    "operation_key",
    "tenant_id",
    "store_id",
    "source_id",
    "revision",
    "source_revision",
    "source_mode",
    "source_uri",
    "source_hash",
    "channel",
    "service_id",
    "language",
    "purpose",
    "source_context_purpose",
    "visibility",
)


@dataclass(frozen=True)
class RegisteredDatasetBoundary:
    tenant_id: str
    instance_id: str
    dataset_id: str
    isolation_mode: str
    credential_ref: str
    base_url: str


@dataclass(frozen=True)
class SyncDispatchPlan:
    action: str  # "UPLOAD" | "RECONCILE_UPLOAD" | "FINALIZE_UPLOADED" | "TRIGGER_PARSE" | "RECONCILE_PARSE" | "ALREADY_SYNCED"
    tenant_id: str
    store_id: str
    source_id: str
    revision: int
    source_revision: str
    instance_id: str
    dataset_id: str
    operation_key: str
    document_name: str
    remote_document_name: str
    channel: str
    service_id: str
    language: str
    purpose: str
    source_context_purpose: str
    visibility: str
    source_uri: str
    source_hash: str
    trigger_parse: bool
    document_payload: DocumentPayload
    ragflow_document_id: str | None
    index_state: str
    bound_doc_ids: frozenset[str]
    registered_boundary: RegisteredDatasetBoundary
    expected_upload_state: str = "DISPATCHING"
    source_mode: str = "local"
    snapshot_verified: bool = True
    snapshot_size: int | None = None
    metadata_synced: bool = False
    parse_state: str = "NOT_REQUESTED"
    expected_parse_state: str = "NOT_REQUESTED"
    parse_attempt: int = 0
    expected_parse_attempt: int = 0
    expected_reconcile_version: int = 0
    synced_base_url: str | None = None


@dataclass(frozen=True)
class SyncIoOutcome:
    status: str  # "SUCCEEDED" | "FAILED" | "UNKNOWN"
    reason: str
    retryable: bool
    upload_state: str  # "UPLOADED" | "UNKNOWN" | "FAILED"
    index_state: str  # "PENDING" | "INDEXED" | "LAGGING" | "FAILED"
    ragflow_document_id: str | None
    metadata_synced: bool = False
    parse_state: str = "NOT_REQUESTED"


@dataclass(frozen=True)
class WithdrawDispatchPlan:
    action: str  # "DELETE" | "ALREADY_DELETED"
    tenant_id: str
    source_id: str
    revision: int
    instance_id: str
    dataset_id: str
    operation_key: str
    upload_state: str
    ragflow_document_id: str | None
    document_name: str
    remote_document_name: str
    source_hash: str
    bound_doc_ids: frozenset[str]
    registered_boundary: RegisteredDatasetBoundary
    existing_receipt: str | None = None
    synced_base_url: str | None = None


@dataclass(frozen=True)
class DeleteIoOutcome:
    final_state: str  # "DELETED" | "WITHDRAW_PENDING"
    deleted: bool
    retryable: bool
    ragflow_document_id: str | None
    receipt: Any
    reason: str
    delete_receipt_note: str
    discovered_doc_id: bool = False


@dataclass(frozen=True)
class DeletedReconcilePlan:
    action: str  # "LIST" | "RETRY_DELETE"
    delete_plan: WithdrawDispatchPlan
    deleted_at: datetime | None
    snapshot_size: int | None


@dataclass(frozen=True)
class DeletedReconcileOutcome:
    resurfaced: bool
    engine_cleared: bool
    retryable: bool
    reason: str


@dataclass(frozen=True)
class ReconcileIndexPlan:
    action: str  # "RECONCILE" | "EARLY_RETURN"
    tenant_id: str
    store_id: str
    source_id: str
    revision: int
    source_revision: str
    instance_id: str
    dataset_id: str
    operation_key: str
    ragflow_document_id: str | None
    document_name: str
    remote_document_name: str
    source_uri: str
    source_hash: str
    channel: str
    service_id: str
    language: str
    purpose: str
    source_context_purpose: str
    visibility: str
    indexed_at: datetime
    registered_boundary: RegisteredDatasetBoundary | None
    early_result: dict[str, Any] | None = None
    source_mode: str = "local"
    snapshot_verified: bool = True
    snapshot_size: int | None = None
    parse_state: str = "NOT_REQUESTED"
    expected_parse_state: str = "NOT_REQUESTED"
    expected_parse_attempt: int = 0
    expected_index_state: str = "LAGGING"
    reconcile_version: int = 0
    expected_reconcile_version: int = 0
    synced_base_url: str | None = None


@dataclass(frozen=True)
class ReconcileIndexIoOutcome:
    status: str
    reason: str
    retryable: bool
    new_index_state: str
    drift_fields: tuple[str, ...]
    verified: dict[str, Any]
    provenance_mismatch: bool = False
    remote_run: str = ""
    remote_ingestion_status: str = ""


def _read_normalized_ingestion_status(doc: Mapping[str, Any]) -> NormalizedIngestionStatus:
    """讀取 connector 正規化結果並複核 ``index_state``；若尚未正規化則直接委派 connector。"""
    source = doc.get("status_source")
    canonical = doc.get("ingestion_status")
    if (
        source in ("ingestion_status", "run", "missing")
        and isinstance(canonical, str)
        and (canonical in RAGFLOW_V1_1_0_INGESTION_STATUSES or canonical == "UNKNOWN")
    ):
        checked = normalize_ingestion_status_value(canonical, allow_legacy_aliases=False)
        raw_status = doc.get("raw_ingestion_status")
        if not isinstance(raw_status, str):
            raw_status = "" if canonical == "UNKNOWN" else canonical
        return NormalizedIngestionStatus(
            ingestion_status=checked.ingestion_status,
            index_state=checked.index_state,
            raw_status=raw_status,
            status_source=source,
        )
    return normalize_document_ingestion_status(doc)


def _require_non_empty(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必須為非空字串")
    return value.strip()


def _require_uuid(value: Any, field: str) -> str:
    raw = _require_non_empty(value, field)
    parsed = UUID(raw)
    if str(parsed) != raw.lower():
        raise ValueError(f"{field} 必須為標準 UUID")
    return str(parsed)


def _require_aware_datetime(value: Any, field: str) -> datetime:
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise ValueError(f"{field} 必須為含時區之 datetime 或 ISO-8601 字串")
    if parsed.utcoffset() is None:
        raise ValueError(f"{field} 必須含時區資訊")
    return parsed.astimezone(timezone.utc)


def _format_ts(value: datetime | str) -> str:
    dt = _require_aware_datetime(value, "timestamp")
    return dt.isoformat().replace("+00:00", "Z")


def _validate_base_url(value: Any) -> str:
    return normalize_ragflow_base_url(value)


def _as_json_obj(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _now_utc(clock: Callable[[], datetime] | None) -> datetime:
    if clock is None:
        return datetime.now(timezone.utc)
    return _require_aware_datetime(clock(), "clock")


def build_sync_operation_key(
    *,
    tenant_id: str,
    source_id: str,
    revision: int,
    instance_id: str,
    dataset_id: str,
) -> str:
    """建立跨重試穩定不變的同步 business operation key。"""
    clean_tenant = _require_uuid(tenant_id, "tenant_id")
    clean_source = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")
    clean_instance = _require_non_empty(instance_id, "instance_id")
    clean_dataset = _require_non_empty(dataset_id, "dataset_id")
    return f"ragflow-sync:{clean_tenant}:{clean_source}:r{revision}:{clean_instance}:{clean_dataset}"


def build_sync_approval_payload(
    *,
    tenant_id: str,
    store_id: str,
    source_id: str,
    revision: int,
    instance_id: str,
    dataset_id: str,
    channel: str,
    service_id: str,
    language: str,
    purpose: str,
    source_context_purpose: str,
    visibility: str,
    source_uri: str,
    source_hash: str,
    document_name: str,
    effective_from: datetime | str,
    effective_until: datetime | str,
    source_mode: str = "local",
    actual_source_uri: str | None = None,
) -> dict[str, Any]:
    """建立與 ``approval_record`` / ``decision_request`` 雜湊綁定的完整執行內容。"""
    clean_tenant = _require_uuid(tenant_id, "tenant_id")
    clean_store = _require_uuid(store_id, "store_id")
    clean_source = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")
    clean_mode = _require_non_empty(source_mode, "source_mode")
    if clean_mode not in _SUPPORTED_SOURCE_MODES:
        raise ValueError(f"不支援的 source_mode: {clean_mode}")
    clean_source_uri = _require_non_empty(source_uri, "source_uri")
    if clean_mode == "web":
        clean_actual_uri = validate_external_web_url(
            actual_source_uri if actual_source_uri is not None else clean_source_uri
        )
        if clean_source_uri != clean_actual_uri:
            raise ValueError("web 模式之 source_uri 必須與 actual_source_uri 完全一致")
    else:
        clean_actual_uri = (
            clean_source_uri
            if actual_source_uri is None
            else _require_non_empty(actual_source_uri, "actual_source_uri")
        )
        if clean_actual_uri != clean_source_uri:
            raise ValueError("local 模式之 actual_source_uri 必須與 source_uri 完全一致")
    return {
        "operation": RAGFLOW_SYNC_OPERATION,
        "policy_version": RAGFLOW_SYNC_POLICY_VERSION,
        "tenant_id": clean_tenant,
        "store_id": clean_store,
        "source_id": clean_source,
        "revision": revision,
        "instance_id": _require_non_empty(instance_id, "instance_id"),
        "dataset_id": _require_non_empty(dataset_id, "dataset_id"),
        "channel": _require_non_empty(channel, "channel"),
        "service_id": _require_non_empty(service_id, "service_id"),
        "language": _require_non_empty(language, "language"),
        "purpose": _require_non_empty(purpose, "purpose"),
        "source_context_purpose": _require_non_empty(source_context_purpose, "source_context_purpose"),
        "visibility": _require_non_empty(visibility, "visibility"),
        "source_mode": clean_mode,
        "source_uri": clean_source_uri,
        "actual_source_uri": clean_actual_uri,
        "source_hash": _require_non_empty(source_hash, "source_hash"),
        "document_name": _require_non_empty(document_name, "document_name"),
        "effective_from": _format_ts(effective_from),
        "effective_until": _format_ts(effective_until),
    }


def _resolve_registered_dataset(
    ctx: Any,
    *,
    instance_id: str,
    dataset_id: str,
    require_active: bool = True,
) -> dict[str, Any]:
    row = ctx.conn.execute(
        """
        SELECT tenant_id, instance_id, dataset_id, isolation_mode,
               credential_ref, base_url, embedding_model, active
        FROM ragflow_tenant_dataset
        WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s
        """,
        (ctx.tenant, instance_id, dataset_id),
    ).fetchone()
    if not row:
        raise PermissionError("找不到有效的租戶專屬 RAGFlow dataset")
    record = {
        "tenant_id": str(row[0]),
        "instance_id": row[1],
        "dataset_id": row[2],
        "isolation_mode": row[3],
        "credential_ref": row[4],
        "base_url": _validate_base_url(row[5]),
        "embedding_model": row[6],
        "active": bool(row[7]),
    }
    if require_active and not record["active"]:
        raise PermissionError("租戶專屬 RAGFlow dataset 已停用")
    return record


def _require_session_command(session: Any) -> None:
    if not callable(getattr(session, "command", None)):
        raise TypeError(
            "必須傳入具 command(scope) 方法之 StoreSession，禁止於單一未提交 ExecutionContext 內混合意圖寫入與外部 I/O"
        )


def _assert_session_connection_idle(session: Any) -> None:
    conn = getattr(session, "conn", None)
    if conn is None:
        return
    if getattr(conn, "in_transaction", False):
        raise RuntimeError("外部同步／刪除／對帳 I/O 禁止於未提交資料庫交易內執行")
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    if tx_status is None:
        return
    status_name = getattr(tx_status, "name", None)
    if (status_name is not None and status_name != "IDLE") or (
        status_name is None and tx_status != 0
    ):
        raise RuntimeError("外部同步／刪除／對帳 I/O 禁止於未提交資料庫交易內執行")


def _boundary_from_registered(registered: Mapping[str, Any]) -> RegisteredDatasetBoundary:
    return RegisteredDatasetBoundary(
        tenant_id=str(registered["tenant_id"]),
        instance_id=str(registered["instance_id"]),
        dataset_id=str(registered["dataset_id"]),
        isolation_mode=str(registered["isolation_mode"]),
        credential_ref=str(registered["credential_ref"]),
        base_url=_validate_base_url(registered["base_url"]),
    )


def _require_boundary_match_plan(
    ingestion_connector: RagflowIngestionConnector,
    boundary_spec: RegisteredDatasetBoundary,
) -> None:
    if not isinstance(ingestion_connector, RagflowIngestionConnector):
        raise ValueError("ingestion_connector 必須為 RagflowIngestionConnector 實例")
    boundary = ingestion_connector.boundary
    reg_url = _validate_base_url(boundary_spec.base_url)
    if (
        boundary.tenant_id != boundary_spec.tenant_id
        or boundary.instance_id != boundary_spec.instance_id
        or boundary.dataset_id != boundary_spec.dataset_id
        or boundary.base_url != reg_url
        or boundary.credential_ref != boundary_spec.credential_ref
        or boundary.isolation_mode != boundary_spec.isolation_mode
    ):
        raise PermissionError(
            "ingestion_connector 邊界與伺服器登記之租戶／實例／dataset／base_url／credential_ref／isolation_mode 不符"
        )


def _require_synced_endpoint_match(
    synced_base_url: str,
    *,
    registered_base_url: str,
    connector: RagflowIngestionConnector | None = None,
) -> str:
    expected_url = _validate_base_url(synced_base_url)
    reg_url = _validate_base_url(registered_base_url)
    if expected_url != reg_url:
        raise PermissionError(
            "ragflow_document_sync 綁定之原實體 base_url 與目前登記端點不符，禁止改送或宣稱完成"
        )
    if connector is not None:
        if not isinstance(connector, RagflowIngestionConnector):
            raise ValueError("ingestion_connector 必須為 RagflowIngestionConnector 實例")
        if _validate_base_url(connector.boundary.base_url) != expected_url:
            raise PermissionError(
                "ingestion_connector base_url 與同步紀錄綁定之原實體 base_url 不符，禁止外送"
            )
    return expected_url


def _require_boundary_match(
    ctx: Any,
    ingestion_connector: RagflowIngestionConnector,
    *,
    registered: Mapping[str, Any],
) -> None:
    if not isinstance(ingestion_connector, RagflowIngestionConnector):
        raise ValueError("ingestion_connector 必須為 RagflowIngestionConnector 實例")
    boundary = ingestion_connector.boundary
    reg_url = _validate_base_url(registered["base_url"])
    if (
        boundary.tenant_id != ctx.tenant
        or boundary.instance_id != registered["instance_id"]
        or boundary.dataset_id != registered["dataset_id"]
        or boundary.base_url != reg_url
        or boundary.credential_ref != registered["credential_ref"]
        or boundary.isolation_mode != registered["isolation_mode"]
    ):
        raise PermissionError(
            "ingestion_connector 邊界與伺服器登記之租戶／實例／dataset／base_url／credential_ref／isolation_mode 不符"
        )


def create_ingestion_connector(
    ctx: Any,
    *,
    instance_id: str,
    dataset_id: str,
    credential_resolver: Callable[[str], str],
    transport: SyncHttpTransport | None = None,
    timeout_seconds: float = 10.0,
    upload_timeout_seconds: float = 120.0,
    capability: Any = None,
    require_active: bool = True,
) -> RagflowIngestionConnector:
    """依資料庫登記之實例、位址與憑證參照建立 ``RagflowIngestionConnector``。"""
    if not callable(credential_resolver):
        raise ValueError("credential_resolver 必須為可呼叫函式")
    clean_instance = _require_non_empty(instance_id, "instance_id")
    clean_dataset = _require_non_empty(dataset_id, "dataset_id")
    registered = _resolve_registered_dataset(
        ctx,
        instance_id=clean_instance,
        dataset_id=clean_dataset,
        require_active=require_active,
    )
    api_key = _require_non_empty(
        credential_resolver(registered["credential_ref"]),
        "resolved_api_key",
    )
    from connectors.ragflow import TenantInstanceBoundary

    boundary = TenantInstanceBoundary(
        tenant_id=ctx.tenant,
        instance_id=registered["instance_id"],
        dataset_id=registered["dataset_id"],
        base_url=registered["base_url"],
        api_key=api_key,
        credential_ref=registered["credential_ref"],
        isolation_mode=registered["isolation_mode"],
        timeout_seconds=timeout_seconds,
        upload_timeout_seconds=upload_timeout_seconds,
    )
    return RagflowIngestionConnector(boundary, transport=transport, capability=capability)


def _extract_uploaded_document_id(raw_data: Any) -> str:
    candidate: Mapping[str, Any] | None = None
    if isinstance(raw_data, list) and raw_data and isinstance(raw_data[0], Mapping):
        candidate = raw_data[0]
    elif isinstance(raw_data, Mapping):
        candidate = raw_data
    if candidate is None:
        raise ValueError("RAGFlow 上傳回應缺少 document 資料")
    doc_id = candidate.get("id")
    if not isinstance(doc_id, str) or not doc_id.strip():
        raise ValueError("RAGFlow 上傳回應缺少有效 document id")
    return doc_id.strip()


def _resolve_effective_actor_role(ctx_role: str, requested_role: str | None) -> str:
    """依資料庫 store_role 限制檢索角色，禁止向上提權。"""
    if ctx_role == "VIEWER":
        allowed = ("TRAVELER",)
        default_role = "TRAVELER"
    elif ctx_role == "OPERATOR":
        allowed = ("TRAVELER", "OPERATOR")
        default_role = "OPERATOR"
    elif ctx_role == "MANAGER":
        allowed = ("TRAVELER", "OPERATOR", "MANAGER")
        default_role = "MANAGER"
    else:
        raise ScopeAuthorizationError(f"不支援的據點角色: {ctx_role}")

    effective = default_role if requested_role is None else _require_non_empty(requested_role, "actor_role")
    if effective not in allowed:
        raise ScopeAuthorizationError(
            f"據點角色 {ctx_role} 無權以 {effective} 身分執行檢索"
        )
    return effective


def _verify_sync_approval(
    ctx: Any,
    *,
    approval_id: str,
    expected_payload: Mapping[str, Any],
    revision: int,
    check_time: datetime,
    expected_approved_at: datetime | None = None,
) -> tuple[bool, datetime | None, datetime | None]:
    """核對 ``approval_record``、``decision_request`` 與 ``approval_revocation``。"""
    row = ctx.conn.execute(
        """
        SELECT a.approved_payload, a.payload_hash, a.policy_version, a.approved_at, a.expires_at,
               d.status, d.decision_type, d.display_payload, d.payload_hash, d.target_revision, d.expires_at,
               EXISTS (
                   SELECT 1 FROM decision_request n
                   WHERE n.tenant_id = d.tenant_id AND n.id = d.id AND n.revision > d.revision
               ) AS superseded,
               EXISTS (
                   SELECT 1 FROM approval_revocation r
                   WHERE r.tenant_id = a.tenant_id AND r.approval_id = a.id AND r.effective_at <= %s
               ) AS revoked
        FROM approval_record a
        JOIN decision_request d
          ON (a.tenant_id, a.decision_id, a.reviewed_revision) = (d.tenant_id, d.id, d.revision)
        WHERE a.tenant_id = %s AND a.id = %s
        """,
        (check_time, ctx.tenant, approval_id),
    ).fetchone()
    if not row:
        return False, None, None

    (
        approved_payload_raw,
        approval_hash,
        policy_version,
        raw_approved_at,
        raw_approval_expires,
        decision_status,
        decision_type,
        display_payload_raw,
        decision_hash,
        target_revision,
        raw_decision_expires,
        superseded,
        revoked,
    ) = row

    if superseded or revoked:
        return False, None, None
    if decision_status != "APPROVED" or decision_type != RAGFLOW_SYNC_DECISION_TYPE:
        return False, None, None
    if int(target_revision) != revision or policy_version != RAGFLOW_SYNC_POLICY_VERSION:
        return False, None, None

    try:
        approved_payload = _as_json_obj(approved_payload_raw)
        display_payload = _as_json_obj(display_payload_raw)
        expected_hash = canonical_payload_hash(dict(expected_payload))
        dt_approved_at = _require_aware_datetime(raw_approved_at, "approved_at")
        dt_decision_expires = _require_aware_datetime(raw_decision_expires, "decision_expires_at")
        dt_approval_expires = (
            _require_aware_datetime(raw_approval_expires, "approval_expires_at")
            if raw_approval_expires is not None
            else None
        )
    except (ValueError, TypeError):
        return False, None, None

    if approved_payload != dict(expected_payload) or display_payload != dict(expected_payload):
        return False, None, None
    if approval_hash != expected_hash or decision_hash != expected_hash:
        return False, None, None
    if expected_approved_at is not None and dt_approved_at != expected_approved_at:
        return False, None, None
    if dt_approved_at > check_time:
        return False, None, None
    effective_expiry = (
        dt_decision_expires
        if dt_approval_expires is None
        else min(dt_approval_expires, dt_decision_expires)
    )
    if effective_expiry <= check_time:
        return False, None, None
    return True, dt_approved_at, effective_expiry


def _channel_matches(fact_channel: str, target_channel: str) -> bool:
    return fact_channel == "*" or fact_channel.upper() == target_channel.upper()


def _verify_context_fact_scope(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    channel: str,
    service_id: str,
    effective_from: datetime | None = None,
    effective_until: datetime | None = None,
    check_time: datetime | None = None,
    scope_channel: str | None = None,
    scope_service_id: str | None = None,
) -> tuple[bool, datetime | None, datetime | None]:
    """核對 ``context_fact`` 之靜態欄位、渠道、服務與有效期間。"""
    rows = ctx.conn.execute(
        """
        SELECT service, channel, predicate, valid_from, valid_to
        FROM context_fact
        WHERE tenant_id = %s AND source_id = %s AND revision = %s AND case_id IS NULL
        """,
        (ctx.tenant, source_id, revision),
    ).fetchall()
    if not rows:
        return False, None, None

    matched_windows: list[tuple[datetime, datetime]] = []
    for fact_service, fact_channel, predicate, raw_from, raw_to in rows:
        if predicate not in STATIC:
            continue
        if fact_service not in ("*", service_id):
            continue
        if not _channel_matches(str(fact_channel), channel):
            continue
        if scope_service_id is not None and fact_service not in ("*", scope_service_id):
            continue
        if scope_channel is not None and not _channel_matches(str(fact_channel), scope_channel):
            continue
        dt_from = _require_aware_datetime(raw_from, "context_fact.valid_from")
        dt_to = _require_aware_datetime(raw_to, "context_fact.valid_to")
        if effective_from is not None and effective_until is not None:
            if dt_from <= effective_from and effective_until <= dt_to:
                matched_windows.append((dt_from, dt_to))
        elif check_time is not None:
            if dt_from <= check_time < dt_to:
                matched_windows.append((dt_from, dt_to))
        else:
            matched_windows.append((dt_from, dt_to))

    if not matched_windows:
        return False, None, None
    best_from = min(w[0] for w in matched_windows)
    best_to = max(w[1] for w in matched_windows)
    return True, best_from, best_to


def _clear_indexed_provenance_sql(
    ctx: Any,
    *,
    tenant_id: str,
    source_id: str,
    revision: int,
    new_state: str,
    bump_reconcile_version: bool = False,
) -> None:
    if bump_reconcile_version:
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = %s,
                reconcile_version = reconcile_version + 1,
                indexed_dataset_id = NULL,
                indexed_document_id = NULL,
                indexed_document_name = NULL,
                indexed_source_uri = NULL,
                indexed_source_hash = NULL,
                indexed_source_revision = NULL,
                indexed_revision = NULL,
                indexed_at = NULL,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (new_state, tenant_id, source_id, revision),
        )
        return
    ctx.conn.execute(
        """
        UPDATE ragflow_document_sync
        SET index_state = %s,
            indexed_dataset_id = NULL,
            indexed_document_id = NULL,
            indexed_document_name = NULL,
            indexed_source_uri = NULL,
            indexed_source_hash = NULL,
            indexed_source_revision = NULL,
            indexed_revision = NULL,
            indexed_at = NULL,
            updated_at = clock_timestamp()
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (new_state, tenant_id, source_id, revision),
    )


def _is_remote_enabled(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    return value in (1, "1")


def _verify_remote_indexed_evidence(
    status_data: Mapping[str, Any],
    *,
    operation_key: str,
    tenant_id: str,
    store_id: str,
    source_id: str,
    revision: int,
    dataset_id: str,
    ragflow_document_id: str,
    remote_document_name: str,
    source_uri: str,
    source_hash: str,
    source_revision: str,
    channel: str,
    service_id: str,
    language: str,
    purpose: str,
    source_context_purpose: str,
    visibility: str,
    source_mode: str = "local",
    snapshot_verified: bool = True,
    snapshot_size: int | None = None,
) -> tuple[str | None, list[str], dict[str, Any]]:
    """驗證遠端文件啟用狀態、快照雜湊／長度、綁定操作之遠端檔名與完整 ``meta_fields``；回傳 ``(reason, drift_fields, verified)``。"""
    drift_fields: list[str] = []
    if not snapshot_verified:
        return "SNAPSHOT_NOT_VERIFIED", ["snapshot_verified"], {}
    if source_mode == "web":
        try:
            validate_external_web_url(source_uri)
        except UnsafeSourceUrlError:
            return "SNAPSHOT_NOT_VERIFIED", ["source_uri"], {}

    if not _is_remote_enabled(status_data.get("enabled")):
        drift_fields.append("enabled")
        return "REMOTE_DOCUMENT_DISABLED", drift_fields, {}

    remote_name = str(status_data.get("document_name") or "").strip()
    if not remote_name:
        drift_fields.append("document_name")
        return "REMOTE_METADATA_MISSING", drift_fields, {}
    if remote_name != remote_document_name:
        drift_fields.append("document_name")
        return "REMOTE_PROVENANCE_DRIFT", drift_fields, {}

    remote_sha = status_data.get("content_sha256")
    if remote_sha is not None:
        if not isinstance(remote_sha, str) or remote_sha != source_hash:
            return "REMOTE_SNAPSHOT_HASH_MISMATCH", ["content_sha256"], {}

    raw_source_type = status_data.get("source_type")
    if isinstance(raw_source_type, str) and raw_source_type.strip().lower() in ("web", "url"):
        if not isinstance(remote_sha, str) or remote_sha != source_hash:
            return "UNVERIFIED_REMOTE_WEB_FETCH", ["source_type"], {}

    if snapshot_size is not None:
        remote_size = status_data.get("size")
        if remote_size is None:
            return "REMOTE_SNAPSHOT_SIZE_MISSING", ["size"], {}
        if isinstance(remote_size, bool):
            return "REMOTE_SNAPSHOT_SIZE_MISMATCH", ["size"], {}
        try:
            if int(remote_size) != snapshot_size:
                return "REMOTE_SNAPSHOT_SIZE_MISMATCH", ["size"], {}
        except (TypeError, ValueError):
            return "REMOTE_SNAPSHOT_SIZE_MISMATCH", ["size"], {}

    raw_meta = status_data.get("meta_fields")
    if not isinstance(raw_meta, Mapping) or not raw_meta:
        return "REMOTE_METADATA_MISSING", list(_REQUIRED_REMOTE_META_FIELDS), {}

    missing = [key for key in _REQUIRED_REMOTE_META_FIELDS if key not in raw_meta or raw_meta[key] is None]
    if missing:
        return "REMOTE_METADATA_MISSING", missing, {}

    expected_meta: dict[str, str] = {
        "operation_key": operation_key,
        "tenant_id": tenant_id,
        "store_id": store_id,
        "source_id": source_id,
        "source_revision": source_revision,
        "source_mode": source_mode,
        "source_uri": source_uri,
        "source_hash": source_hash,
        "channel": channel,
        "service_id": service_id,
        "language": language,
        "purpose": purpose,
        "source_context_purpose": source_context_purpose,
        "visibility": visibility,
    }
    for key, expected_val in expected_meta.items():
        actual_val = raw_meta.get(key)
        if not isinstance(actual_val, str) or actual_val != expected_val:
            drift_fields.append(key)

    raw_rev = raw_meta.get("revision")
    if isinstance(raw_rev, bool):
        drift_fields.append("revision")
    elif isinstance(raw_rev, int):
        if raw_rev != revision:
            drift_fields.append("revision")
    elif isinstance(raw_rev, str) and raw_rev.isdigit():
        if int(raw_rev) != revision:
            drift_fields.append("revision")
    else:
        drift_fields.append("revision")

    if drift_fields:
        return "REMOTE_PROVENANCE_DRIFT", drift_fields, {}

    return (
        None,
        [],
        {
            "dataset_id": dataset_id,
            "document_id": ragflow_document_id,
            "document_name": remote_name,
            "source_uri": str(raw_meta["source_uri"]),
            "source_hash": str(raw_meta["source_hash"]),
            "source_revision": str(raw_meta["source_revision"]),
            "revision": revision,
        },
    )


def _match_remote_documents_for_reconcile(
    docs: list[dict[str, Any]],
    *,
    operation_key: str,
    remote_document_name: str,
    source_hash: str,
    revision: int,
    expected_size: int | None,
    bound_doc_ids: set[str] | frozenset[str],
    expected_dataset_id: str | None = None,
) -> list[str]:
    """嚴格比對遠端文件歸屬：僅確證 ``operation_key`` 或首次外送綁定檔名之未標記文件可命中。"""
    matched: list[str] = []
    for doc in docs:
        raw_id = doc.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        doc_id = raw_id.strip()
        if doc_id in bound_doc_ids:
            continue
        if expected_dataset_id is not None:
            raw_ds = doc.get("dataset_id") if doc.get("dataset_id") is not None else doc.get("kb_id")
            if raw_ds is not None and str(raw_ds).strip() != expected_dataset_id:
                continue
        raw_meta = doc.get("meta_fields")
        meta = raw_meta if isinstance(raw_meta, Mapping) else {}
        if meta:
            if meta.get("operation_key") != operation_key:
                continue
            if meta.get("source_hash") is not None and meta.get("source_hash") != source_hash:
                continue
            if meta.get("revision") is not None:
                raw_rev = meta.get("revision")
                if isinstance(raw_rev, bool) or raw_rev not in (revision, str(revision)):
                    continue
            matched.append(doc_id)
            continue
        # 尚未完成 PATCH meta_fields 的視窗，僅接受精確匹配首次外送綁定 operation_key 之遠端檔名。
        if str(doc.get("name") or "").strip() != remote_document_name:
            continue
        if expected_size is not None and doc.get("size") is not None:
            raw_size = doc["size"]
            if isinstance(raw_size, bool):
                continue
            try:
                if int(raw_size) != expected_size:
                    continue
            except (TypeError, ValueError):
                continue
        matched.append(doc_id)
    return matched


class _BlockedRetrievalTransport:
    """租戶尚無註冊 dataset 時使用的阻斷傳輸，確保絕不發出任何外部請求。"""

    def send(self, request: RagflowHttpRequest) -> RagflowHttpResponse:
        raise AssertionError(f"無註冊實例時嚴禁發出檢索請求: {request.url}")


class _EmptyMappingStore:
    def list_mappings(self, scope: ServerRetrievalScope) -> list[TrustedSourceMapping]:
        return []


def _lock_instance_registrations(ctx: Any, instance_id: str) -> list[Any]:
    """鎖定並讀取本租戶在同一實例的全部登記（含已停用），登記、輪替與修復共用。

    三者都先取得這裡的列鎖，再取得觸發器使用的 advisory lock，順序一致才不會互鎖。
    """
    return ctx.conn.execute(
        """
        SELECT dataset_id, credential_ref
        FROM ragflow_tenant_dataset
        WHERE tenant_id = %s AND instance_id = %s
        ORDER BY dataset_id
        FOR UPDATE
        """,
        (ctx.tenant, instance_id),
    ).fetchall()


def _lock_reconcile_keys(ctx: Any, instance_id: str, credential_ref: str) -> None:
    """更新前依鍵值順序，一次取得本租戶在此實例各列觸發器會用到的全部 advisory lock。

    觸發器只在單列內排序。修復時各列的目前參照不同，跨列取鎖的順序會與共用實例的其他租戶相反而互鎖。
    鍵公式必須與 ``guard_ragflow_tenant_dataset_isolation`` 相同；同一交易可重複取得，觸發器不會再等待。
    """
    keys = ctx.conn.execute(
        """
        SELECT DISTINCT hashtextextended(v.name, 0) AS lock_key
        FROM ragflow_tenant_dataset r
        CROSS JOIN LATERAL (VALUES
            ('ragflow_credential:' || r.credential_ref),
            ('ragflow_credential:' || %s::text),
            ('ragflow_instance:' || r.instance_id),
            ('ragflow_endpoint:' || r.base_url)
        ) AS v(name)
        WHERE r.tenant_id = %s AND r.instance_id = %s
        ORDER BY lock_key
        """,
        (credential_ref, ctx.tenant, instance_id),
    ).fetchall()
    for (key,) in keys:
        ctx.conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (key,))


def _set_instance_credential_ref(ctx: Any, instance_id: str, credential_ref: str) -> int:
    """把本租戶在同一實例的全部登記改用同一個參照並回傳更新筆數，輪替與修復共用。"""
    return ctx.conn.execute(
        """
        UPDATE ragflow_tenant_dataset
        SET credential_ref = %s, updated_at = clock_timestamp()
        WHERE tenant_id = %s AND instance_id = %s
        """,
        (credential_ref, ctx.tenant, instance_id),
    ).rowcount


def register_tenant_dataset(
    ctx: Any,
    *,
    instance_id: str,
    dataset_id: str,
    isolation_mode: str,
    credential_ref: str,
    base_url: str,
    embedding_model: str,
    active: bool = True,
) -> dict[str, Any]:
    """登記單一租戶專屬 RAGFlow dataset 或 dedicated instance（限 ``MANAGER``）。

    本租戶在同一實例的既有登記（含已停用）若使用不同的 ``credential_ref`` 即拒絕，否則檢索會因多個憑證邊界而停擺。
    尚無登記時沒有列可鎖，首次並行登記只由 ``StoreSession.command`` 的據點命令鎖序列化。
    """
    ctx.require("MANAGER")
    clean_instance = _require_non_empty(instance_id, "instance_id")
    clean_dataset = _require_non_empty(dataset_id, "dataset_id")
    clean_mode = _require_non_empty(isolation_mode, "isolation_mode")
    if clean_mode not in SUPPORTED_ISOLATION_MODES:
        raise ValueError(f"不支援的 isolation_mode: {clean_mode}")
    clean_cred = _require_non_empty(credential_ref, "credential_ref")
    clean_url = _validate_base_url(base_url)
    clean_model = _require_non_empty(embedding_model, "embedding_model")
    if "@" not in clean_model:
        raise ValueError("embedding_model 必須符合 model_name@model_factory 格式")
    if type(active) is not bool:
        raise ValueError("active 必須為布林值")

    if any(row[1] != clean_cred for row in _lock_instance_registrations(ctx, clean_instance)):
        raise PermissionError(
            "租戶在此 RAGFlow 實例的既有登記使用不同的 credential_ref，未新增登記；"
            "請先確認現有參照，需要更換時使用 rotate_tenant_credential_ref，"
            "既有登記彼此不一致時使用 reconcile_tenant_credential_refs"
        )
    ctx.conn.execute(
        """
        INSERT INTO ragflow_tenant_dataset (
            tenant_id, instance_id, dataset_id, isolation_mode,
            credential_ref, base_url, embedding_model, active
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            ctx.tenant,
            clean_instance,
            clean_dataset,
            clean_mode,
            clean_cred,
            clean_url,
            clean_model,
            active,
        ),
    )
    ctx.audit(
        "RAGFLOW_DATASET_REGISTER",
        ctx.tenant,
        instance_id=clean_instance,
        dataset_id=clean_dataset,
        isolation_mode=clean_mode,
        active=active,
        engine_release=RAGFLOW_V1_1_0_PIN.release,
    )
    return {
        "tenant_id": ctx.tenant,
        "instance_id": clean_instance,
        "dataset_id": clean_dataset,
        "isolation_mode": clean_mode,
        "credential_ref": clean_cred,
        "base_url": clean_url,
        "embedding_model": clean_model,
        "active": active,
    }


def rotate_tenant_credential_ref(
    ctx: Any,
    *,
    instance_id: str,
    expected_credential_ref: str,
    new_credential_ref: str,
) -> dict[str, Any]:
    """在呼叫端的同一交易內，把本租戶在同一實例的全部登記改用新的憑證參照（限 ``MANAGER``）。

    包含已停用的登記，因為待撤回的文件仍須經它送出；同一實例留有不同參照時檢索也會被拒絕。
    任一登記的參照與 ``expected_credential_ref`` 不符時全部不更新，因此並行輪替只有一方成功。
    登記彼此不一致時改用 ``reconcile_tenant_credential_refs``。
    參照是秘密的名稱而非金鑰內容，不得傳入 API key。專屬憑證衝突由資料庫觸發器拒絕。
    """
    ctx.require("MANAGER")
    clean_instance = _require_non_empty(instance_id, "instance_id")
    expected_ref = _require_non_empty(expected_credential_ref, "expected_credential_ref")
    new_ref = _require_non_empty(new_credential_ref, "new_credential_ref")
    if new_ref == expected_ref:
        raise ValueError("new_credential_ref 必須與 expected_credential_ref 不同")

    rows = _lock_instance_registrations(ctx, clean_instance)
    if not rows:
        raise PermissionError("找不到租戶在此 RAGFlow 實例的登記")
    if any(row[1] != expected_ref for row in rows):
        raise PermissionError(
            "登記的 credential_ref 與預期的舊參照不符，未更新任何登記；"
            "登記彼此不一致時使用 reconcile_tenant_credential_refs"
        )
    _set_instance_credential_ref(ctx, clean_instance, new_ref)
    ctx.audit(
        "RAGFLOW_CREDENTIAL_ROTATE",
        ctx.tenant,
        instance_id=clean_instance,
        previous_credential_ref=expected_ref,
        credential_ref=new_ref,
        updated_registrations=len(rows),
    )
    return {
        "tenant_id": ctx.tenant,
        "instance_id": clean_instance,
        "previous_credential_ref": expected_ref,
        "credential_ref": new_ref,
        "dataset_ids": [row[0] for row in rows],
    }


def reconcile_tenant_credential_refs(
    ctx: Any,
    *,
    instance_id: str,
    expected_credential_refs: Mapping[str, str],
    credential_ref: str,
) -> dict[str, Any]:
    """在呼叫端的同一交易內，把本租戶在同一實例彼此不一致的登記收斂為 ``credential_ref``（限 ``MANAGER``）。

    ``expected_credential_refs`` 是該實例全部登記（含已停用）的 ``dataset_id`` 與目前參照，任一筆不符就全部不更新，
    因此並行修復只有一方成功。目標參照由呼叫端指定，本函式不判斷哪一個參照正確。
    登記原本已一致時改用 ``rotate_tenant_credential_ref``。
    參照是秘密的名稱而非金鑰內容，不得傳入 API key。專屬憑證衝突由資料庫觸發器拒絕。
    """
    ctx.require("MANAGER")
    clean_instance = _require_non_empty(instance_id, "instance_id")
    if not isinstance(expected_credential_refs, Mapping) or not expected_credential_refs:
        raise ValueError("expected_credential_refs 必須為非空的 dataset_id 與 credential_ref 對照表")
    expected_refs = {
        _require_non_empty(dataset, "expected_credential_refs 的 dataset_id"):
            _require_non_empty(ref, "expected_credential_refs 的 credential_ref")
        for dataset, ref in expected_credential_refs.items()
    }
    if len(expected_refs) != len(expected_credential_refs):
        raise ValueError("expected_credential_refs 的 dataset_id 重複")
    target_ref = _require_non_empty(credential_ref, "credential_ref")

    current_refs = {row[0]: row[1] for row in _lock_instance_registrations(ctx, clean_instance)}
    if not current_refs:
        raise PermissionError("找不到租戶在此 RAGFlow 實例的登記")
    if current_refs != expected_refs:
        raise PermissionError(
            "expected_credential_refs 與租戶在此 RAGFlow 實例的登記不符，未更新任何登記；"
            "請以 list_tenant_datasets(active_only=False) 重新取得完整現況"
        )
    if len(set(current_refs.values())) == 1:
        raise PermissionError(
            "租戶在此 RAGFlow 實例的登記已使用同一個 credential_ref，未更新任何登記；"
            "需要更換時使用 rotate_tenant_credential_ref"
        )
    _lock_reconcile_keys(ctx, clean_instance, target_ref)
    if _set_instance_credential_ref(ctx, clean_instance, target_ref) != len(current_refs):
        raise RuntimeError("更新筆數與 expected_credential_refs 不符，必須回滾交易")
    ctx.audit(
        "RAGFLOW_CREDENTIAL_RECONCILE",
        ctx.tenant,
        instance_id=clean_instance,
        previous_credential_refs=current_refs,
        credential_ref=target_ref,
        updated_registrations=len(current_refs),
    )
    return {
        "tenant_id": ctx.tenant,
        "instance_id": clean_instance,
        "previous_credential_refs": current_refs,
        "credential_ref": target_ref,
        "dataset_ids": list(current_refs),
    }


def list_tenant_datasets(
    ctx: Any,
    *,
    instance_id: str | None = None,
    dataset_id: str | None = None,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    """查詢當前租戶之 RAGFlow dataset 邊界清單。"""
    if type(active_only) is not bool:
        raise ValueError("active_only 必須為布林值")
    clauses = ["tenant_id = %s"]
    params: list[Any] = [ctx.tenant]
    if instance_id is not None:
        clauses.append("instance_id = %s")
        params.append(_require_non_empty(instance_id, "instance_id"))
    if dataset_id is not None:
        clauses.append("dataset_id = %s")
        params.append(_require_non_empty(dataset_id, "dataset_id"))
    if active_only:
        clauses.append("active = true")
    sql = (
        "SELECT tenant_id, instance_id, dataset_id, isolation_mode, "
        "credential_ref, base_url, embedding_model, active "
        "FROM ragflow_tenant_dataset WHERE "
        + " AND ".join(clauses)
        + " ORDER BY instance_id, dataset_id"
    )
    rows = ctx.conn.execute(sql, tuple(params)).fetchall()
    return [
        {
            "tenant_id": str(row[0]),
            "instance_id": row[1],
            "dataset_id": row[2],
            "isolation_mode": row[3],
            "credential_ref": row[4],
            "base_url": _validate_base_url(row[5]),
            "embedding_model": row[6],
            "active": bool(row[7]),
        }
        for row in rows
    ]


def prepare_source_document_sync(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    instance_id: str,
    dataset_id: str,
    channel: str,
    service_id: str,
    language: str,
    purpose: str,
    source_context_purpose: str,
    visibility: str,
    document_payload: DocumentPayload,
    approval_id: str,
    approved_at: datetime | str,
    effective_from: datetime | str,
    effective_until: datetime | str,
    ingestion_connector: RagflowIngestionConnector,
    store_id: str | None = None,
    trigger_parse: bool = True,
    now: datetime | str | None = None,
) -> SyncDispatchPlan:
    """TX1：驗證授權與批准後，持久化 ``operation_key`` 與 ``DISPATCHING`` 意圖（零外部 I/O）。"""
    ctx.require("MANAGER")
    clean_source_id = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")
    clean_instance = _require_non_empty(instance_id, "instance_id")
    clean_dataset = _require_non_empty(dataset_id, "dataset_id")
    clean_channel = _require_non_empty(channel, "channel")
    if clean_channel not in SUPPORTED_CHANNELS:
        raise ValueError(f"不支援的 channel: {clean_channel}")
    clean_service_id = _require_non_empty(service_id, "service_id")
    clean_language = _require_non_empty(language, "language")
    clean_purpose = _require_non_empty(purpose, "purpose")
    if clean_purpose not in SUPPORTED_PURPOSES:
        raise ValueError(f"不支援的 purpose: {clean_purpose}")
    clean_sc_purpose = _require_non_empty(source_context_purpose, "source_context_purpose")
    if clean_sc_purpose not in RETRIEVABLE_SOURCE_CONTEXT_PURPOSES:
        raise ValueError(f"不允許同步至 RAGFlow 的 source_context_purpose: {clean_sc_purpose}")
    clean_visibility = _require_non_empty(visibility, "visibility")
    if clean_visibility not in SUPPORTED_VISIBILITIES:
        raise ValueError(f"不支援的 visibility: {clean_visibility}")
    if not isinstance(document_payload, DocumentPayload):
        raise ValueError("document_payload 必須為 DocumentPayload 實例")
    if (
        not document_payload.snapshot_verified
        or document_payload.content_size is None
        or document_payload.content_size <= 0
    ):
        raise PermissionError("來源缺少與 source_hash 一致之已驗證快照內容，禁止同步或引用")
    if document_payload.mode == "web" and document_payload.source_uri != document_payload.effective_source_uri:
        raise PermissionError("web 來源之 source_uri 必須與實際抓取之 web_url 完全一致")
    clean_approval_id = _require_uuid(approval_id, "approval_id")
    dt_approved = _require_aware_datetime(approved_at, "approved_at")
    dt_from = _require_aware_datetime(effective_from, "effective_from")
    dt_until = _require_aware_datetime(effective_until, "effective_until")
    if dt_from >= dt_until:
        raise ValueError("effective_from 必須早於 effective_until")
    clean_store_id = ctx.tenant if store_id is None else _require_uuid(store_id, "store_id")
    if clean_store_id != ctx.tenant:
        raise PermissionError("store_id 與當前租戶不符")
    if type(trigger_parse) is not bool:
        raise ValueError("trigger_parse 必須為布林值")
    check_time = datetime.now(timezone.utc) if now is None else _require_aware_datetime(now, "now")

    registered = _resolve_registered_dataset(
        ctx,
        instance_id=clean_instance,
        dataset_id=clean_dataset,
        require_active=True,
    )
    _require_boundary_match(ctx, ingestion_connector, registered=registered)
    boundary_spec = _boundary_from_registered(registered)

    sv_row = ctx.conn.execute(
        """
        SELECT purpose, usage, confirmed, source_revision, observed_at, valid_until,
               source_allowed(id, revision, purpose, 'DERIVE')
        FROM source_version
        WHERE tenant_id = %s AND id = %s AND revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not sv_row:
        raise PermissionError("找不到指定的 source_version")
    sv_purpose, sv_usage, sv_confirmed, sv_source_revision, sv_observed_at, sv_valid_until, sv_derive_allowed = sv_row
    dt_observed = _require_aware_datetime(sv_observed_at, "observed_at")
    if (
        sv_purpose != clean_sc_purpose
        or sv_usage != "ACTIVE"
        or not sv_confirmed
        or not sv_derive_allowed
        or dt_observed > check_time
    ):
        raise PermissionError("來源版本未確認、已撤回、用途不符或缺少衍生索引同意（DERIVE）")
    if sv_valid_until is not None:
        dt_sv_until = _require_aware_datetime(sv_valid_until, "valid_until")
        if dt_sv_until <= check_time or dt_until > dt_sv_until:
            raise PermissionError("同步有效期超過來源版本之 valid_until")

    fact_ok, _, _ = _verify_context_fact_scope(
        ctx,
        source_id=clean_source_id,
        revision=revision,
        channel=clean_channel,
        service_id=clean_service_id,
        effective_from=dt_from,
        effective_until=dt_until,
    )
    if not fact_ok:
        raise PermissionError("context_fact 未涵蓋指定之渠道、服務或有效期間")

    expected_approval_payload = build_sync_approval_payload(
        tenant_id=ctx.tenant,
        store_id=clean_store_id,
        source_id=clean_source_id,
        revision=revision,
        instance_id=clean_instance,
        dataset_id=clean_dataset,
        channel=clean_channel,
        service_id=clean_service_id,
        language=clean_language,
        purpose=clean_purpose,
        source_context_purpose=clean_sc_purpose,
        visibility=clean_visibility,
        source_mode=document_payload.mode,
        source_uri=document_payload.source_uri,
        actual_source_uri=document_payload.effective_source_uri,
        source_hash=document_payload.source_hash,
        document_name=document_payload.document_name,
        effective_from=dt_from,
        effective_until=dt_until,
    )
    approval_ok, verified_approved_at, _ = _verify_sync_approval(
        ctx,
        approval_id=clean_approval_id,
        expected_payload=expected_approval_payload,
        revision=revision,
        check_time=check_time,
        expected_approved_at=dt_approved,
    )
    if not approval_ok or verified_approved_at is None:
        raise PermissionError("找不到有效的來源衍生索引批准，或批准版本／範圍不符、已撤銷或已過期")

    operation_key = build_sync_operation_key(
        tenant_id=ctx.tenant,
        source_id=clean_source_id,
        revision=revision,
        instance_id=clean_instance,
        dataset_id=clean_dataset,
    )
    remote_document_name = build_remote_document_name(document_payload.document_name, operation_key)

    existing_row = ctx.conn.execute(
        """
        SELECT operation_key, upload_state, instance_id, dataset_id, base_url, ragflow_document_id,
               store_id, channel, service_id, language, purpose, source_context_purpose,
               visibility, source_uri, source_hash, document_name, approval_id,
               effective_from, effective_until, index_state, revoked_at,
               metadata_synced, parse_state, parse_attempt, reconcile_version,
               source_mode, snapshot_verified, snapshot_size
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        FOR UPDATE
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()

    action: str
    ragflow_doc_id: str | None = None
    index_state = "LAGGING"
    bound_doc_ids: frozenset[str] = frozenset()
    expected_upload_state = "DISPATCHING"
    metadata_synced = False
    parse_state = "NOT_REQUESTED"
    expected_parse_state = "NOT_REQUESTED"
    parse_attempt = 0
    expected_parse_attempt = 0
    expected_reconcile_version = 0
    effective_trigger_parse = trigger_parse

    if existing_row is None:
        # TX1 獨立提交 DISPATCHING 意圖；外部 I/O 必於此交易提交後執行。
        ctx.conn.execute(
            """
            INSERT INTO ragflow_document_sync (
                tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                operation_key, upload_state, metadata_synced, parse_state, parse_attempt, ragflow_document_id,
                store_id, channel, service_id, language, purpose, source_context_purpose,
                visibility, source_mode, snapshot_verified, snapshot_size,
                source_uri, source_hash, document_name, approval_id, approved_at,
                effective_from, effective_until, index_state
            ) VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s
            )
            """,
            (
                ctx.tenant,
                clean_source_id,
                revision,
                clean_instance,
                clean_dataset,
                boundary_spec.base_url,
                operation_key,
                "DISPATCHING",
                False,
                "NOT_REQUESTED",
                0,
                None,
                clean_store_id,
                clean_channel,
                clean_service_id,
                clean_language,
                clean_purpose,
                clean_sc_purpose,
                clean_visibility,
                document_payload.mode,
                True,
                document_payload.content_size,
                document_payload.source_uri,
                document_payload.source_hash,
                document_payload.document_name,
                clean_approval_id,
                verified_approved_at,
                dt_from,
                dt_until,
                "LAGGING",
            ),
        )
        ctx.audit(
            "RAGFLOW_DOC_SYNC_DISPATCH",
            clean_source_id,
            revision=revision,
            operation_key=operation_key,
            base_url=boundary_spec.base_url,
            upload_state="DISPATCHING",
            parse_state="NOT_REQUESTED",
            parse_attempt=0,
            dispatch_action="UPLOAD",
        )
        action = "UPLOAD"
        expected_upload_state = "DISPATCHING"
    else:
        (
            ex_op_key,
            ex_upload_state,
            ex_inst,
            ex_ds,
            ex_base_url,
            ex_doc_id,
            ex_store_id,
            ex_channel,
            ex_service_id,
            ex_language,
            ex_purpose,
            ex_sc_purpose,
            ex_visibility,
            ex_source_uri,
            ex_source_hash,
            ex_doc_name,
            ex_approval_id,
            ex_eff_from,
            ex_eff_until,
            ex_index_state,
            ex_revoked_at,
            ex_metadata_synced,
            ex_parse_state,
            ex_parse_attempt,
            ex_reconcile_version,
            ex_source_mode,
            ex_snapshot_verified,
            ex_snapshot_size,
        ) = existing_row
        if ex_revoked_at is not None or ex_index_state in ("WITHDRAW_PENDING", "DELETED"):
            raise PermissionError("此來源版本已撤回，禁止重新同步")
        _require_synced_endpoint_match(
            ex_base_url,
            registered_base_url=boundary_spec.base_url,
            connector=ingestion_connector,
        )
        if (
            ex_op_key != operation_key
            or ex_inst != clean_instance
            or ex_ds != clean_dataset
            or str(ex_store_id) != clean_store_id
            or ex_channel != clean_channel
            or ex_service_id != clean_service_id
            or ex_language != clean_language
            or ex_purpose != clean_purpose
            or ex_sc_purpose != clean_sc_purpose
            or ex_visibility != clean_visibility
            or ex_source_mode != document_payload.mode
            or not bool(ex_snapshot_verified)
            or ex_snapshot_size != document_payload.content_size
            or ex_source_uri != document_payload.source_uri
            or ex_source_hash != document_payload.source_hash
            or ex_doc_name != document_payload.document_name
            or str(ex_approval_id) != clean_approval_id
            or _require_aware_datetime(ex_eff_from, "effective_from") != dt_from
            or _require_aware_datetime(ex_eff_until, "effective_until") != dt_until
        ):
            raise PermissionError("既有 operation_key 紀錄與本次同步內容不符，禁止重送")

        index_state = ex_index_state
        metadata_synced = bool(ex_metadata_synced)
        parse_state = str(ex_parse_state)
        expected_parse_state = parse_state
        ex_parse_attempt = int(ex_parse_attempt)
        parse_attempt = ex_parse_attempt
        expected_parse_attempt = ex_parse_attempt
        if ex_upload_state == "UPLOADED" and ex_doc_id:
            ragflow_doc_id = ex_doc_id
            expected_upload_state = "UPLOADED"
            if parse_state in ("DISPATCHING", "UNKNOWN"):
                next_reconcile_version = int(ex_reconcile_version) + 1
                ctx.conn.execute(
                    """
                    UPDATE ragflow_document_sync
                    SET reconcile_version = reconcile_version + 1,
                        updated_at = clock_timestamp()
                    WHERE tenant_id = %s AND source_id = %s AND revision = %s
                    """,
                    (ctx.tenant, clean_source_id, revision),
                )
                expected_reconcile_version = next_reconcile_version
                action = "RECONCILE_PARSE"
            elif not metadata_synced:
                action = "FINALIZE_UPLOADED"
            elif parse_state == "NOT_REQUESTED":
                if trigger_parse:
                    next_parse_attempt = ex_parse_attempt + 1
                    ctx.conn.execute(
                        """
                        UPDATE ragflow_document_sync
                        SET parse_state = 'DISPATCHING',
                            parse_attempt = parse_attempt + 1,
                            reconcile_version = CASE WHEN reconcile_version > 0 THEN reconcile_version + 1 ELSE 0 END,
                            index_state = 'LAGGING',
                            updated_at = clock_timestamp()
                        WHERE tenant_id = %s AND source_id = %s AND revision = %s
                        """,
                        (ctx.tenant, clean_source_id, revision),
                    )
                    ctx.audit(
                        "RAGFLOW_DOC_PARSE_DISPATCH",
                        clean_source_id,
                        revision=revision,
                        operation_key=operation_key,
                        upload_state="UPLOADED",
                        parse_state="DISPATCHING",
                        parse_attempt=next_parse_attempt,
                        dispatch_action="TRIGGER_PARSE",
                    )
                    action = "TRIGGER_PARSE"
                    parse_state = "DISPATCHING"
                    expected_parse_state = "DISPATCHING"
                    parse_attempt = next_parse_attempt
                    expected_parse_attempt = next_parse_attempt
                    index_state = "LAGGING"
                else:
                    action = "ALREADY_SYNCED"
            elif parse_state == "FAILED":
                if trigger_parse:
                    next_parse_attempt = ex_parse_attempt + 1
                    ctx.conn.execute(
                        """
                        UPDATE ragflow_document_sync
                        SET parse_state = 'DISPATCHING',
                            parse_attempt = parse_attempt + 1,
                            reconcile_version = CASE WHEN reconcile_version > 0 THEN reconcile_version + 1 ELSE 0 END,
                            index_state = 'LAGGING',
                            updated_at = clock_timestamp()
                        WHERE tenant_id = %s AND source_id = %s AND revision = %s
                        """,
                        (ctx.tenant, clean_source_id, revision),
                    )
                    ctx.audit(
                        "RAGFLOW_DOC_PARSE_DISPATCH",
                        clean_source_id,
                        revision=revision,
                        operation_key=operation_key,
                        upload_state="UPLOADED",
                        parse_state="DISPATCHING",
                        parse_attempt=next_parse_attempt,
                        dispatch_action="PARSE_RETRY_AFTER_FAILED",
                    )
                    action = "TRIGGER_PARSE"
                    parse_state = "DISPATCHING"
                    expected_parse_state = "DISPATCHING"
                    parse_attempt = next_parse_attempt
                    expected_parse_attempt = next_parse_attempt
                    index_state = "LAGGING"
                else:
                    action = "ALREADY_SYNCED"
            elif parse_state in ("SCHEDULED", "DONE"):
                if ex_index_state in ("PENDING", "INDEXED"):
                    action = "ALREADY_SYNCED"
                else:
                    action = "FINALIZE_UPLOADED"
                    effective_trigger_parse = False
            else:
                raise RuntimeError(f"非預期的 ragflow_document_sync 解析狀態: parse_state={parse_state}")
        elif ex_upload_state in ("DISPATCHING", "UNKNOWN") and not ex_doc_id:
            bound_rows = ctx.conn.execute(
                """
                SELECT ragflow_document_id FROM ragflow_document_sync
                WHERE instance_id = %s AND dataset_id = %s AND base_url = %s
                  AND ragflow_document_id IS NOT NULL
                  AND NOT (tenant_id = %s AND source_id = %s AND revision = %s)
                """,
                (clean_instance, clean_dataset, boundary_spec.base_url, ctx.tenant, clean_source_id, revision),
            ).fetchall()
            bound_doc_ids = frozenset(str(r[0]) for r in bound_rows if r[0])
            action = "RECONCILE_UPLOAD"
            expected_upload_state = ex_upload_state
        elif ex_upload_state == "FAILED" and not ex_doc_id:
            ctx.conn.execute(
                """
                UPDATE ragflow_document_sync
                SET upload_state = 'DISPATCHING',
                    index_state = 'LAGGING',
                    updated_at = clock_timestamp()
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (ctx.tenant, clean_source_id, revision),
            )
            ctx.audit(
                "RAGFLOW_DOC_SYNC_DISPATCH",
                clean_source_id,
                revision=revision,
                operation_key=operation_key,
                upload_state="DISPATCHING",
                parse_state="NOT_REQUESTED",
                dispatch_action="UPLOAD_RETRY_AFTER_FAILED",
            )
            action = "UPLOAD"
            index_state = "LAGGING"
            expected_upload_state = "DISPATCHING"
            metadata_synced = False
            parse_state = "NOT_REQUESTED"
            expected_parse_state = "NOT_REQUESTED"
        else:
            raise RuntimeError(f"非預期的 ragflow_document_sync 狀態: upload_state={ex_upload_state}")

    return SyncDispatchPlan(
        action=action,
        tenant_id=ctx.tenant,
        store_id=clean_store_id,
        source_id=clean_source_id,
        revision=revision,
        source_revision=sv_source_revision,
        instance_id=clean_instance,
        dataset_id=clean_dataset,
        operation_key=operation_key,
        document_name=document_payload.document_name,
        remote_document_name=remote_document_name,
        channel=clean_channel,
        service_id=clean_service_id,
        language=clean_language,
        purpose=clean_purpose,
        source_context_purpose=clean_sc_purpose,
        visibility=clean_visibility,
        source_uri=document_payload.source_uri,
        source_hash=document_payload.source_hash,
        trigger_parse=effective_trigger_parse,
        document_payload=document_payload,
        ragflow_document_id=ragflow_doc_id,
        index_state=index_state,
        bound_doc_ids=bound_doc_ids,
        registered_boundary=boundary_spec,
        expected_upload_state=expected_upload_state,
        source_mode=document_payload.mode,
        snapshot_verified=True,
        snapshot_size=document_payload.content_size,
        metadata_synced=metadata_synced,
        parse_state=parse_state,
        expected_parse_state=expected_parse_state,
        parse_attempt=parse_attempt,
        expected_parse_attempt=expected_parse_attempt,
        expected_reconcile_version=expected_reconcile_version,
        synced_base_url=boundary_spec.base_url,
    )


def execute_source_document_sync_io(
    plan: SyncDispatchPlan,
    *,
    ingestion_connector: RagflowIngestionConnector,
    defer_parse: bool = False,
) -> SyncIoOutcome:
    """Phase 2（無資料庫交易）：執行 RAGFlow 上傳、嚴格對帳、metadata 標記、解析觸發或解析對帳。"""
    _require_boundary_match_plan(ingestion_connector, plan.registered_boundary)
    expected_url = _validate_base_url(plan.synced_base_url or plan.registered_boundary.base_url)
    _require_synced_endpoint_match(
        expected_url,
        registered_base_url=plan.registered_boundary.base_url,
        connector=ingestion_connector,
    )
    if plan.action == "ALREADY_SYNCED":
        return SyncIoOutcome(
            status="SUCCEEDED",
            reason="ALREADY_SYNCED",
            retryable=False,
            upload_state="UPLOADED",
            index_state=plan.index_state,
            ragflow_document_id=plan.ragflow_document_id,
            metadata_synced=plan.metadata_synced,
            parse_state=plan.parse_state,
        )

    if plan.action == "TRIGGER_PARSE":
        assert plan.ragflow_document_id is not None
        parse_res = ingestion_connector.trigger_parse(plan.dataset_id, [plan.ragflow_document_id])
        if parse_res.status == "SUCCEEDED":
            return SyncIoOutcome(
                status="SUCCEEDED",
                reason="OK",
                retryable=False,
                upload_state="UPLOADED",
                index_state="PENDING",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=True,
                parse_state="SCHEDULED",
            )
        if parse_res.status == "UNKNOWN":
            return SyncIoOutcome(
                status="UNKNOWN",
                reason=parse_res.reason,
                retryable=True,
                upload_state="UPLOADED",
                index_state="LAGGING",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=True,
                parse_state="UNKNOWN",
            )
        return SyncIoOutcome(
            status="FAILED",
            reason=parse_res.reason,
            retryable=False,
            upload_state="UPLOADED",
            index_state="FAILED",
            ragflow_document_id=plan.ragflow_document_id,
            metadata_synced=True,
            parse_state="FAILED",
        )

    if plan.action == "RECONCILE_PARSE":
        assert plan.ragflow_document_id is not None
        status_res = ingestion_connector.get_document_status(plan.dataset_id, plan.ragflow_document_id)
        if status_res.status != "SUCCEEDED":
            return SyncIoOutcome(
                status="UNKNOWN",
                reason=f"RECONCILE_PARSE_{status_res.reason}",
                retryable=True,
                upload_state="UPLOADED",
                index_state="LAGGING",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=plan.metadata_synced,
                parse_state="UNKNOWN",
            )
        remote_ds = str(status_res.data.get("dataset_id", ""))
        remote_id = str(status_res.data.get("document_id", ""))
        if remote_ds != plan.dataset_id or remote_id != plan.ragflow_document_id:
            return SyncIoOutcome(
                status="UNKNOWN",
                reason="RECONCILE_PARSE_PROVENANCE_MISMATCH",
                retryable=True,
                upload_state="UPLOADED",
                index_state="LAGGING",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=plan.metadata_synced,
                parse_state="UNKNOWN",
            )
        canonical_status = _read_normalized_ingestion_status(status_res.data).ingestion_status
        if canonical_status in ("CREATED", "SCHEDULED", "RUNNING"):
            return SyncIoOutcome(
                status="SUCCEEDED",
                reason="PARSE_ALREADY_RUNNING",
                retryable=False,
                upload_state="UPLOADED",
                index_state="PENDING",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=plan.metadata_synced,
                parse_state="SCHEDULED",
            )
        if canonical_status == "COMPLETED":
            return SyncIoOutcome(
                status="SUCCEEDED",
                reason="PARSE_ALREADY_DONE",
                retryable=False,
                upload_state="UPLOADED",
                index_state="PENDING",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=plan.metadata_synced,
                parse_state="DONE",
            )
        if canonical_status == "FAILED":
            return SyncIoOutcome(
                status="FAILED",
                reason="REMOTE_PARSE_FAILED",
                retryable=True,
                upload_state="UPLOADED",
                index_state="FAILED",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=plan.metadata_synced,
                parse_state="FAILED",
            )
        if canonical_status == "STOPPED":
            return SyncIoOutcome(
                status="FAILED",
                reason="REMOTE_PARSE_CANCELLED",
                retryable=True,
                upload_state="UPLOADED",
                index_state="FAILED",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=plan.metadata_synced,
                parse_state="FAILED",
            )
        if canonical_status == "STOPPING":
            return SyncIoOutcome(
                status="UNKNOWN",
                reason="PARSE_STOPPING",
                retryable=True,
                upload_state="UPLOADED",
                index_state="LAGGING",
                ragflow_document_id=plan.ragflow_document_id,
                metadata_synced=plan.metadata_synced,
                parse_state="UNKNOWN",
            )
        return SyncIoOutcome(
            status="UNKNOWN",
            reason="PARSE_STATUS_UNCONFIRMED",
            retryable=True,
            upload_state="UPLOADED",
            index_state="LAGGING",
            ragflow_document_id=plan.ragflow_document_id,
            metadata_synced=plan.metadata_synced,
            parse_state="UNKNOWN",
        )

    ragflow_doc_id: str | None = None
    remote_parse_state = plan.parse_state
    remote_parse_unconfirmed_reason: str | None = None
    remote_failed_index_state = "LAGGING"
    if plan.action == "FINALIZE_UPLOADED":
        ragflow_doc_id = plan.ragflow_document_id
    elif plan.action == "RECONCILE_UPLOAD":
        list_res = ingestion_connector.list_documents(
            plan.dataset_id, name=plan.remote_document_name
        )
        # 引擎明確回報查無此檔名時等同零筆清單，由下方的零筆分支判定。
        if list_res.status != "SUCCEEDED" and not _reports_document_absent(list_res, plan.remote_document_name):
            return SyncIoOutcome(
                status="UNKNOWN",
                reason=f"RECONCILE_LIST_{list_res.reason}",
                retryable=True,
                upload_state="UNKNOWN",
                index_state="LAGGING",
                ragflow_document_id=None,
                metadata_synced=False,
                parse_state="NOT_REQUESTED",
            )
        expected_size = plan.document_payload.content_size
        docs = list_res.data.get("docs", [])
        matches = _match_remote_documents_for_reconcile(
            docs,
            operation_key=plan.operation_key,
            remote_document_name=plan.remote_document_name,
            source_hash=plan.source_hash,
            revision=plan.revision,
            expected_size=expected_size,
            bound_doc_ids=plan.bound_doc_ids,
            expected_dataset_id=plan.dataset_id,
        )
        if len(matches) == 0:
            # 單次清單缺席不可證明遠端未收件；嚴禁重送 POST，保持 UNKNOWN。
            return SyncIoOutcome(
                status="UNKNOWN",
                reason="REMOTE_DOCUMENT_NOT_CONFIRMED",
                retryable=True,
                upload_state="UNKNOWN",
                index_state="LAGGING",
                ragflow_document_id=None,
                metadata_synced=False,
                parse_state="NOT_REQUESTED",
            )
        if len(matches) > 1:
            return SyncIoOutcome(
                status="UNKNOWN",
                reason="AMBIGUOUS_REMOTE_DOCUMENT",
                retryable=False,
                upload_state="UNKNOWN",
                index_state="LAGGING",
                ragflow_document_id=None,
                metadata_synced=False,
                parse_state="NOT_REQUESTED",
            )
        ragflow_doc_id = matches[0]
        matched_doc = next((item for item in docs if str(item.get("id", "")).strip() == ragflow_doc_id), None)
        if isinstance(matched_doc, Mapping):
            norm_status = _read_normalized_ingestion_status(matched_doc)
            if norm_status.ingestion_status in ("CREATED", "SCHEDULED", "RUNNING"):
                remote_parse_state = "SCHEDULED"
            elif norm_status.ingestion_status == "COMPLETED":
                remote_parse_state = "DONE"
            elif norm_status.ingestion_status == "FAILED":
                remote_parse_state = "FAILED"
                remote_failed_index_state = "FAILED"
            elif norm_status.ingestion_status == "STOPPED":
                remote_parse_state = "FAILED"
                remote_failed_index_state = "LAGGING"
            elif norm_status.ingestion_status == "STOPPING":
                remote_parse_state = "UNKNOWN"
                remote_parse_unconfirmed_reason = "PARSE_STOPPING"
            elif norm_status.ingestion_status == "UNKNOWN" and norm_status.status_source != "missing":
                remote_parse_state = "UNKNOWN"
                remote_parse_unconfirmed_reason = "PARSE_STATUS_UNCONFIRMED"
    elif plan.action == "UPLOAD":
        upload_res = ingestion_connector.upload_document(
            plan.dataset_id,
            plan.document_payload,
            operation_key=plan.operation_key,
        )
        if upload_res.status != "SUCCEEDED":
            new_upload_state = "UNKNOWN" if upload_res.status == "UNKNOWN" else "FAILED"
            new_index_state = "LAGGING" if upload_res.status == "UNKNOWN" else "FAILED"
            return SyncIoOutcome(
                status=upload_res.status,
                reason=upload_res.reason,
                retryable=upload_res.retryable,
                upload_state=new_upload_state,
                index_state=new_index_state,
                ragflow_document_id=None,
                metadata_synced=False,
                parse_state="NOT_REQUESTED",
            )
        try:
            ragflow_doc_id = _extract_uploaded_document_id(upload_res.data.get("raw_data"))
        except ValueError:
            return SyncIoOutcome(
                status="UNKNOWN",
                reason="INVALID_UPLOAD_DOCUMENT_ID",
                retryable=True,
                upload_state="UNKNOWN",
                index_state="LAGGING",
                ragflow_document_id=None,
                metadata_synced=False,
                parse_state="NOT_REQUESTED",
            )
    else:
        raise ValueError(f"不支援的 SyncDispatchPlan.action: {plan.action}")

    assert ragflow_doc_id is not None
    meta_fields: dict[str, Any] = {
        "operation_key": plan.operation_key,
        "document_name": plan.document_name,
        "tenant_id": plan.tenant_id,
        "store_id": plan.store_id,
        "source_id": plan.source_id,
        "revision": plan.revision,
        "source_revision": plan.source_revision,
        "source_mode": plan.source_mode,
        "channel": plan.channel,
        "service_id": plan.service_id,
        "language": plan.language,
        "purpose": plan.purpose,
        "source_context_purpose": plan.source_context_purpose,
        "visibility": plan.visibility,
        "source_uri": plan.source_uri,
        "source_hash": plan.source_hash,
    }
    if plan.snapshot_size is not None:
        meta_fields["snapshot_size"] = plan.snapshot_size
    meta_res = ingestion_connector.update_document_metadata(
        plan.dataset_id,
        ragflow_doc_id,
        meta_fields=meta_fields,
        enabled=1,
    )
    if meta_res.status == "UNKNOWN":
        return SyncIoOutcome(
            status="UNKNOWN",
            reason=meta_res.reason,
            retryable=True,
            upload_state="UPLOADED",
            index_state="LAGGING",
            ragflow_document_id=ragflow_doc_id,
            metadata_synced=False,
            parse_state=remote_parse_state,
        )
    if meta_res.status == "FAILED":
        return SyncIoOutcome(
            status="FAILED",
            reason=meta_res.reason,
            retryable=False,
            upload_state="UPLOADED",
            index_state="FAILED",
            ragflow_document_id=ragflow_doc_id,
            metadata_synced=False,
            parse_state=remote_parse_state,
        )

    if remote_parse_state in ("SCHEDULED", "DONE"):
        return SyncIoOutcome(
            status="SUCCEEDED",
            reason="OK",
            retryable=False,
            upload_state="UPLOADED",
            index_state="PENDING",
            ragflow_document_id=ragflow_doc_id,
            metadata_synced=True,
            parse_state=remote_parse_state,
        )
    if remote_parse_state == "UNKNOWN":
        return SyncIoOutcome(
            status="UNKNOWN",
            reason=remote_parse_unconfirmed_reason or "PARSE_STATUS_UNCONFIRMED",
            retryable=True,
            upload_state="UPLOADED",
            index_state="LAGGING",
            ragflow_document_id=ragflow_doc_id,
            metadata_synced=True,
            parse_state="UNKNOWN",
        )
    if not plan.trigger_parse or defer_parse:
        return SyncIoOutcome(
            status="SUCCEEDED",
            reason="UPLOADED_PARSE_NOT_REQUESTED",
            retryable=False,
            upload_state="UPLOADED",
            index_state=remote_failed_index_state if remote_parse_state == "FAILED" else "LAGGING",
            ragflow_document_id=ragflow_doc_id,
            metadata_synced=True,
            parse_state=remote_parse_state,
        )

    parse_res = ingestion_connector.trigger_parse(plan.dataset_id, [ragflow_doc_id])
    if parse_res.status == "UNKNOWN":
        return SyncIoOutcome(
            status="UNKNOWN",
            reason=parse_res.reason,
            retryable=True,
            upload_state="UPLOADED",
            index_state="LAGGING",
            ragflow_document_id=ragflow_doc_id,
            metadata_synced=True,
            parse_state="UNKNOWN",
        )
    if parse_res.status == "FAILED":
        return SyncIoOutcome(
            status="FAILED",
            reason=parse_res.reason,
            retryable=False,
            upload_state="UPLOADED",
            index_state="FAILED",
            ragflow_document_id=ragflow_doc_id,
            metadata_synced=True,
            parse_state="FAILED",
        )
    return SyncIoOutcome(
        status="SUCCEEDED",
        reason="OK",
        retryable=False,
        upload_state="UPLOADED",
        index_state="PENDING",
        ragflow_document_id=ragflow_doc_id,
        metadata_synced=True,
        parse_state="SCHEDULED",
    )


def commit_source_document_sync_result(
    ctx: Any,
    *,
    plan: SyncDispatchPlan,
    outcome: SyncIoOutcome,
    prepare_parse_dispatch: bool = False,
) -> dict[str, Any]:
    """TX2／TX3：重開命令並複核身分後回寫同步結果；必要時於送出解析前耐久提交 ``DISPATCHING``。"""
    ctx.require("MANAGER")
    if ctx.tenant != plan.tenant_id:
        raise PermissionError("同步結果回寫之租戶與目前執行上下文不符")
    registered = _resolve_registered_dataset(
        ctx,
        instance_id=plan.instance_id,
        dataset_id=plan.dataset_id,
        require_active=False,
    )
    row = ctx.conn.execute(
        """
        SELECT operation_key, base_url, upload_state, ragflow_document_id, index_state, revoked_at,
               metadata_synced, parse_state, parse_attempt, reconcile_version
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        FOR UPDATE
        """,
        (ctx.tenant, plan.source_id, plan.revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到對應的 ragflow_document_sync 紀錄")
    (
        cur_op_key,
        cur_base_url,
        cur_upload_state,
        cur_doc_id,
        cur_index_state,
        cur_revoked_at,
        cur_metadata_synced,
        cur_parse_state,
        cur_parse_attempt,
        cur_reconcile_version,
    ) = row
    expected_url = _validate_base_url(plan.synced_base_url or plan.registered_boundary.base_url)
    _require_synced_endpoint_match(expected_url, registered_base_url=plan.registered_boundary.base_url)
    _require_synced_endpoint_match(cur_base_url, registered_base_url=registered["base_url"])
    _require_synced_endpoint_match(expected_url, registered_base_url=cur_base_url)
    cur_metadata_synced = bool(cur_metadata_synced)
    cur_parse_state = str(cur_parse_state)
    cur_parse_attempt = int(cur_parse_attempt)
    cur_reconcile_version = int(cur_reconcile_version)
    if cur_op_key != plan.operation_key:
        raise PermissionError("ragflow_document_sync operation_key 與原計畫不符")

    def _stale_sync_return() -> dict[str, Any]:
        if cur_upload_state == "UPLOADED" and cur_doc_id:
            if cur_index_state == "INDEXED":
                resolved_status = "SUCCEEDED"
                resolved_retryable = False
            elif cur_parse_state in ("DISPATCHING", "UNKNOWN"):
                resolved_status = "UNKNOWN"
                resolved_retryable = True
            elif cur_parse_state in ("SCHEDULED", "DONE") and cur_index_state == "PENDING":
                resolved_status = "SUCCEEDED"
                resolved_retryable = False
            elif cur_metadata_synced and cur_parse_state == "NOT_REQUESTED":
                resolved_status = "SUCCEEDED"
                resolved_retryable = False
            elif cur_index_state == "LAGGING":
                resolved_status = "UNKNOWN"
                resolved_retryable = True
            else:
                resolved_status = "FAILED"
                resolved_retryable = False
        elif cur_upload_state == "FAILED":
            resolved_status = "FAILED"
            resolved_retryable = False
        else:
            resolved_status = "UNKNOWN"
            resolved_retryable = True
        ctx.audit(
            "RAGFLOW_DOC_SYNC",
            plan.source_id,
            revision=plan.revision,
            operation_key=plan.operation_key,
            upload_state=cur_upload_state,
            metadata_synced=cur_metadata_synced,
            parse_state=cur_parse_state,
            parse_attempt=cur_parse_attempt,
            expected_parse_attempt=plan.expected_parse_attempt,
            reconcile_version=cur_reconcile_version,
            expected_reconcile_version=plan.expected_reconcile_version,
            instance_id=plan.instance_id,
            dataset_id=plan.dataset_id,
            ragflow_document_id=cur_doc_id,
            index_state=cur_index_state,
            status=resolved_status,
            reason="STALE_RESULT_IGNORED",
            ignored_outcome_status=outcome.status,
            ignored_outcome_reason=outcome.reason,
            ignored_upload_state=outcome.upload_state,
            ignored_parse_state=outcome.parse_state,
            ignored_index_state=outcome.index_state,
        )
        return {
            "status": resolved_status,
            "reason": "STALE_RESULT_IGNORED",
            "retryable": resolved_retryable,
            "operation_key": plan.operation_key,
            "upload_state": cur_upload_state,
            "metadata_synced": cur_metadata_synced,
            "parse_state": cur_parse_state,
            "parse_attempt": cur_parse_attempt,
            "source_id": plan.source_id,
            "revision": plan.revision,
            "instance_id": plan.instance_id,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": cur_doc_id,
            "index_state": cur_index_state,
        }

    if cur_revoked_at is not None or cur_index_state in ("WITHDRAW_PENDING", "DELETED"):
        resolved_doc_id = cur_doc_id or outcome.ragflow_document_id
        if outcome.ragflow_document_id and not cur_doc_id:
            ctx.conn.execute(
                """
                UPDATE ragflow_document_sync
                SET ragflow_document_id = %s,
                    upload_state = 'UPLOADED',
                    updated_at = clock_timestamp()
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (outcome.ragflow_document_id, ctx.tenant, plan.source_id, plan.revision),
            )
        final_upload_state = "UPLOADED" if resolved_doc_id else cur_upload_state
        ctx.audit(
            "RAGFLOW_DOC_SYNC",
            plan.source_id,
            revision=plan.revision,
            operation_key=plan.operation_key,
            upload_state=final_upload_state,
            metadata_synced=cur_metadata_synced,
            parse_state=cur_parse_state,
            parse_attempt=cur_parse_attempt,
            instance_id=plan.instance_id,
            dataset_id=plan.dataset_id,
            ragflow_document_id=resolved_doc_id,
            index_state=cur_index_state,
            status="SKIPPED_WITHDRAWN",
            reason="CONCURRENT_WITHDRAWAL",
        )
        return {
            "status": "SKIPPED_WITHDRAWN",
            "reason": "CONCURRENT_WITHDRAWAL",
            "retryable": False,
            "operation_key": plan.operation_key,
            "upload_state": final_upload_state,
            "metadata_synced": cur_metadata_synced,
            "parse_state": cur_parse_state,
            "parse_attempt": cur_parse_attempt,
            "source_id": plan.source_id,
            "revision": plan.revision,
            "instance_id": plan.instance_id,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": resolved_doc_id,
            "index_state": cur_index_state,
        }

    new_metadata_synced = cur_metadata_synced or bool(outcome.metadata_synced)
    new_parse_state = cur_parse_state
    new_parse_attempt = cur_parse_attempt
    new_index_state = outcome.index_state
    new_status = outcome.status
    new_reason = outcome.reason
    new_retryable = outcome.retryable

    if cur_upload_state == "UPLOADED" or cur_doc_id is not None:
        if outcome.upload_state != "UPLOADED" or not outcome.ragflow_document_id:
            return _stale_sync_return()
        if cur_doc_id is not None and outcome.ragflow_document_id != cur_doc_id:
            return _stale_sync_return()
        if cur_index_state == "INDEXED":
            return _stale_sync_return()

        target_doc_id = cur_doc_id or outcome.ragflow_document_id
        if plan.action == "TRIGGER_PARSE":
            if (
                cur_parse_attempt != plan.expected_parse_attempt
                or cur_parse_state not in ("DISPATCHING", "UNKNOWN")
            ):
                return _stale_sync_return()
            new_parse_state = outcome.parse_state
        elif plan.action == "RECONCILE_PARSE":
            if (
                cur_parse_attempt != plan.expected_parse_attempt
                or cur_parse_state not in ("DISPATCHING", "UNKNOWN")
                or plan.expected_reconcile_version < 1
                or cur_reconcile_version != plan.expected_reconcile_version
            ):
                return _stale_sync_return()
            new_parse_state = outcome.parse_state
        else:
            # UPLOAD / RECONCILE_UPLOAD / FINALIZE_UPLOADED
            if cur_parse_attempt != plan.expected_parse_attempt:
                return _stale_sync_return()
            if cur_parse_state in ("DISPATCHING", "UNKNOWN"):
                return _stale_sync_return()
            if cur_parse_state in ("SCHEDULED", "DONE"):
                if outcome.parse_state in ("SCHEDULED", "DONE") and _PARSE_STATE_RANK.get(
                    outcome.parse_state, -1
                ) >= _PARSE_STATE_RANK.get(cur_parse_state, -1):
                    new_parse_state = outcome.parse_state
                elif not cur_metadata_synced and outcome.metadata_synced:
                    new_parse_state = cur_parse_state
                    if new_index_state == "LAGGING":
                        new_index_state = "PENDING"
                else:
                    return _stale_sync_return()
            elif cur_index_state in ("PENDING", "INDEXED"):
                return _stale_sync_return()
            else:
                if outcome.parse_state == "FAILED" and cur_parse_state != "NOT_REQUESTED":
                    return _stale_sync_return()
                parse_advances = _PARSE_STATE_RANK.get(outcome.parse_state, -1) > _PARSE_STATE_RANK.get(
                    cur_parse_state, -1
                )
                idx_advances = _SYNC_INDEX_STATE_RANK.get(outcome.index_state, -1) > _SYNC_INDEX_STATE_RANK.get(
                    cur_index_state, -1
                )
                meta_advances = (not cur_metadata_synced) and bool(outcome.metadata_synced)
                same_finalize = (
                    plan.action == "FINALIZE_UPLOADED"
                    and plan.ragflow_document_id == cur_doc_id
                    and plan.index_state == cur_index_state
                )
                if not (parse_advances or idx_advances or meta_advances or same_finalize):
                    return _stale_sync_return()
                new_parse_state = (
                    outcome.parse_state
                    if parse_advances
                    else (cur_parse_state if outcome.parse_state == "NOT_REQUESTED" else outcome.parse_state)
                )

        if new_parse_state == "UNKNOWN" and new_parse_attempt < 1:
            new_parse_attempt = 1

        if (
            prepare_parse_dispatch
            and new_status == "SUCCEEDED"
            and new_metadata_synced
            and new_parse_state in ("NOT_REQUESTED", "FAILED")
        ):
            new_parse_state = "DISPATCHING"
            new_parse_attempt = cur_parse_attempt + 1
            new_index_state = "LAGGING"
            new_reason = "PARSE_DISPATCH_PREPARED"
            ctx.audit(
                "RAGFLOW_DOC_PARSE_DISPATCH",
                plan.source_id,
                revision=plan.revision,
                operation_key=plan.operation_key,
                upload_state="UPLOADED",
                parse_state="DISPATCHING",
                parse_attempt=new_parse_attempt,
                dispatch_action="TRIGGER_PARSE",
            )

        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET ragflow_document_id = %s,
                upload_state = 'UPLOADED',
                metadata_synced = %s,
                parse_state = %s,
                parse_attempt = %s,
                reconcile_version = CASE WHEN reconcile_version > 0 THEN reconcile_version + 1 ELSE 0 END,
                index_state = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (
                target_doc_id,
                new_metadata_synced,
                new_parse_state,
                new_parse_attempt,
                new_index_state,
                ctx.tenant,
                plan.source_id,
                plan.revision,
            ),
        )
        final_doc_id: str | None = target_doc_id
    elif outcome.upload_state == "UPLOADED" and outcome.ragflow_document_id:
        new_parse_state = outcome.parse_state
        new_metadata_synced = bool(outcome.metadata_synced)
        if new_parse_state == "UNKNOWN" and new_parse_attempt < 1:
            new_parse_attempt = 1
        if (
            prepare_parse_dispatch
            and new_status == "SUCCEEDED"
            and new_metadata_synced
            and new_parse_state in ("NOT_REQUESTED", "FAILED")
        ):
            new_parse_state = "DISPATCHING"
            new_parse_attempt = cur_parse_attempt + 1
            new_index_state = "LAGGING"
            new_reason = "PARSE_DISPATCH_PREPARED"
            ctx.audit(
                "RAGFLOW_DOC_PARSE_DISPATCH",
                plan.source_id,
                revision=plan.revision,
                operation_key=plan.operation_key,
                upload_state="UPLOADED",
                parse_state="DISPATCHING",
                parse_attempt=new_parse_attempt,
                dispatch_action="TRIGGER_PARSE",
            )
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET ragflow_document_id = %s,
                upload_state = 'UPLOADED',
                metadata_synced = %s,
                parse_state = %s,
                parse_attempt = %s,
                index_state = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (
                outcome.ragflow_document_id,
                new_metadata_synced,
                new_parse_state,
                new_parse_attempt,
                new_index_state,
                ctx.tenant,
                plan.source_id,
                plan.revision,
            ),
        )
        final_doc_id = outcome.ragflow_document_id
    elif outcome.upload_state == "FAILED":
        if not (plan.action == "UPLOAD" and cur_upload_state == "DISPATCHING"):
            return _stale_sync_return()
        new_metadata_synced = False
        new_parse_state = "NOT_REQUESTED"
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET upload_state = %s,
                index_state = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (
                outcome.upload_state,
                outcome.index_state,
                ctx.tenant,
                plan.source_id,
                plan.revision,
            ),
        )
        final_doc_id = None
    else:
        new_metadata_synced = False
        new_parse_state = "NOT_REQUESTED"
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET upload_state = %s,
                index_state = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (
                outcome.upload_state,
                outcome.index_state,
                ctx.tenant,
                plan.source_id,
                plan.revision,
            ),
        )
        final_doc_id = None

    ctx.audit(
        "RAGFLOW_DOC_SYNC",
        plan.source_id,
        revision=plan.revision,
        operation_key=plan.operation_key,
        upload_state=outcome.upload_state,
        metadata_synced=new_metadata_synced,
        parse_state=new_parse_state,
        parse_attempt=new_parse_attempt,
        instance_id=plan.instance_id,
        dataset_id=plan.dataset_id,
        ragflow_document_id=final_doc_id,
        index_state=new_index_state,
        status=new_status,
        reason=new_reason,
    )
    return {
        "status": new_status,
        "reason": new_reason,
        "retryable": new_retryable,
        "operation_key": plan.operation_key,
        "upload_state": outcome.upload_state,
        "metadata_synced": new_metadata_synced,
        "parse_state": new_parse_state,
        "parse_attempt": new_parse_attempt,
        "source_id": plan.source_id,
        "revision": plan.revision,
        "instance_id": plan.instance_id,
        "dataset_id": plan.dataset_id,
        "ragflow_document_id": final_doc_id,
        "index_state": new_index_state,
    }


def sync_source_document(
    session: Any,
    scope: Any,
    *,
    source_id: str,
    revision: int,
    instance_id: str,
    dataset_id: str,
    channel: str,
    service_id: str,
    language: str,
    purpose: str,
    source_context_purpose: str,
    visibility: str,
    document_payload: DocumentPayload,
    approval_id: str,
    approved_at: datetime | str,
    effective_from: datetime | str,
    effective_until: datetime | str,
    ingestion_connector: RagflowIngestionConnector,
    store_id: str | None = None,
    trigger_parse: bool = True,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """多段式同步：提交意圖 → 交易外執行上傳／PATCH → 提交解析送出意圖 → 交易外觸發／對帳解析 → 複核回寫。"""
    _require_session_command(session)
    with session.command(scope) as ctx:
        plan = prepare_source_document_sync(
            ctx,
            source_id=source_id,
            revision=revision,
            instance_id=instance_id,
            dataset_id=dataset_id,
            channel=channel,
            service_id=service_id,
            language=language,
            purpose=purpose,
            source_context_purpose=source_context_purpose,
            visibility=visibility,
            document_payload=document_payload,
            approval_id=approval_id,
            approved_at=approved_at,
            effective_from=effective_from,
            effective_until=effective_until,
            ingestion_connector=ingestion_connector,
            store_id=store_id,
            trigger_parse=trigger_parse,
            now=now,
        )
    if plan.action == "ALREADY_SYNCED":
        return {
            "status": "SUCCEEDED",
            "reason": "ALREADY_SYNCED",
            "retryable": False,
            "operation_key": plan.operation_key,
            "upload_state": "UPLOADED",
            "metadata_synced": plan.metadata_synced,
            "parse_state": plan.parse_state,
            "parse_attempt": plan.parse_attempt,
            "source_id": plan.source_id,
            "revision": plan.revision,
            "instance_id": plan.instance_id,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": plan.ragflow_document_id,
            "index_state": plan.index_state,
        }
    if plan.action in ("TRIGGER_PARSE", "RECONCILE_PARSE"):
        _assert_session_connection_idle(session)
        parse_outcome = execute_source_document_sync_io(plan, ingestion_connector=ingestion_connector)
        with session.command(scope) as ctx:
            return commit_source_document_sync_result(ctx, plan=plan, outcome=parse_outcome)

    _assert_session_connection_idle(session)
    upload_outcome = execute_source_document_sync_io(
        plan,
        ingestion_connector=ingestion_connector,
        defer_parse=True,
    )
    with session.command(scope) as ctx:
        mid_res = commit_source_document_sync_result(
            ctx,
            plan=plan,
            outcome=upload_outcome,
            prepare_parse_dispatch=plan.trigger_parse,
        )
    if (
        plan.trigger_parse
        and mid_res.get("status") == "SUCCEEDED"
        and mid_res.get("parse_state") == "DISPATCHING"
        and mid_res.get("ragflow_document_id")
    ):
        _assert_session_connection_idle(session)
        parse_plan = replace(
            plan,
            action="TRIGGER_PARSE",
            ragflow_document_id=mid_res["ragflow_document_id"],
            metadata_synced=True,
            parse_state="DISPATCHING",
            expected_upload_state="UPLOADED",
            expected_parse_state="DISPATCHING",
            parse_attempt=int(mid_res["parse_attempt"]),
            expected_parse_attempt=int(mid_res["parse_attempt"]),
        )
        parse_outcome = execute_source_document_sync_io(
            parse_plan,
            ingestion_connector=ingestion_connector,
        )
        with session.command(scope) as ctx:
            return commit_source_document_sync_result(ctx, plan=parse_plan, outcome=parse_outcome)
    return mid_res


def prepare_document_index_reconcile(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    ingestion_connector: RagflowIngestionConnector,
    now: datetime | str | None = None,
) -> ReconcileIndexPlan:
    """TX1：驗證據點權限、實例邊界與衍生同意，建立對帳計畫（零外部 I/O）。"""
    ctx.require("MANAGER")
    clean_source_id = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")
    indexed_at = (
        datetime.now(timezone.utc)
        if now is None
        else _require_aware_datetime(now, "now")
    )

    row = ctx.conn.execute(
        """
        SELECT d.instance_id, d.dataset_id, d.base_url, d.ragflow_document_id, d.upload_state,
               d.store_id, d.channel, d.service_id, d.language, d.purpose,
               d.source_context_purpose, d.visibility, d.document_name,
               d.source_uri, d.source_hash, d.index_state, d.revoked_at,
               v.source_revision, v.usage, v.confirmed,
               source_allowed(v.id, v.revision, v.purpose, 'DERIVE'),
               d.operation_key, d.source_mode, d.snapshot_verified, d.snapshot_size,
               d.parse_state, d.parse_attempt, d.reconcile_version
        FROM ragflow_document_sync d
        JOIN source_version v
          ON (d.tenant_id, d.source_id, d.revision) = (v.tenant_id, v.id, v.revision)
        WHERE d.tenant_id = %s AND d.source_id = %s AND d.revision = %s
        FOR UPDATE OF d
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")

    (
        instance_id,
        dataset_id,
        row_base_url,
        ragflow_doc_id,
        upload_state,
        store_id,
        channel,
        service_id,
        language,
        purpose,
        source_context_purpose,
        visibility,
        document_name,
        source_uri,
        source_hash,
        current_state,
        revoked_at,
        source_revision,
        usage,
        confirmed,
        derive_allowed,
        operation_key,
        source_mode,
        snapshot_verified,
        snapshot_size,
        raw_parse_state,
        raw_parse_attempt,
        raw_reconcile_version,
    ) = row
    synced_base_url = _validate_base_url(row_base_url)
    source_mode = str(source_mode)
    snapshot_verified = bool(snapshot_verified)
    snapshot_size = int(snapshot_size) if snapshot_size is not None else None
    parse_state = str(raw_parse_state)
    parse_attempt = int(raw_parse_attempt)
    reconcile_version = int(raw_reconcile_version)
    remote_document_name = build_remote_document_name(document_name, operation_key)

    if revoked_at is not None or current_state in ("WITHDRAW_PENDING", "DELETED") or usage != "ACTIVE":
        return ReconcileIndexPlan(
            action="EARLY_RETURN",
            tenant_id=ctx.tenant,
            store_id=str(store_id),
            source_id=clean_source_id,
            revision=revision,
            source_revision=source_revision,
            instance_id=instance_id,
            dataset_id=dataset_id,
            operation_key=operation_key,
            ragflow_document_id=ragflow_doc_id,
            document_name=document_name,
            remote_document_name=remote_document_name,
            source_uri=source_uri,
            source_hash=source_hash,
            channel=channel,
            service_id=service_id,
            language=language,
            purpose=purpose,
            source_context_purpose=source_context_purpose,
            visibility=visibility,
            indexed_at=indexed_at,
            registered_boundary=None,
            early_result={
                "status": "SKIPPED_WITHDRAWN",
                "reason": "DOCUMENT_WITHDRAWN_OR_INACTIVE",
                "retryable": False,
                "source_id": clean_source_id,
                "revision": revision,
                "dataset_id": dataset_id,
                "ragflow_document_id": ragflow_doc_id,
                "index_state": current_state,
                "reconcile_version": reconcile_version,
            },
            source_mode=source_mode,
            snapshot_verified=snapshot_verified,
            snapshot_size=snapshot_size,
            parse_state=parse_state,
            expected_parse_state=parse_state,
            expected_parse_attempt=parse_attempt,
            expected_index_state=current_state,
            reconcile_version=reconcile_version,
            expected_reconcile_version=reconcile_version,
            synced_base_url=synced_base_url,
        )

    registered = _resolve_registered_dataset(
        ctx,
        instance_id=instance_id,
        dataset_id=dataset_id,
        require_active=True,
    )
    _require_synced_endpoint_match(
        synced_base_url,
        registered_base_url=registered["base_url"],
        connector=ingestion_connector,
    )
    _require_boundary_match(ctx, ingestion_connector, registered=registered)
    boundary_spec = _boundary_from_registered(registered)

    web_uri_invalid = False
    if source_mode == "web":
        try:
            validate_external_web_url(source_uri)
        except UnsafeSourceUrlError:
            web_uri_invalid = True
    if not snapshot_verified or web_uri_invalid:
        can_bump_rv = upload_state == "UPLOADED" and bool(ragflow_doc_id)
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=clean_source_id,
            revision=revision,
            new_state="LAGGING",
            bump_reconcile_version=can_bump_rv,
        )
        next_rv = reconcile_version + 1 if can_bump_rv else reconcile_version
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            clean_source_id,
            revision=revision,
            index_state="LAGGING",
            reconcile_version=next_rv,
            reason="SNAPSHOT_NOT_VERIFIED",
        )
        return ReconcileIndexPlan(
            action="EARLY_RETURN",
            tenant_id=ctx.tenant,
            store_id=str(store_id),
            source_id=clean_source_id,
            revision=revision,
            source_revision=source_revision,
            instance_id=instance_id,
            dataset_id=dataset_id,
            operation_key=operation_key,
            ragflow_document_id=ragflow_doc_id,
            document_name=document_name,
            remote_document_name=remote_document_name,
            source_uri=source_uri,
            source_hash=source_hash,
            channel=channel,
            service_id=service_id,
            language=language,
            purpose=purpose,
            source_context_purpose=source_context_purpose,
            visibility=visibility,
            indexed_at=indexed_at,
            registered_boundary=boundary_spec,
            early_result={
                "status": "FAILED",
                "reason": "SNAPSHOT_NOT_VERIFIED",
                "retryable": False,
                "source_id": clean_source_id,
                "revision": revision,
                "dataset_id": dataset_id,
                "ragflow_document_id": ragflow_doc_id,
                "index_state": "LAGGING",
                "reconcile_version": next_rv,
            },
            source_mode=source_mode,
            snapshot_verified=snapshot_verified,
            snapshot_size=snapshot_size,
            parse_state=parse_state,
            expected_parse_state=parse_state,
            expected_parse_attempt=parse_attempt,
            expected_index_state=current_state,
            reconcile_version=next_rv,
            expected_reconcile_version=next_rv,
            synced_base_url=synced_base_url,
        )

    if not confirmed or not derive_allowed:
        can_bump_rv = upload_state == "UPLOADED" and bool(ragflow_doc_id)
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=clean_source_id,
            revision=revision,
            new_state="LAGGING",
            bump_reconcile_version=can_bump_rv,
        )
        next_rv = reconcile_version + 1 if can_bump_rv else reconcile_version
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            clean_source_id,
            revision=revision,
            index_state="LAGGING",
            reconcile_version=next_rv,
            reason="SOURCE_NOT_AUTHORIZED_FOR_DERIVE",
        )
        return ReconcileIndexPlan(
            action="EARLY_RETURN",
            tenant_id=ctx.tenant,
            store_id=str(store_id),
            source_id=clean_source_id,
            revision=revision,
            source_revision=source_revision,
            instance_id=instance_id,
            dataset_id=dataset_id,
            operation_key=operation_key,
            ragflow_document_id=ragflow_doc_id,
            document_name=document_name,
            remote_document_name=remote_document_name,
            source_uri=source_uri,
            source_hash=source_hash,
            channel=channel,
            service_id=service_id,
            language=language,
            purpose=purpose,
            source_context_purpose=source_context_purpose,
            visibility=visibility,
            indexed_at=indexed_at,
            registered_boundary=boundary_spec,
            early_result={
                "status": "FAILED",
                "reason": "SOURCE_NOT_AUTHORIZED_FOR_DERIVE",
                "retryable": False,
                "source_id": clean_source_id,
                "revision": revision,
                "dataset_id": dataset_id,
                "ragflow_document_id": ragflow_doc_id,
                "index_state": "LAGGING",
                "reconcile_version": next_rv,
            },
            source_mode=source_mode,
            snapshot_verified=snapshot_verified,
            snapshot_size=snapshot_size,
            parse_state=parse_state,
            expected_parse_state=parse_state,
            expected_parse_attempt=parse_attempt,
            expected_index_state=current_state,
            reconcile_version=next_rv,
            expected_reconcile_version=next_rv,
            synced_base_url=synced_base_url,
        )

    if upload_state != "UPLOADED" or not ragflow_doc_id:
        return ReconcileIndexPlan(
            action="EARLY_RETURN",
            tenant_id=ctx.tenant,
            store_id=str(store_id),
            source_id=clean_source_id,
            revision=revision,
            source_revision=source_revision,
            instance_id=instance_id,
            dataset_id=dataset_id,
            operation_key=operation_key,
            ragflow_document_id=None,
            document_name=document_name,
            remote_document_name=remote_document_name,
            source_uri=source_uri,
            source_hash=source_hash,
            channel=channel,
            service_id=service_id,
            language=language,
            purpose=purpose,
            source_context_purpose=source_context_purpose,
            visibility=visibility,
            indexed_at=indexed_at,
            registered_boundary=boundary_spec,
            early_result={
                "status": "UNKNOWN",
                "reason": "UPLOAD_NOT_RECONCILED",
                "retryable": True,
                "source_id": clean_source_id,
                "revision": revision,
                "dataset_id": dataset_id,
                "ragflow_document_id": None,
                "index_state": current_state,
                "reconcile_version": reconcile_version,
            },
            source_mode=source_mode,
            snapshot_verified=snapshot_verified,
            snapshot_size=snapshot_size,
            parse_state=parse_state,
            expected_parse_state=parse_state,
            expected_parse_attempt=parse_attempt,
            expected_index_state=current_state,
            reconcile_version=reconcile_version,
            expected_reconcile_version=reconcile_version,
            synced_base_url=synced_base_url,
        )

    next_reconcile_version = reconcile_version + 1
    ctx.conn.execute(
        """
        UPDATE ragflow_document_sync
        SET reconcile_version = reconcile_version + 1,
            updated_at = clock_timestamp()
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    )

    return ReconcileIndexPlan(
        action="RECONCILE",
        tenant_id=ctx.tenant,
        store_id=str(store_id),
        source_id=clean_source_id,
        revision=revision,
        source_revision=source_revision,
        instance_id=instance_id,
        dataset_id=dataset_id,
        operation_key=operation_key,
        ragflow_document_id=ragflow_doc_id,
        document_name=document_name,
        remote_document_name=remote_document_name,
        source_uri=source_uri,
        source_hash=source_hash,
        channel=channel,
        service_id=service_id,
        language=language,
        purpose=purpose,
        source_context_purpose=source_context_purpose,
        visibility=visibility,
        indexed_at=indexed_at,
        registered_boundary=boundary_spec,
        source_mode=source_mode,
        snapshot_verified=snapshot_verified,
        snapshot_size=snapshot_size,
        parse_state=parse_state,
        expected_parse_state=parse_state,
        expected_parse_attempt=parse_attempt,
        expected_index_state=current_state,
        reconcile_version=next_reconcile_version,
        expected_reconcile_version=next_reconcile_version,
        synced_base_url=synced_base_url,
    )


def execute_document_index_reconcile_io(
    plan: ReconcileIndexPlan,
    *,
    ingestion_connector: RagflowIngestionConnector,
) -> ReconcileIndexIoOutcome:
    """Phase 2（無資料庫交易）：查詢遠端索引狀態並嚴格核對啟用與 14 欄 ``meta_fields``。"""
    assert plan.registered_boundary is not None and plan.ragflow_document_id is not None
    _require_boundary_match_plan(ingestion_connector, plan.registered_boundary)
    if plan.synced_base_url is not None:
        _require_synced_endpoint_match(
            plan.synced_base_url,
            registered_base_url=plan.registered_boundary.base_url,
            connector=ingestion_connector,
        )
    status_res = ingestion_connector.get_document_status(plan.dataset_id, plan.ragflow_document_id)
    if status_res.status == "UNKNOWN":
        return ReconcileIndexIoOutcome(
            status="UNKNOWN",
            reason=status_res.reason,
            retryable=True,
            new_index_state="LAGGING",
            drift_fields=(),
            verified={},
        )
    if status_res.status == "FAILED":
        return ReconcileIndexIoOutcome(
            status="FAILED",
            reason=status_res.reason,
            retryable=False,
            new_index_state="FAILED",
            drift_fields=(),
            verified={},
        )

    remote_dataset_id = str(status_res.data.get("dataset_id", ""))
    remote_document_id = str(status_res.data.get("document_id", ""))
    if remote_dataset_id != plan.dataset_id or remote_document_id != plan.ragflow_document_id:
        return ReconcileIndexIoOutcome(
            status="FAILED",
            reason="REMOTE_PROVENANCE_MISMATCH",
            retryable=False,
            new_index_state="FAILED",
            drift_fields=("dataset_id", "document_id"),
            verified={},
            provenance_mismatch=True,
        )

    norm_status = _read_normalized_ingestion_status(status_res.data)
    remote_ingestion_status = norm_status.ingestion_status
    remote_run = remote_ingestion_status if remote_ingestion_status != "UNKNOWN" else ""
    remote_state = norm_status.index_state
    if remote_state == "INDEXED":
        drift_reason, drift_fields, verified = _verify_remote_indexed_evidence(
            status_res.data,
            operation_key=plan.operation_key,
            tenant_id=plan.tenant_id,
            store_id=plan.store_id,
            source_id=plan.source_id,
            revision=plan.revision,
            dataset_id=plan.dataset_id,
            ragflow_document_id=plan.ragflow_document_id,
            remote_document_name=plan.remote_document_name,
            source_uri=plan.source_uri,
            source_hash=plan.source_hash,
            source_revision=plan.source_revision,
            channel=plan.channel,
            service_id=plan.service_id,
            language=plan.language,
            purpose=plan.purpose,
            source_context_purpose=plan.source_context_purpose,
            visibility=plan.visibility,
            source_mode=plan.source_mode,
            snapshot_verified=plan.snapshot_verified,
            snapshot_size=plan.snapshot_size,
        )
        if drift_reason is not None:
            return ReconcileIndexIoOutcome(
                status="FAILED",
                reason=drift_reason,
                retryable=True,
                new_index_state="LAGGING",
                drift_fields=tuple(drift_fields),
                verified={},
                remote_run=remote_run,
                remote_ingestion_status=remote_ingestion_status,
            )
        return ReconcileIndexIoOutcome(
            status="SUCCEEDED",
            reason="OK",
            retryable=False,
            new_index_state="INDEXED",
            drift_fields=(),
            verified=verified,
            remote_run=remote_run,
            remote_ingestion_status=remote_ingestion_status,
        )

    if remote_state not in ("PENDING", "LAGGING", "FAILED"):
        remote_state = "LAGGING"
    return ReconcileIndexIoOutcome(
        status="SUCCEEDED",
        reason="OK",
        retryable=remote_state in ("PENDING", "LAGGING"),
        new_index_state=remote_state,
        drift_fields=(),
        verified={},
        remote_run=remote_run,
        remote_ingestion_status=remote_ingestion_status,
    )


def commit_document_index_reconcile_result(
    ctx: Any,
    *,
    plan: ReconcileIndexPlan,
    outcome: ReconcileIndexIoOutcome,
) -> dict[str, Any]:
    """TX2：重開命令複核身分與最新撤回／同意／快照狀態後回寫對帳結果。"""
    ctx.require("MANAGER")
    if ctx.tenant != plan.tenant_id:
        raise PermissionError("對帳結果回寫之租戶與目前執行上下文不符")
    registered = _resolve_registered_dataset(
        ctx,
        instance_id=plan.instance_id,
        dataset_id=plan.dataset_id,
        require_active=False,
    )
    row = ctx.conn.execute(
        """
        SELECT d.operation_key, d.base_url, d.upload_state, d.ragflow_document_id, d.index_state,
               d.revoked_at, v.usage, v.confirmed,
               source_allowed(v.id, v.revision, v.purpose, 'DERIVE'),
               d.snapshot_verified, d.parse_state, d.parse_attempt, d.indexed_at,
               d.reconcile_version
        FROM ragflow_document_sync d
        JOIN source_version v
          ON (d.tenant_id, d.source_id, d.revision) = (v.tenant_id, v.id, v.revision)
        WHERE d.tenant_id = %s AND d.source_id = %s AND d.revision = %s
        FOR UPDATE OF d
        """,
        (ctx.tenant, plan.source_id, plan.revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    (
        cur_op_key,
        cur_base_url,
        cur_upload_state,
        cur_doc_id,
        cur_state,
        cur_revoked_at,
        cur_usage,
        cur_confirmed,
        cur_derive_allowed,
        cur_snapshot_verified,
        cur_parse_state,
        cur_parse_attempt,
        cur_indexed_at,
        cur_reconcile_version,
    ) = row
    expected_url = _validate_base_url(
        plan.synced_base_url
        or (plan.registered_boundary.base_url if plan.registered_boundary is not None else cur_base_url)
    )
    if plan.registered_boundary is not None:
        _require_synced_endpoint_match(expected_url, registered_base_url=plan.registered_boundary.base_url)
    _require_synced_endpoint_match(cur_base_url, registered_base_url=registered["base_url"])
    _require_synced_endpoint_match(expected_url, registered_base_url=cur_base_url)
    cur_parse_state = str(cur_parse_state)
    cur_parse_attempt = int(cur_parse_attempt)
    cur_reconcile_version = int(cur_reconcile_version)
    if cur_op_key != plan.operation_key:
        raise PermissionError("ragflow_document_sync operation_key 與原對帳計畫不符")
    if cur_revoked_at is not None or cur_state in ("WITHDRAW_PENDING", "DELETED") or cur_usage != "ACTIVE":
        return {
            "status": "SKIPPED_WITHDRAWN",
            "reason": "DOCUMENT_WITHDRAWN_OR_INACTIVE",
            "retryable": False,
            "source_id": plan.source_id,
            "revision": plan.revision,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": plan.ragflow_document_id,
            "index_state": cur_state,
            "reconcile_version": cur_reconcile_version,
        }
    if not bool(cur_snapshot_verified):
        can_bump_rv = cur_upload_state == "UPLOADED" and bool(cur_doc_id)
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=plan.source_id,
            revision=plan.revision,
            new_state="LAGGING",
            bump_reconcile_version=can_bump_rv,
        )
        next_rv = cur_reconcile_version + 1 if can_bump_rv else cur_reconcile_version
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            plan.source_id,
            revision=plan.revision,
            index_state="LAGGING",
            reconcile_version=next_rv,
            reason="SNAPSHOT_NOT_VERIFIED",
        )
        return {
            "status": "FAILED",
            "reason": "SNAPSHOT_NOT_VERIFIED",
            "retryable": False,
            "source_id": plan.source_id,
            "revision": plan.revision,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": plan.ragflow_document_id,
            "index_state": "LAGGING",
            "reconcile_version": next_rv,
        }
    if not cur_confirmed or not cur_derive_allowed:
        can_bump_rv = cur_upload_state == "UPLOADED" and bool(cur_doc_id)
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=plan.source_id,
            revision=plan.revision,
            new_state="LAGGING",
            bump_reconcile_version=can_bump_rv,
        )
        next_rv = cur_reconcile_version + 1 if can_bump_rv else cur_reconcile_version
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            plan.source_id,
            revision=plan.revision,
            index_state="LAGGING",
            reconcile_version=next_rv,
            reason="SOURCE_NOT_AUTHORIZED_FOR_DERIVE",
        )
        return {
            "status": "FAILED",
            "reason": "SOURCE_NOT_AUTHORIZED_FOR_DERIVE",
            "retryable": False,
            "source_id": plan.source_id,
            "revision": plan.revision,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": plan.ragflow_document_id,
            "index_state": "LAGGING",
            "reconcile_version": next_rv,
        }

    def _stale_reconcile_return() -> dict[str, Any]:
        if cur_state == "INDEXED":
            resolved_status = "SUCCEEDED"
            resolved_retryable = False
        elif cur_parse_state in ("DISPATCHING", "UNKNOWN") or cur_state in ("LAGGING", "PENDING"):
            resolved_status = "UNKNOWN"
            resolved_retryable = True
        else:
            resolved_status = "FAILED"
            resolved_retryable = False
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            plan.source_id,
            revision=plan.revision,
            dataset_id=plan.dataset_id,
            ragflow_document_id=cur_doc_id,
            index_state=cur_state,
            parse_state=cur_parse_state,
            parse_attempt=cur_parse_attempt,
            expected_parse_attempt=plan.expected_parse_attempt,
            reconcile_version=cur_reconcile_version,
            expected_reconcile_version=plan.expected_reconcile_version,
            reason="STALE_RESULT_IGNORED",
            ignored_outcome_status=outcome.status,
            ignored_outcome_reason=outcome.reason,
            ignored_index_state=outcome.new_index_state,
            ignored_remote_run=outcome.remote_run,
            ignored_remote_ingestion_status=outcome.remote_ingestion_status,
        )
        return {
            "status": resolved_status,
            "reason": "STALE_RESULT_IGNORED",
            "retryable": resolved_retryable,
            "source_id": plan.source_id,
            "revision": plan.revision,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": cur_doc_id,
            "index_state": cur_state,
            "parse_state": cur_parse_state,
            "parse_attempt": cur_parse_attempt,
            "reconcile_version": cur_reconcile_version,
            "indexed_at": (
                _format_ts(cur_indexed_at)
                if cur_state == "INDEXED" and cur_indexed_at is not None
                else None
            ),
        }

    if (
        cur_upload_state != "UPLOADED"
        or cur_doc_id != plan.ragflow_document_id
        or cur_parse_attempt != plan.expected_parse_attempt
        or plan.expected_reconcile_version < 1
        or cur_reconcile_version != plan.expected_reconcile_version
    ):
        return _stale_reconcile_return()
    if cur_state == "INDEXED" and plan.expected_index_state != "INDEXED":
        return _stale_reconcile_return()
    if (
        cur_parse_state in ("SCHEDULED", "DONE")
        and plan.expected_parse_state in ("DISPATCHING", "UNKNOWN")
        and (
            outcome.status == "UNKNOWN"
            or (outcome.new_index_state == "LAGGING" and outcome.reason == "OK")
        )
    ):
        return _stale_reconcile_return()

    final_parse_state = cur_parse_state
    final_parse_attempt = cur_parse_attempt
    final_reconcile_version = cur_reconcile_version + 1
    if outcome.new_index_state == "INDEXED" and outcome.verified:
        v = outcome.verified
        final_parse_state = "DONE"
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'INDEXED',
                metadata_synced = true,
                parse_state = 'DONE',
                reconcile_version = reconcile_version + 1,
                indexed_dataset_id = %s,
                indexed_document_id = %s,
                indexed_document_name = %s,
                indexed_source_uri = %s,
                indexed_source_hash = %s,
                indexed_source_revision = %s,
                indexed_revision = %s,
                indexed_at = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (
                v["dataset_id"],
                v["document_id"],
                v["document_name"],
                v["source_uri"],
                v["source_hash"],
                v["source_revision"],
                v["revision"],
                plan.indexed_at,
                ctx.tenant,
                plan.source_id,
                plan.revision,
            ),
        )
    else:
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=plan.source_id,
            revision=plan.revision,
            new_state=outcome.new_index_state,
            bump_reconcile_version=True,
        )
        norm_remote = normalize_ingestion_status_value(
            outcome.remote_ingestion_status or outcome.remote_run,
            allow_legacy_aliases=True,
        )
        derived_parse_state: str | None = None
        if norm_remote.ingestion_status in ("FAILED", "STOPPED"):
            derived_parse_state = "FAILED"
        elif norm_remote.ingestion_status in ("CREATED", "SCHEDULED", "RUNNING"):
            derived_parse_state = "SCHEDULED"
        elif norm_remote.ingestion_status == "COMPLETED":
            derived_parse_state = "DONE"
        elif norm_remote.ingestion_status == "STOPPING":
            derived_parse_state = "UNKNOWN"
        elif norm_remote.ingestion_status == "UNSTART":
            if cur_parse_state not in ("NOT_REQUESTED", "SCHEDULED"):
                derived_parse_state = "UNKNOWN"
        else:
            if outcome.remote_ingestion_status == "UNKNOWN" or cur_parse_state != "NOT_REQUESTED":
                derived_parse_state = "UNKNOWN"
        if derived_parse_state is not None:
            final_parse_state = derived_parse_state
            if derived_parse_state == "UNKNOWN" and final_parse_attempt < 1:
                final_parse_attempt = 1
            ctx.conn.execute(
                """
                UPDATE ragflow_document_sync
                SET parse_state = %s,
                    parse_attempt = %s,
                    updated_at = clock_timestamp()
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (derived_parse_state, final_parse_attempt, ctx.tenant, plan.source_id, plan.revision),
            )

    audit_detail: dict[str, Any] = {
        "revision": plan.revision,
        "dataset_id": plan.dataset_id,
        "ragflow_document_id": plan.ragflow_document_id,
        "index_state": outcome.new_index_state,
        "parse_state": final_parse_state,
        "parse_attempt": final_parse_attempt,
        "reconcile_version": final_reconcile_version,
    }
    if outcome.reason != "OK":
        audit_detail["reason"] = outcome.reason
    if outcome.drift_fields:
        audit_detail["drift_fields"] = list(outcome.drift_fields)
    ctx.audit("RAGFLOW_DOC_RECONCILE", plan.source_id, **audit_detail)

    result: dict[str, Any] = {
        "status": outcome.status,
        "reason": outcome.reason,
        "retryable": outcome.retryable,
        "source_id": plan.source_id,
        "revision": plan.revision,
        "dataset_id": plan.dataset_id,
        "ragflow_document_id": plan.ragflow_document_id,
        "index_state": outcome.new_index_state,
        "parse_state": final_parse_state,
        "parse_attempt": final_parse_attempt,
        "reconcile_version": final_reconcile_version,
        "indexed_at": _format_ts(plan.indexed_at) if outcome.new_index_state == "INDEXED" else None,
    }
    if outcome.drift_fields and not outcome.provenance_mismatch:
        result["drift_fields"] = list(outcome.drift_fields)
    return result


def _validate_index_change_hook(
    on_index_change: Callable[[dict[str, Any]], Any] | None,
    *,
    required: bool,
) -> None:
    if on_index_change is None:
        if required:
            raise ValueError("正式來源索引管線必須配置 on_index_change，禁止未配置時靜默略過")
        return
    if not callable(on_index_change):
        raise ValueError("on_index_change 必須為可呼叫物件")


def _notify_index_change(hook: Callable[[dict[str, Any]], Any] | None, result: dict[str, Any]) -> dict[str, Any]:
    """狀態已提交後才通知。通知失敗不改變索引或撤回結果，只另列原因供呼叫端重試。"""
    if hook is None:
        return result
    try:
        return {**result, "index_change": hook(dict(result))}
    except Exception as exc:  # noqa: BLE001 - 通知對象含模型呼叫，例外型別不固定。
        return {**result, "index_change": None, "index_change_error": type(exc).__name__}


def reconcile_document_index(
    session: Any,
    scope: Any,
    *,
    source_id: str,
    revision: int,
    ingestion_connector: RagflowIngestionConnector,
    now: datetime | str | None = None,
    on_index_change: Callable[[dict[str, Any]], Any] | None = None,
    require_index_change: bool = False,
) -> dict[str, Any]:
    """三段式對帳遠端 RAGFlow 啟用狀態與來源版本證據；缺失、停用或漂移時禁止引用。

    ``on_index_change`` 只在本次對帳確認 ``INDEXED`` 並提交、連線已恢復 ``IDLE`` 後呼叫，
    例如 ``question_bank.index_change_hook`` 執行增量更新與量測。``require_index_change=True``
    時必須顯式提供 ``on_index_change``，禁止未配置時靜默略過。重複對帳會重複通知，接收端須可重播。
    """
    _require_session_command(session)
    if type(require_index_change) is not bool:
        raise ValueError("require_index_change 必須為布林值")
    _validate_index_change_hook(on_index_change, required=require_index_change)
    with session.command(scope) as ctx:
        plan = prepare_document_index_reconcile(
            ctx,
            source_id=source_id,
            revision=revision,
            ingestion_connector=ingestion_connector,
            now=now,
        )
    if plan.action == "EARLY_RETURN":
        assert plan.early_result is not None
        return plan.early_result
    _assert_session_connection_idle(session)
    outcome = execute_document_index_reconcile_io(plan, ingestion_connector=ingestion_connector)
    with session.command(scope) as ctx:
        result = commit_document_index_reconcile_result(ctx, plan=plan, outcome=outcome)
    if outcome.provenance_mismatch:
        raise PermissionError("遠端 RAGFlow 回傳之 dataset_id 或 document_id 與紀錄不符")
    if result["index_state"] == "INDEXED" and on_index_change is not None:
        _assert_session_connection_idle(session)
        return _notify_index_change(on_index_change, result)
    return result


def prepare_source_document_withdrawal(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    purpose: str,
    reason: str,
    ingestion_connector: RagflowIngestionConnector,
    withdraw_governance: bool = True,
) -> WithdrawDispatchPlan:
    """TX1：執行撤回治理並立即提交 ``revoked_at`` 與 ``WITHDRAW_PENDING`` 阻擋檢索。"""
    ctx.require("MANAGER")
    clean_source_id = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")
    clean_purpose = _require_non_empty(purpose, "purpose")
    clean_reason = _require_non_empty(reason, "reason")
    if type(withdraw_governance) is not bool:
        raise ValueError("withdraw_governance 必須為布林值")

    row = ctx.conn.execute(
        """
        SELECT instance_id, dataset_id, base_url, ragflow_document_id, upload_state,
               source_context_purpose, operation_key, document_name, source_hash,
               index_state, delete_receipt
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        FOR UPDATE
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    (
        instance_id,
        dataset_id,
        row_base_url,
        ragflow_doc_id,
        upload_state,
        sc_purpose,
        op_key,
        doc_name,
        source_hash,
        index_state,
        existing_receipt,
    ) = row
    if sc_purpose != clean_purpose:
        raise PermissionError("撤回用途與同步紀錄不符")
    synced_base_url = _validate_base_url(row_base_url)
    registered = _resolve_registered_dataset(
        ctx,
        instance_id=instance_id,
        dataset_id=dataset_id,
        require_active=False,
    )
    _require_synced_endpoint_match(
        synced_base_url,
        registered_base_url=registered["base_url"],
        connector=ingestion_connector,
    )
    _require_boundary_match(ctx, ingestion_connector, registered=registered)
    boundary_spec = _boundary_from_registered(registered)
    remote_document_name = build_remote_document_name(doc_name, op_key)

    if withdraw_governance:
        # 延遲匯入，避免無 psycopg 的離線單元測試在模組載入期失敗。
        from services.data_governance import access as governance

        governance.withdraw(ctx, clean_source_id, clean_purpose, revision=revision, reason=clean_reason)

    if index_state == "DELETED":
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET revoked_at = COALESCE(revoked_at, clock_timestamp()),
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (ctx.tenant, clean_source_id, revision),
        )
        action = "ALREADY_DELETED"
    else:
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'WITHDRAW_PENDING',
                revoked_at = COALESCE(revoked_at, clock_timestamp()),
                delete_requested_at = COALESCE(delete_requested_at, clock_timestamp()),
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (ctx.tenant, clean_source_id, revision),
        )
        action = "DELETE"

    ctx.audit(
        "RAGFLOW_DOC_WITHDRAW_PREPARE",
        clean_source_id,
        revision=revision,
        dataset_id=dataset_id,
        base_url=synced_base_url,
        ragflow_document_id=ragflow_doc_id,
        dispatch_action=action,
    )

    bound_doc_ids: frozenset[str] = frozenset()
    if ragflow_doc_id is None and action == "DELETE":
        bound_rows = ctx.conn.execute(
            """
            SELECT ragflow_document_id FROM ragflow_document_sync
            WHERE instance_id = %s AND dataset_id = %s AND base_url = %s
              AND ragflow_document_id IS NOT NULL
              AND NOT (tenant_id = %s AND source_id = %s AND revision = %s)
            """,
            (instance_id, dataset_id, synced_base_url, ctx.tenant, clean_source_id, revision),
        ).fetchall()
        bound_doc_ids = frozenset(str(r[0]) for r in bound_rows if r[0])

    return WithdrawDispatchPlan(
        action=action,
        tenant_id=ctx.tenant,
        source_id=clean_source_id,
        revision=revision,
        instance_id=instance_id,
        dataset_id=dataset_id,
        operation_key=op_key,
        upload_state=upload_state,
        ragflow_document_id=ragflow_doc_id,
        document_name=doc_name,
        remote_document_name=remote_document_name,
        source_hash=source_hash,
        bound_doc_ids=bound_doc_ids,
        registered_boundary=boundary_spec,
        existing_receipt=existing_receipt,
        synced_base_url=synced_base_url,
    )


def prepare_pending_delete_retry(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    ingestion_connector: RagflowIngestionConnector,
) -> WithdrawDispatchPlan:
    """TX1：驗證 ``WITHDRAW_PENDING`` 狀態與邊界，建立刪除重試計畫（零外部 I/O）。"""
    ctx.require("MANAGER")
    clean_source_id = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")

    row = ctx.conn.execute(
        """
        SELECT instance_id, dataset_id, base_url, ragflow_document_id, index_state, delete_receipt,
               operation_key, document_name, source_hash, upload_state
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        FOR UPDATE
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    (
        instance_id,
        dataset_id,
        row_base_url,
        ragflow_doc_id,
        index_state,
        existing_receipt,
        op_key,
        doc_name,
        source_hash,
        upload_state,
    ) = row
    if index_state != "DELETED" and index_state != "WITHDRAW_PENDING":
        raise ValueError(f"僅允許重試 WITHDRAW_PENDING 紀錄，目前狀態為 {index_state}")

    synced_base_url = _validate_base_url(row_base_url)
    registered = _resolve_registered_dataset(
        ctx,
        instance_id=instance_id,
        dataset_id=dataset_id,
        require_active=False,
    )
    _require_synced_endpoint_match(
        synced_base_url,
        registered_base_url=registered["base_url"],
        connector=ingestion_connector,
    )
    _require_boundary_match(ctx, ingestion_connector, registered=registered)
    boundary_spec = _boundary_from_registered(registered)
    remote_document_name = build_remote_document_name(doc_name, op_key)

    if index_state == "DELETED":
        return WithdrawDispatchPlan(
            action="ALREADY_DELETED",
            tenant_id=ctx.tenant,
            source_id=clean_source_id,
            revision=revision,
            instance_id=instance_id,
            dataset_id=dataset_id,
            operation_key=op_key,
            upload_state=upload_state,
            ragflow_document_id=ragflow_doc_id,
            document_name=doc_name,
            remote_document_name=remote_document_name,
            source_hash=source_hash,
            bound_doc_ids=frozenset(),
            registered_boundary=boundary_spec,
            existing_receipt=existing_receipt,
            synced_base_url=synced_base_url,
        )

    bound_doc_ids: frozenset[str] = frozenset()
    if ragflow_doc_id is None:
        bound_rows = ctx.conn.execute(
            """
            SELECT ragflow_document_id FROM ragflow_document_sync
            WHERE instance_id = %s AND dataset_id = %s AND base_url = %s
              AND ragflow_document_id IS NOT NULL
              AND NOT (tenant_id = %s AND source_id = %s AND revision = %s)
            """,
            (instance_id, dataset_id, synced_base_url, ctx.tenant, clean_source_id, revision),
        ).fetchall()
        bound_doc_ids = frozenset(str(r[0]) for r in bound_rows if r[0])

    return WithdrawDispatchPlan(
        action="DELETE",
        tenant_id=ctx.tenant,
        source_id=clean_source_id,
        revision=revision,
        instance_id=instance_id,
        dataset_id=dataset_id,
        operation_key=op_key,
        upload_state=upload_state,
        ragflow_document_id=ragflow_doc_id,
        document_name=doc_name,
        remote_document_name=remote_document_name,
        source_hash=source_hash,
        bound_doc_ids=bound_doc_ids,
        registered_boundary=boundary_spec,
        existing_receipt=existing_receipt,
        synced_base_url=synced_base_url,
    )


# v1.1.0 對 dataset 內查無此文件識別的 PATCH 固定回覆 ``code`` 102 與此訊息；刪除時先清片段才移除文件列。
_REMOTE_DOCUMENT_ID_NOT_FOUND = "DISABLE_FAILED:can't find this document"


def _reports_document_absent(result: Any, identifier: str) -> bool:
    """``v1.1.0`` 依檔名或識別查無文件時不回空清單，而是回 HTTP 200、``code`` 102 與此固定訊息。"""
    return (
        result.status == "FAILED"
        and result.http_status == 200
        and result.reason.casefold() == f"you don't own the document {identifier}".casefold()
    )


def _verify_remote_deleted(
    receipt: DeletePropagationReceipt,
    *,
    dataset_id: str,
    document_id: str,
    ingestion_connector: RagflowIngestionConnector,
) -> DeletePropagationReceipt:
    """以識別複查文件已消失。``v1.1.0`` 逐筆刪除失敗時只記錄並略過，仍回 ``code`` 0，不能據此結案。"""
    check = ingestion_connector.get_document_status(dataset_id, document_id)
    if _reports_document_absent(check, document_id) or check.reason == "DOCUMENT_NOT_FOUND":
        return receipt
    return replace(
        receipt,
        status="DISABLED_DELETE_FAILED",
        deleted=False,
        reason="REMOTE_DOCUMENT_STILL_PRESENT" if check.status == "SUCCEEDED" else f"DELETE_UNCONFIRMED:{check.reason}",
        receipt_ref=f"ragflow-del-pending:{uuid4().hex}",
        retryable=True,
    )


def execute_source_document_delete_io(
    plan: WithdrawDispatchPlan,
    *,
    ingestion_connector: RagflowIngestionConnector,
) -> DeleteIoOutcome:
    """Phase 2（無資料庫交易）：嚴格確認歸屬後停用並刪除，再複查文件已消失；無確證則維持 ``WITHDRAW_PENDING``。"""
    _require_boundary_match_plan(ingestion_connector, plan.registered_boundary)
    expected_url = _validate_base_url(plan.synced_base_url or plan.registered_boundary.base_url)
    _require_synced_endpoint_match(
        expected_url,
        registered_base_url=plan.registered_boundary.base_url,
        connector=ingestion_connector,
    )
    if plan.action == "ALREADY_DELETED":
        return DeleteIoOutcome(
            final_state="DELETED",
            deleted=True,
            retryable=False,
            ragflow_document_id=plan.ragflow_document_id,
            receipt=None,
            reason="OK",
            delete_receipt_note=plan.existing_receipt or "",
        )

    target_doc_id = plan.ragflow_document_id
    discovered = False
    if not target_doc_id:
        list_res = ingestion_connector.list_documents(
            plan.dataset_id, name=plan.remote_document_name
        )
        # 引擎明確回報查無此檔名時等同零筆清單，由下方的零筆分支判定。
        if list_res.status != "SUCCEEDED" and not _reports_document_absent(list_res, plan.remote_document_name):
            return DeleteIoOutcome(
                final_state="WITHDRAW_PENDING",
                deleted=False,
                retryable=True,
                ragflow_document_id=None,
                receipt=None,
                reason=f"RECONCILE_LIST_{list_res.reason}",
                delete_receipt_note=f"RECONCILE_LIST_{list_res.reason}",
            )
        matches = _match_remote_documents_for_reconcile(
            list_res.data.get("docs", []),
            operation_key=plan.operation_key,
            remote_document_name=plan.remote_document_name,
            source_hash=plan.source_hash,
            revision=plan.revision,
            expected_size=None,
            bound_doc_ids=plan.bound_doc_ids,
            expected_dataset_id=plan.dataset_id,
        )
        if len(matches) == 0:
            if plan.upload_state == "FAILED":
                return DeleteIoOutcome(
                    final_state="DELETED",
                    deleted=True,
                    retryable=False,
                    ragflow_document_id=None,
                    receipt=None,
                    reason="UPLOAD_NEVER_ACCEPTED_CONFIRMED",
                    delete_receipt_note="UPLOAD_NEVER_ACCEPTED_CONFIRMED",
                )
            # DISPATCHING/UNKNOWN 下單次清單缺席不可宣稱已刪；嚴禁誤刪或改寫狀態。
            return DeleteIoOutcome(
                final_state="WITHDRAW_PENDING",
                deleted=False,
                retryable=True,
                ragflow_document_id=None,
                receipt=None,
                reason="REMOTE_DOCUMENT_NOT_CONFIRMED",
                delete_receipt_note="UNCONFIRMED_REMOTE_DOCUMENT",
            )
        if len(matches) > 1:
            return DeleteIoOutcome(
                final_state="WITHDRAW_PENDING",
                deleted=False,
                retryable=False,
                ragflow_document_id=None,
                receipt=None,
                reason="AMBIGUOUS_REMOTE_DOCUMENT",
                delete_receipt_note="AMBIGUOUS_REMOTE_DOCUMENT",
            )
        target_doc_id = matches[0]
        discovered = True

    receipt = ingestion_connector.disable_and_delete_documents(plan.dataset_id, [target_doc_id])
    if receipt.deleted:
        receipt = _verify_remote_deleted(
            receipt,
            dataset_id=plan.dataset_id,
            document_id=target_doc_id,
            ingestion_connector=ingestion_connector,
        )
    if receipt.status == "DISABLED_AND_DELETED" and receipt.deleted:
        return DeleteIoOutcome(
            final_state="DELETED",
            deleted=True,
            retryable=False,
            ragflow_document_id=target_doc_id,
            receipt=receipt,
            reason="OK",
            delete_receipt_note=receipt.receipt_ref,
            discovered_doc_id=discovered,
        )
    if receipt.reason == _REMOTE_DOCUMENT_ID_NOT_FOUND:
        # 前次刪除已生效但回應遺失：引擎以同一識別明確回報不存在，否則會永遠停在待刪除。
        return DeleteIoOutcome(
            final_state="DELETED",
            deleted=True,
            retryable=False,
            ragflow_document_id=target_doc_id,
            receipt=None,
            reason="REMOTE_DOCUMENT_ALREADY_ABSENT",
            delete_receipt_note=f"REMOTE_DOCUMENT_ALREADY_ABSENT:{receipt.receipt_ref}",
            discovered_doc_id=discovered,
        )
    receipt_note = f"{receipt.status}:{receipt.reason}:{receipt.receipt_ref}"
    return DeleteIoOutcome(
        final_state="WITHDRAW_PENDING",
        deleted=False,
        retryable=receipt.retryable,
        ragflow_document_id=target_doc_id,
        receipt=receipt,
        reason=receipt.reason,
        delete_receipt_note=receipt_note,
        discovered_doc_id=discovered,
    )


def commit_source_document_delete_result(
    ctx: Any,
    *,
    plan: WithdrawDispatchPlan,
    outcome: DeleteIoOutcome,
    audit_action: str = "RAGFLOW_DOC_WITHDRAW",
    include_revoked: bool = True,
) -> dict[str, Any]:
    """TX2：重開命令並複核身分後回寫刪除傳播結果。"""
    ctx.require("MANAGER")
    if ctx.tenant != plan.tenant_id:
        raise PermissionError("刪除結果回寫之租戶與目前執行上下文不符")
    registered = _resolve_registered_dataset(
        ctx,
        instance_id=plan.instance_id,
        dataset_id=plan.dataset_id,
        require_active=False,
    )
    row = ctx.conn.execute(
        """
        SELECT operation_key, base_url, ragflow_document_id, index_state, delete_receipt
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        FOR UPDATE
        """,
        (ctx.tenant, plan.source_id, plan.revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    cur_op_key, cur_base_url, cur_doc_id, cur_index_state, cur_delete_receipt = row
    expected_url = _validate_base_url(plan.synced_base_url or plan.registered_boundary.base_url)
    _require_synced_endpoint_match(expected_url, registered_base_url=plan.registered_boundary.base_url)
    _require_synced_endpoint_match(cur_base_url, registered_base_url=registered["base_url"])
    _require_synced_endpoint_match(expected_url, registered_base_url=cur_base_url)
    if cur_op_key != plan.operation_key:
        raise PermissionError("ragflow_document_sync operation_key 與原刪除計畫不符")

    resolved_doc_id = cur_doc_id or outcome.ragflow_document_id
    if outcome.discovered_doc_id and outcome.ragflow_document_id and not cur_doc_id:
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET ragflow_document_id = %s,
                upload_state = 'UPLOADED',
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (outcome.ragflow_document_id, ctx.tenant, plan.source_id, plan.revision),
        )

    if cur_index_state == "DELETED" and outcome.final_state != "DELETED":
        ctx.audit(
            audit_action,
            plan.source_id,
            revision=plan.revision,
            dataset_id=plan.dataset_id,
            base_url=expected_url,
            ragflow_document_id=resolved_doc_id,
            index_state="DELETED",
            receipt_status="DELETED",
            deleted=True,
            reason="STALE_DELETE_RESULT_IGNORED",
            ignored_reason=outcome.reason,
        )
        stale_result: dict[str, Any] = {
            "source_id": plan.source_id,
            "revision": plan.revision,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": resolved_doc_id,
            "index_state": "DELETED",
            "deleted": True,
            "retryable": False,
            "reason": "STALE_DELETE_RESULT_IGNORED",
            "receipt": None,
            "receipt_ref": cur_delete_receipt,
        }
        if include_revoked:
            stale_result["revoked"] = True
        return stale_result

    if outcome.final_state == "DELETED":
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'DELETED',
                deleted_at = clock_timestamp(),
                delete_receipt = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (outcome.delete_receipt_note, ctx.tenant, plan.source_id, plan.revision),
        )
    else:
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'WITHDRAW_PENDING',
                deleted_at = NULL,
                delete_receipt = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (outcome.delete_receipt_note, ctx.tenant, plan.source_id, plan.revision),
        )

    ctx.audit(
        audit_action,
        plan.source_id,
        revision=plan.revision,
        dataset_id=plan.dataset_id,
        base_url=expected_url,
        ragflow_document_id=resolved_doc_id,
        index_state=outcome.final_state,
        receipt_status=outcome.receipt.status if outcome.receipt is not None else outcome.final_state,
        deleted=outcome.deleted,
        reason=outcome.reason,
    )
    result: dict[str, Any] = {
        "source_id": plan.source_id,
        "revision": plan.revision,
        "dataset_id": plan.dataset_id,
        "ragflow_document_id": resolved_doc_id,
        "index_state": outcome.final_state,
        "deleted": outcome.deleted,
        "retryable": outcome.retryable,
        "reason": outcome.reason,
        "receipt": outcome.receipt,
    }
    if include_revoked:
        result["revoked"] = True
    return result


def withdraw_source_document(
    session: Any,
    scope: Any,
    *,
    source_id: str,
    revision: int,
    purpose: str,
    reason: str,
    ingestion_connector: RagflowIngestionConnector,
    withdraw_governance: bool = True,
    on_index_change: Callable[[dict[str, Any]], Any] | None = None,
    require_index_change: bool = False,
) -> dict[str, Any]:
    """三段式撤回：TX1 立即提交阻擋檢索 → 交易外嚴格對帳與刪除 → TX2 複核身分回寫回執。

    ``on_index_change`` 在撤回提交且連線恢復 ``IDLE`` 後呼叫，例如
    ``question_bank.index_change_hook`` 執行增量更新與量測；``require_index_change=True`` 時
    必須顯式提供 ``on_index_change``，禁止未配置時靜默略過。不論遠端刪除是否已完成，檢索都已被阻擋。
    """
    _require_session_command(session)
    if type(require_index_change) is not bool:
        raise ValueError("require_index_change 必須為布林值")
    _validate_index_change_hook(on_index_change, required=require_index_change)
    with session.command(scope) as ctx:
        plan = prepare_source_document_withdrawal(
            ctx,
            source_id=source_id,
            revision=revision,
            purpose=purpose,
            reason=reason,
            ingestion_connector=ingestion_connector,
            withdraw_governance=withdraw_governance,
        )
    if plan.action == "ALREADY_DELETED":
        if on_index_change is not None:
            _assert_session_connection_idle(session)
        return _notify_index_change(on_index_change, {
            "source_id": plan.source_id,
            "revision": plan.revision,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": plan.ragflow_document_id,
            "index_state": "DELETED",
            "revoked": True,
            "deleted": True,
            "retryable": False,
            "reason": "OK",
            "receipt": None,
            "receipt_ref": plan.existing_receipt,
        })
    _assert_session_connection_idle(session)
    outcome = execute_source_document_delete_io(plan, ingestion_connector=ingestion_connector)
    with session.command(scope) as ctx:
        result = commit_source_document_delete_result(
            ctx,
            plan=plan,
            outcome=outcome,
            audit_action="RAGFLOW_DOC_WITHDRAW",
            include_revoked=True,
        )
    if on_index_change is not None:
        _assert_session_connection_idle(session)
    return _notify_index_change(on_index_change, result)


def replay_document_index_change(
    session: Any,
    scope: Any,
    *,
    source_id: str,
    revision: int,
    on_index_change: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """針對已完成索引或已撤回之來源，於交易外安全重播索引變動通知（必須顯式提供 ``on_index_change``）。"""
    _require_session_command(session)
    _validate_index_change_hook(on_index_change, required=True)
    _assert_session_connection_idle(session)
    clean_source_id = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")
    with session.command(scope) as ctx:
        ctx.require("MANAGER")
        row = ctx.conn.execute(
            """
            SELECT index_state, revoked_at
            FROM ragflow_document_sync
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (ctx.tenant, clean_source_id, revision),
        ).fetchone()
        if not row:
            raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
        index_state, revoked_at = row
    _assert_session_connection_idle(session)
    if index_state not in ("INDEXED", "WITHDRAW_PENDING", "DELETED") and revoked_at is None:
        return {
            "source_id": clean_source_id,
            "revision": revision,
            "index_state": index_state,
            "index_change": None,
            "status": "NOT_ELIGIBLE",
            "retryable": False,
        }
    _assert_session_connection_idle(session)
    return _notify_index_change(
        on_index_change,
        {
            "source_id": clean_source_id,
            "revision": revision,
            "index_state": index_state,
        },
    )


class SourceIngestionDispatcher:
    """不可變的正式來源同步／索引派送器，明確持有並注入 ``index_change_coordinator``。

    不使用全域可變 hook 或暫時 context manager；``reconcile_document_index``、
    ``withdraw_source_document`` 與 ``replay_document_index_change`` 一律強制注入
    ``index_change_coordinator`` 並啟用 ``require_index_change=True``。
    """

    __slots__ = ("_index_change_coordinator",)

    def __init__(
        self,
        *,
        index_change_coordinator: Callable[[Any, Any, dict[str, Any]], Any],
    ) -> None:
        if index_change_coordinator is None or not callable(index_change_coordinator):
            raise ValueError("SourceIngestionDispatcher 必須注入可呼叫的 index_change_coordinator")
        self._index_change_coordinator = index_change_coordinator

    @property
    def index_change_coordinator(self) -> Callable[[Any, Any, dict[str, Any]], Any]:
        return self._index_change_coordinator

    def _hook(self, session: Any, scope: Any) -> Callable[[dict[str, Any]], Any]:
        coordinator = self._index_change_coordinator
        return lambda event_result: coordinator(session, scope, dict(event_result))

    def sync_source_document(self, session: Any, scope: Any, **kwargs: Any) -> dict[str, Any]:
        return sync_source_document(session, scope, **kwargs)

    def reconcile_document_index(
        self,
        session: Any,
        scope: Any,
        *,
        source_id: str,
        revision: int,
        ingestion_connector: RagflowIngestionConnector,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        return reconcile_document_index(
            session,
            scope,
            source_id=source_id,
            revision=revision,
            ingestion_connector=ingestion_connector,
            now=now,
            on_index_change=self._hook(session, scope),
            require_index_change=True,
        )

    def withdraw_source_document(
        self,
        session: Any,
        scope: Any,
        *,
        source_id: str,
        revision: int,
        purpose: str,
        reason: str,
        ingestion_connector: RagflowIngestionConnector,
        withdraw_governance: bool = True,
    ) -> dict[str, Any]:
        return withdraw_source_document(
            session,
            scope,
            source_id=source_id,
            revision=revision,
            purpose=purpose,
            reason=reason,
            ingestion_connector=ingestion_connector,
            withdraw_governance=withdraw_governance,
            on_index_change=self._hook(session, scope),
            require_index_change=True,
        )

    def replay_document_index_change(
        self,
        session: Any,
        scope: Any,
        *,
        source_id: str,
        revision: int,
    ) -> dict[str, Any]:
        return replay_document_index_change(
            session,
            scope,
            source_id=source_id,
            revision=revision,
            on_index_change=self._hook(session, scope),
        )

    def retry_pending_delete(
        self,
        session: Any,
        scope: Any,
        *,
        source_id: str,
        revision: int,
        ingestion_connector: RagflowIngestionConnector,
    ) -> dict[str, Any]:
        return retry_pending_delete(
            session,
            scope,
            source_id=source_id,
            revision=revision,
            ingestion_connector=ingestion_connector,
        )

    def reconcile_deleted_document(
        self,
        session: Any,
        scope: Any,
        *,
        source_id: str,
        revision: int,
        ingestion_connector: RagflowIngestionConnector,
    ) -> dict[str, Any]:
        return reconcile_deleted_document(
            session,
            scope,
            source_id=source_id,
            revision=revision,
            ingestion_connector=ingestion_connector,
        )


def retry_pending_delete(
    session: Any,
    scope: Any,
    *,
    source_id: str,
    revision: int,
    ingestion_connector: RagflowIngestionConnector,
) -> dict[str, Any]:
    """三段式重試 ``WITHDRAW_PENDING`` 遠端停用與刪除（無確證保持 ``WITHDRAW_PENDING``）。"""
    _require_session_command(session)
    with session.command(scope) as ctx:
        plan = prepare_pending_delete_retry(
            ctx,
            source_id=source_id,
            revision=revision,
            ingestion_connector=ingestion_connector,
        )
    if plan.action == "ALREADY_DELETED":
        return {
            "source_id": plan.source_id,
            "revision": plan.revision,
            "dataset_id": plan.dataset_id,
            "ragflow_document_id": plan.ragflow_document_id,
            "index_state": "DELETED",
            "deleted": True,
            "retryable": False,
            "reason": "OK",
            "receipt_ref": plan.existing_receipt,
        }
    _assert_session_connection_idle(session)
    outcome = execute_source_document_delete_io(plan, ingestion_connector=ingestion_connector)
    with session.command(scope) as ctx:
        return commit_source_document_delete_result(
            ctx,
            plan=plan,
            outcome=outcome,
            audit_action="RAGFLOW_DOC_DELETE_RETRY",
            include_revoked=False,
        )


def prepare_deleted_document_reconcile(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    ingestion_connector: RagflowIngestionConnector,
) -> DeletedReconcilePlan:
    """TX1：鎖列驗證角色、狀態與邊界，記下本次刪除的識別供 TX2 防止覆寫（零外部 I/O）。"""
    delete_plan = prepare_pending_delete_retry(
        ctx,
        source_id=source_id,
        revision=revision,
        ingestion_connector=ingestion_connector,
    )
    key = (ctx.tenant, delete_plan.source_id, delete_plan.revision)
    deleted_at, snapshot_size = ctx.conn.execute(
        """
        SELECT deleted_at, snapshot_size
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        key,
    ).fetchone()
    action = "RETRY_DELETE"
    if delete_plan.action == "ALREADY_DELETED":
        action = "LIST"
        bound_rows = ctx.conn.execute(
            """
            SELECT ragflow_document_id FROM ragflow_document_sync
            WHERE instance_id = %s AND dataset_id = %s AND base_url = %s
              AND ragflow_document_id IS NOT NULL
              AND NOT (tenant_id = %s AND source_id = %s AND revision = %s)
            """,
            (delete_plan.instance_id, delete_plan.dataset_id, delete_plan.synced_base_url, *key),
        ).fetchall()
        delete_plan = replace(delete_plan, bound_doc_ids=frozenset(str(r[0]) for r in bound_rows if r[0]))
    ctx.audit(
        "RAGFLOW_DOC_DELETED_RECONCILE_PREPARE",
        delete_plan.source_id,
        revision=delete_plan.revision,
        dataset_id=delete_plan.dataset_id,
        base_url=delete_plan.synced_base_url,
        ragflow_document_id=delete_plan.ragflow_document_id,
        dispatch_action=action,
    )
    return DeletedReconcilePlan(
        action=action,
        delete_plan=delete_plan,
        deleted_at=deleted_at,
        snapshot_size=snapshot_size,
    )


def execute_deleted_document_reconcile_io(
    plan: DeletedReconcilePlan,
    *,
    ingestion_connector: RagflowIngestionConnector,
) -> DeletedReconcileOutcome:
    """Phase 2（無資料庫交易）：只查引擎清單並判定歸屬，不送出任何停用或刪除。"""
    target = plan.delete_plan
    _require_boundary_match_plan(ingestion_connector, target.registered_boundary)
    list_res = ingestion_connector.list_documents(target.dataset_id, name=target.remote_document_name)
    absent = DeletedReconcileOutcome(False, True, False, "REMOTE_DOCUMENT_ABSENT")
    if _reports_document_absent(list_res, target.remote_document_name):
        return absent
    if list_res.status != "SUCCEEDED":
        return DeletedReconcileOutcome(False, False, True, f"RECONCILE_LIST_{list_res.reason}")
    docs = list_res.data["docs"]
    if not docs:
        return absent
    matches = _match_remote_documents_for_reconcile(
        docs,
        operation_key=target.operation_key,
        remote_document_name=target.remote_document_name,
        source_hash=target.source_hash,
        revision=target.revision,
        expected_size=plan.snapshot_size,
        bound_doc_ids=target.bound_doc_ids,
        expected_dataset_id=target.dataset_id,
    )
    recorded_id = target.ragflow_document_id
    if len(matches) > 1:
        return DeletedReconcileOutcome(False, False, False, "AMBIGUOUS_REMOTE_DOCUMENT")
    if not matches:
        # 清單只有同名異件且不含原文件識別時，原文件確實不在引擎內。
        listed_ids = {str(doc.get("id") or "").strip() for doc in docs}
        if recorded_id and recorded_id not in listed_ids:
            return absent
        return DeletedReconcileOutcome(False, False, False, "REMOTE_DOCUMENT_OWNERSHIP_MISMATCH")
    if recorded_id and matches[0] != recorded_id:
        return DeletedReconcileOutcome(False, False, False, "REMOTE_DOCUMENT_ID_MISMATCH")
    return DeletedReconcileOutcome(True, False, True, "REMOTE_DOCUMENT_RESURFACED")


def commit_deleted_document_reconcile_result(
    ctx: Any,
    *,
    plan: DeletedReconcilePlan,
    outcome: DeletedReconcileOutcome,
) -> dict[str, Any]:
    """TX2：重開命令並複核身分後記錄判定；確認重現才把 ``DELETED`` 轉回 ``WITHDRAW_PENDING``。"""
    ctx.require("MANAGER")
    target = plan.delete_plan
    if ctx.tenant != target.tenant_id:
        raise PermissionError("對帳結果回寫之租戶與目前執行上下文不符")
    registered = _resolve_registered_dataset(
        ctx,
        instance_id=target.instance_id,
        dataset_id=target.dataset_id,
        require_active=False,
    )
    key = (ctx.tenant, target.source_id, target.revision)
    row = ctx.conn.execute(
        """
        SELECT operation_key, base_url, ragflow_document_id, index_state, delete_receipt, deleted_at
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        FOR UPDATE
        """,
        key,
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    cur_op_key, cur_base_url, cur_doc_id, index_state, cur_receipt, cur_deleted_at = row
    _require_synced_endpoint_match(cur_base_url, registered_base_url=registered["base_url"])
    _require_synced_endpoint_match(target.synced_base_url, registered_base_url=cur_base_url)
    if cur_op_key != target.operation_key:
        raise PermissionError("ragflow_document_sync operation_key 與原對帳計畫不符")

    # 查詢清單期間若有另一次對帳轉態或完成刪除，本次清單已過時，不得覆寫。
    if (index_state, cur_doc_id, cur_receipt, cur_deleted_at) != (
        "DELETED",
        target.ragflow_document_id,
        target.existing_receipt,
        plan.deleted_at,
    ):
        ignored_reason = outcome.reason
        outcome = DeletedReconcileOutcome(False, False, True, "STALE_RECONCILE_RESULT_IGNORED")
    else:
        ignored_reason = None
    if outcome.resurfaced:
        index_state = "WITHDRAW_PENDING"
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'WITHDRAW_PENDING',
                deleted_at = NULL,
                delete_receipt = %s,
                revoked_at = COALESCE(revoked_at, clock_timestamp()),
                delete_requested_at = COALESCE(delete_requested_at, clock_timestamp()),
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (outcome.reason, *key),
        )
    ctx.audit(
        "RAGFLOW_DOC_DELETED_RECONCILE",
        target.source_id,
        revision=target.revision,
        dataset_id=target.dataset_id,
        base_url=target.synced_base_url,
        ragflow_document_id=cur_doc_id,
        index_state=index_state,
        resurfaced=outcome.resurfaced,
        engine_cleared=outcome.engine_cleared,
        reason=outcome.reason,
        ignored_reason=ignored_reason,
        previous_receipt=cur_receipt,
        previous_deleted_at=_format_ts(cur_deleted_at) if cur_deleted_at is not None else None,
    )
    return {
        "source_id": target.source_id,
        "revision": target.revision,
        "dataset_id": target.dataset_id,
        "ragflow_document_id": cur_doc_id,
        "index_state": index_state,
        "resurfaced": outcome.resurfaced,
        "engine_cleared": outcome.engine_cleared,
        "retryable": outcome.retryable,
        "reason": outcome.reason,
    }


def reconcile_deleted_document(
    session: Any,
    scope: Any,
    *,
    source_id: str,
    revision: int,
    ingestion_connector: RagflowIngestionConnector,
) -> dict[str, Any]:
    """引擎還原後對帳單筆已撤回文件：TX1 讀紀錄 → 交易外查清單 → TX2 轉回待刪除 → ``retry_pending_delete``。

    只有 ``engine_cleared=True`` 表示已確認引擎內沒有該文件；``index_state='DELETED'`` 僅為平台紀錄。
    """
    _require_session_command(session)
    with session.command(scope) as ctx:
        plan = prepare_deleted_document_reconcile(
            ctx,
            source_id=source_id,
            revision=revision,
            ingestion_connector=ingestion_connector,
        )
    if plan.action == "LIST":
        _assert_session_connection_idle(session)
        outcome = execute_deleted_document_reconcile_io(plan, ingestion_connector=ingestion_connector)
        with session.command(scope) as ctx:
            result = commit_deleted_document_reconcile_result(ctx, plan=plan, outcome=outcome)
        if not result["resurfaced"]:
            return result
    deletion = retry_pending_delete(
        session,
        scope,
        source_id=source_id,
        revision=revision,
        ingestion_connector=ingestion_connector,
    )
    # 他方已寫入 DELETED 而本次刪除失敗時，不得沿用他方結果宣稱引擎已清除。
    stale = deletion["reason"] == "STALE_DELETE_RESULT_IGNORED"
    return {
        "source_id": deletion["source_id"],
        "revision": deletion["revision"],
        "dataset_id": deletion["dataset_id"],
        "ragflow_document_id": deletion["ragflow_document_id"],
        "index_state": deletion["index_state"],
        "resurfaced": plan.action == "LIST",
        "engine_cleared": deletion["deleted"] and not stale,
        "retryable": deletion["retryable"] or stale,
        "reason": deletion["reason"],
    }


class PostgresRagflowMappingStore:
    """從 PostgreSQL 權威表讀取單一實例／憑證邊界內之 ``TrustedSourceMapping``。"""

    def __init__(
        self,
        ctx: Any,
        *,
        instance_id: str,
        base_url: str,
        credential_ref: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._ctx = ctx
        self._instance_id = _require_non_empty(instance_id, "instance_id")
        self._base_url = _validate_base_url(base_url)
        self._credential_ref = _require_non_empty(credential_ref, "credential_ref")
        self._clock = clock

    def list_mappings(self, scope: ServerRetrievalScope) -> list[TrustedSourceMapping]:
        if scope.tenant_id != self._ctx.tenant:
            return []
        check_time = _now_utc(self._clock)
        rows = self._ctx.conn.execute(
            """
            SELECT d.tenant_id, d.store_id, d.source_id, d.revision, d.dataset_id,
                   d.ragflow_document_id, d.channel, d.service_id, d.language, d.purpose,
                   d.source_context_purpose, d.visibility, d.source_uri, d.source_hash,
                   d.approval_id, d.approved_at, d.effective_from, d.effective_until,
                   d.index_state, d.indexed_dataset_id, d.indexed_document_id,
                   d.indexed_document_name, d.indexed_source_uri, d.indexed_source_hash,
                   d.indexed_source_revision, d.indexed_revision, d.indexed_at, d.revoked_at,
                   v.account_id, v.source_revision, v.observed_at, v.valid_until,
                   v.usage, v.confirmed,
                   source_allowed(v.id, v.revision, v.purpose, 'READ'),
                   ragflow_source_index_allowed(v.id, v.revision, v.purpose),
                   (v.observed_at <= statement_timestamp()),
                   d.instance_id, d.document_name, d.source_mode, d.snapshot_verified
            FROM ragflow_document_sync d
            JOIN ragflow_tenant_dataset td
              ON (d.tenant_id, d.instance_id, d.dataset_id, d.base_url) = (td.tenant_id, td.instance_id, td.dataset_id, td.base_url)
            JOIN source_version v
              ON (d.tenant_id, d.source_id, d.revision) = (v.tenant_id, v.id, v.revision)
            WHERE d.tenant_id = %s
              AND td.active = true
              AND d.instance_id = %s
              AND d.base_url = %s
              AND td.credential_ref = %s
              AND d.upload_state = 'UPLOADED'
              AND d.ragflow_document_id IS NOT NULL
            ORDER BY d.dataset_id, d.ragflow_document_id, d.revision DESC
            """,
            (self._ctx.tenant, self._instance_id, self._base_url, self._credential_ref),
        ).fetchall()

        mappings: list[TrustedSourceMapping] = []
        for row in rows:
            (
                tenant_id,
                store_id,
                source_id,
                revision,
                dataset_id,
                ragflow_document_id,
                channel,
                service_id,
                language,
                purpose,
                source_context_purpose,
                visibility,
                source_uri,
                source_hash,
                approval_id,
                approved_at,
                effective_from,
                effective_until,
                index_state,
                indexed_dataset_id,
                indexed_document_id,
                indexed_document_name,
                indexed_source_uri,
                indexed_source_hash,
                indexed_source_revision,
                indexed_revision,
                indexed_at,
                revoked_at,
                account_id,
                source_revision,
                observed_at,
                sv_valid_until,
                usage,
                confirmed,
                read_allowed,
                derive_index_allowed,
                observed_ready,
                row_instance_id,
                document_name,
                row_source_mode,
                row_snapshot_verified,
            ) = row

            tenant_str = str(tenant_id)
            store_str = str(store_id)
            source_str = str(source_id)
            rev_int = int(revision)
            source_mode_str = str(row_source_mode)
            snapshot_ok = bool(row_snapshot_verified)
            if source_mode_str == "web":
                try:
                    validate_external_web_url(source_uri)
                except UnsafeSourceUrlError:
                    snapshot_ok = False
            dt_eff_from = _require_aware_datetime(effective_from, "effective_from")
            dt_eff_until = _require_aware_datetime(effective_until, "effective_until")
            dt_approved_at = _require_aware_datetime(approved_at, "approved_at")

            if snapshot_ok:
                try:
                    expected_payload = build_sync_approval_payload(
                        tenant_id=tenant_str,
                        store_id=store_str,
                        source_id=source_str,
                        revision=rev_int,
                        instance_id=row_instance_id,
                        dataset_id=dataset_id,
                        channel=channel,
                        service_id=service_id,
                        language=language,
                        purpose=purpose,
                        source_context_purpose=source_context_purpose,
                        visibility=visibility,
                        source_mode=source_mode_str,
                        source_uri=source_uri,
                        actual_source_uri=source_uri,
                        source_hash=source_hash,
                        document_name=document_name,
                        effective_from=dt_eff_from,
                        effective_until=dt_eff_until,
                    )
                    approval_valid, _, approval_expiry = _verify_sync_approval(
                        self._ctx,
                        approval_id=str(approval_id),
                        expected_payload=expected_payload,
                        revision=rev_int,
                        check_time=check_time,
                        expected_approved_at=dt_approved_at,
                    )
                except (ValueError, UnsafeSourceUrlError):
                    approval_valid, approval_expiry = False, None
                    snapshot_ok = False
            else:
                approval_valid, approval_expiry = False, None
            if approval_expiry is not None and approval_expiry < dt_eff_until:
                if approval_expiry > dt_eff_from:
                    dt_eff_until = approval_expiry
                else:
                    approval_valid = False

            fact_ok, fact_from, fact_to = _verify_context_fact_scope(
                self._ctx,
                source_id=source_str,
                revision=rev_int,
                channel=channel,
                service_id=service_id,
                check_time=check_time,
                scope_channel=getattr(scope, "channel", None),
                scope_service_id=getattr(scope, "service_id", None),
            )
            consent_granted = (
                snapshot_ok
                and bool(read_allowed)
                and bool(derive_index_allowed)
                and bool(observed_ready)
                and fact_ok
            )
            if fact_ok and fact_from is not None and fact_to is not None:
                if fact_from > dt_eff_from:
                    dt_eff_from = fact_from
                if fact_to < dt_eff_until:
                    dt_eff_until = fact_to
                if dt_eff_from >= dt_eff_until:
                    consent_granted = False
                    dt_eff_from = _require_aware_datetime(effective_from, "effective_from")
                    dt_eff_until = _require_aware_datetime(effective_until, "effective_until")

            if sv_valid_until is not None:
                dt_sv_until = _require_aware_datetime(sv_valid_until, "valid_until")
                if dt_sv_until < dt_eff_until:
                    if dt_sv_until > dt_eff_from:
                        dt_eff_until = dt_sv_until
                    else:
                        consent_granted = False

            indexed_doc: IndexedDocumentVersion | None = None
            if (
                snapshot_ok
                and indexed_dataset_id is not None
                and indexed_document_id is not None
                and indexed_document_name is not None
                and indexed_source_uri is not None
                and indexed_source_hash is not None
                and indexed_source_revision is not None
                and indexed_revision is not None
            ):
                indexed_doc = IndexedDocumentVersion(
                    tenant_id=tenant_str,
                    dataset_id=indexed_dataset_id,
                    document_id=indexed_document_id,
                    document_name=indexed_document_name,
                    source_uri=indexed_source_uri,
                    source_hash=indexed_source_hash,
                    source_revision=indexed_source_revision,
                    revision=int(indexed_revision),
                    indexed_at=_format_ts(indexed_at) if indexed_at is not None else None,
                )

            mappings.append(
                TrustedSourceMapping(
                    tenant_id=tenant_str,
                    store={"tenant_id": tenant_str, "id": store_str},
                    channel=channel,
                    purpose=purpose,
                    visibility=visibility,
                    dataset_id=dataset_id,
                    source={"tenant_id": tenant_str, "id": source_str},
                    document=ragflow_document_id,
                    source_revision=source_revision,
                    source_hash=source_hash,
                    approval={"tenant_id": tenant_str, "id": str(approval_id)},
                    approved_at=_format_ts(dt_approved_at),
                    effective_from=_format_ts(dt_eff_from),
                    effective_until=_format_ts(dt_eff_until),
                    source_uri=source_uri,
                    revision=rev_int,
                    revoked_at=_format_ts(revoked_at) if revoked_at is not None else None,
                    confirmed=bool(confirmed),
                    usage=usage,
                    approved=approval_valid,
                    consent_granted=consent_granted,
                    service_id=service_id,
                    language=language,
                    index_state=index_state,
                    indexed_document=indexed_doc,
                    account_id=str(account_id),
                    observed_at=_format_ts(observed_at),
                    source_context_purpose=source_context_purpose,
                )
            )
        return mappings


def _resolve_retrieval_endpoint(
    ctx: Any,
    *,
    instance_id: str | None,
    config: RagflowConfig | None,
    credential_resolver: Callable[[str], str] | None,
    timeout_seconds: float,
) -> tuple[RagflowConfig, str | None, str | None, str | None, _EmptyMappingStore | None]:
    if config is None and credential_resolver is None:
        raise ValueError("必須提供 credential_resolver 或已綁定登記資訊之 config")
    requested_instance = instance_id if instance_id is not None else (config.instance_id if config is not None else None)
    datasets = list_tenant_datasets(ctx, instance_id=requested_instance, active_only=True)
    distinct_endpoints = {
        (row["instance_id"], _validate_base_url(row["base_url"]), row["credential_ref"])
        for row in datasets
    }
    if len(distinct_endpoints) > 1:
        raise PermissionError("租戶擁有多個 RAGFlow 實例或憑證邊界，請指定 instance_id")
    if len(distinct_endpoints) == 0:
        if requested_instance is not None:
            raise PermissionError("找不到有效的租戶專屬 RAGFlow 實例")
        # 尚未註冊任何 dataset 時，使用阻斷傳輸與空映射，確保絕對零外送。
        placeholder_cfg = config if config is not None else RagflowConfig(
            base_url="https://unregistered.invalid",
            api_key_provider=lambda: "unused-placeholder",
            timeout_seconds=timeout_seconds,
        )
        return placeholder_cfg, None, None, None, _EmptyMappingStore()

    reg_instance, reg_url, reg_cred = next(iter(distinct_endpoints))
    if config is not None:
        if (
            config.base_url != reg_url
            or config.credential_ref != reg_cred
            or (config.instance_id is not None and config.instance_id != reg_instance)
        ):
            raise PermissionError(
                "檢索 config 與伺服器登記之 instance_id／base_url／credential_ref 不符"
            )
        resolved_cfg = config
    else:
        assert credential_resolver is not None
        resolved_cfg = RagflowConfig(
            base_url=reg_url,
            api_key_provider=lambda ref=reg_cred: _require_non_empty(
                credential_resolver(ref), "resolved_api_key"
            ),
            timeout_seconds=timeout_seconds,
            instance_id=reg_instance,
            credential_ref=reg_cred,
        )
    return resolved_cfg, reg_instance, reg_url, reg_cred, None


def _credential_not_needed(credential_ref: str) -> str:
    raise PermissionError("列出來源不需要憑證")


def list_indexed_sources(
    ctx: Any,
    scope: ServerRetrievalScope,
    *,
    instance_id: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> list[TrustedSourceMapping]:
    """列出此範圍現在可檢索的來源：核准、同意、有效期間、索引與版本證據全部成立。零外部 I/O。"""
    from connectors.ragflow.retrieval import _mapping_scope_and_governance_reasons

    ctx.require("MANAGER")
    _, instance, base_url, credential_ref, _ = _resolve_retrieval_endpoint(
        ctx, instance_id=instance_id, config=None, credential_resolver=_credential_not_needed, timeout_seconds=5.0)
    if instance is None or base_url is None or credential_ref is None:
        return []
    store = PostgresRagflowMappingStore(
        ctx, instance_id=instance, base_url=base_url, credential_ref=credential_ref, clock=clock)
    now = _now_utc(clock)
    return [
        mapping for mapping in store.list_mappings(scope)
        if not _mapping_scope_and_governance_reasons(mapping, scope, (now,))[0]
        and mapping.indexed_document is not None
        and not mapping.is_index_lagging()
        and not mapping.provenance_mismatch_reasons()
    ]


def knowledge_search(
    ctx: Any,
    *,
    channel: str,
    purpose: str,
    visibility: str,
    query: str | Mapping[str, Any],
    config: RagflowConfig | None = None,
    credential_resolver: Callable[[str], str] | None = None,
    instance_id: str | None = None,
    timeout_seconds: float = 5.0,
    transport: RagflowTransport | None = None,
    actor_role: str | None = None,
    service_id: str | None = None,
    language: str | None = None,
    predicate: str | None = None,
    options: RetrievalOptions | None = None,
    request_overrides: Mapping[str, Any] | None = None,
    capability: Any = None,
    clock: Callable[[], datetime] | None = None,
) -> RetrievalOutcome:
    """文字與語音共用之唯讀 ``knowledge.search`` 查詢入口（嚴禁向上提權與跨實例混用）。"""
    effective_role = _resolve_effective_actor_role(ctx.role, actor_role)
    scope = ServerRetrievalScope(
        tenant_id=ctx.tenant,
        store={"tenant_id": ctx.tenant, "id": ctx.tenant},
        channel=channel,
        purpose=purpose,
        visibility=visibility,
        actor_role=effective_role,
        service_id=service_id,
        language=language,
        predicate=predicate,
    )
    resolved_cfg, reg_instance, reg_url, reg_cred, empty_store = _resolve_retrieval_endpoint(
        ctx,
        instance_id=instance_id,
        config=config,
        credential_resolver=credential_resolver,
        timeout_seconds=timeout_seconds,
    )
    if reg_instance is not None and reg_url is not None and reg_cred is not None:
        mapping_store: Any = PostgresRagflowMappingStore(
            ctx,
            instance_id=reg_instance,
            base_url=reg_url,
            credential_ref=reg_cred,
            clock=clock,
        )
        effective_transport: RagflowTransport = (
            transport if transport is not None else UrllibRagflowTransport()
        )
    else:
        mapping_store = empty_store
        effective_transport = _BlockedRetrievalTransport()

    cap = capability if capability is not None else default_read_capability()
    connector = RagflowRetrievalConnector(
        capabilities={CAPABILITY_KNOWLEDGE_SEARCH: cap},
        config=resolved_cfg,
        mapping_store=mapping_store,
        transport=effective_transport,
        clock=clock,
    )
    outcome = connector.retrieve(
        scope,
        query,
        options=options,
        request_overrides=request_overrides,
    )
    ctx.audit(
        "RAGFLOW_KNOWLEDGE_SEARCH",
        ctx.tenant,
        channel=channel,
        purpose=purpose,
        visibility=visibility,
        actor_role=effective_role,
        status=outcome.status,
        reason_code=outcome.reason_code,
        citation_count=len(outcome.verified_citations),
        isolation_breach=outcome.isolation_breach,
        fallback_used=outcome.fallback_used,
    )
    return outcome


__all__ = [
    "DeleteIoOutcome",
    "DeletedReconcileOutcome",
    "DeletedReconcilePlan",
    "PostgresRagflowMappingStore",
    "RAGFLOW_SYNC_DECISION_TYPE",
    "RAGFLOW_SYNC_OPERATION",
    "RAGFLOW_SYNC_POLICY_VERSION",
    "ReconcileIndexIoOutcome",
    "ReconcileIndexPlan",
    "RegisteredDatasetBoundary",
    "SourceIngestionDispatcher",
    "SyncDispatchPlan",
    "SyncIoOutcome",
    "WithdrawDispatchPlan",
    "build_remote_document_name",
    "build_sync_approval_payload",
    "build_sync_operation_key",
    "commit_deleted_document_reconcile_result",
    "commit_document_index_reconcile_result",
    "commit_source_document_delete_result",
    "commit_source_document_sync_result",
    "create_ingestion_connector",
    "execute_deleted_document_reconcile_io",
    "execute_document_index_reconcile_io",
    "execute_source_document_delete_io",
    "execute_source_document_sync_io",
    "knowledge_search",
    "list_indexed_sources",
    "list_tenant_datasets",
    "prepare_deleted_document_reconcile",
    "prepare_document_index_reconcile",
    "prepare_pending_delete_retry",
    "prepare_source_document_sync",
    "prepare_source_document_withdrawal",
    "reconcile_deleted_document",
    "reconcile_document_index",
    "reconcile_tenant_credential_refs",
    "register_tenant_dataset",
    "replay_document_index_change",
    "retry_pending_delete",
    "rotate_tenant_credential_ref",
    "sync_source_document",
    "withdraw_source_document",
]
