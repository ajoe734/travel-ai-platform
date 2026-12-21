"""services/source_context/ragflow_sync.py 離線編排測試（無需 PostgreSQL／psycopg）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import unittest
from uuid import UUID, uuid4

from connectors.ragflow import (
    DocumentPayload,
    RagflowConfig,
    RagflowHttpRequest,
    RagflowHttpResponse,
    RagflowIngestionConnector,
    ScopeAuthorizationError,
    SyncHttpRequest,
    SyncHttpResponse,
    TenantInstanceBoundary,
)
from services.source_context import ragflow_sync

BASE_TIME = datetime(2026, 12, 15, 8, 0, 0, tzinfo=timezone.utc)
EFF_FROM = BASE_TIME - timedelta(days=1)
EFF_UNTIL = BASE_TIME + timedelta(days=30)


class _FakeCursor:
    def __init__(self, rows=None):
        self._rows = list(rows or [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeDb:
    def __init__(self):
        self.datasets: dict[tuple[str, str, str], dict] = {}
        self.source_versions: dict[tuple[str, str, int], dict] = {}
        self.consents: dict[tuple[str, str, int], bool] = {}
        self.doc_syncs: dict[tuple[str, str, int], dict] = {}
        self.audits: list[tuple[str, str, dict]] = []

    def execute(self, sql: str, params=()):
        norm = " ".join(sql.split()).upper()
        if norm.startswith("INSERT INTO RAGFLOW_TENANT_DATASET"):
            tenant_id, inst, ds, mode, cred, url, model, active = params
            self.datasets[(tenant_id, inst, ds)] = {
                "tenant_id": tenant_id,
                "instance_id": inst,
                "dataset_id": ds,
                "isolation_mode": mode,
                "credential_ref": cred,
                "base_url": url,
                "embedding_model": model,
                "active": active,
            }
            return _FakeCursor()
        if norm.startswith("SELECT 1 FROM RAGFLOW_TENANT_DATASET"):
            tenant_id, inst, ds = params
            row = self.datasets.get((tenant_id, inst, ds))
            return _FakeCursor([(1,)] if row and row["active"] else [])
        if norm.startswith("SELECT TENANT_ID, INSTANCE_ID, DATASET_ID"):
            tenant_id = params[0]
            rows = [
                (
                    d["tenant_id"],
                    d["instance_id"],
                    d["dataset_id"],
                    d["isolation_mode"],
                    d["credential_ref"],
                    d["base_url"],
                    d["embedding_model"],
                    d["active"],
                )
                for d in self.datasets.values()
                if d["tenant_id"] == tenant_id and ("ACTIVE = TRUE" not in norm or d["active"])
            ]
            return _FakeCursor(rows)
        if norm.startswith("SELECT PURPOSE, USAGE, CONFIRMED, SOURCE_ALLOWED"):
            tenant_id, source_id, rev = params
            sv = self.source_versions.get((tenant_id, source_id, rev))
            if not sv:
                return _FakeCursor([])
            allowed = self.consents.get((tenant_id, source_id, rev), False) and sv["usage"] == "ACTIVE"
            return _FakeCursor([(sv["purpose"], sv["usage"], sv["confirmed"], allowed)])
        if norm.startswith("INSERT INTO RAGFLOW_DOCUMENT_SYNC"):
            (
                tenant_id,
                source_id,
                rev,
                inst,
                ds,
                doc_id,
                store_id,
                channel,
                service_id,
                language,
                purpose,
                sc_purpose,
                visibility,
                source_uri,
                source_hash,
                doc_name,
                approval_id,
                approved_at,
                eff_from,
                eff_until,
                index_state,
            ) = params
            self.doc_syncs[(tenant_id, source_id, rev)] = {
                "tenant_id": tenant_id,
                "source_id": source_id,
                "revision": rev,
                "instance_id": inst,
                "dataset_id": ds,
                "ragflow_document_id": doc_id,
                "store_id": store_id,
                "channel": channel,
                "service_id": service_id,
                "language": language,
                "purpose": purpose,
                "source_context_purpose": sc_purpose,
                "visibility": visibility,
                "source_uri": source_uri,
                "source_hash": source_hash,
                "document_name": doc_name,
                "approval_id": approval_id,
                "approved_at": approved_at,
                "effective_from": eff_from,
                "effective_until": eff_until,
                "index_state": index_state,
                "indexed_dataset_id": None,
                "indexed_document_id": None,
                "indexed_document_name": None,
                "indexed_source_uri": None,
                "indexed_source_hash": None,
                "indexed_source_revision": None,
                "indexed_revision": None,
                "indexed_at": None,
                "revoked_at": None,
                "delete_requested_at": None,
                "deleted_at": None,
                "delete_receipt": None,
            }
            return _FakeCursor()
        if "FROM RAGFLOW_DOCUMENT_SYNC D JOIN SOURCE_VERSION V" in norm:
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            sv = self.source_versions.get((tenant_id, source_id, rev))
            if not d or not sv:
                return _FakeCursor([])
            return _FakeCursor(
                [
                    (
                        d["instance_id"],
                        d["dataset_id"],
                        d["ragflow_document_id"],
                        d["document_name"],
                        d["source_uri"],
                        d["source_hash"],
                        d["index_state"],
                        d["revoked_at"],
                        sv["source_revision"],
                        sv["usage"],
                    )
                ]
            )
        if norm.startswith("SELECT INSTANCE_ID, DATASET_ID, RAGFLOW_DOCUMENT_ID, SOURCE_CONTEXT_PURPOSE"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            if not d:
                return _FakeCursor([])
            return _FakeCursor([(d["instance_id"], d["dataset_id"], d["ragflow_document_id"], d["source_context_purpose"])])
        if norm.startswith("SELECT INSTANCE_ID, DATASET_ID, RAGFLOW_DOCUMENT_ID, INDEX_STATE, DELETE_RECEIPT"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            if not d:
                return _FakeCursor([])
            return _FakeCursor([(d["instance_id"], d["dataset_id"], d["ragflow_document_id"], d["index_state"], d["delete_receipt"])])
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET INDEX_STATE = 'INDEXED'"):
            (
                idx_ds,
                idx_doc,
                idx_name,
                idx_uri,
                idx_hash,
                idx_srev,
                idx_rev,
                idx_at,
                tenant_id,
                source_id,
                rev,
            ) = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d.update(
                index_state="INDEXED",
                indexed_dataset_id=idx_ds,
                indexed_document_id=idx_doc,
                indexed_document_name=idx_name,
                indexed_source_uri=idx_uri,
                indexed_source_hash=idx_hash,
                indexed_source_revision=idx_srev,
                indexed_revision=idx_rev,
                indexed_at=idx_at,
            )
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET INDEX_STATE = 'WITHDRAW_PENDING', REVOKED_AT"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["index_state"] = "WITHDRAW_PENDING"
            d["revoked_at"] = d["revoked_at"] or BASE_TIME
            d["delete_requested_at"] = d["delete_requested_at"] or BASE_TIME
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET INDEX_STATE = 'WITHDRAW_PENDING', DELETED_AT = NULL"):
            receipt, tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["index_state"] = "WITHDRAW_PENDING"
            d["deleted_at"] = None
            d["delete_receipt"] = receipt
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET INDEX_STATE = 'DELETED'"):
            receipt, tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["index_state"] = "DELETED"
            d["deleted_at"] = BASE_TIME
            d["delete_receipt"] = receipt
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET DELETE_RECEIPT"):
            receipt, tenant_id, source_id, rev = params
            self.doc_syncs[(tenant_id, source_id, rev)]["delete_receipt"] = receipt
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET INDEX_STATE = 'LAGGING'"):
            tenant_id, source_id, rev = params
            self.doc_syncs[(tenant_id, source_id, rev)]["index_state"] = "LAGGING"
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET INDEX_STATE = 'FAILED'"):
            tenant_id, source_id, rev = params
            self.doc_syncs[(tenant_id, source_id, rev)]["index_state"] = "FAILED"
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET INDEX_STATE = %S"):
            state, tenant_id, source_id, rev = params
            self.doc_syncs[(tenant_id, source_id, rev)]["index_state"] = state
            return _FakeCursor()
        if "FROM RAGFLOW_DOCUMENT_SYNC D JOIN RAGFLOW_TENANT_DATASET TD" in norm:
            tenant_id = params[0]
            rows = []
            for d in self.doc_syncs.values():
                if d["tenant_id"] != tenant_id:
                    continue
                td = self.datasets.get((tenant_id, d["instance_id"], d["dataset_id"]))
                sv = self.source_versions.get((tenant_id, d["source_id"], d["revision"]))
                if not td or not td["active"] or not sv:
                    continue
                allowed = self.consents.get((tenant_id, d["source_id"], d["revision"]), False) and sv["usage"] == "ACTIVE"
                rows.append(
                    (
                        d["tenant_id"],
                        d["store_id"],
                        d["source_id"],
                        d["revision"],
                        d["dataset_id"],
                        d["ragflow_document_id"],
                        d["channel"],
                        d["service_id"],
                        d["language"],
                        d["purpose"],
                        d["source_context_purpose"],
                        d["visibility"],
                        d["source_uri"],
                        d["source_hash"],
                        d["approval_id"],
                        d["approved_at"],
                        d["effective_from"],
                        d["effective_until"],
                        d["index_state"],
                        d["indexed_dataset_id"],
                        d["indexed_document_id"],
                        d["indexed_document_name"],
                        d["indexed_source_uri"],
                        d["indexed_source_hash"],
                        d["indexed_source_revision"],
                        d["indexed_revision"],
                        d["indexed_at"],
                        d["revoked_at"],
                        sv["account_id"],
                        sv["source_revision"],
                        sv["observed_at"],
                        sv["valid_until"],
                        sv["usage"],
                        sv["confirmed"],
                        allowed,
                        sv["observed_at"] <= BASE_TIME,
                    )
                )
            return _FakeCursor(rows)
        raise AssertionError(f"未模擬的 SQL: {sql}")


class _FakeCtx:
    def __init__(self, db: _FakeDb, tenant: str, role: str = "MANAGER"):
        self.conn = db
        self.tenant = tenant
        self.actor = str(uuid4())
        self.role = role

    def require(self, *roles: str) -> None:
        if self.role not in roles:
            raise PermissionError(f"角色 {self.role} 不符 {roles}")

    def audit(self, action: str, subject: str, **detail) -> None:
        # 驗證 scope_event.subject uuid NOT NULL 約束
        UUID(subject)
        self.conn.audits.append((action, subject, detail))


class _SyncFakeTransport:
    def __init__(self, responses: list[SyncHttpResponse | Exception]):
        self._responses = list(responses)
        self.requests: list[SyncHttpRequest] = []

    def send(self, request: SyncHttpRequest) -> SyncHttpResponse:
        self.requests.append(request)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _RetrievalFakeTransport:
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


class TestRagflowSyncOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self.db = _FakeDb()
        self.tenant_a = str(uuid4())
        self.tenant_b = str(uuid4())
        self.source_id = str(uuid4())
        self.approval_id = str(uuid4())
        self.account_id = str(uuid4())
        self.ctx_a = _FakeCtx(self.db, self.tenant_a, "MANAGER")
        self.viewer_a = _FakeCtx(self.db, self.tenant_a, "VIEWER")
        self.config = RagflowConfig(
            base_url="http://ragflow.internal:9380",
            api_key_provider=lambda: "unit-test-only-key",
        )
        self.content = b"check-in starts at 15:00"
        self.payload = DocumentPayload(
            document_name="checkin.txt",
            source_uri="gs://travel-synthetic/a/checkin.txt",
            source_hash=sha256(self.content).hexdigest(),
            mode="local",
            content_bytes=self.content,
        )
        self.db.source_versions[(self.tenant_a, self.source_id, 1)] = {
            "account_id": self.account_id,
            "source_revision": "etag-v1",
            "observed_at": BASE_TIME - timedelta(hours=1),
            "valid_until": None,
            "purpose": "guest_terms",
            "usage": "ACTIVE",
            "confirmed": True,
        }
        self.db.consents[(self.tenant_a, self.source_id, 1)] = True

    def _boundary(self, tenant: str | None = None, dataset_id: str = "ds-a") -> TenantInstanceBoundary:
        return TenantInstanceBoundary(
            tenant_id=tenant or self.tenant_a,
            instance_id="ragflow-shared-01",
            dataset_id=dataset_id,
            base_url="http://ragflow.internal:9380",
            api_key="unit-test-only-key",
            credential_ref="projects/demo/secrets/ragflow-a/versions/1",
        )

    def test_full_lifecycle_sync_reconcile_search_cross_tenant_and_withdraw_recovery(self) -> None:
        # 1. VIEWER 不可登記 dataset
        with self.assertRaises(PermissionError):
            ragflow_sync.register_tenant_dataset(
                self.viewer_a,
                instance_id="ragflow-shared-01",
                dataset_id="ds-a",
                isolation_mode="DEDICATED_DATASET",
                credential_ref="projects/demo/secrets/ragflow-a/versions/1",
                base_url="http://ragflow.internal:9380",
                embedding_model="BAAI/bge-m3@BAAI",
            )

        reg = ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id="ragflow-shared-01",
            dataset_id="ds-a",
            isolation_mode="DEDICATED_DATASET",
            credential_ref="projects/demo/secrets/ragflow-a/versions/1",
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        self.assertEqual(reg["dataset_id"], "ds-a")
        self.assertEqual(len(ragflow_sync.list_tenant_datasets(self.ctx_a)), 1)

        # 2. 同步上傳 → 初始狀態必為 PENDING（尚未寫入 indexed_* provenance）
        sync_transport = _SyncFakeTransport(
            [
                _sync_ok([{"id": "doc-a-1"}]),
                _sync_ok({"id": "doc-a-1"}),
                _sync_ok({}),
            ]
        )
        ing = RagflowIngestionConnector(self._boundary(), transport=sync_transport)
        synced = ragflow_sync.sync_source_document(
            self.ctx_a,
            source_id=self.source_id,
            revision=1,
            instance_id="ragflow-shared-01",
            dataset_id="ds-a",
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=self.approval_id,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=ing,
        )
        self.assertEqual(synced["status"], "SUCCEEDED")
        self.assertEqual(synced["index_state"], "PENDING")
        row = self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]
        self.assertIsNone(row["indexed_dataset_id"])

        # 3. 對帳前檢索必回 INDEX_LAG 且零外部檢索傳輸
        ret_empty = _RetrievalFakeTransport([])
        lag_out = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=self.config,
            transport=ret_empty,
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(lag_out.status, "UNKNOWN")
        self.assertEqual(lag_out.reason_code, "INDEX_LAG")
        self.assertEqual(len(ret_empty.requests), 0)

        # 4. VIEWER 企圖提權查詢必須拒絕
        with self.assertRaises(ScopeAuthorizationError):
            ragflow_sync.knowledge_search(
                self.viewer_a,
                channel="LINE",
                purpose="POLICY",
                visibility="traveler_visible",
                actor_role="MANAGER",
                query="幾點入住",
                config=self.config,
                transport=ret_empty,
                clock=lambda: BASE_TIME,
            )

        # 5. 對帳遠端 DONE → 寫入全部 8 欄 indexed_* provenance
        rec_transport = _SyncFakeTransport(
            [
                _sync_ok(
                    {
                        "docs": [
                            {
                                "id": "doc-a-1",
                                "dataset_id": "ds-a",
                                "name": "checkin.txt",
                                "run": "DONE",
                                "chunk_count": 2,
                            }
                        ]
                    }
                )
            ]
        )
        rec_ing = RagflowIngestionConnector(self._boundary(), transport=rec_transport)
        reconciled = ragflow_sync.reconcile_document_index(
            self.ctx_a,
            source_id=self.source_id,
            revision=1,
            ingestion_connector=rec_ing,
            now=BASE_TIME,
        )
        self.assertEqual(reconciled["index_state"], "INDEXED")
        row = self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]
        for col in (
            "indexed_dataset_id",
            "indexed_document_id",
            "indexed_document_name",
            "indexed_source_uri",
            "indexed_source_hash",
            "indexed_source_revision",
            "indexed_revision",
            "indexed_at",
        ):
            self.assertIsNotNone(row[col])

        # 6. 合法檢索 → FOUND；跨租戶 chunk 注入 → isolation_breach=True 且零引用
        good_chunk = {
            "id": "chunk-1",
            "content": "入住時間為 15:00。",
            "document_id": "doc-a-1",
            "document_keyword": "checkin.txt",
            "dataset_id": "ds-a",
            "similarity": 0.91,
        }
        found = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            service_id="room-deluxe",
            language="zh-TW",
            query="幾點入住",
            config=self.config,
            transport=_RetrievalFakeTransport([_ret_ok([good_chunk])]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(found.status, "FOUND")
        self.assertEqual(len(found.verified_citations), 1)

        evil_chunk = {
            "id": "chunk-evil",
            "content": "其他租戶機密",
            "document_id": "doc-b-secret",
            "document_keyword": "secret.txt",
            "dataset_id": "ds-b",
            "similarity": 0.99,
        }
        breach = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=self.config,
            transport=_RetrievalFakeTransport([_ret_ok([evil_chunk])]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(breach.status, "UNKNOWN")
        self.assertTrue(breach.isolation_breach)
        self.assertEqual(len(breach.verified_citations), 0)

        # 7. 撤回遇刪除 503 → 狀態停在 WITHDRAW_PENDING、立即阻擋檢索、對帳不復活
        wd_transport = _SyncFakeTransport(
            [_sync_ok({}), SyncHttpResponse(503, b"service unavailable")]
        )
        wd_ing = RagflowIngestionConnector(self._boundary(), transport=wd_transport)
        wd_res = ragflow_sync.withdraw_source_document(
            self.ctx_a,
            source_id=self.source_id,
            revision=1,
            purpose="guest_terms",
            reason="政策撤回",
            ingestion_connector=wd_ing,
            withdraw_governance=False,
        )
        self.assertEqual(wd_res["index_state"], "WITHDRAW_PENDING")
        self.assertFalse(wd_res["deleted"])
        self.assertTrue(wd_res["retryable"])

        after_wd = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=self.config,
            transport=_RetrievalFakeTransport([]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(after_wd.status, "NO_ANSWER")

        skip_rec = ragflow_sync.reconcile_document_index(
            self.ctx_a,
            source_id=self.source_id,
            revision=1,
            ingestion_connector=rec_ing,
            now=BASE_TIME,
        )
        self.assertEqual(skip_rec["status"], "SKIPPED_WITHDRAWN")
        self.assertEqual(self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["index_state"], "WITHDRAW_PENDING")

        # 8. 重試刪除成功 → DELETED
        retry_transport = _SyncFakeTransport([_sync_ok({}), _sync_ok({})])
        retry_ing = RagflowIngestionConnector(self._boundary(), transport=retry_transport)
        retried = ragflow_sync.retry_pending_delete(
            self.ctx_a,
            source_id=self.source_id,
            revision=1,
            ingestion_connector=retry_ing,
        )
        self.assertEqual(retried["index_state"], "DELETED")
        self.assertTrue(retried["deleted"])


if __name__ == "__main__":
    unittest.main()
