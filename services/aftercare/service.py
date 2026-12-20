"""售後應用服務。authority 只讀取本地已核對的投影，provider 只在交易外呼叫。"""
from datetime import timedelta
from typing import Protocol
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from psycopg.pq import TransactionStatus

from db.repository import credit_repository as credit, execution_repository as tasks
from db.repository import refund_repository as refunds, remedy_repository as remedies
from db.repository import db
from db.repository.outbox_inbox_repository import append_outbox_event
from services.authorization.canonical_json import payload_hash
from services.billing.results import tenant
from services.billing.settlement import settle_refund
from .decision import MESSAGES, authorize, check, evaluate, observe


class Authority(Protocol):
    """以當前登入身分核對 actor、目的、資源歸屬。不存在、撤回或過期需拒絕。"""
    def permits(self, conn, actor, purpose, resource) -> bool: ...
    def current(self, conn, actor, order, operation, option) -> dict: ...
    def proofs(self, conn, actor, digest) -> tuple[dict | None, dict | None]: ...


def uid():
    return str(uuid4())


def clock(conn):
    return conn.execute("SELECT clock_timestamp()").fetchone()[0]


def event(conn, action, seq, state, payload):
    append_outbox_event(conn, tenant_id=tenant(conn), event_id=uid(), aggregate_type="Aftercare",
                        aggregate_id=action, sequence=seq, resource_revision=seq,
                        event_type=f"Aftercare.{state}", schema_version="1",
                        payload=payload, occurred_at=clock(conn).isoformat())


def original(conn, order_id, work_id, complaint_id, payment_id):
    store = tenant(conn)
    row = conn.execute(
        """SELECT o.case_id::text,o.revision,o.status,o.total_currency,o.total_currency_scale_ref,
                  q.content_hash,q.content,c.current_owner,c.owner_revision,o.total_amount_minor_units
           FROM order_record o JOIN quote_snapshot q ON (q.tenant_id,q.case_id,q.id)=(o.tenant_id,o.case_id,o.quote_id)
           JOIN work w ON (w.tenant_id,w.case_id)=(o.tenant_id,o.case_id)
           JOIN case_record c ON (c.tenant_id,c.id)=(o.tenant_id,o.case_id)
           WHERE o.tenant_id=%s AND o.id=%s AND w.id=%s AND c.status='OPEN'
             AND w.status NOT IN ('COMPLETED','FAILED','CANCELLED') FOR UPDATE OF o,w,c""",
        (store, order_id, work_id)).fetchone()
    check(row, "原單或工作不可用")
    order = dict(zip(("case_id", "revision", "status", "currency", "scale", "quote_hash",
                      "promise", "owner", "owner_revision", "total"), row))
    order.update(tenant_id=store, order_id=order_id, work_id=work_id, complaint_id=complaint_id)
    if complaint_id:
        check(conn.execute("""SELECT 1 FROM complaint WHERE tenant_id=%s AND id=%s AND case_id=%s
                  AND order_id=%s AND verification_state='VERIFIED'
                  AND status NOT IN ('CLOSED','RESOLVED') FOR UPDATE""",
                           (store, complaint_id, order["case_id"], order_id)).fetchone(), "客訴未驗證或已結案")
    if payment_id:
        payment = conn.execute("""SELECT id::text,collector_account,environment,external_transaction_id,
                    captured_amount_minor_units,refunded_amount_minor_units,reserved_amount_minor_units
                FROM payment WHERE tenant_id=%s AND id=%s AND order_id=%s
                  AND currency=%s AND currency_scale_ref=%s FOR UPDATE""",
                               (store, payment_id, order_id, order["currency"], order["scale"])).fetchone()
        check(payment, "無對應原付款")
        order["payment"] = dict(zip(("id", "collector", "environment", "transaction",
                                     "captured", "refunded", "reserved"), payment))
    return order


def budget(conn, plan):
    source, order = plan["source"], plan["order"]
    if not source["amount"]:
        return
    bucket = source["budget"]
    check(isinstance(bucket, str) and bucket.strip() and type(source["budget_limit"]) is int,
          "缺少政策期間或預算")
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                 (f'aftercare:{tenant(conn)}:{bucket}',))
    used = conn.execute("""SELECT COALESCE(sum((p.preview_payload#>>'{source,amount}')::numeric),0)
        FROM remedy_action a JOIN remedy_preview p ON p.tenant_id=a.tenant_id AND p.id=a.preview_id
        WHERE a.tenant_id=%s AND a.state NOT IN ('FAILED','CANCELLED')
          AND p.preview_payload#>>'{source,budget}'=%s AND p.preview_payload#>>'{order,currency}'=%s
          AND p.preview_payload#>>'{order,scale}'=%s""",
                        (tenant(conn), bucket, order["currency"], order["scale"])).fetchone()[0]
    check(used + source["amount"] <= source["budget_limit"], "政策預算不足，需裁量")


class Aftercare:
    def __init__(self, authority: Authority, provider):
        self.authority = authority
        self.provider = provider

    def _plan(self, conn, actor, order_id, work_id, operation, option, complaint_id, payment_id):
        check(self.authority.permits(conn, actor, operation, order_id) is True, "無訂單操作權")
        order = original(conn, order_id, work_id, complaint_id, payment_id)
        source = self.authority.current(conn, actor, order, operation, option)
        if operation in MESSAGES:
            check(order["owner"] == {"actor_kind": "AI_AGENT", "actor_id": actor}, "已移交回覆權")
        plan = evaluate(order, operation, source, clock(conn))
        return dict(plan, actor=actor, option=option)

    def preview(self, conn, *, actor, order_id, work_id, operation, option,
                complaint_id=None, payment_id=None):
        check((operation == "REFUND") == bool(payment_id), "退款須指定原付款")
        plan = self._plan(conn, actor, str(UUID(order_id)), str(UUID(work_id)), operation, option,
                          str(UUID(complaint_id)) if complaint_id else None,
                          str(UUID(payment_id)) if payment_id else None)
        order, source = plan["order"], plan["source"]
        digest, preview = payload_hash(plan), uid()
        conn.execute("""INSERT INTO remedy_preview (tenant_id,id,case_id,complaint_id,order_id,
            payment_id,work_id,order_revision,policy_version,payload_hash,preview_payload,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                     (tenant(conn), preview, order["case_id"], complaint_id, order_id, payment_id,
                      work_id, order["revision"], source["policy_version"], digest, Jsonb(plan), source["expires_at"]))
        return dict(id=preview, hash=digest, plan=plan)

    def _claim(self, conn, actor, preview):
        store = tenant(conn)
        row = conn.execute("""SELECT preview_payload,payload_hash FROM remedy_preview
                            WHERE tenant_id=%s AND id=%s""", (store, preview)).fetchone()
        check(row, "無試算")
        plan, digest = row
        order, source, op = plan["order"], plan["source"], plan["operation"]
        check(plan["actor"] == actor and self.authority.permits(conn, actor, op, order["order_id"]) is True,
              "無權操作")
        key = "aftercare:" + payload_hash([store, order["order_id"], op, source["item"]])
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
        existing = conn.execute("""SELECT a.id::text,p.payload_hash,a.state FROM remedy_action a
            JOIN remedy_preview p ON p.tenant_id=a.tenant_id AND p.id=a.preview_id
            WHERE a.tenant_id=%s AND a.business_key=%s""", (store, key)).fetchone()
        if existing:
            check(existing[1] == digest, "相同操作內容不同")
            return dict(id=existing[0], state=existing[2])
        payment = order.get("payment", {})
        current = self._plan(conn, actor, order["order_id"], order["work_id"], op, plan["option"],
                             order["complaint_id"], payment.get("id"))
        check(payload_hash(current) == digest, "試算已變，需重新確認")
        consent, exception = self.authority.proofs(conn, actor, digest)
        authorize(current, consent, exception, clock(conn))
        action = uid()
        command = dict(key=key, hash=digest, operation=op, plan=plan, id=action)
        tasks.create_execution_task(conn, tenant_id=store, task_id=action, work_id=order["work_id"],
            operation="aftercare." + op.lower(), business_key=key, kind="ACTION", request_hash=digest,
            request_snapshot=command, postcondition_version="1", postcondition={"verified": True},
            owner_revision=order["owner_revision"])
        if op == "CREDIT_GRANT":
            terms = source["credit"]
            check(conn.execute("""SELECT 1 FROM credit_account WHERE tenant_id=%s AND id=%s
                AND issuer=%s AND beneficiary_ref=%s AND currency=%s FOR UPDATE""",
                (store, terms["account_id"], terms["issuer"], Jsonb(terms["beneficiary"]),
                 order["currency"])).fetchone(), "抵用帳戶不符")
        budget(conn, plan)
        conn.execute("""INSERT INTO remedy_action (tenant_id,id,preview_id,complaint_id,work_id,
            root_task_id,selected_item_id,action_type,business_key,authorization_ref,customer_consent_ref,state)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'SUBMITTED')""",
            (store, action, preview, order["complaint_id"], order["work_id"], action, source["item"],
             op if op in ("REFUND", "CREDIT_GRANT") else "OTHER", key,
             Jsonb(dict(policy=source["policy_version"], exception=exception, hash=digest, actor=actor)),
             Jsonb(consent) if consent else None))
        if op == "REFUND":
            refunds.reserve_refund(conn, tenant_id=store, refund_id=action, payment_id=payment["id"],
                business_key=key, amount_minor_units=source["amount"], currency=order["currency"],
                currency_scale_ref=order["scale"], remedy_action_id=action)
            refunds.submit_refund_to_original_collector(conn, tenant_id=store, refund_id=action,
                collector_account=payment["collector"], environment=payment["environment"],
                connector_account_id=source["connector"])
        event(conn, action, 1, "SUBMITTED", dict(key=key, owner=source["owner"]))
        attempt = claim_attempt(conn, command, False)
        if op == "CREDIT_GRANT":
            grant = credit.issue_credit_grant(conn, tenant_id=store, grant_id=action, ledger_entry_id=uid(),
                account_id=terms["account_id"], remedy_action_id=action, operation_key=key,
                amount_minor_units=source["amount"], currency=order["currency"],
                terms_version=terms["terms_version"], scope=terms["scope"], valid_from=terms["valid_from"],
                expires_at=terms["expires_at"], evidence={"source": source["evidence"], "hash": digest})
            return finish(conn, command, attempt, dict(key=key, hash=digest, verified=True, state="SUCCEEDED",
                provider_id=str(grant["id"]), revision="1", occurred_at=clock(conn).isoformat(), evidence=key))
        return command, attempt

    def execute(self, conn, *, tenant_id, actor, preview):
        check(conn.info.transaction_status == TransactionStatus.IDLE, "外部操作需要獨立交易")
        with db.tenant_transaction(conn, tenant_id):
            result = self._claim(conn, actor, preview)
        if isinstance(result, dict):
            return result
        return self._call(conn, *result, lookup=False)

    def reconcile(self, conn, *, tenant_id, action):
        check(conn.info.transaction_status == TransactionStatus.IDLE, "查核需要獨立交易")
        with db.tenant_transaction(conn, tenant_id):
            row = conn.execute("""SELECT a.state,t.request_snapshot FROM remedy_action a
                JOIN execution_task t ON t.tenant_id=a.tenant_id AND t.id=a.root_task_id
                WHERE a.tenant_id=%s AND a.id=%s AND t.operation LIKE 'aftercare.%%' FOR UPDATE OF a""",
                               (tenant_id, action)).fetchone()
            check(row, "查無操作")
            state, command = row
            if state in ("SUCCEEDED", "FAILED"):
                return dict(id=action, state=state)
            attempt = claim_attempt(conn, command, True)
        return self._call(conn, command, attempt, lookup=True)

    def _call(self, conn, command, attempt, lookup):
        try:
            receipt = (self.provider.lookup if lookup else self.provider.submit)(command)
        except OSError:
            receipt = None
        with db.tenant_transaction(conn, command["plan"]["order"]["tenant_id"]):
            return finish(conn, command, attempt, receipt)
