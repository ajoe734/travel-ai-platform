"""售後應用服務。authority 只讀取本地已核對的投影，provider 只在交易外呼叫。"""
from datetime import timedelta
from typing import Protocol
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from psycopg.pq import TransactionStatus

from db.repository import credit_repository as credit, execution_repository as tasks
from db.repository import refund_repository as refunds, remedy_repository as remedies
from db.repository import db, approval_repository as approvals
from services.authorization.policy import Authority as AuthorizationAuthority
from services.authorization.repository import PostgresAuthorizationRepository
from db.repository.outbox_inbox_repository import append_outbox_event
from services.authorization.canonical_json import payload_hash
from services.billing.results import tenant
from services.execution.thread_receipts import project_remedy
from services.billing.settlement import settle_refund
from .decision import MESSAGES, apply_policy, authorize, check, evaluate, instant, observe


class Authority(Protocol):
    """以當前登入身分核對 actor、目的、資源歸屬。不存在、撤回或過期需拒絕。"""
    def permits(self, conn, actor, purpose, resource) -> bool: ...
    def current(self, conn, actor, order, operation, option) -> dict: ...
    def consent_ref(self, conn, actor, digest) -> str: ...
    def confirmation(self, tenant, evidence_ref) -> dict | None: ...


class _ConsentAuthority(AuthorizationAuthority):
    """共用授權儲存層只能查回本次旅客同意，其他權限沿用預設拒絕。"""

    def __init__(self, source: Authority, tenant: str, evidence_ref: str):
        self._read = source.confirmation
        self._scope = tenant, evidence_ref

    def confirmation(self, tenant, evidence_ref) -> dict | None:
        if not isinstance(evidence_ref, str) or not evidence_ref.strip():
            return None
        if (tenant, evidence_ref) != self._scope:
            return None
        return self._read(tenant, evidence_ref)


def uid():
    return str(uuid4())


def clock(conn):
    return conn.execute("SELECT clock_timestamp()").fetchone()[0]


def exception_approval(conn, authority, store, preview, revision, plan, digest, now):
    """旅客確認與售後派送共用。只接受現版試算、政策與補救項目相符的有效商家批准。"""
    source = plan["source"]
    row = conn.execute(
        """SELECT id::text,approved_at,expires_at,approved_by,verified_actor_ref,scope_manifest
           FROM approval_record
           WHERE tenant_id=%s AND decision_id=%s AND payload_hash=%s AND policy_version=%s
             AND reviewed_revision=%s AND approved_payload=%s""",
        (store, preview, digest, source["policy_version"], revision, Jsonb(plan)),
    ).fetchone()
    if not row:
        return None
    approval_id, issued_at, expires_at, actor, verified_ref, scope = row
    if not (isinstance(actor, dict) and actor.get("actor_kind") == "EMPLOYEE"
            and isinstance(actor.get("actor_id"), str) and actor["actor_id"].strip()
            and isinstance(verified_ref, str) and verified_ref.strip()
            and isinstance(scope, list)
            and any(isinstance(entry, dict) and entry.get("item_id") == source["item"] for entry in scope)
            and authority.permits(conn, actor, "retain_approval",
                                  (verified_ref, str(UUID(preview)), source["item"])) is True
            and approvals.approval_is_effective(conn, tenant_id=store, approval_id=approval_id, now=now)):
        return None
    return dict(kind="MERCHANT", hash=digest, ref=approval_id, issued_at=issued_at.isoformat(),
                expires_at=expires_at.isoformat() if expires_at else source["expires_at"], accepted=True, revoked=False)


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
    if "budget_limit" in source:
        check(type(source["budget_limit"]) is int and source["budget_limit"] >= 0, "無效政策預算")
    if not source["amount"] or (plan["operation"] == "RESCHEDULE" and int(plan["difference"]) > 0):
        return
    bucket = source.get("budget")
    check(isinstance(bucket, str) and bucket.strip() and "budget_limit" in source,
          "缺少政策期間或預算")
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                 (f'aftercare:{tenant(conn)}:{bucket}',))
    used = conn.execute("""SELECT COALESCE(sum((p.preview_payload#>>'{source,amount}')::numeric),0)
        FROM remedy_action a JOIN remedy_preview p ON p.tenant_id=a.tenant_id AND p.id=a.preview_id
        WHERE a.tenant_id=%s AND a.state NOT IN ('FAILED','CANCELLED')
          AND NOT (p.preview_payload->>'operation'='RESCHEDULE'
                   AND (p.preview_payload->>'difference')::numeric > 0)
          AND p.preview_payload#>>'{source,budget}'=%s AND p.preview_payload#>>'{order,currency}'=%s
          AND p.preview_payload#>>'{order,scale}'=%s""",
                        (tenant(conn), bucket, order["currency"], order["scale"])).fetchone()[0]
    return max(0, source["budget_limit"] - int(used))


def operation_key(order, operation, source):
    return "aftercare:" + payload_hash([order["tenant_id"], order["order_id"], operation, source["item"]])


def business_hash(plan):
    """只用於找回已提交動作。授權及新提交仍比對完整 plan。"""
    order, source = dict(plan["order"]), dict(plan["source"])
    for parent, field in ((order, "payment"), (source, "route")):
        if parent.get(field):
            parent[field] = {k: v for k, v in parent[field].items() if k not in ("reserved", "refunded")}
    if plan["operation"] == "REFUND":
        source.pop("available_balance", None)
        source["ticket"] = {k: v for k, v in source["ticket"].items() if k != "refundable"}
    return payload_hash([plan["operation"], order, source, plan["difference"]])


class Aftercare:
    def __init__(self, authority: Authority, provider):
        self.authority = authority
        self.provider = provider

    def _transaction(self, conn, tenant_id):
        return db.tenant_transaction(conn, tenant_id)

    def _plan(self, conn, actor, order_id, work_id, operation, option, complaint_id, payment_id,
              *, allow_replay=False):
        check(self.authority.permits(conn, actor, operation, order_id) is True, "無訂單操作權")
        order = original(conn, order_id, work_id, complaint_id, payment_id)
        source = self.authority.current(conn, actor, order, operation, option)
        if operation in MESSAGES:
            check(order["owner"] == {"actor_kind": "AI_AGENT", "actor_id": actor}, "已移交回覆權")
        if allow_replay and operation == "REFUND":
            # 全額保留後也能查回原動作。重播試算只能指向既有動作，不能授權新提交。
            prior = conn.execute("""SELECT a.id::text,p.preview_payload FROM remedy_action a
                JOIN remedy_preview p ON p.tenant_id=a.tenant_id AND p.id=a.preview_id
                WHERE a.tenant_id=%s AND a.business_key=%s""",
                (tenant(conn), operation_key(order, operation, source))).fetchone()
            if prior:
                replay = dict(order=order, source=source, operation=operation, difference="0",
                              decision=None, actor=actor, option=option, replay_of=prior[0])
                if business_hash(prior[1]) == business_hash(replay):
                    return replay
        plan = evaluate(order, operation, source, clock(conn))
        return dict(plan, actor=actor, option=option)

    def preview(self, conn, *, actor, order_id, work_id, operation, option,
                complaint_id=None, payment_id=None):
        check((operation == "REFUND") == bool(payment_id), "退款須指定原付款")
        plan = self._plan(conn, actor, str(UUID(order_id)), str(UUID(work_id)), operation, option,
                          str(UUID(complaint_id)) if complaint_id else None,
                          str(UUID(payment_id)) if payment_id else None, allow_replay=True)
        order, source = plan["order"], plan["source"]
        if "replay_of" not in plan:
            plan = apply_policy(plan, budget(conn, plan))
        digest, preview = payload_hash(plan), uid()
        conn.execute("""INSERT INTO remedy_preview (tenant_id,id,case_id,complaint_id,order_id,
            payment_id,work_id,order_revision,policy_version,payload_hash,preview_payload,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                     (tenant(conn), preview, order["case_id"], complaint_id, order_id, payment_id,
                      work_id, order["revision"], source["policy_version"], digest, Jsonb(plan), source["expires_at"]))
        if plan["decision"]:
            approvals.create_decision_request(conn, tenant_id=tenant(conn), decision_id=preview,
                revision=1, work_id=work_id, decision_type="AFTERCARE_EXCEPTION",
                options=[dict(option_id="APPROVE_EXCEPTION", description="同意本次例外"),
                         dict(option_id="KEEP_ORIGINAL", description="維持原條件")],
                payload_hash=digest, target_revision=order["revision"], expires_at=source["expires_at"],
                requested_role="MERCHANT", display_payload=plan)
        return dict(id=preview, hash=digest, plan=plan)

    def _proofs(self, conn, actor, preview, plan, digest):
        store, now = tenant(conn), clock(conn).isoformat()
        order, source = plan["order"], plan["source"]
        consent = exception = None
        if plan["decision"]:
            decision = approvals.get_decision_request(conn, tenant_id=store, decision_id=preview)
            if (not decision or decision["work_id"] != order["work_id"]
                    or decision["target_revision"] != order["revision"]
                    or decision["decision_type"] != "AFTERCARE_EXCEPTION"
                    or decision["payload_hash"] != digest or decision["display_payload"] != plan
                    or decision["selected_option_id"] != "APPROVE_EXCEPTION"):
                raise ValueError("例外決策不符或尚未批准")
            exception = exception_approval(conn, self.authority, store, preview, decision["revision"],
                                           plan, digest, now)
            check(exception is not None, "例外尚未批准或已撤回")
        if plan["operation"] not in MESSAGES:
            ref = self.authority.consent_ref(conn, actor, digest)
            repository = PostgresAuthorizationRepository(conn, tenant_id=store,
                authority=_ConsentAuthority(self.authority, store, ref))
            proof = repository.record_consent(ref, now)
            check(proof["case_id"]["id"] == order["case_id"] and proof["subject"] == source["subject"]
                  and proof["target_type"] == "RemedyPreview" and proof["target_id"] == str(UUID(preview))
                  and proof["target_revision"] == order["revision"] and proof["purpose"] == plan["operation"]
                  and proof["target_hash"] == digest, "旅客同意與試算不符")
            consent = dict(kind="CUSTOMER", hash=digest, ref=proof["id"], issued_at=proof["issued_at"],
                           expires_at=proof["expires_at"], accepted=True, revoked=False)
        return consent, exception

    def _action_id(self):
        return uid()

    def _claim(self, conn, actor, preview):
        store = tenant(conn)
        row = conn.execute("""SELECT preview_payload,payload_hash FROM remedy_preview
                            WHERE tenant_id=%s AND id=%s""", (store, preview)).fetchone()
        check(row, "無試算")
        plan, digest = row
        order, source, op = plan["order"], plan["source"], plan["operation"]
        check(payload_hash(plan) == digest and plan["actor"] == actor and self.authority.permits(conn, actor, op, order["order_id"]) is True,
              "無權操作")
        key = operation_key(order, op, source)
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
        existing = conn.execute("""SELECT a.id::text,p.preview_payload,a.state FROM remedy_action a
            JOIN remedy_preview p ON p.tenant_id=a.tenant_id AND p.id=a.preview_id
            WHERE a.tenant_id=%s AND a.business_key=%s""", (store, key)).fetchone()
        if existing:
            check(business_hash(existing[1]) == business_hash(plan), "相同操作內容不同")
            return dict(id=existing[0], state=existing[2])
        check("replay_of" not in plan, "原動作不存在")
        approvals.lock_authority(conn, store)
        payment = order.get("payment", {})
        current = self._plan(conn, actor, order["order_id"], order["work_id"], op, plan["option"],
                             order["complaint_id"], payment.get("id"))
        if op == "CREDIT_GRANT":
            terms = current["source"]["credit"]
            check(conn.execute("""SELECT 1 FROM credit_account WHERE tenant_id=%s AND id=%s
                AND issuer=%s AND beneficiary_ref=%s AND currency=%s FOR UPDATE""",
                (store, terms["account_id"], terms["issuer"], Jsonb(terms["beneficiary"]),
                 order["currency"])).fetchone(), "抵用帳戶不符")
        current = apply_policy(current, budget(conn, current))
        check(payload_hash(current) == digest, "試算已變，需重新確認")
        consent, exception = self._proofs(conn, actor, preview, current, digest)
        if op in ("CANCEL", "RESCHEDULE") or op in MESSAGES:
            check(not conn.execute("""SELECT 1 FROM remedy_action a JOIN remedy_preview p
                ON p.tenant_id=a.tenant_id AND p.id=a.preview_id WHERE a.tenant_id=%s AND p.order_id=%s
                AND a.state IN ('SUBMITTED','UNKNOWN','PENDING')
                AND p.preview_payload->>'operation' IN ('CANCEL','RESCHEDULE')""",
                (store, order["order_id"])).fetchone(), "原單異動待查核")
        action = self._action_id()
        command = dict(key=key, hash=digest, operation=op, plan=plan, id=action)
        tasks.create_execution_task(conn, tenant_id=store, task_id=action, work_id=order["work_id"],
            operation="aftercare." + op.lower(), business_key=key, kind="ACTION", request_hash=digest,
            request_snapshot=command, postcondition_version="1", postcondition={"verified": True},
            owner_revision=order["owner_revision"])
        now = clock(conn)
        check(now < instant(source["expires_at"]), "等待資源期間試算已失效")
        authorize(current, consent, exception, now)
        conn.execute("""INSERT INTO remedy_action (tenant_id,id,preview_id,complaint_id,work_id,
            root_task_id,selected_item_id,action_type,business_key,authorization_ref,customer_consent_ref,state)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'SUBMITTED')""",
            (store, action, preview, order["complaint_id"], order["work_id"], action, source["item"],
             op if op in ("REFUND", "CREDIT_GRANT") else "OTHER", key,
             Jsonb(dict(policy=source["policy_version"], exception=exception, hash=digest, actor=actor)),
             Jsonb(consent) if consent else None))
        if order["complaint_id"]:
            conn.execute("""UPDATE complaint SET remedy_action_refs=remedy_action_refs || %s
                WHERE tenant_id=%s AND id=%s""",
                (Jsonb([dict(tenant_id=store, id=action)]), store, order["complaint_id"]))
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
        with self._transaction(conn, tenant_id):
            result = self._claim(conn, actor, preview)
        if isinstance(result, dict):
            return result
        return self._call(conn, *result, lookup=False)

    def progress(self, conn, *, actor, action):
        """跨對話接續。只投影已核對狀態，不回傳原付款識別或客訴附件。"""
        action = str(UUID(action))
        check(self.authority.permits(conn, actor, "AFTERCARE_STATUS", action) is True, "無權查閱")
        row = conn.execute("""SELECT a.state,t.next_run_at,n.state,r.state,p.preview_payload,
                    EXISTS (SELECT 1 FROM settlement_entry s WHERE s.tenant_id=a.tenant_id
                            AND s.refund_id=r.id AND s.entry_kind='GMV' AND s.reversal_of IS NOT NULL), n.evidence
                FROM remedy_action a JOIN remedy_preview p ON p.tenant_id=a.tenant_id AND p.id=a.preview_id
                JOIN execution_task t ON t.tenant_id=a.tenant_id AND t.id=a.root_task_id
                LEFT JOIN remedy_notification n ON n.tenant_id=a.tenant_id AND n.remedy_action_id=a.id
                    AND n.business_key='result:' || a.id::text
                LEFT JOIN refund r ON r.tenant_id=a.tenant_id AND r.remedy_action_id=a.id AND r.id=a.id
                WHERE a.tenant_id=%s AND a.id=%s AND t.operation LIKE 'aftercare.%%'""",
                (tenant(conn), action)).fetchone()
        check(row, "查無操作")
        state, due, notice, refund, plan, reversed_entry, evidence = row
        delivery = remedies.result_notification_state(notice, evidence)
        return dict(id=action, operation=plan["operation"], state=state, refund=refund, delivery=delivery,
                    settlement_reversed=reversed_entry if refund else None,
                    next_run_at=due.isoformat() if due else None, owner=plan["source"]["owner"],
                    complete=state == "SUCCEEDED" and delivery == "DELIVERED"
                    and (plan["operation"] != "REFUND" or (refund == "SUCCEEDED" and reversed_entry)))

    def confirm_projection(self, conn, *, actor, action, evidence_ref):
        """主系統完成合併後，僅核對指定版本與回執，不重套異動或再送供應商。"""
        store, action = tenant(conn), str(UUID(action))
        check(isinstance(evidence_ref, str) and evidence_ref.strip(), "缺少核對證據")
        row = conn.execute("""SELECT o.id::text,o.revision,o.status,t.revision,t.request_snapshot,e.payload
            FROM remedy_action a JOIN execution_task t ON t.tenant_id=a.tenant_id AND t.id=a.root_task_id
            JOIN remedy_preview p ON p.tenant_id=a.tenant_id AND p.id=a.preview_id
            JOIN order_record o ON o.tenant_id=p.tenant_id AND o.id=p.order_id
            JOIN outbox_event e ON e.tenant_id=a.tenant_id AND e.aggregate_id=a.id
                AND e.aggregate_type='Aftercare' AND e.event_type='Aftercare.ORDER_REVISION_CONFLICT'
                AND e.sequence=t.revision
            WHERE a.tenant_id=%s AND a.id=%s AND a.state='PENDING' AND t.status='VERIFYING'
            FOR UPDATE OF o,a,t""", (store, action)).fetchone()
        check(row, "無待核對的原單異動")
        order_id, revision, status, task_revision, command, payload = row
        receipt, op = payload["receipt"], command["operation"]
        check(op in ("CANCEL", "RESCHEDULE") and observe(command, receipt) == "SUCCEEDED"
              and self.authority.permits(conn, actor, "VERIFY_ORDER_PROJECTION",
                  (action, order_id, revision, receipt["provider_id"], command["hash"], evidence_ref)) is True,
              "原單合併證據未驗證")
        if op == "CANCEL" and len(command["plan"]["source"]["segments"]) == 1:
            check(status == "CANCELLED", "原單尚未取消")
        task = tasks.update_task_status(conn, tenant_id=store, task_id=action,
                                        expected_revision=task_revision, new_status="DONE")
        conn.execute("UPDATE remedy_action SET state='SUCCEEDED' WHERE tenant_id=%s AND id=%s",
                     (store, action))
        notification(conn, action, "PENDING", receipt)
        event(conn, action, task["revision"], "SUCCEEDED",
              dict(payload, notify=True, actor=actor, projection_revision=revision, evidence_ref=evidence_ref))
        project_remedy(conn, command, uid(), "SUCCEEDED")
        return dict(id=action, state="SUCCEEDED")

    def reconcile(self, conn, *, tenant_id, action):
        check(conn.info.transaction_status == TransactionStatus.IDLE, "查核需要獨立交易")
        with self._transaction(conn, tenant_id):
            row = conn.execute("""SELECT a.state,t.request_snapshot,t.status FROM remedy_action a
                JOIN execution_task t ON t.tenant_id=a.tenant_id AND t.id=a.root_task_id
                WHERE a.tenant_id=%s AND a.id=%s AND t.operation LIKE 'aftercare.%%' FOR UPDATE OF a""",
                               (tenant_id, action)).fetchone()
            check(row, "查無操作")
            state, command, task_status = row
            if state in ("SUCCEEDED", "FAILED") or task_status == "VERIFYING":
                return dict(id=action, state=state)
            attempt = claim_attempt(conn, command, True)
            self._check_lookup(conn, command, state, task_status)
        return self._call(conn, command, attempt, lookup=True)

    def _check_lookup(self, conn, command, state, task_status):
        """渠道發起查核時，在原租約交易內重驗渠道權限。"""

    def _record_observation(self, conn, command, attempt_id, state):
        project_remedy(conn, command, attempt_id, state)

    def _call(self, conn, command, attempt, lookup):
        try:
            receipt = (self.provider.lookup if lookup else self.provider.submit)(command)
        except OSError:
            receipt = None
        with self._transaction(conn, command["plan"]["order"]["tenant_id"]):
            outcome = finish(conn, command, attempt, receipt)
            self._record_observation(conn, command, attempt[0], outcome["state"])
            return outcome


def claim_attempt(conn, command, lookup):
    now = clock(conn)
    args = dict(tenant_id=tenant(conn), task_id=command["id"], holder=uid(), now=now.isoformat(),
                lease_until=(now + timedelta(minutes=2)).isoformat())
    if lookup:
        task = tasks.acquire_lease(conn, **args, allowed_statuses=("WAITING", "EXECUTING", "UNKNOWN"))
    else:
        task = tasks.claim_new_task_for_dispatch(conn, **args)
    if not task or task["request_hash"] != command["hash"] or command["hash"] != payload_hash(command["plan"]):
        raise ValueError("操作已被領取或內容不符")
    identity = dict(tenant_id=tenant(conn), task_id=command["id"])
    attempt = uid()
    tasks.record_attempt(conn, **identity, attempt_id=attempt,
        attempt_no=tasks.next_attempt_no(conn, **identity), attempt_kind="RECONCILE" if lookup else "DISPATCH",
        fence_token=task["lease_fence_token"], request_hash=command["hash"], started_at=now.isoformat())
    return attempt, task["lease_fence_token"], task["revision"]


def refund_result(conn, action, state, receipt):
    args = dict(tenant_id=tenant(conn), refund_id=action)
    current = conn.execute("SELECT state FROM refund WHERE tenant_id=%s AND id=%s FOR UPDATE",
                           (tenant(conn), action)).fetchone()[0]
    if current in ("SUCCEEDED", "FAILED", "CANCELLED"):
        check(current == state, "退款來源衝突，需查核")
        return
    if state == "SUCCEEDED":
        refunds.mark_refund_succeeded(conn, **args, provider_refund_id=receipt["provider_id"],
                                      source_revision=receipt["revision"], evidence=receipt)
    elif state == "FAILED":
        refunds.confirm_refund_without_effect(conn, **args, evidence=receipt)
    else:
        refunds.mark_refund_awaiting_reconciliation(conn, **args, state=state, evidence=receipt)


def notification(conn, action, state, evidence):
    remedies.record_remedy_notification(conn, tenant_id=tenant(conn), notification_id=uid(),
        remedy_action_id=action, business_key="result:" + action, state=state, evidence=evidence)


def finish(conn, command, attempt, receipt):
    action, op, plan = command["id"], command["operation"], command["plan"]
    store, now = tenant(conn), clock(conn)
    attempt_id, fence, revision = attempt
    state = observe(command, receipt)
    order = plan["order"]
    conflict = False
    if op in ("CANCEL", "RESCHEDULE"):
        current = conn.execute("SELECT revision FROM order_record WHERE tenant_id=%s AND id=%s FOR UPDATE",
                               (store, order["order_id"])).fetchone()
        conflict = state == "SUCCEEDED" and (not current or current[0] != order["revision"])
    check(conn.execute("""SELECT 1 FROM remedy_action WHERE tenant_id=%s AND id=%s
          AND state IN ('SUBMITTED','UNKNOWN','PENDING') FOR UPDATE""", (store, action)).fetchone(),
          "動作已終止")
    retry = state in ("UNKNOWN", "PENDING")
    due = (now + timedelta(minutes=5)).isoformat() if retry else None
    identity = dict(tenant_id=store, task_id=action, fence_token=fence)
    task = tasks.update_task_status(conn, **identity, expected_revision=revision,
        new_status="VERIFYING" if conflict else {"PENDING": "WAITING", "SUCCEEDED": "DONE"}.get(state, state), next_run_at=due)
    evidence = receipt if isinstance(receipt, dict) else {"error": "NO_RESPONSE"}
    tasks.append_observation(conn, tenant_id=store, attempt_id=attempt_id, sequence=1,
        observed_at=now.isoformat(), transport_result="TIMEOUT" if receipt is None else "RESPONSE_RECEIVED",
        outcome=state, evidence_ref=str(evidence.get("evidence", attempt_id)))
    if conflict:
        # 已知供應商成功。保留待核對動作，停止自動查詢與通知。
        conn.execute("UPDATE remedy_action SET state='PENDING' WHERE tenant_id=%s AND id=%s", (store, action))
        event(conn, action, task["revision"], "ORDER_REVISION_CONFLICT",
              dict(operation=op, receipt=evidence, owner=plan["source"]["owner"], notify=False,
                   settle=False, order_id=order["order_id"], expected_revision=order["revision"],
                   current_revision=current[0] if current else None))
        tasks.release_lease(conn, **identity)
        return dict(id=action, state="PENDING", next_run_at=None)
    if op == "REFUND":
        refund_result(conn, action, state, evidence)
    if op in ("RESCHEDULE", "CANCEL") and state == "SUCCEEDED":
        whole = op == "CANCEL" and len(plan["source"]["segments"]) == 1
        check(conn.execute("""UPDATE order_record SET revision=revision+1,
              total_amount_minor_units=COALESCE(%s::text,total_amount_minor_units),
              status=CASE WHEN %s THEN 'CANCELLED' ELSE status END,
              supplier_booking_status=CASE WHEN %s THEN 'CANCELLED' ELSE supplier_booking_status END
              WHERE tenant_id=%s AND id=%s AND revision=%s RETURNING id""",
              (str(int(order["total"]) + int(plan["difference"])) if op == "RESCHEDULE" else None,
               whole, whole, store, order["order_id"], order["revision"])).fetchone(), "原單異動，需查核")
    conn.execute("UPDATE remedy_action SET state=%s WHERE tenant_id=%s AND id=%s", (state, store, action))
    if not retry:
        delivery = ("DELIVERED" if state == "SUCCEEDED" else "FAILED") if op in MESSAGES else "PENDING"
        notification(conn, action, delivery, evidence)
    event(conn, action, task["revision"], state,
          dict(operation=op, receipt=evidence, next_run_at=due, owner=plan["source"]["owner"],
               notify=not retry and op not in MESSAGES, settle=op == "REFUND" and state == "SUCCEEDED"))
    tasks.release_lease(conn, **identity)
    return dict(id=action, state=state, next_run_at=due)


def settle(conn, action):
    """成功事件的獨立消費者。原收款未入帳時可單獨重跑。"""
    return settle_refund(conn, refund_id=action)


def delivery_target(conn, authority, actor, action):
    """交付 worker 送出前核對回覆權，原動作不得再送。"""
    row = conn.execute("""SELECT c.current_owner,c.owner_revision,p.preview_payload,a.state
        FROM remedy_action a JOIN remedy_preview p ON p.tenant_id=a.tenant_id AND p.id=a.preview_id
        JOIN case_record c ON c.tenant_id=p.tenant_id AND c.id=p.case_id
        JOIN remedy_notification n ON n.tenant_id=a.tenant_id AND n.remedy_action_id=a.id
        WHERE a.tenant_id=%s AND a.id=%s AND n.business_key=%s AND n.state<>'DELIVERED'
        FOR UPDATE OF c,n""", (tenant(conn), action, "result:" + action)).fetchone()
    check(row, "沒有待送通知")
    owner, revision, plan, state = row
    check(owner == {"actor_kind": "AI_AGENT", "actor_id": actor}
          and revision == plan["order"]["owner_revision"]
          and authority.permits(conn, actor, "NOTIFY", action) is True, "回覆權已變更")
    return dict(key="result:" + action, action=action, state=state, owner_revision=revision)


def delivery_receipt(conn, action, receipt):
    """限已驗證的回執 consumer。受理仍未送達。"""
    check(isinstance(receipt, dict) and receipt.get("key") == "result:" + action
          and receipt.get("tenant_id") == tenant(conn) and receipt.get("evidence")
          and receipt.get("verified") is True and receipt.get("state") in ("PENDING", "DELIVERED", "FAILED"),
          "通知回執不符")
    check(conn.execute("""SELECT 1 FROM remedy_notification WHERE tenant_id=%s
          AND business_key=%s AND remedy_action_id=%s FOR UPDATE""",
          (tenant(conn), receipt["key"], action)).fetchone(), "通知不存在")
    notification(conn, action, receipt["state"], receipt)
