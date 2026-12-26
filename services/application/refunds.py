"""合成原路全退。商家試算，超出自動退款上限時另由店長決定。旅客明示同意後由售後服務重新確認並執行。"""
import os
from datetime import datetime, timezone
from uuid import UUID, uuid4, uuid5

from db.repository import approval_repository, db, full_v1
from db.repository.errors import VersionConflict
from services.aftercare.decision import apply_policy
from services.aftercare.service import Aftercare, budget
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.temporal import is_at_or_before
from services.workbench.errors import VersionConflictError, WorkNotFoundError
from . import decisions
from .booking import EMPLOYEE, TRAVELER, VERIFIED
from .http import InvalidApplicationRequest
from .receipts import OfflinePayment, payment_account
from .provider import journal
from .runtime import ACTOR, CUSTOMER, require_traveler

POLICY = "offline-full-refund-v1"
CONSENT = "offline-refund"
# Aftercare.preview 建立例外決策時的選項與說明。店長看說明作決定，送出的是識別，兩者須成對核對。
OPTIONS = {"APPROVE_EXCEPTION": "同意本次例外", "KEEP_ORIGINAL": "維持原條件"}


def automatic_limit(amount):
    """FV1_DEV_REFUND_LIMIT 是隔離環境的自動退款上限（最小單位）。只能調低，未設定時沿用全額自動核准。

    上限是送審內容的一部分。serve 與 tick 須用同一個值，否則重算的內容不同，原決定不能沿用。
    """
    limit = os.environ.get("FV1_DEV_REFUND_LIMIT")
    return min(amount, int(limit)) if limit else amount


class OriginalPayment:
    roles = ("MANAGER",)

    def __init__(self, store, url=None, proof=None):
        self.store, self.url, self.proof = store, url, proof
        self.tenant = store["store"]

    def permits(self, conn, actor, purpose, resource):
        if purpose == "retain_approval":
            return actor == EMPLOYEE and resource[0] == VERIFIED and decisions.is_manager(conn, self.tenant, ACTOR)
        if actor != ACTOR or purpose != "REFUND":
            return False
        return bool(conn.execute("""SELECT 1 FROM order_record o
            JOIN store_membership m ON m.tenant_id=o.tenant_id
            JOIN order_attribution a ON (a.tenant_id,a.order_id)=(o.tenant_id,o.id)
            WHERE o.tenant_id=%s AND o.id=%s AND o.case_id=%s AND m.actor_id=%s
            AND m.store_role=ANY(%s) AND a.attribution_kind='DIRECT_CUSTOMER'
            AND a.source_customer_ref=%s AND o.payment_status='CAPTURED'""",
            (self.tenant, resource, self.store["case"], actor, list(self.roles), CUSTOMER)).fetchone())

    def current(self, conn, actor, order, operation, option):
        require_traveler(conn, self.store, self.store["work"])
        p = order["payment"]
        if (option != "FULL" or order["work_id"] != self.store["work"] or p["environment"] != "MOCK"
                or p["collector"] != payment_account(self.tenant) or not p["transaction"]):
            raise PermissionError
        amount = p["captured"]
        return dict(subject=TRAVELER, order_revision=order["revision"], quote_hash=order["quote_hash"],
            order_id=order["order_id"], tenant_id=self.tenant, operation=operation,
            segment="original", segments=["original"], impacts={}, owner=ACTOR, account=p["collector"],
            policy_version=POLICY, evidence=p["transaction"], enabled=True, conflict=False,
            budget="original:" + p["id"], budget_limit=amount, limit=automatic_limit(amount), amount=amount, fee=0,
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
        def refund():
            now = datetime.now(timezone.utc).isoformat()
            receipt = OfflinePayment(self.url, self.tenant, now).refund_original(order, cmd["key"], source["amount"], now)
            return dict(payment=order["payment"], connector=source["connector"], amount=str(receipt.data["amount_minor"]),
                currency=receipt.data["currency"], scale=order["scale"], state=receipt.status, key=cmd["key"],
                hash=cmd["hash"], evidence=receipt.evidence_refs[0], provider_id=receipt.external_reference,
                revision="1", verified=True, occurred_at=receipt.observed_at)
        return journal(self.url, self.tenant, payment_account(self.tenant), "refund", cmd["key"], cmd["plan"], refund)

    def lookup(self, cmd):
        return journal(self.url, self.tenant, payment_account(self.tenant), "refund", cmd["key"], cmd["plan"])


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
    status = "WAITING_DECISION" if result["plan"]["decision"] else "WAITING_CONSENT"
    return dict(preview_id=result["id"], status=status, amount=result["plan"]["source"]["amount"],
                currency=result["plan"]["order"]["currency"])


class ReviewedContent(OriginalPayment):
    """只重算送審內容是否仍相同。能否決定另由 can_decide 核對，沒有店長權限不能說成內容已變更。"""
    roles = ("MANAGER", "OPERATOR")


def bound(d, plan, digest):
    """決策仍是這份試算的例外決策。

    類型、工作、目標版本、雜湊與內容和 Aftercare._proofs 執行前的核對相同，受理時就先擋下，不等到旅客確認之後。
    另核對 Aftercare.preview 建立決策時的角色、選項與說明，期限不得晚於試算。
    """
    order = plan["order"]
    return bool(d["decision_type"] == "AFTERCARE_EXCEPTION" and d["work_id"]["id"] == order["work_id"]
                and d["target_revision"] == order["revision"] and d["payload_hash"] == digest == payload_hash(plan)
                and d.get("display_payload") == plan and d["requested_role"] == "MERCHANT"
                and d["options"] == [dict(option_id=o, description=OPTIONS.get(o)) for o in plan["decision"]["options"]]
                and is_at_or_before(d["expires_at"], plan["source"]["expires_at"]))


def approved(conn, source, preview_id, plan, digest):
    """店長對這份試算的同意仍有效。決策已不屬於這份試算、撤回、過期或店長權限已收回都不算。"""
    d = PostgresAuthorizationRepository(conn, tenant_id=source.tenant, authority=source).get_decision_latest(
        source.tenant, preview_id)
    row = conn.execute("""SELECT id::text,approved_by,verified_actor_ref,clock_timestamp() FROM approval_record
        WHERE tenant_id=%s AND decision_id=%s AND reviewed_revision=%s""",
        (source.tenant, preview_id, d["revision"])).fetchone()
    return bool(row and bound(d, plan, digest)
                and source.permits(conn, row[1], "retain_approval", (row[2], preview_id, plan["source"]["item"]))
                and approval_repository.approval_is_effective(
                    conn, tenant_id=source.tenant, approval_id=row[0], now=row[3].isoformat()))


def unchanged(conn, store, plan, digest):
    """以目前的訂單、付款與政策重算，仍與送審內容相同才可決定。"""
    order, source = plan["order"], ReviewedContent(store)
    try:
        current = Aftercare(source, source)._plan(conn, plan["actor"], order["order_id"], order["work_id"],
            plan["operation"], plan["option"], order["complaint_id"], order["payment"]["id"])
        return payload_hash(apply_policy(current, budget(conn, current))) == digest
    except (ValueError, PermissionError):
        return False


def merchant(journey, context, preview_id, step, body, nonce, key):
    """店長決定超出自動上限的退款。沿用試算時建立的 AFTERCARE_EXCEPTION 決策，同意後仍須旅客確認。"""
    tenant = context.tenant_id
    source = OriginalPayment(journey.store)
    if tenant != source.tenant or dict(context.actor) != EMPLOYEE:
        raise PermissionError
    with journey.repository.short_tx(tenant) as conn:
        approval_repository.lock_authority(conn, tenant)
        row = conn.execute("""SELECT preview_payload,payload_hash FROM remedy_preview
            WHERE tenant_id=%s AND id::text=%s AND case_id=%s AND work_id=%s AND policy_version=%s""",
            (tenant, preview_id, journey.store["case"], journey.store["work"], POLICY)).fetchone()
        if not row:
            raise WorkNotFoundError("無此試算")
        plan, digest = row
        if not plan["decision"]:
            raise PermissionError
        repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=source)
        d = repo.get_decision_latest(tenant, preview_id)

        def show():
            return decisions.view(conn, d, decisions.content("AFTERCARE_EXCEPTION", plan),
                                  lambda: bound(d, plan, digest) and unchanged(conn, journey.store, plan, digest), ACTOR)

        if step == "challenge":
            if body:
                raise InvalidApplicationRequest("確認請求不接受額外欄位")
            shown = show()
            if shown["status"] == "PENDING" and shown["can_decide"]:
                shown["nonce"] = repo.issue_nonce(tenant, preview_id, d["revision"], digest)
            return shown
        if not nonce or not key.strip() or len(key) > 128 or set(body) != {"id", "revision", "payload_hash", "option"}:
            raise InvalidApplicationRequest("缺少決策識別、版本、確認或冪等鍵")
        request = payload_hash(dict(preview=preview_id, body=body, nonce=nonce))
        saved = repo.get_idempotency(tenant, ACTOR, "offline-review", key)
        if saved:
            if saved["request_hash"] != request:
                raise VersionConflictError("同一請求識別內容不一致")
            return saved["result_ref"]
        shown = show()
        if not shown["can_decide"]:
            raise PermissionError
        binding = dict(id=preview_id, revision=d["revision"], payload_hash=digest)
        if type(body["revision"]) is not int or {k: body[k] for k in binding} != binding:
            raise VersionConflictError("決策內容已改變")
        if shown["status"] != "PENDING":
            raise VersionConflictError({"EXPIRED": "決策已過期", "CHANGED": "訂單、付款或政策已變更，須重新試算"}
                                       .get(shown["status"], "決策已處理"))
        option = next((o for o in d["options"] if o["option_id"] == body["option"]), None)
        if not option:
            raise InvalidApplicationRequest("沒有這個決策選項")
        record = repo.consume_nonce(nonce)
        if (not record or record["decision_id"] != preview_id or record["payload_hash"] != digest
                or record["revision"] != d["revision"]):
            raise VersionConflictError("確認已失效")
        decided = dict(tenant_id=tenant, decision_id=preview_id, reviewed_revision=d["revision"],
                       selected_option_id=option["option_id"])
        try:
            if option["option_id"] == "APPROVE_EXCEPTION":
                now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
                approval_repository.approve_decision(conn, **decided, approval_id=str(uuid4()), approved_by=EMPLOYEE,
                    verified_actor_ref=VERIFIED, approved_payload=plan, payload_hash=digest,
                    policy_version=plan["source"]["policy_version"], approved_at=now,
                    scope_manifest=[{"item_id": plan["source"]["item"]}], expires_at=plan["source"]["expires_at"])
                status = "WAITING_CONSENT"
            else:
                approval_repository.reject_decision(conn, **decided)
                repo.put_rejection_reason(tenant, preview_id, d["revision"], option["description"], EMPLOYEE)
                status = "KEPT_ORIGINAL"
        except VersionConflict as exc:
            raise VersionConflictError("決策已過期或已處理") from exc
        # 寫入時也可能等候決策列的鎖。兩個選項都在寫入後再核對期限，逾期就整筆回滾。
        if decisions.expired(conn, d):
            raise VersionConflictError("決策已過期")
        result = dict(status=status, preview_id=preview_id)
        repo.put_idempotency(tenant, ACTOR, "offline-review", key, request, result)
        return result


def traveler(journey, context, preview_id, step, body, nonce, key):
    tenant = context.tenant_id
    source = OriginalPayment(journey.store)
    if tenant != source.tenant or dict(context.actor) != TRAVELER:
        raise PermissionError
    with journey.repository.short_tx(tenant) as conn:
        require_traveler(conn, journey.store, journey.store["work"])
        approval_repository.lock_authority(conn, tenant)
        row = conn.execute("""SELECT preview_payload,payload_hash,clock_timestamp() FROM remedy_preview
            WHERE tenant_id=%s AND id::text=%s AND case_id=%s AND work_id=%s AND policy_version=%s""",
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
        if plan["decision"] and not approved(conn, source, preview_id, plan, digest):
            raise VersionConflictError("仍待商家決定")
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
            rows = conn.execute("""SELECT p.id::text,i.response_snapshot,a.id::text,p.preview_payload,p.payload_hash
                FROM remedy_preview p
                JOIN idempotency_key_record i ON i.tenant_id=p.tenant_id AND i.idempotency_key=p.id::text
                LEFT JOIN remedy_action a ON a.tenant_id=p.tenant_id AND a.preview_id=p.id
                WHERE p.tenant_id=%s AND p.case_id=%s AND p.work_id=%s AND p.policy_version=%s
                AND i.actor_id=%s AND i.operation=%s AND ((a.id IS NULL AND p.expires_at>clock_timestamp())
                OR a.state IN ('SUBMITTED','PENDING','UNKNOWN')) ORDER BY p.id""",
                (tenant, store["case"], store["work"], POLICY, CUSTOMER, "authorization." + CONSENT)).fetchall()
            # 旅客同意之後，店長的同意可能已撤回或失效。這些試算不送出，已送出的仍以原鍵查核。
            rows = [(pid, proof, action) for pid, proof, action, plan, digest in rows if action or not plan["decision"]
                    or approved(conn, OriginalPayment(store), pid, plan, digest)]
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
