"""RAG-ENGINE-01 PostgreSQL 16 租戶隔離、RLS、混合模式 trigger、批准與撤回實測（hosted CI 執行）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import psycopg
from psycopg.pq import TransactionStatus
import pytest

from connectors.ragflow import (
    DatasetOverrideError,
    DocumentPayload,
    LiveSourceBoundaryError,
    RagflowConfig,
    RagflowHttpRequest,
    RagflowHttpResponse,
    RagflowIngestionConnector,
    ScopeAuthorizationError,
    SyncHttpRequest,
    SyncHttpResponse,
    TenantInstanceBoundary,
)
from db.repository import approval_repository, db as repo_db
from db.seeds import full_v1 as seed
from services.authorization import canonical_json
from services.data_governance import access as governance
from services.organization.context import StoreSession, change_member
from services.source_context import ragflow_sync, service
from services.source_context.model import Fact

NOW = datetime.now(timezone.utc)
EFF_FROM = NOW - timedelta(hours=2)
EFF_UNTIL = NOW + timedelta(days=30)


@pytest.fixture(scope="module", autouse=True)
def install(admin_database_url):
    root = Path(__file__).resolve().parents[3] / "services"
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        if admin.execute("SELECT to_regclass('public.scope_event')").fetchone()[0] is None:
            admin.execute((root / "organization/install.sql").read_text())
        folder = root / "source_context"
        # 重新安裝以確保最新 schema / trigger / SECURITY DEFINER 函式就位
        if admin.execute("SELECT to_regclass('public.context_fact')").fetchone()[0] is None:
            admin.execute((folder / "install.sql").read_text())
            admin.execute((folder / "uninstall.sql").read_text())
            admin.execute((folder / "install.sql").read_text())
        elif (
            admin.execute("SELECT to_regproc('public.ragflow_source_index_allowed')").fetchone()[0] is None
            or admin.execute("SELECT to_regproc('public.guard_ragflow_tenant_dataset_isolation')").fetchone()[0] is None
            or admin.execute("SELECT to_regproc('public.guard_ragflow_document_sync_endpoint')").fetchone()[0] is None
            or admin.execute("SELECT to_regproc('public.normalize_ragflow_base_url')").fetchone()[0] is None
            or admin.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'ragflow_document_sync'
                  AND column_name = 'base_url'
                """
            ).fetchone() is None
            or admin.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'ragflow_document_sync'
                  AND column_name = 'parse_state'
                """
            ).fetchone() is None
            or admin.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'ragflow_document_sync'
                  AND column_name = 'reconcile_version'
                """
            ).fetchone() is None
        ):
            admin.execute((folder / "uninstall.sql").read_text())
            admin.execute((folder / "install.sql").read_text())


@pytest.fixture
def stores(conn, admin_database_url):
    org, manager_actor = uuid4(), uuid4()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, org)
        seed.enroll(admin, org, manager_actor, login)
        admin.execute(
            "UPDATE store_membership SET store_role='MANAGER' WHERE actor_id=%s",
            (manager_actor,),
        )
    session = StoreSession(conn, organization_id=org, actor_id=manager_actor)
    a, b = (seed.ids(org, label) for label in ("north", "south"))
    for x in (a, b):
        with session.command(session.switch(x["store"])) as ctx:
            seed.itinerary(ctx.conn, x)
    return session, a, b, login


class _FakeSyncTransport:
    def __init__(self, responses: list[SyncHttpResponse | Exception]):
        self._responses = list(responses)
        self.requests: list[SyncHttpRequest] = []

    def send(self, request: SyncHttpRequest) -> SyncHttpResponse:
        self.requests.append(request)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _sync_absent(identifier: str) -> SyncHttpResponse:
    """``v1.1.0`` 依識別或檔名查無文件時的回覆。"""
    return SyncHttpResponse(
        200, json.dumps({"code": 102, "message": f"you don't own the document {identifier}"}).encode("utf-8"))


class _FakeRetrievalTransport:
    def __init__(self, responses: list[RagflowHttpResponse | Exception]):
        self._responses = list(responses)
        self.requests: list[RagflowHttpRequest] = []

    def send(self, request: RagflowHttpRequest) -> RagflowHttpResponse:
        self.requests.append(request)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _sync_ok(data) -> SyncHttpResponse:
    return SyncHttpResponse(
        status_code=200,
        body=json.dumps({"code": 0, "data": data}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )


def _ret_ok(chunks: list[dict]) -> RagflowHttpResponse:
    return RagflowHttpResponse(
        status_code=200,
        body={"code": 0, "data": {"chunks": chunks, "doc_aggs": []}},
    )


def _seed_source(
    ctx,
    store_info,
    *,
    source_id: str | None = None,
    expected_revision: int = 0,
    source_revision: str = "rev-1",
    purpose: str = "guest_terms",
    channel: str = "LINE",
    service_id: str = "room-deluxe",
    confirmed: bool = True,
    with_consent: bool = True,
    allow_derivation: bool = True,
) -> tuple[str, int]:
    sid = source_id or str(uuid4())
    src = dict(
        seed.source(store_info),
        purpose=purpose,
        external_ref=sid,
        source_revision=source_revision,
        observed_at=(datetime.now(timezone.utc) - timedelta(minutes=30 - expected_revision)).isoformat(),
    )
    fact = Fact(
        service_id,
        channel,
        "description",
        "入住時間 15:00",
        "入住時間 15:00，退房時間 11:00。",
        EFF_FROM,
        EFF_UNTIL,
    )
    rev = service.record(
        ctx,
        src,
        source_id=sid,
        expected_revision=expected_revision,
        fragment_ref=f"doc:{expected_revision + 1}",
        confirmed=confirmed,
        kind="DOCUMENT",
        facts=[fact],
    )
    if confirmed and with_consent:
        now = datetime.now(timezone.utc)
        governance.consent(
            ctx,
            sid,
            purpose,
            revision=rev,
            evidence_ref="synthetic-consent-ref",
            allowed_until=now + timedelta(days=7),
            retain_until=now + timedelta(days=30),
            retention_basis="BUSINESS",
            allow_derivation=allow_derivation,
        )
    return sid, rev


def _seed_sync_approval(
    ctx,
    store_info,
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
    payload: DocumentPayload,
    effective_from: datetime = EFF_FROM,
    effective_until: datetime = EFF_UNTIL,
    approved_at: datetime | None = None,
) -> tuple[str, datetime]:
    ts_approved = approved_at or EFF_FROM
    decision_id = str(uuid4())
    approval_id = str(uuid4())
    approval_payload = ragflow_sync.build_sync_approval_payload(
        tenant_id=store_info["store"],
        store_id=store_info["store"],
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
        source_mode=payload.mode,
        source_uri=payload.source_uri,
        actual_source_uri=payload.effective_source_uri,
        source_hash=payload.source_hash,
        document_name=payload.document_name,
        effective_from=effective_from,
        effective_until=effective_until,
    )
    phash = canonical_json.payload_hash(approval_payload)
    expires_iso = (NOW + timedelta(days=30)).isoformat().replace("+00:00", "Z")
    approved_iso = ts_approved.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    approval_repository.create_decision_request(
        ctx.conn,
        tenant_id=store_info["store"],
        decision_id=decision_id,
        revision=1,
        work_id=store_info["work"],
        decision_type=ragflow_sync.RAGFLOW_SYNC_DECISION_TYPE,
        options=[{"option_id": "approve", "label": "Approve sync"}],
        payload_hash=phash,
        target_revision=revision,
        expires_at=expires_iso,
        requested_role="MANAGER",
        display_payload=approval_payload,
    )
    approval_repository.approve_decision(
        ctx.conn,
        tenant_id=store_info["store"],
        decision_id=decision_id,
        reviewed_revision=1,
        selected_option_id="approve",
        approval_id=approval_id,
        approved_by={"actor_kind": "EMPLOYEE", "actor_id": ctx.actor},
        verified_actor_ref=f"actor:{ctx.actor}",
        approved_payload=approval_payload,
        payload_hash=phash,
        scope_manifest=[
            {
                "item_id": "sync",
                "operation": ragflow_sync.RAGFLOW_SYNC_OPERATION,
                "dataset_id": dataset_id,
                "source_id": source_id,
                "revision": revision,
            }
        ],
        approved_at=approved_iso,
        policy_version=ragflow_sync.RAGFLOW_SYNC_POLICY_VERSION,
        expires_at=expires_iso,
        confirmation_evidence="synthetic-approval-evidence",
    )
    return approval_id, ts_approved


def _remote_doc(
    tenant_id: str,
    doc_id: str,
    dataset_id: str,
    source_id: str,
    revision: int,
    payload: DocumentPayload,
    *,
    instance_id: str,
    source_revision: str = "rev-1",
    channel: str = "LINE",
    service_id: str = "room-deluxe",
    language: str = "zh-TW",
    purpose: str = "POLICY",
    source_context_purpose: str = "guest_terms",
    visibility: str = "traveler_visible",
    status: str = "1",
    run: str | None = None,
    ingestion_status: str | None = None,
    operation_key: str | None = None,
) -> dict:
    op_key = operation_key or ragflow_sync.build_sync_operation_key(
        tenant_id=tenant_id,
        source_id=source_id,
        revision=revision,
        instance_id=instance_id,
        dataset_id=dataset_id,
    )
    remote_name = ragflow_sync.build_remote_document_name(payload.document_name, op_key)
    doc: dict = {
        "id": doc_id,
        "dataset_id": dataset_id,
        "name": remote_name,
        "status": status,
        "chunk_count": 2,
        "meta_fields": {
            "operation_key": op_key,
            "tenant_id": tenant_id,
            "store_id": tenant_id,
            "source_id": source_id,
            "revision": revision,
            "source_revision": source_revision,
            "source_mode": payload.mode,
            "source_uri": payload.source_uri,
            "source_hash": payload.source_hash,
            "channel": channel,
            "service_id": service_id,
            "language": language,
            "purpose": purpose,
            "source_context_purpose": source_context_purpose,
            "visibility": visibility,
        },
    }
    if ingestion_status is not None:
        doc["ingestion_status"] = ingestion_status
        if run is not None:
            doc["run"] = run
    else:
        doc["run"] = "DONE" if run is None else run
    if payload.content_size is not None:
        doc["size"] = payload.content_size
    return doc


def _boundary(
    tenant_id: str,
    instance_id: str,
    dataset_id: str,
    cred_ref: str,
    *,
    base_url: str = "http://ragflow.internal:9380",
    isolation_mode: str = "DEDICATED_DATASET",
) -> TenantInstanceBoundary:
    return TenantInstanceBoundary(
        tenant_id=tenant_id,
        instance_id=instance_id,
        dataset_id=dataset_id,
        base_url=base_url,
        api_key="ci-test-only-placeholder",
        credential_ref=cred_ref,
        isolation_mode=isolation_mode,
    )


def _bound_cfg(instance_id: str, cred_ref: str, base_url: str = "http://ragflow.internal:9380") -> RagflowConfig:
    return RagflowConfig(
        base_url=base_url,
        api_key_provider=lambda: "ci-test-only-placeholder",
        instance_id=instance_id,
        credential_ref=cred_ref,
    )


def test_tenant_dataset_isolation_and_mixed_mode_bidirectional_guards(stores, conn, admin_database_url):
    session, a, b, login = stores
    inst_shared = f"shared-{uuid4().hex[:8]}"
    ds_shared_a = f"ds-a-{uuid4().hex[:8]}"
    ds_shared_b = f"ds-b-{uuid4().hex[:8]}"
    cred_shared = f"projects/ci/secrets/shared-{uuid4().hex[:8]}/versions/1"

    inst_ded = f"ded-{uuid4().hex[:8]}"
    cred_ded = f"projects/ci/secrets/ded-{uuid4().hex[:8]}/versions/1"
    inst_mix = f"mix-{uuid4().hex[:8]}"
    cred_mix = f"projects/ci/secrets/mix-{uuid4().hex[:8]}/versions/1"
    inst_b_tmp = f"btmp-{uuid4().hex[:8]}"
    cred_b_tmp = f"projects/ci/secrets/btmp-{uuid4().hex[:8]}/versions/1"

    with session.command(session.switch(a["store"])) as ctx:
        # 租戶 A 登記 DEDICATED_DATASET 與 DEDICATED_INSTANCE
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_shared,
            dataset_id=ds_shared_a,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_shared,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_ded,
            dataset_id=f"ds-ded-{uuid4().hex[:8]}",
            isolation_mode="DEDICATED_INSTANCE",
            credential_ref=cred_ded,
            base_url="https://ragflow-ded-a.internal",
            embedding_model="BAAI/bge-m3@BAAI",
        )

    # 租戶 B 看不到租戶 A 的 dataset（RLS）
    with session.command(session.switch(b["store"])) as ctx:
        assert ragflow_sync.list_tenant_datasets(ctx) == []
        # 合法共用正例：A 與 B 皆為 DEDICATED_DATASET，共用同 instance_id 與 credential_ref，但使用不同 dataset_id
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_shared,
            dataset_id=ds_shared_b,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_shared,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        # 建立混合模式反向測試用 DEDICATED_DATASET 列
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_mix,
            dataset_id=f"ds-mix-{uuid4().hex[:8]}",
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_mix,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        # 建立 UPDATE 測試用獨立列
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_b_tmp,
            dataset_id=f"ds-btmp-{uuid4().hex[:8]}",
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_b_tmp,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )

    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        # 既有同 (instance_id, dataset_id) 拒絕
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', 'ref-b', 'http://ragflow.internal:9380', 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], inst_shared, ds_shared_a),
            )
        # 混合模式正向插入：A 為 DEDICATED_INSTANCE，B 插 DEDICATED_DATASET 用同 instance 或同 credential 必拒
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, 'ds-b-mix-inst', 'DEDICATED_DATASET', 'ref-b-uniq-1', 'https://ragflow-ded-b.internal', 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], inst_ded),
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, 'inst-b-uniq-1', 'ds-b-mix-cred', 'DEDICATED_DATASET', %s, 'https://ragflow-ded-b.internal', 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], cred_ded),
            )
        # 混合模式反向插入：B 已佔 DEDICATED_DATASET (inst_mix, cred_mix)，A 插 DEDICATED_INSTANCE 必拒
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, 'ds-a-mix-inst', 'DEDICATED_INSTANCE', 'ref-a-uniq-1', 'https://ragflow-ded-a2.internal', 'BAAI/bge-m3@BAAI')
                """,
                (a["store"], inst_mix),
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, 'inst-a-uniq-1', 'ds-a-mix-cred', 'DEDICATED_INSTANCE', %s, 'https://ragflow-ded-a2.internal', 'BAAI/bge-m3@BAAI')
                """,
                (a["store"], cred_mix),
            )
        # UPDATE 拒絕：B 將獨立列改成佔用 A 的 DEDICATED_INSTANCE 之 instance_id / credential_ref
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                "UPDATE ragflow_tenant_dataset SET instance_id = %s WHERE tenant_id = %s AND instance_id = %s",
                (inst_ded, b["store"], inst_b_tmp),
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                "UPDATE ragflow_tenant_dataset SET credential_ref = %s WHERE tenant_id = %s AND instance_id = %s",
                (cred_ded, b["store"], inst_b_tmp),
            )
        # UPDATE 拒絕：A 與 B 共用 DEDICATED_DATASET 後，A 不可就地升級為 DEDICATED_INSTANCE
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                "UPDATE ragflow_tenant_dataset SET isolation_mode = 'DEDICATED_INSTANCE' WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                (a["store"], inst_shared, ds_shared_a),
            )

    # VIEWER / OPERATOR 不可寫入 ragflow_tenant_dataset
    for role in ("VIEWER", "OPERATOR"):
        other = StoreSession(conn, organization_id=session.org, actor_id=uuid4())
        with session.command(session.switch(a["store"])) as ctx:
            change_member(ctx, other.actor, login=login, role=role)
        with other.command(other.switch(a["store"])) as ctx:
            with pytest.raises(PermissionError):
                ragflow_sync.register_tenant_dataset(
                    ctx,
                    instance_id=f"blocked-{uuid4().hex[:8]}",
                    dataset_id="ds-blocked",
                    isolation_mode="DEDICATED_DATASET",
                    credential_ref="ref-blocked",
                    base_url="http://ragflow.internal:9380",
                    embedding_model="BAAI/bge-m3@BAAI",
                )


def test_sync_reconcile_drift_recovery_unknown_retry_and_cross_tenant_zero_leak(stores):
    session, a, b, _ = stores
    inst = f"inst-{uuid4().hex[:8]}"
    ds_a = f"ds-a-{uuid4().hex[:8]}"
    cred_a = f"projects/ci/secrets/{ds_a}/versions/1"
    cfg = _bound_cfg(inst, cred_a)
    content = b"check-in starts at 15:00"
    payload = DocumentPayload(
        document_name="checkin.txt",
        source_uri="gs://travel-ci/a/checkin.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds_a,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_a,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        source_id, rev = _seed_source(ctx, a, purpose="guest_terms", channel="LINE", service_id="room-deluxe")
        aid, ts_approved = _seed_sync_approval(
            ctx,
            a,
            source_id=source_id,
            revision=rev,
            instance_id=inst,
            dataset_id=ds_a,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            payload=payload,
        )

        # Finding 1: 錯誤 base_url / credential_ref 之 config 與 connector 必拒且零外送
        bad_tr = _FakeRetrievalTransport([])
        with pytest.raises(PermissionError):
            ragflow_sync.knowledge_search(
                ctx,
                channel="LINE",
                purpose="POLICY",
                visibility="traveler_visible",
                query="幾點入住",
                config=_bound_cfg(inst, cred_a, base_url="http://different.invalid"),
                transport=bad_tr,
            )
        assert bad_tr.requests == []

    op_key = ragflow_sync.build_sync_operation_key(
        tenant_id=a["store"],
        source_id=source_id,
        revision=rev,
        instance_id=inst,
        dataset_id=ds_a,
    )
    remote_name = ragflow_sync.build_remote_document_name(payload.document_name, op_key)

    # Finding 4: 上傳回應遺失（TimeoutError）→ 交易外執行、DB 耐久記錄 UNKNOWN；重試先 GET list 對帳接回確證遠端檔名零重複 POST
    doc_id = f"doc-{uuid4().hex[:8]}"
    lost_ing = RagflowIngestionConnector(
        _boundary(a["store"], inst, ds_a, cred_a),
        transport=_FakeSyncTransport([TimeoutError("lost response")]),
    )
    lost = ragflow_sync.sync_source_document(
        session,
        scope_a,
        source_id=source_id,
        revision=rev,
        instance_id=inst,
        dataset_id=ds_a,
        channel="LINE",
        service_id="room-deluxe",
        language="zh-TW",
        purpose="POLICY",
        source_context_purpose="guest_terms",
        visibility="traveler_visible",
        document_payload=payload,
        approval_id=aid,
        approved_at=ts_approved,
        effective_from=EFF_FROM,
        effective_until=EFF_UNTIL,
        ingestion_connector=lost_ing,
    )
    assert lost["status"] == "UNKNOWN"
    assert lost["upload_state"] == "UNKNOWN"
    retry_tr = _FakeSyncTransport(
        [
            _sync_ok({"docs": [{"id": doc_id, "name": remote_name, "size": len(content)}]}),
            _sync_ok({"id": doc_id}),
            _sync_ok({}),
        ]
    )
    synced = ragflow_sync.sync_source_document(
        session,
        scope_a,
        source_id=source_id,
        revision=rev,
        instance_id=inst,
        dataset_id=ds_a,
        channel="LINE",
        service_id="room-deluxe",
        language="zh-TW",
        purpose="POLICY",
        source_context_purpose="guest_terms",
        visibility="traveler_visible",
        document_payload=payload,
        approval_id=aid,
        approved_at=ts_approved,
        effective_from=EFF_FROM,
        effective_until=EFF_UNTIL,
        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds_a, cred_a), transport=retry_tr),
    )
    assert synced["index_state"] == "PENDING"
    assert synced["ragflow_document_id"] == doc_id
    assert not any(r.method == "POST" and "/documents" in r.url for r in retry_tr.requests)

    # Finding 2: 遠端停用或 metadata 漂移禁止標 INDEXED 且 0 引用
    drifted_doc = _remote_doc(
        a["store"], doc_id, ds_a, source_id, rev, payload, instance_id=inst, status="0"
    )
    drifted = ragflow_sync.reconcile_document_index(
        session,
        scope_a,
        source_id=source_id,
        require_index_change=False,
        revision=rev,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds_a, cred_a),
            transport=_FakeSyncTransport([_sync_ok({"docs": [drifted_doc]})]),
        ),
    )
    assert drifted["status"] == "FAILED"
    assert drifted["index_state"] == "LAGGING"

    with session.command(scope_a) as ctx:
        lag = ragflow_sync.knowledge_search(
            ctx,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=cfg,
            transport=_FakeRetrievalTransport([]),
        )
        assert lag.status == "UNKNOWN"
        assert lag.reason_code == "INDEX_LAG"

    # 修復遠端啟用與完整 metadata 後恢復 INDEXED
    ok_doc = _remote_doc(a["store"], doc_id, ds_a, source_id, rev, payload, instance_id=inst, status="1")
    reconciled = ragflow_sync.reconcile_document_index(
        session,
        scope_a,
        source_id=source_id,
        require_index_change=False,
        revision=rev,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds_a, cred_a),
            transport=_FakeSyncTransport([_sync_ok({"docs": [ok_doc]})]),
        ),
    )
    assert reconciled["index_state"] == "INDEXED"

    with session.command(scope_a) as ctx:
        # 合法查詢
        ok_chunk = {
            "id": "c-1",
            "content": "入住時間為 15:00。",
            "document_id": doc_id,
            "document_keyword": remote_name,
            "dataset_id": ds_a,
            "similarity": 0.9,
        }
        found = ragflow_sync.knowledge_search(
            ctx,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            service_id="room-deluxe",
            language="zh-TW",
            query="幾點入住",
            config=cfg,
            transport=_FakeRetrievalTransport([_ret_ok([ok_chunk])]),
        )
        assert found.status == "FOUND"
        assert len(found.verified_citations) == 1

        # 跨租戶 chunk 注入 → isolation_breach=True 且零引用
        evil_chunk = {
            "id": "c-evil",
            "content": "tenant b secret",
            "document_id": "doc-b-secret",
            "document_keyword": "secret.txt",
            "dataset_id": "ds-b-other",
            "similarity": 0.99,
        }
        breach = ragflow_sync.knowledge_search(
            ctx,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=cfg,
            transport=_FakeRetrievalTransport([_ret_ok([evil_chunk])]),
        )
        assert breach.status == "UNKNOWN"
        assert breach.isolation_breach is True
        assert breach.verified_citations == ()

        # LIVE 欄位與 caller override 必須阻擋
        with pytest.raises(LiveSourceBoundaryError):
            ragflow_sync.knowledge_search(
                ctx,
                channel="LINE",
                purpose="POLICY",
                visibility="traveler_visible",
                predicate="price",
                query="今晚房價",
                config=cfg,
                transport=_FakeRetrievalTransport([]),
            )
        with pytest.raises(DatasetOverrideError):
            ragflow_sync.knowledge_search(
                ctx,
                channel="LINE",
                purpose="POLICY",
                visibility="traveler_visible",
                query="幾點入住",
                config=cfg,
                request_overrides={"dataset_ids": ["ds-b-other"]},
                transport=_FakeRetrievalTransport([]),
            )

    # 租戶 B 查不到租戶 A 的已索引文件（指定 A 的 instance_id 拒絕；未指定時回 NO_ANSWER 零外送）
    with session.command(session.switch(b["store"])) as ctx:
        tr_blocked = _FakeRetrievalTransport([])
        with pytest.raises(PermissionError):
            ragflow_sync.knowledge_search(
                ctx,
                channel="LINE",
                purpose="POLICY",
                visibility="traveler_visible",
                query="幾點入住",
                config=cfg,
                transport=tr_blocked,
            )
        assert tr_blocked.requests == []
        tr_empty = _FakeRetrievalTransport([])
        empty = ragflow_sync.knowledge_search(
            ctx,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=RagflowConfig(
                base_url="http://ragflow.internal:9380",
                api_key_provider=lambda: "ci-test-only-placeholder",
            ),
            transport=tr_empty,
        )
        assert empty.status == "NO_ANSWER"
        assert tr_empty.requests == []


def test_approval_derive_consent_channel_scope_and_visibility_isolation(stores, conn):
    session, a, _, login = stores
    viewer = StoreSession(conn, organization_id=session.org, actor_id=uuid4())
    operator = StoreSession(conn, organization_id=session.org, actor_id=uuid4())
    inst = f"inst-{uuid4().hex[:8]}"
    ds = f"ds-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    cfg = _bound_cfg(inst, cred)
    content = b"internal sop"
    payload = DocumentPayload(
        document_name="sop.txt",
        source_uri="gs://travel-ci/a/sop.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        change_member(ctx, viewer.actor, login=login, role="VIEWER")
        change_member(ctx, operator.actor, login=login, role="OPERATOR")
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        ro_id, ro_rev = _seed_source(ctx, a, purpose="guest_terms", channel="WEB", allow_derivation=False)
        ro_aid, ro_ts = _seed_sync_approval(
            ctx, a, source_id=ro_id, revision=ro_rev, instance_id=inst, dataset_id=ds,
            channel="WEB", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        line_id, line_rev = _seed_source(ctx, a, purpose="guest_terms", channel="LINE")
        web_aid, web_ts = _seed_sync_approval(
            ctx, a, source_id=line_id, revision=line_rev, instance_id=inst, dataset_id=ds,
            channel="WEB", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        source_id, rev = _seed_source(ctx, a, purpose="internal_note", channel="WEB")
        int_aid, int_ts = _seed_sync_approval(
            ctx, a, source_id=source_id, revision=rev, instance_id=inst, dataset_id=ds,
            channel="WEB", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="internal_note", visibility="internal", payload=payload,
        )

    # 1. 僅讀同意（allow_derivation=False）不可同步
    with pytest.raises(PermissionError):
        ragflow_sync.sync_source_document(
            session, scope_a, source_id=ro_id, revision=ro_rev, instance_id=inst, dataset_id=ds,
            channel="WEB", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible",
            document_payload=payload, approval_id=ro_aid, approved_at=ro_ts,
            effective_from=EFF_FROM, effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=_FakeSyncTransport([])),
        )

    # 2. 跨渠道（context_fact 限 LINE，嘗試同步 WEB）必拒
    with pytest.raises(PermissionError):
        ragflow_sync.sync_source_document(
            session, scope_a, source_id=line_id, revision=line_rev, instance_id=inst, dataset_id=ds,
            channel="WEB", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible",
            document_payload=payload, approval_id=web_aid, approved_at=web_ts,
            effective_from=EFF_FROM, effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=_FakeSyncTransport([])),
        )

    # 3. 隨機 uuid4() 當 approval_id 必拒
    with pytest.raises(PermissionError):
        ragflow_sync.sync_source_document(
            session, scope_a, source_id=line_id, revision=line_rev, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible",
            document_payload=payload, approval_id=str(uuid4()), approved_at=EFF_FROM,
            effective_from=EFF_FROM, effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=_FakeSyncTransport([])),
        )

    # 4. internal_note 合法同步與對帳
    int_op_key = ragflow_sync.build_sync_operation_key(
        tenant_id=a["store"], source_id=source_id, revision=rev, instance_id=inst, dataset_id=ds,
    )
    int_remote_name = ragflow_sync.build_remote_document_name(payload.document_name, int_op_key)
    doc_id = f"doc-int-{uuid4().hex[:8]}"
    ragflow_sync.sync_source_document(
        session, scope_a, source_id=source_id, revision=rev, instance_id=inst, dataset_id=ds,
        channel="WEB", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
        source_context_purpose="internal_note", visibility="internal",
        document_payload=payload, approval_id=int_aid, approved_at=int_ts,
        effective_from=EFF_FROM, effective_until=EFF_UNTIL,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([_sync_ok([{"id": doc_id}]), _sync_ok({"id": doc_id}), _sync_ok({})]),
        ),
    )
    ragflow_sync.reconcile_document_index(
        session, scope_a, require_index_change=False, source_id=source_id, revision=rev,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([
                _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, source_id, rev, payload, instance_id=inst, channel="WEB", source_context_purpose="internal_note", visibility="internal")]})
            ]),
        ),
    )

    # VIEWER 無法提權、無法查詢 internal、且 RLS 隱藏 internal 文件列
    with viewer.command(viewer.switch(a["store"])) as ctx:
        assert (
            ctx.conn.execute(
                "SELECT count(*) FROM ragflow_document_sync WHERE ragflow_document_id=%s",
                (doc_id,),
            ).fetchone()[0]
            == 0
        )
        with pytest.raises(ScopeAuthorizationError):
            ragflow_sync.knowledge_search(
                ctx, channel="WEB", purpose="POLICY", visibility="internal", query="SOP",
                config=cfg, transport=_FakeRetrievalTransport([]),
            )
        with pytest.raises(ScopeAuthorizationError):
            ragflow_sync.knowledge_search(
                ctx, channel="WEB", purpose="POLICY", visibility="traveler_visible",
                actor_role="OPERATOR", query="SOP", config=cfg, transport=_FakeRetrievalTransport([]),
            )

    # OPERATOR 可讀取並檢索 internal_note
    with operator.command(operator.switch(a["store"])) as ctx:
        out = ragflow_sync.knowledge_search(
            ctx, channel="WEB", purpose="POLICY", visibility="internal", query="SOP",
            config=cfg,
            transport=_FakeRetrievalTransport([
                _ret_ok([{
                    "id": "c-int", "content": "internal sop", "document_id": doc_id,
                    "document_keyword": int_remote_name, "dataset_id": ds, "similarity": 0.88,
                }])
            ]),
        )
        assert out.status == "FOUND"
        assert len(out.verified_citations) == 1

    # 撤銷批准後檢索立即停止
    with session.command(session.switch(a["store"])) as ctx:
        approval_repository.revoke_approval(
            ctx.conn,
            tenant_id=a["store"],
            revocation_id=str(uuid4()),
            approval_id=int_aid,
            revoked_by={"actor_kind": "EMPLOYEE", "actor_id": ctx.actor},
            reason="撤銷衍生索引批准",
            effective_at=(datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z"),
        )
    with operator.command(operator.switch(a["store"])) as ctx:
        revoked_out = ragflow_sync.knowledge_search(
            ctx, channel="WEB", purpose="POLICY", visibility="internal", query="SOP",
            config=cfg, transport=_FakeRetrievalTransport([]),
        )
        assert revoked_out.status == "NO_ANSWER"


def test_withdrawal_stops_retrieval_handles_5xx_recovery_and_preserves_order_terms(stores):
    session, a, _, _ = stores
    inst = f"inst-{uuid4().hex[:8]}"
    ds = f"ds-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    cfg = _bound_cfg(inst, cred)
    content = b"refund policy before withdrawal"
    payload = DocumentPayload(
        document_name="refund.txt",
        source_uri="gs://travel-ci/a/refund.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        governance.consent(
            ctx, a["version"], "QUOTE", revision=1, evidence_ref="order-consent",
            allowed_until=datetime.now(timezone.utc) + timedelta(days=7),
            retain_until=datetime.now(timezone.utc) + timedelta(days=30),
            retention_basis="BUSINESS", allow_derivation=True,
        )
        ragflow_sync.register_tenant_dataset(
            ctx, instance_id=inst, dataset_id=ds, isolation_mode="DEDICATED_DATASET",
            credential_ref=cred, base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        source_id, rev = _seed_source(ctx, a, purpose="guest_terms", channel="VOICE")
        aid, ts_approved = _seed_sync_approval(
            ctx, a, source_id=source_id, revision=rev, instance_id=inst, dataset_id=ds,
            channel="VOICE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )

    doc_id = f"doc-wd-{uuid4().hex[:8]}"
    ragflow_sync.sync_source_document(
        session, scope_a, source_id=source_id, revision=rev, instance_id=inst, dataset_id=ds,
        channel="VOICE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
        source_context_purpose="guest_terms", visibility="traveler_visible",
        document_payload=payload, approval_id=aid, approved_at=ts_approved,
        effective_from=EFF_FROM, effective_until=EFF_UNTIL,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([_sync_ok([{"id": doc_id}]), _sync_ok({"id": doc_id}), _sync_ok({})]),
        ),
    )
    ragflow_sync.reconcile_document_index(
        session, scope_a, require_index_change=False, source_id=source_id, revision=rev,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([
                _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, source_id, rev, payload, instance_id=inst, channel="VOICE")]})
            ]),
        ),
    )

    # 撤回時刪除遇 503 → TX1 耐久提交 WITHDRAW_PENDING、立即停止檢索
    wd = ragflow_sync.withdraw_source_document(
        session, scope_a, require_index_change=False, source_id=source_id, revision=rev, purpose="guest_terms", reason="停止適用",
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([_sync_ok({}), SyncHttpResponse(503, b"unavailable")]),
        ),
    )
    assert wd["index_state"] == "WITHDRAW_PENDING"
    assert wd["deleted"] is False

    with session.command(scope_a) as ctx:
        stopped = ragflow_sync.knowledge_search(
            ctx, channel="VOICE", purpose="POLICY", visibility="traveler_visible", query="退款",
            config=cfg, transport=_FakeRetrievalTransport([]),
        )
        assert stopped.status == "NO_ANSWER"

    # 重試刪除恢復成功 → DELETED
    retried = ragflow_sync.retry_pending_delete(
        session, scope_a, source_id=source_id, revision=rev,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([_sync_ok({}), _sync_ok({}), _sync_absent(doc_id)]),
        ),
    )
    assert retried["index_state"] == "DELETED"
    assert retried["deleted"] is True

    with session.command(scope_a) as ctx:
        # 已成交條件與稽核證據保留不受影響
        assert service.order_terms(ctx, a["order"])["content"] == {"promise": "原條件"}
        proof = service.historical_evidence(ctx, a["order"], a["version"], 1, basis="BUSINESS")
        assert proof["use"] == "order_audit"


def test_install_sql_indexed_provenance_check_and_approval_fk(stores, admin_database_url):
    session, a, _, _ = stores
    inst = f"inst-chk-{uuid4().hex[:8]}"
    ds = f"ds-chk-{uuid4().hex[:8]}"
    content = b"check constraint doc"
    payload = DocumentPayload(
        document_name="chk.txt",
        source_uri="gs://travel-ci/chk.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )
    with session.command(session.switch(a["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx, instance_id=inst, dataset_id=ds, isolation_mode="DEDICATED_DATASET",
            credential_ref=f"ref-{ds}", base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        source_id, rev = _seed_source(ctx, a, purpose="guest_terms")
        aid, ts_approved = _seed_sync_approval(
            ctx, a, source_id=source_id, revision=rev, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )

    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        # 隨機不存在之 approval_id 被 FK 阻擋
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'DISPATCHING', NULL,
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'LAGGING'
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-fk-{uuid4().hex}", a["store"], payload.source_hash, str(uuid4()), EFF_FROM, EFF_FROM, EFF_UNTIL),
            )
        # base_url 與 ragflow_tenant_dataset 不符被 4 欄複合 FK 阻擋
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state
                ) VALUES (
                    %s, %s, %s, %s, %s, 'https://replacement.invalid',
                    %s, 'DISPATCHING', NULL,
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'LAGGING'
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-fk-url-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL),
            )
        # 缺 indexed_dataset_id 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state,
                    indexed_dataset_id, indexed_document_id, indexed_document_name,
                    indexed_source_uri, indexed_source_hash, indexed_source_revision,
                    indexed_revision, indexed_at
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'UPLOADED', 'doc-chk',
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'INDEXED',
                    NULL, 'doc-chk', 'chk.txt',
                    'gs://travel-ci/chk.txt', %s, 'rev-1',
                    1, %s
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-chk-1-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL, payload.source_hash, NOW),
            )
        # upload_state='UPLOADED' 但 ragflow_document_id=NULL 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'UPLOADED', NULL,
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'PENDING'
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-chk-2-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL),
            )
        # upload_state='UNKNOWN' 但 ragflow_document_id 非 NULL 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'UNKNOWN', 'doc-chk',
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'LAGGING'
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-chk-3-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL),
            )
        # parse_state='UNKNOWN' 但尚未 UPLOADED 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, parse_state, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'DISPATCHING', 'UNKNOWN', NULL,
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'LAGGING'
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-chk-4-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL),
            )
        # index_state='INDEXED' 但 snapshot_verified=false 或 parse_state<>'DONE' 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, metadata_synced, parse_state, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_mode, snapshot_verified, snapshot_size,
                    source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state,
                    indexed_dataset_id, indexed_document_id, indexed_document_name,
                    indexed_source_uri, indexed_source_hash, indexed_source_revision,
                    indexed_revision, indexed_at
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'UPLOADED', true, 'DONE', 'doc-chk',
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'web', false, %s,
                    'https://example.com/guide.html', %s, 'guide.html', %s, %s,
                    %s, %s, 'INDEXED',
                    %s, 'doc-chk', 'guide.html',
                    'https://example.com/guide.html', %s, 'rev-1',
                    1, %s
                )
                """,
                (
                    a["store"], source_id, rev, inst, ds, f"op-chk-5-{uuid4().hex}",
                    a["store"], len(content), payload.source_hash, aid, ts_approved,
                    EFF_FROM, EFF_UNTIL, ds, payload.source_hash, NOW,
                ),
            )
        # parse_state='DISPATCHING' 但 parse_attempt=0 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, parse_state, parse_attempt, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'UPLOADED', 'DISPATCHING', 0, 'doc-chk',
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'LAGGING'
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-chk-6-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL),
            )
        # parse_attempt>=1 但尚未 UPLOADED 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, parse_state, parse_attempt, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'DISPATCHING', 'NOT_REQUESTED', 1, NULL,
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'LAGGING'
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-chk-7-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL),
            )
        # reconcile_version>=1 但尚未 UPLOADED 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, reconcile_version, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'DISPATCHING', 1, NULL,
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'LAGGING'
                )
                """,
                (a["store"], source_id, rev, inst, ds, f"op-chk-8-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL),
            )
        # index_state='INDEXED' 但 reconcile_version=0 被 CHECK 阻擋
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                    operation_key, upload_state, metadata_synced, parse_state, parse_attempt,
                    reconcile_version, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_mode, snapshot_verified, snapshot_size,
                    source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state,
                    indexed_dataset_id, indexed_document_id, indexed_document_name,
                    indexed_source_uri, indexed_source_hash, indexed_source_revision,
                    indexed_revision, indexed_at
                ) VALUES (
                    %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                    %s, 'UPLOADED', true, 'DONE', 1,
                    0, 'doc-chk',
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'local', true, %s,
                    'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'INDEXED',
                    %s, 'doc-chk', 'chk.txt',
                    'gs://travel-ci/chk.txt', %s, 'rev-1',
                    1, %s
                )
                """,
                (
                    a["store"], source_id, rev, inst, ds, f"op-chk-9-{uuid4().hex}",
                    a["store"], len(content), payload.source_hash, aid, ts_approved,
                    EFF_FROM, EFF_UNTIL, ds, payload.source_hash, NOW,
                ),
            )
        # 合法 INSERT 後，禁止 UPDATE ragflow_document_sync.base_url（trigger 阻擋 CheckViolation）
        admin.execute(
            """
            INSERT INTO ragflow_document_sync (
                tenant_id, source_id, revision, instance_id, dataset_id, base_url,
                operation_key, upload_state, ragflow_document_id,
                store_id, channel, service_id, language, purpose, source_context_purpose,
                visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                effective_from, effective_until, index_state
            ) VALUES (
                %s, %s, %s, %s, %s, 'http://ragflow.internal:9380',
                %s, 'DISPATCHING', NULL,
                %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                %s, %s, 'LAGGING'
            )
            """,
            (a["store"], source_id, rev, inst, ds, f"op-ok-immut-{uuid4().hex}", a["store"], payload.source_hash, aid, ts_approved, EFF_FROM, EFF_UNTIL),
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                "UPDATE ragflow_document_sync SET base_url = %s WHERE tenant_id = %s AND source_id = %s AND revision = %s",
                ("https://replacement.invalid", a["store"], source_id, rev),
            )


def test_unknown_durability_second_connection_visibility_crash_recovery_and_strict_reconcile(
    stores, conn, app_database_url
):
    """PG16 雙連線驗證：POST 前 TX1 已提交可見、崩潰後重開先對帳且 POST 總數為 1、嚴格比對與身分複核。"""
    session, a, _, login = stores
    inst = f"inst-dur-{uuid4().hex[:8]}"
    ds = f"ds-dur-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    content = b"check-in starts at 15:00"
    payload = DocumentPayload(
        document_name="checkin.txt",
        source_uri="gs://travel-ci/dur/checkin.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        source_id, rev = _seed_source(ctx, a, purpose="guest_terms", channel="LINE", service_id="room-deluxe")
        aid, ts_approved = _seed_sync_approval(
            ctx,
            a,
            source_id=source_id,
            revision=rev,
            instance_id=inst,
            dataset_id=ds,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            payload=payload,
        )

    expected_op_key = ragflow_sync.build_sync_operation_key(
        tenant_id=a["store"],
        source_id=source_id,
        revision=rev,
        instance_id=inst,
        dataset_id=ds,
    )
    remote_name = ragflow_sync.build_remote_document_name(payload.document_name, expected_op_key)
    remote_doc_id = f"doc-dur-{uuid4().hex[:8]}"
    post_count = 0

    with repo_db.connect(app_database_url) as conn2:
        observer = StoreSession(conn2, organization_id=session.org, actor_id=session.actor)
        obs_scope = observer.switch(a["store"])

        class _SecondConnCheckingTransport:
            def send(self, request: SyncHttpRequest) -> SyncHttpResponse:
                nonlocal post_count
                assert request.method == "POST" and "/documents" in request.url
                post_count += 1
                assert conn.info.transaction_status == TransactionStatus.IDLE
                assert request.headers.get("X-Idempotency-Key") == expected_op_key
                assert remote_name.encode("utf-8") in (request.body or b"")
                # 由第二條獨立 PG 連線確認 TX1 意圖已提交且可見
                with observer.command(obs_scope) as obs_ctx:
                    visible = obs_ctx.conn.execute(
                        """
                        SELECT operation_key, upload_state, ragflow_document_id, index_state
                        FROM ragflow_document_sync
                        WHERE tenant_id = %s AND source_id = %s AND revision = %s
                        """,
                        (a["store"], source_id, rev),
                    ).fetchone()
                    assert visible == (expected_op_key, "DISPATCHING", None, "LAGGING")
                # 模擬遠端收件後本地拋錯
                raise RuntimeError("simulated crash after remote accept")

        with pytest.raises(RuntimeError, match="simulated crash after remote accept"):
            ragflow_sync.sync_source_document(
                session,
                scope_a,
                source_id=source_id,
                revision=rev,
                instance_id=inst,
                dataset_id=ds,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=payload,
                approval_id=aid,
                approved_at=ts_approved,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=RagflowIngestionConnector(
                    _boundary(a["store"], inst, ds, cred),
                    transport=_SecondConnCheckingTransport(),
                ),
            )

        # 崩潰回滾後第二連線仍可見 DISPATCHING 與 operation_key
        with observer.command(obs_scope) as obs_ctx:
            persisted = obs_ctx.conn.execute(
                """
                SELECT operation_key, upload_state, ragflow_document_id, index_state
                FROM ragflow_document_sync
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (a["store"], source_id, rev),
            ).fetchone()
            assert persisted == (expected_op_key, "DISPATCHING", None, "LAGGING")

    # 1. 重開 command，延遲可見 docs=[] → 保持 UNKNOWN，POST 總數仍為 1
    scope_retry = session.switch(a["store"])
    empty_tr = _FakeSyncTransport([_sync_ok({"docs": []})])
    delayed = ragflow_sync.sync_source_document(
        session,
        scope_retry,
        source_id=source_id,
        revision=rev,
        instance_id=inst,
        dataset_id=ds,
        channel="LINE",
        service_id="room-deluxe",
        language="zh-TW",
        purpose="POLICY",
        source_context_purpose="guest_terms",
        visibility="traveler_visible",
        document_payload=payload,
        approval_id=aid,
        approved_at=ts_approved,
        effective_from=EFF_FROM,
        effective_until=EFF_UNTIL,
        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=empty_tr),
    )
    assert delayed["status"] == "UNKNOWN"
    assert delayed["reason"] == "REMOTE_DOCUMENT_NOT_CONFIRMED"
    assert [r.method for r in empty_tr.requests] == ["GET"]
    assert post_count == 1

    # 2. 同名異件無 metadata → 保持 UNKNOWN，零 PATCH，POST 總數仍為 1
    unrelated_tr = _FakeSyncTransport([
        _sync_ok({"docs": [{"id": "unrelated", "name": "checkin.txt", "size": len(content)}]})
    ])
    unrelated = ragflow_sync.sync_source_document(
        session,
        scope_retry,
        source_id=source_id,
        revision=rev,
        instance_id=inst,
        dataset_id=ds,
        channel="LINE",
        service_id="room-deluxe",
        language="zh-TW",
        purpose="POLICY",
        source_context_purpose="guest_terms",
        visibility="traveler_visible",
        document_payload=payload,
        approval_id=aid,
        approved_at=ts_approved,
        effective_from=EFF_FROM,
        effective_until=EFF_UNTIL,
        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=unrelated_tr),
    )
    assert unrelated["status"] == "UNKNOWN"
    assert unrelated["reason"] == "REMOTE_DOCUMENT_NOT_CONFIRMED"
    assert [r.method for r in unrelated_tr.requests] == ["GET"]
    assert post_count == 1

    # 3. 撤回 UNKNOWN 時遇同名 size=999999 無 metadata → 禁止刪除 unrelated，維持 WITHDRAW_PENDING
    wd_unrelated_tr = _FakeSyncTransport([
        _sync_ok({"docs": [{"id": "unrelated", "name": "checkin.txt", "size": 999999}]})
    ])
    wd_unknown = ragflow_sync.withdraw_source_document(
        session,
        scope_retry,
        source_id=source_id,
        require_index_change=False,
        revision=rev,
        purpose="guest_terms",
        reason="撤回未確認上傳",
        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=wd_unrelated_tr),
        withdraw_governance=False,
    )
    assert wd_unknown["index_state"] == "WITHDRAW_PENDING"
    assert wd_unknown["deleted"] is False
    assert wd_unknown["receipt"] is None
    assert [r.method for r in wd_unrelated_tr.requests] == ["GET"]

    # 4. 遠端出現確證綁定檔名後 retry_pending_delete 僅刪除該文件，POST 總數仍為 1
    wd_confirm_tr = _FakeSyncTransport([
        _sync_ok({"docs": [{"id": remote_doc_id, "name": remote_name, "size": len(content)}]}),
        _sync_ok({"id": remote_doc_id}),
        _sync_ok({}),
        _sync_absent(remote_doc_id),
    ])
    wd_done = ragflow_sync.retry_pending_delete(
        session,
        scope_retry,
        source_id=source_id,
        revision=rev,
        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=wd_confirm_tr),
    )
    assert wd_done["index_state"] == "DELETED"
    assert wd_done["deleted"] is True
    assert wd_done["ragflow_document_id"] == remote_doc_id
    assert wd_done["receipt"].document_ids == (remote_doc_id,)
    assert [r.method for r in wd_confirm_tr.requests] == ["GET", "PATCH", "DELETE", "GET"]
    assert post_count == 1

    # 5. 跨階段身分複核：第二位 MANAGER 完成 TX1 後被降權為 VIEWER，TX2 必須拒絕
    with session.command(scope_retry) as ctx:
        mgr2 = StoreSession(conn, organization_id=session.org, actor_id=uuid4())
        change_member(ctx, mgr2.actor, login=login, role="MANAGER")
        src2, rev2 = _seed_source(ctx, a, purpose="guest_terms", channel="LINE", service_id="room-deluxe")
        aid2, ts2 = _seed_sync_approval(
            ctx,
            a,
            source_id=src2,
            revision=rev2,
            instance_id=inst,
            dataset_id=ds,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            payload=payload,
        )
    mgr2_scope = mgr2.switch(a["store"])
    with mgr2.command(mgr2_scope) as ctx2:
        plan2 = ragflow_sync.prepare_source_document_sync(
            ctx2,
            source_id=src2,
            revision=rev2,
            instance_id=inst,
            dataset_id=ds,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=payload,
            approval_id=aid2,
            approved_at=ts2,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred),
                transport=_FakeSyncTransport([]),
            ),
        )
    outcome2 = ragflow_sync.execute_source_document_sync_io(
        plan2,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([
                _sync_ok([{"id": f"doc-mgr2-{uuid4().hex[:8]}"}]),
                _sync_ok({}),
                _sync_ok({}),
            ]),
        ),
    )
    with session.command(scope_retry) as ctx:
        change_member(ctx, mgr2.actor, login=login, role="VIEWER")
    with pytest.raises(PermissionError):
        with mgr2.command(mgr2_scope) as ctx2:
            ragflow_sync.commit_source_document_sync_result(ctx2, plan=plan2, outcome=outcome2)

    # 6. 正向對帳收斂：主主管對帳確證遠端文件成功收斂至 PENDING（POST 總數仍為 1）
    rec2_tr = _FakeSyncTransport([
        _sync_ok({"docs": [{"id": outcome2.ragflow_document_id, "name": plan2.remote_document_name, "size": len(content)}]}),
        _sync_ok({"id": outcome2.ragflow_document_id}),
        _sync_ok({}),
    ])
    rec2 = ragflow_sync.sync_source_document(
        session,
        scope_retry,
        source_id=src2,
        revision=rev2,
        instance_id=inst,
        dataset_id=ds,
        channel="LINE",
        service_id="room-deluxe",
        language="zh-TW",
        purpose="POLICY",
        source_context_purpose="guest_terms",
        visibility="traveler_visible",
        document_payload=payload,
        approval_id=aid2,
        approved_at=ts2,
        effective_from=EFF_FROM,
        effective_until=EFF_UNTIL,
        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=rec2_tr),
    )
    assert rec2["status"] == "SUCCEEDED"
    assert rec2["ragflow_document_id"] == outcome2.ragflow_document_id
    assert rec2["index_state"] == "PENDING"
    assert [r.method for r in rec2_tr.requests] == ["GET", "PATCH", "POST"]
    assert post_count == 1


def test_missing_code_unknown_and_dual_connection_reconcile_interleaving(
    stores, conn, app_database_url
):
    """PG16 雙連線驗證：HTTP 200 缺 code 維持 UNKNOWN、交錯對帳忽略過時結果並保留 ID 與 INDEXED 狀態。"""
    session, a, _, _ = stores
    inst = f"inst-ilv-{uuid4().hex[:8]}"
    ds = f"ds-ilv-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    content = b"interleaved reconcile policy"
    payload = DocumentPayload(
        document_name="interleave.txt",
        source_uri="gs://travel-ci/ilv/interleave.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        src1, rev1 = _seed_source(ctx, a, purpose="guest_terms", channel="LINE", service_id="room-deluxe")
        aid1, ts1 = _seed_sync_approval(
            ctx,
            a,
            source_id=src1,
            revision=rev1,
            instance_id=inst,
            dataset_id=ds,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            payload=payload,
        )
        src_rej, rev_rej = _seed_source(ctx, a, purpose="guest_terms", channel="LINE", service_id="room-deluxe")
        aid_rej, ts_rej = _seed_sync_approval(
            ctx,
            a,
            source_id=src_rej,
            revision=rev_rej,
            instance_id=inst,
            dataset_id=ds,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            payload=payload,
        )

    post_count = 0
    kw1 = dict(
        source_id=src1,
        revision=rev1,
        instance_id=inst,
        dataset_id=ds,
        channel="LINE",
        service_id="room-deluxe",
        language="zh-TW",
        purpose="POLICY",
        source_context_purpose="guest_terms",
        visibility="traveler_visible",
        document_payload=payload,
        approval_id=aid1,
        approved_at=ts1,
        effective_from=EFF_FROM,
        effective_until=EFF_UNTIL,
    )
    op1 = ragflow_sync.build_sync_operation_key(
        tenant_id=a["store"], source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds
    )
    remote_name_1 = ragflow_sync.build_remote_document_name(payload.document_name, op1)
    doc_id_1 = f"doc-ilv-{uuid4().hex[:8]}"

    class _CountingMissingCodeTransport:
        def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
            nonlocal post_count
            if req.method == "POST" and req.url.split("?")[0].endswith("/documents"):
                post_count += 1
            return SyncHttpResponse(200, b"{}")

    # Step A：HTTP 200 缺 code 必須維持 UNKNOWN（不得允許盲目重送）
    first = ragflow_sync.sync_source_document(
        session,
        scope_a,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_CountingMissingCodeTransport(),
        ),
        **kw1,
    )
    assert first["status"] == "UNKNOWN"
    assert first["reason"] == "MISSING_CODE"
    assert post_count == 1

    with repo_db.connect(app_database_url) as conn2:
        session2 = StoreSession(conn2, organization_id=session.org, actor_id=session.actor)
        scope2 = session2.switch(a["store"])
        with session2.command(scope2) as ctx2:
            persisted = ctx2.conn.execute(
                """
                SELECT upload_state, ragflow_document_id, index_state
                FROM ragflow_document_sync
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (a["store"], src1, rev1),
            ).fetchone()
            assert persisted == ("UNKNOWN", None, "LAGGING")

        # 明確拒絕對照（code=102）-> FAILED 並允許重試 POST
        rej_tr = _FakeSyncTransport([
            SyncHttpResponse(200, json.dumps({"code": 102, "message": "bad"}).encode("utf-8")),
            _sync_ok([{"id": f"doc-rej-{uuid4().hex[:8]}"}]),
            _sync_ok({}),
            _sync_ok({}),
        ])
        rej_ing = RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=rej_tr)
        kw_rej = dict(kw1, source_id=src_rej, revision=rev_rej, approval_id=aid_rej, approved_at=ts_rej)
        rej1 = ragflow_sync.sync_source_document(session2, scope2, ingestion_connector=rej_ing, **kw_rej)
        assert rej1["status"] == "FAILED"
        rej2 = ragflow_sync.sync_source_document(session2, scope2, ingestion_connector=rej_ing, **kw_rej)
        assert rej2["status"] == "SUCCEEDED"
        assert [r.method for r in rej_tr.requests] == ["POST", "POST", "PATCH", "POST"]

        # Step B：PG 雙連線交錯對帳（慢 A GET 內先執行 conn2 上的 B 收斂為 UPLOADED/PENDING/doc_id_1）
        b_holder: dict[str, dict] = {}

        class _DualConnInterleaveTransport:
            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                assert req.method == "GET"
                assert conn.info.transaction_status == TransactionStatus.IDLE
                b_tr = _FakeSyncTransport([
                    _sync_ok({"docs": [{"id": doc_id_1, "name": remote_name_1, "size": len(content)}]}),
                    _sync_ok({"id": doc_id_1}),
                    _sync_ok({}),
                ])
                b_holder["res"] = ragflow_sync.sync_source_document(
                    session2,
                    scope2,
                    ingestion_connector=RagflowIngestionConnector(
                        _boundary(a["store"], inst, ds, cred), transport=b_tr
                    ),
                    **kw1,
                )
                return _sync_ok({"docs": []})

        a_res = ragflow_sync.sync_source_document(
            session,
            scope_a,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred),
                transport=_DualConnInterleaveTransport(),
            ),
            **kw1,
        )
        assert b_holder["res"]["upload_state"] == "UPLOADED"
        assert b_holder["res"]["index_state"] == "PENDING"
        assert b_holder["res"]["ragflow_document_id"] == doc_id_1
        assert a_res["status"] == "SUCCEEDED"
        assert a_res["reason"] == "STALE_RESULT_IGNORED"
        assert a_res["upload_state"] == "UPLOADED"
        assert a_res["index_state"] == "PENDING"
        assert a_res["ragflow_document_id"] == doc_id_1
        assert post_count == 1

        with session2.command(scope2) as ctx2:
            after_interleave = ctx2.conn.execute(
                """
                SELECT upload_state, ragflow_document_id, index_state
                FROM ragflow_document_sync
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (a["store"], src1, rev1),
            ).fetchone()
            assert after_interleave == ("UPLOADED", doc_id_1, "PENDING")

        # 第三次同步不拋 RuntimeError，回 ALREADY_SYNCED 且零請求
        third_tr = _FakeSyncTransport([])
        third = ragflow_sync.sync_source_document(
            session,
            scope_a,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred), transport=third_tr
            ),
            **kw1,
        )
        assert third["status"] == "SUCCEEDED"
        assert third["reason"] == "ALREADY_SYNCED"
        assert third["ragflow_document_id"] == doc_id_1
        assert third["index_state"] == "PENDING"
        assert third_tr.requests == []
        assert post_count == 1

        # Step C：推進至 INDEXED 後，過時 TX2（UPLOADED/PENDING）不得降級並須保留 8 欄 provenance
        ok_doc = _remote_doc(a["store"], doc_id_1, ds, src1, rev1, payload, instance_id=inst, status="1")
        indexed_res = ragflow_sync.reconcile_document_index(
            session2,
            scope2,
            source_id=src1,
            require_index_change=False,
            revision=rev1,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred),
                transport=_FakeSyncTransport([_sync_ok({"docs": [ok_doc]})]),
            ),
        )
        assert indexed_res["index_state"] == "INDEXED"

        stale_plan = ragflow_sync.SyncDispatchPlan(
            action="RECONCILE_UPLOAD",
            tenant_id=a["store"],
            store_id=a["store"],
            source_id=src1,
            revision=rev1,
            source_revision="rev-1",
            instance_id=inst,
            dataset_id=ds,
            operation_key=op1,
            document_name=payload.document_name,
            remote_document_name=remote_name_1,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            source_uri=payload.source_uri,
            source_hash=payload.source_hash,
            trigger_parse=True,
            document_payload=payload,
            ragflow_document_id=None,
            index_state="LAGGING",
            bound_doc_ids=frozenset(),
            registered_boundary=ragflow_sync.RegisteredDatasetBoundary(
                tenant_id=a["store"],
                instance_id=inst,
                dataset_id=ds,
                isolation_mode="DEDICATED_DATASET",
                credential_ref=cred,
                base_url="http://ragflow.internal:9380",
            ),
            expected_upload_state="UNKNOWN",
        )
        with session.command(scope_a) as ctx:
            stale_commit = ragflow_sync.commit_source_document_sync_result(
                ctx,
                plan=stale_plan,
                outcome=ragflow_sync.SyncIoOutcome(
                    status="SUCCEEDED",
                    reason="OK",
                    retryable=False,
                    upload_state="UPLOADED",
                    index_state="PENDING",
                    ragflow_document_id=doc_id_1,
                ),
            )
        assert stale_commit["reason"] == "STALE_RESULT_IGNORED"
        assert stale_commit["index_state"] == "INDEXED"

        with session2.command(scope2) as ctx2:
            final_row = ctx2.conn.execute(
                """
                SELECT upload_state, ragflow_document_id, index_state,
                       indexed_dataset_id, indexed_document_id, indexed_document_name,
                       indexed_source_uri, indexed_source_hash, indexed_source_revision,
                       indexed_revision, indexed_at
                FROM ragflow_document_sync
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (a["store"], src1, rev1),
            ).fetchone()
            assert final_row is not None
            assert final_row[:3] == ("UPLOADED", doc_id_1, "INDEXED")
            assert all(val is not None for val in final_row[3:])


def test_parse_unknown_reconcile_deferred_parse_and_web_snapshot_isolation(
    stores, conn, app_database_url
):
    """PG16 雙連線驗證 da8240f 三項退修：解析 UNKNOWN 先對帳、延後解析一次、核准網頁快照正反例。"""
    session, a, _, _ = stores
    inst = f"inst-da8-{uuid4().hex[:8]}"
    ds = f"ds-da8-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    local_bytes = b"parse dispatch durability policy"
    local_payload = DocumentPayload(
        document_name="parse.txt",
        source_uri="gs://travel-ci/da8/parse.txt",
        source_hash=sha256(local_bytes).hexdigest(),
        mode="local",
        content_bytes=local_bytes,
    )
    web_bytes = b"<html><body>Hotel check-in 15:00</body></html>"
    web_url = "https://example.com/guide.html"
    web_payload = DocumentPayload(
        document_name="guide.html",
        source_uri=web_url,
        source_hash=sha256(web_bytes).hexdigest(),
        mode="web",
        content_bytes=web_bytes,
        content_type="text/html",
        web_url=web_url,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        src1, rev1 = _seed_source(ctx, a, purpose="guest_terms")
        aid1, ts1 = _seed_sync_approval(
            ctx, a, source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=local_payload,
        )
        src2, rev2 = _seed_source(ctx, a, purpose="guest_terms")
        aid2, ts2 = _seed_sync_approval(
            ctx, a, source_id=src2, revision=rev2, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=local_payload,
        )
        src3, rev3 = _seed_source(ctx, a, purpose="guest_terms")
        aid3, ts3 = _seed_sync_approval(
            ctx, a, source_id=src3, revision=rev3, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=web_payload,
        )

    # 1. 雙連線見證 POST /chunks 前 parse_state='DISPATCHING' 已提交，504 後轉 UNKNOWN 並先 GET 對帳
    doc1 = f"doc-p1-{uuid4().hex[:8]}"
    seen_before_chunks: list[tuple] = []

    class _ObserveParseDispatchTransport:
        def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
            path = req.url.split("?")[0]
            if req.method == "POST" and path.endswith("/documents"):
                return _sync_ok([{"id": doc1}])
            if req.method == "PATCH":
                return _sync_ok({"id": doc1})
            if req.method == "POST" and path.endswith("/chunks"):
                assert conn.info.transaction_status == TransactionStatus.IDLE
                with repo_db.connect(app_database_url) as conn2:
                    s2 = StoreSession(conn2, organization_id=session.org, actor_id=session.actor)
                    with s2.command(s2.switch(a["store"])) as ctx2:
                        seen_before_chunks.append(
                            ctx2.conn.execute(
                                """
                                SELECT upload_state, metadata_synced, parse_state, index_state
                                FROM ragflow_document_sync
                                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                                """,
                                (a["store"], src1, rev1),
                            ).fetchone()
                        )
                return SyncHttpResponse(504, b"")
            raise AssertionError(f"unexpected {req.method} {req.url}")

    kw1 = dict(
        source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds,
        channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
        source_context_purpose="guest_terms", visibility="traveler_visible",
        document_payload=local_payload, approval_id=aid1, approved_at=ts1,
        effective_from=EFF_FROM, effective_until=EFF_UNTIL,
    )
    r1 = ragflow_sync.sync_source_document(
        session, scope_a,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred), transport=_ObserveParseDispatchTransport()
        ),
        **kw1,
    )
    assert seen_before_chunks == [("UPLOADED", True, "DISPATCHING", "LAGGING")]
    assert (r1["status"], r1["parse_state"], r1["index_state"]) == ("UNKNOWN", "UNKNOWN", "LAGGING")

    rec1_tr = _FakeSyncTransport([
        _sync_ok({"docs": [_remote_doc(a["store"], doc1, ds, src1, rev1, local_payload, instance_id=inst, run="RUNNING")]})
    ])
    r1_rec = ragflow_sync.sync_source_document(
        session, scope_a,
        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=rec1_tr),
        **kw1,
    )
    assert (r1_rec["status"], r1_rec["reason"], r1_rec["parse_state"], r1_rec["index_state"]) == (
        "SUCCEEDED", "PARSE_ALREADY_RUNNING", "SCHEDULED", "PENDING"
    )
    assert [req.method for req in rec1_tr.requests] == ["GET"]

    # 2. 延後解析：trigger_parse=False -> NOT_REQUESTED / LAGGING，再 True 僅送一次 POST /chunks
    doc2 = f"doc-p2-{uuid4().hex[:8]}"
    defer_tr = _FakeSyncTransport([_sync_ok([{"id": doc2}]), _sync_ok({}), _sync_ok({})])
    defer_ing = RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=defer_tr)
    kw2 = dict(kw1, source_id=src2, revision=rev2, approval_id=aid2, approved_at=ts2)
    d1 = ragflow_sync.sync_source_document(session, scope_a, trigger_parse=False, ingestion_connector=defer_ing, **kw2)
    assert (d1["parse_state"], d1["index_state"]) == ("NOT_REQUESTED", "LAGGING")
    d2 = ragflow_sync.sync_source_document(session, scope_a, trigger_parse=True, ingestion_connector=defer_ing, **kw2)
    assert (d2["parse_state"], d2["index_state"]) == ("SCHEDULED", "PENDING")
    d3 = ragflow_sync.sync_source_document(session, scope_a, trigger_parse=True, ingestion_connector=defer_ing, **kw2)
    assert d3["reason"] == "ALREADY_SYNCED"
    assert [req.method for req in defer_tr.requests] == ["POST", "PATCH", "POST"]

    # 3. 核准網頁快照正例：multipart 快照上傳 → 遠端 size 驗證通過 INDEXED → 遠端 size 竄改阻擋
    doc3 = f"doc-web-{uuid4().hex[:8]}"
    web_tr = _FakeSyncTransport([_sync_ok([{"id": doc3}]), _sync_ok({}), _sync_ok({})])
    kw3 = dict(kw1, source_id=src3, revision=rev3, document_payload=web_payload, approval_id=aid3, approved_at=ts3)
    w_sync = ragflow_sync.sync_source_document(
        session, scope_a,
        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=web_tr),
        **kw3,
    )
    assert w_sync["status"] == "SUCCEEDED"
    assert "type=web" not in web_tr.requests[0].url
    assert web_bytes in (web_tr.requests[0].body or b"")

    bad_web_doc = _remote_doc(a["store"], doc3, ds, src3, rev3, web_payload, instance_id=inst)
    bad_web_doc["size"] = len(web_bytes) + 5
    w_bad = ragflow_sync.reconcile_document_index(
        session, scope_a, require_index_change=False, source_id=src3, revision=rev3,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([_sync_ok({"docs": [bad_web_doc]})]),
        ),
    )
    assert (w_bad["status"], w_bad["reason"], w_bad["index_state"]) == (
        "FAILED", "REMOTE_SNAPSHOT_SIZE_MISMATCH", "LAGGING"
    )

    ok_web_doc = _remote_doc(a["store"], doc3, ds, src3, rev3, web_payload, instance_id=inst)
    w_ok = ragflow_sync.reconcile_document_index(
        session, scope_a, require_index_change=False, source_id=src3, revision=rev3,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([_sync_ok({"docs": [ok_web_doc]})]),
        ),
    )
    assert w_ok["index_state"] == "INDEXED"


def test_parse_attempt_version_guards_interleaved_sync_and_index_reconcile(
    stores, conn, app_database_url
):
    """PG16 雙連線驗證 4545f3a 退修：parse_attempt 版本阻擋跨次並行對帳舊 FAIL 覆寫新 UNKNOWN。"""
    session, a, _, _ = stores
    inst = f"inst-pa-{uuid4().hex[:8]}"
    ds = f"ds-pa-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    content = b"parse attempt version guard policy"
    payload = DocumentPayload(
        document_name="parse_attempt.txt",
        source_uri="gs://travel-ci/pa/parse_attempt.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        src1, rev1 = _seed_source(ctx, a, purpose="guest_terms")
        aid1, ts1 = _seed_sync_approval(
            ctx, a, source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        src2, rev2 = _seed_source(ctx, a, purpose="guest_terms")
        aid2, ts2 = _seed_sync_approval(
            ctx, a, source_id=src2, revision=rev2, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        src3, rev3 = _seed_source(ctx, a, purpose="guest_terms")
        aid3, ts3 = _seed_sync_approval(
            ctx, a, source_id=src3, revision=rev3, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )

    def _kw(src: str, rev: int, aid: str, ts) -> dict:
        return dict(
            source_id=src, revision=rev, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible",
            document_payload=payload, approval_id=aid, approved_at=ts,
            effective_from=EFF_FROM, effective_until=EFF_UNTIL,
        )

    with repo_db.connect(app_database_url) as conn2:
        session2 = StoreSession(conn2, organization_id=session.org, actor_id=session.actor)
        scope2 = session2.switch(a["store"])

        # 1. Codex 最小重現（雙 PG 連線）：A 暫緩 GET FAIL，B 得 FAILED(1)，C 送 chunks 504 得 UNKNOWN(2)，放行 A 丟棄，D 必先 GET
        doc1 = f"doc-pa1-{uuid4().hex[:8]}"
        kw1 = _kw(src1, rev1, aid1, ts1)
        op1 = ragflow_sync.build_sync_operation_key(
            tenant_id=a["store"], source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds
        )
        init1_tr = _FakeSyncTransport([_sync_ok([{"id": doc1}]), _sync_ok({}), SyncHttpResponse(504, b"")])
        r0 = ragflow_sync.sync_source_document(
            session, scope_a,
            ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=init1_tr),
            **kw1,
        )
        assert (r0["status"], r0["parse_state"], r0["parse_attempt"], r0["operation_key"]) == ("UNKNOWN", "UNKNOWN", 1, op1)

        seen_c_dispatch: list[tuple] = []
        bc_holder: dict[str, dict] = {}

        class _InterleaveSyncTransport:
            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                assert req.method == "GET"
                assert conn.info.transaction_status == TransactionStatus.IDLE
                b_tr = _FakeSyncTransport([
                    _sync_ok({"docs": [_remote_doc(a["store"], doc1, ds, src1, rev1, payload, instance_id=inst, run="FAIL")]})
                ])
                bc_holder["B"] = ragflow_sync.sync_source_document(
                    session2, scope2,
                    ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=b_tr),
                    **kw1,
                )

                class _ObserveCTransport:
                    def send(self, creq: SyncHttpRequest) -> SyncHttpResponse:
                        assert creq.method == "POST" and creq.url.split("?")[0].endswith("/chunks")
                        with repo_db.connect(app_database_url) as conn3:
                            s3 = StoreSession(conn3, organization_id=session.org, actor_id=session.actor)
                            with s3.command(s3.switch(a["store"])) as ctx3:
                                seen_c_dispatch.append(
                                    ctx3.conn.execute(
                                        """
                                        SELECT operation_key, parse_state, parse_attempt, index_state
                                        FROM ragflow_document_sync
                                        WHERE tenant_id = %s AND source_id = %s AND revision = %s
                                        """,
                                        (a["store"], src1, rev1),
                                    ).fetchone()
                                )
                        return SyncHttpResponse(504, b"")

                bc_holder["C"] = ragflow_sync.sync_source_document(
                    session2, scope2,
                    ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=_ObserveCTransport()),
                    **kw1,
                )
                return _sync_ok({"docs": [_remote_doc(a["store"], doc1, ds, src1, rev1, payload, instance_id=inst, run="FAIL")]})

        a_res = ragflow_sync.sync_source_document(
            session, scope_a,
            ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=_InterleaveSyncTransport()),
            **kw1,
        )
        assert (bc_holder["B"]["status"], bc_holder["B"]["parse_state"], bc_holder["B"]["parse_attempt"]) == ("FAILED", "FAILED", 1)
        assert seen_c_dispatch == [(op1, "DISPATCHING", 2, "LAGGING")]
        assert (bc_holder["C"]["status"], bc_holder["C"]["parse_state"], bc_holder["C"]["parse_attempt"]) == ("UNKNOWN", "UNKNOWN", 2)
        assert (a_res["status"], a_res["reason"], a_res["parse_state"], a_res["parse_attempt"]) == ("UNKNOWN", "STALE_RESULT_IGNORED", "UNKNOWN", 2)

        with session2.command(scope2) as ctx2:
            persisted1 = ctx2.conn.execute(
                """
                SELECT operation_key, parse_state, parse_attempt, index_state
                FROM ragflow_document_sync
                WHERE tenant_id = %s AND source_id = %s AND revision = %s
                """,
                (a["store"], src1, rev1),
            ).fetchone()
            assert persisted1 == (op1, "UNKNOWN", 2, "LAGGING")

        d_tr = _FakeSyncTransport([
            _sync_ok({"docs": [_remote_doc(a["store"], doc1, ds, src1, rev1, payload, instance_id=inst, run="FAIL")]}),
            _sync_ok({}),
        ])
        d_ing = RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=d_tr)
        d_res = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=d_ing, **kw1)
        assert (d_res["status"], d_res["reason"], d_res["parse_state"], d_res["parse_attempt"]) == ("FAILED", "REMOTE_PARSE_FAILED", "FAILED", 2)
        e_res = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=d_ing, **kw1)
        assert (e_res["status"], e_res["parse_state"], e_res["parse_attempt"], e_res["index_state"], e_res["operation_key"]) == ("SUCCEEDED", "SCHEDULED", 3, "PENDING", op1)
        assert [req.method for req in d_tr.requests] == ["GET", "POST"]

        # 2. 雙 PG 連線：延遲的舊 reconcile_document_index FAIL 不得覆寫 C 的 UNKNOWN(2)
        doc2 = f"doc-pa2-{uuid4().hex[:8]}"
        kw2 = _kw(src2, rev2, aid2, ts2)
        init2_tr = _FakeSyncTransport([_sync_ok([{"id": doc2}]), _sync_ok({}), SyncHttpResponse(504, b"")])
        ragflow_sync.sync_source_document(
            session, scope_a,
            ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=init2_tr),
            **kw2,
        )
        bc2_holder: dict[str, dict] = {}

        class _InterleaveReconcileTransport:
            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                assert req.method == "GET"
                assert conn.info.transaction_status == TransactionStatus.IDLE
                b_tr = _FakeSyncTransport([
                    _sync_ok({"docs": [_remote_doc(a["store"], doc2, ds, src2, rev2, payload, instance_id=inst, run="FAIL")]})
                ])
                bc2_holder["B"] = ragflow_sync.sync_source_document(
                    session2, scope2,
                    ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=b_tr),
                    **kw2,
                )
                c_tr = _FakeSyncTransport([SyncHttpResponse(504, b"")])
                bc2_holder["C"] = ragflow_sync.sync_source_document(
                    session2, scope2,
                    ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=c_tr),
                    **kw2,
                )
                return _sync_ok({"docs": [_remote_doc(a["store"], doc2, ds, src2, rev2, payload, instance_id=inst, run="FAIL")]})

        r_res = ragflow_sync.reconcile_document_index(
            session, scope_a, require_index_change=False, source_id=src2, revision=rev2,
            ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=_InterleaveReconcileTransport()),
        )
        assert (bc2_holder["B"]["parse_state"], bc2_holder["B"]["parse_attempt"]) == ("FAILED", 1)
        assert (bc2_holder["C"]["parse_state"], bc2_holder["C"]["parse_attempt"]) == ("UNKNOWN", 2)
        assert (r_res["status"], r_res["reason"], r_res["parse_state"], r_res["parse_attempt"], r_res["index_state"]) == ("UNKNOWN", "STALE_RESULT_IGNORED", "UNKNOWN", 2, "LAGGING")
        d2_tr = _FakeSyncTransport([
            _sync_ok({"docs": [_remote_doc(a["store"], doc2, ds, src2, rev2, payload, instance_id=inst, run="RUNNING")]})
        ])
        d2_res = ragflow_sync.sync_source_document(
            session, scope_a,
            ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=d2_tr),
            **kw2,
        )
        assert (d2_res["status"], d2_res["parse_state"], d2_res["parse_attempt"], d2_res["index_state"]) == ("SUCCEEDED", "SCHEDULED", 2, "PENDING")
        assert [req.method for req in d2_tr.requests] == ["GET"]

        # 3. 同次明確失敗（reconcile_document_index 得 FAIL）允許重試並遞增 parse_attempt=2
        doc3 = f"doc-pa3-{uuid4().hex[:8]}"
        kw3 = _kw(src3, rev3, aid3, ts3)
        op3 = ragflow_sync.build_sync_operation_key(
            tenant_id=a["store"], source_id=src3, revision=rev3, instance_id=inst, dataset_id=ds
        )
        t3_tr = _FakeSyncTransport([
            _sync_ok([{"id": doc3}]),
            _sync_ok({}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [_remote_doc(a["store"], doc3, ds, src3, rev3, payload, instance_id=inst, run="FAIL")]}),
            _sync_ok({}),
        ])
        t3_ing = RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=t3_tr)
        u3 = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=t3_ing, **kw3)
        assert (u3["status"], u3["parse_state"], u3["parse_attempt"]) == ("UNKNOWN", "UNKNOWN", 1)
        f3 = ragflow_sync.reconcile_document_index(session2, scope2, require_index_change=False, source_id=src3, revision=rev3, ingestion_connector=t3_ing)
        assert (f3["status"], f3["parse_state"], f3["parse_attempt"], f3["index_state"]) == ("SUCCEEDED", "FAILED", 1, "FAILED")
        ok3 = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=t3_ing, **kw3)
        assert (ok3["status"], ok3["parse_state"], ok3["parse_attempt"], ok3["index_state"], ok3["operation_key"]) == ("SUCCEEDED", "SCHEDULED", 2, "PENDING", op3)
        assert [req.method for req in t3_tr.requests] == ["POST", "PATCH", "POST", "GET", "POST"]


def test_reconcile_version_guards_same_attempt_interleaved_reconcile_and_recovers(
    stores, conn, app_database_url
):
    """PG16 雙連線驗證 d1976db P1：reconcile_version 阻擋同 parse_attempt 舊 DONE 覆蓋停用並允許復原。"""
    session, a, _, _ = stores
    inst = f"inst-rv-{uuid4().hex[:8]}"
    ds = f"ds-rv-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    content = b"reconcile version guard check-in policy"
    payload = DocumentPayload(
        document_name="reconcile_version.txt",
        source_uri="gs://travel-ci/rv/reconcile_version.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )
    cfg = _bound_cfg(inst, cred, base_url="http://ragflow.internal:9380")

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        src1, rev1 = _seed_source(ctx, a, purpose="guest_terms")
        aid1, ts1 = _seed_sync_approval(
            ctx, a, source_id=src1, revision=rev1,
            instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        src2, rev2 = _seed_source(ctx, a, purpose="guest_terms")
        aid2, ts2 = _seed_sync_approval(
            ctx, a, source_id=src2, revision=rev2,
            instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )

    def _kw(src: str, rev: int, aid: str, ts) -> dict:
        return dict(
            source_id=src, revision=rev, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible",
            document_payload=payload, approval_id=aid, approved_at=ts,
            effective_from=EFF_FROM, effective_until=EFF_UNTIL,
        )

    with repo_db.connect(app_database_url) as conn2:
        session2 = StoreSession(conn2, organization_id=session.org, actor_id=session.actor)
        scope2 = session2.switch(a["store"])

        for label, src, rev, aid, ts, init_status, expected_init in (
            ("init-indexed", src1, rev1, aid1, ts1, "1", "INDEXED"),
            ("init-lagging", src2, rev2, aid2, ts2, "0", "LAGGING"),
        ):
            doc_id = f"doc-rv-{label}-{uuid4().hex[:8]}"
            op_key = ragflow_sync.build_sync_operation_key(
                tenant_id=a["store"], source_id=src, revision=rev, instance_id=inst, dataset_id=ds
            )
            remote_name = ragflow_sync.build_remote_document_name(payload.document_name, op_key)
            sync_tr = _FakeSyncTransport([_sync_ok([{"id": doc_id}]), _sync_ok({"id": doc_id}), _sync_ok({})])
            ragflow_sync.sync_source_document(
                session, scope_a,
                ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=sync_tr),
                **_kw(src, rev, aid, ts),
            )
            init_res = ragflow_sync.reconcile_document_index(
                session, scope_a, require_index_change=False, source_id=src, revision=rev,
                ingestion_connector=RagflowIngestionConnector(
                    _boundary(a["store"], inst, ds, cred),
                    transport=_FakeSyncTransport([
                        _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, src, rev, payload, instance_id=inst, status=init_status)]})
                    ]),
                ),
            )
            assert init_res["index_state"] == expected_init
            assert init_res["parse_attempt"] == 1

            b_holder: dict[str, dict] = {}

            class _InterleaveDisabledTransport:
                def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                    assert req.method == "GET"
                    assert conn.info.transaction_status == TransactionStatus.IDLE
                    b_tr = _FakeSyncTransport([
                        _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, src, rev, payload, instance_id=inst, status="0")]})
                    ])
                    b_holder["B"] = ragflow_sync.reconcile_document_index(
                        session2, scope2, require_index_change=False, source_id=src, revision=rev,
                        ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=b_tr),
                    )
                    return _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, src, rev, payload, instance_id=inst, status="1")]})

            res_a = ragflow_sync.reconcile_document_index(
                session, scope_a, require_index_change=False, source_id=src, revision=rev,
                ingestion_connector=RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred), transport=_InterleaveDisabledTransport()),
            )
            assert (b_holder["B"]["status"], b_holder["B"]["reason"], b_holder["B"]["index_state"], b_holder["B"]["parse_attempt"]) == ("FAILED", "REMOTE_DOCUMENT_DISABLED", "LAGGING", 1)
            assert (res_a["status"], res_a["reason"], res_a["index_state"], res_a["parse_attempt"]) == ("UNKNOWN", "STALE_RESULT_IGNORED", "LAGGING", 1)

            with session2.command(scope2) as ctx2:
                db_row = ctx2.conn.execute(
                    """
                    SELECT operation_key, index_state, parse_attempt, reconcile_version,
                           indexed_dataset_id, indexed_document_id, indexed_document_name,
                           indexed_source_uri, indexed_source_hash, indexed_source_revision,
                           indexed_revision, indexed_at
                    FROM ragflow_document_sync
                    WHERE tenant_id = %s AND source_id = %s AND revision = %s
                    """,
                    (a["store"], src, rev),
                ).fetchone()
                assert db_row[0] == op_key
                assert db_row[1] == "LAGGING"
                assert db_row[2] == 1
                assert db_row[3] > init_res["reconcile_version"]
                assert all(col is None for col in db_row[4:])

                blocked = ragflow_sync.knowledge_search(
                    ctx2,
                    channel="LINE",
                    purpose="POLICY",
                    visibility="traveler_visible",
                    query="幾點入住",
                    config=cfg,
                    transport=_FakeRetrievalTransport([]),
                )
                assert blocked.status == "UNKNOWN"
                assert blocked.reason_code == "INDEX_LAG"
                assert len(blocked.verified_citations) == 0

            # 後續新鮮合法對帳可復原至 INDEXED 並重新引用
            rec_c = ragflow_sync.reconcile_document_index(
                session, scope_a, require_index_change=False, source_id=src, revision=rev,
                ingestion_connector=RagflowIngestionConnector(
                    _boundary(a["store"], inst, ds, cred),
                    transport=_FakeSyncTransport([
                        _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, src, rev, payload, instance_id=inst, status="1")]})
                    ]),
                ),
            )
            assert (rec_c["status"], rec_c["reason"], rec_c["index_state"], rec_c["parse_attempt"]) == ("SUCCEEDED", "OK", "INDEXED", 1)
            chunk = {
                "id": f"chunk-{doc_id}",
                "content": "入住時間為 15:00。",
                "document_id": doc_id,
                "document_keyword": remote_name,
                "dataset_id": ds,
                "similarity": 0.9,
            }
            with session2.command(scope2) as ctx2:
                found = ragflow_sync.knowledge_search(
                    ctx2,
                    channel="LINE",
                    purpose="POLICY",
                    visibility="traveler_visible",
                    query="幾點入住",
                    config=cfg,
                    transport=_FakeRetrievalTransport([_ret_ok([chunk])]),
                )
                assert found.status == "FOUND"
                assert len(found.verified_citations) == 1

            # 撤回目前 subTest 文件，避免影響下一組之 INDEX_LAG 驗證
            ragflow_sync.withdraw_source_document(
                session, scope_a, require_index_change=False, source_id=src, revision=rev,
                purpose="guest_terms", reason="cleanup between subtests",
                ingestion_connector=RagflowIngestionConnector(
                    _boundary(a["store"], inst, ds, cred),
                    transport=_FakeSyncTransport([_sync_ok({}), _sync_ok({}), _sync_absent(doc_id)]),
                ),
            )


def _wait_for_advisory_lock_waiter(admin_database_url: str, waiter_thread: threading.Thread, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        while time.monotonic() < deadline:
            if not waiter_thread.is_alive():
                return
            row = admin.execute(
                "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted LIMIT 1"
            ).fetchone()
            if row is not None:
                return
            time.sleep(0.02)
    raise AssertionError("timed out waiting for concurrent advisory lock contention")


def test_physical_endpoint_dataset_uniqueness_dedicated_endpoint_and_concurrency(
    stores, conn, admin_database_url, app_database_url
):
    """PG16 實測 9cbdcf2 P1：實體 (base_url, dataset_id) 唯一歸屬、URL 正規化、dedicated 端點隔離與並行競爭。"""
    session, a, b, _ = stores
    suffix = uuid4().hex[:8]
    ep_shared = f"http://ragflow-p1-{suffix}.internal:9380"
    ep_shared_upper = f"HTTP://RAGFLOW-P1-{suffix.upper()}.INTERNAL:9380/"
    ep_shared_dot = f"http://ragflow-p1-{suffix}.internal.:9380///"
    ep_ded = f"https://ragflow-ded-{suffix}.internal"
    ep_ded_port = f"HTTPS://RAGFLOW-DED-{suffix.upper()}.INTERNAL:443/"
    ep_tls = f"https://ragflow-tls-{suffix}.internal"
    ep_tls_port = f"HTTPS://RAGFLOW-TLS-{suffix.upper()}.INTERNAL:443/"
    ep_v6 = f"http://[2001:db8::{int(suffix[:4], 16) or 1:x}]:9380"
    ep_v6_expanded = f"HTTP://[2001:0DB8:0000:0000:0000:0000:0000:{int(suffix[:4], 16) or 1:04x}]:9380/"
    ds_same = f"ds-same-{suffix}"
    inst_a = f"inst-a-{suffix}"
    inst_b = f"inst-b-{suffix}"
    cred_shared = f"projects/ci/secrets/p1-shared-{suffix}/versions/1"

    # 1. Codex 最小重現（經 app_role + FORCE RLS）：A 登記成功，B 用不同 instance_id 登記同一實體 dataset 必拒
    with session.command(session.switch(a["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_a,
            dataset_id=ds_same,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_shared,
            base_url=ep_shared,
            embedding_model="BAAI/bge-m3@BAAI",
        )
    with pytest.raises(psycopg.errors.UniqueViolation):
        with session.command(session.switch(b["store"])) as ctx:
            ragflow_sync.register_tenant_dataset(
                ctx,
                instance_id=inst_b,
                dataset_id=ds_same,
                isolation_mode="DEDICATED_DATASET",
                credential_ref=cred_shared,
                base_url=ep_shared,
                embedding_model="BAAI/bge-m3@BAAI",
            )
    with session.command(session.switch(b["store"])) as ctx:
        with pytest.raises(PermissionError):
            ragflow_sync.create_ingestion_connector(
                ctx,
                instance_id=inst_b,
                dataset_id=ds_same,
                credential_resolver=lambda _r: "ci-test-only-placeholder",
                transport=_FakeSyncTransport([]),
            )

    # 2. URL 正規化繞過變體（register_tenant_dataset 與直接 SQL INSERT）皆以 UniqueViolation 拒絕
    for variant_url in (ep_shared_upper, ep_shared_dot):
        with pytest.raises(psycopg.errors.UniqueViolation):
            with session.command(session.switch(b["store"])) as ctx:
                ragflow_sync.register_tenant_dataset(
                    ctx,
                    instance_id=inst_b,
                    dataset_id=ds_same,
                    isolation_mode="DEDICATED_DATASET",
                    credential_ref=f"projects/ci/secrets/p1-var-{uuid4().hex[:6]}/versions/1",
                    base_url=variant_url,
                    embedding_model="BAAI/bge-m3@BAAI",
                )

    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        for variant_url in (ep_shared_upper, ep_shared_dot):
            with pytest.raises(psycopg.errors.UniqueViolation):
                admin.execute(
                    """
                    INSERT INTO ragflow_tenant_dataset (
                        tenant_id, instance_id, dataset_id, isolation_mode,
                        credential_ref, base_url, embedding_model
                    ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
                    """,
                    (b["store"], f"inst-sql-{uuid4().hex[:6]}", ds_same, f"ref-{uuid4().hex[:6]}", variant_url),
                )
        # 預設埠與 IPv6 展開衝突
        admin.execute(
            """
            INSERT INTO ragflow_tenant_dataset (
                tenant_id, instance_id, dataset_id, isolation_mode,
                credential_ref, base_url, embedding_model
            ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
            """,
            (a["store"], f"inst-tls-a-{suffix}", f"ds-tls-{suffix}", f"ref-tls-a-{suffix}", ep_tls),
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], f"inst-tls-b-{suffix}", f"ds-tls-{suffix}", f"ref-tls-b-{suffix}", ep_tls_port),
            )
        admin.execute(
            """
            INSERT INTO ragflow_tenant_dataset (
                tenant_id, instance_id, dataset_id, isolation_mode,
                credential_ref, base_url, embedding_model
            ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
            """,
            (a["store"], f"inst-v6-a-{suffix}", f"ds-v6-{suffix}", f"ref-v6-a-{suffix}", ep_v6),
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], f"inst-v6-b-{suffix}", f"ds-v6-{suffix}", f"ref-v6-b-{suffix}", ep_v6_expanded),
            )

        # 非法 URL 與含空白的 dataset_id 皆以 CheckViolation 拒絕
        for bad_url in (
            "ftp://bad.internal:9380",
            "http://user:pass@bad.internal:9380",
            "http://bad.internal:9380?x=1",
            "http://bad.internal:9380/a/../b",
            "http://[::ffff:10.0.0.1]:9380",
            "http://0127.0.0.1:9380",
            "http://bad.internal:09380",
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                admin.execute(
                    """
                    INSERT INTO ragflow_tenant_dataset (
                        tenant_id, instance_id, dataset_id, isolation_mode,
                        credential_ref, base_url, embedding_model
                    ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
                    """,
                    (b["store"], f"inst-bad-{uuid4().hex[:6]}", f"ds-bad-{uuid4().hex[:6]}", f"ref-{uuid4().hex[:6]}", bad_url),
                )
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], f"inst-ws-{suffix}", f" ds-ws-{suffix} ", f"ref-ws-{suffix}", f"http://ws-{suffix}.internal:9380"),
            )

        # 同一 instance_id 綁定不同 base_url 必拒
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
                """,
                (a["store"], inst_a, f"ds-diff-url-{suffix}", f"ref-du-{suffix}", f"http://other-{suffix}.internal:9380"),
            )

        # 3. DEDICATED_INSTANCE 端點隔離（雙向 INSERT 與 UPDATE，含 URL 變體）
        admin.execute(
            """
            INSERT INTO ragflow_tenant_dataset (
                tenant_id, instance_id, dataset_id, isolation_mode,
                credential_ref, base_url, embedding_model
            ) VALUES (%s, %s, %s, 'DEDICATED_INSTANCE', %s, %s, 'BAAI/bge-m3@BAAI')
            """,
            (a["store"], f"inst-ded-{suffix}", f"ds-ded-{suffix}", f"ref-ded-{suffix}", ep_ded),
        )
        for clash_mode in ("DEDICATED_DATASET", "DEDICATED_INSTANCE"):
            with pytest.raises(psycopg.errors.UniqueViolation):
                admin.execute(
                    """
                    INSERT INTO ragflow_tenant_dataset (
                        tenant_id, instance_id, dataset_id, isolation_mode,
                        credential_ref, base_url, embedding_model
                    ) VALUES (%s, %s, %s, %s, %s, %s, 'BAAI/bge-m3@BAAI')
                    """,
                    (
                        b["store"],
                        f"inst-ded-cl-{uuid4().hex[:6]}",
                        f"ds-ded-cl-{uuid4().hex[:6]}",
                        clash_mode,
                        f"ref-ded-cl-{uuid4().hex[:6]}",
                        ep_ded_port,
                    ),
                )
        # 反向：ep_shared 已存在 DEDICATED_DATASET，不得插入 DEDICATED_INSTANCE
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, %s, 'DEDICATED_INSTANCE', %s, %s, 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], f"inst-rev-ded-{suffix}", f"ds-rev-ded-{suffix}", f"ref-rev-ded-{suffix}", ep_shared_upper),
            )
        # UPDATE 不可把獨立列改到 DEDICATED_INSTANCE 端點，或把共用端點列升級為 DEDICATED_INSTANCE
        indep_inst = f"inst-indep-{suffix}"
        indep_ds = f"ds-indep-{suffix}"
        admin.execute(
            """
            INSERT INTO ragflow_tenant_dataset (
                tenant_id, instance_id, dataset_id, isolation_mode,
                credential_ref, base_url, embedding_model
            ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, 'BAAI/bge-m3@BAAI')
            """,
            (b["store"], indep_inst, indep_ds, f"ref-indep-{suffix}", f"https://indep-{suffix}.internal"),
        )
        # UPDATE 不可原地變更正規化 base_url（端點遷移須停用舊 mapping 並另建新 mapping）
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                (ep_ded_port, b["store"], indep_inst, indep_ds),
            )

    # 4. 正例：同端點不同 dataset（同 instance 與不同 instance）皆合法共用，connector 輸出相異 URL
    ds_b_same = f"ds-b-same-{suffix}"
    ds_b_diff = f"ds-b-diff-{suffix}"
    with session.command(session.switch(b["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_a,
            dataset_id=ds_b_same,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_shared,
            base_url=ep_shared_upper,
            embedding_model="BAAI/bge-m3@BAAI",
        )
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_b,
            dataset_id=ds_b_diff,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=f"projects/ci/secrets/b-diff-{suffix}/versions/1",
            base_url=ep_shared_dot,
            embedding_model="BAAI/bge-m3@BAAI",
        )
        tr_b = _FakeSyncTransport([_sync_ok({"docs": []})])
        c_b = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=inst_b, dataset_id=ds_b_diff, credential_resolver=lambda _r: "ci-test-only-placeholder", transport=tr_b
        )
        assert c_b.list_documents(ds_b_diff).status == "SUCCEEDED"
        assert tr_b.requests[0].url == f"{ep_shared}/api/v1/datasets/{ds_b_diff}/documents"
    with session.command(session.switch(a["store"])) as ctx:
        tr_a = _FakeSyncTransport([_sync_ok({"docs": []})])
        c_a = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=inst_a, dataset_id=ds_same, credential_resolver=lambda _r: "ci-test-only-placeholder", transport=tr_a
        )
        assert c_a.list_documents(ds_same).status == "SUCCEEDED"
        assert tr_a.requests[0].url == f"{ep_shared}/api/v1/datasets/{ds_same}/documents"

    # 共用端點不可升級為 DEDICATED_INSTANCE
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                "UPDATE ragflow_tenant_dataset SET isolation_mode = 'DEDICATED_INSTANCE' WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                (a["store"], inst_a, ds_same),
            )

    # 5. 正例：不同實體端點可合法同名 dataset（DEDICATED_INSTANCE 與 DEDICATED_DATASET 皆驗證）
    common_ds = f"ds-common-{suffix}"
    ep_alpha = f"https://ragflow-alpha-{suffix}.internal"
    ep_beta = f"https://ragflow-beta-{suffix}.internal"
    with session.command(session.switch(a["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=f"inst-alpha-{suffix}",
            dataset_id=common_ds,
            isolation_mode="DEDICATED_INSTANCE",
            credential_ref=f"projects/ci/secrets/alpha-{suffix}/versions/1",
            base_url=ep_alpha + ":443/",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        tr_alpha = _FakeSyncTransport([_sync_ok({"docs": []})])
        c_alpha = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=f"inst-alpha-{suffix}", dataset_id=common_ds, credential_resolver=lambda _r: "ci-test-only-placeholder", transport=tr_alpha
        )
        assert c_alpha.list_documents(common_ds).status == "SUCCEEDED"
    with session.command(session.switch(b["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=f"inst-beta-{suffix}",
            dataset_id=common_ds,
            isolation_mode="DEDICATED_INSTANCE",
            credential_ref=f"projects/ci/secrets/beta-{suffix}/versions/1",
            base_url=ep_beta + ":443/",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        tr_beta = _FakeSyncTransport([_sync_ok({"docs": []})])
        c_beta = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=f"inst-beta-{suffix}", dataset_id=common_ds, credential_resolver=lambda _r: "ci-test-only-placeholder", transport=tr_beta
        )
        assert c_beta.list_documents(common_ds).status == "SUCCEEDED"
    assert tr_alpha.requests[0].url == f"{ep_alpha}/api/v1/datasets/{common_ds}/documents"
    assert tr_beta.requests[0].url == f"{ep_beta}/api/v1/datasets/{common_ds}/documents"

    # 6. 並行 INSERT / UPDATE 競爭測試（兩條獨立 app_role 連線 + advisory lock contention）
    def _run_race(winner_fn, waiter_fn) -> None:
        winner_ready = threading.Event()
        release_winner = threading.Event()
        errors: dict[str, BaseException | None] = {"winner": None, "waiter": None}

        def _winner() -> None:
            try:
                with repo_db.connect(app_database_url) as wc:
                    ws = StoreSession(wc, organization_id=session.org, actor_id=session.actor)
                    with ws.command(ws.switch(a["store"])) as wctx:
                        winner_fn(wctx)
                        winner_ready.set()
                        assert release_winner.wait(timeout=5.0)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors["winner"] = exc
                winner_ready.set()

        def _waiter() -> None:
            try:
                with repo_db.connect(app_database_url) as lc:
                    ls = StoreSession(lc, organization_id=session.org, actor_id=session.actor)
                    with ls.command(ls.switch(b["store"])) as lctx:
                        waiter_fn(lctx)
            except BaseException as exc:
                errors["waiter"] = exc

        wt = threading.Thread(target=_winner, daemon=True)
        lt = threading.Thread(target=_waiter, daemon=True)
        wt.start()
        assert winner_ready.wait(timeout=5.0)
        lt.start()
        _wait_for_advisory_lock_waiter(admin_database_url, lt, timeout=5.0)
        release_winner.set()
        wt.join(timeout=10.0)
        lt.join(timeout=10.0)
        assert not wt.is_alive() and not lt.is_alive()
        assert errors["winner"] is None, f"winner failed unexpectedly: {errors['winner']!r}"
        assert isinstance(errors["waiter"], psycopg.errors.UniqueViolation), f"expected UniqueViolation, got {errors['waiter']!r}"

    # Race 1: 並行 INSERT 同一正規化 (base_url, dataset_id) 不同 instance_id 與非正規化 URL
    r1_ep = f"http://race1-{suffix}.internal:9380"
    r1_ds = f"ds-race1-{suffix}"
    _run_race(
        lambda ctx: ragflow_sync.register_tenant_dataset(
            ctx, instance_id=f"r1-a-{suffix}", dataset_id=r1_ds, isolation_mode="DEDICATED_DATASET",
            credential_ref=f"ref-r1-a-{suffix}", base_url=r1_ep, embedding_model="BAAI/bge-m3@BAAI",
        ),
        lambda ctx: ragflow_sync.register_tenant_dataset(
            ctx, instance_id=f"r1-b-{suffix}", dataset_id=r1_ds, isolation_mode="DEDICATED_DATASET",
            credential_ref=f"ref-r1-b-{suffix}", base_url=r1_ep.upper() + "/", embedding_model="BAAI/bge-m3@BAAI",
        ),
    )

    # Race 2: 並行 INSERT DEDICATED_INSTANCE 與 DEDICATED_DATASET 搶同一正規化 base_url
    r2_ep = f"https://race2-{suffix}.internal"
    _run_race(
        lambda ctx: ragflow_sync.register_tenant_dataset(
            ctx, instance_id=f"r2-a-{suffix}", dataset_id=f"ds-r2-a-{suffix}", isolation_mode="DEDICATED_INSTANCE",
            credential_ref=f"ref-r2-a-{suffix}", base_url=r2_ep, embedding_model="BAAI/bge-m3@BAAI",
        ),
        lambda ctx: ragflow_sync.register_tenant_dataset(
            ctx, instance_id=f"r2-b-{suffix}", dataset_id=f"ds-r2-b-{suffix}", isolation_mode="DEDICATED_DATASET",
            credential_ref=f"ref-r2-b-{suffix}", base_url=r2_ep.upper() + ":443/", embedding_model="BAAI/bge-m3@BAAI",
        ),
    )

    # Race 3: 並行 UPDATE 將獨立列 credential_ref 改至剛插入的 DEDICATED_INSTANCE 憑證（可變欄位 advisory lock 競爭）
    r3_ep = f"https://race3-{suffix}.internal"
    r3_cred = f"ref-r3-shared-{suffix}"
    r3_wait_inst = f"r3-b-{suffix}"
    r3_wait_ds = f"ds-r3-b-{suffix}"
    with session.command(session.switch(b["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx, instance_id=r3_wait_inst, dataset_id=r3_wait_ds, isolation_mode="DEDICATED_DATASET",
            credential_ref=f"ref-r3-b-{suffix}", base_url=f"https://r3-init-{suffix}.internal", embedding_model="BAAI/bge-m3@BAAI",
        )
    _run_race(
        lambda ctx: ragflow_sync.register_tenant_dataset(
            ctx, instance_id=f"r3-a-{suffix}", dataset_id=f"ds-r3-a-{suffix}", isolation_mode="DEDICATED_INSTANCE",
            credential_ref=r3_cred, base_url=r3_ep, embedding_model="BAAI/bge-m3@BAAI",
        ),
        lambda ctx: ctx.conn.execute(
            "UPDATE ragflow_tenant_dataset SET credential_ref = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
            (r3_cred, b["store"], r3_wait_inst, r3_wait_ds),
        ),
    )


def _registered_refs(admin_database_url: str, *tenants: str) -> dict[tuple[str, str, str], tuple[str, bool]]:
    """不受 RLS 限制的實際登記，用來確認拒絕後沒有任何一列改變。"""
    with psycopg.connect(admin_database_url) as admin:
        return {(str(row[0]), row[1], row[2]): (row[3], row[4]) for row in admin.execute(
            "SELECT tenant_id, instance_id, dataset_id, credential_ref, active FROM ragflow_tenant_dataset"
            " WHERE tenant_id = ANY(%s::uuid[])", ([str(item) for item in tenants],))}


def _registry_audits(admin_database_url: str, tenant: str, action: str) -> list[dict]:
    with psycopg.connect(admin_database_url) as admin:
        return [row[0] for row in admin.execute(
            "SELECT detail FROM scope_event WHERE tenant_id = %s AND action = %s", (tenant, action))]


def _rotation_audits(admin_database_url: str, tenant: str) -> list[dict]:
    return _registry_audits(admin_database_url, tenant, "RAGFLOW_CREDENTIAL_ROTATE")


def _register_audits(admin_database_url: str, tenant: str) -> list[dict]:
    return _registry_audits(admin_database_url, tenant, "RAGFLOW_DATASET_REGISTER")


def _reconcile_audits(admin_database_url: str, tenant: str) -> list[dict]:
    return _registry_audits(admin_database_url, tenant, "RAGFLOW_CREDENTIAL_RECONCILE")


def _diverge(admin_database_url: str, r, *datasets: str, ref: str | None = None, instance: str | None = None) -> None:
    """以管理連線直接改寫據點 A 的部分登記。正式入口已不會產生這種不一致，只在測試資料庫使用。"""
    with psycopg.connect(admin_database_url) as admin:
        for dataset in datasets:
            assert admin.execute(
                "UPDATE ragflow_tenant_dataset SET credential_ref = %s"
                " WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                (ref or r.new, r.a, instance or r.inst, f"{dataset}-{r.suffix}")).rowcount == 1


@pytest.fixture
def rotation(stores):
    """據點 A 在共用實例有啟用與停用的登記各一筆；據點 B 共用同一實例，另有自己的專屬實例。"""
    session, a, b, login = stores
    suffix = uuid4().hex[:8]
    names = SimpleNamespace(
        session=session, a=a["store"], b=b["store"], login=login, suffix=suffix, inst=f"rot-{suffix}", other=f"rot-other-{suffix}",
        dedicated=f"rot-ded-{suffix}", old=f"projects/ci/secrets/rot-{suffix}/versions/1",
        new=f"projects/ci/secrets/rot-{suffix}/versions/2", dedicated_ref=f"projects/ci/secrets/ded-{suffix}/versions/1")
    names.call = {"instance_id": names.inst, "expected_credential_ref": names.old, "new_credential_ref": names.new}

    def register(store, instance, dataset, ref, mode="DEDICATED_DATASET", active=True):
        with session.command(session.switch(store)) as ctx:
            ragflow_sync.register_tenant_dataset(
                ctx, instance_id=instance, dataset_id=f"{dataset}-{suffix}", isolation_mode=mode, credential_ref=ref,
                base_url=f"http://{instance}.internal:9380", embedding_model="BAAI/bge-m3@BAAI", active=active)

    register(names.a, names.inst, "ds-active", names.old)
    register(names.a, names.inst, "ds-inactive", names.old, active=False)
    register(names.a, names.other, "ds-elsewhere", names.old)
    register(names.b, names.inst, "ds-b", names.old)
    register(names.b, names.dedicated, "ds-ded", names.dedicated_ref, mode="DEDICATED_INSTANCE")
    names.register = register
    return names


def test_credential_rotation_updates_all_own_registrations_in_one_transaction(rotation, admin_database_url):
    r = rotation
    before = _registered_refs(admin_database_url, r.a, r.b)
    # 命令失敗時，已完成的更新與稽核一起回滾。
    with pytest.raises(RuntimeError, match="rollback"):
        with r.session.command(r.session.switch(r.a)) as ctx:
            ragflow_sync.rotate_tenant_credential_ref(ctx, **r.call)
            raise RuntimeError("rollback")
    assert _registered_refs(admin_database_url, r.a, r.b) == before
    assert _rotation_audits(admin_database_url, r.a) == []

    with r.session.command(r.session.switch(r.a)) as ctx:
        result = ragflow_sync.rotate_tenant_credential_ref(ctx, **r.call)
    assert _registered_refs(admin_database_url, r.a, r.b) == {
        key: (r.new, active) if key[:2] == (r.a, r.inst) else (ref, active) for key, (ref, active) in before.items()}
    assert len(result["dataset_ids"]) == 2 and result["credential_ref"] == r.new
    assert _rotation_audits(admin_database_url, r.a) == [{
        "instance_id": r.inst, "previous_credential_ref": r.old, "credential_ref": r.new, "updated_registrations": 2}]

    # 啟用與停用的登記都以新參照建立連接器；檢索端也只看到一個憑證邊界。
    with r.session.command(r.session.switch(r.a)) as ctx:
        for dataset in result["dataset_ids"]:
            resolved: list[str] = []
            ragflow_sync.create_ingestion_connector(
                ctx, instance_id=r.inst, dataset_id=dataset, require_active=False, transport=_FakeSyncTransport([]),
                credential_resolver=lambda ref: resolved.append(ref) or "ci-test-only-placeholder")
            assert resolved == [r.new]
        ragflow_sync.knowledge_search(
            ctx, channel="LINE", purpose="POLICY", visibility="traveler_visible", query="幾點入住", instance_id=r.inst,
            credential_resolver=lambda _ref: "ci-test-only-placeholder", transport=_FakeRetrievalTransport([]))


def test_credential_rotation_refusals_leave_every_registration_unchanged(rotation, conn, admin_database_url):
    r = rotation
    before = _registered_refs(admin_database_url, r.a, r.b)

    def refused(session, store, error, **values):
        with pytest.raises(error):
            with session.command(session.switch(store)) as ctx:
                ragflow_sync.rotate_tenant_credential_ref(ctx, **{**r.call, **values})
        assert _registered_refs(admin_database_url, r.a, r.b) == before
        assert _rotation_audits(admin_database_url, r.a) == _rotation_audits(admin_database_url, r.b) == []

    refused(r.session, r.a, PermissionError, instance_id=f"{r.inst}-missing")
    refused(r.session, r.a, PermissionError, expected_credential_ref=f"{r.old}-stale")
    refused(r.session, r.a, PermissionError, instance_id=r.dedicated, expected_credential_ref=r.dedicated_ref)
    refused(r.session, r.a, psycopg.errors.UniqueViolation, new_credential_ref=r.dedicated_ref)
    # 反向：專屬實例不可換成其他據點正在使用的參照。
    refused(r.session, r.b, psycopg.errors.UniqueViolation, instance_id=r.dedicated,
            expected_credential_ref=r.dedicated_ref, new_credential_ref=r.old)
    for role in ("VIEWER", "OPERATOR"):
        other = StoreSession(conn, organization_id=r.session.org, actor_id=uuid4())
        with r.session.command(r.session.switch(r.a)) as ctx:
            change_member(ctx, other.actor, login=r.login, role=role)
        refused(other, r.a, PermissionError)


def _run_overlapping(r, admin_database_url: str, app_database_url: str, first, second) -> dict[str, object]:
    """兩條連線先後對據點 A 執行。``first`` 呼叫 ``pause()`` 後停在交易中，確認 ``second`` 等到鎖才放行。"""
    paused, release = threading.Event(), threading.Event()
    outcomes: dict[str, object] = {}

    def pause() -> None:
        paused.set()
        assert release.wait(timeout=10.0)

    def run(name: str, operation) -> None:
        try:
            with repo_db.connect(app_database_url) as own:
                session = StoreSession(own, organization_id=r.session.org, actor_id=r.session.actor)
                with session.command(session.switch(r.a)) as ctx:
                    operation(ctx)
            outcomes[name] = "done"
        except BaseException as exc:
            outcomes[name] = exc
        finally:
            paused.set()

    def lock_waiters() -> int:
        with psycopg.connect(admin_database_url) as admin:
            return admin.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()[0]

    one = threading.Thread(target=run, args=("first", lambda ctx: first(ctx, pause)), daemon=True)
    two = threading.Thread(target=run, args=("second", second), daemon=True)
    one.start()
    assert paused.wait(timeout=10.0)
    two.start()
    deadline = time.monotonic() + 10.0
    while not lock_waiters() and two.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    waited = two.is_alive()
    release.set()
    for thread in (one, two):
        thread.join(timeout=10.0)
        assert not thread.is_alive()
    assert waited, outcomes
    return outcomes


def _pause_after_row_lock(monkeypatch, operation):
    """讓第一條連線停在已取得列鎖、尚未寫入的位置；放行後才會進入觸發器取得 advisory lock。"""
    lock = ragflow_sync._lock_instance_registrations

    def first(ctx, pause) -> None:
        def lock_then_pause(*args):
            rows = lock(*args)
            monkeypatch.setattr(ragflow_sync, "_lock_instance_registrations", lock)  # 第二條連線不暫停
            pause()
            return rows

        monkeypatch.setattr(ragflow_sync, "_lock_instance_registrations", lock_then_pause)
        operation(ctx)

    return first


def _refs_of(admin_database_url: str, tenant: str, instance: str) -> list[str]:
    return [ref for (_, inst, _), (ref, _) in _registered_refs(admin_database_url, tenant).items() if inst == instance]


@pytest.mark.parametrize("session_lock", [True, False])
def test_concurrent_credential_rotation_has_one_winner(
        rotation, admin_database_url, app_database_url, monkeypatch, session_lock):
    """兩條連線以同一個舊參照輪替。即使略過據點命令鎖，列鎖仍須只讓一方成功。"""
    r = rotation
    if not session_lock:
        monkeypatch.setattr(approval_repository, "lock_authority", lambda *_args: None)

    def rotate(ctx, name: str) -> None:
        ragflow_sync.rotate_tenant_credential_ref(ctx, **{**r.call, "new_credential_ref": f"{r.new}-{name}"})

    def first(ctx, pause) -> None:
        rotate(ctx, "first")
        pause()

    outcomes = _run_overlapping(r, admin_database_url, app_database_url, first, lambda ctx: rotate(ctx, "second"))
    assert outcomes["first"] == "done", outcomes
    assert isinstance(outcomes["second"], PermissionError), outcomes
    assert set(_refs_of(admin_database_url, r.a, r.inst)) == {f"{r.new}-first"}
    assert len(_rotation_audits(admin_database_url, r.a)) == 1


@pytest.mark.parametrize("session_lock", [True, False])
@pytest.mark.parametrize("register_first", [True, False])
def test_concurrent_registration_and_rotation_leave_one_ref(
        rotation, admin_database_url, app_database_url, monkeypatch, session_lock, register_first):
    """登記與輪替並行。不論先後、是否略過據點命令鎖，同據點同實例都只剩一種參照，且沒有死結。"""
    r = rotation
    if not session_lock:
        monkeypatch.setattr(approval_repository, "lock_authority", lambda *_args: None)
    registered = len(_register_audits(admin_database_url, r.a))

    def register(ctx) -> None:
        ragflow_sync.register_tenant_dataset(
            ctx, instance_id=r.inst, dataset_id=f"ds-race-{r.inst}", isolation_mode="DEDICATED_DATASET",
            credential_ref=r.old, base_url=f"http://{r.inst}.internal:9380", embedding_model="BAAI/bge-m3@BAAI")

    def rotate(ctx) -> None:
        ragflow_sync.rotate_tenant_credential_ref(ctx, **r.call)

    first, second = (register, rotate) if register_first else (rotate, register)
    outcomes = _run_overlapping(
        r, admin_database_url, app_database_url, _pause_after_row_lock(monkeypatch, first), second)
    assert outcomes["first"] == "done", outcomes
    refs = _refs_of(admin_database_url, r.a, r.inst)
    if register_first:
        assert outcomes["second"] == "done", outcomes
        assert refs == [r.new] * 3
    else:
        # 輪替先完成時，以舊參照登記必須看到新值並拒絕；死結、唯一約束或其他授權錯誤都不算通過。
        assert isinstance(outcomes["second"], PermissionError), outcomes
        assert "credential_ref" in str(outcomes["second"])
        assert refs == [r.new] * 2
    assert len(_register_audits(admin_database_url, r.a)) == registered + register_first
    assert len(_rotation_audits(admin_database_url, r.a)) == 1


def test_first_registrations_are_serialized_by_store_command_lock(
        rotation, admin_database_url, app_database_url, monkeypatch):
    """尚無登記時沒有列可鎖，首次並行登記只靠據點命令鎖序列化；略過該鎖時沒有這項保護，因此不測。"""
    r = rotation
    instance = f"{r.inst}-first"

    def register(name: str, ref: str):
        return lambda ctx: ragflow_sync.register_tenant_dataset(
            ctx, instance_id=instance, dataset_id=f"ds-{name}-{instance}", isolation_mode="DEDICATED_DATASET",
            credential_ref=ref, base_url=f"http://{instance}.internal:9380", embedding_model="BAAI/bge-m3@BAAI")

    outcomes = _run_overlapping(
        r, admin_database_url, app_database_url, _pause_after_row_lock(monkeypatch, register("one", r.old)),
        register("two", r.new))
    assert outcomes["first"] == "done", outcomes
    assert isinstance(outcomes["second"], PermissionError), outcomes
    assert "credential_ref" in str(outcomes["second"])
    assert _refs_of(admin_database_url, r.a, instance) == [r.old]


def test_registering_with_another_ref_is_refused_and_keeps_retrieval_working(stores, admin_database_url):
    """重現：同據點同實例以不同參照登記第二個 dataset 若成功，既有文件的檢索隨即被拒絕。"""
    session, a, _, _ = stores
    env = _register(session, a)
    doc = _publish(env, b"policy before second registration")
    before = _registered_refs(admin_database_url, a["store"])
    audits = _register_audits(admin_database_url, a["store"])
    other_ref = f"{env.cred}-other"
    refusal = None
    try:
        with session.command(env.scope) as ctx:
            ragflow_sync.register_tenant_dataset(
                ctx, instance_id=env.inst, dataset_id=f"{env.ds}-second", isolation_mode="DEDICATED_DATASET",
                credential_ref=other_ref, base_url=env.url, embedding_model="BAAI/bge-m3@BAAI")
    except PermissionError as exc:
        refusal = str(exc)

    # 先檢索再核對拒絕：修正前登記會成功，失敗點就是這裡的「多個 RAGFlow 實例或憑證邊界」。
    found = _env_search(env, doc)
    assert (found.status, len(found.verified_citations)) == ("FOUND", 1)
    assert refusal is not None and "rotate_tenant_credential_ref" in refusal
    assert env.cred not in refusal and other_ref not in refusal
    assert _registered_refs(admin_database_url, a["store"]) == before
    assert _register_audits(admin_database_url, a["store"]) == audits


def test_registration_compares_inactive_and_rotated_refs(rotation, admin_database_url):
    r = rotation
    solo = f"{r.inst}-solo"
    r.register(r.a, solo, "ds-only-inactive", r.old, active=False)

    def refused(instance, ref):
        before = _registered_refs(admin_database_url, r.a, r.b)
        audits = _register_audits(admin_database_url, r.a)
        with pytest.raises(PermissionError, match="rotate_tenant_credential_ref"):
            r.register(r.a, instance, "ds-refused", ref)
        assert _registered_refs(admin_database_url, r.a, r.b) == before
        assert _register_audits(admin_database_url, r.a) == audits

    refused(solo, r.new)
    with r.session.command(r.session.switch(r.a)) as ctx:
        ragflow_sync.rotate_tenant_credential_ref(ctx, **r.call)
    refused(r.inst, r.old)
    r.register(r.a, r.inst, "ds-after-rotation", r.new)
    # 據點 B 沒有輪替，仍以原參照登記同一個共用實例。
    r.register(r.b, r.inst, "ds-b-second", r.old)
    assert _refs_of(admin_database_url, r.a, r.inst) == [r.new] * 3
    assert _refs_of(admin_database_url, r.b, r.inst) == [r.old] * 2


def test_registration_allows_same_ref_and_unrelated_scopes(rotation, admin_database_url):
    r = rotation
    shared = f"{r.inst}-shared"
    r.register(r.a, r.inst, "ds-second", r.old)
    r.register(r.a, f"{r.inst}-third", "ds-third", r.new)  # 同據點的不同實例
    r.register(r.a, shared, "ds-shared-a", r.old)
    r.register(r.b, shared, "ds-shared-b", r.new)  # 不同據點共用同一實例
    refs = _registered_refs(admin_database_url, r.a, r.b)
    assert {(tenant, ref) for (tenant, instance, _), (ref, _) in refs.items() if instance == shared} == {
        (r.a, r.old), (r.b, r.new)}

    # 參照相同時，重複登記與專屬實例仍由資料庫以唯一約束拒絕。
    for store, instance, dataset, ref, mode in (
            (r.a, r.inst, "ds-active", r.old, "DEDICATED_DATASET"),
            (r.b, r.dedicated, "ds-ded-second", r.dedicated_ref, "DEDICATED_INSTANCE"),
            (r.a, r.dedicated, "ds-a-in-dedicated", r.old, "DEDICATED_DATASET")):
        with pytest.raises(psycopg.errors.UniqueViolation):
            r.register(store, instance, dataset, ref, mode=mode)
    assert _registered_refs(admin_database_url, r.a, r.b) == refs


@pytest.mark.parametrize("target", ["old", "new", "third"])
def test_reconcile_restores_retrieval_after_refs_diverged(stores, rotation, admin_database_url, target):
    """重現：登記已有兩種參照時，檢索、輪替與登記都被拒絕，只有正式修復入口能恢復。"""
    r = rotation
    r.register(r.a, r.inst, "ds-second", r.old)
    env = SimpleNamespace(
        session=r.session, store=stores[1], scope=r.session.switch(r.a), inst=r.inst, ds=f"ds-active-{r.suffix}",
        cred=r.old, url=f"http://{r.inst}.internal:9380")
    doc = _publish(env, b"policy before refs diverged")
    _diverge(admin_database_url, r, "ds-second", "ds-inactive")
    before = _registered_refs(admin_database_url, r.a, r.b)
    registered = _register_audits(admin_database_url, r.a)

    def register(ctx, dataset: str, ref: str) -> None:
        ragflow_sync.register_tenant_dataset(
            ctx, instance_id=r.inst, dataset_id=f"{dataset}-{r.suffix}", isolation_mode="DEDICATED_DATASET",
            credential_ref=ref, base_url=env.url, embedding_model="BAAI/bge-m3@BAAI")

    with pytest.raises(PermissionError, match="多個 RAGFlow 實例或憑證邊界"):
        _env_search(env, doc)
    for ref, other in ((r.old, r.new), (r.new, r.old)):
        with pytest.raises(PermissionError, match="與預期的舊參照不符"):
            with r.session.command(env.scope) as ctx:
                ragflow_sync.rotate_tenant_credential_ref(
                    ctx, instance_id=r.inst, expected_credential_ref=ref, new_credential_ref=other)
        with pytest.raises(PermissionError, match="既有登記使用不同的 credential_ref"):
            with r.session.command(env.scope) as ctx:
                register(ctx, "ds-refused", ref)
    assert _registered_refs(admin_database_url, r.a, r.b) == before
    assert _register_audits(admin_database_url, r.a) == registered
    assert _rotation_audits(admin_database_url, r.a) == []

    # 依維運步驟：先取得含停用登記的完整現況，再指定唯一的目標參照。修正前沒有這個入口，失敗點就在這裡。
    env.cred = {"old": r.old, "new": r.new, "third": f"{r.new}-third"}[target]
    with r.session.command(env.scope) as ctx:
        expected = {row["dataset_id"]: row["credential_ref"] for row in ragflow_sync.list_tenant_datasets(
            ctx, instance_id=r.inst, active_only=False)}
        result = ragflow_sync.reconcile_tenant_credential_refs(
            ctx, instance_id=r.inst, expected_credential_refs=expected, credential_ref=env.cred)
    assert expected == {f"ds-active-{r.suffix}": r.old, f"ds-second-{r.suffix}": r.new, f"ds-inactive-{r.suffix}": r.new}
    # 其他據點與其他實例的登記不變，啟用狀態也不變。
    assert _registered_refs(admin_database_url, r.a, r.b) == {
        key: (env.cred, active) if key[:2] == (r.a, r.inst) else (ref, active) for key, (ref, active) in before.items()}
    assert result == {
        "tenant_id": r.a, "instance_id": r.inst, "previous_credential_refs": expected, "credential_ref": env.cred,
        "dataset_ids": sorted(expected)}
    assert _reconcile_audits(admin_database_url, r.a) == [{
        "instance_id": r.inst, "previous_credential_refs": expected, "credential_ref": env.cred,
        "updated_registrations": 3}]
    assert _rotation_audits(admin_database_url, r.a) == []

    def assert_recovered() -> None:
        found = _env_search(env, doc)
        assert (found.status, len(found.verified_citations)) == ("FOUND", 1)
        with r.session.command(env.scope) as ctx:
            for dataset in expected:
                resolved: list[str] = []
                ragflow_sync.create_ingestion_connector(
                    ctx, instance_id=r.inst, dataset_id=dataset, require_active=False,
                    transport=_FakeSyncTransport([]),
                    credential_resolver=lambda ref: resolved.append(ref) or "ci-test-only-placeholder")
                assert resolved == [env.cred]

    assert_recovered()
    with r.session.command(env.scope) as ctx:
        register(ctx, "ds-after-reconcile", env.cred)
    rotated = f"{r.new}-rotated"
    with r.session.command(env.scope) as ctx:
        ragflow_sync.rotate_tenant_credential_ref(
            ctx, instance_id=r.inst, expected_credential_ref=env.cred, new_credential_ref=rotated)
    env.cred = rotated
    assert _refs_of(admin_database_url, r.a, r.inst) == [rotated] * 4
    assert_recovered()


@pytest.fixture
def diverged(rotation, admin_database_url):
    """據點 A 在共用實例的停用登記已使用另一個參照。"""
    r = rotation
    _diverge(admin_database_url, r, "ds-inactive")
    r.expected = {f"ds-active-{r.suffix}": r.old, f"ds-inactive-{r.suffix}": r.new}
    r.repair = {"instance_id": r.inst, "expected_credential_refs": r.expected, "credential_ref": r.new}
    return r


def test_reconcile_refusals_leave_registrations_and_audits_unchanged(diverged, conn, admin_database_url):
    r = diverged
    before = _registered_refs(admin_database_url, r.a, r.b)
    active, inactive = r.expected

    def refused(session, store, error, message, **values):
        with pytest.raises(error, match=message) as caught:
            with session.command(session.switch(store)) as ctx:
                ragflow_sync.reconcile_tenant_credential_refs(ctx, **{**r.repair, **values})
        for ref in (r.old, r.new, r.dedicated_ref):
            assert ref not in str(caught.value)
        assert _registered_refs(admin_database_url, r.a, r.b) == before
        assert _reconcile_audits(admin_database_url, r.a) == _reconcile_audits(admin_database_url, r.b) == []

    for expected in (
            {active: r.old}, {inactive: r.new}, {**r.expected, "ds-extra": r.old},
            {**r.expected, active: f"{r.old}-stale"}, {active: r.new, inactive: r.old}):
        refused(r.session, r.a, PermissionError, "登記不符", expected_credential_refs=expected)
    refused(r.session, r.a, PermissionError, "找不到租戶", instance_id=f"{r.inst}-missing")
    refused(r.session, r.a, PermissionError, "找不到租戶", instance_id=r.dedicated)
    # 據點 B 只能看到自己的登記，不能修復據點 A。
    refused(r.session, r.b, PermissionError, "登記不符")
    # 原本已一致的登記須走輪替。
    refused(r.session, r.a, PermissionError, "rotate_tenant_credential_ref", instance_id=r.other,
            expected_credential_refs={f"ds-elsewhere-{r.suffix}": r.old})
    refused(r.session, r.a, psycopg.errors.UniqueViolation, "RAGFLOW_ISOLATION_CONFLICT",
            credential_ref=r.dedicated_ref)
    for role in ("VIEWER", "OPERATOR"):
        other = StoreSession(conn, organization_id=r.session.org, actor_id=uuid4())
        with r.session.command(r.session.switch(r.a)) as ctx:
            change_member(ctx, other.actor, login=r.login, role=role)
        refused(other, r.a, PermissionError, "據點角色不符")


def test_reconcile_rolls_back_with_the_callers_transaction(diverged, admin_database_url, monkeypatch):
    r = diverged
    before = _registered_refs(admin_database_url, r.a, r.b)
    with pytest.raises(RuntimeError, match="rollback"):
        with r.session.command(r.session.switch(r.a)) as ctx:
            ragflow_sync.reconcile_tenant_credential_refs(ctx, **r.repair)
            raise RuntimeError("rollback")
    assert _registered_refs(admin_database_url, r.a, r.b) == before
    assert _reconcile_audits(admin_database_url, r.a) == []

    # 鎖列之後才由資料庫直接新增的登記不在對照表內，更新筆數不符時整批回滾。
    lock = ragflow_sync._lock_instance_registrations

    def lock_then_insert(*args):
        rows = lock(*args)
        with psycopg.connect(admin_database_url) as admin:
            admin.execute(
                "INSERT INTO ragflow_tenant_dataset (tenant_id, instance_id, dataset_id, isolation_mode,"
                " credential_ref, base_url, embedding_model) VALUES (%s, %s, %s, 'DEDICATED_DATASET', %s, %s, %s)",
                (r.a, r.inst, f"ds-late-{r.suffix}", r.old, f"http://{r.inst}.internal:9380", "BAAI/bge-m3@BAAI"))
        return rows

    monkeypatch.setattr(ragflow_sync, "_lock_instance_registrations", lock_then_insert)
    with pytest.raises(RuntimeError, match="更新筆數"):
        with r.session.command(r.session.switch(r.a)) as ctx:
            ragflow_sync.reconcile_tenant_credential_refs(ctx, **r.repair)
    assert _registered_refs(admin_database_url, r.a, r.b) == {
        **before, (r.a, r.inst, f"ds-late-{r.suffix}"): (r.old, True)}
    assert _reconcile_audits(admin_database_url, r.a) == []


@pytest.mark.parametrize("session_lock", [True, False])
def test_concurrent_reconcile_has_one_winner(
        diverged, admin_database_url, app_database_url, monkeypatch, session_lock):
    """兩條連線以同一份對照表修復。即使略過據點命令鎖，列鎖仍須只讓一方成功。"""
    r = diverged
    if not session_lock:
        monkeypatch.setattr(approval_repository, "lock_authority", lambda *_args: None)

    def reconcile(ctx, name: str) -> None:
        ragflow_sync.reconcile_tenant_credential_refs(ctx, **{**r.repair, "credential_ref": f"{r.new}-{name}"})

    def first(ctx, pause) -> None:
        reconcile(ctx, "first")
        pause()

    outcomes = _run_overlapping(r, admin_database_url, app_database_url, first, lambda ctx: reconcile(ctx, "second"))
    assert outcomes["first"] == "done", outcomes
    assert isinstance(outcomes["second"], PermissionError), outcomes
    assert "登記不符" in str(outcomes["second"])
    assert _refs_of(admin_database_url, r.a, r.inst) == [f"{r.new}-first"] * 2
    assert len(_reconcile_audits(admin_database_url, r.a)) == 1


def test_reconcile_locks_every_trigger_key_before_updating(diverged, monkeypatch):
    """鍵公式若與觸發器不同，更新時就會多取得預先鎖定以外的 advisory lock。"""
    r = diverged
    update = ragflow_sync._set_instance_credential_ref
    held: list[set] = []

    def record(ctx) -> None:
        held.append(set(ctx.conn.execute(
            "SELECT classid, objid FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()").fetchall()))

    def recorded_update(ctx, *args) -> int:
        record(ctx)
        updated = update(ctx, *args)
        record(ctx)
        return updated

    monkeypatch.setattr(ragflow_sync, "_set_instance_credential_ref", recorded_update)
    with r.session.command(r.session.switch(r.a)) as ctx:
        ragflow_sync.reconcile_tenant_credential_refs(ctx, **{**r.repair, "credential_ref": f"{r.new}-third"})
    before, after = held
    # 據點命令鎖、三個參照、實例與端點各一。
    assert len(before) == 6 and after == before


@pytest.mark.parametrize("session_lock", [True, False])
def test_reconcile_does_not_deadlock_with_another_tenant_rotating_on_the_shared_instance(
        rotation, admin_database_url, app_database_url, monkeypatch, session_lock):
    """據點 B 先取得參照 Y 再等共用實例，據點 A 若更新首列就取得實例鎖、到次列才等 Y，兩者會互鎖。

    觸發器只在單列內依鍵值排序，因此先挑出 Y 的鍵小於實例與端點的名稱，再由第三條連線持有 Y，
    讓 B、A 依序排隊後才放行，順序固定且不靠時間差。
    """
    r = rotation
    if not session_lock:
        monkeypatch.setattr(approval_repository, "lock_authority", lambda *_args: None)
    with psycopg.connect(admin_database_url) as admin:
        ref_y, key_y = admin.execute(
            "SELECT ref, k FROM (SELECT ref, hashtextextended('ragflow_credential:' || ref, 0) AS k"
            " FROM (SELECT %s::text || '-y' || n AS ref FROM generate_series(1, 200) AS n) AS c) AS keyed"
            " ORDER BY k LIMIT 1", (r.old,)).fetchone()
        shared, shared_key = admin.execute(
            "SELECT inst, k FROM (SELECT inst, least(hashtextextended('ragflow_instance:' || inst, 0),"
            " hashtextextended('ragflow_endpoint:http://' || inst || '.internal:9380', 0)) AS k"
            " FROM (SELECT %s::text || '-s' || n AS inst FROM generate_series(1, 200) AS n) AS c) AS keyed"
            " ORDER BY k DESC LIMIT 1", (r.inst,)).fetchone()
    assert key_y < shared_key
    r.register(r.a, shared, "ds-1", r.old)
    r.register(r.a, shared, "ds-2", r.old)
    _diverge(admin_database_url, r, "ds-2", ref=ref_y, instance=shared)
    r.register(r.b, shared, "ds-b-shared", ref_y)

    def rotate_b(ctx) -> None:
        ragflow_sync.rotate_tenant_credential_ref(
            ctx, instance_id=shared, expected_credential_ref=ref_y, new_credential_ref=f"{r.new}-b")

    def reconcile_a(ctx) -> None:
        ragflow_sync.reconcile_tenant_credential_refs(
            ctx, instance_id=shared, credential_ref=r.new,
            expected_credential_refs={f"ds-1-{r.suffix}": r.old, f"ds-2-{r.suffix}": ref_y})

    outcomes: dict[str, object] = {}

    def run(name: str, store: str, operation) -> None:
        try:
            with repo_db.connect(app_database_url) as own:
                session = StoreSession(own, organization_id=r.session.org, actor_id=r.session.actor)
                with session.command(session.switch(store)) as ctx:
                    operation(ctx)
            outcomes[name] = "done"
        except BaseException as exc:
            outcomes[name] = exc

    def wait_for_queue(expected: int) -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            with psycopg.connect(admin_database_url) as admin:
                queued = admin.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND objsubid = 1"
                    " AND ((classid::bigint << 32) | objid::bigint) = %s", (key_y,)).fetchone()[0]
            if queued == expected:
                return
            time.sleep(0.05)
        raise AssertionError(f"等不到 {expected} 條連線排隊: {outcomes}")

    threads = [threading.Thread(target=run, args=args, daemon=True) for args in (
        ("rotate", r.b, rotate_b), ("reconcile", r.a, reconcile_a))]
    with psycopg.connect(admin_database_url) as holder:
        holder.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (key_y,))
        for position, thread in enumerate(threads, start=1):
            thread.start()
            wait_for_queue(position)
    for thread in threads:
        thread.join(timeout=15.0)
        assert not thread.is_alive()
    assert outcomes == {"rotate": "done", "reconcile": "done"}
    assert _refs_of(admin_database_url, r.a, shared) == [r.new] * 2
    assert _refs_of(admin_database_url, r.b, shared) == [f"{r.new}-b"]
    assert len(_reconcile_audits(admin_database_url, r.a)) == len(_rotation_audits(admin_database_url, r.b)) == 1


def test_endpoint_immutability_fk_binding_rotation_migration_and_concurrent_sync(
    stores, conn, admin_database_url, app_database_url
):
    """PG16 實測 0d2926f P1：正規化端點不可變、4 欄複合 FK、並行同步、UNKNOWN/撤回重試、憑證輪替與遷移。"""
    session, a, b, _ = stores
    suffix = uuid4().hex[:8]
    inst = f"inst-immut-{suffix}"
    ds = f"ds-immut-{suffix}"
    orig_url = f"http://ragflow-immut-{suffix}.internal:9380"
    cred_v1 = f"projects/ci/secrets/immut-{suffix}/versions/1"
    cred_v2 = f"projects/ci/secrets/immut-{suffix}/versions/2"
    content = b"check-in policy immutable endpoint"
    payload = DocumentPayload(
        document_name="policy.txt",
        source_uri="gs://travel-ci/a/immut-policy.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )
    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_v1,
            base_url=orig_url,
            embedding_model="BAAI/bge-m3@BAAI",
        )
        src1, rev1 = _seed_source(ctx, a, purpose="guest_terms")
        aid1, _ = _seed_sync_approval(
            ctx, a, source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        src2, rev2 = _seed_source(ctx, a, purpose="guest_terms")
        aid2, _ = _seed_sync_approval(
            ctx, a, source_id=src2, revision=rev2, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )

    # 1. 並行同步：POST /documents 期間另一條 app_role 連線嘗試原地改 base_url 必拋 CheckViolation
    sync_tr = _FakeSyncTransport([_sync_ok([{"id": f"doc-{suffix}-1"}]), _sync_ok({"id": f"doc-{suffix}-1"}), _sync_ok({})])
    orig_send = sync_tr.send
    race_result: dict[str, BaseException | None] = {"err": None}

    def _concurrent_update_hook(req: SyncHttpRequest) -> SyncHttpResponse:
        resp = orig_send(req)
        if req.method == "POST" and req.url.endswith("/documents") and race_result["err"] is None:
            try:
                with repo_db.connect(app_database_url) as lc:
                    ls = StoreSession(lc, organization_id=session.org, actor_id=session.actor)
                    with ls.command(ls.switch(a["store"])) as lctx:
                        lctx.conn.execute(
                            "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                            ("https://replacement.invalid", a["store"], inst, ds),
                        )
            except BaseException as exc:
                race_result["err"] = exc
        return resp

    sync_tr.send = _concurrent_update_hook
    with session.command(scope_a) as ctx:
        ing = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=inst, dataset_id=ds,
            credential_resolver=lambda _r: "ci-test-only-placeholder", transport=sync_tr,
        )
    synced = ragflow_sync.sync_source_document(
        session, scope_a, source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds,
        channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
        source_context_purpose="guest_terms", visibility="traveler_visible",
        document_payload=payload, approval_id=aid1, approved_at=EFF_FROM,
        effective_from=EFF_FROM, effective_until=EFF_UNTIL, ingestion_connector=ing, now=NOW,
    )
    assert isinstance(race_result["err"], psycopg.errors.CheckViolation), f"expected CheckViolation, got {race_result['err']!r}"
    assert synced["status"] == "SUCCEEDED"

    # 2. 同步後 app_role MANAGER 與 admin 皆無法原地變更 base_url；舊實體 (base_url, ds) 不可被租戶 B 搶註冊
    with pytest.raises(psycopg.errors.CheckViolation):
        with session.command(scope_a) as ctx:
            ctx.conn.execute(
                "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                ("https://replacement.invalid", a["store"], inst, ds),
            )
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                ("https://replacement.invalid", a["store"], inst, ds),
            )
    with pytest.raises(psycopg.errors.UniqueViolation):
        with session.command(session.switch(b["store"])) as ctx:
            ragflow_sync.register_tenant_dataset(
                ctx,
                instance_id=f"inst-reclaim-{suffix}",
                dataset_id=ds,
                isolation_mode="DEDICATED_DATASET",
                credential_ref=f"projects/ci/secrets/reclaim-{suffix}/versions/1",
                base_url=orig_url,
                embedding_model="BAAI/bge-m3@BAAI",
            )

    # 切回租戶 A：session.switch(b["store"]) 已更新 Python 端 _selected，交易回滾不會復原
    scope_a = session.switch(a["store"])

    # 3. 合法等價正規化 UPDATE 成功且保留 canonical base_url
    with session.command(scope_a) as ctx:
        ctx.conn.execute(
            "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
            (orig_url.upper() + "/", a["store"], inst, ds),
        )
        listed = ragflow_sync.list_tenant_datasets(ctx, instance_id=inst, dataset_id=ds)
        assert listed[0]["base_url"] == orig_url

    # 4. 合法憑證輪替：原地更新 credential_ref 成功；舊憑證拒送、新憑證仍送往原端點
    with session.command(scope_a) as ctx:
        ragflow_sync.rotate_tenant_credential_ref(
            ctx, instance_id=inst, expected_credential_ref=cred_v1, new_credential_ref=cred_v2)
    old_tr = _FakeSyncTransport([])
    old_ing = RagflowIngestionConnector(
        TenantInstanceBoundary(
            tenant_id=a["store"], instance_id=inst, dataset_id=ds,
            base_url=orig_url, api_key="ci-old", credential_ref=cred_v1,
            isolation_mode="DEDICATED_DATASET",
        ),
        transport=old_tr,
    )
    with pytest.raises(PermissionError):
        ragflow_sync.withdraw_source_document(
            session, scope_a, require_index_change=False, source_id=src1, revision=rev1,
            purpose="guest_terms", reason="old cred must fail",
            ingestion_connector=old_ing, withdraw_governance=False,
        )
    assert old_tr.requests == []
    w1_tr = _FakeSyncTransport([_sync_ok({}), _sync_ok({}), _sync_absent(f"doc-{suffix}-1")])
    with session.command(scope_a) as ctx:
        w1_ing = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=inst, dataset_id=ds,
            credential_resolver=lambda _r: "ci-rotated-placeholder", transport=w1_tr,
        )
    w1_res = ragflow_sync.withdraw_source_document(
        session, scope_a, require_index_change=False, source_id=src1, revision=rev1,
        purpose="guest_terms", reason="withdraw after rotation",
        ingestion_connector=w1_ing, withdraw_governance=False,
    )
    assert w1_res["index_state"] == "DELETED"
    assert [(r.method, r.url) for r in w1_tr.requests] == [
        ("PATCH", f"{orig_url}/api/v1/datasets/{ds}/documents/doc-{suffix}-1"),
        ("DELETE", f"{orig_url}/api/v1/datasets/{ds}/documents"),
        ("GET", f"{orig_url}/api/v1/datasets/{ds}/documents?id=doc-{suffix}-1"),
    ]

    # 5. UNKNOWN 上傳 + WITHDRAW_PENDING 狀態下，停用舊 mapping 並遷移至新端點同名 dataset_id
    op2 = ragflow_sync.build_sync_operation_key(
        tenant_id=a["store"], source_id=src2, revision=rev2, instance_id=inst, dataset_id=ds,
    )
    remote2 = ragflow_sync.build_remote_document_name(payload.document_name, op2)
    unk_tr = _FakeSyncTransport([TimeoutError("simulated upload timeout")])
    with session.command(scope_a) as ctx:
        unk_ing = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=inst, dataset_id=ds,
            credential_resolver=lambda _r: "ci-rotated-placeholder", transport=unk_tr,
        )
    unk_res = ragflow_sync.sync_source_document(
        session, scope_a, source_id=src2, revision=rev2, instance_id=inst, dataset_id=ds,
        channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
        source_context_purpose="guest_terms", visibility="traveler_visible",
        document_payload=payload, approval_id=aid2, approved_at=EFF_FROM,
        effective_from=EFF_FROM, effective_until=EFF_UNTIL, ingestion_connector=unk_ing, now=NOW,
    )
    assert unk_res["upload_state"] == "UNKNOWN"
    wp_tr = _FakeSyncTransport([
        _sync_ok({"docs": [{"id": f"doc-{suffix}-2", "dataset_id": ds, "name": remote2, "meta_fields": {"operation_key": op2, "source_hash": payload.source_hash, "revision": rev2}}]}),
        _sync_ok({}),
        SyncHttpResponse(status_code=503, body=b'{"code":503}', headers={}),
    ])
    with session.command(scope_a) as ctx:
        wp_ing = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=inst, dataset_id=ds,
            credential_resolver=lambda _r: "ci-rotated-placeholder", transport=wp_tr,
        )
    wp_res = ragflow_sync.withdraw_source_document(
        session, scope_a, require_index_change=False, source_id=src2, revision=rev2,
        purpose="guest_terms", reason="pending delete before migration",
        ingestion_connector=wp_ing, withdraw_governance=False,
    )
    assert wp_res["index_state"] == "WITHDRAW_PENDING"

    new_inst = f"inst-mig-{suffix}"
    new_url = f"https://ragflow-mig-{suffix}.internal"
    new_cred = f"projects/ci/secrets/mig-{suffix}/versions/1"
    with session.command(scope_a) as ctx:
        ctx.conn.execute(
            "UPDATE ragflow_tenant_dataset SET active = false WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
            (a["store"], inst, ds),
        )
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=new_inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=new_cred,
            base_url=new_url,
            embedding_model="BAAI/bge-m3@BAAI",
        )
        new_tr = _FakeSyncTransport([])
        new_ing = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=new_inst, dataset_id=ds,
            credential_resolver=lambda _r: "ci-new-placeholder", transport=new_tr,
        )
        retry_tr = _FakeSyncTransport([_sync_ok({}), _sync_ok({}), _sync_absent(f"doc-{suffix}-2")])
        retry_ing = ragflow_sync.create_ingestion_connector(
            ctx, instance_id=inst, dataset_id=ds,
            credential_resolver=lambda _r: "ci-rotated-placeholder", transport=retry_tr,
            require_active=False,
        )
    # 誤用新端點 connector 重試舊紀錄必拒且零外送
    with pytest.raises(PermissionError):
        ragflow_sync.retry_pending_delete(
            session, scope_a, source_id=src2, revision=rev2, ingestion_connector=new_ing,
        )
    assert new_tr.requests == []
    # 已停用舊 mapping 仍可在原端點完成刪除重試
    retry_res = ragflow_sync.retry_pending_delete(
        session, scope_a, source_id=src2, revision=rev2, ingestion_connector=retry_ing,
    )
    assert retry_res["index_state"] == "DELETED"
    assert [(r.method, r.url) for r in retry_tr.requests] == [
        ("PATCH", f"{orig_url}/api/v1/datasets/{ds}/documents/doc-{suffix}-2"),
        ("DELETE", f"{orig_url}/api/v1/datasets/{ds}/documents"),
        ("GET", f"{orig_url}/api/v1/datasets/{ds}/documents?id=doc-{suffix}-2"),
    ]
    # 舊實體 (orig_url, ds) 仍不可被租戶 B 搶佔
    with pytest.raises(psycopg.errors.UniqueViolation):
        with session.command(session.switch(b["store"])) as ctx:
            ragflow_sync.register_tenant_dataset(
                ctx,
                instance_id=f"inst-b-post-mig-{suffix}",
                dataset_id=ds,
                isolation_mode="DEDICATED_DATASET",
                credential_ref=f"projects/ci/secrets/b-post-{suffix}/versions/1",
                base_url=orig_url,
                embedding_model="BAAI/bge-m3@BAAI",
            )


def test_v1_1_0_ingestion_status_lifecycle_reconcile_and_unknown_recovery(stores):
    """PG16 驗證 3bca70e5 P1：官方 v1.1.0 docs[].ingestion_status 全路徑正規化與 CHECK 相容。"""
    session, a, _, _ = stores
    suffix = uuid4().hex[:8]
    inst = f"inst-v11-{suffix}"
    ds = f"ds-v11-{suffix}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    base_url = "http://ragflow.internal:9380"
    content = b"ragflow v1.1.0 ingestion_status policy"
    payload = DocumentPayload(
        document_name="v11_policy.txt",
        source_uri=f"gs://travel-ci/{suffix}/v11_policy.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url=base_url,
            embedding_model="BAAI/bge-m3@BAAI",
        )
        src1, rev1 = _seed_source(ctx, a, purpose="guest_terms")
        aid1, ts1 = _seed_sync_approval(
            ctx, a, source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        src2, rev2 = _seed_source(ctx, a, purpose="guest_terms")
        aid2, ts2 = _seed_sync_approval(
            ctx, a, source_id=src2, revision=rev2, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        src3, rev3 = _seed_source(ctx, a, purpose="guest_terms")
        aid3, ts3 = _seed_sync_approval(
            ctx, a, source_id=src3, revision=rev3, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
        )
        cfg = _bound_cfg(inst, cred, base_url=base_url)

    def _kw(src: str, rev: int, aid: str, ts) -> dict:
        return dict(
            source_id=src, revision=rev, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible",
            document_payload=payload, approval_id=aid, approved_at=ts,
            effective_from=EFF_FROM, effective_until=EFF_UNTIL,
        )

    # 1. 官方 COMPLETED → provenance 複核 → INDEXED → FOUND（1 citation）
    doc1 = f"doc-v11-1-{suffix}"
    op1 = ragflow_sync.build_sync_operation_key(
        tenant_id=a["store"], source_id=src1, revision=rev1, instance_id=inst, dataset_id=ds
    )
    remote_name1 = ragflow_sync.build_remote_document_name(payload.document_name, op1)
    sync1 = ragflow_sync.sync_source_document(
        session, scope_a,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred, base_url=base_url),
            transport=_FakeSyncTransport([_sync_ok([{"id": doc1}]), _sync_ok({}), _sync_ok({})]),
        ),
        **_kw(src1, rev1, aid1, ts1),
    )
    assert (sync1["status"], sync1["parse_state"], sync1["index_state"]) == ("SUCCEEDED", "SCHEDULED", "PENDING")

    rec1_ok = ragflow_sync.reconcile_document_index(
        session, scope_a, require_index_change=False, source_id=src1, revision=rev1,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred, base_url=base_url),
            transport=_FakeSyncTransport([
                _sync_ok({"docs": [_remote_doc(a["store"], doc1, ds, src1, rev1, payload, instance_id=inst, ingestion_status="COMPLETED")]})
            ]),
        ),
    )
    assert (rec1_ok["status"], rec1_ok["parse_state"], rec1_ok["index_state"]) == ("SUCCEEDED", "DONE", "INDEXED")

    with session.command(scope_a) as ctx:
        found = ragflow_sync.knowledge_search(
            ctx,
            channel="LINE", purpose="POLICY", visibility="traveler_visible",
            service_id="room-deluxe", language="zh-TW", query="政策",
            config=cfg,
            transport=_FakeRetrievalTransport([
                _ret_ok([{
                    "id": "c-v11-1",
                    "content": "官方 v1.1.0 COMPLETED 可檢索。",
                    "document_id": doc1,
                    "document_keyword": remote_name1,
                    "dataset_id": ds,
                    "similarity": 0.91,
                }])
            ]),
        )
        assert found.status == "FOUND"
        assert len(found.verified_citations) == 1

    # reconcile_document_index 遇官方 FAILED / STOPPED 同步回寫 parse_state='FAILED'
    for bad_status, exp_idx in (("FAILED", "FAILED"), ("STOPPED", "LAGGING")):
        rec_bad = ragflow_sync.reconcile_document_index(
            session, scope_a, require_index_change=False, source_id=src1, revision=rev1,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred, base_url=base_url),
                transport=_FakeSyncTransport([
                    _sync_ok({"docs": [_remote_doc(a["store"], doc1, ds, src1, rev1, payload, instance_id=inst, ingestion_status=bad_status)]})
                ]),
            ),
        )
        assert (rec_bad["status"], rec_bad["index_state"], rec_bad["parse_state"]) == ("SUCCEEDED", exp_idx, "FAILED")

    # 2. RECONCILE_PARSE：STOPPING → UNKNOWN（不重送）→ STOPPED → FAILED → 重試成功；UNKNOWN 維持 UNKNOWN
    doc2 = f"doc-v11-2-{suffix}"
    tr2 = _FakeSyncTransport([
        _sync_ok([{"id": doc2}]),
        _sync_ok({}),
        SyncHttpResponse(504, b""),
        _sync_ok({"docs": [_remote_doc(a["store"], doc2, ds, src2, rev2, payload, instance_id=inst, ingestion_status="MYSTERY")]}),
        _sync_ok({"docs": [_remote_doc(a["store"], doc2, ds, src2, rev2, payload, instance_id=inst, ingestion_status="STOPPING")]}),
        _sync_ok({"docs": [_remote_doc(a["store"], doc2, ds, src2, rev2, payload, instance_id=inst, ingestion_status="STOPPED")]}),
        _sync_ok({}),
    ])
    ing2 = RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred, base_url=base_url), transport=tr2)
    r2_init = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing2, **_kw(src2, rev2, aid2, ts2))
    assert (r2_init["status"], r2_init["parse_state"]) == ("UNKNOWN", "UNKNOWN")
    r2_unk = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing2, **_kw(src2, rev2, aid2, ts2))
    assert (r2_unk["status"], r2_unk["reason"], r2_unk["parse_state"]) == ("UNKNOWN", "PARSE_STATUS_UNCONFIRMED", "UNKNOWN")
    r2_stopping = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing2, **_kw(src2, rev2, aid2, ts2))
    assert (r2_stopping["status"], r2_stopping["reason"], r2_stopping["parse_state"]) == ("UNKNOWN", "PARSE_STOPPING", "UNKNOWN")
    r2_stopped = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing2, **_kw(src2, rev2, aid2, ts2))
    assert (r2_stopped["status"], r2_stopped["reason"], r2_stopped["parse_state"]) == ("FAILED", "REMOTE_PARSE_CANCELLED", "FAILED")
    r2_retry = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing2, **_kw(src2, rev2, aid2, ts2))
    assert (r2_retry["status"], r2_retry["parse_state"], r2_retry["index_state"], r2_retry["parse_attempt"]) == ("SUCCEEDED", "SCHEDULED", "PENDING", 2)

    # 3. RECONCILE_UPLOAD 遇 STOPPING：寫入 parse_state='UNKNOWN' 且 parse_attempt=1 通過 PG16 CHECK，後續經 STOPPED → 重試 → COMPLETED → INDEXED
    doc3 = f"doc-v11-3-{suffix}"
    tr3 = _FakeSyncTransport([
        TimeoutError("upload lost"),
        _sync_ok({"docs": [_remote_doc(a["store"], doc3, ds, src3, rev3, payload, instance_id=inst, ingestion_status="STOPPING")]}),
        _sync_ok({}),
        _sync_ok({"docs": [_remote_doc(a["store"], doc3, ds, src3, rev3, payload, instance_id=inst, ingestion_status="STOPPED")]}),
        _sync_ok({}),
        _sync_ok({"docs": [_remote_doc(a["store"], doc3, ds, src3, rev3, payload, instance_id=inst, ingestion_status="COMPLETED")]}),
    ])
    ing3 = RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred, base_url=base_url), transport=tr3)
    r3_u = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing3, **_kw(src3, rev3, aid3, ts3))
    assert (r3_u["status"], r3_u["upload_state"]) == ("UNKNOWN", "UNKNOWN")
    r3_stopping = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing3, **_kw(src3, rev3, aid3, ts3))
    assert (r3_stopping["status"], r3_stopping["reason"], r3_stopping["upload_state"], r3_stopping["parse_state"], r3_stopping["parse_attempt"], r3_stopping["index_state"]) == (
        "UNKNOWN", "PARSE_STOPPING", "UPLOADED", "UNKNOWN", 1, "LAGGING"
    )
    with session.command(scope_a) as ctx:
        db_row = ctx.conn.execute(
            "SELECT upload_state, parse_state, parse_attempt, index_state FROM ragflow_document_sync WHERE tenant_id = %s AND source_id = %s AND revision = %s",
            (a["store"], src3, rev3),
        ).fetchone()
    assert db_row == ("UPLOADED", "UNKNOWN", 1, "LAGGING")
    r3_stopped = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing3, **_kw(src3, rev3, aid3, ts3))
    assert (r3_stopped["status"], r3_stopped["parse_state"]) == ("FAILED", "FAILED")
    r3_retry = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing3, **_kw(src3, rev3, aid3, ts3))
    assert (r3_retry["status"], r3_retry["parse_state"], r3_retry["parse_attempt"]) == ("SUCCEEDED", "SCHEDULED", 2)
    r3_done = ragflow_sync.reconcile_document_index(session, scope_a, require_index_change=False, source_id=src3, revision=rev3, ingestion_connector=ing3)
    assert (r3_done["status"], r3_done["parse_state"], r3_done["index_state"]) == ("SUCCEEDED", "DONE", "INDEXED")


def test_consecutive_reconcile_uncertain_blocks_stale_failed_and_enforces_check_379(
    stores, conn, app_database_url
):
    """PG16 驗證 80a2c534 P1：連續對帳 STOPPING/UNKNOWN/UNSTART 清除舊 FAILED、符合 install.sql:379 CHECK 並圍欄併發 RECONCILE_PARSE。"""
    session, a, _, _ = stores
    suffix = uuid4().hex[:8]
    inst = f"inst-seq-{suffix}"
    ds = f"ds-seq-{suffix}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    base_url = "http://ragflow.internal:9380"
    content = b"consecutive reconcile uncertain status guard"
    payload = DocumentPayload(
        document_name="seq_guard.txt",
        source_uri=f"gs://travel-ci/{suffix}/seq_guard.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    scope_a = session.switch(a["store"])
    with session.command(scope_a) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url=base_url,
            embedding_model="BAAI/bge-m3@BAAI",
        )
        sources: list[tuple[str, int, str, object]] = []
        for _ in range(4):
            src, rev = _seed_source(ctx, a, purpose="guest_terms")
            aid, ts = _seed_sync_approval(
                ctx, a, source_id=src, revision=rev, instance_id=inst, dataset_id=ds,
                channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
                source_context_purpose="guest_terms", visibility="traveler_visible", payload=payload,
            )
            sources.append((src, rev, aid, ts))

    def _kw(src: str, rev: int, aid: str, ts, *, trigger_parse: bool = True) -> dict:
        return dict(
            source_id=src, revision=rev, instance_id=inst, dataset_id=ds,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible",
            document_payload=payload, approval_id=aid, approved_at=ts,
            effective_from=EFF_FROM, effective_until=EFF_UNTIL, trigger_parse=trigger_parse,
        )

    def _seq(tr: _FakeSyncTransport) -> list[tuple[str, str]]:
        return [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests]

    # 1. trigger_parse=True -> FAILED -> STOPPING / MYSTERY -> parse_state='UNKNOWN'，下次 sync 只送 GET，轉 STOPPED 後才重送 POST /chunks
    for idx, uncertain_status, exp_idx in ((0, "STOPPING", "LAGGING"), (1, "MYSTERY", "LAGGING")):
        src, rev, aid, ts = sources[idx]
        doc_id = f"doc-seq-{uncertain_status.lower()}-{suffix}"
        init_ing = RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred, base_url=base_url),
            transport=_FakeSyncTransport([_sync_ok([{"id": doc_id}]), _sync_ok({}), _sync_ok({})]),
        )
        init = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=init_ing, **_kw(src, rev, aid, ts))
        assert (init["status"], init["parse_state"], init["parse_attempt"]) == ("SUCCEEDED", "SCHEDULED", 1)

        rec_fail = ragflow_sync.reconcile_document_index(
            session, scope_a, require_index_change=False, source_id=src, revision=rev,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred, base_url=base_url),
                transport=_FakeSyncTransport([
                    _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, src, rev, payload, instance_id=inst, ingestion_status="FAILED")]})
                ]),
            ),
        )
        assert (rec_fail["index_state"], rec_fail["parse_state"], rec_fail["parse_attempt"]) == ("FAILED", "FAILED", 1)

        rec_unc = ragflow_sync.reconcile_document_index(
            session, scope_a, require_index_change=False, source_id=src, revision=rev,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred, base_url=base_url),
                transport=_FakeSyncTransport([
                    _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, src, rev, payload, instance_id=inst, ingestion_status=uncertain_status)]})
                ]),
            ),
        )
        assert (rec_unc["index_state"], rec_unc["parse_state"], rec_unc["parse_attempt"]) == (exp_idx, "UNKNOWN", 1)

        tr_next = _FakeSyncTransport([
            _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, src, rev, payload, instance_id=inst, ingestion_status=uncertain_status)]}),
            _sync_ok({"docs": [_remote_doc(a["store"], doc_id, ds, src, rev, payload, instance_id=inst, ingestion_status="STOPPED")]}),
            _sync_ok({}),
        ])
        ing_next = RagflowIngestionConnector(_boundary(a["store"], inst, ds, cred, base_url=base_url), transport=tr_next)
        r_unk = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing_next, **_kw(src, rev, aid, ts))
        assert (r_unk["status"], r_unk["parse_state"], r_unk["parse_attempt"]) == ("UNKNOWN", "UNKNOWN", 1)
        assert _seq(tr_next) == [("GET", "documents")]
        r_stop = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing_next, **_kw(src, rev, aid, ts))
        assert (r_stop["status"], r_stop["parse_state"], r_stop["parse_attempt"]) == ("FAILED", "FAILED", 1)
        r_retry = ragflow_sync.sync_source_document(session, scope_a, ingestion_connector=ing_next, **_kw(src, rev, aid, ts))
        assert (r_retry["status"], r_retry["parse_state"], r_retry["parse_attempt"]) == ("SUCCEEDED", "SCHEDULED", 2)
        assert _seq(tr_next) == [("GET", "documents"), ("GET", "documents"), ("POST", "chunks")]

    # 2. install.sql:379：trigger_parse=False (parse_attempt=0) -> FAILED (0) -> STOPPING 原子寫入 UNKNOWN / parse_attempt=1
    src2, rev2, aid2, ts2 = sources[2]
    doc2 = f"doc-seq-f0-{suffix}"
    ragflow_sync.sync_source_document(
        session, scope_a,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred, base_url=base_url),
            transport=_FakeSyncTransport([_sync_ok([{"id": doc2}]), _sync_ok({})]),
        ),
        **_kw(src2, rev2, aid2, ts2, trigger_parse=False),
    )
    rf0 = ragflow_sync.reconcile_document_index(
        session, scope_a, require_index_change=False, source_id=src2, revision=rev2,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred, base_url=base_url),
            transport=_FakeSyncTransport([
                _sync_ok({"docs": [_remote_doc(a["store"], doc2, ds, src2, rev2, payload, instance_id=inst, ingestion_status="FAILED")]})
            ]),
        ),
    )
    assert (rf0["parse_state"], rf0["parse_attempt"]) == ("FAILED", 0)
    rs0 = ragflow_sync.reconcile_document_index(
        session, scope_a, require_index_change=False, source_id=src2, revision=rev2,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred, base_url=base_url),
            transport=_FakeSyncTransport([
                _sync_ok({"docs": [_remote_doc(a["store"], doc2, ds, src2, rev2, payload, instance_id=inst, ingestion_status="STOPPING")]})
            ]),
        ),
    )
    assert (rs0["parse_state"], rs0["parse_attempt"]) == ("UNKNOWN", 1)
    with session.command(scope_a) as ctx:
        row0 = ctx.conn.execute(
            "SELECT parse_state, parse_attempt FROM ragflow_document_sync WHERE tenant_id = %s AND source_id = %s AND revision = %s",
            (a["store"], src2, rev2),
        ).fetchone()
    assert row0 == ("UNKNOWN", 1)

    # 3. 雙 PG 連線：同一 parse_attempt=1 下過時 RECONCILE_PARSE(FAILED) 不可覆寫較新 reconcile_document_index(STOPPING->UNKNOWN)
    src3, rev3, aid3, ts3 = sources[3]
    doc3 = f"doc-seq-rp-fence-{suffix}"
    ragflow_sync.sync_source_document(
        session, scope_a,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred, base_url=base_url),
            transport=_FakeSyncTransport([_sync_ok([{"id": doc3}]), _sync_ok({}), _sync_ok({})]),
        ),
        **_kw(src3, rev3, aid3, ts3),
    )
    ragflow_sync.reconcile_document_index(
        session, scope_a, require_index_change=False, source_id=src3, revision=rev3,
        ingestion_connector=RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred, base_url=base_url),
            transport=_FakeSyncTransport([SyncHttpResponse(504, b"")]),
        ),
    )
    with repo_db.connect(app_database_url) as conn2:
        session2 = StoreSession(conn2, organization_id=session.org, actor_id=session.actor)
        scope2 = session2.switch(a["store"])
        r_holder: dict[str, dict] = {}

        class _InterleaveStoppingTransport:
            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                assert req.method == "GET"
                assert conn.info.transaction_status == TransactionStatus.IDLE
                r_holder["R"] = ragflow_sync.reconcile_document_index(
                    session2, scope2, require_index_change=False, source_id=src3, revision=rev3,
                    ingestion_connector=RagflowIngestionConnector(
                        _boundary(a["store"], inst, ds, cred, base_url=base_url),
                        transport=_FakeSyncTransport([
                            _sync_ok({"docs": [_remote_doc(a["store"], doc3, ds, src3, rev3, payload, instance_id=inst, ingestion_status="STOPPING")]})
                        ]),
                    ),
                )
                return _sync_ok({"docs": [_remote_doc(a["store"], doc3, ds, src3, rev3, payload, instance_id=inst, ingestion_status="FAILED")]})

        stale_rp = ragflow_sync.sync_source_document(
            session, scope_a,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred, base_url=base_url),
                transport=_InterleaveStoppingTransport(),
            ),
            **_kw(src3, rev3, aid3, ts3),
        )
        assert (r_holder["R"]["index_state"], r_holder["R"]["parse_state"], r_holder["R"]["parse_attempt"]) == ("LAGGING", "UNKNOWN", 1)
        assert (stale_rp["status"], stale_rp["reason"], stale_rp["parse_state"], stale_rp["parse_attempt"]) == ("UNKNOWN", "STALE_RESULT_IGNORED", "UNKNOWN", 1)
        with session2.command(scope2) as ctx2:
            row3 = ctx2.conn.execute(
                "SELECT parse_state, parse_attempt FROM ragflow_document_sync WHERE tenant_id = %s AND source_id = %s AND revision = %s",
                (a["store"], src3, rev3),
            ).fetchone()
        assert row3 == ("UNKNOWN", 1)


# --- 還原舊備份後對帳已撤回文件，以及清除已被取代的舊版 ---


class _FakeEngine:
    """保存文件狀態的假引擎。查無檔名時比照 v1.1.0 回 ``code`` 102，而不是空清單。"""

    def __init__(self, *docs: dict, before_send=lambda request: None):
        self.docs = {doc["id"]: doc for doc in docs}
        self.before_send = before_send
        self.failures: dict[str, SyncHttpResponse | Exception] = {}
        self.delete_fails_silently = False
        self.calls: list[str] = []

    def send(self, request: SyncHttpRequest) -> SyncHttpResponse:
        self.calls.append(request.method)
        self.before_send(request)
        failure = self.failures.get(request.method)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        if request.method == "GET":
            [(field, [value])] = parse_qs(urlsplit(request.url).query).items()
            docs = [doc for doc in self.docs.values() if doc[field] == value]
            return _sync_ok({"docs": docs}) if docs else _sync_absent(value)
        if request.method == "PATCH":
            self.docs[request.url.rsplit("/", 1)[1]]["status"] = "0"
            return _sync_ok({})
        # v1.1.0 逐筆刪除失敗時只記錄並略過，仍回 ``code`` 0，僅 ``deleted`` 筆數不同。
        ids = [] if self.delete_fails_silently else json.loads(request.body)["ids"]
        return _sync_ok({"deleted": sum(self.docs.pop(doc_id, None) is not None for doc_id in ids)})


def _register(session, store) -> SimpleNamespace:
    suffix = uuid4().hex[:8]
    env = SimpleNamespace(session=session, store=store, scope=session.switch(store["store"]), inst=f"inst-{suffix}",
                          ds=f"ds-{suffix}", cred=f"projects/ci/secrets/{suffix}/versions/1")
    with session.command(env.scope) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx, instance_id=env.inst, dataset_id=env.ds, isolation_mode="DEDICATED_DATASET",
            credential_ref=env.cred, base_url=f"http://ragflow-{suffix}.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
    env.url = f"http://ragflow-{suffix}.internal:9380"
    return env


def _env_connector(env, transport) -> RagflowIngestionConnector:
    return RagflowIngestionConnector(
        _boundary(env.store["store"], env.inst, env.ds, env.cred, base_url=env.url), transport=transport)


def _submit(env, content: bytes, transport, *, doc_id: str, source_id: str | None = None,
            expected_revision: int = 0) -> SimpleNamespace:
    """以正式流程登記、核准並同步一個版本一次，回傳識別與引擎端應有的文件。"""
    payload = DocumentPayload(
        document_name="policy.txt", source_uri="gs://travel-ci/a/policy.txt",
        source_hash=sha256(content).hexdigest(), mode="local", content_bytes=content,
    )
    scope_kw = dict(instance_id=env.inst, dataset_id=env.ds, channel="LINE", service_id="room-deluxe",
                    language="zh-TW", purpose="POLICY", source_context_purpose="guest_terms",
                    visibility="traveler_visible")
    source_revision = f"rev-{expected_revision + 1}"
    with env.session.command(env.scope) as ctx:
        source_id, revision = _seed_source(
            ctx, env.store, source_id=source_id, expected_revision=expected_revision, source_revision=source_revision)
        approval_id, approved_at = _seed_sync_approval(
            ctx, env.store, source_id=source_id, revision=revision, payload=payload, **scope_kw)
    ragflow_sync.sync_source_document(
        env.session, env.scope, source_id=source_id, revision=revision, document_payload=payload,
        approval_id=approval_id, approved_at=approved_at, effective_from=EFF_FROM, effective_until=EFF_UNTIL,
        ingestion_connector=_env_connector(env, transport), **scope_kw,
    )
    remote = _remote_doc(env.store["store"], doc_id, env.ds, source_id, revision, payload, instance_id=env.inst,
                         source_revision=source_revision)
    return SimpleNamespace(source_id=source_id, revision=revision, doc_id=doc_id, remote=remote)


def _publish(env, content: bytes, *, source_id: str | None = None, expected_revision: int = 0) -> SimpleNamespace:
    """以正式流程同步並索引一個版本，回傳識別與引擎端文件。"""
    doc_id = f"doc-{uuid4().hex[:8]}"
    doc = _submit(
        env, content, _FakeSyncTransport([_sync_ok([{"id": doc_id}]), _sync_ok({"id": doc_id}), _sync_ok({})]),
        doc_id=doc_id, source_id=source_id, expected_revision=expected_revision)
    indexed = ragflow_sync.reconcile_document_index(
        env.session, env.scope, require_index_change=False, source_id=doc.source_id, revision=doc.revision,
        ingestion_connector=_env_connector(env, _FakeSyncTransport([_sync_ok({"docs": [doc.remote]})])),
    )
    assert indexed["index_state"] == "INDEXED"
    return doc


def _env_search(env, *documents: SimpleNamespace):
    """引擎回傳指定文件的片段時，正式查詢入口實際引用的結果。"""
    chunks = [{"id": f"chunk-{doc.doc_id}", "content": "入住時間 15:00。", "document_id": doc.doc_id,
               "document_keyword": doc.remote["name"], "dataset_id": env.ds, "similarity": 0.9} for doc in documents]
    with env.session.command(env.scope) as ctx:
        return ragflow_sync.knowledge_search(
            ctx, channel="LINE", purpose="POLICY", visibility="traveler_visible", query="幾點入住",
            config=_bound_cfg(env.inst, env.cred, env.url), transport=_FakeRetrievalTransport([_ret_ok(chunks)]),
        )


def _sync_row(env, doc):
    with env.session.command(env.scope) as ctx:
        return ctx.conn.execute(
            """SELECT index_state, revoked_at IS NOT NULL, deleted_at IS NOT NULL, delete_receipt
               FROM ragflow_document_sync WHERE tenant_id = %s AND source_id = %s AND revision = %s""",
            (env.store["store"], doc.source_id, doc.revision),
        ).fetchone()


def _withdrawn_document(env) -> SimpleNamespace:
    doc = _publish(env, b"policy withdrawn after backup")
    result = ragflow_sync.withdraw_source_document(
        env.session, env.scope, require_index_change=False, source_id=doc.source_id, revision=doc.revision, purpose="guest_terms",
        reason="停止適用", ingestion_connector=_env_connector(env, _FakeEngine(dict(doc.remote))),
    )
    assert result["index_state"] == "DELETED"
    return doc


def _reconcile_deleted(env, doc, transport, *, session=None, scope=None) -> dict:
    return ragflow_sync.reconcile_deleted_document(
        session or env.session, scope or env.scope, source_id=doc.source_id, revision=doc.revision,
        ingestion_connector=_env_connector(env, transport),
    )


def test_restored_document_is_cleared_after_partial_failure_and_audited(stores, conn, admin_database_url):
    session, a, _, _ = stores
    env = _register(session, a)
    doc = _withdrawn_document(env)

    def blocked(_request) -> None:
        assert conn.info.transaction_status == TransactionStatus.IDLE
        assert _sync_row(env, doc)[1] is True
        search = _env_search(env, doc)
        assert (search.status, len(search.verified_citations)) == ("NO_ANSWER", 0)

    engine = _FakeEngine(dict(doc.remote), before_send=blocked)

    # 缺口重現：重試刪除不查引擎就回報已刪除。
    missed = ragflow_sync.retry_pending_delete(
        session, env.scope, source_id=doc.source_id, revision=doc.revision, ingestion_connector=_env_connector(env, engine))
    assert missed["deleted"] is True and engine.calls == [] and list(engine.docs) == [doc.doc_id]

    before = _sync_row(env, doc)
    engine.failures["GET"] = TimeoutError()
    unconfirmed = _reconcile_deleted(env, doc, engine)
    assert (unconfirmed["engine_cleared"], unconfirmed["retryable"]) == (False, True)
    assert _sync_row(env, doc) == before

    engine.failures = {"DELETE": SyncHttpResponse(503, b"")}
    failed = _reconcile_deleted(env, doc, engine)
    assert (failed["index_state"], failed["engine_cleared"], failed["retryable"]) == ("WITHDRAW_PENDING", False, True)
    assert _sync_row(env, doc)[:3] == ("WITHDRAW_PENDING", True, False)

    engine.failures = {}
    retried = ragflow_sync.retry_pending_delete(
        session, env.scope, source_id=doc.source_id, revision=doc.revision, ingestion_connector=_env_connector(env, engine))
    assert retried["deleted"] is True and engine.docs == {}
    settled = _sync_row(env, doc)
    assert settled[:3] == ("DELETED", True, True)

    engine.calls.clear()
    repeats = [_reconcile_deleted(env, doc, engine) for _ in range(2)]
    assert repeats[0] == repeats[1]
    assert (repeats[0]["engine_cleared"], repeats[0]["resurfaced"]) == (True, False)
    assert engine.calls == ["GET", "GET"] and _sync_row(env, doc) == settled

    # 一次完成：重現後停用並刪除。
    restored = _FakeEngine(dict(doc.remote), before_send=blocked)
    cleared = _reconcile_deleted(env, doc, restored)
    assert (cleared["resurfaced"], cleared["engine_cleared"], cleared["index_state"]) == (True, True, "DELETED")
    assert restored.calls == ["GET", "PATCH", "DELETE", "GET"] and restored.docs == {}

    with psycopg.connect(admin_database_url) as admin:
        audits = admin.execute(
            """SELECT action, detail->>'reason' FROM scope_event
               WHERE tenant_id = %s AND subject = %s AND action LIKE 'RAGFLOW_DOC_DELETED_RECONCILE%%'""",
            (a["store"], doc.source_id),
        ).fetchall()
    reasons = sorted(reason for action, reason in audits if action == "RAGFLOW_DOC_DELETED_RECONCILE")
    assert reasons == sorted(["RECONCILE_LIST_TIMEOUT", *["REMOTE_DOCUMENT_RESURFACED"] * 2, *["REMOTE_DOCUMENT_ABSENT"] * 2])
    assert sum(action.endswith("_PREPARE") for action, _ in audits) == 5


def test_delete_reported_success_without_removal_stays_pending_until_cleared(stores):
    session, a, _, _ = stores
    env = _register(session, a)
    doc = _withdrawn_document(env)
    engine = _FakeEngine(dict(doc.remote))

    # 引擎回 code 0、deleted 0：文件仍在，紀錄必須留在待刪除。首次停用逾時後重跑也一樣。
    engine.failures = {"PATCH": TimeoutError()}
    assert _reconcile_deleted(env, doc, engine)["index_state"] == "WITHDRAW_PENDING"
    engine.failures = {}
    engine.delete_fails_silently = True
    for _ in range(2):
        kept = _reconcile_deleted(env, doc, engine)
        assert (kept["engine_cleared"], kept["retryable"], kept["reason"]) == (False, True, "REMOTE_DOCUMENT_STILL_PRESENT")
        assert list(engine.docs) == [doc.doc_id]
        assert _sync_row(env, doc)[:3] == ("WITHDRAW_PENDING", True, False)
    search = _env_search(env, doc)
    assert (search.status, len(search.verified_citations)) == ("NO_ANSWER", 0)

    engine.delete_fails_silently = False
    retried = ragflow_sync.retry_pending_delete(
        session, env.scope, source_id=doc.source_id, revision=doc.revision, ingestion_connector=_env_connector(env, engine))
    assert (retried["deleted"], retried["reason"], engine.docs) == (True, "OK", {})
    assert _sync_row(env, doc)[:3] == ("DELETED", True, True)

    # 剛重現的文件首次對帳就遇到同樣情況。
    resurfaced = _FakeEngine(dict(doc.remote))
    resurfaced.delete_fails_silently = True
    kept = _reconcile_deleted(env, doc, resurfaced)
    assert (kept["resurfaced"], kept["engine_cleared"], kept["index_state"]) == (True, False, "WITHDRAW_PENDING")
    assert _sync_row(env, doc)[:3] == ("WITHDRAW_PENDING", True, False)
    resurfaced.delete_fails_silently = False
    assert _reconcile_deleted(env, doc, resurfaced)["engine_cleared"] is True
    assert resurfaced.docs == {} and _sync_row(env, doc)[:3] == ("DELETED", True, True)


def test_deleted_reconcile_denies_other_tenant_and_non_manager(stores, app_database_url):
    session, a, b, login = stores
    env = _register(session, a)
    doc = _withdrawn_document(env)
    env_b = _register(session, b)
    engine = _FakeEngine(dict(doc.remote))

    # 其他租戶即使帶著自己合法的連接器，也看不到這筆紀錄；借用原租戶連接器同樣被拒。
    scope_b = session.switch(b["store"])
    for connector_env in (env_b, env):
        with pytest.raises(PermissionError):
            ragflow_sync.reconcile_deleted_document(
                session, scope_b, source_id=doc.source_id, revision=doc.revision,
                ingestion_connector=_env_connector(connector_env, engine))

    env.scope = session.switch(a["store"])
    actor = uuid4()
    with session.command(env.scope) as ctx:
        change_member(ctx, actor, login=login, role="OPERATOR")
    with repo_db.connect(app_database_url) as conn2:
        operator = StoreSession(conn2, organization_id=session.org, actor_id=actor)
        with pytest.raises(PermissionError):
            _reconcile_deleted(env, doc, engine, session=operator, scope=operator.switch(a["store"]))
    assert engine.calls == []

    # 引擎清單中屬於其他租戶或其他 dataset 的文件一律不刪除。
    foreign_meta = {**doc.remote, "meta_fields": {**doc.remote["meta_fields"], "operation_key": "ragflow-sync:other"}}
    for remote in (foreign_meta, {**doc.remote, "dataset_id": env_b.ds}):
        foreign = _FakeEngine(remote)
        result = _reconcile_deleted(env, doc, foreign)
        assert (result["engine_cleared"], result["reason"]) == (False, "REMOTE_DOCUMENT_OWNERSHIP_MISMATCH")
        assert foreign.calls == ["GET"] and len(foreign.docs) == 1
    assert _sync_row(env, doc)[0] == "DELETED"


def test_concurrent_deleted_reconcile_keeps_newer_result(stores, app_database_url):
    session, a, _, _ = stores
    env = _register(session, a)
    doc = _withdrawn_document(env)
    inner: dict = {}
    with repo_db.connect(app_database_url) as conn2:
        session2 = StoreSession(conn2, organization_id=session.org, actor_id=session.actor)
        scope2 = session2.switch(a["store"])

        def other_run_finishes(_request) -> None:
            inner["result"] = _reconcile_deleted(env, doc, _FakeEngine(dict(doc.remote)), session=session2, scope=scope2)
            inner["row"] = _sync_row(env, doc)

        outer_engine = _FakeEngine(dict(doc.remote), before_send=other_run_finishes)
        outer = _reconcile_deleted(env, doc, outer_engine)
    assert inner["result"]["engine_cleared"] is True
    assert (outer["reason"], outer["engine_cleared"], outer["retryable"]) == ("STALE_RECONCILE_RESULT_IGNORED", False, True)
    assert outer_engine.calls == ["GET"]
    assert _sync_row(env, doc) == inner["row"]


def test_superseded_version_cleanup_keeps_current_version_searchable(stores):
    session, a, _, _ = stores
    env = _register(session, a)
    old = _publish(env, b"check-in 15:00")
    current = _publish(env, b"check-in 16:00", source_id=old.source_id, expected_revision=old.revision)
    engine = _FakeEngine(dict(old.remote), dict(current.remote))

    removed = ragflow_sync.withdraw_source_document(
        session, env.scope, require_index_change=False, source_id=old.source_id, revision=old.revision, purpose="guest_terms",
        reason="已由新版取代", ingestion_connector=_env_connector(env, engine), withdraw_governance=False,
    )
    assert removed["index_state"] == "DELETED"
    assert list(engine.docs) == [current.doc_id]
    assert _sync_row(env, current)[:2] == ("INDEXED", False)

    found = _env_search(env, current)
    assert found.status == "FOUND"
    assert [item.revision for item in found.verified_citations] == [current.revision]


# --- 上傳未取得文件識別時的撤回與重試 ---


def _withdraw(env, doc, transport) -> dict:
    return ragflow_sync.withdraw_source_document(
        env.session, env.scope, require_index_change=False, source_id=doc.source_id, revision=doc.revision, purpose="guest_terms",
        reason="停止適用", ingestion_connector=_env_connector(env, transport))


def _retry_delete(env, doc, transport) -> dict:
    return ragflow_sync.retry_pending_delete(
        env.session, env.scope, source_id=doc.source_id, revision=doc.revision,
        ingestion_connector=_env_connector(env, transport))


def _upload_columns(env, doc) -> tuple:
    with env.session.command(env.scope) as ctx:
        return ctx.conn.execute(
            """SELECT upload_state, ragflow_document_id, revoked_at, deleted_at FROM ragflow_document_sync
               WHERE tenant_id = %s AND source_id = %s AND revision = %s""",
            (env.store["store"], doc.source_id, doc.revision),
        ).fetchone()


def _delete_audits(admin_database_url, env, doc) -> list[tuple]:
    with psycopg.connect(admin_database_url) as admin:
        return admin.execute(
            """SELECT action, detail->>'index_state', detail->>'reason' FROM scope_event
               WHERE tenant_id = %s AND subject = %s
                 AND action IN ('RAGFLOW_DOC_WITHDRAW', 'RAGFLOW_DOC_DELETE_RETRY')
               ORDER BY action DESC""",
            (env.store["store"], doc.source_id),
        ).fetchall()


@pytest.mark.parametrize("previously_stuck", [False, True])
def test_rejected_upload_closes_when_engine_reports_name_absent(stores, conn, admin_database_url, previously_stuck):
    session, a, _, _ = stores
    env = _register(session, a)
    rejected = SyncHttpResponse(200, json.dumps({"code": 102, "message": "file type not supported"}).encode("utf-8"))
    doc = _submit(env, b"rejected policy", _FakeSyncTransport([rejected]), doc_id="doc-never-accepted")
    assert _upload_columns(env, doc) == ("FAILED", None, None, None)

    expected_audits = []
    if previously_stuck:
        # 首次查詢未確認，紀錄先留在待刪除，再由重試入口收斂。
        kept = _withdraw(env, doc, _FakeSyncTransport([TimeoutError()]))
        assert (kept["index_state"], kept["retryable"]) == ("WITHDRAW_PENDING", True)
        assert _sync_row(env, doc) == ("WITHDRAW_PENDING", True, False, "RECONCILE_LIST_TIMEOUT")
        expected_audits.append(("RAGFLOW_DOC_WITHDRAW", "WITHDRAW_PENDING", "RECONCILE_LIST_TIMEOUT"))
    revoked_before = _upload_columns(env, doc)[2]

    def blocked(_request) -> None:
        assert conn.info.transaction_status == TransactionStatus.IDLE
        assert _sync_row(env, doc)[:3] == ("WITHDRAW_PENDING", True, False)
        assert _env_search(env, doc).verified_citations == ()

    engine = _FakeEngine(before_send=blocked)
    result = (_retry_delete if previously_stuck else _withdraw)(env, doc, engine)
    assert (result["index_state"], result["deleted"], result["retryable"], result["reason"]) == (
        "DELETED", True, False, "UPLOAD_NEVER_ACCEPTED_CONFIRMED")
    assert engine.calls == ["GET"]
    assert _sync_row(env, doc) == ("DELETED", True, True, "UPLOAD_NEVER_ACCEPTED_CONFIRMED")
    settled = _upload_columns(env, doc)
    assert settled[:2] == ("FAILED", None)
    if previously_stuck:
        assert settled[2] == revoked_before
    expected_audits.append(("RAGFLOW_DOC_DELETE_RETRY" if previously_stuck else "RAGFLOW_DOC_WITHDRAW",
                            "DELETED", "UPLOAD_NEVER_ACCEPTED_CONFIRMED"))
    assert _delete_audits(admin_database_url, env, doc) == expected_audits
    search = _env_search(env, doc)
    assert (search.status, len(search.verified_citations)) == ("NO_ANSWER", 0)

    # 再次執行不送出任何請求，也不改動結案紀錄。
    assert _retry_delete(env, doc, engine)["deleted"] is True
    assert engine.calls == ["GET"] and _upload_columns(env, doc) == settled


def test_unconfirmed_upload_stays_pending_when_engine_reports_name_absent(stores, admin_database_url):
    session, a, _, _ = stores
    env = _register(session, a)
    doc = _submit(env, b"policy with lost response", _FakeSyncTransport([TimeoutError()]), doc_id="doc-late")
    engine = _FakeEngine()
    for attempt in (_withdraw, _retry_delete):
        kept = attempt(env, doc, engine)
        assert (kept["index_state"], kept["deleted"], kept["retryable"], kept["reason"]) == (
            "WITHDRAW_PENDING", False, True, "REMOTE_DOCUMENT_NOT_CONFIRMED")
        assert _sync_row(env, doc) == ("WITHDRAW_PENDING", True, False, "UNCONFIRMED_REMOTE_DOCUMENT")
        assert _upload_columns(env, doc)[:2] == ("UNKNOWN", None)
    assert engine.calls == ["GET", "GET"]
    assert _delete_audits(admin_database_url, env, doc) == [
        ("RAGFLOW_DOC_WITHDRAW", "WITHDRAW_PENDING", "REMOTE_DOCUMENT_NOT_CONFIRMED"),
        ("RAGFLOW_DOC_DELETE_RETRY", "WITHDRAW_PENDING", "REMOTE_DOCUMENT_NOT_CONFIRMED"),
    ]
    search = _env_search(env, doc)
    assert (search.status, len(search.verified_citations)) == ("NO_ANSWER", 0)

    # 文件稍後出現時，仍須確認歸屬後才刪除並結案。
    late = _FakeEngine(dict(doc.remote))
    assert _retry_delete(env, doc, late)["index_state"] == "DELETED"
    assert late.docs == {} and _upload_columns(env, doc)[:2] == ("UPLOADED", "doc-late")
