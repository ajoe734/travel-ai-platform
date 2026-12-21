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
- 任何外部上傳 I/O 前必先於 ``ragflow_document_sync`` 持久化穩定 ``operation_key``
  與 ``upload_state='DISPATCHING'``；結果 ``UNKNOWN`` 時先呼叫 ``list_documents``
  對帳，不得盲目重傳造成重複文件或主鍵衝突。
- ``reconcile_document_index`` 必須驗證遠端啟用狀態與完整 ``meta_fields``／``document_name``
  證據；缺失、停用或漂移時清除 8 欄 ``indexed_*`` provenance 並設為 ``LAGGING``，
  禁止引用。
- 撤回時立即寫入 ``revoked_at`` 與 ``index_state='WITHDRAW_PENDING'`` 阻擋檢索，
  再執行遠端停用與刪除；已成交條件（``order_terms``）與稽核證據（``historical_evidence``）
  不受撤回影響。
- ``knowledge_search`` 為文字（``LINE``/``WEB``/``EMAIL``）與語音（``VOICE``）共用唯讀
  入口，嚴格防止 ``ctx.role`` 向上提權。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import json
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from connectors.ragflow import (
    CAPABILITY_KNOWLEDGE_SEARCH,
    DocumentPayload,
    IndexedDocumentVersion,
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
    UrllibRagflowTransport,
    default_read_capability,
)
from services.authorization.canonical_json import payload_hash as canonical_payload_hash
from services.source_context.model import STATIC

RAGFLOW_SYNC_DECISION_TYPE = "KNOWLEDGE_INDEX_SYNC"
RAGFLOW_SYNC_POLICY_VERSION = "ragflow-index-v1"
RAGFLOW_SYNC_OPERATION = "ragflow.document.sync"

_REQUIRED_REMOTE_META_FIELDS = (
    "tenant_id",
    "store_id",
    "source_id",
    "revision",
    "source_revision",
    "source_uri",
    "source_hash",
    "channel",
    "service_id",
    "language",
    "purpose",
    "source_context_purpose",
    "visibility",
)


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
    url = _require_non_empty(value, "base_url").rstrip("/")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url 必須為合法 http(s) URL")
    if parsed.username or parsed.password:
        raise ValueError("base_url 不得內嵌帳號或密碼")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url 不得含 query 或 fragment")
    return url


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
) -> dict[str, Any]:
    """建立與 ``approval_record`` / ``decision_request`` 雜湊綁定的完整執行內容。"""
    clean_tenant = _require_uuid(tenant_id, "tenant_id")
    clean_store = _require_uuid(store_id, "store_id")
    clean_source = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")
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
        "source_uri": _require_non_empty(source_uri, "source_uri"),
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


def _clear_indexed_provenance_sql(ctx: Any, *, tenant_id: str, source_id: str, revision: int, new_state: str) -> None:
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
    tenant_id: str,
    store_id: str,
    source_id: str,
    revision: int,
    dataset_id: str,
    ragflow_document_id: str,
    document_name: str,
    source_uri: str,
    source_hash: str,
    source_revision: str,
    channel: str,
    service_id: str,
    language: str,
    purpose: str,
    source_context_purpose: str,
    visibility: str,
) -> tuple[str | None, list[str], dict[str, Any]]:
    """驗證遠端文件啟用狀態、檔名與完整 ``meta_fields``；回傳 ``(reason, drift_fields, verified)``。"""
    drift_fields: list[str] = []
    if not _is_remote_enabled(status_data.get("enabled")):
        drift_fields.append("enabled")
        return "REMOTE_DOCUMENT_DISABLED", drift_fields, {}

    remote_name = str(status_data.get("document_name") or "").strip()
    if not remote_name:
        drift_fields.append("document_name")
        return "REMOTE_METADATA_MISSING", drift_fields, {}
    if remote_name != document_name:
        drift_fields.append("document_name")
        return "REMOTE_PROVENANCE_DRIFT", drift_fields, {}

    raw_meta = status_data.get("meta_fields")
    if not isinstance(raw_meta, Mapping) or not raw_meta:
        return "REMOTE_METADATA_MISSING", list(_REQUIRED_REMOTE_META_FIELDS), {}

    missing = [key for key in _REQUIRED_REMOTE_META_FIELDS if key not in raw_meta or raw_meta[key] is None]
    if missing:
        return "REMOTE_METADATA_MISSING", missing, {}

    expected_meta: dict[str, str] = {
        "tenant_id": tenant_id,
        "store_id": store_id,
        "source_id": source_id,
        "source_revision": source_revision,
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
    document_name: str,
    source_hash: str,
    revision: int,
    expected_size: int | None,
    bound_doc_ids: set[str],
) -> list[str]:
    matched: list[str] = []
    for doc in docs:
        raw_id = doc.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        doc_id = raw_id.strip()
        if doc_id in bound_doc_ids:
            continue
        raw_meta = doc.get("meta_fields")
        meta = raw_meta if isinstance(raw_meta, Mapping) else {}
        if meta.get("operation_key") == operation_key:
            matched.append(doc_id)
            continue
        if str(doc.get("name") or "").strip() != document_name:
            continue
        if expected_size is not None and doc.get("size") is not None:
            try:
                if int(doc["size"]) != expected_size:
                    continue
            except (TypeError, ValueError):
                continue
        if not meta:
            matched.append(doc_id)
        elif meta.get("source_hash") == source_hash and meta.get("revision") in (revision, str(revision)):
            matched.append(doc_id)
    return matched


class _BlockedRetrievalTransport:
    """租戶尚無註冊 dataset 時使用的阻斷傳輸，確保絕不發出任何外部請求。"""

    def send(self, request: RagflowHttpRequest) -> RagflowHttpResponse:
        raise AssertionError(f"無註冊實例時嚴禁發出檢索請求: {request.url}")


class _EmptyMappingStore:
    def list_mappings(self, scope: ServerRetrievalScope) -> list[TrustedSourceMapping]:
        return []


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
    """登記單一租戶專屬 RAGFlow dataset 或 dedicated instance（限 ``MANAGER``）。"""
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
            "base_url": row[5],
            "embedding_model": row[6],
            "active": bool(row[7]),
        }
        for row in rows
    ]


def sync_source_document(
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
) -> dict[str, Any]:
    """將已確認、具衍生同意、批准與範圍證據之 ``source_version`` 同步至租戶專屬 RAGFlow dataset。"""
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
        source_uri=document_payload.source_uri,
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

    existing_row = ctx.conn.execute(
        """
        SELECT operation_key, upload_state, instance_id, dataset_id, ragflow_document_id,
               store_id, channel, service_id, language, purpose, source_context_purpose,
               visibility, source_uri, source_hash, document_name, approval_id,
               effective_from, effective_until, index_state, revoked_at
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()

    ragflow_doc_id: str | None = None
    if existing_row is None:
        # 外部 I/O 前先持久化穩定操作識別與 DISPATCHING 狀態，確保逾時／回應遺失仍可對帳。
        ctx.conn.execute(
            """
            INSERT INTO ragflow_document_sync (
                tenant_id, source_id, revision, instance_id, dataset_id,
                operation_key, upload_state, ragflow_document_id,
                store_id, channel, service_id, language, purpose, source_context_purpose,
                visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                effective_from, effective_until, index_state
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s
            )
            """,
            (
                ctx.tenant,
                clean_source_id,
                revision,
                clean_instance,
                clean_dataset,
                operation_key,
                "DISPATCHING",
                None,
                clean_store_id,
                clean_channel,
                clean_service_id,
                clean_language,
                clean_purpose,
                clean_sc_purpose,
                clean_visibility,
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
    else:
        (
            ex_op_key,
            ex_upload_state,
            ex_inst,
            ex_ds,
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
        ) = existing_row
        if ex_revoked_at is not None or ex_index_state in ("WITHDRAW_PENDING", "DELETED"):
            raise PermissionError("此來源版本已撤回，禁止重新同步")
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
            or ex_source_uri != document_payload.source_uri
            or ex_source_hash != document_payload.source_hash
            or ex_doc_name != document_payload.document_name
            or str(ex_approval_id) != clean_approval_id
            or _require_aware_datetime(ex_eff_from, "effective_from") != dt_from
            or _require_aware_datetime(ex_eff_until, "effective_until") != dt_until
        ):
            raise PermissionError("既有 operation_key 紀錄與本次同步內容不符，禁止重送")

        if ex_upload_state == "UPLOADED" and ex_doc_id:
            if ex_index_state in ("PENDING", "INDEXED"):
                return {
                    "status": "SUCCEEDED",
                    "reason": "ALREADY_SYNCED",
                    "retryable": False,
                    "operation_key": operation_key,
                    "upload_state": "UPLOADED",
                    "source_id": clean_source_id,
                    "revision": revision,
                    "instance_id": clean_instance,
                    "dataset_id": clean_dataset,
                    "ragflow_document_id": ex_doc_id,
                    "index_state": ex_index_state,
                }
            ragflow_doc_id = ex_doc_id
        elif ex_upload_state in ("DISPATCHING", "UNKNOWN") and not ex_doc_id:
            list_res = ingestion_connector.list_documents(
                clean_dataset, name=document_payload.document_name
            )
            if list_res.status != "SUCCEEDED":
                ctx.conn.execute(
                    """
                    UPDATE ragflow_document_sync
                    SET upload_state = 'UNKNOWN', index_state = 'LAGGING', updated_at = clock_timestamp()
                    WHERE tenant_id = %s AND source_id = %s AND revision = %s
                    """,
                    (ctx.tenant, clean_source_id, revision),
                )
                ctx.audit(
                    "RAGFLOW_DOC_SYNC",
                    clean_source_id,
                    revision=revision,
                    operation_key=operation_key,
                    upload_state="UNKNOWN",
                    index_state="LAGGING",
                    status="UNKNOWN",
                    reason=f"RECONCILE_LIST_{list_res.reason}",
                )
                return {
                    "status": "UNKNOWN",
                    "reason": f"RECONCILE_LIST_{list_res.reason}",
                    "retryable": True,
                    "operation_key": operation_key,
                    "upload_state": "UNKNOWN",
                    "source_id": clean_source_id,
                    "revision": revision,
                    "instance_id": clean_instance,
                    "dataset_id": clean_dataset,
                    "ragflow_document_id": None,
                    "index_state": "LAGGING",
                }
            bound_rows = ctx.conn.execute(
                """
                SELECT ragflow_document_id FROM ragflow_document_sync
                WHERE instance_id = %s AND dataset_id = %s
                  AND ragflow_document_id IS NOT NULL
                  AND NOT (tenant_id = %s AND source_id = %s AND revision = %s)
                """,
                (clean_instance, clean_dataset, ctx.tenant, clean_source_id, revision),
            ).fetchall()
            bound_doc_ids = {str(r[0]) for r in bound_rows if r[0]}
            expected_size = (
                len(document_payload.content_bytes)
                if document_payload.mode == "local" and document_payload.content_bytes is not None
                else None
            )
            matches = _match_remote_documents_for_reconcile(
                list_res.data.get("docs", []),
                operation_key=operation_key,
                document_name=document_payload.document_name,
                source_hash=document_payload.source_hash,
                revision=revision,
                expected_size=expected_size,
                bound_doc_ids=bound_doc_ids,
            )
            if len(matches) > 1:
                ctx.conn.execute(
                    """
                    UPDATE ragflow_document_sync
                    SET upload_state = 'UNKNOWN', index_state = 'LAGGING', updated_at = clock_timestamp()
                    WHERE tenant_id = %s AND source_id = %s AND revision = %s
                    """,
                    (ctx.tenant, clean_source_id, revision),
                )
                ctx.audit(
                    "RAGFLOW_DOC_SYNC",
                    clean_source_id,
                    revision=revision,
                    operation_key=operation_key,
                    upload_state="UNKNOWN",
                    index_state="LAGGING",
                    status="UNKNOWN",
                    reason="AMBIGUOUS_REMOTE_DOCUMENT",
                )
                return {
                    "status": "UNKNOWN",
                    "reason": "AMBIGUOUS_REMOTE_DOCUMENT",
                    "retryable": False,
                    "operation_key": operation_key,
                    "upload_state": "UNKNOWN",
                    "source_id": clean_source_id,
                    "revision": revision,
                    "instance_id": clean_instance,
                    "dataset_id": clean_dataset,
                    "ragflow_document_id": None,
                    "index_state": "LAGGING",
                }
            if len(matches) == 1:
                ragflow_doc_id = matches[0]
                ctx.conn.execute(
                    """
                    UPDATE ragflow_document_sync
                    SET ragflow_document_id = %s,
                        upload_state = 'UPLOADED',
                        updated_at = clock_timestamp()
                    WHERE tenant_id = %s AND source_id = %s AND revision = %s
                    """,
                    (ragflow_doc_id, ctx.tenant, clean_source_id, revision),
                )
            else:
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

    if ragflow_doc_id is None:
        upload_res = ingestion_connector.upload_document(clean_dataset, document_payload)
        if upload_res.status != "SUCCEEDED":
            new_upload_state = "UNKNOWN" if upload_res.status == "UNKNOWN" else "FAILED"
            new_index_state = "LAGGING" if upload_res.status == "UNKNOWN" else "FAILED"
            ctx.conn.execute(
                """
                UPDATE ragflow_document_sync
                SET upload_state = %s,
                    index_state = %s,
                    updated_at = clock_timestamp()
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (new_upload_state, new_index_state, ctx.tenant, clean_source_id, revision),
            )
            ctx.audit(
                "RAGFLOW_DOC_SYNC",
                clean_source_id,
                revision=revision,
                operation_key=operation_key,
                upload_state=new_upload_state,
                index_state=new_index_state,
                status=upload_res.status,
                reason=upload_res.reason,
            )
            return {
                "status": upload_res.status,
                "reason": upload_res.reason,
                "retryable": upload_res.retryable,
                "operation_key": operation_key,
                "upload_state": new_upload_state,
                "source_id": clean_source_id,
                "revision": revision,
                "instance_id": clean_instance,
                "dataset_id": clean_dataset,
                "ragflow_document_id": None,
                "index_state": new_index_state,
            }

        ragflow_doc_id = _extract_uploaded_document_id(upload_res.data.get("raw_data"))
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET ragflow_document_id = %s,
                upload_state = 'UPLOADED',
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (ragflow_doc_id, ctx.tenant, clean_source_id, revision),
        )

    meta_fields = {
        "operation_key": operation_key,
        "tenant_id": ctx.tenant,
        "store_id": clean_store_id,
        "source_id": clean_source_id,
        "revision": revision,
        "source_revision": sv_source_revision,
        "channel": clean_channel,
        "service_id": clean_service_id,
        "language": clean_language,
        "purpose": clean_purpose,
        "source_context_purpose": clean_sc_purpose,
        "visibility": clean_visibility,
        "source_uri": document_payload.source_uri,
        "source_hash": document_payload.source_hash,
    }
    meta_res = ingestion_connector.update_document_metadata(
        clean_dataset,
        ragflow_doc_id,
        meta_fields=meta_fields,
        enabled=1,
    )
    parse_res = None
    if meta_res.status == "SUCCEEDED" and trigger_parse:
        parse_res = ingestion_connector.trigger_parse(clean_dataset, [ragflow_doc_id])

    if meta_res.status == "UNKNOWN" or (parse_res is not None and parse_res.status == "UNKNOWN"):
        index_state = "LAGGING"
        op_status = "UNKNOWN"
        op_reason = meta_res.reason if meta_res.status == "UNKNOWN" else parse_res.reason
        retryable = True
    elif meta_res.status == "FAILED" or (parse_res is not None and parse_res.status == "FAILED"):
        index_state = "FAILED"
        op_status = "FAILED"
        op_reason = meta_res.reason if meta_res.status == "FAILED" else parse_res.reason
        retryable = False
    else:
        index_state = "PENDING"
        op_status = "SUCCEEDED"
        op_reason = "OK"
        retryable = False

    ctx.conn.execute(
        """
        UPDATE ragflow_document_sync
        SET index_state = %s,
            updated_at = clock_timestamp()
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (index_state, ctx.tenant, clean_source_id, revision),
    )
    ctx.audit(
        "RAGFLOW_DOC_SYNC",
        clean_source_id,
        revision=revision,
        operation_key=operation_key,
        upload_state="UPLOADED",
        instance_id=clean_instance,
        dataset_id=clean_dataset,
        ragflow_document_id=ragflow_doc_id,
        index_state=index_state,
        status=op_status,
    )
    return {
        "status": op_status,
        "reason": op_reason,
        "retryable": retryable,
        "operation_key": operation_key,
        "upload_state": "UPLOADED",
        "source_id": clean_source_id,
        "revision": revision,
        "instance_id": clean_instance,
        "dataset_id": clean_dataset,
        "ragflow_document_id": ragflow_doc_id,
        "index_state": index_state,
    }


def reconcile_document_index(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    ingestion_connector: RagflowIngestionConnector,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """對帳遠端 RAGFlow 啟用狀態與來源版本證據；缺失、停用或漂移時禁止引用。"""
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
        SELECT d.instance_id, d.dataset_id, d.ragflow_document_id, d.upload_state,
               d.store_id, d.channel, d.service_id, d.language, d.purpose,
               d.source_context_purpose, d.visibility, d.document_name,
               d.source_uri, d.source_hash, d.index_state, d.revoked_at,
               v.source_revision, v.usage, v.confirmed,
               source_allowed(v.id, v.revision, v.purpose, 'DERIVE')
        FROM ragflow_document_sync d
        JOIN source_version v
          ON (d.tenant_id, d.source_id, d.revision) = (v.tenant_id, v.id, v.revision)
        WHERE d.tenant_id = %s AND d.source_id = %s AND d.revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")

    (
        instance_id,
        dataset_id,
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
    ) = row

    if revoked_at is not None or current_state in ("WITHDRAW_PENDING", "DELETED") or usage != "ACTIVE":
        return {
            "status": "SKIPPED_WITHDRAWN",
            "reason": "DOCUMENT_WITHDRAWN_OR_INACTIVE",
            "retryable": False,
            "source_id": clean_source_id,
            "revision": revision,
            "dataset_id": dataset_id,
            "ragflow_document_id": ragflow_doc_id,
            "index_state": current_state,
        }

    registered = _resolve_registered_dataset(
        ctx,
        instance_id=instance_id,
        dataset_id=dataset_id,
        require_active=True,
    )
    _require_boundary_match(ctx, ingestion_connector, registered=registered)

    if not confirmed or not derive_allowed:
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=clean_source_id,
            revision=revision,
            new_state="LAGGING",
        )
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            clean_source_id,
            revision=revision,
            index_state="LAGGING",
            reason="SOURCE_NOT_AUTHORIZED_FOR_DERIVE",
        )
        return {
            "status": "FAILED",
            "reason": "SOURCE_NOT_AUTHORIZED_FOR_DERIVE",
            "retryable": False,
            "source_id": clean_source_id,
            "revision": revision,
            "dataset_id": dataset_id,
            "ragflow_document_id": ragflow_doc_id,
            "index_state": "LAGGING",
        }

    if upload_state != "UPLOADED" or not ragflow_doc_id:
        return {
            "status": "UNKNOWN",
            "reason": "UPLOAD_NOT_RECONCILED",
            "retryable": True,
            "source_id": clean_source_id,
            "revision": revision,
            "dataset_id": dataset_id,
            "ragflow_document_id": None,
            "index_state": current_state,
        }

    status_res = ingestion_connector.get_document_status(dataset_id, ragflow_doc_id)
    if status_res.status == "UNKNOWN":
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=clean_source_id,
            revision=revision,
            new_state="LAGGING",
        )
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            clean_source_id,
            revision=revision,
            index_state="LAGGING",
            reason=status_res.reason,
        )
        return {
            "status": "UNKNOWN",
            "reason": status_res.reason,
            "retryable": True,
            "source_id": clean_source_id,
            "revision": revision,
            "dataset_id": dataset_id,
            "ragflow_document_id": ragflow_doc_id,
            "index_state": "LAGGING",
        }

    if status_res.status == "FAILED":
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=clean_source_id,
            revision=revision,
            new_state="FAILED",
        )
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            clean_source_id,
            revision=revision,
            index_state="FAILED",
            reason=status_res.reason,
        )
        return {
            "status": "FAILED",
            "reason": status_res.reason,
            "retryable": False,
            "source_id": clean_source_id,
            "revision": revision,
            "dataset_id": dataset_id,
            "ragflow_document_id": ragflow_doc_id,
            "index_state": "FAILED",
        }

    remote_dataset_id = str(status_res.data.get("dataset_id", ""))
    remote_document_id = str(status_res.data.get("document_id", ""))
    if remote_dataset_id != dataset_id or remote_document_id != ragflow_doc_id:
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=clean_source_id,
            revision=revision,
            new_state="FAILED",
        )
        ctx.audit(
            "RAGFLOW_DOC_RECONCILE",
            clean_source_id,
            revision=revision,
            index_state="FAILED",
            reason="REMOTE_PROVENANCE_MISMATCH",
        )
        raise PermissionError("遠端 RAGFlow 回傳之 dataset_id 或 document_id 與紀錄不符")

    remote_state = str(status_res.data.get("index_state", "LAGGING"))
    if remote_state == "INDEXED":
        drift_reason, drift_fields, verified = _verify_remote_indexed_evidence(
            status_res.data,
            tenant_id=ctx.tenant,
            store_id=str(store_id),
            source_id=clean_source_id,
            revision=revision,
            dataset_id=dataset_id,
            ragflow_document_id=ragflow_doc_id,
            document_name=document_name,
            source_uri=source_uri,
            source_hash=source_hash,
            source_revision=source_revision,
            channel=channel,
            service_id=service_id,
            language=language,
            purpose=purpose,
            source_context_purpose=source_context_purpose,
            visibility=visibility,
        )
        if drift_reason is not None:
            _clear_indexed_provenance_sql(
                ctx,
                tenant_id=ctx.tenant,
                source_id=clean_source_id,
                revision=revision,
                new_state="LAGGING",
            )
            ctx.audit(
                "RAGFLOW_DOC_RECONCILE",
                clean_source_id,
                revision=revision,
                dataset_id=dataset_id,
                ragflow_document_id=ragflow_doc_id,
                index_state="LAGGING",
                reason=drift_reason,
                drift_fields=drift_fields,
            )
            return {
                "status": "FAILED",
                "reason": drift_reason,
                "drift_fields": drift_fields,
                "retryable": True,
                "source_id": clean_source_id,
                "revision": revision,
                "dataset_id": dataset_id,
                "ragflow_document_id": ragflow_doc_id,
                "index_state": "LAGGING",
                "indexed_at": None,
            }

        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'INDEXED',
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
                verified["dataset_id"],
                verified["document_id"],
                verified["document_name"],
                verified["source_uri"],
                verified["source_hash"],
                verified["source_revision"],
                verified["revision"],
                indexed_at,
                ctx.tenant,
                clean_source_id,
                revision,
            ),
        )
        new_state = "INDEXED"
    else:
        if remote_state not in ("PENDING", "LAGGING", "FAILED"):
            remote_state = "LAGGING"
        _clear_indexed_provenance_sql(
            ctx,
            tenant_id=ctx.tenant,
            source_id=clean_source_id,
            revision=revision,
            new_state=remote_state,
        )
        new_state = remote_state

    ctx.audit(
        "RAGFLOW_DOC_RECONCILE",
        clean_source_id,
        revision=revision,
        dataset_id=dataset_id,
        ragflow_document_id=ragflow_doc_id,
        index_state=new_state,
    )
    return {
        "status": "SUCCEEDED",
        "reason": "OK",
        "retryable": new_state in ("PENDING", "LAGGING"),
        "source_id": clean_source_id,
        "revision": revision,
        "dataset_id": dataset_id,
        "ragflow_document_id": ragflow_doc_id,
        "index_state": new_state,
        "indexed_at": _format_ts(indexed_at) if new_state == "INDEXED" else None,
    }


def _execute_delete_for_row(
    ctx: Any,
    *,
    clean_source_id: str,
    revision: int,
    instance_id: str,
    dataset_id: str,
    ragflow_doc_id: str | None,
    operation_key: str,
    document_name: str,
    source_hash: str,
    ingestion_connector: RagflowIngestionConnector,
) -> tuple[str, bool, bool, Any]:
    target_doc_id = ragflow_doc_id
    if not target_doc_id:
        list_res = ingestion_connector.list_documents(dataset_id, name=document_name)
        if list_res.status != "SUCCEEDED":
            return "WITHDRAW_PENDING", False, True, None
        bound_rows = ctx.conn.execute(
            """
            SELECT ragflow_document_id FROM ragflow_document_sync
            WHERE instance_id = %s AND dataset_id = %s
              AND ragflow_document_id IS NOT NULL
              AND NOT (tenant_id = %s AND source_id = %s AND revision = %s)
            """,
            (instance_id, dataset_id, ctx.tenant, clean_source_id, revision),
        ).fetchall()
        bound_doc_ids = {str(r[0]) for r in bound_rows if r[0]}
        matches = _match_remote_documents_for_reconcile(
            list_res.data.get("docs", []),
            operation_key=operation_key,
            document_name=document_name,
            source_hash=source_hash,
            revision=revision,
            expected_size=None,
            bound_doc_ids=bound_doc_ids,
        )
        if not matches:
            return "DELETED", True, False, None
        if len(matches) > 1:
            return "WITHDRAW_PENDING", False, False, None
        target_doc_id = matches[0]
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET ragflow_document_id = %s,
                upload_state = 'UPLOADED',
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (target_doc_id, ctx.tenant, clean_source_id, revision),
        )

    receipt = ingestion_connector.disable_and_delete_documents(dataset_id, [target_doc_id])
    if receipt.status == "DISABLED_AND_DELETED" and receipt.deleted:
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'DELETED',
                deleted_at = clock_timestamp(),
                delete_receipt = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (receipt.receipt_ref, ctx.tenant, clean_source_id, revision),
        )
        return "DELETED", True, False, receipt
    receipt_note = f"{receipt.status}:{receipt.reason}:{receipt.receipt_ref}"
    ctx.conn.execute(
        """
        UPDATE ragflow_document_sync
        SET index_state = 'WITHDRAW_PENDING',
            deleted_at = NULL,
            delete_receipt = %s,
            updated_at = clock_timestamp()
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (receipt_note, ctx.tenant, clean_source_id, revision),
    )
    return "WITHDRAW_PENDING", False, receipt.retryable, receipt


def withdraw_source_document(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    purpose: str,
    reason: str,
    ingestion_connector: RagflowIngestionConnector,
    withdraw_governance: bool = True,
) -> dict[str, Any]:
    """撤回來源：先於資料庫立即阻擋檢索，再向 RAGFlow 停用並刪除（不影響成交承諾）。"""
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
        SELECT instance_id, dataset_id, ragflow_document_id, source_context_purpose,
               operation_key, document_name, source_hash
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    instance_id, dataset_id, ragflow_doc_id, sc_purpose, op_key, doc_name, source_hash = row
    if sc_purpose != clean_purpose:
        raise PermissionError("撤回用途與同步紀錄不符")
    registered = _resolve_registered_dataset(
        ctx,
        instance_id=instance_id,
        dataset_id=dataset_id,
        require_active=False,
    )
    _require_boundary_match(ctx, ingestion_connector, registered=registered)

    if withdraw_governance:
        # 延遲匯入，避免無 psycopg 的離線單元測試在模組載入期失敗。
        from services.data_governance import access as governance

        governance.withdraw(ctx, clean_source_id, clean_purpose, revision=revision, reason=clean_reason)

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

    final_state, deleted, retryable, receipt = _execute_delete_for_row(
        ctx,
        clean_source_id=clean_source_id,
        revision=revision,
        instance_id=instance_id,
        dataset_id=dataset_id,
        ragflow_doc_id=ragflow_doc_id,
        operation_key=op_key,
        document_name=doc_name,
        source_hash=source_hash,
        ingestion_connector=ingestion_connector,
    )
    if receipt is None and final_state == "DELETED":
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'DELETED',
                deleted_at = clock_timestamp(),
                delete_receipt = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            ("NO_REMOTE_DOCUMENT_CONFIRMED", ctx.tenant, clean_source_id, revision),
        )

    ctx.audit(
        "RAGFLOW_DOC_WITHDRAW",
        clean_source_id,
        revision=revision,
        dataset_id=dataset_id,
        ragflow_document_id=ragflow_doc_id,
        index_state=final_state,
        receipt_status=receipt.status if receipt is not None else final_state,
        deleted=deleted,
    )
    return {
        "source_id": clean_source_id,
        "revision": revision,
        "dataset_id": dataset_id,
        "ragflow_document_id": ragflow_doc_id,
        "index_state": final_state,
        "revoked": True,
        "deleted": deleted,
        "retryable": retryable,
        "receipt": receipt,
    }


def retry_pending_delete(
    ctx: Any,
    *,
    source_id: str,
    revision: int,
    ingestion_connector: RagflowIngestionConnector,
) -> dict[str, Any]:
    """對處於 ``WITHDRAW_PENDING`` 之紀錄重試遠端停用與刪除。"""
    ctx.require("MANAGER")
    clean_source_id = _require_uuid(source_id, "source_id")
    if type(revision) is not int or revision < 1:
        raise ValueError("revision 必須為正整數")

    row = ctx.conn.execute(
        """
        SELECT instance_id, dataset_id, ragflow_document_id, index_state, delete_receipt,
               operation_key, document_name, source_hash
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    instance_id, dataset_id, ragflow_doc_id, index_state, existing_receipt, op_key, doc_name, source_hash = row
    if index_state == "DELETED":
        return {
            "source_id": clean_source_id,
            "revision": revision,
            "dataset_id": dataset_id,
            "ragflow_document_id": ragflow_doc_id,
            "index_state": "DELETED",
            "deleted": True,
            "retryable": False,
            "receipt_ref": existing_receipt,
        }
    if index_state != "WITHDRAW_PENDING":
        raise ValueError(f"僅允許重試 WITHDRAW_PENDING 紀錄，目前狀態為 {index_state}")

    registered = _resolve_registered_dataset(
        ctx,
        instance_id=instance_id,
        dataset_id=dataset_id,
        require_active=False,
    )
    _require_boundary_match(ctx, ingestion_connector, registered=registered)

    final_state, deleted, retryable, receipt = _execute_delete_for_row(
        ctx,
        clean_source_id=clean_source_id,
        revision=revision,
        instance_id=instance_id,
        dataset_id=dataset_id,
        ragflow_doc_id=ragflow_doc_id,
        operation_key=op_key,
        document_name=doc_name,
        source_hash=source_hash,
        ingestion_connector=ingestion_connector,
    )
    if receipt is None and final_state == "DELETED":
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'DELETED',
                deleted_at = clock_timestamp(),
                delete_receipt = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            ("NO_REMOTE_DOCUMENT_CONFIRMED", ctx.tenant, clean_source_id, revision),
        )

    ctx.audit(
        "RAGFLOW_DOC_DELETE_RETRY",
        clean_source_id,
        revision=revision,
        dataset_id=dataset_id,
        ragflow_document_id=ragflow_doc_id,
        index_state=final_state,
        receipt_status=receipt.status if receipt is not None else final_state,
        deleted=deleted,
    )
    return {
        "source_id": clean_source_id,
        "revision": revision,
        "dataset_id": dataset_id,
        "ragflow_document_id": ragflow_doc_id,
        "index_state": final_state,
        "deleted": deleted,
        "retryable": retryable,
        "receipt": receipt,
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
                   d.instance_id, d.document_name
            FROM ragflow_document_sync d
            JOIN ragflow_tenant_dataset td
              ON (d.tenant_id, d.instance_id, d.dataset_id) = (td.tenant_id, td.instance_id, td.dataset_id)
            JOIN source_version v
              ON (d.tenant_id, d.source_id, d.revision) = (v.tenant_id, v.id, v.revision)
            WHERE d.tenant_id = %s
              AND td.active = true
              AND d.instance_id = %s
              AND td.base_url = %s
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
            ) = row

            tenant_str = str(tenant_id)
            store_str = str(store_id)
            source_str = str(source_id)
            rev_int = int(revision)
            dt_eff_from = _require_aware_datetime(effective_from, "effective_from")
            dt_eff_until = _require_aware_datetime(effective_until, "effective_until")
            dt_approved_at = _require_aware_datetime(approved_at, "approved_at")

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
                source_uri=source_uri,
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
                bool(read_allowed)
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
                indexed_dataset_id is not None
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
    "PostgresRagflowMappingStore",
    "RAGFLOW_SYNC_DECISION_TYPE",
    "RAGFLOW_SYNC_OPERATION",
    "RAGFLOW_SYNC_POLICY_VERSION",
    "build_sync_approval_payload",
    "build_sync_operation_key",
    "create_ingestion_connector",
    "knowledge_search",
    "list_tenant_datasets",
    "reconcile_document_index",
    "register_tenant_dataset",
    "retry_pending_delete",
    "sync_source_document",
    "withdraw_source_document",
]
