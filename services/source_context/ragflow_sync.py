"""RAGFlow v1.1.0 租戶隔離來源同步、對帳、撤回與共用檢索入口（``RAG-ENGINE-01``）。

本模組串接既有 ``StoreSession``／``ExecutionContext``、``source_version``、
``source_allowed(...)``、``services.data_governance.access`` 以及
``connectors.ragflow``（``ingestion`` 與 ``retrieval``），遵守以下邊界：
- 不於模組頂層匯入 ``psycopg``，可於無 PostgreSQL 環境進行離線邏輯驗證。
- 所有 ``ctx.audit(action, subject, **detail)`` 之 ``subject`` 必為合法 UUID，
  對齊 ``services/organization/install.sql`` 的 ``scope_event.subject uuid NOT NULL``。
- 不直接查詢 ``source_consent``（其 SELECT RLS 限 ``MANAGER``）；讀取與同步資格一律經
  ``SECURITY DEFINER`` 函式 ``source_allowed(id, revision, purpose, 'READ')`` 判定。
- ``ragflow_document_sync`` 僅在 ``reconcile_document_index`` 驗證遠端 ``run == DONE``
  （映射為 ``INDEXED``）且 ``(dataset_id, document_id)`` 相符後，才同時寫入所有 8 欄
  ``indexed_*`` provenance 並將 ``index_state`` 設為 ``'INDEXED'``。
- 撤回時立即寫入 ``revoked_at`` 與 ``index_state='WITHDRAW_PENDING'`` 阻擋檢索，
  再執行遠端停用與刪除；僅在確認 ``receipt.deleted == True`` 時才標為 ``'DELETED'``。
  已成交條件（``order_terms``）與稽核證據（``historical_evidence``）不受撤回影響。
- ``knowledge_search`` 為文字（``LINE``/``WEB``/``EMAIL``）與語音（``VOICE``）共用唯讀
  入口，嚴格防止 ``ctx.role`` 向上提權。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from connectors.ragflow import (
    CAPABILITY_KNOWLEDGE_SEARCH,
    DocumentPayload,
    IndexedDocumentVersion,
    RAGFLOW_V1_1_0_PIN,
    RagflowConfig,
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
    TrustedSourceMapping,
    UrllibRagflowTransport,
    default_read_capability,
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


def _require_boundary_match(
    ctx: Any,
    ingestion_connector: RagflowIngestionConnector,
    *,
    instance_id: str,
    dataset_id: str,
) -> None:
    if not isinstance(ingestion_connector, RagflowIngestionConnector):
        raise ValueError("ingestion_connector 必須為 RagflowIngestionConnector 實例")
    boundary = ingestion_connector.boundary
    if (
        boundary.tenant_id != ctx.tenant
        or boundary.instance_id != instance_id
        or boundary.dataset_id != dataset_id
    ):
        raise PermissionError("ingestion_connector 邊界與租戶／實例／dataset 不符")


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
) -> dict[str, Any]:
    """將已確認且有同意授權之 ``source_version`` 同步至租戶專屬 RAGFlow dataset。"""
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

    _require_boundary_match(
        ctx,
        ingestion_connector,
        instance_id=clean_instance,
        dataset_id=clean_dataset,
    )

    ds_row = ctx.conn.execute(
        """
        SELECT 1 FROM ragflow_tenant_dataset
        WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s AND active = true
        """,
        (ctx.tenant, clean_instance, clean_dataset),
    ).fetchone()
    if not ds_row:
        raise PermissionError("找不到有效的租戶專屬 RAGFlow dataset")

    sv_row = ctx.conn.execute(
        """
        SELECT purpose, usage, confirmed, source_allowed(id, revision, purpose, 'READ')
        FROM source_version
        WHERE tenant_id = %s AND id = %s AND revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not sv_row:
        raise PermissionError("找不到指定的 source_version")
    sv_purpose, sv_usage, sv_confirmed, sv_allowed = sv_row
    if sv_purpose != clean_sc_purpose or sv_usage != "ACTIVE" or not sv_confirmed or not sv_allowed:
        raise PermissionError("來源版本未確認、已撤回、用途不符或缺少有效同意")

    upload_res = ingestion_connector.upload_document(clean_dataset, document_payload)
    if upload_res.status != "SUCCEEDED":
        return {
            "status": upload_res.status,
            "reason": upload_res.reason,
            "retryable": upload_res.retryable,
            "source_id": clean_source_id,
            "revision": revision,
            "dataset_id": clean_dataset,
            "ragflow_document_id": None,
            "index_state": None,
        }

    ragflow_doc_id = _extract_uploaded_document_id(upload_res.data.get("raw_data"))
    meta_fields = {
        "tenant_id": ctx.tenant,
        "store_id": clean_store_id,
        "source_id": clean_source_id,
        "revision": revision,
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
        INSERT INTO ragflow_document_sync (
            tenant_id, source_id, revision, instance_id, dataset_id, ragflow_document_id,
            store_id, channel, service_id, language, purpose, source_context_purpose,
            visibility, source_uri, source_hash, document_name, approval_id, approved_at,
            effective_from, effective_until, index_state
        ) VALUES (
            %s, %s, %s, %s, %s, %s,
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
            ragflow_doc_id,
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
            dt_approved,
            dt_from,
            dt_until,
            index_state,
        ),
    )
    ctx.audit(
        "RAGFLOW_DOC_SYNC",
        clean_source_id,
        revision=revision,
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
    """對帳遠端 RAGFlow 解析狀態；僅確認 ``INDEXED`` 且識別一致時寫入 8 欄 provenance。"""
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
        SELECT d.instance_id, d.dataset_id, d.ragflow_document_id, d.document_name,
               d.source_uri, d.source_hash, d.index_state, d.revoked_at,
               v.source_revision, v.usage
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
        document_name,
        source_uri,
        source_hash,
        current_state,
        revoked_at,
        source_revision,
        usage,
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

    _require_boundary_match(
        ctx,
        ingestion_connector,
        instance_id=instance_id,
        dataset_id=dataset_id,
    )

    status_res = ingestion_connector.get_document_status(dataset_id, ragflow_doc_id)
    if status_res.status == "UNKNOWN":
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'LAGGING', updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (ctx.tenant, clean_source_id, revision),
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
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'FAILED', updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (ctx.tenant, clean_source_id, revision),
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
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = 'FAILED', updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (ctx.tenant, clean_source_id, revision),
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
        remote_name = str(status_res.data.get("document_name") or "").strip() or document_name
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
                remote_dataset_id,
                remote_document_id,
                remote_name,
                source_uri,
                source_hash,
                source_revision,
                revision,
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
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET index_state = %s, updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (remote_state, ctx.tenant, clean_source_id, revision),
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
        SELECT instance_id, dataset_id, ragflow_document_id, source_context_purpose
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    instance_id, dataset_id, ragflow_doc_id, sc_purpose = row
    if sc_purpose != clean_purpose:
        raise PermissionError("撤回用途與同步紀錄不符")
    _require_boundary_match(
        ctx,
        ingestion_connector,
        instance_id=instance_id,
        dataset_id=dataset_id,
    )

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

    receipt = ingestion_connector.disable_and_delete_documents(dataset_id, [ragflow_doc_id])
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
        final_state = "DELETED"
    else:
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
        final_state = "WITHDRAW_PENDING"

    ctx.audit(
        "RAGFLOW_DOC_WITHDRAW",
        clean_source_id,
        revision=revision,
        dataset_id=dataset_id,
        ragflow_document_id=ragflow_doc_id,
        index_state=final_state,
        receipt_status=receipt.status,
        deleted=receipt.deleted,
    )
    return {
        "source_id": clean_source_id,
        "revision": revision,
        "dataset_id": dataset_id,
        "ragflow_document_id": ragflow_doc_id,
        "index_state": final_state,
        "revoked": True,
        "deleted": receipt.deleted,
        "retryable": receipt.retryable,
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
        SELECT instance_id, dataset_id, ragflow_document_id, index_state, delete_receipt
        FROM ragflow_document_sync
        WHERE tenant_id = %s AND source_id = %s AND revision = %s
        """,
        (ctx.tenant, clean_source_id, revision),
    ).fetchone()
    if not row:
        raise PermissionError("找不到指定的 ragflow_document_sync 紀錄")
    instance_id, dataset_id, ragflow_doc_id, index_state, existing_receipt = row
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

    _require_boundary_match(
        ctx,
        ingestion_connector,
        instance_id=instance_id,
        dataset_id=dataset_id,
    )
    receipt = ingestion_connector.disable_and_delete_documents(dataset_id, [ragflow_doc_id])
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
        final_state = "DELETED"
    else:
        receipt_note = f"{receipt.status}:{receipt.reason}:{receipt.receipt_ref}"
        ctx.conn.execute(
            """
            UPDATE ragflow_document_sync
            SET delete_receipt = %s,
                updated_at = clock_timestamp()
            WHERE tenant_id = %s AND source_id = %s AND revision = %s
            """,
            (receipt_note, ctx.tenant, clean_source_id, revision),
        )
        final_state = "WITHDRAW_PENDING"

    ctx.audit(
        "RAGFLOW_DOC_DELETE_RETRY",
        clean_source_id,
        revision=revision,
        dataset_id=dataset_id,
        ragflow_document_id=ragflow_doc_id,
        index_state=final_state,
        receipt_status=receipt.status,
        deleted=receipt.deleted,
    )
    return {
        "source_id": clean_source_id,
        "revision": revision,
        "dataset_id": dataset_id,
        "ragflow_document_id": ragflow_doc_id,
        "index_state": final_state,
        "deleted": receipt.deleted,
        "retryable": receipt.retryable,
        "receipt": receipt,
    }


class PostgresRagflowMappingStore:
    """從 PostgreSQL 權威表讀取 ``TrustedSourceMapping``（不直接讀 ``source_consent``）。"""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx

    def list_mappings(self, scope: ServerRetrievalScope) -> list[TrustedSourceMapping]:
        if scope.tenant_id != self._ctx.tenant:
            return []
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
                   (v.observed_at <= statement_timestamp())
            FROM ragflow_document_sync d
            JOIN ragflow_tenant_dataset td
              ON (d.tenant_id, d.instance_id, d.dataset_id) = (td.tenant_id, td.instance_id, td.dataset_id)
            JOIN source_version v
              ON (d.tenant_id, d.source_id, d.revision) = (v.tenant_id, v.id, v.revision)
            WHERE d.tenant_id = %s AND td.active = true
            ORDER BY d.dataset_id, d.ragflow_document_id, d.revision DESC
            """,
            (self._ctx.tenant,),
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
                allowed,
                observed_ready,
            ) = row

            tenant_str = str(tenant_id)
            dt_eff_from = _require_aware_datetime(effective_from, "effective_from")
            dt_eff_until = _require_aware_datetime(effective_until, "effective_until")
            consent_granted = bool(allowed) and bool(observed_ready)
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
                    store={"tenant_id": tenant_str, "id": str(store_id)},
                    channel=channel,
                    purpose=purpose,
                    visibility=visibility,
                    dataset_id=dataset_id,
                    source={"tenant_id": tenant_str, "id": str(source_id)},
                    document=ragflow_document_id,
                    source_revision=source_revision,
                    source_hash=source_hash,
                    approval={"tenant_id": tenant_str, "id": str(approval_id)},
                    approved_at=_format_ts(approved_at),
                    effective_from=_format_ts(dt_eff_from),
                    effective_until=_format_ts(dt_eff_until),
                    source_uri=source_uri,
                    revision=int(revision),
                    revoked_at=_format_ts(revoked_at) if revoked_at is not None else None,
                    confirmed=bool(confirmed),
                    usage=usage,
                    approved=True,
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


def knowledge_search(
    ctx: Any,
    *,
    channel: str,
    purpose: str,
    visibility: str,
    query: str | Mapping[str, Any],
    config: RagflowConfig,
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
    """文字與語音共用之唯讀 ``knowledge.search`` 查詢入口（嚴禁向上提權）。"""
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
    cap = capability if capability is not None else default_read_capability()
    connector = RagflowRetrievalConnector(
        capabilities={CAPABILITY_KNOWLEDGE_SEARCH: cap},
        config=config,
        mapping_store=PostgresRagflowMappingStore(ctx),
        transport=transport if transport is not None else UrllibRagflowTransport(),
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
    "knowledge_search",
    "list_tenant_datasets",
    "reconcile_document_index",
    "register_tenant_dataset",
    "retry_pending_delete",
    "sync_source_document",
    "withdraw_source_document",
]
