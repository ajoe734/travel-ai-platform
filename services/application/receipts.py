"""合成金流與文字渠道。只接受正式 worker 建立的 HANDOFF 與派送命令。"""
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import UUID, uuid5

from connectors.mocks.account import MockAccount
from connectors.mocks.channels import PaymentMock
from connectors.mocks.operations import OperationMock
from connectors.types import Pending, Succeeded
from db.repository import db, full_v1
from services.delivery.orders import CONTRACT, Notice
from services.delivery.policy_events import append_policy_event
from services.fulfillment.service import FulfillmentService
from .provider import journal, restore
from .runtime import ACTOR, CUSTOMER, identity


def payment_account(tenant):
    return str(uuid5(UUID(tenant), "offline-collector"))


def payment_terms(tenant):
    return dict(account_id=payment_account(tenant), environment="test", route="original",
                link_ref="payment-link://approved/checkout")


class OfflinePayment(PaymentMock):
    def __init__(self, url, tenant, now):
        super().__init__(MockAccount(tenant, payment_account(tenant), now, environment="test"))
        self.url = url

    def receive(self, handoff, now):
        tenant = self.account.tenant_id
        def capture():
            result = super(OfflinePayment, self).capture(tenant, handoff["business_key"], handoff["order_id"],
                handoff["amount_minor"], handoff["currency"], handoff["route"], now)
            if not isinstance(result, Succeeded):
                raise ConnectionError
            return asdict(result)
        journal(self.url, tenant, self.account.account_id, "capture", handoff["business_key"], handoff, capture)

    def lookup(self, tenant, operation, key):
        if tenant != self.account.tenant_id or operation != "payment.capture":
            raise PermissionError
        data = journal(self.url, tenant, self.account.account_id, "capture", key)
        if not data:
            raise KeyError(key)
        return restore(Succeeded, data)

    def refund_original(self, order, key, amount, now):
        tenant = self.account.tenant_id
        original = self.lookup(tenant, "payment.capture", "payment.capture:" + order["order_id"])
        payment = order["payment"]
        if (original.external_reference != payment["transaction"] or original.data["order_id"] != order["order_id"]
                or original.data["currency"] != order["currency"] or original.data["amount_minor"] != amount):
            raise PermissionError
        # 只還原合成來源已入帳的交易。原單保留額與併發上限由售後 repository 鎖定。
        self._payments[original.external_reference] = dict(original.data, remaining=amount)
        result = self.refund(tenant, key, order["order_id"], payment["transaction"], amount, now)
        if not isinstance(result, Succeeded) or result.data["route"] != original.data["route"]:
            raise ConnectionError
        return result


class Delivery:
    def __init__(self, store):
        self.store = store
        self.channel = identity(store).conversation_id
        self.source = dict(connector_account_id=str(uuid5(UUID(store["store"]), "DIRECT")),
                           environment="MOCK", producer="offline.notify")
        self.account = MockAccount(store["store"], self.source["connector_account_id"],
                                   "2026-12-16T00:00:00Z", contract_version=CONTRACT, environment="test")

    def configure(self, conn):
        tenant = self.store["store"]
        provider = OperationMock(self.account, "COMMUNICATION", {"notification.send": ("recipient", "content")}, {})
        full_v1.record_capability(conn, tenant_id=tenant, descriptor=provider.describe_capability("notification.send"),
                                  contract_version=CONTRACT)
        for kind in ("ACTIVE", "GRANTED"):
            append_policy_event(conn, tenant_id=tenant, subject_id=CUSTOMER, channel_id=self.channel,
                event_type=kind, resource_revision=1, purpose="SERVICE" if kind == "GRANTED" else None,
                expires_at="2099-01-01T00:00:00Z", **self.source)

    def plan(self, conn, *, tenant_id, work, order):
        if tenant_id != self.store["store"] or work["case_id"] != self.store["case"]:
            raise PermissionError
        return [Notice("CONFIRMATION", self.channel, **self.source)]

    def authorize(self, conn, *, tenant_id, work, task, now):
        s = task["request_snapshot"]
        return (tenant_id == self.store["store"] and work["case_id"] == self.store["case"]
                and work["principal"] == {"actor_kind": "CUSTOMER", "actor_id": CUSTOMER}
                and s["slot"] == "CONFIRMATION" and s["route"]["channel_id"] == self.channel
                and all(s[k] == value for k, value in self.source.items())
                and conn.execute("""SELECT status,proof_id::text FROM identity_link WHERE tenant_id=%s AND id=%s
                    AND case_id=%s AND conversation_id=%s ORDER BY revision DESC LIMIT 1""",
                    (tenant_id, identity(self.store).link_id, self.store["case"], self.channel)).fetchone()
                    == ("VERIFIED", identity(self.store).proof_id))

    def send(self, *, tenant_id, attempt_id, business_key, snapshot):
        from connectors.mocks.channels import MessagingMock
        now = datetime.now(timezone.utc).isoformat()
        provider = MessagingMock(self.account, {})
        submitted = provider.send(tenant_id, business_key, "text_message", self.channel, snapshot["voucher_ref"], now)
        if not isinstance(submitted, Pending):
            raise ConnectionError
        provider.receipt(tenant_id, "text_message.send", business_key, True, now)
        result = provider.lookup(tenant_id, "text_message.send", business_key)
        if not isinstance(result, Succeeded) or result.data != "DELIVERED":
            raise ConnectionError
        return dict(source=self.source, source_event_id=result.evidence_refs[0], kind=result.data)


def collect(url, store):
    from .reservation_source import ReservationSource
    tenant = store["store"]
    with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
        tasks = conn.execute("""SELECT t.id::text,t.request_snapshot FROM execution_task t
            JOIN work w ON (w.tenant_id,w.id)=(t.tenant_id,t.work_id)
            JOIN order_record o ON o.tenant_id=t.tenant_id AND o.id::text=t.request_snapshot->>'order_id'
            WHERE t.tenant_id=%s AND w.case_id=%s AND o.case_id=w.case_id AND t.operation='booking.create'
            AND t.status='DONE' AND o.payment_status='NOT_REQUESTED' AND t.request_snapshot->'quote'->'terms'->'payment'
            IS NOT NULL ORDER BY t.id""", (tenant, store["case"])).fetchall()
    for task, snapshot in tasks:
        now = datetime.now(timezone.utc).isoformat()
        provider = OfflinePayment(url, tenant, now)
        service = FulfillmentService(
            ReservationSource(url, store, snapshot["quote"], snapshot["root_business_key"]),
            payment_provider=provider, delivery=Delivery(store), worker_actor_id=ACTOR,
            worker_connection_factory=lambda: db.connect(url))
        with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
            handoff = service.payment_handoff(conn, tenant_id=tenant, task_id=task)
        # 只在隔離合成收款端產生原交易，應用仍須經原鍵查核，不能相信返回畫面。
        provider.receive(handoff, now)
        service.process_payment_return(tenant_id=tenant, task_id=task, now=now)
    notifier = FulfillmentService(None, delivery=Delivery(store), worker_actor_id=ACTOR,
                                   worker_connection_factory=lambda: db.connect(url))
    notifier.dispatch_due_notifications(tenant_id=tenant)
    return len(tasks)
