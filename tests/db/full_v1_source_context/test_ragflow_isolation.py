"""RAG-ENGINE-01 PostgreSQL 16 租戶隔離、RLS、同步／撤回與 CHECK 約束實測（hosted CI 執行）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import psycopg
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
from db.seeds import full_v1 as seed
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
        if admin.execute("SELECT to_regclass('public.context_fact')").fetchone()[0] is None:
            admin.execute((folder / "install.sql").read_text())
            admin.execute((folder / "uninstall.sql").read_text())
            admin.execute((folder / "install.sql").read_text())
        elif admin.execute("SELECT to_regclass('public.ragflow_document_sync')").fetchone()[0] is None:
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
    def __init__(self, responses: list[SyncHttpResponse]):
        self._responses = list(responses)
        self.requests: list[SyncHttpRequest] = []

    def send(self, request: SyncHttpRequest) -> SyncHttpResponse:
        self.requests.append(request)
        return self._responses.pop(0)


class _FakeRetrievalTransport:
    def __init__(self, responses: list[RagflowHttpResponse]):
        self._responses = list(responses)
        self.requests: list[RagflowHttpRequest] = []

    def send(self, request: RagflowHttpRequest) -> RagflowHttpResponse:
        self.requests.append(request)
        return self._responses.pop(0)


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


def _seed_source(ctx, store_info, *, purpose="guest_terms", confirmed=True, with_consent=True) -> tuple[str, int]:
    source_id = str(uuid4())
    src = dict(
        seed.source(store_info),
        purpose=purpose,
        external_ref=source_id,
        source_revision="rev-1",
        observed_at=(datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(),
    )
    fact = Fact(
        "room-deluxe",
        "LINE",
        "description",
        "入住時間 15:00",
        "入住時間 15:00，退房時間 11:00。",
        EFF_FROM,
        EFF_UNTIL,
    )
    rev = service.record(
        ctx,
        src,
        source_id=source_id,
        expected_revision=0,
        fragment_ref="doc:1",
        confirmed=confirmed,
        kind="DOCUMENT",
        facts=[fact],
    )
    if confirmed and with_consent:
        now = datetime.now(timezone.utc)
        governance.consent(
            ctx,
            source_id,
            purpose,
            revision=rev,
            evidence_ref="synthetic-consent-ref",
            allowed_until=now + timedelta(days=7),
            retain_until=now + timedelta(days=30),
            retention_basis="BUSINESS",
            allow_derivation=True,
        )
    return source_id, rev


def _boundary(tenant_id: str, instance_id: str, dataset_id: str, cred_ref: str) -> TenantInstanceBoundary:
    return TenantInstanceBoundary(
        tenant_id=tenant_id,
        instance_id=instance_id,
        dataset_id=dataset_id,
        base_url="http://ragflow.internal:9380",
        api_key="ci-test-only-placeholder",
        credential_ref=cred_ref,
    )


def test_tenant_dataset_isolation_and_dedicated_instance_boundaries(stores, conn, admin_database_url):
    session, a, b, login = stores
    inst_shared = f"shared-{uuid4().hex[:8]}"
    ds_shared = f"ds-{uuid4().hex[:8]}"
    inst_ded = f"ded-{uuid4().hex[:8]}"
    cred_ded = f"projects/ci/secrets/{uuid4().hex[:8]}/versions/1"

    with session.command(session.switch(a["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst_shared,
            dataset_id=ds_shared,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=f"projects/ci/secrets/shared-{uuid4().hex[:8]}/versions/1",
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

    # 資料庫層 UNIQUE (instance_id, dataset_id) 與 DEDICATED_INSTANCE 局部唯一索引阻擋跨租戶共用
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, %s, 'DEDICATED_DATASET', 'ref-b', 'http://ragflow.internal:9380', 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], inst_shared, ds_shared),
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, %s, 'ds-b-ded', 'DEDICATED_INSTANCE', 'ref-b-2', 'https://ragflow-ded-b.internal', 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], inst_ded),
            )
        with pytest.raises(psycopg.errors.UniqueViolation):
            admin.execute(
                """
                INSERT INTO ragflow_tenant_dataset (
                    tenant_id, instance_id, dataset_id, isolation_mode,
                    credential_ref, base_url, embedding_model
                ) VALUES (%s, 'ded-other', 'ds-b-ded-2', 'DEDICATED_INSTANCE', %s, 'https://ragflow-ded-b.internal', 'BAAI/bge-m3@BAAI')
                """,
                (b["store"], cred_ded),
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


def test_sync_reconcile_and_cross_tenant_zero_leak_retrieval(stores):
    session, a, b, _ = stores
    inst = f"inst-{uuid4().hex[:8]}"
    ds_a = f"ds-a-{uuid4().hex[:8]}"
    cred_a = f"projects/ci/secrets/{ds_a}/versions/1"
    cfg = RagflowConfig(
        base_url="http://ragflow.internal:9380",
        api_key_provider=lambda: "ci-test-only-placeholder",
    )
    content = b"check-in starts at 15:00"
    payload = DocumentPayload(
        document_name="checkin.txt",
        source_uri="gs://travel-ci/a/checkin.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    with session.command(session.switch(a["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds_a,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred_a,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        source_id, rev = _seed_source(ctx, a, purpose="guest_terms")
        doc_id = f"doc-{uuid4().hex[:8]}"
        sync_ing = RagflowIngestionConnector(
            _boundary(a["store"], inst, ds_a, cred_a),
            transport=_FakeSyncTransport(
                [
                    _sync_ok([{"id": doc_id}]),
                    _sync_ok({"id": doc_id}),
                    _sync_ok({}),
                ]
            ),
        )
        synced = ragflow_sync.sync_source_document(
            ctx,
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
            approval_id=str(uuid4()),
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=sync_ing,
        )
        assert synced["index_state"] == "PENDING"

        # 未對帳前檢索必回 INDEX_LAG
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

        rec_ing = RagflowIngestionConnector(
            _boundary(a["store"], inst, ds_a, cred_a),
            transport=_FakeSyncTransport(
                [
                    _sync_ok(
                        {
                            "docs": [
                                {
                                    "id": doc_id,
                                    "dataset_id": ds_a,
                                    "name": "checkin.txt",
                                    "run": "DONE",
                                    "chunk_count": 2,
                                }
                            ]
                        }
                    )
                ]
            ),
        )
        reconciled = ragflow_sync.reconcile_document_index(
            ctx,
            source_id=source_id,
            revision=rev,
            ingestion_connector=rec_ing,
        )
        assert reconciled["index_state"] == "INDEXED"

        # 合法查詢
        ok_chunk = {
            "id": "c-1",
            "content": "入住時間為 15:00。",
            "document_id": doc_id,
            "document_keyword": "checkin.txt",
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

    # 租戶 B 查不到租戶 A 的已索引文件
    with session.command(session.switch(b["store"])) as ctx:
        empty = ragflow_sync.knowledge_search(
            ctx,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=cfg,
            transport=_FakeRetrievalTransport([]),
        )
        assert empty.status == "NO_ANSWER"


def test_visibility_and_role_isolation_viewer_vs_operator_manager(stores, conn):
    session, a, _, login = stores
    viewer = StoreSession(conn, organization_id=session.org, actor_id=uuid4())
    operator = StoreSession(conn, organization_id=session.org, actor_id=uuid4())
    inst = f"inst-{uuid4().hex[:8]}"
    ds = f"ds-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    cfg = RagflowConfig(
        base_url="http://ragflow.internal:9380",
        api_key_provider=lambda: "ci-test-only-placeholder",
    )
    content = b"internal sop"
    payload = DocumentPayload(
        document_name="sop.txt",
        source_uri="gs://travel-ci/a/sop.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    with session.command(session.switch(a["store"])) as ctx:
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
        # 未同意來源不可同步
        unconsented_id, unconsented_rev = _seed_source(ctx, a, purpose="guest_terms", with_consent=False)
        with pytest.raises(PermissionError):
            ragflow_sync.sync_source_document(
                ctx,
                source_id=unconsented_id,
                revision=unconsented_rev,
                instance_id=inst,
                dataset_id=ds,
                channel="WEB",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=payload,
                approval_id=str(uuid4()),
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=RagflowIngestionConnector(
                    _boundary(a["store"], inst, ds, cred),
                    transport=_FakeSyncTransport([]),
                ),
            )

        # internal_note 文件
        source_id, rev = _seed_source(ctx, a, purpose="internal_note")
        doc_id = f"doc-int-{uuid4().hex[:8]}"
        sync_ing = RagflowIngestionConnector(
            _boundary(a["store"], inst, ds, cred),
            transport=_FakeSyncTransport([_sync_ok([{"id": doc_id}]), _sync_ok({"id": doc_id}), _sync_ok({})]),
        )
        ragflow_sync.sync_source_document(
            ctx,
            source_id=source_id,
            revision=rev,
            instance_id=inst,
            dataset_id=ds,
            channel="WEB",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="internal_note",
            visibility="internal",
            document_payload=payload,
            approval_id=str(uuid4()),
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=sync_ing,
        )
        ragflow_sync.reconcile_document_index(
            ctx,
            source_id=source_id,
            revision=rev,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred),
                transport=_FakeSyncTransport(
                    [_sync_ok({"docs": [{"id": doc_id, "dataset_id": ds, "name": "sop.txt", "run": "DONE"}]})]
                ),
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
                ctx,
                channel="WEB",
                purpose="POLICY",
                visibility="internal",
                query="SOP",
                config=cfg,
                transport=_FakeRetrievalTransport([]),
            )
        with pytest.raises(ScopeAuthorizationError):
            ragflow_sync.knowledge_search(
                ctx,
                channel="WEB",
                purpose="POLICY",
                visibility="traveler_visible",
                actor_role="OPERATOR",
                query="SOP",
                config=cfg,
                transport=_FakeRetrievalTransport([]),
            )

    # OPERATOR 可讀取並檢索 internal_note
    with operator.command(operator.switch(a["store"])) as ctx:
        out = ragflow_sync.knowledge_search(
            ctx,
            channel="WEB",
            purpose="POLICY",
            visibility="internal",
            query="SOP",
            config=cfg,
            transport=_FakeRetrievalTransport(
                [
                    _ret_ok(
                        [
                            {
                                "id": "c-int",
                                "content": "internal sop",
                                "document_id": doc_id,
                                "document_keyword": "sop.txt",
                                "dataset_id": ds,
                                "similarity": 0.88,
                            }
                        ]
                    )
                ]
            ),
        )
        assert out.status == "FOUND"
        assert len(out.verified_citations) == 1


def test_withdrawal_stops_retrieval_handles_5xx_recovery_and_preserves_order_terms(stores):
    session, a, _, _ = stores
    inst = f"inst-{uuid4().hex[:8]}"
    ds = f"ds-{uuid4().hex[:8]}"
    cred = f"projects/ci/secrets/{ds}/versions/1"
    cfg = RagflowConfig(
        base_url="http://ragflow.internal:9380",
        api_key_provider=lambda: "ci-test-only-placeholder",
    )
    content = b"refund policy before withdrawal"
    payload = DocumentPayload(
        document_name="refund.txt",
        source_uri="gs://travel-ci/a/refund.txt",
        source_hash=sha256(content).hexdigest(),
        mode="local",
        content_bytes=content,
    )

    with session.command(session.switch(a["store"])) as ctx:
        # 既有成交承諾
        governance.consent(
            ctx,
            a["version"],
            "QUOTE",
            revision=1,
            evidence_ref="order-consent",
            allowed_until=datetime.now(timezone.utc) + timedelta(days=7),
            retain_until=datetime.now(timezone.utc) + timedelta(days=30),
            retention_basis="BUSINESS",
            allow_derivation=True,
        )
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=cred,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        source_id, rev = _seed_source(ctx, a, purpose="guest_terms")
        doc_id = f"doc-wd-{uuid4().hex[:8]}"
        ragflow_sync.sync_source_document(
            ctx,
            source_id=source_id,
            revision=rev,
            instance_id=inst,
            dataset_id=ds,
            channel="VOICE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=payload,
            approval_id=str(uuid4()),
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred),
                transport=_FakeSyncTransport([_sync_ok([{"id": doc_id}]), _sync_ok({"id": doc_id}), _sync_ok({})]),
            ),
        )
        ragflow_sync.reconcile_document_index(
            ctx,
            source_id=source_id,
            revision=rev,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred),
                transport=_FakeSyncTransport(
                    [_sync_ok({"docs": [{"id": doc_id, "dataset_id": ds, "name": "refund.txt", "run": "DONE"}]})]
                ),
            ),
        )

        # 撤回時刪除遇 503 → 標為 WITHDRAW_PENDING、立即停止檢索
        wd = ragflow_sync.withdraw_source_document(
            ctx,
            source_id=source_id,
            revision=rev,
            purpose="guest_terms",
            reason="停止適用",
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred),
                transport=_FakeSyncTransport([_sync_ok({}), SyncHttpResponse(503, b"unavailable")]),
            ),
        )
        assert wd["index_state"] == "WITHDRAW_PENDING"
        assert wd["deleted"] is False

        stopped = ragflow_sync.knowledge_search(
            ctx,
            channel="VOICE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="退款",
            config=cfg,
            transport=_FakeRetrievalTransport([]),
        )
        assert stopped.status == "NO_ANSWER"

        # 重試刪除恢復成功 → DELETED
        retried = ragflow_sync.retry_pending_delete(
            ctx,
            source_id=source_id,
            revision=rev,
            ingestion_connector=RagflowIngestionConnector(
                _boundary(a["store"], inst, ds, cred),
                transport=_FakeSyncTransport([_sync_ok({}), _sync_ok({})]),
            ),
        )
        assert retried["index_state"] == "DELETED"
        assert retried["deleted"] is True

        # 已成交條件與稽核證據保留不受影響
        assert service.order_terms(ctx, a["order"])["content"] == {"promise": "原條件"}
        proof = service.historical_evidence(ctx, a["order"], a["version"], 1, basis="BUSINESS")
        assert proof["use"] == "order_audit"


def test_install_sql_indexed_provenance_check_constraint(stores, admin_database_url):
    session, a, _, _ = stores
    inst = f"inst-chk-{uuid4().hex[:8]}"
    ds = f"ds-chk-{uuid4().hex[:8]}"
    with session.command(session.switch(a["store"])) as ctx:
        ragflow_sync.register_tenant_dataset(
            ctx,
            instance_id=inst,
            dataset_id=ds,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=f"ref-{ds}",
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        source_id, rev = _seed_source(ctx, a, purpose="guest_terms")

    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state,
                    indexed_dataset_id, indexed_document_id, indexed_document_name,
                    indexed_source_uri, indexed_source_hash, indexed_source_revision,
                    indexed_revision, indexed_at
                ) VALUES (
                    %s, %s, %s, %s, %s, 'doc-chk',
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk.txt', %s, 'chk.txt', %s, %s,
                    %s, %s, 'INDEXED',
                    NULL, 'doc-chk', 'chk.txt',
                    'gs://travel-ci/chk.txt', %s, 'rev-1',
                    1, %s
                )
                """,
                (
                    a["store"],
                    source_id,
                    rev,
                    inst,
                    ds,
                    a["store"],
                    "a" * 64,
                    str(uuid4()),
                    EFF_FROM,
                    EFF_FROM,
                    EFF_UNTIL,
                    "a" * 64,
                    NOW,
                ),
            )
        with pytest.raises(psycopg.errors.CheckViolation):
            admin.execute(
                """
                INSERT INTO ragflow_document_sync (
                    tenant_id, source_id, revision, instance_id, dataset_id, ragflow_document_id,
                    store_id, channel, service_id, language, purpose, source_context_purpose,
                    visibility, source_uri, source_hash, document_name, approval_id, approved_at,
                    effective_from, effective_until, index_state,
                    indexed_dataset_id, indexed_document_id, indexed_document_name,
                    indexed_source_uri, indexed_source_hash, indexed_source_revision,
                    indexed_revision, indexed_at
                ) VALUES (
                    %s, %s, %s, %s, %s, 'doc-chk-2',
                    %s, 'LINE', 'room-deluxe', 'zh-TW', 'POLICY', 'guest_terms',
                    'traveler_visible', 'gs://travel-ci/chk2.txt', %s, 'chk2.txt', %s, %s,
                    %s, %s, 'INDEXED',
                    %s, 'doc-chk-2', 'chk2.txt',
                    'gs://travel-ci/chk2.txt', %s, 'rev-1',
                    NULL, %s
                )
                """,
                (
                    a["store"],
                    source_id,
                    rev,
                    inst,
                    ds,
                    a["store"],
                    "a" * 64,
                    str(uuid4()),
                    EFF_FROM,
                    EFF_FROM,
                    EFF_UNTIL,
                    ds,
                    "a" * 64,
                    NOW,
                ),
            )
