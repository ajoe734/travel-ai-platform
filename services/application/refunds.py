"""原路退款。商家試算，超出自動退款上限時另由店長決定。旅客明示同意後由售後服務重新確認並執行。"""
import os
from dataclasses import dataclass
from functools import partial
from typing import Any
from datetime import datetime, timezone
from uuid import UUID, uuid4, uuid5

from db.repository import approval_repository, full_v1
from db.repository.errors import (
    IdempotencyConflict,
    InsufficientRefundBalance,
    RefundRouteMismatch,
    VersionConflict,
)
from services.aftercare.decision import apply_policy
from services.aftercare.service import Aftercare, budget, clock, exception_approval, operation_key
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.temporal import is_at_or_before, parse_timestamp
from services.workbench.errors import VersionConflictError, WorkNotFoundError
from . import decisions
from .http import (
    AuthenticatedContext, InvalidApplicationRequest, _HttpError, active_channel_session,
    check_traveler_binding, require_store_session,
)
from .journey import _open, _request, _save
from .receipts import OfflinePayment, payment_account
from .provider import journal
from .runtime import ACTOR, CUSTOMER, EMPLOYEE, TRAVELER, VERIFIED, require_traveler

POLICY = "offline-full-refund-v1"
# Aftercare.preview 建立例外決策時的選項與說明。店長看說明作決定，送出的是識別，兩者須成對核對。
OPTIONS = {"APPROVE_EXCEPTION": "同意本次例外", "KEEP_ORIGINAL": "維持原條件"}

# 售後領域另有非 HTTP 的試算。只有本應用受理的原單試算能由這個入口讀取及同意。
_PREVIEW = """FROM remedy_preview p
    WHERE p.tenant_id=%s AND p.preview_payload->>'operation'='REFUND'
    AND EXISTS (SELECT FROM idempotency_key_record i WHERE i.tenant_id=p.tenant_id AND i.operation=%s
        AND i.actor_id::text=p.preview_payload->>'actor' AND i.response_snapshot->>'preview_id'=p.id::text)"""


def automatic_limit(amount):
    """FV1_DEV_REFUND_LIMIT 是隔離環境的自動退款上限（最小單位）。只能調低，未設定時沿用全額自動核准。

    上限是送審內容的一部分。serve 與 tick 須用同一個值，否則重算的內容不同，原決定不能沿用。
    """
    limit = os.environ.get("FV1_DEV_REFUND_LIMIT")
    return min(amount, int(limit)) if limit else amount


class OriginalPayment:
    """只供隔離環境。正式來源與收款連接器必須由受信部署配置。"""

    def __init__(self, store, url=None):
        self.store, self.url = store, url
        self.tenant = store["store"]

    def permits(self, conn, actor, purpose, resource):
        if purpose == "retain_approval":
            return actor == EMPLOYEE and resource[0] == VERIFIED and decisions.is_manager(conn, self.tenant, ACTOR)
        return (actor == ACTOR and purpose == "REFUND" and decisions.is_manager(conn, self.tenant, actor)
                and self.refundable(conn, resource))

    def refundable(self, conn, order):
        """原單屬於本案的直客，且已收款。"""
        return bool(conn.execute("""SELECT 1 FROM order_record o
            JOIN order_attribution a ON (a.tenant_id,a.order_id)=(o.tenant_id,o.id)
            WHERE o.tenant_id=%s AND o.id=%s AND o.case_id=%s AND a.attribution_kind='DIRECT_CUSTOMER'
            AND a.source_customer_ref=%s AND o.payment_status='CAPTURED'""",
            (self.tenant, order, self.store["case"], CUSTOMER)).fetchone())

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


class ReviewedContent(OriginalPayment):
    """只重算送審內容是否仍相同，不看店內角色，也不用於執行。能不能看與能不能決定由 decisions.view 核對。"""

    def permits(self, conn, actor, purpose, resource):
        return actor == ACTOR and purpose == "REFUND" and self.refundable(conn, resource)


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


def approved(conn, tenant, source, preview_id, plan, digest):
    """店長對這份試算的同意仍有效。決策已不屬於這份試算、撤回、過期或店長權限已收回都不算。"""
    d = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=source).get_decision_latest(
        tenant, preview_id)
    if not d or d.get("selected_option_id") != "APPROVE_EXCEPTION" or not bound(d, plan, digest):
        return False
    return exception_approval(conn, source, tenant, preview_id, d["revision"], plan, digest,
                              clock(conn).isoformat()) is not None


def unchanged(conn, source, plan, digest):
    """以目前的訂單、付款與政策重算，仍與送審內容相同才可決定。"""
    order = plan["order"]
    try:
        current = Aftercare(source, None)._plan(conn, plan["actor"], order["order_id"], order["work_id"],
            plan["operation"], plan["option"], order["complaint_id"], order["payment"]["id"])
        return payload_hash(apply_policy(current, budget(conn, current))) == digest
    except (ValueError, PermissionError):
        return False


def _consent_target(tenant, preview, plan, digest):
    order, terms = plan["order"], plan["source"]
    return dict(tenant_id=tenant, case_id=ref(tenant, order["case_id"]), subject=terms["subject"],
                target_type="RemedyPreview", target_id=preview, target_revision=order["revision"],
                target_hash=digest, purpose="REFUND", expires_at=terms["expires_at"],
                method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT")


def _matches_consent(proof, tenant, preview, plan, digest):
    """同一份原單確認供查閱、確認重播及首次派送使用。原路查核不依賴這份收據。"""
    if (not isinstance(proof, dict) or "binding_hash" not in proof
            or type(proof.get("target_revision")) is not int
            or any(not isinstance(proof.get(k), str) or not proof[k].strip()
                   for k in ("evidence_ref", "confirmation_nonce_id", "issued_at", "expires_at"))
            or any(proof.get(k) != v for k, v in _consent_target(tenant, preview, plan, digest).items())):
        return False
    try:
        return parse_timestamp(proof["issued_at"]) < parse_timestamp(proof["expires_at"])
    except (ValueError, OverflowError):
        return False


@dataclass(frozen=True)
class _Review:
    service: "Refunds"
    conn: Any
    context: AuthenticatedContext
    preview_id: str
    source: Any
    plan: dict
    digest: str
    link_hash: str | None

    @property
    def traveler_challenge(self):
        # 旅客確認仍綁定會話與資源授權，避免跨角色、跨會話沿用。
        return payload_hash(["TRAVELER", dict(self.context.actor), self.context.session_id,
                             self.digest, self.link_hash])

    def consume_nonce(self, repo, nonce, revision, expected_hash):
        record = repo.consume_nonce(nonce)
        if (not record or record["decision_id"] != self.preview_id
                or record["payload_hash"] != expected_hash or record["revision"] != revision):
            raise VersionConflictError("確認已失效")

    def merchant(self, step, body, nonce, key):
        """店長決定例外。沿用試算的 AFTERCARE_EXCEPTION，核准後仍須旅客同意。"""
        conn, context, preview_id = self.conn, self.context, self.preview_id
        source, plan, digest = self.source, self.plan, self.digest
        operation = "offline-review" if self.service.store else "refund-review"
        tenant, actor = context.tenant_id, context.actor["actor_id"]
        if not plan["decision"]:
            raise PermissionError
        repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=source)
        d = repo.get_decision_latest(tenant, preview_id)

        def show():
            return decisions.view(conn, d, plan["order"]["work_id"],
                                  lambda matched: decisions.content("AFTERCARE_EXCEPTION", plan, matched),
                                  bound(d, plan, digest), lambda: unchanged(conn, source, plan, digest), actor)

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
        saved = repo.get_idempotency(tenant, actor, operation, key)
        if saved:
            if saved["request_hash"] != request:
                raise VersionConflictError("同一請求識別內容不一致")
            return saved["result_ref"]
        shown = show()
        decisions.require_open(shown, body)
        option = next((o for o in d["options"] if o["option_id"] == body["option"]), None)
        if not option:
            raise InvalidApplicationRequest("沒有這個決策選項")
        self.consume_nonce(repo, nonce, d["revision"], digest)
        decided = dict(tenant_id=tenant, decision_id=preview_id, reviewed_revision=d["revision"],
                       selected_option_id=option["option_id"])
        try:
            if option["option_id"] == "APPROVE_EXCEPTION":
                now = clock(conn).isoformat()
                approval_repository.approve_decision(conn, **decided, approval_id=str(uuid4()),
                    approved_by=dict(context.actor),
                    verified_actor_ref="session:" + (context.session_id or actor),
                    approved_payload=plan, payload_hash=digest,
                    policy_version=plan["source"]["policy_version"], approved_at=now,
                    scope_manifest=[{"item_id": plan["source"]["item"]}], expires_at=plan["source"]["expires_at"])
                status = "WAITING_CONSENT"
            else:
                approval_repository.reject_decision(conn, **decided)
                repo.put_rejection_reason(tenant, preview_id, d["revision"], option["description"],
                                          dict(context.actor))
                status = "KEPT_ORIGINAL"
        except VersionConflict as exc:
            raise VersionConflictError("決策已過期或已處理") from exc
        # 寫入時也可能等候決策列的鎖。兩個選項都在寫入後再核對期限，逾期就整筆回滾。
        if decisions.expired(conn, d):
            raise VersionConflictError("決策已過期")
        result = dict(status=status, preview_id=preview_id)
        repo.put_idempotency(tenant, actor, operation, key, request, result)
        return result

    def traveler(self, step, body, nonce, key):
        conn, context, preview_id = self.conn, self.context, self.preview_id
        source, plan, digest = self.source, self.plan, self.digest
        operation = self.service.consent
        tenant, actor = context.tenant_id, context.actor["actor_id"]
        order, terms = plan["order"], plan["source"]
        if terms["subject"] != context.actor:
            raise PermissionError
        repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=source)
        saved = repo.get_idempotency(tenant, actor, operation, preview_id)
        binding = dict(id=preview_id, revision=order["revision"], payload_hash=digest)
        if saved:
            proof = saved.get("result_ref")
            if (not _matches_consent(proof, tenant, preview_id, plan, digest)
                    or proof["binding_hash"] != self.link_hash):
                raise PermissionError
            if step == "confirm" and saved["request_hash"] == payload_hash([body, nonce, key]):
                if proof["confirmation_nonce_id"] != nonce:
                    raise PermissionError
                return dict(preview_id=preview_id, status="ACCEPTED")
        if (saved and step != "summary") or clock(conn) >= datetime.fromisoformat(terms["expires_at"]):
            raise VersionConflictError("試算已失效或已同意")
        if plan["decision"] and not approved(conn, tenant, source, preview_id, plan, digest):
            raise VersionConflictError("仍待商家決定")
        if not unchanged(conn, source, plan, digest) or clock(conn) >= datetime.fromisoformat(terms["expires_at"]):
            raise VersionConflictError("訂單、原付款或政策已變更，須重新試算")
        if step in {"summary", "challenge"} and not body:
            result = dict(**binding, expires_at=terms["expires_at"], order_id=order["order_id"],
                          amount=terms["amount"], fee=terms["fee"], currency=order["currency"],
                          currency_scale_ref=order["scale"], route="original",
                          consent_status="ACCEPTED" if saved else "PENDING")
            if step == "challenge":
                result["nonce"] = repo.issue_nonce(tenant, preview_id, order["revision"], self.traveler_challenge)
            return result
        if (step != "confirm" or not nonce or not key.strip() or len(key) > 128
                or type(body.get("revision")) is not int or body != dict(binding, option="accept")):
            raise InvalidApplicationRequest("缺少完整確認")
        self.consume_nonce(repo, nonce, order["revision"], self.traveler_challenge)
        now = clock(conn)
        if now >= datetime.fromisoformat(terms["expires_at"]):
            raise VersionConflictError("試算已失效")
        proof = dict(_consent_target(tenant, preview_id, plan, digest), confirmation_nonce_id=nonce,
                     evidence_ref=str(uuid4()), issued_at=now.isoformat(), binding_hash=self.link_hash)
        repo.put_idempotency(tenant, actor, operation, preview_id, payload_hash([body, nonce, key]), proof)
        return dict(preview_id=preview_id, status="ACCEPTED")


@dataclass(frozen=True)
class RefundRoute:
    """受信目錄依據點、工作、原單及原付款選出原收款帳號與連接器。"""

    authority: Any
    provider: Any
    environment: str
    collector: str
    connector: str


class Refunds:
    """同一條試算、決策、旅客確認與查核路徑。來源只讀本地投影，付款 I/O 由 Aftercare 執行。"""

    def __init__(self, repository, threads, source, binding):
        if (not repository._actor_id or threads.environment not in {"PRODUCTION", "MOCK"}
                or not callable(source) or not callable(binding)):
            raise ValueError("缺少退款的據點、原付款來源或旅客身分")
        self.repository, self.threads, self.source, self.binding = repository, threads, source, binding
        self.store = None
        self.operation = "journey.refund"
        self.consent = "refund-consent"

    @classmethod
    def development(cls, repository, url, store):
        from .threads import ThreadRuntime
        if repository._actor_id != ACTOR:
            raise ValueError("隔離登入不符")

        def source(conn, tenant, work, order, payment):
            original = OriginalPayment(store, url)
            account = payment_account(tenant)
            return RefundRoute(original, original, "MOCK", account, account)

        service = cls(repository, ThreadRuntime(repository._connection_factory, lambda *_: False, "MOCK"),
                      source, lambda *_: None)
        service.store, service.operation, service.consent = store, "dev.journey.refund", "offline-refund"
        return service

    def authorize(self, conn, context, work, action):
        if self.store and (context.tenant_id != self.store["store"] or work != self.store["work"]):
            raise PermissionError
        if context.subject_kind == "TRAVELER":
            if (action not in {"challenge", "confirm"} or "traveler:refund:confirm" not in context.capabilities
                    or context.actor["actor_kind"] != "CUSTOMER" or "journeys:offline" in context.capabilities):
                raise PermissionError
            if self.store:
                if dict(context.actor) != TRAVELER:
                    raise PermissionError
                require_traveler(conn, self.store, work)
            elif not context.session_id:
                raise PermissionError
            return
        if action == "confirm":
            raise PermissionError
        require_store_session(conn, context, self.repository, self.threads.environment,
                              write=action != "read", manager=action == "decide", development=bool(self.store),
                              allow_viewer=action in {"read", "challenge"})
        if not self.store and (not callable(self.threads.authorize)
                               or self.threads.authorize(conn, context, work, "refund." + action) is not True):
            raise PermissionError

    def _route(self, conn, context, work, order, payment, action):
        from .threads import _production_account
        route = self.source(conn, context.tenant_id, work, order, payment)
        if (not isinstance(route, RefundRoute) or route.environment != self.threads.environment
                or not route.collector or not route.connector
                or not callable(getattr(route.authority, "permits", None))
                or not callable(getattr(route.authority, "current", None))
                or not callable(getattr(route.provider, "submit", None))
                or not callable(getattr(route.provider, "lookup", None))
                or not self.store and (isinstance(route.authority, OriginalPayment)
                                       or isinstance(route.provider, (OriginalPayment, OfflinePayment)))):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未指派可用的原收款來源")
        if route.environment == "PRODUCTION" and (
                not _production_account(route.provider)
                or getattr(route.provider.account, "tenant_id", None) != context.tenant_id
                or getattr(route.provider.account, "account_id", None) != route.connector):
            raise PermissionError
        self.threads.require_provider(conn, context, "refund." + action, route)
        return route

    def _check(self, conn, context, route, plan, *, lookup=False):
        order, source = plan["order"], plan["source"]
        payment = order["payment"]
        if (plan["operation"] != "REFUND" or source["operation"] != "REFUND" or plan["option"] != "FULL"
                or order["tenant_id"] != context.tenant_id or payment["environment"] != route.environment
                or source["tenant_id"] != context.tenant_id or source["order_id"] != order["order_id"]
                or source["route"] != payment or payment["collector"] != route.collector
                or source["connector"] != route.connector or source["account"] != route.collector
                or source["amount"] != payment["captured"]):
            raise PermissionError
        if self.store:
            if (order["case_id"] != self.store["case"] or source["policy_version"] != POLICY
                    or source["subject"] != TRAVELER):
                raise PermissionError
            return None
        if lookup:
            return None  # 已送出的操作只讀回原收款方結果，無須重新取得退款同意。
        if not conn.execute("""SELECT 1 FROM order_record
            WHERE tenant_id=%s AND case_id=%s AND id=%s AND revision=%s AND payment_status='CAPTURED'
            AND payment_collector_account=%s AND payment_external_transaction_id=%s
            AND payment_captured_amount_minor_units=%s AND payment_captured_currency=%s
            AND total_currency_scale_ref=%s""",
            (context.tenant_id, order["case_id"], order["order_id"], order["revision"], payment["collector"],
             payment["transaction"], str(payment["captured"]), order["currency"], order["scale"])).fetchone():
            raise PermissionError
        link = self.binding(conn, context, order["work_id"])
        thread, session = check_traveler_binding(
            conn, context, link, route.environment, work=order["work_id"], case=order["case_id"],
            principal=source["subject"], resource=order["order_id"], purposes={"REFUND"})
        # channel_session 不可變，必須連同渠道外部關單事件讀取。已送出的查核不經過此授權。
        active_channel_session(conn, thread, session, link.get("conversation"))
        self.threads.require_canary(conn, context, thread, session_id=session, case_id=order["case_id"])
        return payload_hash(link)

    def pending_decisions(self, conn, tenant):
        """以原試算找出待決定的項目。決策改版不可改變原工作與案件，逐筆檢視權由清單核對。"""
        store = self.store
        if store and tenant != store["store"]:
            raise PermissionError
        return conn.execute("""SELECT d.id::text,d.expires_at,p.work_id::text,p.case_id::text,
                                      p.preview_payload,p.payload_hash
            FROM (SELECT p.tenant_id,p.id,p.work_id,p.case_id,p.preview_payload,p.payload_hash """ + _PREVIEW + """
                AND p.expires_at>clock_timestamp() AND p.case_id=coalesce(%s::uuid,p.case_id)
                AND p.work_id=coalesce(%s::uuid,p.work_id) AND p.policy_version=coalesce(%s::text,p.policy_version)
            ) AS p
            JOIN work w ON (w.tenant_id,w.id,w.case_id)=(p.tenant_id,p.work_id,p.case_id)
            JOIN decision_request d ON (d.tenant_id,d.id)=(p.tenant_id,p.id)
            WHERE w.status NOT IN ('COMPLETED','FAILED','CANCELLED')
              AND d.status='PENDING' AND d.expires_at>clock_timestamp()""",
            (tenant, self.operation, store and store["case"], store and store["work"], POLICY if store else None)).fetchall()

    def preview(self, context, work, body, key):
        try:
            if set(body) != {"order_id", "payment_id"} or any(
                str(UUID(value)) != value for value in (work, body["order_id"], body["payment_id"])
            ):
                raise ValueError
        except (TypeError, AttributeError, ValueError) as exc:
            raise InvalidApplicationRequest("需要原工作、原訂單及原付款") from exc
        tenant, actor = context.tenant_id, context.actor["actor_id"]
        with self.repository.short_tx(tenant) as conn:
            approval_repository.lock_authority(conn, tenant)
            self.authorize(conn, context, work, "preview")
            _open(conn, tenant, work, self.store["case"] if self.store else None)
            binding, digest, prior = _request(conn, tenant, actor, self.operation, work, body, key)
            if prior:
                return prior
            route = self._route(conn, context, work, body["order_id"], body["payment_id"], "preview")
            try:
                result = Aftercare(route.authority, route.provider).preview(
                    conn, actor=actor, work_id=work, operation="REFUND", option="FULL", **body)
            except ValueError as exc:
                raise InvalidApplicationRequest("無可用的原路全退方案") from exc
            plan = result["plan"]
            self._check(conn, context, route, plan)
            if plan.get("replay_of"):
                raise VersionConflictError("請查核原退款")
            status = "WAITING_DECISION" if plan["decision"] else "WAITING_CONSENT"
            return _save(conn, binding, digest, dict(preview_id=result["id"], status=status,
                         amount=plan["source"]["amount"], currency=plan["order"]["currency"]))

    def _review(self, conn, context, preview_id, plan, digest, step):
        if payload_hash(plan) != digest:
            raise VersionConflictError("試算內容已變更")
        order = plan["order"]
        self.authorize(conn, context, order["work_id"], step)
        route = self._route(conn, context, order["work_id"], order["order_id"], order["payment"]["id"], step)
        link_hash = self._check(conn, context, route, plan)
        source = ReviewedContent(self.store) if self.store and context.subject_kind != "TRAVELER" else route.authority
        return route, _Review(self, conn, context, preview_id, source, plan, digest, link_hash)

    def for_order(self, conn, context, work, order_id):
        """只讀同案原單唯一候選，沿用確認時的授權和現況重算，不簽發 nonce。"""
        if self.store or context.subject_kind != "TRAVELER" or work["principal"] != context.actor:
            return None
        rows = conn.execute("SELECT p.id::text,p.preview_payload,p.payload_hash " + _PREVIEW + """
            AND p.case_id=%s AND p.order_id=%s AND p.expires_at>clock_timestamp()
            AND p.preview_payload#>>'{source,subject,actor_id}'=%s
            AND NOT EXISTS (SELECT FROM remedy_action a WHERE (a.tenant_id,a.preview_id)=(p.tenant_id,p.id))
            LIMIT 2""", (context.tenant_id, self.operation, work["case_id"], order_id, context.actor["actor_id"])).fetchall()
        if len(rows) != 1:
            return None
        preview_id, plan, digest = rows[0]
        if plan["order"]["order_id"] != order_id or plan["order"]["case_id"] != work["case_id"]:
            return None
        try:
            _, review = self._review(conn, context, preview_id, plan, digest, "challenge")
            return review.traveler("summary", {}, None, "")
        except (PermissionError, VersionConflictError):
            return None
        except _HttpError as exc:
            if exc.status != 422:
                raise
            return None

    def __call__(self, context, preview_id, step, body, nonce, key):
        if step not in {"challenge", "confirm", "decide"}:
            raise InvalidApplicationRequest("未知的退款動作")
        tenant = context.tenant_id
        tx = self.repository.short_tx if context.subject_kind == "TRAVELER" else decisions.member_tx
        with tx(tenant) if context.subject_kind == "TRAVELER" else tx(self.repository, tenant) as conn:
            approval_repository.lock_authority(conn, tenant)
            if context.subject_kind != "TRAVELER":
                decisions.require_member(conn, tenant, context.actor["actor_id"])
            row = conn.execute("SELECT p.preview_payload,p.payload_hash " + _PREVIEW + " AND p.id::text=%s",
                               (tenant, self.operation, preview_id)).fetchone()
            if not row:
                raise WorkNotFoundError("無此試算")
            plan, digest = row
            route, review = self._review(conn, context, preview_id, plan, digest, step)
            customer = context.subject_kind == "TRAVELER"
            result = (review.traveler if customer else review.merchant)(step, body, nonce, key)
            # 可能剛等候訂單或決策鎖。復核登入與資源授權，失效會連同 nonce 一起回滾。
            self.authorize(conn, context, plan["order"]["work_id"], step)
            if self._check(conn, context, route, plan) != review.link_hash:
                raise PermissionError
            return result

    def _pending(self, conn, tenant, *, lookup_task=None):
        return conn.execute("""SELECT p.id::text,i.response_snapshot,a.id::text,p.preview_payload
                FROM remedy_preview p
                JOIN idempotency_key_record i ON i.tenant_id=p.tenant_id AND i.idempotency_key=p.id::text
                LEFT JOIN remedy_action a ON a.tenant_id=p.tenant_id AND a.preview_id=p.id
                WHERE p.tenant_id=%s AND p.preview_payload->>'operation'='REFUND'
                AND i.actor_id::text=p.preview_payload#>>'{source,subject,actor_id}' AND i.operation=%s
                AND (%s::uuid IS NULL OR (a.root_task_id=%s AND a.id=a.root_task_id
                    AND a.action_type='REFUND' AND a.work_id::text=p.preview_payload#>>'{order,work_id}'
                    AND EXISTS (SELECT FROM refund r JOIN execution_attempt e
                        ON (e.tenant_id,e.task_id)=(r.tenant_id,r.id)
                        JOIN execution_task t ON (t.tenant_id,t.id,t.work_id,t.business_key)=
                            (a.tenant_id,a.root_task_id,a.work_id,a.business_key)
                        WHERE (r.tenant_id,r.id,r.remedy_action_id,r.business_key)=(a.tenant_id,a.id,a.id,a.business_key)
                          AND r.operation='refund' AND r.payment_id::text=p.preview_payload#>>'{order,payment,id}'
                          AND t.operation='aftercare.refund' AND t.request_hash=a.authorization_ref->>'hash'
                          AND e.attempt_kind='DISPATCH' AND e.request_hash=t.request_hash)))
                AND ((a.id IS NULL AND p.expires_at>clock_timestamp())
                  OR a.state IN ('SUBMITTED','PENDING','UNKNOWN')) ORDER BY a.id IS NULL,p.id""",
                (tenant, "authorization." + self.consent, lookup_task, lookup_task)).fetchall()

    def prepare_lookup(self, conn, context, task, *, guard):
        """限已建立原路退款責任且仍在途的操作。未派出的試算不能從此處送出。"""
        snapshot = task["request_snapshot"]
        if (snapshot.get("id"), snapshot.get("key"), snapshot.get("hash")) != (
                task["id"], task["business_key"], task["request_hash"]):
            raise PermissionError
        rows = self._pending(conn, context.tenant_id, lookup_task=task["id"])
        if len(rows) != 1 or rows[0][2] != task["id"] or rows[0][3]["order"]["work_id"] != task["work_id"]:
            raise PermissionError
        _, proof, action, plan = rows[0]
        service = _Dispatch(self, context, proof, plan)
        service._check_lookup(conn, snapshot, None, task["status"])
        service.lookup_guard = guard
        return partial(service.lookup, action)

    def consume(self, tenant, *, context=None):
        """從同店持久化收據重建待派送與待查核清單。每筆操作自有交易，並在交易外執行。"""
        if self.store:
            if tenant != self.store["store"]:
                raise PermissionError
            context = AuthenticatedContext(tenant, EMPLOYEE, "MERCHANT_USER",
                frozenset({"workbench:read", "workbench:write", "journeys:offline"}))
        if not context or context.tenant_id != tenant:
            raise PermissionError
        with self.repository.short_tx(tenant) as conn:
            # 隔離環境共用合成店員。改為唯讀後，排程沒有可執行的退款，亦不可載入待派送資料。
            if self.store and decisions.store_roles(conn, tenant, ACTOR) == {"VIEWER"}:
                return 0
            require_store_session(conn, context, self.repository, self.threads.environment, development=bool(self.store))
            rows = self._pending(conn, tenant)
        processed = 0
        blocked = None
        for pid, proof, action, plan in rows:
            with self.repository._connection_factory() as conn:
                service = _Dispatch(self, context, proof, plan)
                try:
                    if action:
                        service.reconcile(conn, tenant_id=tenant, action=action)
                    else:
                        try:
                            service.execute(conn, tenant_id=tenant, actor=plan["actor"], preview=pid)
                        except _Withdrawn:
                            continue
                except (PermissionError, _HttpError, ValueError, AuthorizationError,
                        VersionConflict, InsufficientRefundBalance, RefundRouteMismatch, IdempotencyConflict) as exc:
                    # 各案有自己的短交易與原收款授權。單案撤權、來源暫停或試算／租約衝突不能讓同店其他退款永遠等不到查核。
                    if blocked is None:
                        blocked = exc
                    continue
                processed += 1
        if blocked is not None:
            raise blocked
        return processed


class _Withdrawn(PermissionError):
    """先前的同意已不再適用，未送出的試算不得派送。"""


class _Dispatch(Aftercare):
    """沿用 Aftercare 的原鍵、原路、額度保留、授權與查核。只接入本入口的同意及當前據點。"""

    def __init__(self, refunds, context, proof, plan):
        super().__init__(self, None)
        self.refunds, self.context, self.proof, self.plan = refunds, context, proof, plan
        self.lookup_guard = None

    def lookup(self, action):
        with self.refunds.repository._connection_factory() as conn:
            return self.reconcile(conn, tenant_id=self.context.tenant_id, action=action)

    def _transaction(self, conn, tenant_id):
        if tenant_id != self.context.tenant_id:
            raise PermissionError
        return full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=self.refunds.repository._actor_id)

    def _prepare(self, conn, action):
        order = self.plan["order"]
        self.refunds.authorize(conn, self.context, order["work_id"], action)
        self.route = self.refunds._route(conn, self.context, order["work_id"], order["order_id"],
                                         order["payment"]["id"], action)
        self.provider = self.route.provider

    def _claim(self, conn, actor, preview):
        digest = payload_hash(self.plan)
        if not _matches_consent(self.proof, self.context.tenant_id, preview, self.plan, digest):
            raise _Withdrawn
        self._prepare(conn, "dispatch")
        if self.plan["decision"] and not approved(conn, self.context.tenant_id, self.route.authority,
                                                   preview, self.plan, digest):
            raise _Withdrawn
        result = super()._claim(conn, actor, preview)
        if not isinstance(result, dict):
            # 等待訂單、授權及預算鎖後，送出前最後一次核對身分及原付款。拒絕即整筆回滾。
            command, _ = result
            self._prepare(conn, "dispatch")
            current = self.refunds._check(conn, self.context, self.route, command["plan"])
            if (current != self.proof.get("binding_hash") or command["hash"] != digest
                    or self.plan["decision"] and not approved(conn, self.context.tenant_id, self.route.authority,
                                                              preview, self.plan, digest)):
                raise _Withdrawn
        return result

    def _check_lookup(self, conn, command, state, task_status):
        if (command["operation"] != "REFUND" or command["plan"] != self.plan
                or command["hash"] != payload_hash(self.plan)
                or command["key"] != operation_key(self.plan["order"], "REFUND", self.plan["source"])):
            raise PermissionError
        original = self.provider
        self._prepare(conn, "lookup")
        self.refunds._check(conn, self.context, self.route, command["plan"], lookup=True)
        if self.lookup_guard:
            if self.provider is not original:
                raise PermissionError
            self.lookup_guard(conn)

    def permits(self, conn, actor, purpose, resource):
        return self.route.authority.permits(conn, actor, purpose, resource)

    def current(self, conn, actor, order, operation, option):
        return self.route.authority.current(conn, actor, order, operation, option)

    def consent_ref(self, conn, actor, digest):
        if (actor != self.plan["actor"] or not isinstance(self.proof, dict)
                or self.proof.get("target_hash") != digest or not self.proof.get("evidence_ref")):
            raise PermissionError
        return self.proof["evidence_ref"]

    def confirmation(self, tenant, evidence_ref):
        if (isinstance(self.proof, dict) and tenant == self.context.tenant_id == self.proof.get("tenant_id")
                and evidence_ref and evidence_ref == self.proof.get("evidence_ref")):
            return self.proof
