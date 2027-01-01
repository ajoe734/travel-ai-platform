"""services/source_context/ragflow_sync.py 離線編排測試（無需 PostgreSQL／psycopg）。"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import dataclasses
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit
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
    UrllibSyncTransport,
    normalize_ragflow_base_url,
)
from services.authorization.canonical_json import payload_hash as canonical_payload_hash
from services.source_context import ragflow_sync
from tests.full_v1.source_context.test_ragflow_retrieval import SlowRagflow

BASE_TIME = datetime(2026, 12, 15, 8, 0, 0, tzinfo=timezone.utc)
EFF_FROM = BASE_TIME - timedelta(days=1)
EFF_UNTIL = BASE_TIME + timedelta(days=30)


class _FakeCursor:
    def __init__(self, rows=None, rowcount: int = -1):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeTxStatus:
    def __init__(self, name: str):
        self.name = name


class _FakeUniqueViolation(RuntimeError):
    """模擬 PostgreSQL SQLSTATE 23505（UniqueViolation）。"""


class _FakeCheckViolation(RuntimeError):
    """模擬 PostgreSQL SQLSTATE 23514（CheckViolation）。"""


class _FakeForeignKeyViolation(RuntimeError):
    """模擬 PostgreSQL SQLSTATE 23503（ForeignKeyViolation）。"""


class _FakeDb:
    def __init__(self):
        self.datasets: dict[tuple[str, str, str], dict] = {}
        self.source_versions: dict[tuple[str, str, int], dict] = {}
        self.consents: dict[tuple[str, str, int], dict] = {}
        self.context_facts: list[dict] = []
        self.decision_requests: dict[tuple[str, str, int], dict] = {}
        self.approval_records: dict[tuple[str, str], dict] = {}
        self.approval_revocations: list[dict] = []
        self.doc_syncs: dict[tuple[str, str, int], dict] = {}
        self.committed_doc_syncs: dict[tuple[str, str, int], dict] = {}
        self.audits: list[tuple[str, str, dict]] = []
        self.advisory_locks: list[int] = []
        self.roles: dict[tuple[str, str], str] = {}
        self.in_transaction: bool = False
        self._snapshot: dict | None = None
        self.info = SimpleNamespace(transaction_status=_FakeTxStatus("IDLE"))

    def begin(self) -> None:
        if self.in_transaction:
            raise RuntimeError("fake DB already in transaction")
        self._snapshot = {
            "datasets": copy.deepcopy(self.datasets),
            "doc_syncs": copy.deepcopy(self.doc_syncs),
            "audits": copy.deepcopy(self.audits),
        }
        self.in_transaction = True
        self.info.transaction_status = _FakeTxStatus("INTRANS")

    def commit(self) -> None:
        if not self.in_transaction:
            raise RuntimeError("fake DB not in transaction")
        self.committed_doc_syncs = copy.deepcopy(self.doc_syncs)
        self._snapshot = None
        self.in_transaction = False
        self.info.transaction_status = _FakeTxStatus("IDLE")

    def rollback(self) -> None:
        if not self.in_transaction:
            return
        assert self._snapshot is not None
        self.datasets = self._snapshot["datasets"]
        self.doc_syncs = self._snapshot["doc_syncs"]
        self.audits = self._snapshot["audits"]
        self._snapshot = None
        self.in_transaction = False
        self.info.transaction_status = _FakeTxStatus("IDLE")

    def _is_source_allowed(self, tenant_id: str, source_id: str, rev: int, use_kind: str) -> bool:
        sv = self.source_versions.get((tenant_id, source_id, rev))
        if not sv or sv["usage"] != "ACTIVE":
            return False
        if any(
            t == tenant_id and s == source_id and r > rev
            for (t, s, r) in self.source_versions
        ):
            return False
        consent = self.consents.get((tenant_id, source_id, rev))
        if not consent or not consent.get("granted", False):
            return False
        if consent.get("allowed_until") is not None and consent["allowed_until"] <= BASE_TIME:
            return False
        if use_kind == "DERIVE":
            return bool(consent.get("allow_derivation", False))
        return True

    def _check_tenant_dataset_constraints(
        self,
        *,
        tenant_id: str,
        inst: str,
        ds: str,
        mode: str,
        cred: str,
        url: str,
        old_key: tuple[str, str, str] | None = None,
    ) -> str:
        if not isinstance(inst, str) or inst != inst.strip() or not inst:
            raise ValueError("instance_id CHECK violation")
        if not isinstance(ds, str) or ds != ds.strip() or not ds:
            raise ValueError("dataset_id CHECK violation")
        if not isinstance(cred, str) or cred != cred.strip() or not cred:
            raise ValueError("credential_ref CHECK violation")
        norm_url = normalize_ragflow_base_url(url)
        new_key = (tenant_id, inst, ds)
        if old_key is None and new_key in self.datasets:
            raise _FakeUniqueViolation("PK duplicate on ragflow_tenant_dataset")
        if old_key is not None and new_key != old_key and new_key in self.datasets:
            raise _FakeUniqueViolation("PK duplicate on ragflow_tenant_dataset")
        if old_key is not None:
            old_row = self.datasets[old_key]
            if norm_url != old_row["base_url"]:
                raise _FakeCheckViolation(
                    "RAGFLOW_ENDPOINT_IMMUTABLE: canonical base_url of a registered dataset mapping is immutable"
                )
            if new_key != old_key and any(
                (r["tenant_id"], r["instance_id"], r["dataset_id"]) == old_key
                for r in self.doc_syncs.values()
            ):
                raise _FakeForeignKeyViolation(
                    "FK violation: ragflow_document_sync references ragflow_tenant_dataset"
                )
        for existing_key, r in self.datasets.items():
            if old_key is not None and existing_key == old_key:
                continue
            if r["instance_id"] == inst and r["dataset_id"] == ds:
                raise _FakeUniqueViolation("UNIQUE (instance_id, dataset_id) violation")
            if r["base_url"] == norm_url and r["dataset_id"] == ds:
                raise _FakeUniqueViolation("UNIQUE (base_url, dataset_id) violation")
            if r["instance_id"] == inst and r["base_url"] != norm_url:
                raise _FakeUniqueViolation("RAGFLOW_ISOLATION_CONFLICT: instance_id bound to different base_url")
            if mode == "DEDICATED_INSTANCE" or r["isolation_mode"] == "DEDICATED_INSTANCE":
                if r["instance_id"] == inst or r["credential_ref"] == cred or r["base_url"] == norm_url:
                    raise _FakeUniqueViolation(
                        "RAGFLOW_ISOLATION_CONFLICT: dedicated instance/credential/endpoint conflict"
                    )
        return norm_url

    def execute(self, sql: str, params=()):
        norm = " ".join(sql.split()).upper()
        if norm.startswith("INSERT INTO RAGFLOW_TENANT_DATASET"):
            tenant_id, inst, ds, mode, cred, url, model, active = params
            norm_url = self._check_tenant_dataset_constraints(
                tenant_id=tenant_id,
                inst=inst,
                ds=ds,
                mode=mode,
                cred=cred,
                url=url,
            )
            self.datasets[(tenant_id, inst, ds)] = {
                "tenant_id": tenant_id,
                "instance_id": inst,
                "dataset_id": ds,
                "isolation_mode": mode,
                "credential_ref": cred,
                "base_url": norm_url,
                "embedding_model": model,
                "active": active,
            }
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_TENANT_DATASET SET BASE_URL = %S WHERE TENANT_ID = %S AND INSTANCE_ID = %S AND DATASET_ID = %S"):
            url, tenant_id, inst, ds = params
            key = (tenant_id, inst, ds)
            cur = self.datasets[key]
            norm_url = self._check_tenant_dataset_constraints(
                tenant_id=cur["tenant_id"],
                inst=cur["instance_id"],
                ds=cur["dataset_id"],
                mode=cur["isolation_mode"],
                cred=cur["credential_ref"],
                url=url,
                old_key=key,
            )
            cur["base_url"] = norm_url
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_TENANT_DATASET SET CREDENTIAL_REF = %S WHERE TENANT_ID = %S AND INSTANCE_ID = %S AND DATASET_ID = %S"):
            cred, tenant_id, inst, ds = params
            key = (tenant_id, inst, ds)
            cur = self.datasets[key]
            self._check_tenant_dataset_constraints(
                tenant_id=cur["tenant_id"],
                inst=cur["instance_id"],
                ds=cur["dataset_id"],
                mode=cur["isolation_mode"],
                cred=cred,
                url=cur["base_url"],
                old_key=key,
            )
            cur["credential_ref"] = cred
            return _FakeCursor()
        if norm.startswith("SELECT DATASET_ID, CREDENTIAL_REF FROM RAGFLOW_TENANT_DATASET"):
            if not norm.endswith("WHERE TENANT_ID = %S AND INSTANCE_ID = %S ORDER BY DATASET_ID FOR UPDATE"):
                raise AssertionError(f"登記、輪替與修復必須依序鎖定本租戶同實例的全部登記: {sql}")
            tenant_id, inst = params
            return _FakeCursor(sorted(
                (d["dataset_id"], d["credential_ref"]) for d in self.datasets.values()
                if (d["tenant_id"], d["instance_id"]) == (tenant_id, inst)))
        if norm.startswith("SELECT DISTINCT HASHTEXTEXTENDED("):
            if not norm.endswith("ORDER BY LOCK_KEY"):
                raise AssertionError(f"advisory lock 必須依鍵值順序取得: {sql}")
            return _FakeCursor([(1,), (2,)])  # 鍵公式與實際鎖定由 PostgreSQL 測試核對
        if norm == "SELECT PG_ADVISORY_XACT_LOCK(%S::BIGINT)":
            self.advisory_locks.append(params[0])
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_TENANT_DATASET SET CREDENTIAL_REF = %S, UPDATED_AT = CLOCK_TIMESTAMP() WHERE TENANT_ID = %S AND INSTANCE_ID = %S"):
            cred, tenant_id, inst = params
            keys = [key for key in self.datasets if key[:2] == (tenant_id, inst)]
            # 逐列觸發檢查，任一列被拒時整個敘述都不生效。
            for key in keys:
                cur = self.datasets[key]
                self._check_tenant_dataset_constraints(
                    tenant_id=tenant_id, inst=inst, ds=cur["dataset_id"], mode=cur["isolation_mode"], cred=cred,
                    url=cur["base_url"], old_key=key)
            for key in keys:
                self.datasets[key]["credential_ref"] = cred
            return _FakeCursor(rowcount=len(keys))
        if norm.startswith("UPDATE RAGFLOW_TENANT_DATASET SET ACTIVE = %S WHERE TENANT_ID = %S AND INSTANCE_ID = %S AND DATASET_ID = %S"):
            active, tenant_id, inst, ds = params
            key = (tenant_id, inst, ds)
            self.datasets[key]["active"] = bool(active)
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_TENANT_DATASET SET ISOLATION_MODE = %S WHERE TENANT_ID = %S AND INSTANCE_ID = %S AND DATASET_ID = %S"):
            mode, tenant_id, inst, ds = params
            key = (tenant_id, inst, ds)
            cur = self.datasets[key]
            self._check_tenant_dataset_constraints(
                tenant_id=cur["tenant_id"],
                inst=cur["instance_id"],
                ds=cur["dataset_id"],
                mode=mode,
                cred=cur["credential_ref"],
                url=cur["base_url"],
                old_key=key,
            )
            cur["isolation_mode"] = mode
            return _FakeCursor()
        if norm.startswith("SELECT TENANT_ID, INSTANCE_ID, DATASET_ID") and "WHERE TENANT_ID = %S AND INSTANCE_ID = %S AND DATASET_ID = %S" in norm:
            tenant_id, inst, ds = params
            d = self.datasets.get((tenant_id, inst, ds))
            if not d:
                return _FakeCursor([])
            return _FakeCursor([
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
            ])
        if norm.startswith("SELECT TENANT_ID, INSTANCE_ID, DATASET_ID"):
            tenant_id = params[0]
            inst_filter = params[1] if "AND INSTANCE_ID = %S" in norm else None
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
                if d["tenant_id"] == tenant_id
                and (inst_filter is None or d["instance_id"] == inst_filter)
                and ("ACTIVE = TRUE" not in norm or d["active"])
            ]
            return _FakeCursor(rows)
        if norm.startswith("SELECT PURPOSE, USAGE, CONFIRMED, SOURCE_REVISION"):
            tenant_id, source_id, rev = params
            sv = self.source_versions.get((tenant_id, source_id, rev))
            if not sv:
                return _FakeCursor([])
            allowed = self._is_source_allowed(tenant_id, source_id, rev, "DERIVE")
            return _FakeCursor([(
                sv["purpose"],
                sv["usage"],
                sv["confirmed"],
                sv["source_revision"],
                sv["observed_at"],
                sv["valid_until"],
                allowed,
            )])
        if norm.startswith("SELECT SERVICE, CHANNEL, PREDICATE, VALID_FROM, VALID_TO FROM CONTEXT_FACT"):
            tenant_id, source_id, rev = params
            rows = [
                (f["service"], f["channel"], f["predicate"], f["valid_from"], f["valid_to"])
                for f in self.context_facts
                if f["tenant_id"] == tenant_id
                and f["source_id"] == source_id
                and f["revision"] == rev
                and f.get("case_id") is None
            ]
            return _FakeCursor(rows)
        if "FROM APPROVAL_RECORD A JOIN DECISION_REQUEST D" in norm:
            check_time, tenant_id, approval_id = params
            a = self.approval_records.get((tenant_id, approval_id))
            if not a:
                return _FakeCursor([])
            d = self.decision_requests.get((tenant_id, a["decision_id"], a["reviewed_revision"]))
            if not d:
                return _FakeCursor([])
            superseded = any(
                t == tenant_id and did == a["decision_id"] and rev > a["reviewed_revision"]
                for (t, did, rev) in self.decision_requests
            )
            revoked = any(
                r["tenant_id"] == tenant_id
                and r["approval_id"] == approval_id
                and r["effective_at"] <= check_time
                for r in self.approval_revocations
            )
            return _FakeCursor([(
                a["approved_payload"],
                a["payload_hash"],
                a["policy_version"],
                a["approved_at"],
                a["expires_at"],
                d["status"],
                d["decision_type"],
                d["display_payload"],
                d["payload_hash"],
                d["target_revision"],
                d["expires_at"],
                superseded,
                revoked,
            )])
        if norm.startswith("SELECT OPERATION_KEY, UPLOAD_STATE, INSTANCE_ID, DATASET_ID, BASE_URL"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            if not d:
                return _FakeCursor([])
            return _FakeCursor([(
                d["operation_key"],
                d["upload_state"],
                d["instance_id"],
                d["dataset_id"],
                d["base_url"],
                d["ragflow_document_id"],
                d["store_id"],
                d["channel"],
                d["service_id"],
                d["language"],
                d["purpose"],
                d["source_context_purpose"],
                d["visibility"],
                d["source_uri"],
                d["source_hash"],
                d["document_name"],
                d["approval_id"],
                d["effective_from"],
                d["effective_until"],
                d["index_state"],
                d["revoked_at"],
                d["metadata_synced"],
                d["parse_state"],
                d["parse_attempt"],
                d["reconcile_version"],
                d["source_mode"],
                d["snapshot_verified"],
                d["snapshot_size"],
            )])
        if norm.startswith("INSERT INTO RAGFLOW_DOCUMENT_SYNC"):
            (
                tenant_id,
                source_id,
                rev,
                inst,
                ds,
                base_url,
                op_key,
                upload_state,
                metadata_synced,
                parse_state,
                parse_attempt,
                doc_id,
                store_id,
                channel,
                service_id,
                language,
                purpose,
                sc_purpose,
                visibility,
                source_mode,
                snapshot_verified,
                snapshot_size,
                source_uri,
                source_hash,
                doc_name,
                approval_id,
                approved_at,
                eff_from,
                eff_until,
                index_state,
            ) = params
            norm_url = normalize_ragflow_base_url(base_url)
            td = self.datasets.get((tenant_id, inst, ds))
            if not td or td["base_url"] != norm_url:
                raise _FakeForeignKeyViolation(
                    "FK violation on ragflow_document_sync (tenant_id, instance_id, dataset_id, base_url)"
                )
            if (tenant_id, source_id, rev) in self.doc_syncs:
                raise RuntimeError("PK duplicate on ragflow_document_sync")
            if any(
                r["tenant_id"] == tenant_id and r["operation_key"] == op_key
                for r in self.doc_syncs.values()
            ):
                raise RuntimeError("UNIQUE violation on operation_key")
            if doc_id is not None and any(
                r["base_url"] == norm_url and r["dataset_id"] == ds and r["ragflow_document_id"] == doc_id
                for r in self.doc_syncs.values()
            ):
                raise _FakeUniqueViolation("UNIQUE (base_url, dataset_id, ragflow_document_id) violation")
            self.doc_syncs[(tenant_id, source_id, rev)] = {
                "tenant_id": tenant_id,
                "source_id": source_id,
                "revision": rev,
                "instance_id": inst,
                "dataset_id": ds,
                "base_url": norm_url,
                "operation_key": op_key,
                "upload_state": upload_state,
                "metadata_synced": bool(metadata_synced),
                "parse_state": parse_state,
                "parse_attempt": int(parse_attempt),
                "reconcile_version": 0,
                "ragflow_document_id": doc_id,
                "store_id": store_id,
                "channel": channel,
                "service_id": service_id,
                "language": language,
                "purpose": purpose,
                "source_context_purpose": sc_purpose,
                "visibility": visibility,
                "source_mode": source_mode,
                "snapshot_verified": bool(snapshot_verified),
                "snapshot_size": snapshot_size,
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
        if norm.startswith("SELECT RAGFLOW_DOCUMENT_ID FROM RAGFLOW_DOCUMENT_SYNC"):
            inst, ds, base_url, tenant_id, source_id, rev = params
            rows = [
                (d["ragflow_document_id"],)
                for d in self.doc_syncs.values()
                if d["instance_id"] == inst
                and d["dataset_id"] == ds
                and d["base_url"] == base_url
                and d["ragflow_document_id"] is not None
                and not (d["tenant_id"] == tenant_id and d["source_id"] == source_id and d["revision"] == rev)
            ]
            return _FakeCursor(rows)
        if "FROM RAGFLOW_DOCUMENT_SYNC D JOIN SOURCE_VERSION V" in norm and "D.INSTANCE_ID" in norm:
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            sv = self.source_versions.get((tenant_id, source_id, rev))
            if not d or not sv:
                return _FakeCursor([])
            allowed = self._is_source_allowed(tenant_id, source_id, rev, "DERIVE")
            return _FakeCursor([(
                d["instance_id"],
                d["dataset_id"],
                d["base_url"],
                d["ragflow_document_id"],
                d["upload_state"],
                d["store_id"],
                d["channel"],
                d["service_id"],
                d["language"],
                d["purpose"],
                d["source_context_purpose"],
                d["visibility"],
                d["document_name"],
                d["source_uri"],
                d["source_hash"],
                d["index_state"],
                d["revoked_at"],
                sv["source_revision"],
                sv["usage"],
                sv["confirmed"],
                allowed,
                d["operation_key"],
                d["source_mode"],
                d["snapshot_verified"],
                d["snapshot_size"],
                d["parse_state"],
                d["parse_attempt"],
                d["reconcile_version"],
            )])
        if "FROM RAGFLOW_DOCUMENT_SYNC D JOIN SOURCE_VERSION V" in norm:
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            sv = self.source_versions.get((tenant_id, source_id, rev))
            if not d or not sv:
                return _FakeCursor([])
            allowed = self._is_source_allowed(tenant_id, source_id, rev, "DERIVE")
            return _FakeCursor([(
                d["operation_key"],
                d["base_url"],
                d["upload_state"],
                d["ragflow_document_id"],
                d["index_state"],
                d["revoked_at"],
                sv["usage"],
                sv["confirmed"],
                allowed,
                d["snapshot_verified"],
                d["parse_state"],
                d["parse_attempt"],
                d["indexed_at"],
                d["reconcile_version"],
            )])
        if norm.startswith("SELECT OPERATION_KEY, BASE_URL, UPLOAD_STATE, RAGFLOW_DOCUMENT_ID, INDEX_STATE, REVOKED_AT"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            if not d:
                return _FakeCursor([])
            return _FakeCursor([(
                d["operation_key"],
                d["base_url"],
                d["upload_state"],
                d["ragflow_document_id"],
                d["index_state"],
                d["revoked_at"],
                d["metadata_synced"],
                d["parse_state"],
                d["parse_attempt"],
                d["reconcile_version"],
            )])
        if norm.startswith("SELECT OPERATION_KEY, BASE_URL, RAGFLOW_DOCUMENT_ID, INDEX_STATE, DELETE_RECEIPT FROM RAGFLOW_DOCUMENT_SYNC"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            if not d:
                return _FakeCursor([])
            return _FakeCursor([(d["operation_key"], d["base_url"], d["ragflow_document_id"], d["index_state"], d["delete_receipt"])])
        if norm.startswith("SELECT OPERATION_KEY, BASE_URL, RAGFLOW_DOCUMENT_ID, INDEX_STATE, DELETE_RECEIPT, DELETED_AT FROM RAGFLOW_DOCUMENT_SYNC"):
            d = self.doc_syncs.get(tuple(params))
            return _FakeCursor([] if not d else [(
                d["operation_key"], d["base_url"], d["ragflow_document_id"], d["index_state"], d["delete_receipt"], d["deleted_at"],
            )])
        if norm.startswith("SELECT DELETED_AT, SNAPSHOT_SIZE FROM RAGFLOW_DOCUMENT_SYNC"):
            d = self.doc_syncs[tuple(params)]
            return _FakeCursor([(d["deleted_at"], d["snapshot_size"])])
        if norm.startswith("SELECT INSTANCE_ID, DATASET_ID, BASE_URL, RAGFLOW_DOCUMENT_ID, UPLOAD_STATE, SOURCE_CONTEXT_PURPOSE"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            if not d:
                return _FakeCursor([])
            return _FakeCursor([(
                d["instance_id"],
                d["dataset_id"],
                d["base_url"],
                d["ragflow_document_id"],
                d["upload_state"],
                d["source_context_purpose"],
                d["operation_key"],
                d["document_name"],
                d["source_hash"],
                d["index_state"],
                d["delete_receipt"],
            )])
        if norm.startswith("SELECT INSTANCE_ID, DATASET_ID, BASE_URL, RAGFLOW_DOCUMENT_ID, INDEX_STATE, DELETE_RECEIPT"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs.get((tenant_id, source_id, rev))
            if not d:
                return _FakeCursor([])
            return _FakeCursor([(
                d["instance_id"],
                d["dataset_id"],
                d["base_url"],
                d["ragflow_document_id"],
                d["index_state"],
                d["delete_receipt"],
                d["operation_key"],
                d["document_name"],
                d["source_hash"],
                d["upload_state"],
            )])
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET RAGFLOW_DOCUMENT_ID = %S, UPLOAD_STATE = 'UPLOADED', METADATA_SYNCED = %S, PARSE_STATE = %S, PARSE_ATTEMPT = %S, RECONCILE_VERSION = CASE WHEN RECONCILE_VERSION > 0 THEN RECONCILE_VERSION + 1 ELSE 0 END, INDEX_STATE = %S"):
            doc_id, metadata_synced, parse_state, parse_attempt, index_state, tenant_id, source_id, rev = params
            if parse_state in ("DISPATCHING", "UNKNOWN") and int(parse_attempt) < 1:
                raise RuntimeError("CHECK violation: parse_state DISPATCHING/UNKNOWN requires parse_attempt >= 1")
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["ragflow_document_id"] = doc_id
            d["upload_state"] = "UPLOADED"
            d["metadata_synced"] = bool(metadata_synced)
            d["parse_state"] = parse_state
            d["parse_attempt"] = int(parse_attempt)
            if int(d["reconcile_version"]) > 0:
                d["reconcile_version"] = int(d["reconcile_version"]) + 1
            d["index_state"] = index_state
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET RAGFLOW_DOCUMENT_ID = %S, UPLOAD_STATE = 'UPLOADED', METADATA_SYNCED = %S, PARSE_STATE = %S, PARSE_ATTEMPT = %S, INDEX_STATE = %S"):
            doc_id, metadata_synced, parse_state, parse_attempt, index_state, tenant_id, source_id, rev = params
            if parse_state in ("DISPATCHING", "UNKNOWN") and int(parse_attempt) < 1:
                raise RuntimeError("CHECK violation: parse_state DISPATCHING/UNKNOWN requires parse_attempt >= 1")
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["ragflow_document_id"] = doc_id
            d["upload_state"] = "UPLOADED"
            d["metadata_synced"] = bool(metadata_synced)
            d["parse_state"] = parse_state
            d["parse_attempt"] = int(parse_attempt)
            d["index_state"] = index_state
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET RAGFLOW_DOCUMENT_ID = %S, UPLOAD_STATE = 'UPLOADED', INDEX_STATE = %S"):
            doc_id, index_state, tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["ragflow_document_id"] = doc_id
            d["upload_state"] = "UPLOADED"
            d["index_state"] = index_state
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET RECONCILE_VERSION = RECONCILE_VERSION + 1"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            if d["upload_state"] != "UPLOADED" or not d["ragflow_document_id"]:
                raise RuntimeError("CHECK violation: reconcile_version > 0 requires UPLOADED with ragflow_document_id")
            d["reconcile_version"] = int(d["reconcile_version"]) + 1
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET PARSE_STATE = 'DISPATCHING', PARSE_ATTEMPT = PARSE_ATTEMPT + 1, RECONCILE_VERSION = CASE WHEN RECONCILE_VERSION > 0 THEN RECONCILE_VERSION + 1 ELSE 0 END, INDEX_STATE = 'LAGGING'"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["parse_state"] = "DISPATCHING"
            d["parse_attempt"] = int(d["parse_attempt"]) + 1
            if int(d["reconcile_version"]) > 0:
                d["reconcile_version"] = int(d["reconcile_version"]) + 1
            d["index_state"] = "LAGGING"
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET PARSE_STATE = 'DISPATCHING', PARSE_ATTEMPT = PARSE_ATTEMPT + 1, INDEX_STATE = 'LAGGING'"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["parse_state"] = "DISPATCHING"
            d["parse_attempt"] = int(d["parse_attempt"]) + 1
            d["index_state"] = "LAGGING"
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET PARSE_STATE = 'DISPATCHING', INDEX_STATE = 'LAGGING'"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["parse_state"] = "DISPATCHING"
            d["index_state"] = "LAGGING"
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET PARSE_STATE = %S, PARSE_ATTEMPT = %S"):
            parse_state, parse_attempt, tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            if (parse_state != "NOT_REQUESTED" or int(parse_attempt) > 0) and (
                d["upload_state"] != "UPLOADED" or not d["ragflow_document_id"]
            ):
                raise RuntimeError("CHECK violation: parse_state/parse_attempt requires UPLOADED with ragflow_document_id")
            if parse_state in ("DISPATCHING", "UNKNOWN") and int(parse_attempt) < 1:
                raise RuntimeError("CHECK violation: parse_state DISPATCHING/UNKNOWN requires parse_attempt >= 1")
            d["parse_state"] = parse_state
            d["parse_attempt"] = int(parse_attempt)
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET PARSE_STATE = %S"):
            parse_state, tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            if parse_state in ("DISPATCHING", "UNKNOWN") and int(d["parse_attempt"]) < 1:
                raise RuntimeError("CHECK violation: parse_state DISPATCHING/UNKNOWN requires parse_attempt >= 1")
            d["parse_state"] = parse_state
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET RAGFLOW_DOCUMENT_ID = %S, UPLOAD_STATE = 'UPLOADED'"):
            doc_id, tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["ragflow_document_id"] = doc_id
            d["upload_state"] = "UPLOADED"
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET REVOKED_AT = COALESCE"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["revoked_at"] = d["revoked_at"] or BASE_TIME
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET UPLOAD_STATE = 'UNKNOWN', INDEX_STATE = 'LAGGING'"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["upload_state"] = "UNKNOWN"
            d["index_state"] = "LAGGING"
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET UPLOAD_STATE = 'DISPATCHING', INDEX_STATE = 'LAGGING'"):
            tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["upload_state"] = "DISPATCHING"
            d["index_state"] = "LAGGING"
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET UPLOAD_STATE = %S"):
            upload_state, index_state, tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            d["upload_state"] = upload_state
            d["index_state"] = index_state
            return _FakeCursor()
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
                metadata_synced=True,
                parse_state="DONE",
                reconcile_version=(
                    int(d["reconcile_version"]) + 1
                    if "RECONCILE_VERSION = RECONCILE_VERSION + 1" in norm
                    else int(d["reconcile_version"])
                ),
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
        if "INDEXED_DATASET_ID = NULL" in norm:
            state, tenant_id, source_id, rev = params
            d = self.doc_syncs[(tenant_id, source_id, rev)]
            if "RECONCILE_VERSION = RECONCILE_VERSION + 1" in norm:
                if d["upload_state"] != "UPLOADED" or not d["ragflow_document_id"]:
                    raise RuntimeError("CHECK violation: reconcile_version > 0 requires UPLOADED with ragflow_document_id")
                d["reconcile_version"] = int(d["reconcile_version"]) + 1
            d.update(
                index_state=state,
                indexed_dataset_id=None,
                indexed_document_id=None,
                indexed_document_name=None,
                indexed_source_uri=None,
                indexed_source_hash=None,
                indexed_source_revision=None,
                indexed_revision=None,
                indexed_at=None,
            )
            return _FakeCursor()
        if norm.startswith("UPDATE RAGFLOW_DOCUMENT_SYNC SET INDEX_STATE = %S"):
            state, tenant_id, source_id, rev = params
            self.doc_syncs[(tenant_id, source_id, rev)]["index_state"] = state
            return _FakeCursor()
        if "FROM RAGFLOW_DOCUMENT_SYNC D JOIN RAGFLOW_TENANT_DATASET TD" in norm:
            tenant_id, inst_id, base_url, cred_ref = params
            rows = []
            for d in self.doc_syncs.values():
                if d["tenant_id"] != tenant_id:
                    continue
                if d["instance_id"] != inst_id:
                    continue
                if d["upload_state"] != "UPLOADED" or not d["ragflow_document_id"]:
                    continue
                td = self.datasets.get((tenant_id, d["instance_id"], d["dataset_id"]))
                sv = self.source_versions.get((tenant_id, d["source_id"], d["revision"]))
                if not td or not td["active"] or not sv:
                    continue
                if td["base_url"] != d["base_url"] or d["base_url"] != base_url or td["credential_ref"] != cred_ref:
                    continue
                read_allowed = self._is_source_allowed(tenant_id, d["source_id"], d["revision"], "READ")
                derive_allowed = self._is_source_allowed(tenant_id, d["source_id"], d["revision"], "DERIVE")
                rows.append((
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
                    read_allowed,
                    derive_allowed,
                    sv["observed_at"] <= BASE_TIME,
                    d["instance_id"],
                    d["document_name"],
                    d["source_mode"],
                    d["snapshot_verified"],
                ))
            return _FakeCursor(rows)
        raise AssertionError(f"未模擬的 SQL: {sql}")


class _FakeCtx:
    def __init__(self, db: _FakeDb, tenant: str, role: str = "MANAGER", actor: str | None = None):
        self.conn = db
        self.tenant = tenant
        self.actor = actor or str(uuid4())
        self.role = role

    def require(self, *roles: str) -> None:
        if self.role not in roles:
            raise PermissionError(f"角色 {self.role} 不符 {roles}")

    def audit(self, action: str, subject: str, **detail) -> None:
        UUID(subject)
        self.conn.audits.append((action, subject, detail))


class _FakeStoreSession:
    def __init__(self, db: _FakeDb, actor_id: str):
        self.conn = db
        self.actor = actor_id
        self._selected: tuple[tuple[str, str], str] | None = None

    def switch(self, tenant_id: str) -> tuple[str, str]:
        role = self.conn.roles.get((tenant_id, self.actor))
        if role is None:
            raise PermissionError("不屬於本組織")
        scope = (tenant_id, self.actor)
        self._selected = (scope, role)
        return scope

    @contextmanager
    def command(self, expected: tuple[str, str]):
        if not self._selected or self._selected[0] != expected:
            raise PermissionError("請重新選取據點")
        tenant_id, actor_id = expected
        current_role = self.conn.roles.get((tenant_id, actor_id))
        if current_role is None:
            raise PermissionError("據點或身分已失效")
        if current_role != self._selected[1]:
            raise PermissionError("成員授權已變更")
        self.conn.begin()
        ctx = _FakeCtx(self.conn, tenant_id, role=current_role, actor=actor_id)
        ctx.scope = expected
        try:
            yield ctx
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            ctx.conn = None  # type: ignore[assignment]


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


class _FakeEngine:
    """保存文件狀態的假引擎。查無檔名時比照 v1.1.0 回 ``code`` 102，而不是空清單。"""

    def __init__(self, docs: list[dict], *, before_send=None):
        self.docs = {doc["id"]: doc for doc in docs}
        self.before_send = before_send
        self.failures: dict[str, SyncHttpResponse | Exception] = {}
        self.delete_fails_silently = False
        self.calls: list[str] = []

    def send(self, request: SyncHttpRequest) -> SyncHttpResponse:
        self.calls.append(request.method)
        if self.before_send:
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
            doc_id = request.url.rsplit("/", 1)[1]
            if doc_id not in self.docs:
                return _sync_error("can't find this document")
            self.docs[doc_id]["status"] = "0"
            return _sync_ok({"id": doc_id})
        # v1.1.0 逐筆刪除失敗時只記錄並略過，仍回 ``code`` 0，僅 ``deleted`` 筆數不同。
        ids = [] if self.delete_fails_silently else json.loads(request.body)["ids"]
        return _sync_ok({"deleted": sum(self.docs.pop(doc_id, None) is not None for doc_id in ids)})


def _sync_error(message: str) -> SyncHttpResponse:
    return SyncHttpResponse(200, json.dumps({"code": 102, "message": message}).encode("utf-8"))


def _sync_absent(identifier: str) -> SyncHttpResponse:
    return _sync_error(f"you don't own the document {identifier}")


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
        self.db.roles[(self.tenant_a, self.ctx_a.actor)] = "MANAGER"
        self.db.roles[(self.tenant_a, self.viewer_a.actor)] = "VIEWER"
        self.session_a = _FakeStoreSession(self.db, self.ctx_a.actor)
        self.scope_a = self.session_a.switch(self.tenant_a)
        self.instance_id = "ragflow-shared-01"
        self.dataset_id = "ds-a"
        self.base_url = "http://ragflow.internal:9380"
        self.limits: dict[str, float] = {}
        self.cred_ref = "projects/demo/secrets/ragflow-a/versions/1"
        self.config = RagflowConfig(
            base_url=self.base_url,
            api_key_provider=lambda: "unit-test-only-key",
            instance_id=self.instance_id,
            credential_ref=self.cred_ref,
        )
        self.cred_resolver = lambda ref: "unit-test-only-key" if ref == self.cred_ref else "other-key"
        self.content = b"check-in starts at 15:00"
        self.payload = DocumentPayload(
            document_name="checkin.txt",
            source_uri="gs://travel-synthetic/a/checkin.txt",
            source_hash=sha256(self.content).hexdigest(),
            mode="local",
            content_bytes=self.content,
        )
        self._seed_source(
            self.source_id,
            1,
            source_revision="etag-v1",
            channel="LINE",
            service_id="room-deluxe",
            allow_derivation=True,
        )

    def _seed_source(
        self,
        source_id: str,
        revision: int,
        *,
        source_revision: str = "etag-v1",
        purpose: str = "guest_terms",
        channel: str = "LINE",
        service_id: str = "room-deluxe",
        allow_derivation: bool = True,
        valid_from: datetime = EFF_FROM,
        valid_to: datetime = EFF_UNTIL,
        confirmed: bool = True,
    ) -> None:
        self.db.source_versions[(self.tenant_a, source_id, revision)] = {
            "account_id": self.account_id,
            "source_revision": source_revision,
            "observed_at": BASE_TIME - timedelta(hours=1),
            "valid_until": None,
            "purpose": purpose,
            "usage": "ACTIVE",
            "confirmed": confirmed,
        }
        self.db.consents[(self.tenant_a, source_id, revision)] = {
            "granted": confirmed,
            "allow_derivation": allow_derivation,
            "allowed_until": EFF_UNTIL,
        }
        self.db.context_facts.append({
            "tenant_id": self.tenant_a,
            "source_id": source_id,
            "revision": revision,
            "service": service_id,
            "channel": channel,
            "predicate": "description",
            "valid_from": valid_from,
            "valid_to": valid_to,
            "case_id": None,
        })

    def _seed_approval(
        self,
        *,
        approval_id: str | None = None,
        source_id: str | None = None,
        revision: int = 1,
        instance_id: str | None = None,
        dataset_id: str | None = None,
        channel: str = "LINE",
        service_id: str = "room-deluxe",
        language: str = "zh-TW",
        purpose: str = "POLICY",
        source_context_purpose: str = "guest_terms",
        visibility: str = "traveler_visible",
        payload: DocumentPayload | None = None,
        approved_at: datetime = EFF_FROM,
        expires_at: datetime = EFF_UNTIL,
        effective_from: datetime = EFF_FROM,
        effective_until: datetime = EFF_UNTIL,
    ) -> str:
        aid = approval_id or str(uuid4())
        did = str(uuid4())
        p = payload or self.payload
        body = ragflow_sync.build_sync_approval_payload(
            tenant_id=self.tenant_a,
            store_id=self.tenant_a,
            source_id=source_id or self.source_id,
            revision=revision,
            instance_id=instance_id or self.instance_id,
            dataset_id=dataset_id or self.dataset_id,
            channel=channel,
            service_id=service_id,
            language=language,
            purpose=purpose,
            source_context_purpose=source_context_purpose,
            visibility=visibility,
            source_mode=p.mode,
            source_uri=p.source_uri,
            actual_source_uri=p.effective_source_uri,
            source_hash=p.source_hash,
            document_name=p.document_name,
            effective_from=effective_from,
            effective_until=effective_until,
        )
        phash = canonical_payload_hash(body)
        self.db.decision_requests[(self.tenant_a, did, 1)] = {
            "status": "APPROVED",
            "decision_type": ragflow_sync.RAGFLOW_SYNC_DECISION_TYPE,
            "display_payload": body,
            "payload_hash": phash,
            "target_revision": revision,
            "expires_at": expires_at,
        }
        self.db.approval_records[(self.tenant_a, aid)] = {
            "decision_id": did,
            "reviewed_revision": 1,
            "approved_payload": body,
            "payload_hash": phash,
            "policy_version": ragflow_sync.RAGFLOW_SYNC_POLICY_VERSION,
            "approved_at": approved_at,
            "expires_at": expires_at,
        }
        return aid

    def _register_default_dataset(self) -> None:
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=self.cred_ref,
            base_url=self.base_url,
            embedding_model="BAAI/bge-m3@BAAI",
        )

    def _boundary(
        self,
        tenant: str | None = None,
        instance_id: str | None = None,
        dataset_id: str | None = None,
        base_url: str | None = None,
        credential_ref: str | None = None,
        isolation_mode: str = "DEDICATED_DATASET",
    ) -> TenantInstanceBoundary:
        return TenantInstanceBoundary(
            tenant_id=tenant or self.tenant_a,
            instance_id=instance_id or self.instance_id,
            dataset_id=dataset_id or self.dataset_id,
            base_url=base_url or self.base_url,
            api_key="unit-test-only-key",
            credential_ref=credential_ref or self.cred_ref,
            isolation_mode=isolation_mode,
            **self.limits,
        )

    def _op_key(self, source_id: str | None = None, revision: int = 1) -> str:
        return ragflow_sync.build_sync_operation_key(
            tenant_id=self.tenant_a,
            source_id=source_id or self.source_id,
            revision=revision,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
        )

    def _remote_name(
        self,
        document_name: str | None = None,
        *,
        source_id: str | None = None,
        revision: int = 1,
    ) -> str:
        return ragflow_sync.build_remote_document_name(
            document_name or self.payload.document_name,
            self._op_key(source_id=source_id, revision=revision),
        )

    def _remote_doc(
        self,
        doc_id: str = "doc-a-1",
        *,
        dataset_id: str | None = None,
        document_name: str | None = None,
        source_id: str | None = None,
        revision: int = 1,
        source_revision: str = "etag-v1",
        source_uri: str | None = None,
        source_hash: str | None = None,
        source_mode: str = "local",
        channel: str = "LINE",
        service_id: str = "room-deluxe",
        language: str = "zh-TW",
        purpose: str = "POLICY",
        source_context_purpose: str = "guest_terms",
        visibility: str = "traveler_visible",
        status: str | int | None = "1",
        run: str | None = None,
        ingestion_status: str | None = None,
        size: int | None = None,
        source_type: str | None = None,
        content_sha256: str | None = None,
        operation_key: str | None = None,
        meta_override: dict | None = None,
    ) -> dict:
        sid = source_id or self.source_id
        op_key = operation_key or self._op_key(source_id=sid, revision=revision)
        meta = {
            "operation_key": op_key,
            "tenant_id": self.tenant_a,
            "store_id": self.tenant_a,
            "source_id": sid,
            "revision": revision,
            "source_revision": source_revision,
            "source_mode": source_mode,
            "source_uri": source_uri or self.payload.source_uri,
            "source_hash": source_hash or self.payload.source_hash,
            "channel": channel,
            "service_id": service_id,
            "language": language,
            "purpose": purpose,
            "source_context_purpose": source_context_purpose,
            "visibility": visibility,
        }
        if meta_override is not None:
            meta.update(meta_override)
        doc: dict = {
            "id": doc_id,
            "dataset_id": dataset_id or self.dataset_id,
            "name": document_name or ragflow_sync.build_remote_document_name(self.payload.document_name, op_key),
            "size": len(self.content) if size is None else size,
            "chunk_count": 2,
            "meta_fields": meta,
        }
        if ingestion_status is not None:
            doc["ingestion_status"] = ingestion_status
            if run is not None:
                doc["run"] = run
        else:
            doc["run"] = "DONE" if run is None else run
        if source_type is not None:
            doc["source_type"] = source_type
        if content_sha256 is not None:
            doc["content_sha256"] = content_sha256
        if status is not None:
            doc["status"] = status
        return doc

    def test_full_lifecycle_sync_reconcile_search_cross_tenant_and_withdraw_recovery(self) -> None:
        # 1. VIEWER 不可登記 dataset
        with self.assertRaises(PermissionError):
            ragflow_sync.register_tenant_dataset(
                self.viewer_a,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                isolation_mode="DEDICATED_DATASET",
                credential_ref=self.cred_ref,
                base_url=self.base_url,
                embedding_model="BAAI/bge-m3@BAAI",
            )

        self._register_default_dataset()
        self.assertEqual(len(ragflow_sync.list_tenant_datasets(self.ctx_a)), 1)
        aid = self._seed_approval(approval_id=self.approval_id)

        # 2. 同步上傳 → 初始狀態必為 PENDING，operation_key 與 upload_state 已持久化
        sync_transport = _SyncFakeTransport(
            [
                _sync_ok([{"id": "doc-a-1"}]),
                _sync_ok({"id": "doc-a-1"}),
                _sync_ok({}),
            ]
        )
        ing = RagflowIngestionConnector(self._boundary(), transport=sync_transport)
        synced = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=ing,
            now=BASE_TIME,
        )
        self.assertEqual(synced["status"], "SUCCEEDED")
        self.assertEqual(synced["index_state"], "PENDING")
        self.assertEqual(synced["upload_state"], "UPLOADED")
        row = self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]
        self.assertIsNone(row["indexed_dataset_id"])
        self.assertTrue(row["operation_key"].startswith("ragflow-sync:"))

        # 3. 對帳前檢索必回 INDEX_LAG 且零外部檢索傳輸
        ret_empty = _RetrievalFakeTransport([])
        lag_out = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            service_id="room-deluxe",
            language="zh-TW",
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

        # 5. 對帳遠端 DONE + status='1' + 完整 meta_fields → 寫入全部 8 欄 indexed_* provenance
        rec_transport = _SyncFakeTransport([_sync_ok({"docs": [self._remote_doc()]})])
        rec_ing = RagflowIngestionConnector(self._boundary(), transport=rec_transport)
        reconciled = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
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
            "document_keyword": self._remote_name(),
            "dataset_id": self.dataset_id,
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
        wd_transport = _SyncFakeTransport([_sync_ok({}), SyncHttpResponse(503, b"service unavailable")])
        wd_ing = RagflowIngestionConnector(self._boundary(), transport=wd_transport)
        wd_res = ragflow_sync.withdraw_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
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
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
            revision=1,
            ingestion_connector=rec_ing,
            now=BASE_TIME,
        )
        self.assertEqual(skip_rec["status"], "SKIPPED_WITHDRAWN")
        self.assertEqual(self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["index_state"], "WITHDRAW_PENDING")

        # 8. 重試刪除成功 → DELETED
        retry_transport = _SyncFakeTransport([_sync_ok({}), _sync_ok({}), _sync_absent("doc-a-1")])
        retry_ing = RagflowIngestionConnector(self._boundary(), transport=retry_transport)
        retried = ragflow_sync.retry_pending_delete(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            ingestion_connector=retry_ing,
        )
        self.assertEqual(retried["index_state"], "DELETED")
        self.assertTrue(retried["deleted"])

    def test_f1_rejects_mismatched_endpoint_and_credential_with_zero_egress(self) -> None:
        self._register_default_dataset()
        aid = self._seed_approval(approval_id=self.approval_id)
        ing = RagflowIngestionConnector(
            self._boundary(),
            transport=_SyncFakeTransport([_sync_ok([{"id": "doc-a-1"}]), _sync_ok({"id": "doc-a-1"}), _sync_ok({})]),
        )
        ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=ing,
            now=BASE_TIME,
        )

        # Codex 重現轉回歸：換成 http://different.invalid / 缺 credential_ref / 錯 credential_ref 必拒且零外送
        for bad_cfg in (
            RagflowConfig(base_url="http://different.invalid", api_key_provider=lambda: "k", instance_id=self.instance_id, credential_ref=self.cred_ref),
            RagflowConfig(base_url=self.base_url, api_key_provider=lambda: "k"),
            RagflowConfig(base_url=self.base_url, api_key_provider=lambda: "k", instance_id=self.instance_id, credential_ref="projects/other/secrets/wrong"),
            RagflowConfig(base_url=self.base_url, api_key_provider=lambda: "k", instance_id="wrong-instance", credential_ref=self.cred_ref),
        ):
            ret_tr = _RetrievalFakeTransport([])
            with self.assertRaises(PermissionError):
                ragflow_sync.knowledge_search(
                    self.viewer_a,
                    channel="LINE",
                    purpose="POLICY",
                    visibility="traveler_visible",
                    query="幾點入住",
                    config=bad_cfg,
                    transport=ret_tr,
                    clock=lambda: BASE_TIME,
                )
            self.assertEqual(len(ret_tr.requests), 0)

        # 寫入／對帳／撤回邊界不符（base_url / credential_ref / isolation_mode）皆拒絕且零外送
        for bad_boundary in (
            self._boundary(base_url="http://different.invalid"),
            self._boundary(credential_ref="projects/other/secrets/wrong"),
            self._boundary(isolation_mode="DEDICATED_INSTANCE"),
        ):
            tr = _SyncFakeTransport([])
            bad_ing = RagflowIngestionConnector(bad_boundary, transport=tr)
            with self.assertRaises(PermissionError):
                ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=self.source_id,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=bad_ing,
                    now=BASE_TIME,
                )
            with self.assertRaises(PermissionError):
                ragflow_sync.withdraw_source_document(
                    self.session_a,
                    self.scope_a,
                    source_id=self.source_id,
                    require_index_change=False,
                    revision=1,
                    purpose="guest_terms",
                    reason="test",
                    ingestion_connector=bad_ing,
                    withdraw_governance=False,
                )
            self.assertEqual(len(tr.requests), 0)

        # 多實例租戶未指定 instance_id 查詢必拒；指定 instance_id 依登記解析並隔離
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id="ragflow-ded-a",
            dataset_id="ds-ded-a",
            isolation_mode="DEDICATED_INSTANCE",
            credential_ref="projects/demo/secrets/ded-a/versions/1",
            base_url="https://ragflow-ded-a.internal",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        with self.assertRaises(PermissionError):
            ragflow_sync.knowledge_search(
                self.viewer_a,
                channel="LINE",
                purpose="POLICY",
                visibility="traveler_visible",
                query="幾點入住",
                credential_resolver=self.cred_resolver,
                transport=_RetrievalFakeTransport([]),
                clock=lambda: BASE_TIME,
            )
        ded_out = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            instance_id="ragflow-ded-a",
            credential_resolver=lambda ref: "ded-key",
            transport=_RetrievalFakeTransport([]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(ded_out.status, "NO_ANSWER")

    def test_f2_remote_disabled_missing_or_drifted_metadata_blocks_citation_and_recovers(self) -> None:
        self._register_default_dataset()
        aid = self._seed_approval(approval_id=self.approval_id)
        sync_ing = RagflowIngestionConnector(
            self._boundary(),
            transport=_SyncFakeTransport([_sync_ok([{"id": "doc-a-1"}]), _sync_ok({"id": "doc-a-1"}), _sync_ok({})]),
        )
        ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=sync_ing,
            now=BASE_TIME,
        )

        # Codex 重現轉回歸：漂移 source_hash + revision=99 + status='0' → 禁止 INDEXED、禁止引用
        bad_docs = [
            self._remote_doc(status="0", meta_override={"source_hash": "0" * 64, "revision": 99}),
            self._remote_doc(status="0"),
            self._remote_doc(status=None),
            self._remote_doc(document_name="renamed.txt"),
            self._remote_doc(meta_override={"operation_key": "ragflow-sync:wrong-op"}),
            {"id": "doc-a-1", "dataset_id": self.dataset_id, "name": self._remote_name(), "run": "DONE", "status": "1"},
        ]
        for bad_doc in bad_docs:
            rec = ragflow_sync.reconcile_document_index(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                require_index_change=False,
                revision=1,
                ingestion_connector=RagflowIngestionConnector(
                    self._boundary(), transport=_SyncFakeTransport([_sync_ok({"docs": [bad_doc]})])
                ),
                now=BASE_TIME,
            )
            self.assertEqual(rec["status"], "FAILED")
            self.assertEqual(rec["index_state"], "LAGGING")
            row = self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]
            self.assertIsNone(row["indexed_source_hash"])
            out = ragflow_sync.knowledge_search(
                self.viewer_a,
                channel="LINE",
                purpose="POLICY",
                visibility="traveler_visible",
                query="幾點入住",
                config=self.config,
                transport=_RetrievalFakeTransport([]),
                clock=lambda: BASE_TIME,
            )
            self.assertEqual(out.status, "UNKNOWN")
            self.assertEqual(out.reason_code, "INDEX_LAG")
            self.assertEqual(len(out.verified_citations), 0)

        # 恢復為合法啟用與匹配 metadata → INDEXED + FOUND
        ok_rec = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(), transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc()]})])
            ),
            now=BASE_TIME,
        )
        self.assertEqual(ok_rec["index_state"], "INDEXED")
        chunk = {
            "id": "chunk-1",
            "content": "入住時間為 15:00。",
            "document_id": "doc-a-1",
            "document_keyword": self._remote_name(),
            "dataset_id": self.dataset_id,
            "similarity": 0.9,
        }
        found = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=self.config,
            transport=_RetrievalFakeTransport([_ret_ok([chunk])]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(found.status, "FOUND")

        # 已 INDEXED 後遠端漂移停用 → 再對帳清除 8 欄 provenance 且停止引用
        drift_rec = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc(status="0")]})]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual(drift_rec["index_state"], "LAGGING")
        blocked = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=self.config,
            transport=_RetrievalFakeTransport([]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(blocked.status, "UNKNOWN")
        self.assertEqual(blocked.reason_code, "INDEX_LAG")

        # 版本更新 rev 1 -> rev 2：rev 2 遇舊版 hash 漂移禁引，修復後恢復並引用 rev 2
        content_v2 = b"check-in starts at 16:00"
        payload_v2 = DocumentPayload(
            document_name="checkin.txt",
            source_uri="gs://travel-synthetic/a/checkin.txt",
            source_hash=sha256(content_v2).hexdigest(),
            mode="local",
            content_bytes=content_v2,
        )
        self._seed_source(self.source_id, 2, source_revision="etag-v2", allow_derivation=True)
        aid_v2 = self._seed_approval(revision=2, payload=payload_v2)
        ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=2,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=payload_v2,
            approval_id=aid_v2,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok([{"id": "doc-a-2"}]), _sync_ok({"id": "doc-a-2"}), _sync_ok({})]),
            ),
            now=BASE_TIME,
        )
        stale_v2 = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
            revision=2,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc("doc-a-2", revision=2, source_revision="etag-v2", source_hash=self.payload.source_hash)]})
                ]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual(stale_v2["reason"], "REMOTE_PROVENANCE_DRIFT")
        fixed_v2 = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
            revision=2,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc("doc-a-2", revision=2, source_revision="etag-v2", source_hash=payload_v2.source_hash)]})
                ]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual(fixed_v2["index_state"], "INDEXED")
        chunk_v2 = {
            "id": "chunk-2",
            "content": "入住時間為 16:00。",
            "document_id": "doc-a-2",
            "document_keyword": self._remote_name(revision=2),
            "dataset_id": self.dataset_id,
            "similarity": 0.95,
        }
        found_v2 = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=self.config,
            transport=_RetrievalFakeTransport([_ret_ok([chunk_v2])]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(found_v2.status, "FOUND")
        self.assertEqual(found_v2.verified_citations[0].revision, 2)

    def test_f3_approval_revocation_derive_consent_and_context_fact_scope(self) -> None:
        self._register_default_dataset()
        empty_tr = _SyncFakeTransport([])
        ing = RagflowIngestionConnector(self._boundary(), transport=empty_tr)

        # 1. 隨機 approval UUID 必拒且零外送
        with self.assertRaises(PermissionError):
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=str(uuid4()),
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=ing,
                now=BASE_TIME,
            )

        # 2. 跨渠道 / 跨服務 / 超出 context_fact 有效期必拒
        wrong_channel_aid = self._seed_approval(channel="WEB")
        with self.assertRaises(PermissionError):
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="WEB",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=wrong_channel_aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=ing,
                now=BASE_TIME,
            )

        # 3. 僅讀同意（allow_derivation=False）必拒
        ro_source = str(uuid4())
        self._seed_source(ro_source, 1, allow_derivation=False)
        ro_aid = self._seed_approval(source_id=ro_source, revision=1)
        with self.assertRaises(PermissionError):
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=ro_source,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=ro_aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=ing,
                now=BASE_TIME,
            )

        # 4. 錯版批准（用 rev 1 的批准同步 rev 2）必拒
        rev1_aid = self._seed_approval(revision=1)
        self._seed_source(self.source_id, 2, source_revision="etag-v2", allow_derivation=True)
        with self.assertRaises(PermissionError):
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                revision=2,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=rev1_aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=ing,
                now=BASE_TIME,
            )
        self.assertEqual(len(empty_tr.requests), 0)

        # 5. rev 2 正常同步並 INDEXED 後撤銷批准 → 檢索立即回 NO_ANSWER（0 引用、0 外送）
        rev2_aid = self._seed_approval(revision=2)
        ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=2,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=rev2_aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok([{"id": "doc-rev2"}]), _sync_ok({"id": "doc-rev2"}), _sync_ok({})]),
            ),
            now=BASE_TIME,
        )
        ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
            revision=2,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc("doc-rev2", revision=2, source_revision="etag-v2")]})
                ]),
            ),
            now=BASE_TIME,
        )
        self.db.approval_revocations.append({
            "tenant_id": self.tenant_a,
            "approval_id": rev2_aid,
            "effective_at": BASE_TIME - timedelta(minutes=1),
        })
        ret_tr = _RetrievalFakeTransport([])
        after_revoke = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="幾點入住",
            config=self.config,
            transport=ret_tr,
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(after_revoke.status, "NO_ANSWER")
        self.assertEqual(len(ret_tr.requests), 0)

    def test_f4_pre_io_operation_key_unknown_reconcile_and_zero_duplicate_upload(self) -> None:
        self._register_default_dataset()
        aid = self._seed_approval(approval_id=self.approval_id)
        op_key = self._op_key()
        remote_name = self._remote_name()

        # 1. 上傳遠端成功但回應遺失（TimeoutError）→ 資料庫已耐久保存 operation_key 與 upload_state='UNKNOWN'
        lost_tr = _SyncFakeTransport([TimeoutError("response lost")])
        lost_res = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=lost_tr),
            now=BASE_TIME,
        )
        self.assertEqual(lost_res["status"], "UNKNOWN")
        self.assertEqual(lost_res["upload_state"], "UNKNOWN")
        self.assertIsNone(lost_res["ragflow_document_id"])
        self.assertEqual(lost_tr.requests[0].headers.get("X-Idempotency-Key"), op_key)
        self.assertIn(remote_name.encode("utf-8"), lost_tr.requests[0].body or b"")
        row = self.db.committed_doc_syncs[(self.tenant_a, self.source_id, 1)]
        self.assertEqual(row["upload_state"], "UNKNOWN")
        self.assertEqual(row["index_state"], "LAGGING")
        self.assertEqual(row["operation_key"], lost_res["operation_key"])

        # 2. 對帳本身逾時 → 保持 UNKNOWN，絕不重傳 POST
        rec_fail_tr = _SyncFakeTransport([TimeoutError("list timeout")])
        rec_fail = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=rec_fail_tr),
            now=BASE_TIME,
        )
        self.assertEqual(rec_fail["status"], "UNKNOWN")
        self.assertEqual([r.method for r in rec_fail_tr.requests], ["GET"])

        # 3. 重試對帳找到確證遠端檔名 doc-a-1 → 零重複 POST /documents，直接補 PATCH + POST /chunks 收斂為 PENDING
        retry_tr = _SyncFakeTransport([
            _sync_ok({"docs": [{"id": "doc-a-1", "name": remote_name, "size": len(self.content)}]}),
            _sync_ok({"id": "doc-a-1"}),
            _sync_ok({}),
        ])
        retry_res = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=retry_tr),
            now=BASE_TIME,
        )
        self.assertEqual(retry_res["status"], "SUCCEEDED")
        self.assertEqual(retry_res["ragflow_document_id"], "doc-a-1")
        self.assertEqual(retry_res["index_state"], "PENDING")
        # 驗證零重複上傳：僅 GET list -> PATCH metadata -> POST chunks，沒有第二個 POST /documents
        self.assertEqual([r.method for r in retry_tr.requests], ["GET", "PATCH", "POST"])
        self.assertFalse(
            any(r.method == "POST" and "/documents" in r.url for r in retry_tr.requests)
        )
        patch_body = json.loads((retry_tr.requests[1].body or b"{}").decode("utf-8"))
        self.assertEqual(patch_body["meta_fields"]["operation_key"], op_key)
        self.assertEqual(patch_body["meta_fields"]["document_name"], self.payload.document_name)

        # 4. 同一版本再次重跑 → 冪等回 ALREADY_SYNCED，零外部請求、零 PK 衝突
        noop_tr = _SyncFakeTransport([])
        again = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=noop_tr),
            now=BASE_TIME,
        )
        self.assertEqual(again["status"], "SUCCEEDED")
        self.assertEqual(again["reason"], "ALREADY_SYNCED")
        self.assertEqual(len(noop_tr.requests), 0)

    def _enter_unknown_state(self) -> tuple[str, str, str]:
        self._register_default_dataset()
        aid = self._seed_approval(approval_id=self.approval_id)
        lost_tr = _SyncFakeTransport([TimeoutError("response lost")])
        lost = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=lost_tr),
            now=BASE_TIME,
        )
        self.assertEqual(lost["status"], "UNKNOWN")
        return aid, self._op_key(), self._remote_name()

    def test_f4_reopen1_tx_separation_crash_durability_and_identity_recheck(self) -> None:
        self._register_default_dataset()
        aid = self._seed_approval(approval_id=self.approval_id)
        op_key = self._op_key()
        remote_name = self._remote_name()
        observed: dict = {"post_count": 0, "tx_idle": None, "committed_before_post": None}

        class _CrashAfterAcceptTransport:
            def __init__(self, db: _FakeDb, key: tuple[str, str, int], expected_len: int):
                self._db = db
                self._key = key
                self._expected_len = expected_len

            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                if req.method == "POST" and "/documents" in req.url:
                    observed["post_count"] += 1
                    observed["tx_idle"] = not self._db.in_transaction
                    observed["committed_before_post"] = copy.deepcopy(self._db.committed_doc_syncs.get(self._key))
                    observed["idempotency_header"] = req.headers.get("X-Idempotency-Key")
                    observed["has_remote_name"] = remote_name.encode("utf-8") in (req.body or b"")
                    raise RuntimeError("crash after remote accept")
                if req.method == "GET" and "/documents" in req.url:
                    return _sync_ok({"docs": [{"id": "doc-crash-1", "name": remote_name, "size": self._expected_len}]})
                if req.method == "PATCH":
                    return _sync_ok({"id": "doc-crash-1"})
                return _sync_ok({})

        row_key = (self.tenant_a, self.source_id, 1)
        crash_ing = RagflowIngestionConnector(
            self._boundary(), transport=_CrashAfterAcceptTransport(self.db, row_key, len(self.content))
        )
        with self.assertRaises(RuntimeError):
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=crash_ing,
                now=BASE_TIME,
            )

        # POST 發生時 TX1 已提交且連線 IDLE，本地崩潰不回滾 DISPATCHING / operation_key
        self.assertTrue(observed["tx_idle"])
        self.assertIsNotNone(observed["committed_before_post"])
        self.assertEqual(observed["committed_before_post"]["upload_state"], "DISPATCHING")
        self.assertEqual(observed["committed_before_post"]["operation_key"], op_key)
        self.assertEqual(observed["idempotency_header"], op_key)
        self.assertTrue(observed["has_remote_name"])
        self.assertEqual(self.db.committed_doc_syncs[row_key]["upload_state"], "DISPATCHING")
        self.assertEqual(observed["post_count"], 1)

        # 重開同步 → 先對帳接回既有遠端文件，POST /documents 總數仍為 1
        rec_tr = _SyncFakeTransport([
            _sync_ok({"docs": [{"id": "doc-crash-1", "name": remote_name, "size": len(self.content)}]}),
            _sync_ok({"id": "doc-crash-1"}),
            _sync_ok({}),
        ])
        recovered = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=rec_tr),
            now=BASE_TIME,
        )
        self.assertEqual(recovered["status"], "SUCCEEDED")
        self.assertEqual(recovered["ragflow_document_id"], "doc-crash-1")
        self.assertEqual(recovered["index_state"], "PENDING")
        self.assertEqual([r.method for r in rec_tr.requests], ["GET", "PATCH", "POST"])
        self.assertEqual(observed["post_count"], 1)

        # 拒絕傳入 ExecutionContext 或於未提交交易內呼叫且零外送
        noop_tr = _SyncFakeTransport([])
        noop_ing = RagflowIngestionConnector(self._boundary(), transport=noop_tr)
        with self.assertRaises(TypeError):
            ragflow_sync.sync_source_document(
                self.ctx_a,
                self.scope_a,
                source_id=self.source_id,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=noop_ing,
                now=BASE_TIME,
            )
        self.assertEqual(noop_tr.requests, [])

        # Phase 2 期間角色降權 → TX2 重開 command 必須拒絕
        src2 = str(uuid4())
        self._seed_source(src2, 1, allow_derivation=True)
        aid2 = self._seed_approval(source_id=src2, revision=1)
        actor2 = str(uuid4())
        self.db.roles[(self.tenant_a, actor2)] = "MANAGER"
        session2 = _FakeStoreSession(self.db, actor2)
        scope2 = session2.switch(self.tenant_a)

        class _DemoteDuringIoTransport:
            def __init__(self, db: _FakeDb, tenant: str, actor: str):
                self._db = db
                self._tenant = tenant
                self._actor = actor

            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                if req.method == "POST" and "/documents" in req.url:
                    self._db.roles[(self._tenant, self._actor)] = "VIEWER"
                    return _sync_ok([{"id": "doc-demoted"}])
                return _sync_ok({"id": "doc-demoted"})

        with self.assertRaises(PermissionError):
            ragflow_sync.sync_source_document(
                session2,
                scope2,
                source_id=src2,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid2,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=RagflowIngestionConnector(
                    self._boundary(), transport=_DemoteDuringIoTransport(self.db, self.tenant_a, actor2)
                ),
                now=BASE_TIME,
            )
        # 意圖列仍耐久留存 DISPATCHING，可供具權限主管後續對帳
        self.assertEqual(self.db.committed_doc_syncs[(self.tenant_a, src2, 1)]["upload_state"], "DISPATCHING")

    def test_f4_reopen2_delayed_visibility_keeps_unknown_without_repost(self) -> None:
        aid, _op_key, remote_name = self._enter_unknown_state()

        # 單次 list 回 docs=[]（延遲可見）→ 保持 UNKNOWN，禁止第二次 POST / PATCH / chunks
        empty_tr = _SyncFakeTransport([_sync_ok({"docs": []})])
        res = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=empty_tr),
            now=BASE_TIME,
        )
        self.assertEqual(res["status"], "UNKNOWN")
        self.assertEqual(res["reason"], "REMOTE_DOCUMENT_NOT_CONFIRMED")
        self.assertEqual([r.method for r in empty_tr.requests], ["GET"])
        self.assertEqual(self.db.committed_doc_syncs[(self.tenant_a, self.source_id, 1)]["upload_state"], "UNKNOWN")

        # 待遠端清單終於出現確證檔名後再重試 → 零重複上傳直接收斂 PENDING
        later_tr = _SyncFakeTransport([
            _sync_ok({"docs": [{"id": "doc-delayed-1", "name": remote_name, "size": len(self.content)}]}),
            _sync_ok({"id": "doc-delayed-1"}),
            _sync_ok({}),
        ])
        later = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=later_tr),
            now=BASE_TIME,
        )
        self.assertEqual(later["status"], "SUCCEEDED")
        self.assertEqual(later["ragflow_document_id"], "doc-delayed-1")
        self.assertEqual([r.method for r in later_tr.requests], ["GET", "PATCH", "POST"])

    def test_f4_reopen2_same_name_unrelated_rejected_and_meta_op_key_confirmed(self) -> None:
        aid, op_key, _remote_name = self._enter_unknown_state()

        # 同名無 metadata、及含 metadata 但缺/錯 operation_key 皆不得命中，零 PATCH / chunks / POST
        for candidate in (
            {"id": "unrelated", "name": "checkin.txt", "size": len(self.content)},
            {
                "id": "unrelated-meta",
                "name": "checkin.txt",
                "size": len(self.content),
                "meta_fields": {"source_hash": self.payload.source_hash, "revision": 1},
            },
            {
                "id": "wrong-op",
                "name": "checkin.txt",
                "size": len(self.content),
                "meta_fields": {"operation_key": "ragflow-sync:other-op", "source_hash": self.payload.source_hash, "revision": 1},
            },
        ):
            tr = _SyncFakeTransport([_sync_ok({"docs": [candidate]})])
            res = ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr),
                now=BASE_TIME,
            )
            self.assertEqual(res["status"], "UNKNOWN")
            self.assertEqual(res["reason"], "REMOTE_DOCUMENT_NOT_CONFIRMED")
            self.assertIsNone(res["ragflow_document_id"])
            self.assertEqual([r.method for r in tr.requests], ["GET"])

        # 帶確證 operation_key 之 meta_fields（即使檔名不同）可正確接回
        confirmed_tr = _SyncFakeTransport([
            _sync_ok({
                "docs": [{
                    "id": "doc-confirmed-meta",
                    "name": "renamed-by-server.txt",
                    "meta_fields": {
                        "operation_key": op_key,
                        "source_hash": self.payload.source_hash,
                        "revision": 1,
                    },
                }]
            }),
            _sync_ok({"id": "doc-confirmed-meta"}),
            _sync_ok({}),
        ])
        confirmed = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=confirmed_tr),
            now=BASE_TIME,
        )
        self.assertEqual(confirmed["status"], "SUCCEEDED")
        self.assertEqual(confirmed["ragflow_document_id"], "doc-confirmed-meta")
        self.assertEqual([r.method for r in confirmed_tr.requests], ["GET", "PATCH", "POST"])

    def test_f4_reopen2_withdraw_from_unknown_blocks_wrong_delete_and_preserves_pending(self) -> None:
        _aid, _op_key, remote_name = self._enter_unknown_state()

        # 1. 同名 size=999999 無 metadata → 禁止 PATCH/DELETE unrelated，維持 WITHDRAW_PENDING
        wrong_tr = _SyncFakeTransport([
            _sync_ok({"docs": [{"id": "unrelated", "name": "checkin.txt", "size": 999999}]}),
        ])
        wd = ragflow_sync.withdraw_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
            revision=1,
            purpose="guest_terms",
            reason="撤回來源",
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=wrong_tr),
            withdraw_governance=False,
        )
        self.assertEqual(wd["index_state"], "WITHDRAW_PENDING")
        self.assertFalse(wd["deleted"])
        self.assertIsNone(wd["receipt"])
        self.assertEqual([r.method for r in wrong_tr.requests], ["GET"])
        row = self.db.committed_doc_syncs[(self.tenant_a, self.source_id, 1)]
        self.assertEqual(row["index_state"], "WITHDRAW_PENDING")
        self.assertIsNotNone(row["revoked_at"])

        # 2. retry_pending_delete 遇清單為空（延遲可見）→ 不可宣稱 DELETED，維持 WITHDRAW_PENDING
        empty_tr = _SyncFakeTransport([_sync_ok({"docs": []})])
        retry_empty = ragflow_sync.retry_pending_delete(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=empty_tr),
        )
        self.assertEqual(retry_empty["index_state"], "WITHDRAW_PENDING")
        self.assertFalse(retry_empty["deleted"])
        self.assertIsNone(retry_empty["receipt"])
        self.assertEqual([r.method for r in empty_tr.requests], ["GET"])

        # 3. 刪除 I/O 崩潰不回滾 TX1 之 WITHDRAW_PENDING 與 revoked_at
        class _CrashDeleteTransport:
            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                raise RuntimeError("crash during withdraw delete")

        with self.assertRaises(RuntimeError):
            ragflow_sync.retry_pending_delete(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                revision=1,
                ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=_CrashDeleteTransport()),
            )
        self.assertEqual(self.db.committed_doc_syncs[(self.tenant_a, self.source_id, 1)]["index_state"], "WITHDRAW_PENDING")

        # 4. 清單出現確證綁定檔名之 doc-a-1 → 僅停用與刪除該文件，回 DELETED
        confirm_tr = _SyncFakeTransport([
            _sync_ok({"docs": [{"id": "doc-a-1", "name": remote_name, "size": len(self.content)}]}),
            _sync_ok({"id": "doc-a-1"}),
            _sync_ok({}),
            _sync_absent("doc-a-1"),
        ])
        retry_ok = ragflow_sync.retry_pending_delete(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=confirm_tr),
        )
        self.assertEqual(retry_ok["index_state"], "DELETED")
        self.assertTrue(retry_ok["deleted"])
        self.assertEqual(retry_ok["ragflow_document_id"], "doc-a-1")
        self.assertEqual(retry_ok["receipt"].document_ids, ("doc-a-1",))
        self.assertEqual([r.method for r in confirm_tr.requests], ["GET", "PATCH", "DELETE", "GET"])

    def test_concurrent_withdrawal_during_sync_io_is_not_overwritten(self) -> None:
        self._register_default_dataset()
        aid = self._seed_approval(approval_id=self.approval_id)
        with self.session_a.command(self.scope_a) as ctx:
            plan = ragflow_sync.prepare_source_document_sync(
                ctx,
                source_id=self.source_id,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=_SyncFakeTransport([])),
                now=BASE_TIME,
            )
        # 外部上傳進行中，另一流程撤回該文件
        outcome = ragflow_sync.execute_source_document_sync_io(
            plan,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok([{"id": "doc-race"}]), _sync_ok({"id": "doc-race"}), _sync_ok({})]),
            ),
        )
        self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["index_state"] = "WITHDRAW_PENDING"
        self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["revoked_at"] = BASE_TIME
        with self.session_a.command(self.scope_a) as ctx:
            res = ragflow_sync.commit_source_document_sync_result(ctx, plan=plan, outcome=outcome)
        self.assertEqual(res["status"], "SKIPPED_WITHDRAWN")
        self.assertEqual(res["index_state"], "WITHDRAW_PENDING")
        self.assertEqual(res["ragflow_document_id"], "doc-race")
        row = self.db.committed_doc_syncs[(self.tenant_a, self.source_id, 1)]
        self.assertEqual(row["index_state"], "WITHDRAW_PENDING")
        self.assertEqual(row["ragflow_document_id"], "doc-race")
        self.assertEqual(row["upload_state"], "UPLOADED")

    def test_c19a123_f1_missing_or_invalid_code_keeps_unknown_reconciles_with_single_post_vs_explicit_reject(
        self,
    ) -> None:
        self._register_default_dataset()

        # 子情境 A：HTTP 200 缺 code 或 code 型別錯誤 -> UNKNOWN，重試先 GET 對帳，POST 總數為 1
        unknown_cases = (
            ("missing-code", SyncHttpResponse(200, b"{}"), "MISSING_CODE"),
            ("null-code", SyncHttpResponse(200, b'{"code": null}'), "INVALID_CODE_TYPE"),
            ("false-code", SyncHttpResponse(200, b'{"code": false, "data": [{"id": "d-bool"}]}'), "INVALID_CODE_TYPE"),
            ("str-code", SyncHttpResponse(200, b'{"code": "0", "data": [{"id": "d-str"}]}'), "INVALID_CODE_TYPE"),
        )
        for label, bad_resp, expected_reason in unknown_cases:
            with self.subTest(case=label):
                src = str(uuid4())
                self._seed_source(src, 1, allow_derivation=True)
                aid = self._seed_approval(source_id=src, revision=1)
                op_key = ragflow_sync.build_sync_operation_key(
                    tenant_id=self.tenant_a,
                    source_id=src,
                    revision=1,
                    instance_id=self.instance_id,
                    dataset_id=self.dataset_id,
                )
                remote_name = ragflow_sync.build_remote_document_name(self.payload.document_name, op_key)
                remote_doc_id = f"d-{label}"
                tr = _SyncFakeTransport([
                    bad_resp,
                    _sync_ok({"docs": [{"id": remote_doc_id, "name": remote_name, "size": len(self.content)}]}),
                    _sync_ok({"id": remote_doc_id}),
                    _sync_ok({}),
                ])
                ing = RagflowIngestionConnector(self._boundary(), transport=tr)
                kwargs = dict(
                    source_id=src,
                    revision=1,
                    instance_id=self.instance_id,
                    dataset_id=self.dataset_id,
                    channel="LINE",
                    service_id="room-deluxe",
                    language="zh-TW",
                    purpose="POLICY",
                    source_context_purpose="guest_terms",
                    visibility="traveler_visible",
                    document_payload=self.payload,
                    approval_id=aid,
                    approved_at=EFF_FROM,
                    effective_from=EFF_FROM,
                    effective_until=EFF_UNTIL,
                    ingestion_connector=ing,
                    now=BASE_TIME,
                )
                first = ragflow_sync.sync_source_document(self.session_a, self.scope_a, **kwargs)
                self.assertEqual(first["status"], "UNKNOWN")
                self.assertEqual(first["reason"], expected_reason)
                self.assertEqual(first["upload_state"], "UNKNOWN")
                self.assertEqual(first["index_state"], "LAGGING")
                self.assertIsNone(first["ragflow_document_id"])
                row = self.db.committed_doc_syncs[(self.tenant_a, src, 1)]
                self.assertEqual(
                    (row["upload_state"], row["index_state"], row["ragflow_document_id"]),
                    ("UNKNOWN", "LAGGING", None),
                )

                second = ragflow_sync.sync_source_document(self.session_a, self.scope_a, **kwargs)
                self.assertEqual(second["status"], "SUCCEEDED")
                self.assertEqual(second["upload_state"], "UPLOADED")
                self.assertEqual(second["index_state"], "PENDING")
                self.assertEqual(second["ragflow_document_id"], remote_doc_id)
                self.assertEqual(
                    [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests],
                    [("POST", "documents"), ("GET", "documents"), ("PATCH", remote_doc_id), ("POST", "chunks")],
                )
                self.assertEqual(
                    sum(1 for r in tr.requests if r.method == "POST" and r.url.split("?")[0].endswith("/documents")),
                    1,
                )

        # 子情境 B：code: 0 但缺少有效 document id -> UNKNOWN（不拋例外），重試先 GET
        src_noid = str(uuid4())
        self._seed_source(src_noid, 1, allow_derivation=True)
        aid_noid = self._seed_approval(source_id=src_noid, revision=1)
        op_noid = ragflow_sync.build_sync_operation_key(
            tenant_id=self.tenant_a,
            source_id=src_noid,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
        )
        remote_noid = ragflow_sync.build_remote_document_name(self.payload.document_name, op_noid)
        tr_noid = _SyncFakeTransport([
            _sync_ok({}),
            _sync_ok({"docs": [{"id": "d-noid", "name": remote_noid, "size": len(self.content)}]}),
            _sync_ok({"id": "d-noid"}),
            _sync_ok({}),
        ])
        kw_noid = dict(
            source_id=src_noid,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid_noid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_noid),
            now=BASE_TIME,
        )
        r_noid_1 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, **kw_noid)
        self.assertEqual(r_noid_1["status"], "UNKNOWN")
        self.assertEqual(r_noid_1["reason"], "INVALID_UPLOAD_DOCUMENT_ID")
        r_noid_2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, **kw_noid)
        self.assertEqual(r_noid_2["status"], "SUCCEEDED")
        self.assertEqual(r_noid_2["ragflow_document_id"], "d-noid")
        self.assertEqual(
            [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr_noid.requests],
            [("POST", "documents"), ("GET", "documents"), ("PATCH", "d-noid"), ("POST", "chunks")],
        )

        # 子情境 C：明確拒絕對照（非零整數 code 與 HTTP 400）-> FAILED，允許重試 POST
        reject_cases = (
            (
                "explicit-code-102",
                SyncHttpResponse(
                    200,
                    json.dumps({"code": 102, "message": "unsupported format"}).encode("utf-8"),
                    headers={"content-type": "application/json"},
                ),
            ),
            ("explicit-http-400", SyncHttpResponse(400, b"bad request")),
        )
        for label, rej_resp in reject_cases:
            with self.subTest(case=label):
                src = str(uuid4())
                self._seed_source(src, 1, allow_derivation=True)
                aid = self._seed_approval(source_id=src, revision=1)
                retry_doc_id = f"d2-{label}"
                tr = _SyncFakeTransport([
                    rej_resp,
                    _sync_ok([{"id": retry_doc_id}]),
                    _sync_ok({"id": retry_doc_id}),
                    _sync_ok({}),
                ])
                kw = dict(
                    source_id=src,
                    revision=1,
                    instance_id=self.instance_id,
                    dataset_id=self.dataset_id,
                    channel="LINE",
                    service_id="room-deluxe",
                    language="zh-TW",
                    purpose="POLICY",
                    source_context_purpose="guest_terms",
                    visibility="traveler_visible",
                    document_payload=self.payload,
                    approval_id=aid,
                    approved_at=EFF_FROM,
                    effective_from=EFF_FROM,
                    effective_until=EFF_UNTIL,
                    ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr),
                    now=BASE_TIME,
                )
                first = ragflow_sync.sync_source_document(self.session_a, self.scope_a, **kw)
                self.assertEqual(first["status"], "FAILED")
                self.assertEqual(first["upload_state"], "FAILED")
                self.assertEqual(first["index_state"], "FAILED")
                self.assertIsNone(first["ragflow_document_id"])
                row = self.db.committed_doc_syncs[(self.tenant_a, src, 1)]
                self.assertEqual(
                    (row["upload_state"], row["index_state"], row["ragflow_document_id"]),
                    ("FAILED", "FAILED", None),
                )

                second = ragflow_sync.sync_source_document(self.session_a, self.scope_a, **kw)
                self.assertEqual(second["status"], "SUCCEEDED")
                self.assertEqual(second["upload_state"], "UPLOADED")
                self.assertEqual(second["index_state"], "PENDING")
                self.assertEqual(second["ragflow_document_id"], retry_doc_id)
                self.assertEqual(
                    [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests],
                    [("POST", "documents"), ("POST", "documents"), ("PATCH", retry_doc_id), ("POST", "chunks")],
                )

    def test_c19a123_f2_interleaved_reconcile_ignores_stale_result_preserves_id_and_index_state(
        self,
    ) -> None:
        # 子情境 1：Codex 重現交錯（慢 A GET docs=[]、期間 B 完成 UPLOADED/PENDING/d1）+ 第三次同步
        aid, _op_key, remote_name = self._enter_unknown_state()
        base_kwargs = dict(
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            now=BASE_TIME,
        )
        holder: dict[str, dict] = {}
        outer_session = self.session_a
        outer_scope = self.scope_a
        boundary = self._boundary()
        content_len = len(self.content)

        class _InterleavePendingTransport:
            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                b_tr = _SyncFakeTransport([
                    _sync_ok({"docs": [{"id": "d1", "name": remote_name, "size": content_len}]}),
                    _sync_ok({"id": "d1"}),
                    _sync_ok({}),
                ])
                holder["b"] = ragflow_sync.sync_source_document(
                    outer_session,
                    outer_scope,
                    ingestion_connector=RagflowIngestionConnector(boundary, transport=b_tr),
                    **base_kwargs,
                )
                return _sync_ok({"docs": []})

        a_res = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(boundary, transport=_InterleavePendingTransport()),
            **base_kwargs,
        )
        b_res = holder["b"]
        self.assertEqual((b_res["upload_state"], b_res["index_state"], b_res["ragflow_document_id"]), ("UPLOADED", "PENDING", "d1"))
        self.assertEqual(a_res["status"], "SUCCEEDED")
        self.assertEqual(a_res["reason"], "STALE_RESULT_IGNORED")
        self.assertEqual(a_res["upload_state"], "UPLOADED")
        self.assertEqual(a_res["index_state"], "PENDING")
        self.assertEqual(a_res["ragflow_document_id"], "d1")
        row_after = self.db.committed_doc_syncs[(self.tenant_a, self.source_id, 1)]
        self.assertEqual(
            (row_after["upload_state"], row_after["index_state"], row_after["ragflow_document_id"]),
            ("UPLOADED", "PENDING", "d1"),
        )

        # 第三次同步：不得拋 RuntimeError，直接 ALREADY_SYNCED 且零外部請求
        third_tr = _SyncFakeTransport([])
        third = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(boundary, transport=third_tr),
            **base_kwargs,
        )
        self.assertEqual(third["status"], "SUCCEEDED")
        self.assertEqual(third["reason"], "ALREADY_SYNCED")
        self.assertEqual(third["ragflow_document_id"], "d1")
        self.assertEqual(third["index_state"], "PENDING")
        self.assertEqual(third_tr.requests, [])

        # 子情境 2：期間已推進至 INDEXED（含 8 欄 provenance），慢 A 回 UPLOADED/PENDING/d2 不得降級
        src2 = str(uuid4())
        self._seed_source(src2, 1, allow_derivation=True)
        aid2 = self._seed_approval(source_id=src2, revision=1)
        kw2 = dict(base_kwargs, source_id=src2, approval_id=aid2)
        op2 = ragflow_sync.build_sync_operation_key(
            tenant_id=self.tenant_a,
            source_id=src2,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
        )
        remote2 = ragflow_sync.build_remote_document_name(self.payload.document_name, op2)
        first2 = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(boundary, transport=_SyncFakeTransport([TimeoutError("lost")])),
            **kw2,
        )
        self.assertEqual(first2["status"], "UNKNOWN")
        remote_doc_2 = self._remote_doc("d2", source_id=src2, revision=1)

        class _InterleaveIndexedTransport:
            def __init__(self, test_case: "TestRagflowSyncOrchestration"):
                self._tc = test_case

            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                if req.method == "GET":
                    b_tr = _SyncFakeTransport([
                        _sync_ok({"docs": [{"id": "d2", "name": remote2, "size": content_len}]}),
                        _sync_ok({"id": "d2"}),
                        _sync_ok({}),
                    ])
                    ragflow_sync.sync_source_document(
                        outer_session,
                        outer_scope,
                        ingestion_connector=RagflowIngestionConnector(boundary, transport=b_tr),
                        **kw2,
                    )
                    rec_res = ragflow_sync.reconcile_document_index(
                        outer_session,
                        outer_scope,
                        source_id=src2,
                        require_index_change=False,
                        revision=1,
                        ingestion_connector=RagflowIngestionConnector(
                            boundary, transport=_SyncFakeTransport([_sync_ok({"docs": [remote_doc_2]})])
                        ),
                        now=BASE_TIME,
                    )
                    self._tc.assertEqual(rec_res["index_state"], "INDEXED")
                    return _sync_ok({"docs": [{"id": "d2", "name": remote2, "size": content_len}]})
                # 慢 A 後續執行 PATCH/POST chunks 仍回 PENDING
                return _sync_ok({"id": "d2"})

        a2 = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(boundary, transport=_InterleaveIndexedTransport(self)),
            **kw2,
        )
        self.assertEqual(a2["status"], "SUCCEEDED")
        self.assertEqual(a2["reason"], "STALE_RESULT_IGNORED")
        self.assertEqual(a2["index_state"], "INDEXED")
        self.assertEqual(a2["ragflow_document_id"], "d2")
        row2 = self.db.committed_doc_syncs[(self.tenant_a, src2, 1)]
        self.assertEqual((row2["upload_state"], row2["index_state"], row2["ragflow_document_id"]), ("UPLOADED", "INDEXED", "d2"))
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
            self.assertIsNotNone(row2[col], f"{col} 必須保留")

        third2_tr = _SyncFakeTransport([])
        third2 = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(boundary, transport=third2_tr),
            **kw2,
        )
        self.assertEqual(third2["reason"], "ALREADY_SYNCED")
        self.assertEqual(third2["index_state"], "INDEXED")
        self.assertEqual(third2_tr.requests, [])

        # 子情境 3：B 確認 UPLOADED/LAGGING/d3，慢 A 回 UNKNOWN/docs=[] -> 保留 d3，第三次 FINALIZE_UPLOADED 收斂 PENDING
        src3 = str(uuid4())
        self._seed_source(src3, 1, allow_derivation=True)
        aid3 = self._seed_approval(source_id=src3, revision=1)
        kw3 = dict(base_kwargs, source_id=src3, approval_id=aid3)
        op3 = ragflow_sync.build_sync_operation_key(
            tenant_id=self.tenant_a,
            source_id=src3,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
        )
        remote3 = ragflow_sync.build_remote_document_name(self.payload.document_name, op3)
        ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(boundary, transport=_SyncFakeTransport([TimeoutError("lost")])),
            **kw3,
        )

        class _InterleaveLaggingTransport:
            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                b_tr = _SyncFakeTransport([
                    _sync_ok({"docs": [{"id": "d3", "name": remote3, "size": content_len}]}),
                    TimeoutError("patch timeout"),
                ])
                ragflow_sync.sync_source_document(
                    outer_session,
                    outer_scope,
                    ingestion_connector=RagflowIngestionConnector(boundary, transport=b_tr),
                    **kw3,
                )
                return _sync_ok({"docs": []})

        a3 = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(boundary, transport=_InterleaveLaggingTransport()),
            **kw3,
        )
        self.assertEqual(a3["status"], "UNKNOWN")
        self.assertEqual(a3["reason"], "STALE_RESULT_IGNORED")
        self.assertEqual((a3["upload_state"], a3["index_state"], a3["ragflow_document_id"]), ("UPLOADED", "LAGGING", "d3"))
        fin_tr = _SyncFakeTransport([_sync_ok({"id": "d3"}), _sync_ok({})])
        fin = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(boundary, transport=fin_tr),
            **kw3,
        )
        self.assertEqual(fin["status"], "SUCCEEDED")
        self.assertEqual(fin["index_state"], "PENDING")
        self.assertEqual(fin["ragflow_document_id"], "d3")
        self.assertEqual([r.method for r in fin_tr.requests], ["PATCH", "POST"])

        # 子情境 4：過時 FAILED 不可覆寫已轉為 UNKNOWN 的紀錄
        src4 = str(uuid4())
        self._seed_source(src4, 1, allow_derivation=True)
        aid4 = self._seed_approval(source_id=src4, revision=1)
        kw4 = dict(base_kwargs, source_id=src4, approval_id=aid4)
        with self.session_a.command(self.scope_a) as ctx:
            plan4 = ragflow_sync.prepare_source_document_sync(
                ctx,
                ingestion_connector=RagflowIngestionConnector(boundary, transport=_SyncFakeTransport([])),
                **kw4,
            )
        # 期間另一請求將狀態轉為 UNKNOWN
        self.db.doc_syncs[(self.tenant_a, src4, 1)]["upload_state"] = "UNKNOWN"
        self.db.committed_doc_syncs[(self.tenant_a, src4, 1)]["upload_state"] = "UNKNOWN"
        with self.session_a.command(self.scope_a) as ctx:
            stale_fail = ragflow_sync.commit_source_document_sync_result(
                ctx,
                plan=plan4,
                outcome=ragflow_sync.SyncIoOutcome(
                    status="FAILED",
                    reason="HTTP_400",
                    retryable=False,
                    upload_state="FAILED",
                    index_state="FAILED",
                    ragflow_document_id=None,
                ),
            )
        self.assertEqual(stale_fail["status"], "UNKNOWN")
        self.assertEqual(stale_fail["reason"], "STALE_RESULT_IGNORED")
        self.assertEqual(self.db.committed_doc_syncs[(self.tenant_a, src4, 1)]["upload_state"], "UNKNOWN")
        self.assertEqual(self.db.committed_doc_syncs[(self.tenant_a, src4, 1)]["index_state"], "LAGGING")

    def test_da8240f_f1_parse_unknown_persists_reconciles_before_retry_and_failed_recovers(self) -> None:
        self._register_default_dataset()

        def _base_kw(src: str, aid: str, payload: DocumentPayload | None = None) -> dict:
            return dict(
                source_id=src,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=payload or self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                now=BASE_TIME,
            )

        # 子情境 A：Codex 504 probe → 保存 parse_state='UNKNOWN'，重試先 GET；RUNNING/DONE 不得再解析
        for label, remote_run, expected_parse, expected_reason in (
            ("504-then-running", "RUNNING", "SCHEDULED", "PARSE_ALREADY_RUNNING"),
            ("504-then-done", "DONE", "DONE", "PARSE_ALREADY_DONE"),
        ):
            with self.subTest(case=label):
                src = str(uuid4())
                self._seed_source(src, 1, allow_derivation=True)
                aid = self._seed_approval(source_id=src, revision=1)
                tr = _SyncFakeTransport([
                    _sync_ok([{"id": f"doc-{label}"}]),
                    _sync_ok({}),
                    SyncHttpResponse(504, b""),
                    _sync_ok({"docs": [self._remote_doc(f"doc-{label}", source_id=src, run=remote_run)]}),
                ])
                ing = RagflowIngestionConnector(self._boundary(), transport=tr)
                r1 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid))
                self.assertEqual(r1["status"], "UNKNOWN")
                self.assertEqual(r1["reason"], "HTTP_504")
                self.assertEqual(r1["upload_state"], "UPLOADED")
                self.assertEqual(r1["parse_state"], "UNKNOWN")
                self.assertEqual(r1["index_state"], "LAGGING")
                row = self.db.committed_doc_syncs[(self.tenant_a, src, 1)]
                self.assertEqual((row["upload_state"], row["metadata_synced"], row["parse_state"]), ("UPLOADED", True, "UNKNOWN"))

                r2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid))
                self.assertEqual(r2["status"], "SUCCEEDED")
                self.assertEqual(r2["reason"], expected_reason)
                self.assertEqual(r2["parse_state"], expected_parse)
                self.assertEqual(r2["index_state"], "PENDING")
                self.assertEqual(
                    [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests],
                    [("POST", "documents"), ("PATCH", f"doc-{label}"), ("POST", "chunks"), ("GET", "documents")],
                )
                # 再次同步冪等回 ALREADY_SYNCED，零外部請求
                noop_tr = _SyncFakeTransport([])
                r3 = ragflow_sync.sync_source_document(
                    self.session_a,
                    self.scope_a,
                    ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=noop_tr),
                    **_base_kw(src, aid),
                )
                self.assertEqual(r3["reason"], "ALREADY_SYNCED")
                self.assertEqual(r3["parse_state"], expected_parse)
                self.assertEqual(noop_tr.requests, [])

        # 子情境 B：解析回應遺失（TimeoutError / 缺 code）及對帳未能確證（UNSTART / {} / 504 / TimeoutError）維持 UNKNOWN
        for label, parse_resp, get_resp in (
            ("timeout-then-unstart", TimeoutError("parse lost"), _sync_ok({"docs": [self._remote_doc("d-unk", run="UNSTART")]})),
            ("missing-code-then-empty-obj", SyncHttpResponse(200, b"{}"), _sync_ok({})),
            ("504-then-get-504", SyncHttpResponse(504, b""), SyncHttpResponse(504, b"")),
            ("504-then-get-timeout", SyncHttpResponse(504, b""), TimeoutError("get timeout")),
        ):
            with self.subTest(case=label):
                src = str(uuid4())
                self._seed_source(src, 1, allow_derivation=True)
                aid = self._seed_approval(source_id=src, revision=1)
                if label == "timeout-then-unstart":
                    get_resp = _sync_ok({"docs": [self._remote_doc(f"doc-{label}", source_id=src, run="UNSTART")]})
                tr = _SyncFakeTransport([
                    _sync_ok([{"id": f"doc-{label}"}]),
                    _sync_ok({}),
                    parse_resp,
                    get_resp,
                ])
                ing = RagflowIngestionConnector(self._boundary(), transport=tr)
                r1 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid))
                self.assertEqual(r1["status"], "UNKNOWN")
                self.assertEqual(r1["parse_state"], "UNKNOWN")
                r2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid))
                self.assertEqual(r2["status"], "UNKNOWN")
                self.assertEqual(r2["parse_state"], "UNKNOWN")
                self.assertEqual(r2["index_state"], "LAGGING")
                self.assertEqual(
                    sum(1 for r in tr.requests if r.method == "POST" and r.url.split("?")[0].endswith("/chunks")),
                    1,
                )
                self.assertEqual(tr.requests[-1].method, "GET")

        # 子情境 C：POST /chunks 前已提交 parse_state='DISPATCHING'，本地崩潰後重試先 GET 對帳
        src_crash = str(uuid4())
        self._seed_source(src_crash, 1, allow_derivation=True)
        aid_crash = self._seed_approval(source_id=src_crash, revision=1)
        crash_obs: dict = {}

        class _CrashOnParseTransport:
            def __init__(self, db: _FakeDb, key: tuple[str, str, int]):
                self._db = db
                self._key = key

            def send(self, req: SyncHttpRequest) -> SyncHttpResponse:
                if req.method == "POST" and req.url.split("?")[0].endswith("/documents"):
                    return _sync_ok([{"id": "doc-parse-crash"}])
                if req.method == "PATCH":
                    return _sync_ok({"id": "doc-parse-crash"})
                if req.method == "POST" and req.url.split("?")[0].endswith("/chunks"):
                    crash_obs["tx_idle"] = not self._db.in_transaction
                    crash_obs["committed"] = copy.deepcopy(self._db.committed_doc_syncs.get(self._key))
                    raise RuntimeError("crash after parse dispatch")
                raise AssertionError(f"unexpected {req.method} {req.url}")

        with self.assertRaises(RuntimeError):
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                ingestion_connector=RagflowIngestionConnector(
                    self._boundary(),
                    transport=_CrashOnParseTransport(self.db, (self.tenant_a, src_crash, 1)),
                ),
                **_base_kw(src_crash, aid_crash),
            )
        self.assertTrue(crash_obs["tx_idle"])
        self.assertEqual(crash_obs["committed"]["upload_state"], "UPLOADED")
        self.assertEqual(crash_obs["committed"]["metadata_synced"], True)
        self.assertEqual(crash_obs["committed"]["parse_state"], "DISPATCHING")

        rec_crash_tr = _SyncFakeTransport([
            _sync_ok({"docs": [self._remote_doc("doc-parse-crash", source_id=src_crash, run="RUNNING")]})
        ])
        rec_crash = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=rec_crash_tr),
            **_base_kw(src_crash, aid_crash),
        )
        self.assertEqual(rec_crash["status"], "SUCCEEDED")
        self.assertEqual(rec_crash["parse_state"], "SCHEDULED")
        self.assertEqual([r.method for r in rec_crash_tr.requests], ["GET"])

        # 子情境 D：確定失敗對照（code=102 / HTTP 400）→ FAILED，重試直接發一次 POST /chunks 復原
        for label, fail_resp in (
            ("parse-code-102", SyncHttpResponse(200, json.dumps({"code": 102, "message": "parse rejected"}).encode("utf-8"))),
            ("parse-http-400", SyncHttpResponse(400, b"bad parse request")),
        ):
            with self.subTest(case=label):
                src = str(uuid4())
                self._seed_source(src, 1, allow_derivation=True)
                aid = self._seed_approval(source_id=src, revision=1)
                tr = _SyncFakeTransport([
                    _sync_ok([{"id": f"doc-{label}"}]),
                    _sync_ok({}),
                    fail_resp,
                    _sync_ok({}),
                ])
                ing = RagflowIngestionConnector(self._boundary(), transport=tr)
                f1 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid))
                self.assertEqual(f1["status"], "FAILED")
                self.assertEqual(f1["parse_state"], "FAILED")
                self.assertEqual(f1["index_state"], "FAILED")
                f2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid))
                self.assertEqual(f2["status"], "SUCCEEDED")
                self.assertEqual(f2["parse_state"], "SCHEDULED")
                self.assertEqual(f2["index_state"], "PENDING")
                self.assertEqual(
                    [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests],
                    [("POST", "documents"), ("PATCH", f"doc-{label}"), ("POST", "chunks"), ("POST", "chunks")],
                )

        # 子情境 E：UNKNOWN 對帳回 FAIL → 轉 FAILED，後續重試僅發一次 POST /chunks 復原
        src_fail_rec = str(uuid4())
        self._seed_source(src_fail_rec, 1, allow_derivation=True)
        aid_fail_rec = self._seed_approval(source_id=src_fail_rec, revision=1)
        tr_fr = _SyncFakeTransport([
            _sync_ok([{"id": "doc-fr"}]),
            _sync_ok({}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc("doc-fr", source_id=src_fail_rec, run="FAIL")]}),
            _sync_ok({}),
        ])
        ing_fr = RagflowIngestionConnector(self._boundary(), transport=tr_fr)
        fr1 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_fr, **_base_kw(src_fail_rec, aid_fail_rec))
        self.assertEqual((fr1["status"], fr1["parse_state"]), ("UNKNOWN", "UNKNOWN"))
        fr2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_fr, **_base_kw(src_fail_rec, aid_fail_rec))
        self.assertEqual((fr2["status"], fr2["reason"], fr2["parse_state"]), ("FAILED", "REMOTE_PARSE_FAILED", "FAILED"))
        fr3 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_fr, **_base_kw(src_fail_rec, aid_fail_rec))
        self.assertEqual((fr3["status"], fr3["parse_state"], fr3["index_state"]), ("SUCCEEDED", "SCHEDULED", "PENDING"))
        self.assertEqual(
            [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr_fr.requests],
            [("POST", "documents"), ("PATCH", "doc-fr"), ("POST", "chunks"), ("GET", "documents"), ("POST", "chunks")],
        )

    def test_da8240f_f2_deferred_parse_false_then_true_and_idempotent(self) -> None:
        self._register_default_dataset()
        aid = self._seed_approval(approval_id=self.approval_id)
        tr = _SyncFakeTransport([
            _sync_ok([{"id": "doc-a-1"}]),
            _sync_ok({}),
            _sync_ok({}),
        ])
        ing = RagflowIngestionConnector(self._boundary(), transport=tr)
        kw = dict(
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=ing,
            now=BASE_TIME,
        )

        # 1. trigger_parse=False → 上傳 + PATCH，parse_state='NOT_REQUESTED'，index_state='LAGGING'（不得誤寫 PENDING）
        r1 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, trigger_parse=False, **kw)
        self.assertEqual(r1["status"], "SUCCEEDED")
        self.assertEqual(r1["reason"], "UPLOADED_PARSE_NOT_REQUESTED")
        self.assertEqual(r1["metadata_synced"], True)
        self.assertEqual(r1["parse_state"], "NOT_REQUESTED")
        self.assertEqual(r1["index_state"], "LAGGING")
        self.assertEqual(
            [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests],
            [("POST", "documents"), ("PATCH", "doc-a-1")],
        )

        # 2. 再次 trigger_parse=False → 冪等 ALREADY_SYNCED，零外送
        r1_dup = ragflow_sync.sync_source_document(self.session_a, self.scope_a, trigger_parse=False, **kw)
        self.assertEqual(r1_dup["reason"], "ALREADY_SYNCED")
        self.assertEqual(r1_dup["parse_state"], "NOT_REQUESTED")
        self.assertEqual(len(tr.requests), 2)

        # 3. 後續 trigger_parse=True → 精準送出一次 POST /chunks，轉為 SCHEDULED / PENDING
        r2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, trigger_parse=True, **kw)
        self.assertEqual(r2["status"], "SUCCEEDED")
        self.assertEqual(r2["parse_state"], "SCHEDULED")
        self.assertEqual(r2["index_state"], "PENDING")
        self.assertEqual(
            [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests],
            [("POST", "documents"), ("PATCH", "doc-a-1"), ("POST", "chunks")],
        )

        # 4. 再次 trigger_parse=True → 冪等 ALREADY_SYNCED，零外送
        r3 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, trigger_parse=True, **kw)
        self.assertEqual(r3["reason"], "ALREADY_SYNCED")
        self.assertEqual(r3["parse_state"], "SCHEDULED")
        self.assertEqual(r3["index_state"], "PENDING")
        self.assertEqual(len(tr.requests), 3)

    def test_da8240f_f3_web_snapshot_approval_binding_verification_and_tamper_guards(self) -> None:
        self._register_default_dataset()
        local_aid = self._seed_approval(approval_id=self.approval_id)

        # 反例 1（Codex probe）：已核准 local payload 改寫成 web 且 content_bytes=None → 立即拋 ValueError
        with self.assertRaises(ValueError):
            dataclasses.replace(
                self.payload,
                mode="web",
                content_bytes=None,
                web_url="https://example.com/guide.html",
            )

        # 反例 2（來源模式變更）：相同 source_hash 但以 local 批准送已驗證 web payload → PermissionError 零外送
        web_bytes = b"<html><body>Check-in at 15:00</body></html>"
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
        blocked_tr = _SyncFakeTransport([])
        with self.assertRaises(PermissionError):
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=web_payload,
                approval_id=local_aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=blocked_tr),
                now=BASE_TIME,
            )
        self.assertEqual(blocked_tr.requests, [])

        # 正例：核准 web 模式 + 實際 URL + 已驗證快照 → multipart 上傳快照位元組、對帳 INDEXED、檢索 FOUND
        src_web = str(uuid4())
        self._seed_source(src_web, 1, allow_derivation=True)
        web_aid = self._seed_approval(source_id=src_web, revision=1, payload=web_payload)

        # 反例 3（未核實快照）：即使有合法 web 批准，content_bytes=None 仍拋 PermissionError 零外送
        unverified_web = DocumentPayload(
            document_name="guide.html",
            source_uri=web_url,
            source_hash=sha256(web_bytes).hexdigest(),
            mode="web",
            web_url=web_url,
        )
        with self.assertRaises(PermissionError):
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=src_web,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=unverified_web,
                approval_id=web_aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=blocked_tr),
                now=BASE_TIME,
            )
        self.assertEqual(blocked_tr.requests, [])

        # 反例 4（URI 變更與內容變更）：使用舊批准必拒且零外送
        changed_url_payload = DocumentPayload(
            document_name="guide.html",
            source_uri="https://example.com/guide-v2.html",
            source_hash=sha256(web_bytes).hexdigest(),
            mode="web",
            content_bytes=web_bytes,
            content_type="text/html",
            web_url="https://example.com/guide-v2.html",
        )
        changed_bytes = b"<html><body>Check-in at 17:00</body></html>"
        changed_body_payload = DocumentPayload(
            document_name="guide.html",
            source_uri=web_url,
            source_hash=sha256(changed_bytes).hexdigest(),
            mode="web",
            content_bytes=changed_bytes,
            content_type="text/html",
            web_url=web_url,
        )
        for tampered_payload in (changed_url_payload, changed_body_payload):
            with self.assertRaises(PermissionError):
                ragflow_sync.sync_source_document(
                    self.session_a,
                    self.scope_a,
                    source_id=src_web,
                    revision=1,
                    instance_id=self.instance_id,
                    dataset_id=self.dataset_id,
                    channel="LINE",
                    service_id="room-deluxe",
                    language="zh-TW",
                    purpose="POLICY",
                    source_context_purpose="guest_terms",
                    visibility="traveler_visible",
                    document_payload=tampered_payload,
                    approval_id=web_aid,
                    approved_at=EFF_FROM,
                    effective_from=EFF_FROM,
                    effective_until=EFF_UNTIL,
                    ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=blocked_tr),
                    now=BASE_TIME,
                )
        self.assertEqual(blocked_tr.requests, [])

        # 正例執行
        sync_tr = _SyncFakeTransport([
            _sync_ok([{"id": "doc-web-1"}]),
            _sync_ok({"id": "doc-web-1"}),
            _sync_ok({}),
        ])
        synced = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=src_web,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=web_payload,
            approval_id=web_aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=sync_tr),
            now=BASE_TIME,
        )
        self.assertEqual(synced["status"], "SUCCEEDED")
        self.assertNotIn("type=web", sync_tr.requests[0].url)
        self.assertIn(web_bytes, sync_tr.requests[0].body or b"")
        patch_meta = json.loads((sync_tr.requests[1].body or b"{}").decode("utf-8"))["meta_fields"]
        self.assertEqual(patch_meta["source_mode"], "web")
        self.assertEqual(patch_meta["snapshot_size"], len(web_bytes))

        # 反例 5（遠端快照驗證失敗）：size 漂移 / 缺 size / source_mode 漂移 / 未驗證 remote web fetch / hash 不符皆阻擋
        web_remote_name = self._remote_name(document_name="guide.html", source_id=src_web, revision=1)
        ok_web_doc = self._remote_doc(
            "doc-web-1",
            source_id=src_web,
            document_name=web_remote_name,
            source_uri=web_url,
            source_hash=web_payload.source_hash,
            source_mode="web",
            size=len(web_bytes),
        )
        missing_size_doc = dict(ok_web_doc)
        missing_size_doc.pop("size")
        bad_remote_cases = (
            ("size-mismatch", dict(ok_web_doc, size=len(web_bytes) + 10), "REMOTE_SNAPSHOT_SIZE_MISMATCH"),
            ("size-missing", missing_size_doc, "REMOTE_SNAPSHOT_SIZE_MISSING"),
            (
                "mode-drift",
                self._remote_doc(
                    "doc-web-1",
                    source_id=src_web,
                    document_name=web_remote_name,
                    source_uri=web_url,
                    source_hash=web_payload.source_hash,
                    source_mode="local",
                    size=len(web_bytes),
                ),
                "REMOTE_PROVENANCE_DRIFT",
            ),
            ("remote-web-fetch-no-hash", dict(ok_web_doc, source_type="web"), "UNVERIFIED_REMOTE_WEB_FETCH"),
            ("remote-hash-mismatch", dict(ok_web_doc, content_sha256="0" * 64), "REMOTE_SNAPSHOT_HASH_MISMATCH"),
        )
        for label, bad_doc, expected_reason in bad_remote_cases:
            with self.subTest(case=label):
                rec_bad = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src_web,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(), transport=_SyncFakeTransport([_sync_ok({"docs": [bad_doc]})])
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual(rec_bad["status"], "FAILED")
                self.assertEqual(rec_bad["reason"], expected_reason)
                self.assertEqual(rec_bad["index_state"], "LAGGING")

        # 遠端驗證通過 → INDEXED + FOUND 1 引用
        rec_ok = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_web,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(), transport=_SyncFakeTransport([_sync_ok({"docs": [ok_web_doc]})])
            ),
            now=BASE_TIME,
        )
        self.assertEqual(rec_ok["index_state"], "INDEXED")
        chunk = {
            "id": "chunk-web-1",
            "content": "Check-in at 15:00",
            "document_id": "doc-web-1",
            "document_keyword": web_remote_name,
            "dataset_id": self.dataset_id,
            "similarity": 0.92,
        }
        found = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="check-in",
            config=self.config,
            transport=_RetrievalFakeTransport([_ret_ok([chunk])]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(found.status, "FOUND")
        self.assertEqual(len(found.verified_citations), 1)

        # DB 列 snapshot_verified 遭降為 False → 對帳阻擋、檢索零引用
        self.db.doc_syncs[(self.tenant_a, src_web, 1)]["snapshot_verified"] = False
        self.db.committed_doc_syncs[(self.tenant_a, src_web, 1)]["snapshot_verified"] = False
        rec_unv = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_web,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=_SyncFakeTransport([])),
            now=BASE_TIME,
        )
        self.assertEqual(rec_unv["status"], "FAILED")
        self.assertEqual(rec_unv["reason"], "SNAPSHOT_NOT_VERIFIED")
        blocked_search = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            query="check-in",
            config=self.config,
            transport=_RetrievalFakeTransport([]),
            clock=lambda: BASE_TIME,
        )
        self.assertEqual(blocked_search.status, "NO_ANSWER")
        self.assertEqual(len(blocked_search.verified_citations), 0)

    def test_4545f3a_parse_attempt_guards_interleaved_sync_and_index_reconcile(self) -> None:
        self._register_default_dataset()

        def _base_kw(src: str, aid: str) -> dict:
            return dict(
                source_id=src,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                now=BASE_TIME,
            )

        def _seq(tr: _SyncFakeTransport) -> list[tuple[str, str]]:
            return [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests]

        # 子情境 A1：Codex 最小重現（延遲的舊 RECONCILE_PARSE FAIL 不得覆寫新解析 UNKNOWN，D 必先 GET -> RUNNING 收斂 SCHEDULED）
        src_a1 = str(uuid4())
        self._seed_source(src_a1, 1, allow_derivation=True)
        aid_a1 = self._seed_approval(source_id=src_a1, revision=1)
        kw_a1 = _base_kw(src_a1, aid_a1)
        expected_op_a1 = ragflow_sync.build_sync_operation_key(
            tenant_id=self.tenant_a,
            source_id=src_a1,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
        )
        tr_a1 = _SyncFakeTransport([
            _sync_ok([{"id": "doc-1"}]),
            _sync_ok({}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc("doc-1", source_id=src_a1, run="FAIL")]}),
            _sync_ok({"docs": [self._remote_doc("doc-1", source_id=src_a1, run="FAIL")]}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc("doc-1", source_id=src_a1, run="RUNNING")]}),
        ])
        ing_a1 = RagflowIngestionConnector(self._boundary(), transport=tr_a1)
        r0 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a1, **kw_a1)
        self.assertEqual((r0["status"], r0["parse_state"], r0["parse_attempt"], r0["operation_key"]), ("UNKNOWN", "UNKNOWN", 1, expected_op_a1))

        orig_send_a1 = tr_a1.send
        obs_a1: dict = {"done": False}

        def _hook_a1(req: SyncHttpRequest) -> SyncHttpResponse:
            resp = orig_send_a1(req)
            if req.method == "GET" and not obs_a1["done"]:
                obs_a1["done"] = True
                tr_a1.send = orig_send_a1
                obs_a1["B"] = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a1, **kw_a1)
                obs_a1["C"] = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a1, **kw_a1)
            elif req.method == "POST" and req.url.split("?")[0].endswith("/chunks") and obs_a1["done"]:
                committed = self.db.committed_doc_syncs[(self.tenant_a, src_a1, 1)]
                obs_a1["before_c_chunks"] = (committed["parse_state"], committed["parse_attempt"])
            return resp

        tr_a1.send = _hook_a1
        rA = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a1, **kw_a1)
        self.assertEqual((obs_a1["B"]["status"], obs_a1["B"]["parse_state"], obs_a1["B"]["parse_attempt"]), ("FAILED", "FAILED", 1))
        self.assertEqual((obs_a1["C"]["status"], obs_a1["C"]["parse_state"], obs_a1["C"]["parse_attempt"]), ("UNKNOWN", "UNKNOWN", 2))
        self.assertEqual((rA["status"], rA["reason"], rA["parse_state"], rA["parse_attempt"]), ("UNKNOWN", "STALE_RESULT_IGNORED", "UNKNOWN", 2))
        row_after_a1 = self.db.committed_doc_syncs[(self.tenant_a, src_a1, 1)]
        self.assertEqual((row_after_a1["parse_state"], row_after_a1["parse_attempt"], row_after_a1["index_state"], row_after_a1["operation_key"]), ("UNKNOWN", 2, "LAGGING", expected_op_a1))
        rD = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a1, **kw_a1)
        self.assertEqual((rD["status"], rD["reason"], rD["parse_state"], rD["parse_attempt"], rD["index_state"], rD["operation_key"]), ("SUCCEEDED", "PARSE_ALREADY_RUNNING", "SCHEDULED", 2, "PENDING", expected_op_a1))
        self.assertEqual(
            _seq(tr_a1),
            [
                ("POST", "documents"),
                ("PATCH", "doc-1"),
                ("POST", "chunks"),
                ("GET", "documents"),
                ("GET", "documents"),
                ("POST", "chunks"),
                ("GET", "documents"),
            ],
        )

        # 子情境 A2：D 對帳第 2 次取得明確 FAIL 後，E 才可遞增 parse_attempt=3 並重送（維持同 operation_key）
        src_a2 = str(uuid4())
        self._seed_source(src_a2, 1, allow_derivation=True)
        aid_a2 = self._seed_approval(source_id=src_a2, revision=1)
        kw_a2 = _base_kw(src_a2, aid_a2)
        expected_op_a2 = ragflow_sync.build_sync_operation_key(
            tenant_id=self.tenant_a,
            source_id=src_a2,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
        )
        tr_a2 = _SyncFakeTransport([
            _sync_ok([{"id": "doc-1"}]),
            _sync_ok({}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc("doc-1", source_id=src_a2, run="FAIL")]}),
            _sync_ok({"docs": [self._remote_doc("doc-1", source_id=src_a2, run="FAIL")]}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc("doc-1", source_id=src_a2, run="FAIL")]}),
            _sync_ok({}),
        ])
        ing_a2 = RagflowIngestionConnector(self._boundary(), transport=tr_a2)
        ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a2, **kw_a2)
        orig_send_a2 = tr_a2.send
        obs_a2: dict = {"done": False}

        def _hook_a2(req: SyncHttpRequest) -> SyncHttpResponse:
            resp = orig_send_a2(req)
            if req.method == "GET" and not obs_a2["done"]:
                obs_a2["done"] = True
                tr_a2.send = orig_send_a2
                ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a2, **kw_a2)
                ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a2, **kw_a2)
            return resp

        tr_a2.send = _hook_a2
        rA2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a2, **kw_a2)
        self.assertEqual((rA2["reason"], rA2["parse_state"], rA2["parse_attempt"]), ("STALE_RESULT_IGNORED", "UNKNOWN", 2))
        rD2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a2, **kw_a2)
        self.assertEqual((rD2["status"], rD2["reason"], rD2["parse_state"], rD2["parse_attempt"]), ("FAILED", "REMOTE_PARSE_FAILED", "FAILED", 2))
        rE2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_a2, **kw_a2)
        self.assertEqual((rE2["status"], rE2["parse_state"], rE2["parse_attempt"], rE2["index_state"], rE2["operation_key"]), ("SUCCEEDED", "SCHEDULED", 3, "PENDING", expected_op_a2))
        self.assertEqual(
            _seq(tr_a2),
            [
                ("POST", "documents"),
                ("PATCH", "doc-1"),
                ("POST", "chunks"),
                ("GET", "documents"),
                ("GET", "documents"),
                ("POST", "chunks"),
                ("GET", "documents"),
                ("POST", "chunks"),
            ],
        )

        # 子情境 B：延遲的第 1 次 TRIGGER_PARSE 回應（FAILED / UNKNOWN / SCHEDULED）不可覆寫第 2 次 DISPATCHING / UNKNOWN
        stale_tp_plan = ragflow_sync.SyncDispatchPlan(
            action="TRIGGER_PARSE",
            tenant_id=self.tenant_a,
            store_id=self.tenant_a,
            source_id=src_a1,
            revision=1,
            source_revision="etag-v1",
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            operation_key=expected_op_a1,
            document_name=self.payload.document_name,
            remote_document_name=ragflow_sync.build_remote_document_name(self.payload.document_name, expected_op_a1),
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            source_uri=self.payload.source_uri,
            source_hash=self.payload.source_hash,
            trigger_parse=True,
            document_payload=self.payload,
            ragflow_document_id="doc-1",
            index_state="LAGGING",
            bound_doc_ids=frozenset(),
            registered_boundary=ragflow_sync.RegisteredDatasetBoundary(
                tenant_id=self.tenant_a,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                isolation_mode="DEDICATED_DATASET",
                credential_ref=self.cred_ref,
                base_url="http://ragflow.internal:9380",
            ),
            expected_upload_state="UPLOADED",
            metadata_synced=True,
            parse_state="DISPATCHING",
            expected_parse_state="DISPATCHING",
            parse_attempt=1,
            expected_parse_attempt=1,
        )
        for cur_state in ("DISPATCHING", "UNKNOWN"):
            self.db.doc_syncs[(self.tenant_a, src_a1, 1)]["parse_state"] = cur_state
            self.db.doc_syncs[(self.tenant_a, src_a1, 1)]["parse_attempt"] = 2
            self.db.doc_syncs[(self.tenant_a, src_a1, 1)]["index_state"] = "LAGGING"
            self.db.committed_doc_syncs[(self.tenant_a, src_a1, 1)] = copy.deepcopy(self.db.doc_syncs[(self.tenant_a, src_a1, 1)])
            for out_status, out_parse, out_idx in (
                ("FAILED", "FAILED", "FAILED"),
                ("UNKNOWN", "UNKNOWN", "LAGGING"),
                ("SUCCEEDED", "SCHEDULED", "PENDING"),
            ):
                with self.session_a.command(self.scope_a) as ctx:
                    ignored = ragflow_sync.commit_source_document_sync_result(
                        ctx,
                        plan=stale_tp_plan,
                        outcome=ragflow_sync.SyncIoOutcome(
                            status=out_status,
                            reason="LATE_ATTEMPT_1",
                            retryable=(out_status == "UNKNOWN"),
                            upload_state="UPLOADED",
                            index_state=out_idx,
                            ragflow_document_id="doc-1",
                            metadata_synced=True,
                            parse_state=out_parse,
                        ),
                    )
                self.assertEqual((ignored["reason"], ignored["parse_state"], ignored["parse_attempt"]), ("STALE_RESULT_IGNORED", cur_state, 2))
                self.assertEqual(self.db.committed_doc_syncs[(self.tenant_a, src_a1, 1)]["parse_state"], cur_state)

        # 子情境 C：延遲的舊 reconcile_document_index（FAIL / DONE）不可覆寫第 2 次解析，且 pre-INDEXED 對帳不可抹除已 INDEXED 狀態
        src_c = str(uuid4())
        self._seed_source(src_c, 1, allow_derivation=True)
        aid_c = self._seed_approval(source_id=src_c, revision=1)
        kw_c = _base_kw(src_c, aid_c)
        tr_c = _SyncFakeTransport([
            _sync_ok([{"id": "doc-c"}]),
            _sync_ok({}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc("doc-c", source_id=src_c, run="FAIL")]}),
            _sync_ok({"docs": [self._remote_doc("doc-c", source_id=src_c, run="FAIL")]}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc("doc-c", source_id=src_c, run="RUNNING")]}),
        ])
        ing_c = RagflowIngestionConnector(self._boundary(), transport=tr_c)
        ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_c, **kw_c)
        orig_send_c = tr_c.send
        obs_c: dict = {"done": False}

        def _hook_c(req: SyncHttpRequest) -> SyncHttpResponse:
            resp = orig_send_c(req)
            if req.method == "GET" and not obs_c["done"]:
                obs_c["done"] = True
                tr_c.send = orig_send_c
                obs_c["B"] = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_c, **kw_c)
                obs_c["C"] = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_c, **kw_c)
            return resp

        tr_c.send = _hook_c
        rR = ragflow_sync.reconcile_document_index(self.session_a, self.scope_a, require_index_change=False, source_id=src_c, revision=1, ingestion_connector=ing_c, now=BASE_TIME)
        self.assertEqual((obs_c["B"]["parse_state"], obs_c["B"]["parse_attempt"]), ("FAILED", 1))
        self.assertEqual((obs_c["C"]["parse_state"], obs_c["C"]["parse_attempt"]), ("UNKNOWN", 2))
        self.assertEqual((rR["status"], rR["reason"], rR["parse_state"], rR["parse_attempt"], rR["index_state"]), ("UNKNOWN", "STALE_RESULT_IGNORED", "UNKNOWN", 2, "LAGGING"))
        rDc = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_c, **kw_c)
        self.assertEqual((rDc["status"], rDc["parse_state"], rDc["parse_attempt"], rDc["index_state"]), ("SUCCEEDED", "SCHEDULED", 2, "PENDING"))
        self.assertEqual(
            _seq(tr_c),
            [
                ("POST", "documents"),
                ("PATCH", "doc-c"),
                ("POST", "chunks"),
                ("GET", "documents"),
                ("GET", "documents"),
                ("POST", "chunks"),
                ("GET", "documents"),
            ],
        )

        # 舊 parse_attempt=1 之 reconcile_document_index 即使回 DONE+完整 metadata 也須拒收
        with self.session_a.command(self.scope_a) as ctx:
            base_plan_c = ragflow_sync.prepare_document_index_reconcile(ctx, source_id=src_c, revision=1, ingestion_connector=ing_c, now=BASE_TIME)
        stale_rec_plan = dataclasses.replace(base_plan_c, expected_parse_attempt=1, expected_parse_state="UNKNOWN")
        done_outcome = ragflow_sync.execute_document_index_reconcile_io(
            base_plan_c,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc("doc-c", source_id=src_c, run="DONE")]})]),
            ),
        )
        self.assertEqual(done_outcome.new_index_state, "INDEXED")
        with self.session_a.command(self.scope_a) as ctx:
            stale_done = ragflow_sync.commit_document_index_reconcile_result(ctx, plan=stale_rec_plan, outcome=done_outcome)
        self.assertEqual((stale_done["reason"], stale_done["parse_state"], stale_done["parse_attempt"], stale_done["index_state"]), ("STALE_RESULT_IGNORED", "SCHEDULED", 2, "PENDING"))

        # pre-INDEXED 對帳（started at PENDING, attempt=2）遇到並行已 INDEXED，不得以 RUNNING/504 抹除 8 欄 provenance
        with self.session_a.command(self.scope_a) as ctx:
            pre_idx_plan = ragflow_sync.prepare_document_index_reconcile(ctx, source_id=src_c, revision=1, ingestion_connector=ing_c, now=BASE_TIME)
        self.assertEqual(pre_idx_plan.expected_index_state, "PENDING")
        idx_ok = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_c,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc("doc-c", source_id=src_c, run="DONE")]})]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual(idx_ok["index_state"], "INDEXED")
        for late_resp in (
            _sync_ok({"docs": [self._remote_doc("doc-c", source_id=src_c, run="RUNNING")]}),
            SyncHttpResponse(504, b""),
        ):
            late_out = ragflow_sync.execute_document_index_reconcile_io(
                pre_idx_plan,
                ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=_SyncFakeTransport([late_resp])),
            )
            with self.session_a.command(self.scope_a) as ctx:
                late_res = ragflow_sync.commit_document_index_reconcile_result(ctx, plan=pre_idx_plan, outcome=late_out)
            self.assertEqual((late_res["status"], late_res["reason"], late_res["index_state"], late_res["parse_state"]), ("SUCCEEDED", "STALE_RESULT_IGNORED", "INDEXED", "DONE"))
            self.assertIsNotNone(self.db.committed_doc_syncs[(self.tenant_a, src_c, 1)]["indexed_source_hash"])
        # 順序後續對帳（started at INDEXED）偵測遠端 status='0' 漂移仍必須清除 provenance
        drift_after_idx = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_c,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc("doc-c", source_id=src_c, run="DONE", status="0")]})]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual((drift_after_idx["status"], drift_after_idx["index_state"]), ("FAILED", "LAGGING"))
        self.assertIsNone(self.db.committed_doc_syncs[(self.tenant_a, src_c, 1)]["indexed_source_hash"])

        # 子情境 D1：同次明確失敗（reconcile_document_index 得 FAIL）允許下次 sync 遞增 parse_attempt=2 重試
        src_d1 = str(uuid4())
        self._seed_source(src_d1, 1, allow_derivation=True)
        aid_d1 = self._seed_approval(source_id=src_d1, revision=1)
        kw_d1 = _base_kw(src_d1, aid_d1)
        tr_d1 = _SyncFakeTransport([
            _sync_ok([{"id": "doc-d1"}]),
            _sync_ok({}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc("doc-d1", source_id=src_d1, run="FAIL")]}),
            _sync_ok({}),
        ])
        ing_d1 = RagflowIngestionConnector(self._boundary(), transport=tr_d1)
        d1_u = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_d1, **kw_d1)
        self.assertEqual((d1_u["status"], d1_u["parse_state"], d1_u["parse_attempt"]), ("UNKNOWN", "UNKNOWN", 1))
        d1_f = ragflow_sync.reconcile_document_index(self.session_a, self.scope_a, require_index_change=False, source_id=src_d1, revision=1, ingestion_connector=ing_d1, now=BASE_TIME)
        self.assertEqual((d1_f["status"], d1_f["parse_state"], d1_f["parse_attempt"], d1_f["index_state"]), ("SUCCEEDED", "FAILED", 1, "FAILED"))
        d1_ok = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_d1, **kw_d1)
        self.assertEqual((d1_ok["status"], d1_ok["parse_state"], d1_ok["parse_attempt"], d1_ok["index_state"], d1_ok["operation_key"]), ("SUCCEEDED", "SCHEDULED", 2, "PENDING", d1_u["operation_key"]))
        self.assertEqual(
            _seq(tr_d1),
            [("POST", "documents"), ("PATCH", "doc-d1"), ("POST", "chunks"), ("GET", "documents"), ("POST", "chunks")],
        )

        # 子情境 D2：同次（parse_attempt=1）TRIGGER_PARSE 送出後並行 RECONCILE_PARSE 暫得 UNSTART->UNKNOWN，原 TRIGGER_PARSE 200 OK 仍可提交 SCHEDULED
        src_d2 = str(uuid4())
        self._seed_source(src_d2, 1, allow_derivation=True)
        aid_d2 = self._seed_approval(source_id=src_d2, revision=1)
        kw_d2 = _base_kw(src_d2, aid_d2)
        tr_d2 = _SyncFakeTransport([
            _sync_ok([{"id": "doc-d2"}]),
            _sync_ok({}),
            _sync_ok({}),
            _sync_ok({"docs": [self._remote_doc("doc-d2", source_id=src_d2, run="UNSTART")]}),
        ])
        ing_d2 = RagflowIngestionConnector(self._boundary(), transport=tr_d2)
        orig_send_d2 = tr_d2.send
        obs_d2: dict = {"done": False}

        def _hook_d2(req: SyncHttpRequest) -> SyncHttpResponse:
            resp = orig_send_d2(req)
            if req.method == "POST" and req.url.split("?")[0].endswith("/chunks") and not obs_d2["done"]:
                obs_d2["done"] = True
                tr_d2.send = orig_send_d2
                obs_d2["rec"] = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_d2, **kw_d2)
            return resp

        tr_d2.send = _hook_d2
        d2_final = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_d2, **kw_d2)
        self.assertEqual((obs_d2["rec"]["status"], obs_d2["rec"]["parse_state"], obs_d2["rec"]["parse_attempt"]), ("UNKNOWN", "UNKNOWN", 1))
        self.assertEqual((d2_final["status"], d2_final["reason"], d2_final["parse_state"], d2_final["parse_attempt"], d2_final["index_state"]), ("SUCCEEDED", "OK", "SCHEDULED", 1, "PENDING"))

    def test_d1976db_reconcile_version_guards_same_attempt_interleaved_reconcile_and_recovers(self) -> None:
        self._register_default_dataset()
        indexed_cols = (
            "indexed_dataset_id",
            "indexed_document_id",
            "indexed_document_name",
            "indexed_source_uri",
            "indexed_source_hash",
            "indexed_source_revision",
            "indexed_revision",
            "indexed_at",
        )

        def _seed_synced(src: str, doc_id: str, aid: str) -> str:
            sync_ing = RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok([{"id": doc_id}]), _sync_ok({"id": doc_id}), _sync_ok({})]),
            )
            res = ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                source_id=src,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                ingestion_connector=sync_ing,
                now=BASE_TIME,
            )
            return res["operation_key"]

        def _chunk(doc_id: str, src: str) -> dict:
            op_key = ragflow_sync.build_sync_operation_key(
                tenant_id=self.tenant_a,
                source_id=src,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
            )
            return {
                "id": f"chunk-{doc_id}",
                "content": "入住時間為 15:00。",
                "document_id": doc_id,
                "document_keyword": ragflow_sync.build_remote_document_name(self.payload.document_name, op_key),
                "dataset_id": self.dataset_id,
                "similarity": 0.9,
            }

        # 兩組交錯回歸：組一初始 INDEXED（status=1）；組二初始 LAGGING（status=0）
        for label, init_status, expected_init_state in (
            ("init-indexed", "1", "INDEXED"),
            ("init-lagging", "0", "LAGGING"),
        ):
            with self.subTest(case=label):
                src = str(uuid4())
                doc_id = f"doc-{label}"
                self._seed_source(src, 1, allow_derivation=True)
                aid = self._seed_approval(source_id=src, revision=1)
                op_key = _seed_synced(src, doc_id, aid)
                init_res = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(),
                        transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, status=init_status)]})]),
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual(init_res["index_state"], expected_init_state)
                self.assertEqual(init_res["parse_attempt"], 1)

                tr = _SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, status="1")]}),
                    _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, status="0")]}),
                ])
                ing = RagflowIngestionConnector(self._boundary(), transport=tr)
                orig_send = tr.send
                holder: dict = {}

                def _hook(req: SyncHttpRequest, _orig=orig_send, _tr=tr, _ing=ing, _src=src, _h=holder) -> SyncHttpResponse:
                    resp = _orig(req)
                    _tr.send = _orig
                    _h["B"] = ragflow_sync.reconcile_document_index(
                        self.session_a,
                        self.scope_a,
                        source_id=_src,
                        require_index_change=False,
                        revision=1,
                        ingestion_connector=_ing,
                        now=BASE_TIME,
                    )
                    return resp

                tr.send = _hook
                res_a = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=ing,
                    now=BASE_TIME,
                )
                self.assertEqual((holder["B"]["status"], holder["B"]["reason"], holder["B"]["index_state"], holder["B"]["parse_attempt"]), ("FAILED", "REMOTE_DOCUMENT_DISABLED", "LAGGING", 1))
                self.assertEqual((res_a["status"], res_a["reason"], res_a["index_state"], res_a["parse_attempt"]), ("UNKNOWN", "STALE_RESULT_IGNORED", "LAGGING", 1))
                row = self.db.committed_doc_syncs[(self.tenant_a, src, 1)]
                self.assertEqual(row["operation_key"], op_key)
                self.assertEqual(row["index_state"], "LAGGING")
                for col in indexed_cols:
                    self.assertIsNone(row[col])
                blocked = ragflow_sync.knowledge_search(
                    self.viewer_a,
                    channel="LINE",
                    purpose="POLICY",
                    visibility="traveler_visible",
                    query="幾點入住",
                    config=self.config,
                    transport=_RetrievalFakeTransport([]),
                    clock=lambda: BASE_TIME,
                )
                self.assertEqual((blocked.status, blocked.reason_code, len(blocked.verified_citations)), ("UNKNOWN", "INDEX_LAG", 0))

                # 後續新鮮合法對帳可復原至 INDEXED 並恢復引用
                rec_c = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(),
                        transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, status="1")]})]),
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual((rec_c["status"], rec_c["reason"], rec_c["index_state"], rec_c["parse_attempt"]), ("SUCCEEDED", "OK", "INDEXED", 1))
                self.assertEqual(self.db.committed_doc_syncs[(self.tenant_a, src, 1)]["operation_key"], op_key)
                found = ragflow_sync.knowledge_search(
                    self.viewer_a,
                    channel="LINE",
                    purpose="POLICY",
                    visibility="traveler_visible",
                    query="幾點入住",
                    config=self.config,
                    transport=_RetrievalFakeTransport([_ret_ok([_chunk(doc_id, src)])]),
                    clock=lambda: BASE_TIME,
                )
                self.assertEqual((found.status, len(found.verified_citations)), ("FOUND", 1))

                # 停用該文件，避免影響下一個 subTest 的 knowledge_search
                ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(),
                        transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, status="0")]})]),
                    ),
                    now=BASE_TIME,
                )
                self.db.doc_syncs[(self.tenant_a, src, 1)]["index_state"] = "DELETED"
                self.db.doc_syncs[(self.tenant_a, src, 1)]["revoked_at"] = BASE_TIME
                self.db.committed_doc_syncs[(self.tenant_a, src, 1)] = copy.deepcopy(self.db.doc_syncs[(self.tenant_a, src, 1)])

        # 反序／B 未提交即崩潰與已完成 plan 重播保護
        src_rep = str(uuid4())
        doc_rep = "doc-replay"
        self._seed_source(src_rep, 1, allow_derivation=True)
        aid_rep = self._seed_approval(source_id=src_rep, revision=1)
        op_rep = _seed_synced(src_rep, doc_rep, aid_rep)
        ing_rep = RagflowIngestionConnector(self._boundary(), transport=_SyncFakeTransport([]))
        with self.session_a.command(self.scope_a) as ctx:
            plan_a = ragflow_sync.prepare_document_index_reconcile(ctx, source_id=src_rep, revision=1, ingestion_connector=ing_rep, now=BASE_TIME)
        with self.session_a.command(self.scope_a) as ctx:
            plan_b = ragflow_sync.prepare_document_index_reconcile(ctx, source_id=src_rep, revision=1, ingestion_connector=ing_rep, now=BASE_TIME)
        self.assertGreater(plan_b.expected_reconcile_version, plan_a.expected_reconcile_version)
        done_out = ragflow_sync.execute_document_index_reconcile_io(
            plan_a,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc(doc_rep, source_id=src_rep, status="1")]})]),
            ),
        )
        with self.session_a.command(self.scope_a) as ctx:
            stale_a = ragflow_sync.commit_document_index_reconcile_result(ctx, plan=plan_a, outcome=done_out)
        self.assertEqual((stale_a["reason"], stale_a["index_state"]), ("STALE_RESULT_IGNORED", "PENDING"))
        with self.session_a.command(self.scope_a) as ctx:
            fresh_c = ragflow_sync.prepare_document_index_reconcile(ctx, source_id=src_rep, revision=1, ingestion_connector=ing_rep, now=BASE_TIME)
        out_c = ragflow_sync.execute_document_index_reconcile_io(
            fresh_c,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc(doc_rep, source_id=src_rep, status="1")]})]),
            ),
        )
        with self.session_a.command(self.scope_a) as ctx:
            ok_c = ragflow_sync.commit_document_index_reconcile_result(ctx, plan=fresh_c, outcome=out_c)
        self.assertEqual((ok_c["status"], ok_c["reason"], ok_c["index_state"]), ("SUCCEEDED", "OK", "INDEXED"))
        # 重播已完成之 plan_c（帶停用結果）亦必須遭拒
        dis_out = ragflow_sync.execute_document_index_reconcile_io(
            fresh_c,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc(doc_rep, source_id=src_rep, status="0")]})]),
            ),
        )
        with self.session_a.command(self.scope_a) as ctx:
            replay_c = ragflow_sync.commit_document_index_reconcile_result(ctx, plan=fresh_c, outcome=dis_out)
        self.assertEqual((replay_c["status"], replay_c["reason"], replay_c["index_state"]), ("SUCCEEDED", "STALE_RESULT_IGNORED", "INDEXED"))
        self.assertEqual(self.db.committed_doc_syncs[(self.tenant_a, src_rep, 1)]["operation_key"], op_rep)

        # 並行 sync_source_document 在 UPLOADED 列上的狀態轉移亦會遞增 reconcile_version 並擋掉過時對帳回寫
        src_sync = str(uuid4())
        doc_sync = "doc-sync-fence"
        self._seed_source(src_sync, 1, allow_derivation=True)
        aid_sync = self._seed_approval(source_id=src_sync, revision=1)
        tr_sync = _SyncFakeTransport([
            _sync_ok([{"id": doc_sync}]),
            _sync_ok({"id": doc_sync}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc(doc_sync, source_id=src_sync, run="DONE", status="1")]}),
            _sync_ok({"docs": [self._remote_doc(doc_sync, source_id=src_sync, run="RUNNING", status="1")]}),
        ])
        ing_sync = RagflowIngestionConnector(self._boundary(), transport=tr_sync)
        kw_sync = dict(
            source_id=src_sync,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid_sync,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            now=BASE_TIME,
        )
        ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_sync, **kw_sync)
        orig_send_s = tr_sync.send
        obs_s: dict = {"done": False}

        def _hook_s(req: SyncHttpRequest) -> SyncHttpResponse:
            resp = orig_send_s(req)
            if req.method == "GET" and not obs_s["done"]:
                obs_s["done"] = True
                tr_sync.send = orig_send_s
                obs_s["sync"] = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_sync, **kw_sync)
            return resp

        tr_sync.send = _hook_s
        stale_rec_after_sync = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_sync,
            require_index_change=False,
            revision=1,
            ingestion_connector=ing_sync,
            now=BASE_TIME,
        )
        self.assertEqual((obs_s["sync"]["status"], obs_s["sync"]["parse_state"], obs_s["sync"]["index_state"]), ("SUCCEEDED", "SCHEDULED", "PENDING"))
        self.assertEqual((stale_rec_after_sync["reason"], stale_rec_after_sync["index_state"], stale_rec_after_sync["parse_state"]), ("STALE_RESULT_IGNORED", "PENDING", "SCHEDULED"))
        self.assertIsNone(self.db.committed_doc_syncs[(self.tenant_a, src_sync, 1)]["indexed_source_hash"])

    def test_dataset_found_by_name_cannot_be_registered_by_another_tenant(self) -> None:
        """共用 API key 能查到其他租戶的 dataset。即使名稱與模型都相符，已登記者仍不得重複歸屬。"""
        ctx_b = _FakeCtx(self.db, self.tenant_b, "MANAGER")
        model = "BAAI/bge-m3@travel-a@VLLM"

        def resolve(tenant: str):
            transport = _SyncFakeTransport([_sync_ok([
                {"id": "ds-lost", "name": "travel-a", "embedding_model": model, "document_count": 0}])])
            connector = RagflowIngestionConnector(self._boundary(tenant=tenant), transport=transport)
            return connector.resolve_created_dataset("travel-a", embedding_model=model)

        def register(ctx, instance_id: str):
            return ragflow_sync.register_tenant_dataset(
                ctx, instance_id=instance_id, dataset_id=resolve(ctx.tenant).data["dataset_id"],
                isolation_mode="DEDICATED_DATASET", credential_ref=self.cred_ref, base_url=self.base_url,
                embedding_model=model)

        self.assertEqual(register(self.ctx_a, self.instance_id)["dataset_id"], "ds-lost")
        for instance_id in (self.instance_id, "ragflow-alias"):
            with self.subTest(instance_id=instance_id), self.assertRaises(_FakeUniqueViolation):
                register(ctx_b, instance_id)
        self.assertEqual(ragflow_sync.list_tenant_datasets(ctx_b), [])
        self.assertEqual([(row["tenant_id"], row["embedding_model"]) for row in self.db.datasets.values()],
                         [(self.tenant_a, model)])

    def test_9cbdcf2_p1_physical_dataset_and_endpoint_isolation_guards(self) -> None:
        """回歸 9cbdcf2 P1：同一實體 (base_url, dataset_id) 與 DEDICATED_INSTANCE 端點不得跨租戶或混用。"""
        ctx_b = _FakeCtx(self.db, self.tenant_b, "MANAGER")
        # 1. Codex 最小重現：A 以 ragflow-shared-01 登記 ds-a，B 改用 ragflow-shared-02 登記同一實體 dataset 必拒
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id="ragflow-shared-01",
            dataset_id="ds-a",
            isolation_mode="DEDICATED_DATASET",
            credential_ref=self.cred_ref,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        with self.assertRaises(_FakeUniqueViolation):
            ragflow_sync.register_tenant_dataset(
                ctx_b,
                instance_id="ragflow-shared-02",
                dataset_id="ds-a",
                isolation_mode="DEDICATED_DATASET",
                credential_ref=self.cred_ref,
                base_url="http://ragflow.internal:9380",
                embedding_model="BAAI/bge-m3@BAAI",
            )
        # B 無法建立該實體 dataset 之 connector（零外送）
        with self.assertRaises(PermissionError):
            ragflow_sync.create_ingestion_connector(
                ctx_b,
                instance_id="ragflow-shared-02",
                dataset_id="ds-a",
                credential_resolver=lambda _ref: "k-b",
                transport=_SyncFakeTransport([]),
            )

        # 2. URL 正規化繞過變體（大小寫、尾端斜線、尾端句點、預設埠、IPv6 展開）全數拒絕
        for variant_url in (
            "HTTP://RAGFLOW.INTERNAL:9380/",
            "http://ragflow.internal.:9380///",
        ):
            with self.assertRaises(_FakeUniqueViolation, msg=f"variant={variant_url}"):
                ragflow_sync.register_tenant_dataset(
                    ctx_b,
                    instance_id="ragflow-shared-02",
                    dataset_id="ds-a",
                    isolation_mode="DEDICATED_DATASET",
                    credential_ref="projects/demo/secrets/b-alt/versions/1",
                    base_url=variant_url,
                    embedding_model="BAAI/bge-m3@BAAI",
                )

        # 同租戶以不同 instance_id 別名重複登記同一實體 dataset 必拒
        with self.assertRaises(_FakeUniqueViolation):
            ragflow_sync.register_tenant_dataset(
                self.ctx_a,
                instance_id="ragflow-shared-02",
                dataset_id="ds-a",
                isolation_mode="DEDICATED_DATASET",
                credential_ref=self.cred_ref,
                base_url="http://ragflow.internal:9380",
                embedding_model="BAAI/bge-m3@BAAI",
            )

        # 同一 instance_id 綁定不同 base_url 必拒
        with self.assertRaises(_FakeUniqueViolation):
            ragflow_sync.register_tenant_dataset(
                ctx_b,
                instance_id="ragflow-shared-01",
                dataset_id="ds-other-ep",
                isolation_mode="DEDICATED_DATASET",
                credential_ref="projects/demo/secrets/b-other-ep/versions/1",
                base_url="http://ragflow-other.internal:9380",
                embedding_model="BAAI/bge-m3@BAAI",
            )

        # 預設埠與 IPv6 展開衝突
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id="inst-tls-a",
            dataset_id="ds-tls",
            isolation_mode="DEDICATED_DATASET",
            credential_ref="projects/demo/secrets/tls-a/versions/1",
            base_url="https://gw.internal",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        with self.assertRaises(_FakeUniqueViolation):
            ragflow_sync.register_tenant_dataset(
                ctx_b,
                instance_id="inst-tls-b",
                dataset_id="ds-tls",
                isolation_mode="DEDICATED_DATASET",
                credential_ref="projects/demo/secrets/tls-b/versions/1",
                base_url="HTTPS://GW.INTERNAL:443/",
                embedding_model="BAAI/bge-m3@BAAI",
            )
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id="inst-v6-a",
            dataset_id="ds-v6",
            isolation_mode="DEDICATED_DATASET",
            credential_ref="projects/demo/secrets/v6-a/versions/1",
            base_url="http://[2001:db8::1]:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        with self.assertRaises(_FakeUniqueViolation):
            ragflow_sync.register_tenant_dataset(
                ctx_b,
                instance_id="inst-v6-b",
                dataset_id="ds-v6",
                isolation_mode="DEDICATED_DATASET",
                credential_ref="projects/demo/secrets/v6-b/versions/1",
                base_url="HTTP://[2001:0DB8:0000:0000:0000:0000:0000:0001]:9380/",
                embedding_model="BAAI/bge-m3@BAAI",
            )

        # 3. DEDICATED_INSTANCE 端點隔離（正向、反向、同端點不同 dataset/instance/cred 與 UPDATE）
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id="inst-ded-ep-a",
            dataset_id="ds-ded-ep-a",
            isolation_mode="DEDICATED_INSTANCE",
            credential_ref="projects/demo/secrets/ded-ep-a/versions/1",
            base_url="https://ragflow-ded-ep.internal",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        for clash_mode in ("DEDICATED_DATASET", "DEDICATED_INSTANCE"):
            with self.assertRaises(_FakeUniqueViolation):
                ragflow_sync.register_tenant_dataset(
                    ctx_b,
                    instance_id=f"inst-ded-clash-{clash_mode.lower()}",
                    dataset_id=f"ds-ded-clash-{clash_mode.lower()}",
                    isolation_mode=clash_mode,
                    credential_ref=f"projects/demo/secrets/clash-{clash_mode.lower()}/versions/1",
                    base_url="HTTPS://RAGFLOW-DED-EP.INTERNAL:443/",
                    embedding_model="BAAI/bge-m3@BAAI",
                )
        # 反向：先登記 DEDICATED_DATASET，再於同端點插 DEDICATED_INSTANCE 必拒
        with self.assertRaises(_FakeUniqueViolation):
            ragflow_sync.register_tenant_dataset(
                ctx_b,
                instance_id="inst-rev-ded",
                dataset_id="ds-rev-ded",
                isolation_mode="DEDICATED_INSTANCE",
                credential_ref="projects/demo/secrets/rev-ded/versions/1",
                base_url="HTTP://RAGFLOW.INTERNAL:9380/",
                embedding_model="BAAI/bge-m3@BAAI",
            )
        # UPDATE 不可原地變更正規化 base_url（端點遷移須停用舊 mapping 另建新 mapping）
        ragflow_sync.register_tenant_dataset(
            ctx_b,
            instance_id="inst-b-indep",
            dataset_id="ds-b-indep",
            isolation_mode="DEDICATED_DATASET",
            credential_ref="projects/demo/secrets/b-indep/versions/1",
            base_url="https://ragflow-b-indep.internal",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        with self.assertRaises(_FakeCheckViolation):
            self.db.execute(
                "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                ("HTTPS://RAGFLOW-DED-EP.INTERNAL:443/", self.tenant_b, "inst-b-indep", "ds-b-indep"),
            )

        # 4. 正例：同端點不同 dataset（同 instance 與不同 instance）皆合法共用
        ragflow_sync.register_tenant_dataset(
            ctx_b,
            instance_id="ragflow-shared-01",
            dataset_id="ds-b-same-inst",
            isolation_mode="DEDICATED_DATASET",
            credential_ref=self.cred_ref,
            base_url="HTTP://RAGFLOW.INTERNAL:9380/",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        ragflow_sync.register_tenant_dataset(
            ctx_b,
            instance_id="ragflow-shared-02",
            dataset_id="ds-b-diff-inst",
            isolation_mode="DEDICATED_DATASET",
            credential_ref="projects/demo/secrets/b-shared-02/versions/1",
            base_url="http://ragflow.internal.:9380///",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        with self.assertRaises(_FakeUniqueViolation):
            self.db.execute(
                "UPDATE ragflow_tenant_dataset SET isolation_mode = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                ("DEDICATED_INSTANCE", self.tenant_a, "ragflow-shared-01", "ds-a"),
            )
        tr_a = _SyncFakeTransport([_sync_ok({"docs": []})])
        tr_b = _SyncFakeTransport([_sync_ok({"docs": []})])
        conn_a = ragflow_sync.create_ingestion_connector(
            self.ctx_a, instance_id="ragflow-shared-01", dataset_id="ds-a", credential_resolver=lambda _r: "k-a", transport=tr_a
        )
        conn_b = ragflow_sync.create_ingestion_connector(
            ctx_b, instance_id="ragflow-shared-02", dataset_id="ds-b-diff-inst", credential_resolver=lambda _r: "k-b", transport=tr_b
        )
        self.assertEqual(conn_a.list_documents("ds-a").status, "SUCCEEDED")
        self.assertEqual(conn_b.list_documents("ds-b-diff-inst").status, "SUCCEEDED")
        self.assertNotEqual(tr_a.requests[0].url, tr_b.requests[0].url)
        with self.assertRaises(PermissionError):
            conn_b.list_documents("ds-a")

        # 5. 正例：不同實體端點可合法同名 dataset（DEDICATED_INSTANCE 與 DEDICATED_DATASET 成對皆可）
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id="inst-common-ded-a",
            dataset_id="ds-common",
            isolation_mode="DEDICATED_INSTANCE",
            credential_ref="projects/demo/secrets/common-ded-a/versions/1",
            base_url="https://ragflow-alpha.internal:443/",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        ragflow_sync.register_tenant_dataset(
            ctx_b,
            instance_id="inst-common-ded-b",
            dataset_id="ds-common",
            isolation_mode="DEDICATED_INSTANCE",
            credential_ref="projects/demo/secrets/common-ded-b/versions/1",
            base_url="https://ragflow-beta.internal:443/",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id="inst-common-ds-a",
            dataset_id="ds-shared-name",
            isolation_mode="DEDICATED_DATASET",
            credential_ref="projects/demo/secrets/common-ds-a/versions/1",
            base_url="https://ragflow-gamma.internal",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        ragflow_sync.register_tenant_dataset(
            ctx_b,
            instance_id="inst-common-ds-b",
            dataset_id="ds-shared-name",
            isolation_mode="DEDICATED_DATASET",
            credential_ref="projects/demo/secrets/common-ds-b/versions/1",
            base_url="https://ragflow-delta.internal",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        tr_alpha = _SyncFakeTransport([_sync_ok({"docs": []})])
        tr_beta = _SyncFakeTransport([_sync_ok({"docs": []})])
        c_alpha = ragflow_sync.create_ingestion_connector(
            self.ctx_a, instance_id="inst-common-ded-a", dataset_id="ds-common", credential_resolver=lambda _r: "k-1", transport=tr_alpha
        )
        c_beta = ragflow_sync.create_ingestion_connector(
            ctx_b, instance_id="inst-common-ded-b", dataset_id="ds-common", credential_resolver=lambda _r: "k-2", transport=tr_beta
        )
        self.assertEqual(c_alpha.list_documents("ds-common").status, "SUCCEEDED")
        self.assertEqual(c_beta.list_documents("ds-common").status, "SUCCEEDED")
        self.assertEqual(tr_alpha.requests[0].url, "https://ragflow-alpha.internal/api/v1/datasets/ds-common/documents")
        self.assertEqual(tr_beta.requests[0].url, "https://ragflow-beta.internal/api/v1/datasets/ds-common/documents")

    def test_0d2926f_p1_immutable_endpoint_binding_withdrawal_rotation_and_migration(self) -> None:
        """回歸 0d2926f P1：已登記與已同步實體端點不可原地改寫；涵蓋防禦縱深、UNKNOWN、並行同步、輪替與遷移。"""
        ctx_b = _FakeCtx(self.db, self.tenant_b, "MANAGER")
        self._register_default_dataset()
        aid = self._seed_approval(approval_id=self.approval_id)

        # 1. Codex 最小重現：同步上傳 doc-a-1 後，原地 UPDATE base_url 到 replacement.invalid 必拒
        sync_tr = _SyncFakeTransport(
            [_sync_ok([{"id": "doc-a-1"}]), _sync_ok({"id": "doc-a-1"}), _sync_ok({})]
        )
        ing = RagflowIngestionConnector(self._boundary(), transport=sync_tr)
        synced = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=ing,
            now=BASE_TIME,
        )
        self.assertEqual(synced["status"], "SUCCEEDED")
        self.assertEqual(
            self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["base_url"],
            "http://ragflow.internal:9380",
        )
        with self.assertRaises(_FakeCheckViolation):
            self.db.execute(
                "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                ("https://replacement.invalid", self.tenant_a, self.instance_id, self.dataset_id),
            )
        self.assertEqual(
            self.db.datasets[(self.tenant_a, self.instance_id, self.dataset_id)]["base_url"],
            "http://ragflow.internal:9380",
        )
        # 舊實體 (base_url, dataset_id) 仍鎖定不可被租戶 B 重新登記
        with self.assertRaises(_FakeUniqueViolation):
            ragflow_sync.register_tenant_dataset(
                ctx_b,
                instance_id="ragflow-reclaim-b",
                dataset_id=self.dataset_id,
                isolation_mode="DEDICATED_DATASET",
                credential_ref="projects/demo/secrets/reclaim-b/versions/1",
                base_url="http://ragflow.internal:9380",
                embedding_model="BAAI/bge-m3@BAAI",
            )
        # 偽造替換端點之 connector 必拒且零外送
        forged_tr = _SyncFakeTransport([])
        forged_ing = RagflowIngestionConnector(
            dataclasses.replace(self._boundary(), base_url="https://replacement.invalid"),
            transport=forged_tr,
        )
        with self.assertRaises(PermissionError):
            ragflow_sync.withdraw_source_document(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                require_index_change=False,
                revision=1,
                purpose="guest_terms",
                reason="forged endpoint",
                ingestion_connector=forged_ing,
                withdraw_governance=False,
            )
        self.assertEqual(forged_tr.requests, [])
        self.assertNotEqual(
            self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["index_state"],
            "DELETED",
        )

        # 2. 防禦縱深：即使繞過 SQL 直接竄改 mapping base_url，所有讀寫對帳撤回重試路徑皆拒且零外送
        self.db.datasets[(self.tenant_a, self.instance_id, self.dataset_id)]["base_url"] = (
            "https://replacement.invalid"
        )
        try:
            repl_tr = _SyncFakeTransport([])
            repl_ing = ragflow_sync.create_ingestion_connector(
                self.ctx_a,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                credential_resolver=lambda _r: "k-a",
                transport=repl_tr,
            )
            with self.assertRaises(PermissionError):
                ragflow_sync.withdraw_source_document(
                    self.session_a,
                    self.scope_a,
                    source_id=self.source_id,
                    require_index_change=False,
                    revision=1,
                    purpose="guest_terms",
                    reason="tampered mapping",
                    ingestion_connector=repl_ing,
                    withdraw_governance=False,
                )
            with self.assertRaises(PermissionError):
                ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=self.source_id,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=repl_ing,
                    now=BASE_TIME,
                )
            with self.assertRaises(PermissionError):
                ragflow_sync.sync_source_document(
                    self.session_a,
                    self.scope_a,
                    source_id=self.source_id,
                    revision=1,
                    instance_id=self.instance_id,
                    dataset_id=self.dataset_id,
                    channel="LINE",
                    service_id="room-deluxe",
                    language="zh-TW",
                    purpose="POLICY",
                    source_context_purpose="guest_terms",
                    visibility="traveler_visible",
                    document_payload=self.payload,
                    approval_id=aid,
                    approved_at=EFF_FROM,
                    effective_from=EFF_FROM,
                    effective_until=EFF_UNTIL,
                    ingestion_connector=repl_ing,
                    now=BASE_TIME,
                )
            ret_tr = _RetrievalFakeTransport([])
            ret_out = ragflow_sync.knowledge_search(
                self.viewer_a,
                channel="LINE",
                purpose="POLICY",
                visibility="traveler_visible",
                query="幾點入住",
                config=RagflowConfig(
                    base_url="https://replacement.invalid",
                    api_key_provider=lambda: "k-a",
                    instance_id=self.instance_id,
                    credential_ref=self.cred_ref,
                ),
                transport=ret_tr,
                clock=lambda: BASE_TIME,
            )
            self.assertEqual(repl_tr.requests, [])
            self.assertEqual(ret_tr.requests, [])
            self.assertEqual(ret_out.status, "NO_ANSWER")
            self.assertEqual(
                self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["index_state"],
                "PENDING",
            )
        finally:
            self.db.datasets[(self.tenant_a, self.instance_id, self.dataset_id)]["base_url"] = (
                "http://ragflow.internal:9380"
            )

        # 3. 合法等價正規化 UPDATE 與憑證輪替皆允許，且舊憑證拒送、新憑證仍送往原端點
        for equiv_url in (
            "HTTP://RAGFLOW.INTERNAL:9380/",
            "http://ragflow.internal.:9380///",
        ):
            self.db.execute(
                "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                (equiv_url, self.tenant_a, self.instance_id, self.dataset_id),
            )
            self.assertEqual(
                self.db.datasets[(self.tenant_a, self.instance_id, self.dataset_id)]["base_url"],
                "http://ragflow.internal:9380",
            )
        rotated_cred = "projects/demo/secrets/ragflow-tenant-a/versions/2"
        ragflow_sync.rotate_tenant_credential_ref(
            self.ctx_a, instance_id=self.instance_id, expected_credential_ref=self.cred_ref,
            new_credential_ref=rotated_cred)
        old_cred_tr = _SyncFakeTransport([])
        old_cred_ing = RagflowIngestionConnector(self._boundary(), transport=old_cred_tr)
        with self.assertRaises(PermissionError):
            ragflow_sync.withdraw_source_document(
                self.session_a,
                self.scope_a,
                source_id=self.source_id,
                require_index_change=False,
                revision=1,
                purpose="guest_terms",
                reason="old cred blocked",
                ingestion_connector=old_cred_ing,
                withdraw_governance=False,
            )
        self.assertEqual(old_cred_tr.requests, [])
        # 輪替成 DEDICATED_INSTANCE 正在使用之憑證仍須被拒
        ragflow_sync.register_tenant_dataset(
            ctx_b,
            instance_id="inst-b-ded-cred",
            dataset_id="ds-b-ded-cred",
            isolation_mode="DEDICATED_INSTANCE",
            credential_ref="projects/demo/secrets/b-ded-only/versions/1",
            base_url="https://ragflow-b-ded.internal",
            embedding_model="BAAI/bge-m3@BAAI",
        )
        with self.assertRaises(_FakeUniqueViolation):
            self.db.execute(
                "UPDATE ragflow_tenant_dataset SET credential_ref = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                ("projects/demo/secrets/b-ded-only/versions/1", self.tenant_a, self.instance_id, self.dataset_id),
            )
        w_tr = _SyncFakeTransport([_sync_ok({}), _sync_ok({}), _sync_absent("doc-a-1")])
        w_ing = ragflow_sync.create_ingestion_connector(
            self.ctx_a,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            credential_resolver=lambda _r: "k-a-v2",
            transport=w_tr,
        )
        w_res = ragflow_sync.withdraw_source_document(
            self.session_a,
            self.scope_a,
            source_id=self.source_id,
            require_index_change=False,
            revision=1,
            purpose="guest_terms",
            reason="withdraw on original endpoint",
            ingestion_connector=w_ing,
            withdraw_governance=False,
        )
        self.assertEqual(w_res["index_state"], "DELETED")
        self.assertTrue(w_res["deleted"])
        self.assertEqual(
            [(r.method, r.url) for r in w_tr.requests],
            [
                ("PATCH", "http://ragflow.internal:9380/api/v1/datasets/ds-a/documents/doc-a-1"),
                ("DELETE", "http://ragflow.internal:9380/api/v1/datasets/ds-a/documents"),
                ("GET", "http://ragflow.internal:9380/api/v1/datasets/ds-a/documents?id=doc-a-1"),
            ],
        )

        # 4. UNKNOWN 上傳、TX1->TX2 竄改防護與 WITHDRAW_PENDING 重試
        src_u = str(uuid4())
        self._seed_source(source_id=src_u, revision=1)
        aid_u = self._seed_approval(
            source_id=src_u,
            revision=1,
            approval_id=str(uuid4()),
        )
        op_u = ragflow_sync.build_sync_operation_key(
            tenant_id=self.tenant_a,
            source_id=src_u,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
        )
        remote_u = ragflow_sync.build_remote_document_name(self.payload.document_name, op_u)
        unk_tr = _SyncFakeTransport([TimeoutError("timeout during upload")])
        unk_ing = ragflow_sync.create_ingestion_connector(
            self.ctx_a,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            credential_resolver=lambda _r: "k-a-v2",
            transport=unk_tr,
        )
        unk_res = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=src_u,
            revision=1,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid_u,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=unk_ing,
            now=BASE_TIME,
        )
        self.assertEqual(unk_res["upload_state"], "UNKNOWN")
        with self.assertRaises(_FakeCheckViolation):
            self.db.execute(
                "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                ("https://replacement.invalid", self.tenant_a, self.instance_id, self.dataset_id),
            )
        # 撤回時遠端刪除失敗 → WITHDRAW_PENDING
        wp_tr = _SyncFakeTransport([
            _sync_ok({"docs": [{"id": "doc-u-1", "dataset_id": self.dataset_id, "name": remote_u, "meta_fields": {"operation_key": op_u, "source_hash": self.payload.source_hash, "revision": 1}}]}),
            _sync_ok({}),
            SyncHttpResponse(status_code=503, body=b'{"code":503}', headers={}),
        ])
        wp_ing = ragflow_sync.create_ingestion_connector(
            self.ctx_a,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            credential_resolver=lambda _r: "k-a-v2",
            transport=wp_tr,
        )
        wp_res = ragflow_sync.withdraw_source_document(
            self.session_a,
            self.scope_a,
            source_id=src_u,
            require_index_change=False,
            revision=1,
            purpose="guest_terms",
            reason="withdraw unknown",
            ingestion_connector=wp_ing,
            withdraw_governance=False,
        )
        self.assertEqual(wp_res["index_state"], "WITHDRAW_PENDING")
        # 直接驗證 execute_source_document_delete_io 阻擋被竄改之 WithdrawDispatchPlan
        with self.session_a.command(self.scope_a) as ctx:
            del_plan = ragflow_sync.prepare_pending_delete_retry(
                ctx, source_id=src_u, revision=1, ingestion_connector=wp_ing
            )
        tampered_plan = dataclasses.replace(del_plan, synced_base_url="https://replacement.invalid")
        with self.assertRaises(PermissionError):
            ragflow_sync.execute_source_document_delete_io(tampered_plan, ingestion_connector=wp_ing)
        # TX1 -> TX2 期間若 mapping 遭竄改，commit_source_document_delete_result 拒寫且不標 DELETED
        self.db.datasets[(self.tenant_a, self.instance_id, self.dataset_id)]["base_url"] = (
            "https://replacement.invalid"
        )
        try:
            with self.assertRaises(PermissionError):
                with self.session_a.command(self.scope_a) as ctx:
                    ragflow_sync.commit_source_document_delete_result(
                        ctx,
                        plan=del_plan,
                        outcome=ragflow_sync.DeleteIoOutcome(
                            final_state="DELETED",
                            deleted=True,
                            retryable=False,
                            ragflow_document_id="doc-u-1",
                            receipt=None,
                            reason="OK",
                            delete_receipt_note="fake-should-reject",
                        ),
                    )
            self.assertEqual(
                self.db.doc_syncs[(self.tenant_a, src_u, 1)]["index_state"],
                "WITHDRAW_PENDING",
            )
        finally:
            self.db.datasets[(self.tenant_a, self.instance_id, self.dataset_id)]["base_url"] = (
                "http://ragflow.internal:9380"
            )

        # 5. 合法遷移：停用舊 mapping (active=false) + 以新 instance_id 在新端點登記同名 dataset_id
        self.db.execute(
            "UPDATE ragflow_tenant_dataset SET active = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
            (False, self.tenant_a, self.instance_id, self.dataset_id),
        )
        new_inst = "ragflow-migrated-02"
        new_url = "https://ragflow-migrated.internal"
        new_cred = "projects/demo/secrets/ragflow-migrated/versions/1"
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id=new_inst,
            dataset_id=self.dataset_id,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=new_cred,
            base_url=new_url,
            embedding_model="BAAI/bge-m3@BAAI",
        )
        # 舊 WITHDRAW_PENDING 仍可經由已停用舊 mapping 精準在原端點重試刪除成功
        retry_tr = _SyncFakeTransport([_sync_ok({}), _sync_ok({}), _sync_absent("doc-u-1")])
        retry_ing = ragflow_sync.create_ingestion_connector(
            self.ctx_a,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            credential_resolver=lambda _r: "k-a-v2",
            transport=retry_tr,
            require_active=False,
        )
        retry_res = ragflow_sync.retry_pending_delete(
            self.session_a,
            self.scope_a,
            source_id=src_u,
            revision=1,
            ingestion_connector=retry_ing,
        )
        self.assertEqual(retry_res["index_state"], "DELETED")
        self.assertTrue(retry_res["deleted"])
        self.assertEqual(
            [(r.method, r.url) for r in retry_tr.requests],
            [
                ("PATCH", "http://ragflow.internal:9380/api/v1/datasets/ds-a/documents/doc-u-1"),
                ("DELETE", "http://ragflow.internal:9380/api/v1/datasets/ds-a/documents"),
                ("GET", "http://ragflow.internal:9380/api/v1/datasets/ds-a/documents?id=doc-u-1"),
            ],
        )
        # 誤用新端點 connector 重試舊紀錄必拒且零外送
        new_ing_tr = _SyncFakeTransport([
            _sync_ok([{"id": "doc-new-1"}]), _sync_ok({"id": "doc-new-1"}), _sync_ok({}),
        ])
        new_ing = ragflow_sync.create_ingestion_connector(
            self.ctx_a,
            instance_id=new_inst,
            dataset_id=self.dataset_id,
            credential_resolver=lambda _r: "k-a-new",
            transport=new_ing_tr,
        )
        with self.assertRaises(PermissionError):
            ragflow_sync.retry_pending_delete(
                self.session_a,
                self.scope_a,
                source_id=src_u,
                revision=1,
                ingestion_connector=new_ing,
            )
        self.assertEqual(new_ing_tr.requests, [])
        # 新同步走新端點（同名 dataset_id 合法共存）
        src_m = str(uuid4())
        self._seed_source(source_id=src_m, revision=1)
        aid_m = self._seed_approval(
            source_id=src_m,
            revision=1,
            approval_id=str(uuid4()),
            instance_id=new_inst,
        )
        mig_sync = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            source_id=src_m,
            revision=1,
            instance_id=new_inst,
            dataset_id=self.dataset_id,
            channel="LINE",
            service_id="room-deluxe",
            language="zh-TW",
            purpose="POLICY",
            source_context_purpose="guest_terms",
            visibility="traveler_visible",
            document_payload=self.payload,
            approval_id=aid_m,
            approved_at=EFF_FROM,
            effective_from=EFF_FROM,
            effective_until=EFF_UNTIL,
            ingestion_connector=new_ing,
            now=BASE_TIME,
        )
        self.assertEqual(mig_sync["status"], "SUCCEEDED")
        self.assertEqual(
            new_ing_tr.requests[0].url,
            f"{new_url}/api/v1/datasets/{self.dataset_id}/documents",
        )
        self.assertEqual(
            self.db.doc_syncs[(self.tenant_a, src_m, 1)]["base_url"],
            new_url,
        )

        # 6. 並行同步：POST 期間另一連線嘗試原地變更 base_url 必拒，同步正常收斂至原端點；
        #    若繞過 SQL 竄改 mapping base_url，TX2 commit_source_document_sync_result 與
        #    commit_document_index_reconcile_result 亦拒寫。
        src_c = str(uuid4())
        self._seed_source(source_id=src_c, revision=1)
        aid_c = self._seed_approval(source_id=src_c, revision=1, approval_id=str(uuid4()), instance_id=new_inst)
        race_tr = _SyncFakeTransport([_sync_ok([{"id": "doc-conc-1"}]), _sync_ok({"id": "doc-conc-1"}), _sync_ok({})])
        orig_race_send = race_tr.send
        race_obs: dict[str, str | None] = {"err": None}

        def _race_hook(req: SyncHttpRequest) -> SyncHttpResponse:
            resp = orig_race_send(req)
            if req.method == "POST" and req.url.endswith("/documents") and race_obs["err"] is None:
                try:
                    self.db.execute(
                        "UPDATE ragflow_tenant_dataset SET base_url = %s WHERE tenant_id = %s AND instance_id = %s AND dataset_id = %s",
                        ("https://replacement.invalid", self.tenant_a, new_inst, self.dataset_id),
                    )
                except _FakeCheckViolation as exc:
                    race_obs["err"] = type(exc).__name__
            return resp

        race_tr.send = _race_hook
        conc_ing = ragflow_sync.create_ingestion_connector(
            self.ctx_a, instance_id=new_inst, dataset_id=self.dataset_id,
            credential_resolver=lambda _r: "k-a-new", transport=race_tr,
        )
        conc_res = ragflow_sync.sync_source_document(
            self.session_a, self.scope_a, source_id=src_c, revision=1,
            instance_id=new_inst, dataset_id=self.dataset_id,
            channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible",
            document_payload=self.payload, approval_id=aid_c, approved_at=EFF_FROM,
            effective_from=EFF_FROM, effective_until=EFF_UNTIL, ingestion_connector=conc_ing, now=BASE_TIME,
        )
        self.assertEqual(race_obs["err"], "_FakeCheckViolation")
        self.assertEqual(conc_res["status"], "SUCCEEDED")
        self.assertEqual(self.db.doc_syncs[(self.tenant_a, src_c, 1)]["base_url"], new_url)
        # 驗證 TX2 commit_document_index_reconcile_result 遇 base_url 漂移拒寫
        with self.session_a.command(self.scope_a) as ctx:
            rec_plan = ragflow_sync.prepare_document_index_reconcile(
                ctx, source_id=src_c, revision=1, ingestion_connector=conc_ing, now=BASE_TIME,
            )
        self.db.datasets[(self.tenant_a, new_inst, self.dataset_id)]["base_url"] = "https://replacement.invalid"
        try:
            with self.assertRaises(PermissionError):
                with self.session_a.command(self.scope_a) as ctx:
                    ragflow_sync.commit_document_index_reconcile_result(
                        ctx,
                        plan=rec_plan,
                        outcome=ragflow_sync.ReconcileIndexIoOutcome(
                            status="SUCCEEDED", reason="OK", retryable=False,
                            new_index_state="INDEXED", drift_fields=(),
                            verified={
                                "dataset_id": self.dataset_id,
                                "document_id": "doc-conc-1",
                                "document_name": rec_plan.remote_document_name,
                                "source_uri": self.payload.source_uri,
                                "source_hash": self.payload.source_hash,
                                "source_revision": "etag-v1",
                                "revision": 1,
                            },
                            remote_run="DONE",
                        ),
                    )
            self.assertNotEqual(self.db.doc_syncs[(self.tenant_a, src_c, 1)]["index_state"], "INDEXED")
            # 驗證 TX2 commit_source_document_sync_result 遇 base_url 漂移拒寫
            dummy_sync_plan = dataclasses.replace(
                ragflow_sync.SyncDispatchPlan(
                    action="FINALIZE_UPLOADED",
                    tenant_id=self.tenant_a,
                    store_id=self.tenant_a,
                    source_id=src_c,
                    revision=1,
                    source_revision="etag-v1",
                    instance_id=new_inst,
                    dataset_id=self.dataset_id,
                    operation_key=self.db.doc_syncs[(self.tenant_a, src_c, 1)]["operation_key"],
                    document_name=self.payload.document_name,
                    remote_document_name=rec_plan.remote_document_name,
                    channel="LINE",
                    service_id="room-deluxe",
                    language="zh-TW",
                    purpose="POLICY",
                    source_context_purpose="guest_terms",
                    visibility="traveler_visible",
                    source_uri=self.payload.source_uri,
                    source_hash=self.payload.source_hash,
                    trigger_parse=True,
                    document_payload=self.payload,
                    ragflow_document_id="doc-conc-1",
                    index_state="PENDING",
                    bound_doc_ids=frozenset(),
                    registered_boundary=ragflow_sync.RegisteredDatasetBoundary(
                        tenant_id=self.tenant_a,
                        instance_id=new_inst,
                        dataset_id=self.dataset_id,
                        isolation_mode="DEDICATED_DATASET",
                        credential_ref=new_cred,
                        base_url=new_url,
                    ),
                    synced_base_url=new_url,
                )
            )
            with self.assertRaises(PermissionError):
                with self.session_a.command(self.scope_a) as ctx:
                    ragflow_sync.commit_source_document_sync_result(
                        ctx,
                        plan=dummy_sync_plan,
                        outcome=ragflow_sync.SyncIoOutcome(
                            status="SUCCEEDED", reason="OK", retryable=False,
                            upload_state="UPLOADED", index_state="PENDING",
                            ragflow_document_id="doc-conc-1", metadata_synced=True,
                            parse_state="SCHEDULED",
                        ),
                    )
        finally:
            self.db.datasets[(self.tenant_a, new_inst, self.dataset_id)]["base_url"] = new_url

    def test_3bca70e5_p1_v1_1_0_ingestion_status_full_lifecycle_reconcile_and_recovery(self) -> None:
        """回歸 3bca70e5 P1：官方 v1.1.0 docs[].ingestion_status（無 run）全路徑正規化與舊 run 相容。"""
        self._register_default_dataset()

        def _base_kw(src: str, aid: str, *, trigger_parse: bool = True) -> dict:
            return dict(
                source_id=src,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                trigger_parse=trigger_parse,
                now=BASE_TIME,
            )

        # 1. 官方 COMPLETED → provenance 複核 → INDEXED → FOUND 1 citation；停用/漂移則阻擋引用
        src_ok = str(uuid4())
        self._seed_source(src_ok, 1, allow_derivation=True)
        aid_ok = self._seed_approval(source_id=src_ok, revision=1)
        doc_ok = "doc-v11-ok"
        sync_tr = _SyncFakeTransport([_sync_ok([{"id": doc_ok}]), _sync_ok({}), _sync_ok({})])
        synced = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=sync_tr),
            **_base_kw(src_ok, aid_ok),
        )
        self.assertEqual((synced["status"], synced["parse_state"], synced["index_state"]), ("SUCCEEDED", "SCHEDULED", "PENDING"))

        reconciled_ok = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_ok,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_ok, source_id=src_ok, ingestion_status="COMPLETED")]})
                ]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual((reconciled_ok["status"], reconciled_ok["parse_state"], reconciled_ok["index_state"]), ("SUCCEEDED", "DONE", "INDEXED"))
        good_chunk = {
            "id": "chunk-v11-1",
            "content": "入住時間為 15:00。",
            "document_id": doc_ok,
            "document_keyword": self._remote_name(source_id=src_ok),
            "dataset_id": self.dataset_id,
            "similarity": 0.92,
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
            clock=lambda: BASE_TIME,
            transport=_RetrievalFakeTransport([_ret_ok([good_chunk])]),
        )
        self.assertEqual(found.status, "FOUND")
        self.assertEqual(len(found.verified_citations), 1)

        expired = ragflow_sync.knowledge_search(
            self.viewer_a,
            channel="LINE",
            purpose="POLICY",
            visibility="traveler_visible",
            service_id="room-deluxe",
            language="zh-TW",
            query="幾點入住",
            config=self.config,
            clock=lambda: EFF_UNTIL,
            transport=_RetrievalFakeTransport([_ret_ok([good_chunk])]),
        )
        self.assertEqual((expired.status, len(expired.verified_citations)), ("NO_ANSWER", 0))

        # COMPLETED 但遠端停用（status="0"）或 metadata 漂移 → 阻擋引用且回 INDEX_LAG
        for drift_label, bad_doc in (
            ("disabled", self._remote_doc(doc_ok, source_id=src_ok, ingestion_status="COMPLETED", status="0")),
            ("hash-drift", self._remote_doc(doc_ok, source_id=src_ok, ingestion_status="COMPLETED", meta_override={"source_hash": "0" * 64})),
        ):
            with self.subTest(drift=drift_label):
                bad_rec = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src_ok,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(), transport=_SyncFakeTransport([_sync_ok({"docs": [bad_doc]})])
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual((bad_rec["status"], bad_rec["parse_state"], bad_rec["index_state"]), ("FAILED", "DONE", "LAGGING"))
                lag = ragflow_sync.knowledge_search(
                    self.viewer_a,
                    channel="LINE",
                    purpose="POLICY",
                    visibility="traveler_visible",
                    service_id="room-deluxe",
                    language="zh-TW",
                    query="幾點入住",
                    config=self.config,
                    clock=lambda: BASE_TIME,
                    transport=_RetrievalFakeTransport([]),
                )
                self.assertEqual((lag.status, lag.reason_code, len(lag.verified_citations)), ("UNKNOWN", "INDEX_LAG", 0))

        # 2. RECONCILE_PARSE：官方狀態全覆蓋（進行中不重送、COMPLETED 待 provenance、STOPPING 不重送後轉 STOPPED 可重試、UNSTART/UNKNOWN 維持 UNKNOWN）
        rp_cases = [
            ("CREATED", "SUCCEEDED", "PARSE_ALREADY_RUNNING", "SCHEDULED", "PENDING"),
            ("SCHEDULED", "SUCCEEDED", "PARSE_ALREADY_RUNNING", "SCHEDULED", "PENDING"),
            ("RUNNING", "SUCCEEDED", "PARSE_ALREADY_RUNNING", "SCHEDULED", "PENDING"),
            ("COMPLETED", "SUCCEEDED", "PARSE_ALREADY_DONE", "DONE", "PENDING"),
            ("STOPPING", "UNKNOWN", "PARSE_STOPPING", "UNKNOWN", "LAGGING"),
            ("UNSTART", "UNKNOWN", "PARSE_STATUS_UNCONFIRMED", "UNKNOWN", "LAGGING"),
            ("MYSTERY", "UNKNOWN", "PARSE_STATUS_UNCONFIRMED", "UNKNOWN", "LAGGING"),
            ("FAILED", "FAILED", "REMOTE_PARSE_FAILED", "FAILED", "FAILED"),
            ("STOPPED", "FAILED", "REMOTE_PARSE_CANCELLED", "FAILED", "FAILED"),
        ]
        for ing_status, exp_st, exp_reason, exp_parse, exp_idx in rp_cases:
            with self.subTest(reconcile_parse=ing_status):
                src = str(uuid4())
                self._seed_source(src, 1, allow_derivation=True)
                aid = self._seed_approval(source_id=src, revision=1)
                doc_id = f"doc-rp-{ing_status.lower()}"
                tr = _SyncFakeTransport([
                    _sync_ok([{"id": doc_id}]),
                    _sync_ok({}),
                    SyncHttpResponse(504, b""),
                    _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status=ing_status)]}),
                ])
                ing = RagflowIngestionConnector(self._boundary(), transport=tr)
                r1 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid))
                self.assertEqual((r1["status"], r1["parse_state"]), ("UNKNOWN", "UNKNOWN"))
                r2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid))
                self.assertEqual(
                    (r2["status"], r2["reason"], r2["parse_state"], r2["index_state"]),
                    (exp_st, exp_reason, exp_parse, exp_idx),
                )
                self.assertEqual(
                    [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests],
                    [("POST", "documents"), ("PATCH", doc_id), ("POST", "chunks"), ("GET", "documents")],
                )

        # STOPPING → 維持 UNKNOWN（零重送）→ STOPPED → 重試 POST /chunks → COMPLETED → INDEXED
        src_stop = str(uuid4())
        self._seed_source(src_stop, 1, allow_derivation=True)
        aid_stop = self._seed_approval(source_id=src_stop, revision=1)
        doc_stop = "doc-stop-rec"
        stop_tr = _SyncFakeTransport([
            _sync_ok([{"id": doc_stop}]),
            _sync_ok({}),
            SyncHttpResponse(504, b""),
            _sync_ok({"docs": [self._remote_doc(doc_stop, source_id=src_stop, ingestion_status="STOPPING")]}),
            _sync_ok({"docs": [self._remote_doc(doc_stop, source_id=src_stop, ingestion_status="STOPPED")]}),
            _sync_ok({}),
        ])
        stop_ing = RagflowIngestionConnector(self._boundary(), transport=stop_tr)
        ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=stop_ing, **_base_kw(src_stop, aid_stop))
        r_stopping = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=stop_ing, **_base_kw(src_stop, aid_stop))
        self.assertEqual((r_stopping["status"], r_stopping["reason"], r_stopping["parse_state"]), ("UNKNOWN", "PARSE_STOPPING", "UNKNOWN"))
        r_stopped = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=stop_ing, **_base_kw(src_stop, aid_stop))
        self.assertEqual((r_stopped["status"], r_stopped["reason"], r_stopped["parse_state"]), ("FAILED", "REMOTE_PARSE_CANCELLED", "FAILED"))
        r_retry = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=stop_ing, **_base_kw(src_stop, aid_stop))
        self.assertEqual((r_retry["status"], r_retry["parse_state"], r_retry["index_state"], r_retry["parse_attempt"]), ("SUCCEEDED", "SCHEDULED", "PENDING", 2))
        self.assertEqual(
            [(r.method, r.url.split("?")[0].split("/")[-1]) for r in stop_tr.requests],
            [
                ("POST", "documents"),
                ("PATCH", doc_stop),
                ("POST", "chunks"),
                ("GET", "documents"),
                ("GET", "documents"),
                ("POST", "chunks"),
            ],
        )

        # 3. RECONCILE_UPLOAD（list_documents）：覆蓋全部官方狀態、parse_attempt>=1 與 trigger_parse 開關
        ru_cases = [
            ("CREATED", True, "SUCCEEDED", "SCHEDULED", "PENDING", 0, False),
            ("SCHEDULED", True, "SUCCEEDED", "SCHEDULED", "PENDING", 0, False),
            ("RUNNING", True, "SUCCEEDED", "SCHEDULED", "PENDING", 0, False),
            ("COMPLETED", True, "SUCCEEDED", "DONE", "PENDING", 0, False),
            ("STOPPING", True, "UNKNOWN", "UNKNOWN", "LAGGING", 1, False),
            ("MYSTERY", True, "UNKNOWN", "UNKNOWN", "LAGGING", 1, False),
            ("FAILED", False, "SUCCEEDED", "FAILED", "FAILED", 0, False),
            ("STOPPED", False, "SUCCEEDED", "FAILED", "LAGGING", 0, False),
            ("FAILED", True, "SUCCEEDED", "SCHEDULED", "PENDING", 1, True),
            ("STOPPED", True, "SUCCEEDED", "SCHEDULED", "PENDING", 1, True),
            ("UNSTART", True, "SUCCEEDED", "SCHEDULED", "PENDING", 1, True),
        ]
        for ing_status, trig, exp_st, exp_parse, exp_idx, exp_attempt, exp_chunks_post in ru_cases:
            with self.subTest(reconcile_upload=ing_status, trigger_parse=trig):
                src = str(uuid4())
                self._seed_source(src, 1, allow_derivation=True)
                aid = self._seed_approval(source_id=src, revision=1)
                doc_id = f"doc-ru-{ing_status.lower()}-{int(trig)}"
                resps = [
                    TimeoutError("upload response lost"),
                    _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status=ing_status)]}),
                    _sync_ok({}),
                ]
                if exp_chunks_post:
                    resps.append(_sync_ok({}))
                tr = _SyncFakeTransport(resps)
                ing = RagflowIngestionConnector(self._boundary(), transport=tr)
                u1 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid, trigger_parse=trig))
                self.assertEqual((u1["status"], u1["upload_state"]), ("UNKNOWN", "UNKNOWN"))
                u2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing, **_base_kw(src, aid, trigger_parse=trig))
                self.assertEqual(
                    (u2["status"], u2["parse_state"], u2["index_state"], u2["parse_attempt"]),
                    (exp_st, exp_parse, exp_idx, exp_attempt),
                )
                expected_seq = [("POST", "documents"), ("GET", "documents"), ("PATCH", doc_id)]
                if exp_chunks_post:
                    expected_seq.append(("POST", "chunks"))
                self.assertEqual([(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests], expected_seq)

        # 4. reconcile_document_index：官方非完成狀態與未知狀態絕不誤判 INDEXED，並同步衍生 parse_state
        idx_cases = [
            ("CREATED", "PENDING", "SCHEDULED"),
            ("SCHEDULED", "PENDING", "SCHEDULED"),
            ("RUNNING", "PENDING", "SCHEDULED"),
            ("UNSTART", "PENDING", "SCHEDULED"),
            ("STOPPING", "LAGGING", "UNKNOWN"),
            ("STOPPED", "LAGGING", "FAILED"),
            ("FAILED", "FAILED", "FAILED"),
            ("FUTURE_STATUS", "LAGGING", "UNKNOWN"),
        ]
        src_idx = str(uuid4())
        self._seed_source(src_idx, 1, allow_derivation=True)
        aid_idx = self._seed_approval(source_id=src_idx, revision=1)
        doc_idx = "doc-idx-states"
        ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(), transport=_SyncFakeTransport([_sync_ok([{"id": doc_idx}]), _sync_ok({}), _sync_ok({})])
            ),
            **_base_kw(src_idx, aid_idx),
        )
        for ing_status, exp_idx, exp_parse in idx_cases:
            with self.subTest(reconcile_index=ing_status):
                rec = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src_idx,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(),
                        transport=_SyncFakeTransport([
                            _sync_ok({"docs": [self._remote_doc(doc_idx, source_id=src_idx, ingestion_status=ing_status)]})
                        ]),
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual((rec["status"], rec["index_state"], rec["parse_state"]), ("SUCCEEDED", exp_idx, exp_parse))

        # 5. 舊版 run 格式相容（DONE/3, RUNNING/1, FAIL/4, CANCEL/2, UNSTART/0）與衝突優先序
        src_leg = str(uuid4())
        self._seed_source(src_leg, 1, allow_derivation=True)
        aid_leg = self._seed_approval(source_id=src_leg, revision=1)
        doc_leg = "doc-legacy-compat"
        ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(), transport=_SyncFakeTransport([_sync_ok([{"id": doc_leg}]), _sync_ok({}), _sync_ok({})])
            ),
            **_base_kw(src_leg, aid_leg),
        )
        for legacy_run, exp_idx, exp_parse in (
            ("UNSTART", "PENDING", "SCHEDULED"),
            ("0", "PENDING", "SCHEDULED"),
            ("RUNNING", "PENDING", "SCHEDULED"),
            ("1", "PENDING", "SCHEDULED"),
            ("FAIL", "FAILED", "FAILED"),
            ("4", "FAILED", "FAILED"),
            ("CANCEL", "LAGGING", "FAILED"),
            ("2", "LAGGING", "FAILED"),
            ("DONE", "INDEXED", "DONE"),
            ("3", "INDEXED", "DONE"),
        ):
            with self.subTest(legacy_run=legacy_run):
                rec = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src_leg,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(),
                        transport=_SyncFakeTransport([
                            _sync_ok({"docs": [self._remote_doc(doc_leg, source_id=src_leg, run=legacy_run)]})
                        ]),
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual((rec["status"], rec["index_state"], rec["parse_state"]), ("SUCCEEDED", exp_idx, exp_parse))

        # 衝突回傳：ingestion_status="RUNNING" 且 run="DONE" 必維持 PENDING（絕不採信 run="DONE"）
        conflict_rec = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_leg,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_leg, source_id=src_leg, ingestion_status="RUNNING", run="DONE")]})
                ]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual((conflict_rec["status"], conflict_rec["index_state"], conflict_rec["parse_state"]), ("SUCCEEDED", "PENDING", "SCHEDULED"))

    def test_80a2c534_p1_consecutive_reconcile_uncertain_blocks_stale_failed_retry_and_fences_concurrency(self) -> None:
        """回歸 80a2c534 P1：連續對帳遇 STOPPING/UNKNOWN/UNSTART/504 必清除舊 FAILED 轉 UNKNOWN，阻止盲目重送並強化併發圍欄。"""
        ragflow_sync.register_tenant_dataset(
            self.ctx_a,
            instance_id=self.instance_id,
            dataset_id=self.dataset_id,
            isolation_mode="DEDICATED_DATASET",
            credential_ref=self.cred_ref,
            base_url="http://ragflow.internal:9380",
            embedding_model="BAAI/bge-m3@BAAI",
        )

        def _base_kw(src: str, aid: str, *, trigger_parse: bool = True) -> dict:
            return dict(
                source_id=src,
                revision=1,
                instance_id=self.instance_id,
                dataset_id=self.dataset_id,
                channel="LINE",
                service_id="room-deluxe",
                language="zh-TW",
                purpose="POLICY",
                source_context_purpose="guest_terms",
                visibility="traveler_visible",
                document_payload=self.payload,
                approval_id=aid,
                approved_at=EFF_FROM,
                effective_from=EFF_FROM,
                effective_until=EFF_UNTIL,
                trigger_parse=trigger_parse,
                now=BASE_TIME,
            )

        def _seq(tr: _SyncFakeTransport) -> list[tuple[str, str]]:
            return [(r.method, r.url.split("?")[0].split("/")[-1]) for r in tr.requests]

        def _init_doc(doc_id: str, *, trigger_parse: bool = True) -> tuple[str, str]:
            src = str(uuid4())
            self._seed_source(src, 1, allow_derivation=True)
            aid = self._seed_approval(source_id=src, revision=1)
            resps = [_sync_ok([{"id": doc_id}]), _sync_ok({})]
            if trigger_parse:
                resps.append(_sync_ok({}))
            ragflow_sync.sync_source_document(
                self.session_a,
                self.scope_a,
                ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=_SyncFakeTransport(resps)),
                **_base_kw(src, aid, trigger_parse=trigger_parse),
            )
            return src, aid

        # 1. 連續對帳：FAILED -> STOPPING / MYSTERY / UNSTART -> 清除舊 FAILED 為 UNKNOWN，下次 sync 必先 GET（零 POST /chunks）
        for second_status, exp_idx, exp_reason in (
            ("STOPPING", "LAGGING", "PARSE_STOPPING"),
            ("MYSTERY", "LAGGING", "PARSE_STATUS_UNCONFIRMED"),
            ("UNSTART", "PENDING", "PARSE_STATUS_UNCONFIRMED"),
        ):
            with self.subTest(after_failed=second_status):
                doc_id = f"doc-seq-{second_status.lower()}"
                src, aid = _init_doc(doc_id, trigger_parse=True)
                r1 = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(),
                        transport=_SyncFakeTransport([
                            _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status="FAILED")]})
                        ]),
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual((r1["index_state"], r1["parse_state"], r1["parse_attempt"]), ("FAILED", "FAILED", 1))
                r2 = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(),
                        transport=_SyncFakeTransport([
                            _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status=second_status)]})
                        ]),
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual((r2["index_state"], r2["parse_state"], r2["parse_attempt"]), (exp_idx, "UNKNOWN", 1))
                tr3 = _SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status=second_status)]}),
                    _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status="STOPPED")]}),
                    _sync_ok({}),
                ])
                ing3 = RagflowIngestionConnector(self._boundary(), transport=tr3)
                r3 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing3, **_base_kw(src, aid))
                self.assertEqual((r3["status"], r3["reason"], r3["parse_state"], r3["parse_attempt"]), ("UNKNOWN", exp_reason, "UNKNOWN", 1))
                self.assertEqual(_seq(tr3), [("GET", "documents")])
                r4 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing3, **_base_kw(src, aid))
                self.assertEqual((r4["status"], r4["reason"], r4["parse_state"], r4["parse_attempt"]), ("FAILED", "REMOTE_PARSE_CANCELLED", "FAILED", 1))
                self.assertEqual(_seq(tr3), [("GET", "documents"), ("GET", "documents")])
                r5 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing3, **_base_kw(src, aid))
                self.assertEqual((r5["status"], r5["parse_state"], r5["index_state"], r5["parse_attempt"]), ("SUCCEEDED", "SCHEDULED", "PENDING", 2))
                self.assertEqual(_seq(tr3), [("GET", "documents"), ("GET", "documents"), ("POST", "chunks")])

        # 1b. FAILED 後 reconcile 遇 HTTP 504（無遠端狀態）亦必清除舊 FAILED 為 UNKNOWN 並強制先 GET
        doc_504 = "doc-seq-504"
        src_504, aid_504 = _init_doc(doc_504, trigger_parse=True)
        ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_504,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_504, source_id=src_504, ingestion_status="FAILED")]})
                ]),
            ),
            now=BASE_TIME,
        )
        r504 = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_504,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([SyncHttpResponse(504, b"")]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual((r504["status"], r504["index_state"], r504["parse_state"], r504["parse_attempt"]), ("UNKNOWN", "LAGGING", "UNKNOWN", 1))
        tr_504 = _SyncFakeTransport([
            _sync_ok({"docs": [self._remote_doc(doc_504, source_id=src_504, ingestion_status="RUNNING")]}),
        ])
        s504 = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_504),
            **_base_kw(src_504, aid_504),
        )
        self.assertEqual((s504["status"], s504["reason"], s504["parse_state"], s504["parse_attempt"]), ("SUCCEEDED", "PARSE_ALREADY_RUNNING", "SCHEDULED", 1))
        self.assertEqual(_seq(tr_504), [("GET", "documents")])

        # 2. 對照組：明確 FAILED / STOPPED 可重試（POST /chunks 一次）；RUNNING / COMPLETED 不重送
        for retry_status, exp_idx in (("FAILED", "FAILED"), ("STOPPED", "LAGGING")):
            with self.subTest(control_retry=retry_status):
                doc_id = f"doc-ctl-{retry_status.lower()}"
                src, aid = _init_doc(doc_id, trigger_parse=True)
                for st in ("FAILED", retry_status):
                    rec = ragflow_sync.reconcile_document_index(
                        self.session_a,
                        self.scope_a,
                        source_id=src,
                        require_index_change=False,
                        revision=1,
                        ingestion_connector=RagflowIngestionConnector(
                            self._boundary(),
                            transport=_SyncFakeTransport([
                                _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status=st)]})
                            ]),
                        ),
                        now=BASE_TIME,
                    )
                self.assertEqual((rec["index_state"], rec["parse_state"]), (exp_idx, "FAILED"))
                tr_ctl = _SyncFakeTransport([_sync_ok({})])
                res = ragflow_sync.sync_source_document(
                    self.session_a,
                    self.scope_a,
                    ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_ctl),
                    **_base_kw(src, aid),
                )
                self.assertEqual((res["status"], res["parse_state"], res["parse_attempt"]), ("SUCCEEDED", "SCHEDULED", 2))
                self.assertEqual(_seq(tr_ctl), [("POST", "chunks")])

        for no_retry_status, exp_idx, exp_parse in (
            ("RUNNING", "PENDING", "SCHEDULED"),
            ("COMPLETED", "INDEXED", "DONE"),
        ):
            with self.subTest(control_no_retry=no_retry_status):
                doc_id = f"doc-ctl-{no_retry_status.lower()}"
                src, aid = _init_doc(doc_id, trigger_parse=True)
                for st in ("FAILED", no_retry_status):
                    rec = ragflow_sync.reconcile_document_index(
                        self.session_a,
                        self.scope_a,
                        source_id=src,
                        require_index_change=False,
                        revision=1,
                        ingestion_connector=RagflowIngestionConnector(
                            self._boundary(),
                            transport=_SyncFakeTransport([
                                _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status=st)]})
                            ]),
                        ),
                        now=BASE_TIME,
                    )
                self.assertEqual((rec["index_state"], rec["parse_state"]), (exp_idx, exp_parse))
                tr_ctl = _SyncFakeTransport([])
                res = ragflow_sync.sync_source_document(
                    self.session_a,
                    self.scope_a,
                    ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_ctl),
                    **_base_kw(src, aid),
                )
                self.assertEqual((res["status"], res["reason"], res["parse_state"], res["parse_attempt"]), ("SUCCEEDED", "ALREADY_SYNCED", exp_parse, 1))
                self.assertEqual(_seq(tr_ctl), [])

        # COMPLETED 但停用（LAGGING/DONE）：只做 FINALIZE_UPLOADED PATCH，零 POST /chunks
        doc_dis = "doc-ctl-completed-disabled"
        src_dis, aid_dis = _init_doc(doc_dis, trigger_parse=True)
        ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_dis,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_dis, source_id=src_dis, ingestion_status="FAILED")]})
                ]),
            ),
            now=BASE_TIME,
        )
        rec_dis = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_dis,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_dis, source_id=src_dis, ingestion_status="COMPLETED", status="0")]})
                ]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual((rec_dis["index_state"], rec_dis["parse_state"]), ("LAGGING", "DONE"))
        tr_dis = _SyncFakeTransport([_sync_ok({})])
        res_dis = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_dis),
            **_base_kw(src_dis, aid_dis),
        )
        self.assertEqual((res_dis["status"], res_dis["parse_state"], res_dis["parse_attempt"]), ("SUCCEEDED", "DONE", 1))
        self.assertEqual(_seq(tr_dis), [("PATCH", doc_dis)])

        # 3. install.sql:379 parse_attempt==0 防護
        for st in ("STOPPING", "MYSTERY"):
            with self.subTest(not_requested_to_unknown=st):
                doc_id = f"doc-nr-{st.lower()}"
                src, aid = _init_doc(doc_id, trigger_parse=False)
                rec = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(
                        self._boundary(),
                        transport=_SyncFakeTransport([
                            _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status=st)]})
                        ]),
                    ),
                    now=BASE_TIME,
                )
                self.assertEqual((rec["parse_state"], rec["parse_attempt"]), ("UNKNOWN", 1))
                row = self.db.committed_doc_syncs[(self.tenant_a, src, 1)]
                self.assertEqual((row["parse_state"], row["parse_attempt"]), ("UNKNOWN", 1))
                tr_nr = _SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status=st)]})
                ])
                s_nr = ragflow_sync.sync_source_document(
                    self.session_a,
                    self.scope_a,
                    ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_nr),
                    **_base_kw(src, aid),
                )
                self.assertEqual((s_nr["status"], s_nr["parse_state"], s_nr["parse_attempt"]), ("UNKNOWN", "UNKNOWN", 1))
                self.assertEqual(_seq(tr_nr), [("GET", "documents")])

        doc_f0 = "doc-f0-stopping"
        src_f0, aid_f0 = _init_doc(doc_f0, trigger_parse=False)
        rf0_1 = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_f0,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_f0, source_id=src_f0, ingestion_status="FAILED")]})
                ]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual((rf0_1["parse_state"], rf0_1["parse_attempt"]), ("FAILED", 0))
        rf0_2 = ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_f0,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([
                    _sync_ok({"docs": [self._remote_doc(doc_f0, source_id=src_f0, ingestion_status="STOPPING")]})
                ]),
            ),
            now=BASE_TIME,
        )
        self.assertEqual((rf0_2["parse_state"], rf0_2["parse_attempt"]), ("UNKNOWN", 1))
        tr_f0 = _SyncFakeTransport([
            _sync_ok({"docs": [self._remote_doc(doc_f0, source_id=src_f0, ingestion_status="STOPPING")]})
        ])
        s_f0 = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_f0),
            **_base_kw(src_f0, aid_f0),
        )
        self.assertEqual((s_f0["status"], s_f0["parse_state"], s_f0["parse_attempt"]), ("UNKNOWN", "UNKNOWN", 1))
        self.assertEqual(_seq(tr_f0), [("GET", "documents")])

        for benign_label in ("UNSTART", "HTTP_504"):
            with self.subTest(not_requested_stays_not_requested=benign_label):
                doc_id = "doc-nr-unstart" if benign_label == "UNSTART" else "doc-nr-504"
                src, aid = _init_doc(doc_id, trigger_parse=False)
                resp = (
                    _sync_ok({"docs": [self._remote_doc(doc_id, source_id=src, ingestion_status="UNSTART")]})
                    if benign_label == "UNSTART"
                    else SyncHttpResponse(504, b"")
                )
                rec = ragflow_sync.reconcile_document_index(
                    self.session_a,
                    self.scope_a,
                    source_id=src,
                    require_index_change=False,
                    revision=1,
                    ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=_SyncFakeTransport([resp])),
                    now=BASE_TIME,
                )
                self.assertEqual((rec["parse_state"], rec["parse_attempt"]), ("NOT_REQUESTED", 0))
                tr_b = _SyncFakeTransport([_sync_ok({})])
                s_b = ragflow_sync.sync_source_document(
                    self.session_a,
                    self.scope_a,
                    ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_b),
                    **_base_kw(src, aid),
                )
                self.assertEqual((s_b["status"], s_b["parse_state"], s_b["parse_attempt"]), ("SUCCEEDED", "SCHEDULED", 1))
                self.assertEqual(_seq(tr_b), [("POST", "chunks")])

        # 4a. 同 parse_attempt=1 併發 reconcile_document_index：舊 R1(FAILED) 不得覆寫較新 R2(STOPPING->UNKNOWN)
        doc_c1 = "doc-conc-rec-rec"
        src_c1, aid_c1 = _init_doc(doc_c1, trigger_parse=True)
        tr_c1 = _SyncFakeTransport([
            _sync_ok({"docs": [self._remote_doc(doc_c1, source_id=src_c1, ingestion_status="FAILED")]}),
            _sync_ok({"docs": [self._remote_doc(doc_c1, source_id=src_c1, ingestion_status="STOPPING")]}),
            _sync_ok({"docs": [self._remote_doc(doc_c1, source_id=src_c1, ingestion_status="STOPPING")]}),
        ])
        ing_c1 = RagflowIngestionConnector(self._boundary(), transport=tr_c1)
        orig_send_c1 = tr_c1.send
        obs_c1: dict = {"done": False}

        def _hook_c1(req: SyncHttpRequest) -> SyncHttpResponse:
            resp = orig_send_c1(req)
            if req.method == "GET" and not obs_c1["done"]:
                obs_c1["done"] = True
                tr_c1.send = orig_send_c1
                obs_c1["R2"] = ragflow_sync.reconcile_document_index(
                    self.session_a, self.scope_a, require_index_change=False, source_id=src_c1, revision=1, ingestion_connector=ing_c1, now=BASE_TIME
                )
            return resp

        tr_c1.send = _hook_c1
        r_c1 = ragflow_sync.reconcile_document_index(
            self.session_a, self.scope_a, require_index_change=False, source_id=src_c1, revision=1, ingestion_connector=ing_c1, now=BASE_TIME
        )
        self.assertEqual((obs_c1["R2"]["index_state"], obs_c1["R2"]["parse_state"], obs_c1["R2"]["parse_attempt"]), ("LAGGING", "UNKNOWN", 1))
        self.assertEqual((r_c1["reason"], r_c1["parse_state"], r_c1["parse_attempt"]), ("STALE_RESULT_IGNORED", "UNKNOWN", 1))
        tr_c1_after = _SyncFakeTransport([
            _sync_ok({"docs": [self._remote_doc(doc_c1, source_id=src_c1, ingestion_status="STOPPING")]})
        ])
        s_c1 = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_c1_after),
            **_base_kw(src_c1, aid_c1),
        )
        self.assertEqual((s_c1["status"], s_c1["reason"], s_c1["parse_state"]), ("UNKNOWN", "PARSE_STOPPING", "UNKNOWN"))
        self.assertEqual(_seq(tr_c1_after), [("GET", "documents")])

        # 4b. 同 parse_attempt=1 併發 RECONCILE_PARSE：舊 S1(FAILED) 不得覆寫較新 R(STOPPING->UNKNOWN)
        doc_c2 = "doc-conc-rp-rec"
        src_c2, aid_c2 = _init_doc(doc_c2, trigger_parse=True)
        # 先轉為 UNKNOWN(1) 讓下次 sync 走 RECONCILE_PARSE
        ragflow_sync.reconcile_document_index(
            self.session_a,
            self.scope_a,
            source_id=src_c2,
            require_index_change=False,
            revision=1,
            ingestion_connector=RagflowIngestionConnector(
                self._boundary(),
                transport=_SyncFakeTransport([SyncHttpResponse(504, b"")]),
            ),
            now=BASE_TIME,
        )
        tr_c2 = _SyncFakeTransport([
            _sync_ok({"docs": [self._remote_doc(doc_c2, source_id=src_c2, ingestion_status="FAILED")]}),
            _sync_ok({"docs": [self._remote_doc(doc_c2, source_id=src_c2, ingestion_status="STOPPING")]}),
        ])
        ing_c2 = RagflowIngestionConnector(self._boundary(), transport=tr_c2)
        orig_send_c2 = tr_c2.send
        obs_c2: dict = {"done": False}

        def _hook_c2(req: SyncHttpRequest) -> SyncHttpResponse:
            resp = orig_send_c2(req)
            if req.method == "GET" and not obs_c2["done"]:
                obs_c2["done"] = True
                tr_c2.send = orig_send_c2
                obs_c2["R"] = ragflow_sync.reconcile_document_index(
                    self.session_a, self.scope_a, require_index_change=False, source_id=src_c2, revision=1, ingestion_connector=ing_c2, now=BASE_TIME
                )
            return resp

        tr_c2.send = _hook_c2
        s1_c2 = ragflow_sync.sync_source_document(self.session_a, self.scope_a, ingestion_connector=ing_c2, **_base_kw(src_c2, aid_c2))
        self.assertEqual((obs_c2["R"]["index_state"], obs_c2["R"]["parse_state"], obs_c2["R"]["parse_attempt"]), ("LAGGING", "UNKNOWN", 1))
        self.assertEqual((s1_c2["status"], s1_c2["reason"], s1_c2["parse_state"], s1_c2["parse_attempt"]), ("UNKNOWN", "STALE_RESULT_IGNORED", "UNKNOWN", 1))
        tr_c2_after = _SyncFakeTransport([
            _sync_ok({"docs": [self._remote_doc(doc_c2, source_id=src_c2, ingestion_status="STOPPING")]})
        ])
        s2_c2 = ragflow_sync.sync_source_document(
            self.session_a,
            self.scope_a,
            ingestion_connector=RagflowIngestionConnector(self._boundary(), transport=tr_c2_after),
            **_base_kw(src_c2, aid_c2),
        )
        self.assertEqual((s2_c2["status"], s2_c2["reason"], s2_c2["parse_state"]), ("UNKNOWN", "PARSE_STOPPING", "UNKNOWN"))
        self.assertEqual(_seq(tr_c2_after), [("GET", "documents")])

    def test_reconcile_requires_index_change_before_transaction_or_io(self) -> None:
        session = SimpleNamespace(command=lambda scope: self.fail("缺少通知設定不得進入對帳交易"))
        transport = _SyncFakeTransport([])
        with self.assertRaisesRegex(ValueError, "on_index_change"):
            ragflow_sync.reconcile_document_index(
                session, self.scope_a, source_id=self.source_id, revision=1,
                ingestion_connector=self._connector(transport),
            )
        self.assertEqual(transport.requests, [])

    def test_withdraw_requires_index_change_before_transaction_or_io(self) -> None:
        session = SimpleNamespace(command=lambda scope: self.fail("缺少通知設定不得進入撤回交易"))
        transport = _SyncFakeTransport([])
        with self.assertRaisesRegex(ValueError, "on_index_change"):
            ragflow_sync.withdraw_source_document(
                session, self.scope_a, source_id=self.source_id, revision=1, purpose="guest_terms",
                reason="停止適用", ingestion_connector=self._connector(transport),
            )
        self.assertEqual(transport.requests, [])

    def test_notification_failure_preserves_committed_state_without_repeating_io(self) -> None:
        self._register_default_dataset()
        self._sync(self._seed_approval(), _SyncFakeTransport(
            [_sync_ok([{"id": "doc-a-1"}]), _sync_ok({"id": "doc-a-1"}), _sync_ok({})]))
        engine = _FakeEngine([self._remote_doc()])
        notified = []

        def unavailable(result: dict) -> None:
            notified.append((result["index_state"], self._row()["index_state"], self.db.info.transaction_status.name))
            raise RuntimeError("private detail")

        indexed = ragflow_sync.reconcile_document_index(
            self.session_a, self.scope_a, source_id=self.source_id, revision=1, now=BASE_TIME,
            ingestion_connector=self._connector(engine), on_index_change=unavailable, require_index_change=True,
        )
        self.assertEqual(engine.calls, ["GET"])
        withdrawn = ragflow_sync.withdraw_source_document(
            self.session_a, self.scope_a, source_id=self.source_id, revision=1, purpose="guest_terms",
            reason="停止適用", ingestion_connector=self._connector(engine), withdraw_governance=False,
            on_index_change=unavailable, require_index_change=True,
        )
        self.assertEqual(engine.calls.count("DELETE"), 1)
        self.assertEqual(notified, [("INDEXED", "INDEXED", "IDLE"), ("DELETED", "DELETED", "IDLE")])
        for result in (indexed, withdrawn):
            self.assertIsNone(result["index_change"])
            self.assertEqual(result["index_change_error"], "RuntimeError")
            self.assertNotIn("private detail", str(result))

    def test_managed_notification_cannot_be_disabled_or_replaced(self) -> None:
        with self.assertRaisesRegex(ValueError, "index_change_coordinator"):
            ragflow_sync.SourceIngestionDispatcher(None)
        dispatcher = ragflow_sync.SourceIngestionDispatcher(lambda *_: None)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            dispatcher.index_change_coordinator = None
        session = SimpleNamespace(command=lambda _: self.fail("不得進入交易"))
        target = dict(source_id=self.source_id, revision=1)
        for override in (dict(on_index_change=None), dict(require_index_change=False)):
            with self.assertRaises(TypeError):
                dispatcher.reconcile_document_index(session, self.scope_a, **target, ingestion_connector=None, **override)
        with self.assertRaisesRegex(ValueError, "on_index_change"):
            ragflow_sync.replay_document_index_change(session, self.scope_a, **target)
        with self.assertRaisesRegex(ValueError, "布林"):
            ragflow_sync.reconcile_document_index(
                session, self.scope_a, **target, ingestion_connector=None, require_index_change=0,
            )

    # --- 還原舊備份後對帳已撤回文件 ---

    def _deleted_document(self) -> dict:
        """以正式流程同步、索引並撤回一份文件；回傳其平台紀錄。"""
        self._register_default_dataset()
        self._sync(self._seed_approval(), _SyncFakeTransport(
            [_sync_ok([{"id": "doc-a-1"}]), _sync_ok({"id": "doc-a-1"}), _sync_ok({})]))
        indexed = ragflow_sync.reconcile_document_index(
            self.session_a, self.scope_a, require_index_change=False, source_id=self.source_id, revision=1, now=BASE_TIME,
            ingestion_connector=self._connector(_SyncFakeTransport([_sync_ok({"docs": [self._remote_doc()]})])),
        )
        self.assertEqual(indexed["index_state"], "INDEXED")
        withdrawn = ragflow_sync.withdraw_source_document(
            self.session_a, self.scope_a, require_index_change=False, source_id=self.source_id, revision=1, purpose="guest_terms",
            reason="政策撤回", ingestion_connector=self._connector(_FakeEngine([self._remote_doc()])),
            withdraw_governance=False,
        )
        self.assertEqual(withdrawn["index_state"], "DELETED")
        return self._row()

    def _connector(self, transport) -> RagflowIngestionConnector:
        return RagflowIngestionConnector(self._boundary(), transport=transport)

    def _sync(self, approval_id: str, transport) -> dict:
        return ragflow_sync.sync_source_document(
            self.session_a, self.scope_a, source_id=self.source_id, revision=1, instance_id=self.instance_id,
            dataset_id=self.dataset_id, channel="LINE", service_id="room-deluxe", language="zh-TW", purpose="POLICY",
            source_context_purpose="guest_terms", visibility="traveler_visible", document_payload=self.payload,
            approval_id=approval_id, approved_at=EFF_FROM, effective_from=EFF_FROM, effective_until=EFF_UNTIL,
            ingestion_connector=self._connector(transport), now=BASE_TIME,
        )

    def _row(self) -> dict:
        return self.db.committed_doc_syncs[(self.tenant_a, self.source_id, 1)]

    def _reconcile_deleted(self, transport) -> dict:
        return ragflow_sync.reconcile_deleted_document(
            self.session_a, self.scope_a, source_id=self.source_id, revision=1,
            ingestion_connector=self._connector(transport),
        )

    def _assert_blocked(self, _request=None) -> None:
        """外部 I/O 期間沒有未提交交易，且撤回標記與檢索阻擋持續有效。"""
        self.assertFalse(self.db.in_transaction)
        self.assertIsNotNone(self._row()["revoked_at"])
        search = ragflow_sync.knowledge_search(
            self.viewer_a, channel="LINE", purpose="POLICY", visibility="traveler_visible", query="幾點入住",
            config=self.config, transport=_RetrievalFakeTransport([]), clock=lambda: BASE_TIME,
        )
        self.assertEqual((search.status, search.verified_citations), ("NO_ANSWER", ()))

    def _audits(self, action: str = "RAGFLOW_DOC_DELETED_RECONCILE") -> list[dict]:
        return [detail for name, _, detail in self.db.audits if name == action]

    def test_restored_document_is_missed_by_retry_and_cleared_by_deleted_reconcile(self) -> None:
        self._deleted_document()
        engine = _FakeEngine([self._remote_doc()], before_send=self._assert_blocked)

        # 缺口：引擎內仍有同一文件，重試刪除卻不送任何請求就回報已刪除。
        missed = ragflow_sync.retry_pending_delete(
            self.session_a, self.scope_a, source_id=self.source_id, revision=1,
            ingestion_connector=self._connector(engine),
        )
        self.assertEqual((missed["index_state"], missed["deleted"]), ("DELETED", True))
        self.assertEqual((engine.calls, list(engine.docs)), ([], ["doc-a-1"]))

        cleared = self._reconcile_deleted(engine)
        self.assertEqual(engine.calls, ["GET", "PATCH", "DELETE", "GET"])
        self.assertEqual(engine.docs, {})
        self.assertEqual((cleared["index_state"], cleared["resurfaced"], cleared["engine_cleared"], cleared["reason"]),
                         ("DELETED", True, True, "OK"))
        self._assert_blocked()

        # 重複執行只查清單，結果一致，也不改動刪除紀錄。
        settled = self._row()
        repeats = [self._reconcile_deleted(engine) for _ in range(2)]
        self.assertEqual(repeats[0], repeats[1])
        self.assertEqual((repeats[0]["resurfaced"], repeats[0]["engine_cleared"], repeats[0]["reason"]),
                         (False, True, "REMOTE_DOCUMENT_ABSENT"))
        self.assertEqual(engine.calls, ["GET", "PATCH", "DELETE", "GET", "GET", "GET"])
        self.assertEqual(self._row(), settled)
        self.assertEqual([item["reason"] for item in self._audits()],
                         ["REMOTE_DOCUMENT_RESURFACED", "REMOTE_DOCUMENT_ABSENT", "REMOTE_DOCUMENT_ABSENT"])
        self.assertEqual(len(self._audits("RAGFLOW_DOC_DELETED_RECONCILE_PREPARE")), 3)

    def test_deleted_reconcile_list_failure_is_unconfirmed_and_retryable(self) -> None:
        before = self._deleted_document()
        for failure in (
            TimeoutError(), OSError("down"), SyncHttpResponse(503, b""), SyncHttpResponse(401, b""),
            _sync_ok({}), _sync_error("you don't own the dataset ds-a"), _sync_error("you don't own the document other.txt"),
        ):
            with self.subTest(failure=failure):
                engine = _FakeEngine([self._remote_doc()], before_send=self._assert_blocked)
                engine.failures["GET"] = failure
                result = self._reconcile_deleted(engine)
                self.assertEqual((result["engine_cleared"], result["resurfaced"], result["retryable"]), (False, False, True))
                self.assertTrue(result["reason"].startswith("RECONCILE_LIST_"))
                self.assertEqual(engine.calls, ["GET"])
                self.assertEqual(self._row(), before)
                self.assertFalse(self._audits()[-1]["engine_cleared"])

    def test_deleted_reconcile_never_deletes_unproven_documents(self) -> None:
        before = self._deleted_document()
        name = self._remote_name()
        own = self._remote_doc()
        bare = {"dataset_id": self.dataset_id, "name": name, "size": len(self.content)}
        cases = {
            "同名異件": ([{**own, "id": "other", "meta_fields": {"operation_key": "other"}}], True, "REMOTE_DOCUMENT_ABSENT"),
            "原識別但歸屬不符": ([self._remote_doc(meta_override={"operation_key": "other"})], False,
                          "REMOTE_DOCUMENT_OWNERSHIP_MISMATCH"),
            "其他租戶": ([self._remote_doc(meta_override={"operation_key": "ragflow-sync:tenant-b"})], False,
                      "REMOTE_DOCUMENT_OWNERSHIP_MISMATCH"),
            "其他 dataset": ([self._remote_doc(dataset_id="ds-b")], False, "REMOTE_DOCUMENT_OWNERSHIP_MISMATCH"),
            "長度不符": ([{**bare, "id": "doc-a-1", "size": 999}], False, "REMOTE_DOCUMENT_OWNERSHIP_MISMATCH"),
            "識別不同": ([self._remote_doc("doc-a-2")], False, "REMOTE_DOCUMENT_ID_MISMATCH"),
            "多筆相符": ([own, self._remote_doc("doc-a-2")], False, "AMBIGUOUS_REMOTE_DOCUMENT"),
        }
        for label, (docs, cleared, reason) in cases.items():
            with self.subTest(label):
                engine = _FakeEngine(docs, before_send=self._assert_blocked)
                result = self._reconcile_deleted(engine)
                self.assertEqual((result["engine_cleared"], result["resurfaced"], result["reason"]), (cleared, False, reason))
                self.assertEqual((engine.calls, len(engine.docs)), (["GET"], len(docs)))
                self.assertEqual(self._row(), before)

    def test_deleted_reconcile_without_recorded_id_deletes_only_proven_match(self) -> None:
        self._deleted_document()
        # 上傳未獲接受即撤回的紀錄沒有文件識別。
        self.db.doc_syncs[(self.tenant_a, self.source_id, 1)].update(
            ragflow_document_id=None, upload_state="FAILED", metadata_synced=False, parse_state="NOT_REQUESTED",
            parse_attempt=0, reconcile_version=0)
        self.db.committed_doc_syncs = copy.deepcopy(self.db.doc_syncs)
        foreign = _FakeEngine([self._remote_doc("other", meta_override={"operation_key": "other"})
                               | {"name": self._remote_name()}])
        result = self._reconcile_deleted(foreign)
        self.assertEqual((result["engine_cleared"], result["reason"]), (False, "REMOTE_DOCUMENT_OWNERSHIP_MISMATCH"))
        self.assertEqual(foreign.calls, ["GET"])

        engine = _FakeEngine([self._remote_doc()], before_send=self._assert_blocked)
        result = self._reconcile_deleted(engine)
        self.assertEqual((result["engine_cleared"], result["ragflow_document_id"], engine.docs), (True, "doc-a-1", {}))

    def test_deleted_reconcile_partial_failure_resumes_from_durable_state(self) -> None:
        self._deleted_document()
        for resume in ("retry", "reconcile"):
            for method in ("PATCH", "DELETE"):
                with self.subTest(resume=resume, method=method):
                    engine = _FakeEngine([self._remote_doc()], before_send=self._assert_blocked)
                    engine.failures[method] = SyncHttpResponse(503, b"")
                    failed = self._reconcile_deleted(engine)
                    self.assertEqual((failed["index_state"], failed["resurfaced"], failed["engine_cleared"], failed["retryable"]),
                                     ("WITHDRAW_PENDING", True, False, True))
                    self.assertEqual((self._row()["index_state"], self._row()["deleted_at"]), ("WITHDRAW_PENDING", None))
                    self._assert_blocked()

                    engine.failures.clear()
                    if resume == "retry":
                        done = ragflow_sync.retry_pending_delete(
                            self.session_a, self.scope_a, source_id=self.source_id, revision=1,
                            ingestion_connector=self._connector(engine))
                        self.assertTrue(done["deleted"])
                    else:
                        self.assertTrue(self._reconcile_deleted(engine)["engine_cleared"])
                    self.assertEqual((self._row()["index_state"], engine.docs), ("DELETED", {}))

    def test_delete_reported_success_without_removal_stays_pending(self) -> None:
        self._deleted_document()
        # 第二種情境：先前停用逾時而留在待刪除，文件列其實已停用。
        for previously_pending in (False, True):
            with self.subTest(previously_pending=previously_pending):
                engine = _FakeEngine([self._remote_doc()], before_send=self._assert_blocked)
                if previously_pending:
                    engine.failures["PATCH"] = TimeoutError()
                    self.assertEqual(self._reconcile_deleted(engine)["index_state"], "WITHDRAW_PENDING")
                    engine.failures.clear()
                engine.delete_fails_silently = True
                attempts = (
                    lambda: self._reconcile_deleted(engine)["engine_cleared"],
                    lambda: ragflow_sync.retry_pending_delete(
                        self.session_a, self.scope_a, source_id=self.source_id, revision=1,
                        ingestion_connector=self._connector(engine))["deleted"],
                )
                for attempt in attempts:
                    engine.calls.clear()
                    self.assertFalse(attempt())
                    self.assertIn("DELETE", engine.calls)
                    self.assertEqual(list(engine.docs), ["doc-a-1"])
                    self.assertEqual((self._row()["index_state"], self._row()["deleted_at"]), ("WITHDRAW_PENDING", None))
                kept = self._reconcile_deleted(engine)
                self.assertEqual((kept["engine_cleared"], kept["retryable"], kept["reason"]),
                                 (False, True, "REMOTE_DOCUMENT_STILL_PRESENT"))
                self.assertIn("DISABLED_DELETE_FAILED:REMOTE_DOCUMENT_STILL_PRESENT:ragflow-del-pending:",
                              self._row()["delete_receipt"])
                self.assertEqual(self._audits("RAGFLOW_DOC_DELETE_RETRY")[-1]["receipt_status"], "DISABLED_DELETE_FAILED")

                engine.delete_fails_silently = False
                done = self._reconcile_deleted(engine)
                self.assertEqual((done["index_state"], done["engine_cleared"], done["reason"], engine.docs),
                                 ("DELETED", True, "OK", {}))

    def test_withdrawal_stays_pending_when_engine_keeps_document(self) -> None:
        self._deleted_document()
        self.db.doc_syncs[(self.tenant_a, self.source_id, 1)].update(index_state="LAGGING", deleted_at=None)
        self.db.committed_doc_syncs = copy.deepcopy(self.db.doc_syncs)
        engine = _FakeEngine([self._remote_doc()])
        engine.delete_fails_silently = True
        withdrawn = ragflow_sync.withdraw_source_document(
            self.session_a, self.scope_a, require_index_change=False, source_id=self.source_id, revision=1, purpose="guest_terms",
            reason="政策撤回", ingestion_connector=self._connector(engine), withdraw_governance=False)
        self.assertEqual((withdrawn["index_state"], withdrawn["deleted"], withdrawn["retryable"]),
                         ("WITHDRAW_PENDING", False, True))

    def test_unconfirmed_delete_check_stays_pending_and_converges(self) -> None:
        self._deleted_document()
        for failure in (TimeoutError(), SyncHttpResponse(503, b""), SyncHttpResponse(401, b""),
                        _sync_error("you don't own the dataset ds-a"), _sync_absent("other")):
            with self.subTest(failure=failure):
                engine = _FakeEngine([self._remote_doc()])

                def fail_check(request) -> None:
                    if request.method == "DELETE":
                        engine.failures["GET"] = failure

                engine.before_send = fail_check
                result = self._reconcile_deleted(engine)
                self.assertEqual((result["index_state"], result["engine_cleared"], result["retryable"]),
                                 ("WITHDRAW_PENDING", False, True))
                self.assertTrue(result["reason"].startswith("DELETE_UNCONFIRMED:"))
                self.assertEqual(engine.docs, {})

                # 文件其實已刪除：重跑時引擎回報查無此識別即可結案。
                engine.failures.clear()
                self.assertTrue(self._reconcile_deleted(engine)["engine_cleared"])
                self.assertEqual(self._row()["index_state"], "DELETED")

    def test_lost_delete_response_converges_on_rerun(self) -> None:
        self._deleted_document()
        engine = _FakeEngine([self._remote_doc()])

        def delete_then_lose_response(request) -> None:
            if request.method == "DELETE":
                engine.docs.clear()

        engine.before_send = delete_then_lose_response
        engine.failures["DELETE"] = TimeoutError()
        failed = self._reconcile_deleted(engine)
        self.assertEqual((failed["index_state"], failed["engine_cleared"]), ("WITHDRAW_PENDING", False))

        # 其他停用失敗仍維持待刪除；只有引擎明確回報查無此識別才結案。
        engine.failures["PATCH"] = _sync_error("can't find this dataset")
        self.assertFalse(self._reconcile_deleted(engine)["engine_cleared"])
        engine.failures.clear()
        done = self._reconcile_deleted(engine)
        self.assertEqual((done["index_state"], done["engine_cleared"], done["reason"]),
                         ("DELETED", True, "REMOTE_DOCUMENT_ALREADY_ABSENT"))

    def test_deleted_reconcile_crash_after_transition_keeps_pending(self) -> None:
        self._deleted_document()
        engine = _FakeEngine([self._remote_doc()])
        engine.failures["PATCH"] = RuntimeError("process died")
        with self.assertRaises(RuntimeError):
            self._reconcile_deleted(engine)
        self.assertEqual(self._row()["index_state"], "WITHDRAW_PENDING")
        self._assert_blocked()

    def test_interleaved_deleted_reconcile_does_not_overwrite_newer_result(self) -> None:
        self._deleted_document()
        for inner_fails in (False, True):
            with self.subTest(inner_fails=inner_fails):
                inner_engine = _FakeEngine([self._remote_doc()])
                if inner_fails:
                    inner_engine.failures["DELETE"] = SyncHttpResponse(503, b"")
                inner: dict = {}

                def interleave(_request) -> None:
                    if not inner:
                        inner.update(self._reconcile_deleted(inner_engine))
                        inner["row"] = self._row()

                outer_engine = _FakeEngine([self._remote_doc()], before_send=interleave)
                outer = self._reconcile_deleted(outer_engine)
                self.assertEqual(inner["engine_cleared"], not inner_fails)
                self.assertEqual((outer["reason"], outer["engine_cleared"], outer["retryable"]),
                                 ("STALE_RECONCILE_RESULT_IGNORED", False, True))
                self.assertEqual(outer_engine.calls, ["GET"])
                self.assertEqual(self._row(), inner["row"])
                self.assertEqual(self._audits()[-1]["ignored_reason"], "REMOTE_DOCUMENT_RESURFACED")

    def test_deleted_reconcile_ignores_other_worker_success_when_own_delete_fails(self) -> None:
        self._deleted_document()
        other = _FakeEngine([self._remote_doc()])

        def other_worker_finishes(request) -> None:
            if request.method == "DELETE":
                ragflow_sync.retry_pending_delete(
                    self.session_a, self.scope_a, source_id=self.source_id, revision=1,
                    ingestion_connector=self._connector(other))

        engine = _FakeEngine([self._remote_doc()], before_send=other_worker_finishes)
        engine.failures["DELETE"] = TimeoutError()
        result = self._reconcile_deleted(engine)
        self.assertEqual((result["index_state"], result["engine_cleared"], result["retryable"], result["reason"]),
                         ("DELETED", False, True, "STALE_DELETE_RESULT_IGNORED"))

    def test_deleted_reconcile_rejects_role_state_and_boundary_with_zero_egress(self) -> None:
        before = self._deleted_document()
        engine = _FakeEngine([self._remote_doc()])

        def call(session, scope, **boundary):
            return ragflow_sync.reconcile_deleted_document(
                session, scope, source_id=self.source_id, revision=1,
                ingestion_connector=RagflowIngestionConnector(self._boundary(**boundary), transport=engine))

        for role in ("OPERATOR", "VIEWER"):
            actor = str(uuid4())
            self.db.roles[(self.tenant_a, actor)] = role
            session = _FakeStoreSession(self.db, actor)
            with self.subTest(role=role), self.assertRaises(PermissionError):
                call(session, session.switch(self.tenant_a))
        actor = str(uuid4())
        self.db.roles[(self.tenant_b, actor)] = "MANAGER"
        session_b = _FakeStoreSession(self.db, actor)
        with self.assertRaises(PermissionError):
            call(session_b, session_b.switch(self.tenant_b), tenant=self.tenant_b)
        for boundary in ({"dataset_id": "ds-b"}, {"base_url": "http://other.internal:9380"}, {"tenant": self.tenant_b}):
            with self.subTest(boundary=boundary), self.assertRaises(PermissionError):
                call(self.session_a, self.scope_a, **boundary)
        self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["index_state"] = "LAGGING"
        with self.assertRaises(ValueError):
            call(self.session_a, self.scope_a)
        self.db.doc_syncs[(self.tenant_a, self.source_id, 1)]["index_state"] = "DELETED"
        self.assertEqual((engine.calls, self._row()), ([], before))

    # --- 憑證參照輪替 ---

    ROTATED_REF = "projects/demo/secrets/ragflow-a/versions/2"

    def _register(self, ctx, dataset_id: str, *, instance_id: str | None = None, credential_ref: str | None = None,
                  base_url: str | None = None, mode: str = "DEDICATED_DATASET", active: bool = True) -> None:
        ragflow_sync.register_tenant_dataset(
            ctx, instance_id=instance_id or self.instance_id, dataset_id=dataset_id, isolation_mode=mode,
            credential_ref=credential_ref or self.cred_ref, base_url=base_url or self.base_url,
            embedding_model="BAAI/bge-m3@BAAI", active=active)

    def _rotate(self, ctx=None, **values) -> dict:
        return ragflow_sync.rotate_tenant_credential_ref(ctx or self.ctx_a, **{
            "instance_id": self.instance_id, "expected_credential_ref": self.cred_ref,
            "new_credential_ref": self.ROTATED_REF, **values})

    def _search(self) -> None:
        ragflow_sync.knowledge_search(
            self.viewer_a, channel="LINE", purpose="POLICY", visibility="traveler_visible", query="幾點入住",
            instance_id=self.instance_id, credential_resolver=self.cred_resolver,
            transport=_RetrievalFakeTransport([]), clock=lambda: BASE_TIME)

    def test_rotation_updates_every_registration_of_the_instance_including_inactive(self) -> None:
        ctx_b = _FakeCtx(self.db, self.tenant_b, "MANAGER")
        self._register(self.ctx_a, self.dataset_id)
        self._register(self.ctx_a, "ds-a-inactive", active=False)
        self._register(self.ctx_a, "ds-a-elsewhere", instance_id="ragflow-other", base_url="http://other.internal:9380")
        self._register(ctx_b, "ds-b")  # 共用實例與同一把 key 的另一個據點，不得一起更新
        before = copy.deepcopy(self.db.datasets)
        self.db.audits.clear()

        result = self._rotate()

        rotated = {(self.tenant_a, self.instance_id, name) for name in (self.dataset_id, "ds-a-inactive")}
        self.assertEqual(self.db.datasets, {
            key: {**row, "credential_ref": self.ROTATED_REF} if key in rotated else row for key, row in before.items()})
        self.assertEqual(result, {
            "tenant_id": self.tenant_a, "instance_id": self.instance_id, "previous_credential_ref": self.cred_ref,
            "credential_ref": self.ROTATED_REF, "dataset_ids": [self.dataset_id, "ds-a-inactive"]})
        self.assertEqual(self.db.audits, [("RAGFLOW_CREDENTIAL_ROTATE", self.tenant_a, {
            "instance_id": self.instance_id, "previous_credential_ref": self.cred_ref,
            "credential_ref": self.ROTATED_REF, "updated_registrations": 2})])

    def test_partial_update_blocks_retrieval_and_rotation_keeps_it_working(self) -> None:
        """只更新部分登記時查詢會被拒絕，這是必須整批更新的原因。"""
        self._register_default_dataset()
        self._register(self.ctx_a, "ds-a2")
        snapshot = copy.deepcopy(self.db.datasets)
        self.db.datasets[(self.tenant_a, self.instance_id, "ds-a2")]["credential_ref"] = self.ROTATED_REF
        with self.assertRaisesRegex(PermissionError, "多個 RAGFlow 實例或憑證邊界"):
            self._search()
        # 參照已經不一致時，無法確認舊值，不得代為覆寫。
        with self.assertRaises(PermissionError):
            self._rotate()
        self.db.datasets = snapshot
        self._rotate()
        self._search()
        resolved: list[str] = []
        connector = ragflow_sync.create_ingestion_connector(
            self.ctx_a, instance_id=self.instance_id, dataset_id="ds-a2",
            credential_resolver=lambda ref: resolved.append(ref) or "unit-test-only-key-v2",
            transport=_SyncFakeTransport([]))
        self.assertEqual((resolved, connector.boundary.credential_ref), ([self.ROTATED_REF], self.ROTATED_REF))

    def test_rotation_refusals_change_nothing_and_write_no_audit(self) -> None:
        ctx_b = _FakeCtx(self.db, self.tenant_b, "MANAGER")
        self._register(self.ctx_a, self.dataset_id)
        self._register(self.ctx_a, "ds-a-inactive", active=False)
        self._register(ctx_b, "ds-b-dedicated", instance_id="ragflow-b", credential_ref="ref-b-dedicated",
                       base_url="https://ragflow-b.internal", mode="DEDICATED_INSTANCE")
        before, audits = copy.deepcopy(self.db.datasets), copy.deepcopy(self.db.audits)
        cases = {
            "查無登記": (self.ctx_a, {"instance_id": "ragflow-missing"}, PermissionError),
            "舊參照不符": (self.ctx_a, {"expected_credential_ref": "ref-stale"}, PermissionError),
            "其他租戶": (ctx_b, {}, PermissionError),
            "OPERATOR": (_FakeCtx(self.db, self.tenant_a, "OPERATOR"), {}, PermissionError),
            "VIEWER": (self.viewer_a, {}, PermissionError),
            "專屬憑證衝突": (self.ctx_a, {"new_credential_ref": "ref-b-dedicated"}, _FakeUniqueViolation),
            "新舊相同": (self.ctx_a, {"new_credential_ref": self.cred_ref}, ValueError),
            "空白新參照": (self.ctx_a, {"new_credential_ref": " "}, ValueError),
            "空白舊參照": (self.ctx_a, {"expected_credential_ref": ""}, ValueError),
            "空白實例": (self.ctx_a, {"instance_id": ""}, ValueError),
        }
        for label, (ctx, values, error) in cases.items():
            with self.subTest(label), self.assertRaises(error):
                self._rotate(ctx, **values)
            self.assertEqual((self.db.datasets, self.db.audits), (before, audits), label)

    def test_rotation_can_only_be_applied_once(self) -> None:
        self._register_default_dataset()
        self._rotate()
        with self.assertRaises(PermissionError):
            self._rotate()
        self.assertEqual(self._rotate(expected_credential_ref=self.ROTATED_REF, new_credential_ref=self.cred_ref)[
            "credential_ref"], self.cred_ref)

    # --- 登記時的憑證參照比對 ---

    def test_registration_refuses_another_ref_and_changes_nothing(self) -> None:
        inactive = "ragflow-inactive-only"
        self._register(self.ctx_a, self.dataset_id)
        self._register(self.ctx_a, "ds-inactive", instance_id=inactive, active=False)
        before, audits = copy.deepcopy(self.db.datasets), copy.deepcopy(self.db.audits)
        for label, instance_id in (("啟用的登記", self.instance_id), ("只有停用的登記", inactive)):
            with self.subTest(label):
                with self.assertRaisesRegex(PermissionError, "rotate_tenant_credential_ref") as caught:
                    self._register(self.ctx_a, "ds-second", instance_id=instance_id, credential_ref=self.ROTATED_REF)
                for ref in (self.cred_ref, self.ROTATED_REF):
                    self.assertNotIn(ref, str(caught.exception))
                self.assertEqual((self.db.datasets, self.db.audits), (before, audits))
        self._search()

    def test_registration_refuses_when_existing_refs_already_differ(self) -> None:
        """舊資料已不一致時，不論傳入哪一個參照都不得再新增。"""
        self._register(self.ctx_a, self.dataset_id)
        self._register(self.ctx_a, "ds-a2")
        self.db.datasets[(self.tenant_a, self.instance_id, "ds-a2")]["credential_ref"] = self.ROTATED_REF
        for ref in (self.cred_ref, self.ROTATED_REF):
            with self.subTest(ref=ref), self.assertRaises(PermissionError):
                self._register(self.ctx_a, "ds-a3", credential_ref=ref)
        self.assertEqual(len(self.db.datasets), 2)

    def test_registration_allows_same_ref_other_tenant_and_other_instance(self) -> None:
        ctx_b = _FakeCtx(self.db, self.tenant_b, "MANAGER")
        self._register(self.ctx_a, self.dataset_id)
        self._register(self.ctx_a, "ds-same-ref")
        self._register(ctx_b, "ds-b", credential_ref="ref-b")
        self._register(self.ctx_a, "ds-other-instance", instance_id="ragflow-other", credential_ref=self.ROTATED_REF)
        self.assertEqual({key: row["credential_ref"] for key, row in self.db.datasets.items()}, {
            (self.tenant_a, self.instance_id, self.dataset_id): self.cred_ref,
            (self.tenant_a, self.instance_id, "ds-same-ref"): self.cred_ref,
            (self.tenant_b, self.instance_id, "ds-b"): "ref-b",
            (self.tenant_a, "ragflow-other", "ds-other-instance"): self.ROTATED_REF})
        self._search()

    def test_registration_after_rotation_needs_the_new_ref(self) -> None:
        self._register(self.ctx_a, self.dataset_id)
        self._rotate()
        with self.assertRaises(PermissionError):
            self._register(self.ctx_a, "ds-after-rotation")
        self._register(self.ctx_a, "ds-after-rotation", credential_ref=self.ROTATED_REF)
        self.assertEqual({row["credential_ref"] for row in self.db.datasets.values()}, {self.ROTATED_REF})
        self._search()

    # --- 憑證參照不一致的修復 ---

    THIRD_REF = "projects/demo/secrets/ragflow-a/versions/3"

    def _diverge(self) -> dict[str, str]:
        """登記兩筆啟用、一筆停用，再直接改寫其中兩筆，回傳目前的完整對照表。"""
        self._register(self.ctx_a, self.dataset_id)
        self._register(self.ctx_a, "ds-a2")
        self._register(self.ctx_a, "ds-a-inactive", active=False)
        for name in ("ds-a2", "ds-a-inactive"):
            self.db.datasets[(self.tenant_a, self.instance_id, name)]["credential_ref"] = self.ROTATED_REF
        return {self.dataset_id: self.cred_ref, "ds-a2": self.ROTATED_REF, "ds-a-inactive": self.ROTATED_REF}

    def _reconcile(self, expected, ctx=None, **values) -> dict:
        return ragflow_sync.reconcile_tenant_credential_refs(ctx or self.ctx_a, **{
            "instance_id": self.instance_id, "expected_credential_refs": expected,
            "credential_ref": self.cred_ref, **values})

    def test_reconcile_converges_every_registration_and_restores_the_other_entries(self) -> None:
        for target in (self.cred_ref, self.ROTATED_REF, self.THIRD_REF):
            with self.subTest(target=target):
                self.setUp()
                expected = self._diverge()
                self._register(self.ctx_a, "ds-a-elsewhere", instance_id="ragflow-other",
                               base_url="http://other.internal:9380")
                self._register(_FakeCtx(self.db, self.tenant_b, "MANAGER"), "ds-b")
                before = copy.deepcopy(self.db.datasets)
                self.db.audits.clear()
                with self.assertRaisesRegex(PermissionError, "多個 RAGFlow 實例或憑證邊界"):
                    self._search()

                result = self._reconcile(expected, credential_ref=target)

                self.assertEqual(self.db.datasets, {
                    key: {**row, "credential_ref": target} if key[:2] == (self.tenant_a, self.instance_id) else row
                    for key, row in before.items()})
                self.assertEqual(result, {
                    "tenant_id": self.tenant_a, "instance_id": self.instance_id, "previous_credential_refs": expected,
                    "credential_ref": target, "dataset_ids": sorted(expected)})
                self.assertEqual(self.db.audits, [("RAGFLOW_CREDENTIAL_RECONCILE", self.tenant_a, {
                    "instance_id": self.instance_id, "previous_credential_refs": expected, "credential_ref": target,
                    "updated_registrations": 3})])
                self._search()
                self._register(self.ctx_a, "ds-a-after", credential_ref=target)
                self._rotate(expected_credential_ref=target, new_credential_ref="ref-after-reconcile")
                self._search()

    def test_reconcile_refusals_change_nothing_and_never_show_refs(self) -> None:
        ctx_b = _FakeCtx(self.db, self.tenant_b, "MANAGER")
        expected = self._diverge()
        self._register(self.ctx_a, "ds-same", instance_id="ragflow-same", base_url="http://same.internal:9380")
        self._register(ctx_b, "ds-b-dedicated", instance_id="ragflow-b", credential_ref="ref-b-dedicated",
                       base_url="https://ragflow-b.internal", mode="DEDICATED_INSTANCE")
        before, audits = copy.deepcopy(self.db.datasets), copy.deepcopy(self.db.audits)
        missing = {name: ref for name, ref in expected.items() if name != "ds-a-inactive"}
        a, stale = self.ctx_a, "expected_credential_refs 與租戶在此 RAGFlow 實例的登記不符"
        cases = {
            "缺少停用的登記": (a, missing, {}, PermissionError, stale),
            "多出一筆": (a, {**expected, "ds-extra": self.cred_ref}, {}, PermissionError, stale),
            "參照已變更": (a, {**expected, "ds-a2": self.THIRD_REF}, {}, PermissionError, stale),
            "參照對調": (a, {**expected, self.dataset_id: self.ROTATED_REF, "ds-a2": self.cred_ref}, {},
                     PermissionError, stale),
            "查無登記": (a, expected, {"instance_id": "ragflow-missing"}, PermissionError, "找不到租戶"),
            "其他租戶": (ctx_b, expected, {}, PermissionError, "找不到租戶"),
            "原本已一致": (a, {"ds-same": self.cred_ref}, {"instance_id": "ragflow-same", "credential_ref": self.THIRD_REF},
                      PermissionError, "rotate_tenant_credential_ref"),
            "OPERATOR": (_FakeCtx(self.db, self.tenant_a, "OPERATOR"), expected, {}, PermissionError, "角色"),
            "VIEWER": (self.viewer_a, expected, {}, PermissionError, "角色"),
            "專屬憑證衝突": (a, expected, {"credential_ref": "ref-b-dedicated"}, _FakeUniqueViolation, "dedicated"),
            "空對照表": (a, {}, {}, ValueError, "對照表"),
            "不是對照表": (a, list(expected.items()), {}, ValueError, "對照表"),
            "空白 dataset": (a, {**expected, " ": self.cred_ref}, {}, ValueError, "dataset_id"),
            "重複 dataset": (a, {**expected, " ds-a2": self.ROTATED_REF}, {}, ValueError, "重複"),
            "空白目前參照": (a, {**expected, "ds-a2": ""}, {}, ValueError, "credential_ref"),
            "空白目標參照": (a, expected, {"credential_ref": " "}, ValueError, "credential_ref"),
            "空白實例": (a, expected, {"instance_id": ""}, ValueError, "instance_id"),
        }
        for label, (ctx, refs, values, error, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(error, message) as caught:
                self._reconcile(refs, ctx, **values)
            for ref in (self.cred_ref, self.ROTATED_REF, self.THIRD_REF, "ref-b-dedicated"):
                self.assertNotIn(ref, str(caught.exception), label)
            self.assertEqual((self.db.datasets, self.db.audits), (before, audits), label)

    def test_reconcile_can_only_be_applied_once(self) -> None:
        expected = self._diverge()
        self._reconcile(expected)
        self.assertEqual(self.db.advisory_locks, [1, 2])
        with self.assertRaisesRegex(PermissionError, "登記不符"):
            self._reconcile(expected, credential_ref=self.ROTATED_REF)
        with self.assertRaisesRegex(PermissionError, "rotate_tenant_credential_ref"):
            self._reconcile(dict.fromkeys(expected, self.cred_ref), credential_ref=self.ROTATED_REF)
        self.assertEqual({row["credential_ref"] for row in self.db.datasets.values()}, {self.cred_ref})

    def test_refused_rotation_and_registration_point_to_reconcile(self) -> None:
        self._diverge()
        with self.assertRaisesRegex(PermissionError, "reconcile_tenant_credential_refs"):
            self._rotate()
        with self.assertRaisesRegex(PermissionError, "reconcile_tenant_credential_refs"):
            self._register(self.ctx_a, "ds-a3")

    # --- 上傳未取得文件識別時的撤回與對帳 ---

    def _upload_without_id(self, response: SyncHttpResponse | Exception, upload_state: str) -> str:
        """以正式流程上傳一次但未取得文件識別；回傳批准識別供重跑同步。"""
        self.setUp()
        self._register_default_dataset()
        approval_id = self._seed_approval()
        transport = _SyncFakeTransport([response])
        if isinstance(response, RuntimeError):
            with self.assertRaises(RuntimeError):
                self._sync(approval_id, transport)
        else:
            self._sync(approval_id, transport)
        self.assertEqual([request.method for request in transport.requests], ["POST"])
        self.assertEqual((self._row()["upload_state"], self._row()["ragflow_document_id"]), (upload_state, None))
        return approval_id

    def _withdraw(self, transport) -> dict:
        return ragflow_sync.withdraw_source_document(
            self.session_a, self.scope_a, require_index_change=False, source_id=self.source_id, revision=1, purpose="guest_terms",
            reason="政策撤回", ingestion_connector=self._connector(transport), withdraw_governance=False)

    def _retry_delete(self, transport) -> dict:
        return ragflow_sync.retry_pending_delete(
            self.session_a, self.scope_a, source_id=self.source_id, revision=1,
            ingestion_connector=self._connector(transport))

    def _stuck_pending_delete(self) -> None:
        """重現舊版把查無檔名當成查詢失敗後留下的紀錄。"""
        note = f"RECONCILE_LIST_you don't own the document {self._remote_name()}"
        with self.session_a.command(self.scope_a) as ctx:
            plan = ragflow_sync.prepare_source_document_withdrawal(
                ctx, source_id=self.source_id, revision=1, purpose="guest_terms", reason="政策撤回",
                ingestion_connector=self._connector(_SyncFakeTransport([])), withdraw_governance=False)
        with self.session_a.command(self.scope_a) as ctx:
            ragflow_sync.commit_source_document_delete_result(ctx, plan=plan, outcome=ragflow_sync.DeleteIoOutcome(
                final_state="WITHDRAW_PENDING", deleted=False, retryable=True, ragflow_document_id=None, receipt=None,
                reason=note, delete_receipt_note=note))
        self.assertEqual((self._row()["index_state"], self._row()["delete_receipt"]), ("WITHDRAW_PENDING", note))

    def _assert_never_accepted(self, result: dict, transport: _SyncFakeTransport) -> None:
        self.assertEqual((result["index_state"], result["deleted"], result["retryable"], result["reason"]),
                         ("DELETED", True, False, "UPLOAD_NEVER_ACCEPTED_CONFIRMED"))
        self.assertEqual([request.method for request in transport.requests], ["GET"])
        self.assertEqual(parse_qs(urlsplit(transport.requests[0].url).query), {"name": [self._remote_name()]})
        row = self._row()
        self.assertEqual((row["index_state"], row["upload_state"], row["ragflow_document_id"], row["delete_receipt"]),
                         ("DELETED", "FAILED", None, "UPLOAD_NEVER_ACCEPTED_CONFIRMED"))
        self.assertIsNotNone(row["deleted_at"])
        self._assert_blocked()

    def test_withdrawing_rejected_upload_closes_when_engine_reports_name_absent(self) -> None:
        self._upload_without_id(_sync_error("This type of file has not been supported yet!"), "FAILED")
        transport = _SyncFakeTransport([_sync_absent(self._remote_name())])
        self._assert_never_accepted(self._withdraw(transport), transport)
        self.assertEqual(self._audits("RAGFLOW_DOC_WITHDRAW")[-1]["reason"], "UPLOAD_NEVER_ACCEPTED_CONFIRMED")

    def test_previously_stuck_rejected_upload_converges_on_retry(self) -> None:
        self._upload_without_id(_sync_error("This type of file has not been supported yet!"), "FAILED")
        self._stuck_pending_delete()
        transport = _SyncFakeTransport([_sync_absent(self._remote_name())])
        self._assert_never_accepted(self._retry_delete(transport), transport)

        settled = self._row()
        idle = _SyncFakeTransport([])
        self.assertTrue(self._retry_delete(idle)["deleted"])
        self.assertTrue(self._withdraw(idle)["deleted"])
        self.assertEqual(idle.requests, [])
        self.assertEqual((self._row()["deleted_at"], self._row()["delete_receipt"]),
                         (settled["deleted_at"], settled["delete_receipt"]))

    def test_withdrawing_unconfirmed_upload_stays_pending_when_name_absent(self) -> None:
        for upload_state, response in (("DISPATCHING", RuntimeError("process died")), ("UNKNOWN", TimeoutError())):
            with self.subTest(upload_state=upload_state):
                self._upload_without_id(response, upload_state)
                for attempt in (self._withdraw, self._retry_delete):
                    transport = _SyncFakeTransport([_sync_absent(self._remote_name())])
                    result = attempt(transport)
                    self.assertEqual((result["index_state"], result["deleted"], result["retryable"], result["reason"]),
                                     ("WITHDRAW_PENDING", False, True, "REMOTE_DOCUMENT_NOT_CONFIRMED"))
                    self.assertEqual([request.method for request in transport.requests], ["GET"])
                    self.assertEqual((self._row()["index_state"], self._row()["upload_state"], self._row()["deleted_at"]),
                                     ("WITHDRAW_PENDING", upload_state, None))
                    self._assert_blocked()

                # 文件稍後出現時仍依歸屬確認後刪除。
                late = _FakeEngine([self._remote_doc()], before_send=self._assert_blocked)
                self.assertEqual((self._retry_delete(late)["index_state"], late.docs), ("DELETED", {}))

    def test_reconcile_upload_stays_unknown_when_name_absent_and_attaches_later(self) -> None:
        for upload_state, response in (("DISPATCHING", RuntimeError("process died")), ("UNKNOWN", TimeoutError())):
            with self.subTest(upload_state=upload_state):
                approval_id = self._upload_without_id(response, upload_state)
                for _ in range(2):
                    transport = _SyncFakeTransport([_sync_absent(self._remote_name())])
                    result = self._sync(approval_id, transport)
                    self.assertEqual((result["status"], result["reason"], result["retryable"]),
                                     ("UNKNOWN", "REMOTE_DOCUMENT_NOT_CONFIRMED", True))
                    self.assertEqual([request.method for request in transport.requests], ["GET"])
                    self.assertEqual((self._row()["upload_state"], self._row()["ragflow_document_id"]), ("UNKNOWN", None))

                later = _SyncFakeTransport([
                    _sync_ok({"docs": [{"id": "doc-late", "name": self._remote_name(), "size": len(self.content)}]}),
                    _sync_ok({"id": "doc-late"}), _sync_ok({}),
                ])
                attached = self._sync(approval_id, later)
                self.assertEqual((attached["status"], attached["ragflow_document_id"]), ("SUCCEEDED", "doc-late"))
                self.assertEqual([(request.method, request.url.rsplit("/", 1)[1].split("?")[0]) for request in later.requests],
                                 [("GET", "documents"), ("PATCH", "doc-late"), ("POST", "chunks")])

    def test_unconfirmed_name_lookup_never_closes_or_attaches(self) -> None:
        def failures() -> tuple[SyncHttpResponse | Exception, ...]:
            absent = _sync_absent(self._remote_name()).body
            return (
                TimeoutError(), OSError("down"), SyncHttpResponse(503, absent), SyncHttpResponse(401, absent),
                SyncHttpResponse(201, absent), _sync_ok({}), _sync_error("you don't own the dataset ds-a"),
                _sync_absent("checkin.txt"), _sync_absent(f"{self._remote_name()}.bak"),
            )

        for index in range(len(failures())):
            with self.subTest(entry="delete", failure=failures()[index]):
                self._upload_without_id(_sync_error("unsupported"), "FAILED")
                for attempt in (self._withdraw, self._retry_delete):
                    transport = _SyncFakeTransport([failures()[index]])
                    result = attempt(transport)
                    self.assertEqual((result["index_state"], result["deleted"], result["retryable"]),
                                     ("WITHDRAW_PENDING", False, True))
                    self.assertTrue(result["reason"].startswith("RECONCILE_LIST_"))
                    self.assertEqual([request.method for request in transport.requests], ["GET"])
                    self.assertEqual((self._row()["index_state"], self._row()["deleted_at"]), ("WITHDRAW_PENDING", None))
            with self.subTest(entry="upload", failure=failures()[index]):
                approval_id = self._upload_without_id(TimeoutError(), "UNKNOWN")
                transport = _SyncFakeTransport([failures()[index]])
                result = self._sync(approval_id, transport)
                self.assertEqual((result["status"], result["retryable"]), ("UNKNOWN", True))
                self.assertTrue(result["reason"].startswith("RECONCILE_LIST_"))
                self.assertEqual([request.method for request in transport.requests], ["GET"])

    # --- 以本機慢速伺服器驗證逾時後的平台狀態 ---

    def _use_server(self, server: SlowRagflow, **limits: float) -> None:
        self.setUp()
        self.base_url, self.limits = server.url, limits
        self.config = dataclasses.replace(self.config, base_url=server.url)
        self._register_default_dataset()

    def test_connector_factory_forwards_both_limits(self) -> None:
        self._register_default_dataset()

        def limits(**options: float) -> tuple[float, float]:
            boundary = ragflow_sync.create_ingestion_connector(
                self.ctx_a, instance_id=self.instance_id, dataset_id=self.dataset_id,
                credential_resolver=self.cred_resolver, **options).boundary
            return boundary.timeout_seconds, boundary.upload_timeout_seconds

        self.assertEqual(limits(), (10.0, 120.0))
        self.assertEqual(limits(timeout_seconds=3, upload_timeout_seconds=45), (3.0, 45.0))

    def test_upload_timeout_is_sent_once_and_recorded_as_unknown(self) -> None:
        for behavior in ("silent", "headers", "body", "error_body"):
            with self.subTest(behavior=behavior):
                # 第二個連線會得到完整回應，因此重送必定改變結果與請求數。
                with SlowRagflow(behavior, "ok", body=_sync_ok([{"id": "doc-a-1"}]).body) as server:
                    self._use_server(server, timeout_seconds=5.0, upload_timeout_seconds=0.3)
                    result = self._sync(self._seed_approval(), UrllibSyncTransport())
                self.assertEqual((result["status"], result["reason"], result["retryable"]),
                                 ("UNKNOWN", "TIMEOUT", True))
                self.assertEqual([line.split()[0] for line in server.request_lines], ["POST"])
                row = self._row()
                self.assertEqual((row["upload_state"], row["index_state"], row["ragflow_document_id"]),
                                 ("UNKNOWN", "LAGGING", None))

    def test_delete_timeout_stays_pending_until_confirmed(self) -> None:
        for behavior in ("silent", "headers", "body", "error_body"):
            for before, reason, methods in (
                ((), "DISABLE_FAILED:TIMEOUT", ["PATCH"]),
                (("ok",), "DELETE_UNKNOWN:TIMEOUT", ["PATCH", "DELETE"]),
            ):
                with self.subTest(behavior=behavior, stage=methods[-1]):
                    with SlowRagflow(*before, behavior, "ok", body=_sync_ok({}).body) as server:
                        self._use_server(server, timeout_seconds=0.3)
                        self._sync(self._seed_approval(), _SyncFakeTransport(
                            [_sync_ok([{"id": "doc-a-1"}]), _sync_ok({"id": "doc-a-1"}), _sync_ok({})]))
                        result = self._withdraw(UrllibSyncTransport())
                    self.assertEqual(
                        (result["index_state"], result["deleted"], result["retryable"], result["reason"]),
                        ("WITHDRAW_PENDING", False, True, reason))
                    self.assertEqual([line.split()[0] for line in server.request_lines], methods)
                    self.assertEqual((self._row()["index_state"], self._row()["deleted_at"]),
                                     ("WITHDRAW_PENDING", None))
                    self._assert_blocked()

                    engine = _FakeEngine([self._remote_doc()], before_send=self._assert_blocked)
                    self.assertEqual((self._retry_delete(engine)["index_state"], engine.docs), ("DELETED", {}))


if __name__ == "__main__":
    unittest.main()
