"""合成供應端。每份測試報價有獨立庫存，原操作結果由另一個短交易持久保存。"""
from dataclasses import replace
from datetime import datetime, timezone

from psycopg.types.json import Jsonb
from connectors.idempotency import request_hash
from connectors.mocks.account import MockAccount
from connectors.mocks.operations import OperationMock
from connectors.types import Succeeded, Unknown
from db.repository import db, full_v1
from .runtime import ACTOR

MODELS = dict(lodging="ROOM_NIGHT", transport="DEPARTURE_SEAT_OR_VEHICLE",
              experience="TIMESLOT_SHARED", ticket="TICKET_RESERVATION", travel_service="SUPPLIER_CONFIRMATION")


class ReservationSource(OperationMock):
    def __init__(self, url, store, quote, key):
        self.url, self.quote, self.key = url, quote, key
        account = MockAccount(store["store"], store["account"], quote["inventory_source"]["observed_at"], environment="test")
        transport = quote["kind"] == "transport"
        operation = "transport.reserve" if transport else "booking.create"
        super().__init__(account, MODELS[quote["kind"]], {operation: ("quote",)},
                         {"booking.lookup": ("external_reference",)})

    def _result(self, tenant, key, now=None):
        if tenant != self.account.tenant_id or key != self.key:
            raise PermissionError
        ref = self.account.reference("booking.create", key)
        binding = (tenant, self.account.account_id, "offline.provider.booking", key)
        digest = request_hash(self.quote)
        with db.connect(self.url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
            if now:
                conn.execute("""INSERT INTO idempotency_key_record
                    (tenant_id,actor_id,operation,idempotency_key,request_hash,response_snapshot)
                    VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (*binding, digest, Jsonb(dict(reference=ref, observed_at=now))))
            row = conn.execute("""SELECT request_hash,response_snapshot FROM idempotency_key_record
                WHERE tenant_id=%s AND actor_id=%s AND operation=%s AND idempotency_key=%s""", binding).fetchone()
        if not row:
            return Unknown(ref, "NOT_OBSERVED", ref, datetime.now(timezone.utc).isoformat())
        # 既有 offline.provider.booking 收據由舊版 MockAccount 的預設命名空間產生。
        # 僅能查回同店、同帳號、同鍵及完整報價一致的原收據，不另送出或覆寫。
        recorded = row[1]["reference"]
        if row[0] != digest or recorded not in (
                ref, replace(self.account, environment="sandbox").reference("booking.create", key)):
            raise PermissionError
        return Succeeded(recorded, self.quote, (recorded + ":confirmed",), row[1]["observed_at"], "v1")

    def reserve_quote(self, tenant, key, quote, now):
        if quote != self.quote:
            raise PermissionError
        return self._result(tenant, key, now)

    def create_booking(self, tenant, key, resource, start, end, now):
        terms = self.quote["terms"]
        if (resource, start.isoformat(), end.isoformat()) != (
                self.quote["inventory_source"]["external_ref"], terms["check_in"], terms["check_out"]):
            raise PermissionError
        return self._result(tenant, key, now)

    def reserve(self, tenant, key, resource, unit, quantity, now):
        if (resource, unit, quantity) != (self.quote["inventory_source"]["external_ref"],
                                          self.quote["terms"]["kind"], self.quote["units"]):
            raise PermissionError
        return self._result(tenant, key, now)

    def lookup(self, tenant, operation, key):
        if operation != "transport.reserve":
            raise PermissionError
        return self._result(tenant, key)

    def lookup_booking(self, tenant, key):
        return self._result(tenant, key)
