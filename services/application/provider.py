"""可重啟的離線來源。以來源帳號和操作鍵保存回執，查無原紀錄不執行操作。"""
from dataclasses import asdict
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from connectors.idempotency import request_hash
from connectors.mocks.account import MockAccount
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.types import Pending, Succeeded, Unknown
from db.repository import db, full_v1
from .runtime import ACTOR


def journal(url, tenant, account, operation, key, payload=None, create=None, check=None):
    """check 只在建立新紀錄前執行，與寫入同一交易。原鍵已有紀錄時直接取回。"""
    binding = (tenant, account, "offline.provider." + operation, key)
    with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
        if create:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (request_hash(list(binding)),))
        row = conn.execute("""SELECT request_hash,response_snapshot FROM idempotency_key_record
            WHERE tenant_id=%s AND actor_id=%s AND operation=%s AND idempotency_key=%s""", binding).fetchone()
        if row:
            if payload is not None and row[0] != request_hash(payload):
                raise ValueError("同一來源操作鍵的內容不符")
            return row[1]
        if create:
            if check:
                check(conn)
            result = create()
            conn.execute("""INSERT INTO idempotency_key_record
                (tenant_id,actor_id,operation,idempotency_key,request_hash,response_snapshot)
                VALUES (%s,%s,%s,%s,%s,%s)""", (*binding, request_hash(payload), Jsonb(result)))
            return result


def restore(cls, data):
    return cls(**dict(data, evidence_refs=tuple(data["evidence_refs"])))


class OfflinePublication(OtaDelayedPublicationMock):
    def __init__(self, url, store):
        self.url, self.tenant = url, store["store"]
        self.source = store["account"]
        super().__init__(account=MockAccount(self.tenant, self.source, datetime.now(timezone.utc).isoformat(),
            contract_version="service-revision-publication-v1", environment="test"))

    def configure(self, conn):
        if not conn.execute("""SELECT 1 FROM capability_evidence WHERE tenant_id=%s AND account_id=%s
                AND operation='publication.update' AND environment='TEST'""", (self.tenant, self.source)).fetchone():
            full_v1.record_capability(conn, tenant_id=self.tenant, descriptor=self.describe_capability("publication.update"),
                                      contract_version=self.account.contract_version)

    def submit_publication(self, tenant_id, business_key, channel, service_version, now, simulate_response_lost=False):
        if tenant_id != self.tenant:
            raise PermissionError

        def submit():
            mock = OtaDelayedPublicationMock(account=self.account)
            pending = mock.submit_publication(tenant_id, business_key, channel, service_version, now)
            mock.advance_review(tenant_id, business_key, "LIVE_VERIFIED")
            verified = mock.reconcile(tenant_id, business_key, pending.reconciliation_token, now)
            return {"submission": asdict(pending), "review": asdict(verified)}

        data = journal(self.url, tenant_id, self.source, "publication", business_key,
                       dict(channel=channel, version=service_version), submit)
        pending = restore(Pending, data["submission"])
        if simulate_response_lost:
            return Unknown(pending.reconciliation_token, "RESPONSE_LOST", pending.evidence_refs[0], now)
        return pending

    def reconcile(self, tenant_id, business_key, reconciliation_token, now):
        if tenant_id != self.tenant or reconciliation_token != self._token(tenant_id, business_key):
            raise PermissionError
        data = journal(self.url, tenant_id, self.source, "publication", business_key)
        if not data:
            return Unknown(reconciliation_token, "NOT_FOUND_RETRY", "mock:" + business_key, now)
        return restore(Succeeded, data["review"])
