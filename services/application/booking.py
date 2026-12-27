"""旅客確認、商家逐筆決策與派送各自重讀同一份不可變報價。"""
from datetime import datetime, timezone
from uuid import uuid4

from db.repository import approval_repository, db, full_v1
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.authorization.temporal import is_at_or_before
from services.fulfillment.booking_authority import booking_demand_is_current, lock_booking_owner
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.service import FulfillmentService, _booking_snapshot
from services.workbench.errors import WorkNotFoundError, VersionConflictError
from . import decisions
from .http import InvalidApplicationRequest
from .offers import offers
from .reservation_source import ReservationSource
from .receipts import Delivery
from .runtime import ACTOR, CUSTOMER, require_traveler

EMPLOYEE = dict(actor_kind="EMPLOYEE", actor_id=ACTOR)
TRAVELER = dict(actor_kind="CUSTOMER", actor_id=CUSTOMER)
VERIFIED = "session:" + ACTOR
# 旅客同意後建立商家決策的選項與說明。店長看說明作決定，送出的是識別，兩者須成對核對。
OPTIONS = [dict(option_id="approve", description="核准這份訂位")]


class BookingAuthority:
    def __init__(self, conn, store, work, merchant=False):
        """merchant 供商家查看與決定。內容取自旅客同意的那一版報價，不取自報價目前的版本。

        旅客身分已撤回或報價已換版時仍要說得出原因，因此改由 consented() 核對，不在這裡中止。
        """
        self.conn, self.store = conn, store
        self.tenant = tenant = store["store"]
        self.repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=self)
        self.service = AuthorizationService(self.repo)
        row = conn.execute("""SELECT d.id::text FROM decision_request d JOIN work w
            ON (w.tenant_id,w.id)=(d.tenant_id,d.work_id) WHERE d.tenant_id=%s AND w.id::text=%s
            AND w.case_id=%s AND w.work_type='BOOKING' AND d.decision_type='BOOKING_QUOTE_APPROVAL'
            AND d.revision=1 ORDER BY d.created_at DESC LIMIT 1""", (tenant, work, store["case"])).fetchone()
        if not row:
            raise WorkNotFoundError("無此接單報價")
        self.decision = self.repo.get_decision_latest(tenant, row[0])
        saved = self.repo.get_idempotency(tenant, row[0], "offline-consent", "1")
        self.confirmed = saved["result_ref"] if saved else None
        self.target = None
        if merchant and not self.confirmed:
            return  # 旅客尚未同意，沒有內容可以給商家決定，由 review() 說明。
        self.shown = self.accepted() if merchant else self.decision
        display = self.shown.get("display_payload")
        try:
            self.target = _booking_snapshot(display, row[0])
        except (KeyError, TypeError) as exc:
            raise VersionConflictError("報價內容無法核對，須重新報價") from exc
        if (self.target["subject"] != TRAVELER or self.target["work_id"] != ref(tenant, work)
                or self.target["case_id"] != store["case"] or payload_hash(display) != self.shown["payload_hash"]):
            raise PermissionError
        if not merchant:
            require_traveler(conn, store, work)
        if self.confirmed:
            self.target["required_consent_refs"] = [ref(tenant, self.confirmed["consent"])]

    def accepted(self):
        """旅客按下同意時看到的那一版報價。版本與雜湊以當時的確認紀錄為準，對不上就沒有可信的內容可以顯示。"""
        seen = self.repo.peek_nonce(self.confirmed["evidence"]["confirmation_nonce_id"])
        quote = seen and seen["decision_id"] == self.decision["id"] and self.repo.get_decision_revision(
            self.tenant, seen["decision_id"], seen["revision"])
        if not quote or not (seen["payload_hash"] == quote["payload_hash"] == payload_hash(quote.get("display_payload"))):
            raise VersionConflictError("旅客同意的報價無法核對，須重新報價")
        return quote

    def current(self, tenant, work_id, root_business_key):
        if (tenant == self.tenant and self.target["work_id"] == ref(tenant, work_id)
                and self.target["root_business_key"] == root_business_key):
            return self.target

    def confirmation(self, tenant, evidence_ref):
        if tenant == self.tenant and self.confirmed and self.confirmed["evidence"]["evidence_ref"] == evidence_ref:
            return self.confirmed["evidence"]

    def permits(self, tenant, actor, action, verified_ref, resource_id):
        if tenant != self.tenant or not self.confirmed:
            return False
        if action == "execute":
            return actor == TRAVELER and resource_id == self.target["work_id"]["id"]
        return (action in {"approve_decision", "retain_approval"} and actor == EMPLOYEE
                and resource_id == self.confirmed["merchant_decision"] and verified_ref == VERIFIED
                and decisions.is_manager(self.conn, tenant, ACTOR))

    def bound(self, d):
        """商家決策仍是旅客同意的這份報價。版本取自目前的決策，同內容的新版可以決定，任何一項不同就不行。"""
        p = self.target
        return (d["decision_type"] == "BOOKING_APPROVAL" and d["work_id"] == p["work_id"]
                and d["target_revision"] == p["target_revision"] and d["payload_hash"] == payload_hash(p)
                and d.get("display_payload") == p and d["requested_role"] == "EMPLOYEE" and d["options"] == OPTIONS
                and is_at_or_before(d["expires_at"], p["expires_at"]))

    def consented(self):
        """旅客身分仍有效，同意的仍是目前這一版報價。同意紀錄與執行授權簽發時用同一個核對。"""
        quote, now = self.decision, self.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        if quote["status"] != "PENDING" or quote["revision"] != self.shown["revision"]:
            return False
        try:
            require_traveler(self.conn, self.store, self.target["work_id"]["id"])
            self.repo._consent(self.target, ref(self.tenant, self.target["case_id"]), now)
        except (AuthorizationError, PermissionError):
            return False
        return True

    def unchanged(self):
        """旅客同意仍有效，報價仍屬於目前的需求與負責人，工作仍在等這個決定。決策是否屬於這份報價另由 bound 核對。"""
        p = self.target
        if not self.consented():
            return False
        try:
            lock_booking_owner(self.conn, self.tenant, p["case_id"], p.get("owner_revision"), p.get("demand_revision"))
        except WorkPhaseMismatchError:
            return False
        return bool(self.conn.execute("SELECT 1 FROM work WHERE tenant_id=%s AND id=%s AND status='WAITING_DECISION'",
                                      (self.tenant, p["work_id"]["id"])).fetchone())

    def review(self):
        """目前的商家決策，以及畫面內容與實際狀態。開啟與送出用同一個判定。"""
        if not self.confirmed:
            raise VersionConflictError("仍待旅客確認")
        d = self.repo.get_decision_latest(self.tenant, self.confirmed["merchant_decision"])
        shown = decisions.view(self.conn, d, self.target["work_id"]["id"],
                               lambda matched: decisions.content("BOOKING_APPROVAL", self.target, matched),
                               self.bound(d), self.unchanged, ACTOR)
        return d, dict(shown, quote_id=self.target["quote_id"], quote=self.target["quote"])

    def challenge(self, customer):
        if not customer:
            # 商家要看得到為什麼不能再決定，因此不能決定時回傳目前狀態而不是錯誤。沒有 nonce 就不能送出。
            d, shown = self.review()
            if shown["status"] == "PENDING" and shown["can_decide"]:
                shown["nonce"] = self.repo.issue_nonce(self.tenant, d["id"], d["revision"], d["payload_hash"])
            return shown
        d, quote = self.decision, self.target["quote"]
        if self.confirmed:
            raise VersionConflictError("已收到旅客同意")
        if d["status"] != "PENDING":
            raise VersionConflictError("決策已處理")
        public = {k: quote[k] for k in ("product_id", "kind", "party_size", "units", "unit_price_minor_units",
                                       "total_amount_minor_units", "currency", "currency_scale_ref", "expires_at")}
        terms = {k: v for k, v in quote["terms"].items() if k != "payment"}
        nonce = self.repo.issue_nonce(self.tenant, d["id"], d["revision"], d["payload_hash"])
        return dict(id=d["id"], revision=d["revision"], payload_hash=d["payload_hash"],
                    quote_id=self.target["quote_id"], nonce=nonce,
                    quote=dict(public, terms=terms, payment_route=quote["terms"]["payment"]["route"]),
                    expires_at=d["expires_at"], work_id=self.target["work_id"]["id"])

    def confirm(self, nonce, now):
        d, p = self.decision, self.target
        record = self.repo.consume_nonce(nonce)
        if (self.confirmed or not record or record["decision_id"] != d["id"] or d["status"] != "PENDING"
                or record["payload_hash"] != d["payload_hash"] or record["revision"] != d["revision"]):
            raise VersionConflictError("確認已失效")
        if not booking_demand_is_current(self.conn, self.tenant, p):
            raise VersionConflictError("需求已變更，須重新報價")
        evidence = dict(tenant_id=self.tenant, case_id=ref(self.tenant, p["case_id"]), subject=TRAVELER,
            target_type=p["target_type"], target_id=p["quote_id"], target_revision=p["target_revision"],
            target_hash=d["display_payload"]["confirmation_target_hash"], purpose=p["purpose"],
            confirmation_nonce_id=nonce, evidence_ref=str(uuid4()), issued_at=now, expires_at=p["expires_at"],
            method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT")
        self.confirmed = dict(evidence=evidence)
        consent = self.service.record_customer_consent(tenant_id=self.tenant, evidence_ref=evidence["evidence_ref"])
        p["required_consent_refs"] = [ref(self.tenant, consent["id"])]
        decision, _ = self.service.create_decision(
            tenant_id=self.tenant, work_id=p["work_id"], decision_type="BOOKING_APPROVAL",
            options=OPTIONS, display_payload=p,
            target_revision=p["target_revision"], expires_at=p["expires_at"], requested_role="EMPLOYEE", created_at=now)
        self.confirmed.update(consent=consent["id"], merchant_decision=decision["id"])
        self.repo.put_idempotency(self.tenant, d["id"], "offline-consent", "1", d["payload_hash"], self.confirmed)
        return dict(status="WAITING_DECISION", work_id=p["work_id"]["id"], decision_id=decision["id"])

    def approve(self, d, nonce, key, now, url):
        """d 是同一交易與鎖內核對過的商家決策。旅客報價的版本另由 self.decision 提供，兩者各自改版。"""
        p = self.target
        approval = self.service.approve_decision(
            tenant_id=self.tenant, decision_id=d["id"], expected_revision=d["revision"],
            selected_option_id="approve", nonce_id=nonce, approved_by=EMPLOYEE, verified_actor_ref=VERIFIED,
            scope_manifest=p["manifest_items"], approved_at=now, idempotency_key=key)
        result = fulfillment(url, self.store, p).approve_consent(
            self.conn, tenant_id=self.tenant, work_id=p["work_id"]["id"], decision_id=self.decision["id"],
            expected_revision=self.decision["revision"], selected_option_id="approve", approved_by=TRAVELER,
            verified_actor_ref=self.confirmed["evidence"]["evidence_ref"], merchant_approval_id=approval["id"],
            scope_manifest=[{"item_id": "booking", "operation": "booking.create"}], approved_at=now, now=now)
        # 寫入時也可能等候決策列的鎖。寫入後再核對期限，逾期就整筆回滾。
        if decisions.expired(self.conn, d):
            raise VersionConflictError("決策已過期")
        return dict(status=result["work"]["status"], work_id=result["work"]["id"], task_id=result["task"]["id"])


def fulfillment(url, store, target, payment_provider=None):
    quote = target["quote"]
    instant = datetime.fromisoformat(quote["price_source"]["observed_at"])
    catalog, _, _ = offers(store, instant, quote["currency"])
    return FulfillmentService(
        ReservationSource(url, store, quote, target["root_business_key"]), catalog=catalog,
        authority_factory=lambda conn, tenant: BookingAuthority(conn, store, target["work_id"]["id"]),
        payment_provider=payment_provider, delivery=Delivery(store),
        worker_connection_factory=lambda: db.connect(url), worker_actor_id=ACTOR)


def command(repository, url, store, context, work, action, body, nonce, key):
    tenant = context.tenant_id
    customer = context.subject_kind == "TRAVELER"
    if tenant != store["store"] or context.actor != (TRAVELER if customer else EMPLOYEE):
        raise PermissionError
    with decisions.membership_enforced(), repository.short_tx(tenant) as conn:
        approval_repository.lock_authority(conn, tenant)
        if not customer:
            decisions.require_member(conn, tenant, ACTOR)
        package = conn.execute("""SELECT e.payload->>'decision' FROM work_event e JOIN work w
            ON (w.tenant_id,w.id)=(e.tenant_id,e.work_id) WHERE w.tenant_id=%s AND w.case_id=%s
            AND w.id::text=%s AND e.event_type='AgencyQuoteIssued' ORDER BY e.sequence DESC LIMIT 1""",
            (tenant, store["case"], work)).fetchone()
        if package:
            from .package_consent import PackageConsent
            if not customer:
                raise PermissionError
            auth = PackageConsent(conn, store, work, package[0])
        else:
            auth = BookingAuthority(conn, store, work, merchant=not customer)
        if action == "challenge":
            if body:
                raise InvalidApplicationRequest("確認請求不接受額外欄位")
            return auth.challenge(customer)
        if not nonce or not key.strip() or len(key) > 128 or set(body) != {"id", "revision", "payload_hash", "option"}:
            raise InvalidApplicationRequest("缺少決策識別、版本、確認或冪等鍵")
        actor = context.actor["actor_id"]
        digest = payload_hash(dict(work=work, body=body, nonce=nonce))
        saved = auth.repo.get_idempotency(tenant, actor, "offline-review", key)
        if saved:
            if saved["request_hash"] != digest:
                raise VersionConflictError("同一請求識別內容不一致")
            return saved["result_ref"]
        if customer:
            d = auth.decision
        else:
            d, shown = auth.review()
            decisions.require_open(shown, body)
        if (type(body["revision"]) is not int or body != dict(id=d["id"], revision=d["revision"],
                payload_hash=d["payload_hash"], option="accept" if customer else "approve")):
            raise VersionConflictError("決策內容已改變")
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        result = auth.confirm(nonce, now) if customer else auth.approve(d, nonce, key, now, url)
        auth.repo.put_idempotency(tenant, actor, "offline-review", key, digest, result)
        return result


def dispatch(url, store):
    tenant = store["store"]
    with db.connect(url) as conn, full_v1.store_transaction(conn, tenant_id=tenant, actor_id=ACTOR):
        tasks = conn.execute("""SELECT t.id::text,t.status,t.request_snapshot FROM execution_task t
            JOIN work w ON (w.tenant_id,w.id)=(t.tenant_id,t.work_id)
            WHERE t.tenant_id=%s AND w.case_id=%s AND t.operation='booking.create'
            AND t.parent_task_id IS NULL AND t.status IN ('NEW','EXECUTING','WAITING','UNKNOWN')
            AND (t.lease_until IS NULL OR t.lease_until<=clock_timestamp())
            AND (t.next_run_at IS NULL OR t.next_run_at<=clock_timestamp()) ORDER BY t.id""",
            (tenant, store["case"])).fetchall()
    for task, status, snapshot in tasks:
        service = fulfillment(url, store, snapshot)
        run = service.dispatch_booking if status == "NEW" else service.reconcile_booking
        run(None, tenant_id=tenant, task_id=task, holder="offline-booking", now=datetime.now(timezone.utc).isoformat())
    return len(tasks)
