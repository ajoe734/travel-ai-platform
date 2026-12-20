"""合成原路全退。商家只可試算，旅客明示同意後由售後服務重新確認並執行。"""
from datetime import datetime, timezone
from uuid import UUID, uuid4, uuid5

from psycopg.types.json import Jsonb

from db.repository import db, full_v1
from services.aftercare.service import Aftercare
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.conversations.durable import PersistentIdentityResolver
from services.conversations.identity_resolution import Subject
from services.workbench.errors import VersionConflictError, WorkNotFoundError
from .booking import TRAVELER
from .http import InvalidApplicationRequest
from .receipts import payment_account
from .runtime import ACTOR, CUSTOMER, identity

POLICY = "offline-full-refund-v1"
CONSENT = "offline-refund"


class OriginalPayment:
    def __init__(self, store, url=None, proof=None):
        self.store, self.url, self.proof = store, url, proof
        self.tenant = store["store"]

    def permits(self, conn, actor, purpose, resource):
        if actor != ACTOR or purpose != "REFUND":
            return False
        return bool(conn.execute("""SELECT 1 FROM order_record o
            JOIN store_membership m ON m.tenant_id=o.tenant_id
            JOIN order_attribution a ON (a.tenant_id,a.order_id)=(o.tenant_id,o.id)
            WHERE o.tenant_id=%s AND o.id=%s AND o.case_id=%s AND m.actor_id=%s
            AND m.store_role='MANAGER' AND a.attribution_kind='DIRECT_CUSTOMER'
            AND a.source_customer_ref=%s AND o.payment_status='CAPTURED'""",
            (self.tenant, resource, self.store["case"], actor, CUSTOMER)).fetchone())

    def verify_customer(self, conn):
        ids = identity(self.store)
        subject = Subject(self.tenant, "DIRECT", ids.subject_id)
        resolver = PersistentIdentityResolver(conn, lambda who: ids if who == subject else None)
        view = resolver.current_view(subject, self.store["case"])
        if not view or view.traveler_id != CUSTOMER or self.store["work"] not in view.work_ids:
            raise PermissionError

    def current(self, conn, actor, order, operation, option):
        self.verify_customer(conn)
        p = order["payment"]
        if (option != "FULL" or order["work_id"] != self.store["work"] or p["environment"] != "MOCK"
                or p["collector"] != payment_account(self.tenant) or not p["transaction"]):
            raise PermissionError
        amount = p["captured"]
        return dict(subject=TRAVELER, order_revision=order["revision"], quote_hash=order["quote_hash"],
            order_id=order["order_id"], tenant_id=self.tenant, operation=operation,
            segment="original", segments=["original"], impacts={}, owner=ACTOR, account=p["collector"],
            policy_version=POLICY, evidence=p["transaction"], enabled=True, conflict=False,
            budget="original:" + p["id"], budget_limit=amount, limit=amount, amount=amount, fee=0,
            ticket=dict(state="UNUSED", issuer_evidence=order["quote_hash"], allowed=["REFUND"], refundable=amount),
            item=str(uuid5(UUID(p["id"]), POLICY)), route=p, available_balance=amount-p["reserved"]-p["refunded"],
            balance_reconciled=True, cap_enforced=True, connector=p["collector"],
            expires_at=order["promise"]["expires_at"])

    def consent_ref(self, conn, actor, digest):
        if actor == ACTOR and self.proof["target_hash"] == digest:
            return self.proof["evidence_ref"]
        raise PermissionError

    def confirmation(self, tenant, evidence_ref):
        if tenant == self.tenant and evidence_ref == self.proof["evidence_ref"]:
            return self.proof

    def submit(self, cmd):
        order, source = cmd["plan"]["order"], cmd["plan"]["source"]
        provider_id = str(uuid5(UUID(self.tenant), cmd["key"]))
        reply = dict(payment=order["payment"], connector=source["connector"], amount=str(source["amount"]),
            currency=order["currency"], scale=order["scale"], state="SUCCEEDED", key=cmd["key"], hash=cmd["hash"],
            evidence="mock:" + provider_id, provider_id=provider_id, revision="1", verified=True,
            occurred_at=datetime.now(timezone.utc).isoformat())
        with db.connect(self.url) as conn, full_v1.store_transaction(conn, tenant_id=self.tenant, actor_id=ACTOR):
            conn.execute("""INSERT INTO idempotency_key_record
                (tenant_id,actor_id,operation,idempotency_key,request_hash,response_snapshot)
                VALUES (%s,%s,'offline.provider.refund',%s,%s,%s) ON CONFLICT DO NOTHING""",
                (self.tenant, payment_account(self.tenant), cmd["key"], cmd["hash"], Jsonb(reply)))
        return self.lookup(cmd)

    def lookup(self, cmd):
        with db.connect(self.url) as conn, full_v1.store_transaction(conn, tenant_id=self.tenant, actor_id=ACTOR):
            row = conn.execute("""SELECT response_snapshot FROM idempotency_key_record WHERE tenant_id=%s
                AND actor_id=%s AND operation='offline.provider.refund' AND idempotency_key=%s AND request_hash=%s""",
                (self.tenant, payment_account(self.tenant), cmd["key"], cmd["hash"])).fetchone()
            return row[0] if row else None


def preview(conn, store, actor, body):
    if set(body) != {"order_id", "payment_id"} or not all(isinstance(v, str) and v for v in body.values()):
        raise InvalidApplicationRequest("需要原訂單及原付款")
    source = OriginalPayment(store)
    try:
        result = Aftercare(source, source).preview(conn, actor=actor, work_id=store["work"],
            operation="REFUND", option="FULL", **body)
    except ValueError as exc:
        raise InvalidApplicationRequest("無可用的原路全退方案") from exc
    if result["plan"].get("replay_of"):
        raise VersionConflictError("請查核原退款")
    return dict(preview_id=result["id"], status="WAITING_CONSENT", amount=result["plan"]["source"]["amount"],
                currency=result["plan"]["order"]["currency"])


def traveler(journey, context, preview_id, step, body, nonce, key):
    tenant = context.tenant_id
    source = OriginalPayment(journey.store)
    if tenant != source.tenant or dict(context.actor) != TRAVELER:
        raise PermissionError
    with journey.repository.short_tx(tenant) as conn:
        source.verify_customer(conn)
        row = conn.execute("""SELECT preview_payload,payload_hash,clock_timestamp() FROM remedy_preview
            WHERE tenant_id=%s AND id::text=%s AND case_id=%s AND work_id=%s AND policy_version=%s FOR UPDATE""",
            (tenant, preview_id, journey.store["case"], journey.store["work"], POLICY)).fetchone()
        if not row:
            raise WorkNotFoundError("無此試算")
        plan, digest, now = row
        order, terms = plan["order"], plan["source"]
        repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=source)
        saved = repo.get_idempotency(tenant, CUSTOMER, CONSENT, preview_id)
        binding = dict(id=preview_id, revision=order["revision"], payload_hash=digest)
        if saved and step == "confirm" and saved["request_hash"] == payload_hash([body, nonce, key]):
            return dict(preview_id=preview_id, status="ACCEPTED")
        if saved or now >= datetime.fromisoformat(terms["expires_at"]) or payload_hash(plan) != digest:
            raise VersionConflictError("試算已失效或已同意")
        if step == "challenge" and not body:
            return dict(**binding, expires_at=terms["expires_at"], order_id=order["order_id"],
                        amount=terms["amount"], currency=order["currency"],
                        nonce=repo.issue_nonce(tenant, preview_id, order["revision"], digest))
        if (step != "confirm" or not nonce or not key.strip() or len(key) > 128
                or type(body.get("revision")) is not int or body != dict(binding, option="accept")):
            raise InvalidApplicationRequest("缺少完整確認")
        record = repo.consume_nonce(nonce)
        if (not record or record["decision_id"] != preview_id or record["payload_hash"] != digest
                or record["revision"] != order["revision"]):
            raise VersionConflictError("確認已失效")
        proof = dict(tenant_id=tenant, case_id=ref(tenant, order["case_id"]), subject=TRAVELER,
            target_type="RemedyPreview", target_id=preview_id, target_revision=order["revision"],
            target_hash=digest, purpose="REFUND", confirmation_nonce_id=nonce, evidence_ref=str(uuid4()),
            issued_at=now.isoformat(), expires_at=terms["expires_at"], method="TEXT_CONFIRMATION",
            response="EXPLICIT_ACCEPT")
        repo.put_idempotency(tenant, CUSTOMER, CONSENT, preview_id, payload_hash([body, nonce, key]), proof)
        return dict(preview_id=preview_id, status="ACCEPTED")


def consume(url, store):
    tenant = store["store"]
    with db.connect(url) as conn:
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
            rows = conn.execute("""SELECT p.id::text,i.response_snapshot,a.id::text FROM remedy_preview p
                JOIN idempotency_key_record i ON i.tenant_id=p.tenant_id AND i.idempotency_key=p.id::text
                LEFT JOIN remedy_action a ON a.tenant_id=p.tenant_id AND a.preview_id=p.id
                WHERE p.tenant_id=%s AND p.case_id=%s AND p.work_id=%s AND p.policy_version=%s
                AND i.actor_id=%s AND i.operation=%s AND ((a.id IS NULL AND p.expires_at>clock_timestamp())
                OR a.state IN ('SUBMITTED','PENDING','UNKNOWN')) ORDER BY p.id""",
                (tenant, store["case"], store["work"], POLICY, CUSTOMER, "authorization." + CONSENT)).fetchall()
        with conn.transaction():
            conn.execute("SELECT set_config('app.actor_id',%s,false)", (ACTOR,))
        for pid, proof, action in rows:
            source = OriginalPayment(store, url, proof)
            service = Aftercare(source, source)
            if action:
                service.reconcile(conn, tenant_id=tenant, action=action)
            else:
                service.execute(conn, tenant_id=tenant, actor=ACTOR, preview=pid)
    return len(rows)
