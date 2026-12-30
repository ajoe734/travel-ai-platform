"""旅客確認、商家逐筆決策與派送各自重讀同一份不可變報價。"""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from connectors.errors import CapabilityUnavailableError
from db.repository import approval_repository, conversation_repository, work_repository
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.policy import Authority, target_hash
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from services.authorization.temporal import is_at_or_before, parse_timestamp
from services.fulfillment.booking_authority import booking_demand_is_current, lock_booking_owner
from services.fulfillment import payment
from services.fulfillment.errors import TaskLeaseContendedError, WorkPhaseMismatchError
from services.fulfillment.quote_availability import Source, Unavailable
from services.fulfillment.service import FulfillmentService, _booking_snapshot, _require_booking_root, booking_account
from services.workbench.errors import WorkNotFoundError, VersionConflictError
from . import decisions, journey
from .http import (
    InvalidApplicationRequest, _HttpError, active_channel_session, check_traveler_binding, require_store_session,
)
from .offers import BookingRoute, offers, public_quote, refresh
from .package_consent import PackageConsent


# 旅客同意後建立商家決策的選項與說明。店長看說明作決定，送出的是識別，兩者須成對核對。
OPTIONS = [dict(option_id="approve", description="核准這份訂位")]


class BookingQuote(Authority):
    """旅客查回與命令共用同一份已核對的報價及訂單，查回不取得同意或執行權。"""

    def __init__(self, conn, context, work, *, store=None, merchant_review=False):
        self.conn, self.context = conn, context
        self.confirmed: dict | None = None
        self.tenant = tenant = context.tenant_id
        self.repo = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=self)
        rows = conn.execute("""SELECT d.id::text,w.case_id::text,w.principal,w.revision,
            o.id::text,q.id::text,q.content FROM decision_request d
            JOIN work w ON (w.tenant_id,w.id)=(d.tenant_id,d.work_id)
            JOIN work_context x ON (x.tenant_id,x.work_id)=(w.tenant_id,w.id) AND x.ref_kind='ORDER'
            JOIN order_record o ON (o.tenant_id,o.id)=(x.target_tenant_id,x.target_id)
                AND (o.tenant_id,o.case_id)=(w.tenant_id,w.case_id)
            JOIN work_context y ON (y.tenant_id,y.work_id)=(w.tenant_id,w.id) AND y.ref_kind='QUOTE'
            JOIN quote_snapshot q ON (q.tenant_id,q.id)=(y.target_tenant_id,y.target_id)
                AND (q.tenant_id,q.case_id,q.id)=(o.tenant_id,o.case_id,o.quote_id)
            WHERE d.tenant_id=%s AND w.id=%s AND w.work_type='BOOKING'
                AND (o.total_currency,o.total_currency_scale_ref,o.total_amount_minor_units)
                   =(q.total_currency,q.total_currency_scale_ref,q.total_amount_minor_units)
                AND NOT EXISTS (SELECT 1 FROM work_context z
                    WHERE (z.tenant_id,z.work_id)=(w.tenant_id,w.id) AND z.ref_kind IN ('ORDER','QUOTE')
                    GROUP BY z.ref_kind HAVING count(*)>1)
                AND d.decision_type='BOOKING_QUOTE_APPROVAL' AND d.revision=1
            ORDER BY d.created_at DESC LIMIT 2""", (tenant, work)).fetchall()
        if not rows:
            raise WorkNotFoundError("無此接單報價")
        if len(rows) != 1:
            raise PermissionError
        self._decision_id, case, subject, self.revision, order, quote, quote_content = rows[0]
        if store:
            from .runtime import TRAVELER
            if case != store["case"] or subject != TRAVELER:
                raise PermissionError
        elif context.subject_kind == "TRAVELER" and subject != dict(context.actor):
            raise WorkNotFoundError("無此接單報價")
        self.decision = self.repo.get_decision_latest(tenant, self._decision_id)
        if not self.decision:
            raise WorkNotFoundError("無此接單報價")
        self.shown = self.decision
        self.target = None
        self._quote_row = (work, case, subject, order, quote, quote_content)
        if not merchant_review:
            self._bind_target(self.decision)

    def _bind_target(self, shown):
        work, case, subject, order, quote, quote_content = self._quote_row
        self.shown = shown
        display = shown.get("display_payload")
        try:
            target = _booking_snapshot(display, self._decision_id)
        except (KeyError, TypeError) as exc:
            raise VersionConflictError("報價內容無法核對，須重新報價") from exc
        if (target["subject"] != subject or subject.get("actor_kind") != "CUSTOMER"
                or target["work_id"] != ref(self.tenant, work)
                or target["case_id"] != case or target["order_id"] != order
                or target["quote_id"] != quote
                or shown["decision_type"] != "BOOKING_QUOTE_APPROVAL"
                or shown["requested_role"] != "CUSTOMER"
                or shown["target_revision"] != target["target_revision"]
                or target_hash(target) != display["confirmation_target_hash"]
                or (shown["revision"] == self.decision["revision"] and target["quote"] != quote_content)
                or payload_hash(display) != shown["payload_hash"]):
            raise PermissionError
        self.target = target

    def confirmed_version(self, nonce):
        proof, d = self.repo.peek_nonce(nonce), self.decision
        return bool(proof and proof["consumed"] and proof["tenant_id"] == self.tenant
                    and proof["decision_id"] == d["id"] and proof["revision"] == d["revision"]
                    and proof["payload_hash"] == d["payload_hash"])

    def consent_record(self):
        d, p = self.decision, self.target
        accepted = self.conn.execute("""SELECT id::text,confirmation_nonce_id,evidence_ref FROM customer_consent
            WHERE tenant_id=%s AND case_id=%s AND subject=%s AND target_type=%s AND target_id=%s
                AND target_revision=%s AND target_hash=%s AND purpose=%s AND expires_at=%s LIMIT 2""",
            (self.tenant, p["case_id"], Jsonb(p["subject"]), p["target_type"], p["quote_id"],
             p["target_revision"], d["display_payload"]["confirmation_target_hash"], p["purpose"],
             p["expires_at"])).fetchall()
        if len(accepted) > 1 or (p["required_consent_refs"]
                and p["required_consent_refs"] != [ref(self.tenant, row[0]) for row in accepted]):
            raise VersionConflictError("同意紀錄與報價不符")
        if not accepted:
            return None
        key, nonce, evidence = accepted[0]
        if not self.confirmed_version(nonce):
            raise VersionConflictError("旅客確認版本已失效")
        if self.confirmed:
            saved = self.confirmed["evidence"]
            if (nonce, evidence) != (saved["confirmation_nonce_id"], saved["evidence_ref"]):
                raise VersionConflictError("旅客確認證據不符")
        return key

    def summary(self, *, unchanged=None):
        d, p = self.decision, self.target
        accepted = self.consent_record()
        deadline = min((d["expires_at"], p["expires_at"], p["quote"]["expires_at"]), key=parse_timestamp)
        if accepted:
            status = "ACCEPTED"
        else:
            # 開啟確認時先等案件鎖，再以資料庫時鐘核對最早期限。唯讀查回不取鎖。
            pending = (d["status"] == "PENDING" and self.revision + 1 == p["work_revision"]
                       and (unchanged is None or unchanged()))
            if decisions.expired(self.conn, dict(expires_at=deadline)):
                status = "EXPIRED"
            else:
                status = "PENDING" if pending else "UNAVAILABLE"
        return dict(quote_id=p["quote_id"], quote=public_quote(self.tenant, p["quote"]), expires_at=deadline,
                    consent_status=status)


class BookingAuthority(BookingQuote):
    def __init__(self, conn, booking, context, work, *, merchant_review=False):
        """merchant_review 供商家查看與決定。內容取自旅客同意的那一版報價，不取自報價目前的版本。

        旅客身分已撤回或報價已換版時仍要說得出原因，因此改由 consented() 核對，不在這裡中止。
        """
        super().__init__(conn, context, work, store=booking.store, merchant_review=merchant_review)
        self.booking = booking
        self.service = AuthorizationService(self.repo)
        tenant = self.tenant
        self.operation = booking.consent
        saved = self.repo.get_idempotency(tenant, self._decision_id, self.operation, "1")
        self.confirmed = saved["result_ref"] if saved else None
        self.binding: dict | None = None
        if merchant_review:
            if context.subject_kind == "MERCHANT_USER" and not self.confirmed:
                return  # 旅客尚未同意，沒有內容可以給商家決定，由 review() 說明。
            shown = self.accepted() if context.subject_kind == "MERCHANT_USER" else self.decision
            self._bind_target(shown)
        if booking.store and (not merchant_review or context.subject_kind != "MERCHANT_USER"):
            from .runtime import require_traveler
            require_traveler(conn, booking.store, work)
        if self.confirmed:
            if saved["request_hash"] != self.shown["payload_hash"]:
                raise VersionConflictError("旅客確認標的已改變")
            self.target["required_consent_refs"] = [ref(tenant, self.confirmed["consent"])]

    def accepted(self):
        """旅客按下同意時看到的那一版報價。版本與雜湊以當時的確認紀錄為準，對不上就沒有可信的內容可以顯示。"""
        seen = self.repo.peek_nonce(self.confirmed["evidence"]["confirmation_nonce_id"])
        quote = seen and seen["decision_id"] == self.decision["id"] and self.repo.get_decision_revision(
            self.tenant, seen["decision_id"], seen["revision"])
        if not quote or not (seen["payload_hash"] == quote["payload_hash"] == payload_hash(quote.get("display_payload"))):
            raise VersionConflictError("旅客同意的報價無法核對，須重新報價")
        return quote

    def check_subject(self, action):
        if self.booking.store:
            from .runtime import require_traveler
            require_traveler(self.conn, self.booking.store, self.target["work_id"]["id"])
            return
        p = self.target
        work = p["work_id"]["id"]
        if self.context.subject_kind == "TRAVELER":
            self.binding = self.booking.binding(self.conn, self.context, work)
        elif self.confirmed:
            self.binding = self.confirmed["binding"]
            if not isinstance(self.binding, dict):
                raise PermissionError
            # 商家批准同一筆同意後，原服務只將 WAITING_DECISION 推進一版為 RUNNING。
            if self.binding["work_revision"] != p["work_revision"] - 1:
                raise PermissionError
            if self.revision == p["work_revision"]:
                self.binding = dict(self.binding, work_revision=self.revision)
        if not self.binding:
            raise PermissionError
        self.booking.link(self.conn, self.context, self.binding, action, work, p["case_id"],
                          p["subject"], p["order_id"])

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
            return actor == self.target["subject"] and resource_id == self.target["work_id"]["id"]
        if (action not in {"approve_decision", "retain_approval"} or self.context.subject_kind != "MERCHANT_USER"
                or actor != self.context.actor or resource_id != self.confirmed["merchant_decision"]):
            return False
        if action == "approve_decision" and verified_ref != self.booking.verified(self.context):
            return False
        # retain_approval 的 verified_ref 由授權服務從原批准及 verified 紀錄讀取。
        return (bool(verified_ref) and verified_ref.startswith("session:")
                and decisions.is_manager(self.conn, tenant, actor["actor_id"]))

    def bound(self, d):
        """商家決策仍是旅客同意的這份報價。版本取自目前的決策，同內容的新版可以決定，任何一項不同就不行。"""
        p = self.target
        return (d["decision_type"] == "BOOKING_APPROVAL" and d["work_id"] == p["work_id"]
                and d["target_revision"] == p["target_revision"] and d["payload_hash"] == payload_hash(p)
                and d.get("display_payload") == p and d["requested_role"] == "EMPLOYEE" and d["options"] == OPTIONS
                and is_at_or_before(d["expires_at"], p["expires_at"]))

    def consented(self, action="challenge"):
        """旅客身分仍有效，同意的仍是目前這一版報價。同意紀錄與執行授權簽發時用同一個核對。"""
        if (not self.confirmed or self.decision["status"] != "PENDING"
                or self.decision["revision"] != self.shown["revision"]
                or not self.confirmed_version(self.confirmed["evidence"]["confirmation_nonce_id"])):
            return False
        try:
            self.check_subject(action)
        except PermissionError:
            if action == "approve" and not self.booking.store:
                raise
            return False
        try:
            now = self.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            self.repo._consent(self.target, ref(self.tenant, self.target["case_id"]), now)
        except (AuthorizationError, PermissionError):
            return False
        return True

    def unchanged(self):
        """報價仍屬於目前的需求與負責人，工作仍在等這個決定。決策是否屬於這份報價另由 bound 核對。"""
        p = self.target
        try:
            lock_booking_owner(self.conn, self.tenant, p["case_id"], p.get("owner_revision"), p.get("demand_revision"))
        except WorkPhaseMismatchError:
            return False
        return bool(self.conn.execute("SELECT 1 FROM work WHERE tenant_id=%s AND id=%s AND status='WAITING_DECISION'",
                                      (self.tenant, p["work_id"]["id"])).fetchone())

    def review(self, action="challenge"):
        """目前的商家決策，以及畫面內容與實際狀態。開啟與送出用同一個判定。"""
        if not self.confirmed:
            raise VersionConflictError("仍待旅客確認")
        d = self.repo.get_decision_latest(self.tenant, self.confirmed["merchant_decision"])
        if d["tenant_id"] != self.tenant or d["id"] != self.confirmed["merchant_decision"]:
            raise PermissionError
        shown = decisions.view(
            self.conn, d, self.target["work_id"]["id"],
            lambda matched: decisions.content("BOOKING_APPROVAL", self.target, matched),
            self.bound(d), lambda: self.consented(action) and self.unchanged(),
            self.context.actor["actor_id"],
        )
        return d, dict(shown, quote_id=self.target["quote_id"], quote=self.target["quote"])

    def challenge(self, customer):
        if not customer:
            # 商家要看得到為什麼不能再決定，因此不能決定時回傳目前狀態而不是錯誤。沒有 nonce 就不能送出。
            d, shown = self.review()
            if shown["status"] == "PENDING" and shown["can_decide"]:
                shown["nonce"] = self.repo.issue_nonce(self.tenant, d["id"], d["revision"], d["payload_hash"])
            return shown
        d = self.decision
        shown = self.summary(unchanged=None if self.confirmed else self.unchanged)
        if bool(self.confirmed) != (shown["consent_status"] == "ACCEPTED"):
            raise VersionConflictError("同意紀錄與報價不符")
        shown.update(id=d["id"], revision=d["revision"], payload_hash=d["payload_hash"],
                     work_id=self.target["work_id"]["id"])
        if self.confirmed:
            if not self.confirmed_version(self.confirmed["evidence"]["confirmation_nonce_id"]):
                raise VersionConflictError("同意紀錄與報價不符")
            shown["available_actions"] = self.booking.payment_actions(self)
        elif shown["consent_status"] == "PENDING":
            shown["nonce"] = self.repo.issue_nonce(self.tenant, d["id"], d["revision"], d["payload_hash"])
        return shown

    def confirm(self, nonce, now):
        d, p = self.decision, self.target
        record = self.repo.consume_nonce(nonce)
        if (self.confirmed or not record or record["decision_id"] != d["id"] or d["status"] != "PENDING"
                or record["payload_hash"] != d["payload_hash"] or record["revision"] != d["revision"]):
            raise VersionConflictError("確認已失效")
        if not booking_demand_is_current(self.conn, self.tenant, p):
            raise VersionConflictError("需求已變更，須重新報價")
        evidence = dict(tenant_id=self.tenant, case_id=ref(self.tenant, p["case_id"]), subject=p["subject"],
            target_type=p["target_type"], target_id=p["quote_id"], target_revision=p["target_revision"],
            target_hash=d["display_payload"]["confirmation_target_hash"], purpose=p["purpose"],
            confirmation_nonce_id=nonce, evidence_ref=str(uuid4()), issued_at=now, expires_at=p["expires_at"],
            method="TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT")
        self.confirmed = dict(evidence=evidence, binding=self.binding)
        consent = self.service.record_customer_consent(tenant_id=self.tenant, evidence_ref=evidence["evidence_ref"])
        p["required_consent_refs"] = [ref(self.tenant, consent["id"])]
        decision, _ = self.service.create_decision(
            tenant_id=self.tenant, work_id=p["work_id"], decision_type="BOOKING_APPROVAL",
            options=OPTIONS, display_payload=p,
            target_revision=p["target_revision"], expires_at=p["expires_at"], requested_role="EMPLOYEE", created_at=now)
        self.confirmed.update(consent=consent["id"], merchant_decision=decision["id"])
        self.repo.put_idempotency(self.tenant, d["id"], self.operation, "1", d["payload_hash"], self.confirmed)
        return dict(status="WAITING_DECISION", work_id=p["work_id"]["id"], consent_status="ACCEPTED")

    def approve(self, d, nonce, key, now, fulfillment, *, reviewed_revision=None):
        """d 是同一交易與鎖內核對過的商家決策。旅客報價的版本另由 self.decision 提供，兩者各自改版。"""
        if not self.confirmed:
            raise VersionConflictError("仍待旅客確認")
        p = self.target
        expected_revision = d["revision"] if reviewed_revision is None else reviewed_revision
        approval = self.service.approve_decision(
            tenant_id=self.tenant, decision_id=d["id"], expected_revision=expected_revision,
            selected_option_id="approve", nonce_id=nonce, approved_by=dict(self.context.actor),
            verified_actor_ref=self.booking.verified(self.context),
            scope_manifest=p["manifest_items"], approved_at=now, idempotency_key=key)
        # 寫入時也可能等候決策列的鎖。寫入後再核對期限與版本，逾期就整筆回滾。
        current = self.repo.get_decision_latest(self.tenant, d["id"])
        if current["revision"] != expected_revision or decisions.expired(self.conn, current):
            raise VersionConflictError("決策已換版或過期")
        result = fulfillment.approve_consent(
            self.conn, tenant_id=self.tenant, work_id=p["work_id"]["id"], decision_id=self.decision["id"],
            expected_revision=self.decision["revision"], selected_option_id="approve", approved_by=p["subject"],
            verified_actor_ref=self.confirmed["evidence"]["evidence_ref"], merchant_approval_id=approval["id"],
            scope_manifest=[{"item_id": "booking", "operation": "booking.create"}], approved_at=now, now=now)
        return dict(status=result["work"]["status"], work_id=result["work"]["id"], task_id=result["task"]["id"])


@dataclass(frozen=True)
class _Development:
    url: str
    store: dict
    currency: str


class _GuardedFulfillment(FulfillmentService):
    """只在領取原租約或保留補送嘗試的交易提交前重驗，查回的事實仍須落帳。"""

    def __init__(self, *args, before_commit, **kwargs):
        super().__init__(*args, **kwargs)
        self.before_commit = before_commit

    @contextmanager
    def _worker_transaction(self, tenant_id):
        with super()._worker_transaction(tenant_id) as conn:
            yield conn
            if self.before_commit:
                self.before_commit(conn)
                self.before_commit = None


class Booking:
    """唯一的詢價、接單、確認和派送入口。source 只能提供資料及外部連接器。"""

    def __init__(self, repository, threads, source, binding):
        self.repository, self.threads, self.source, self.binding = repository, threads, source, binding
        if isinstance(source, _Development) and threads is None and binding is None:
            self.store, self.environment = source.store, "MOCK"
        else:
            if (not threads or threads.environment not in {"PRODUCTION", "MOCK"} or not callable(source)
                    or not callable(binding) or not callable(threads.authorize) or not repository._actor_id
                    or (threads.environment == "PRODUCTION" and not callable(threads.provider_allowed))):
                raise ValueError("缺少訂位的據點、指定來源或旅客身分")
            self.store, self.environment = None, threads.environment
        self.operation = "dev.journey.book" if self.store else "journey.book"
        self.consent = "offline-consent" if self.store else "booking-consent"
        self.consent_operation = "authorization." + self.consent

    @classmethod
    def development(cls, repository, url, store, currency):
        from .runtime import EMPLOYEE
        if repository._actor_id != EMPLOYEE["actor_id"]:
            raise ValueError("隔離登入不符")
        return cls(repository, None, _Development(url, store, currency), None)

    def verified(self, context):
        if not self.store and not context.session_id:
            raise PermissionError
        return "session:" + (context.session_id or context.actor["actor_id"])

    def authorize(self, conn, context, work, action):
        tenant = context.tenant_id
        try:
            if str(UUID(work)) != work:
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise InvalidApplicationRequest("無效的工作識別") from exc
        if self.store and tenant != self.store["store"]:
            raise PermissionError
        if context.subject_kind == "TRAVELER":
            if self.store:
                from .runtime import TRAVELER
                if context.actor != TRAVELER:
                    raise PermissionError
            if (context.actor["actor_kind"] != "CUSTOMER"
                    or action not in {"challenge", "confirm", "payment-handoff", "payment-return"}
                    or "traveler:booking:confirm" not in context.capabilities
                    or conversation_repository.scope(conn) != (tenant, self.environment)):
                raise PermissionError
            return
        require_store_session(conn, context, self.repository, self.environment, write=action != "decisions",
                              manager=action in {"approve", "dispatch"}, development=self.store is not None,
                              allow_viewer=action in {"decisions", "challenge"})
        if action == "confirm" or (not self.store and
                self.threads.authorize(conn, context, work, "booking." + action) is not True):
            raise PermissionError

    def pending_decisions(self, conn, tenant):
        """商家決策只能從訂位報價的旅客確認收據找回，沿用原工作。"""
        return conn.execute("""SELECT DISTINCT ON (d.id) d.id::text,d.expires_at,q.work_id::text
            FROM decision_request q JOIN work w ON (w.tenant_id,w.id)=(q.tenant_id,q.work_id)
            JOIN idempotency_key_record i ON (i.tenant_id,i.actor_id)=(q.tenant_id,q.id)
                AND i.operation=%s AND i.idempotency_key='1'
            JOIN decision_request d ON d.tenant_id=i.tenant_id
                AND d.id::text=i.response_snapshot->>'merchant_decision'
            WHERE q.tenant_id=%s AND w.case_id=coalesce(%s::uuid,w.case_id)
            AND q.decision_type='BOOKING_QUOTE_APPROVAL' AND w.work_type='BOOKING'
            AND w.status NOT IN ('COMPLETED','FAILED','CANCELLED')
            AND d.status='PENDING' AND d.expires_at>clock_timestamp()
            ORDER BY d.id,q.revision,q.id""",
            (self.consent_operation, tenant, self.store and self.store["case"])).fetchall()

    def link(self, conn, context, binding, action, work, case, principal, resource):
        thread, session = check_traveler_binding(
            conn, context, binding, self.environment, work=work, case=case, principal=principal, resource=resource,
            purposes={"QUOTE", "BOOK"} if action == "inquire" else {"BOOK"})
        channel = active_channel_session(
            conn, thread, session, binding.get("conversation"),
            allow_voice=action not in {"challenge", "confirm", "approve", "dispatch",
                                       "payment-handoff", "payment-return"},
        )
        self.threads.require_canary(conn, context, thread, session_id=session, case_id=case)
        return channel

    def route(self, conn, context, work, action, product_id, party, *, target=None):
        tenant = context.tenant_id
        route = self.source(conn, tenant, work, product_id)
        if not isinstance(route, BookingRoute):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未指派訂位來源")

        def account(connector, source):
            account_id, environment = booking_account(connector, tenant)
            if (account_id != source.account_id or environment != self.threads.environment
                    or not conn.execute("""SELECT 1 FROM source_account
                        WHERE tenant_id=%s AND id=%s AND source_id=%s""",
                        (tenant, source.account_id, source.source_id)).fetchone()):
                raise PermissionError

        if target:
            inventory = target["quote"]["inventory_source"]
            account(route.connector, Source(inventory["source"]["id"], inventory["account"]["id"],
                                            inventory["external_ref"]))
        if action != "lookup":
            product = route.product(tenant, product_id, party)
            q = route.request
            account(q.price_connector, product.price)
            account(q.inventory_connector, product.inventory)
            if "payment" in product.terms:
                self._check_collector(conn, context, product.terms, route)
            if target and parse_timestamp(q.decision_expiry) < parse_timestamp(target["expires_at"]):
                raise VersionConflictError("來源授權期限已縮短")
            self.threads.require_provider(conn, context, "quote.lookup", route)
        if action in {"approve", "dispatch", "lookup"}:
            op = "booking.lookup" if action == "lookup" else "booking.create"
            self.threads.require_provider(conn, context, op, route)
        return route

    def intake(self, context, work, action, body, key):
        return journey.intake(self, context, work, action, body, key)

    def _authority(self, conn, context, work, action):
        self.authorize(conn, context, work, action)
        approval_repository.lock_authority(conn, context.tenant_id)
        if context.subject_kind != "TRAVELER":
            decisions.require_member(conn, context.tenant_id, context.actor["actor_id"])
        package = PackageConsent.for_action(conn, self, context, work, action)
        if package:
            return package
        auth = BookingAuthority(conn, self, context, work, merchant_review=action in {"challenge", "approve"})
        if not self.store and context.subject_kind == "TRAVELER":
            auth.check_subject(action)
        return auth

    def _service(self, context, target, catalog, route, action):
        work = target["work_id"]["id"]
        if self.store:
            from .receipts import Delivery
            from .reservation_source import ReservationSource
            quote = target["quote"]
            connector = ReservationSource(self.source.url, self.store, quote, target["root_business_key"])
            delivery = Delivery(self.store)
            if action != "lookup":
                instant = datetime.fromisoformat(quote["price_source"]["observed_at"])
                catalog, _, _ = offers(self.store, instant, quote["currency"])
        else:
            connector, delivery = route.connector, route.delivery

        def authority(conn, tenant):
            if tenant != context.tenant_id:
                raise PermissionError
            self.authorize(conn, context, work, action)
            auth = BookingAuthority(conn, self, context, work)
            if auth.target != target:
                raise VersionConflictError("訂位執行內容已變更")
            auth.check_subject(action)
            if not self.store:
                current = self.route(conn, context, work, action, target["quote"]["product_id"],
                                     target["party_size"], target=target)
                if current.snapshot(tenant) != route.snapshot(tenant):
                    raise VersionConflictError("指定來源已變更")
            return auth

        return FulfillmentService(connector, catalog=catalog, authority_factory=authority, delivery=delivery,
                                  payment_provider=route.payment_provider if route else None,
                                  worker_connection_factory=self.repository._connection_factory,
                                  worker_actor_id=self.repository._actor_id)

    def _check_collector(self, conn, context, terms, route):
        """在取得報價及返回查核時分別核對原收款戶。不提供扣款能力。"""
        provider = route.payment_provider
        if not callable(getattr(provider, "lookup", None)):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未配置原收款端查核")
        try:
            payment.validate_terms(terms)
            original = terms["payment"]
            payment.check_account(provider, context.tenant_id, original)
            if (original["environment"] != ("production" if self.environment == "PRODUCTION" else "test")
                    or str(UUID(original["account_id"])) != original["account_id"]
                    or not conn.execute("""SELECT 1 FROM source_account
                        WHERE tenant_id=%s AND id=%s AND channel='PAYMENT'""",
                        (context.tenant_id, original["account_id"])).fetchone()):
                raise PermissionError
        except (AttributeError, KeyError, TypeError, ValueError, WorkPhaseMismatchError) as exc:
            raise PermissionError from exc
        self.threads.require_provider(conn, context, "payment.lookup", route)

    def _payment_request(self, auth):
        """依同意原件尋找已送出的根任務，不能由瀏覽器指定 task、訂單或收款帳號。"""
        p, tenant, conn = auth.target, auth.tenant, auth.conn
        terms, work = p["quote"]["terms"], p["work_id"]["id"]
        if not auth.confirmed or "payment" not in terms:
            raise VersionConflictError("此工作尚無可交接的付款")
        row = conn.execute("""SELECT t.id::text, o.payment_status,
            EXISTS (SELECT 1 FROM work_event e WHERE (e.tenant_id,e.work_id)=(t.tenant_id,t.work_id)
                AND e.event_type='payment.handoff' AND e.payload->>'task_id'=t.id::text)
            FROM execution_task t JOIN order_record o
              ON o.tenant_id=t.tenant_id AND o.id=%s AND o.case_id=%s
            WHERE t.tenant_id=%s AND t.work_id=%s AND t.parent_task_id IS NULL
              AND t.operation='booking.create' AND t.business_key=%s AND t.request_hash=%s
              AND t.authorization_use_id IS NOT NULL""",
            (p["order_id"], p["case_id"], tenant, work, p["root_business_key"], payload_hash(p))).fetchone()
        if not row:
            raise VersionConflictError("訂位尚未由供應方受理")
        route = self.source(conn, tenant, work, p["quote"]["product_id"])
        if not isinstance(route, BookingRoute):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "未指派原收款來源")
        self._check_collector(conn, auth.context, terms, route)
        return self._service(auth.context, p, None, route, "payment-return"), *row

    def payment_actions(self, auth):
        if self.store or auth.context.subject_kind != "TRAVELER":
            return []
        try:
            service, task, status, issued = self._payment_request(auth)
            if status == "NOT_REQUESTED":
                service.payment_handoff(auth.conn, tenant_id=auth.tenant, task_id=task)
                return ["payment-handoff", "payment-return"] if issued else ["payment-handoff"]
            return ["payment-return"] if status in {"PENDING", "UNKNOWN"} else []
        except (PermissionError, _HttpError, WorkPhaseMismatchError, VersionConflictError):
            return []

    def _payment(self, context, work, action):
        tenant = context.tenant_id
        with self.repository.short_tx(tenant) as conn:
            auth = self._authority(conn, context, work, action)
            service, task, status, issued = self._payment_request(auth)
            now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            if action == "payment-handoff":
                handoff = service.payment_handoff(conn, tenant_id=tenant, task_id=task)
                if not issued:
                    work_repository.append_work_event(
                        conn, tenant_id=tenant, work_id=work, event_type="payment.handoff", schema_version="1.0",
                        payload=dict(task_id=task, order_id=handoff["order_id"]), occurred_at=now)
                return {k: handoff[k] for k in ("order_id", "link_ref", "route", "amount_minor", "currency")}
            if not issued and status == "NOT_REQUESTED":
                raise VersionConflictError("尚未交接原付款")
        # 查核由原服務在交易外執行。已收款只取回原結果，未知狀態保留供重啟後查核。
        order = service.process_payment_return(tenant_id=tenant, task_id=task, now=now)
        return dict(order_id=order["id"], payment_status=order["payment_status"],
                    supplier_booking_status=order["supplier_booking_status"])

    def reconcile_payments(self, tenant, *, context):
        """從原本交接事件與訂單接續，就算返回頁中斷仍能按原鍵查核。"""
        if self.store or context.tenant_id != tenant:
            raise PermissionError
        with self.repository.short_tx(tenant) as conn:
            require_store_session(conn, context, self.repository, self.environment, write=True)
            rows = conn.execute("""SELECT DISTINCT t.work_id::text FROM execution_task t
                JOIN order_record o ON o.tenant_id=t.tenant_id AND o.id::text=t.request_snapshot->>'order_id'
                JOIN work_event e ON (e.tenant_id,e.work_id)=(t.tenant_id,t.work_id)
                    AND e.event_type='payment.handoff' AND e.payload->>'task_id'=t.id::text
                WHERE t.tenant_id=%s AND t.operation='booking.create' AND t.parent_task_id IS NULL
                  AND o.payment_status IN ('NOT_REQUESTED','PENDING','UNKNOWN')
                ORDER BY 1""", (tenant,)).fetchall()
        blocked = None
        for (work,) in rows:
            try:
                self._payment(context, work, "payment-lookup")
            except (PermissionError, _HttpError, VersionConflictError, WorkPhaseMismatchError, ValueError) as exc:
                # 各案獨立查核原收款端。單案撤權、來源暫停或付款歸屬／狀態衝突不能擋住同店其他付款查核。
                if blocked is None:
                    blocked = exc
        if blocked is not None:
            raise blocked
        return len(rows)

    def _review(self, conn, context, work, action, body, nonce, key):
        auth = self._authority(conn, context, work, action)
        customer = context.subject_kind == "TRAVELER"
        tenant, actor = context.tenant_id, context.actor["actor_id"]
        if action == "challenge":
            if body:
                raise InvalidApplicationRequest("確認請求不接受額外欄位")
            return auth.challenge(customer)
        if (action not in {"confirm", "approve"} or not nonce or not key.strip() or len(key) > 128
                or set(body) != {"id", "revision", "payload_hash", "option"}):
            raise InvalidApplicationRequest("缺少決策識別、版本、確認或冪等鍵")
        if type(body["revision"]) is not int or any(not isinstance(body[k], str)
                                                    for k in ("id", "payload_hash", "option")):
            raise VersionConflictError("決策內容已改變")
        operation = "offline-review" if self.store else "booking-review"
        digest = payload_hash(dict(work=work, body=body, nonce=nonce))
        saved = auth.repo.get_idempotency(tenant, actor, operation, key)
        if saved:
            if saved["request_hash"] != digest:
                raise VersionConflictError("同一請求識別內容不一致")
            result = saved["result_ref"]
            if customer and action == "confirm":
                return dict(status=result["status"], work_id=result["work_id"], consent_status="ACCEPTED")
            return result
        if customer and isinstance(auth, BookingAuthority) and auth.confirmed:
            raise VersionConflictError("已收到旅客同意")
        if customer:
            d = auth.decision
            if (d["status"] != "PENDING" or body != dict(id=d["id"], revision=d["revision"],
                    payload_hash=d["payload_hash"], option="accept")):
                raise VersionConflictError("決策內容已改變")
            if isinstance(auth, BookingAuthority) and not auth.unchanged():
                raise VersionConflictError("需求已變更，須重新報價")
        else:
            d, shown = auth.review(action)
            decisions.require_open(shown, body)
            if body["option"] != "approve":
                raise VersionConflictError("決策選項已改變")
        proof = auth.repo.peek_nonce(nonce)
        if (not proof or proof["consumed"] or proof["tenant_id"] != tenant or proof["decision_id"] != d["id"]
                or proof["revision"] != d["revision"] or proof["payload_hash"] != d["payload_hash"]):
            raise VersionConflictError("確認已失效")
        if ((isinstance(auth, BookingAuthority) and not self.store and auth.revision + 1 != auth.target["work_revision"])
                or decisions.expired(conn, d)):
            raise VersionConflictError("報價已變更或失效")
        return auth, (tenant, actor, operation, key, digest), d

    def __call__(self, context, work, action, body, nonce, key):
        tenant = context.tenant_id
        if action in {"payment-handoff", "payment-return"}:
            if body:
                raise InvalidApplicationRequest("付款只接受原工作的識別，不接收金額或結果")
            if context.subject_kind != "TRAVELER":
                raise PermissionError
            if self.store:
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "隔離演練由合成收款端接續")
            return self._payment(context, work, action)

        def check(conn):
            return self._review(conn, context, work, action, body, nonce, key)

        def submit(auth, record, d, route=None, catalog=None):
            now = auth.conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            if action == "confirm":
                if catalog is not None and not catalog.matches_snapshot(
                        tenant, auth.target["quote"], auth.target["party_size"], now, auth.target["expires_at"]):
                    raise VersionConflictError("報價已改變，須重新取得同意")
                result = auth.confirm(nonce, now)
            else:
                service = self._service(context, auth.target, catalog, route, action)
                result = auth.approve(d, nonce, key, now, service, reviewed_revision=body["revision"])
            auth.repo.put_idempotency(*record, result)
            return result

        def resolve(conn, auth):
            if auth.target != target or auth.binding != binding:
                raise VersionConflictError("確認內容或授權已變更")
            return self.route(conn, context, work, action, target["quote"]["product_id"], target["party_size"],
                              target=target)

        def verify(conn):
            auth = self._authority(conn, context, work, action)
            if action == "approve":
                auth.check_subject(action)
            return resolve(conn, auth)

        tx = self.repository.short_tx if context.subject_kind == "TRAVELER" else decisions.member_tx
        with tx(tenant) if context.subject_kind == "TRAVELER" else tx(self.repository, tenant) as conn:
            pending = check(conn)
            if isinstance(pending, dict):
                return pending
            if self.store or isinstance(pending[0], PackageConsent):
                return submit(*pending)
            target, binding = deepcopy((pending[0].target, pending[0].binding))
            route = resolve(conn, pending[0])
        try:
            catalog, before = refresh(self.repository, tenant, route, verify)
            with tx(tenant) if context.subject_kind == "TRAVELER" else tx(self.repository, tenant) as conn:
                pending = check(conn)
                if isinstance(pending, dict):
                    return pending
                route = resolve(conn, pending[0])
                if route.snapshot(tenant) != before:
                    raise VersionConflictError("指定來源已變更")
                return submit(*pending, route, catalog)
        except Unavailable as exc:
            raise VersionConflictError("報價無效，請重新詢價") from exc

    def _pending(self, conn, tenant, *, lookup_task=None):
        return conn.execute("""SELECT t.id::text,t.work_id::text,t.status,t.request_snapshot
                FROM execution_task t JOIN work w ON (w.tenant_id,w.id)=(t.tenant_id,t.work_id)
                JOIN idempotency_key_record r ON r.tenant_id=t.tenant_id
                    AND r.actor_id::text=t.request_snapshot->>'decision_id'
                    AND r.operation=%s AND r.idempotency_key='1'
                WHERE t.tenant_id=%s AND w.case_id=coalesce(%s::uuid,w.case_id)
                    AND t.operation='booking.create' AND t.parent_task_id IS NULL
                    AND t.status IN ('NEW','EXECUTING','WAITING','UNKNOWN')
                    AND (%s::uuid IS NULL OR (t.id=%s AND t.status<>'NEW' AND EXISTS (
                        SELECT FROM execution_attempt a WHERE (a.tenant_id,a.task_id)=(t.tenant_id,t.id)
                          AND a.attempt_kind='DISPATCH' AND a.request_hash=t.request_hash)))
                    AND (t.status<>'NEW' OR EXISTS (SELECT FROM approval_record a
                         WHERE a.tenant_id=t.tenant_id AND a.decision_id::text=r.response_snapshot->>'merchant_decision'
                         AND a.approved_by->>'actor_id'=%s))
                    AND (t.lease_until IS NULL OR t.lease_until<=clock_timestamp())
                    AND (t.next_run_at IS NULL OR t.next_run_at<=clock_timestamp())
                ORDER BY t.status='NEW',t.id""",
                (self.consent_operation, tenant, self.store and self.store["case"],
                 lookup_task, lookup_task, self.repository._actor_id)).fetchall()

    def prepare_lookup(self, conn, context, task, *, guard):
        """支援追查僅能選到本入口已落帳且已送出的原任務，不會進入派送分支。"""
        _require_booking_root(task)
        target = task["request_snapshot"]
        if (target.get("work_id") != ref(context.tenant_id, task["work_id"])
                or target.get("root_business_key") != task["business_key"]
                or payload_hash(target) != task["request_hash"]):
            raise PermissionError
        rows = self._pending(conn, context.tenant_id, lookup_task=task["id"])
        if len(rows) != 1 or rows[0] != (task["id"], task["work_id"], task["status"], task["request_snapshot"]):
            raise PermissionError
        return self._lookup(conn, context, *rows[0], guard=guard)

    def _lookup(self, conn, context, task, work, status, target, *, guard=None):
        if status not in {"EXECUTING", "WAITING", "UNKNOWN"}:
            raise PermissionError
        self.authorize(conn, context, work, "lookup")
        route = None if self.store else self.route(conn, context, work, "lookup", target["quote"]["product_id"],
                                                   target["party_size"], target=target)
        if guard:
            def recheck(tx):
                self.authorize(tx, context, work, "lookup")
                fresh = self.route(tx, context, work, "lookup", target["quote"]["product_id"],
                                   target["party_size"], target=target)
                if fresh.connector is not route.connector:
                    raise PermissionError
                guard(tx)

            service = self.guarded_service(route, recheck)
        else:
            service = self._service(context, target, None, route, "lookup")
        now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        return partial(service.reconcile_booking, None, tenant_id=context.tenant_id,
                       task_id=task, holder="booking", now=now)

    def guarded_service(self, route, before_commit):
        return _GuardedFulfillment(route.connector, delivery=route.delivery, before_commit=before_commit,
                                   worker_connection_factory=self.repository._connection_factory,
                                   worker_actor_id=self.repository._actor_id)

    def dispatch(self, tenant, *, context=None):
        """只處理本入口已落帳的訂位。已送出的工作即使停止接新單仍按原鍵查核。"""
        if self.store:
            from .http import AuthenticatedContext
            from .runtime import EMPLOYEE
            if tenant != self.store["store"]:
                raise PermissionError
            context = AuthenticatedContext(tenant, EMPLOYEE, "MERCHANT_USER",
                frozenset({"workbench:read", "workbench:write", "journeys:offline"}))
        elif (not context or context.tenant_id != tenant or context.subject_kind != "MERCHANT_USER"
              or context.actor["actor_id"] != self.repository._actor_id):
            raise PermissionError
        with self.repository.short_tx(tenant) as conn:
            require_store_session(conn, context, self.repository, self.environment, development=self.store is not None)
            tasks = self._pending(conn, tenant)
        blocked = None
        for task, work, status, target in tasks:
            try:
                self._dispatch_task(context, task, work, status, target)
            except (
                PermissionError,
                _HttpError,
                VersionConflictError,
                Unavailable,
                WorkPhaseMismatchError,
                AuthorizationError,
                TaskLeaseContendedError,
                CapabilityUnavailableError,
            ) as exc:
                # 各案有自己的短交易與派送授權。單案撤權、商家批准撤回、渠道能力停用或租約競爭不能擋住同店其他訂位。
                if blocked is None:
                    blocked = exc
        if blocked is not None:
            raise blocked
        return len(tasks)

    def _dispatch_task(self, context, task, work, status, target):
        tenant = context.tenant_id
        if status != "NEW":
            with self.repository.short_tx(tenant) as conn:
                lookup = self._lookup(conn, context, task, work, status, target)
            return lookup()
        action = "dispatch"
        route = catalog = None

        def verify(conn):
            self.authorize(conn, context, work, action)
            if self.store:
                return None
            auth = BookingAuthority(conn, self, context, work)
            if auth.target != target:
                raise VersionConflictError("派送標的已改變")
            auth.check_subject(action)
            return self.route(conn, context, work, action, target["quote"]["product_id"], target["party_size"],
                              target=target)

        with self.repository.short_tx(tenant) as conn:
            now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            expired = not self.store and (
                parse_timestamp(target["expires_at"]) <= parse_timestamp(now)
                or not booking_demand_is_current(conn, tenant, target))
            if expired:
                # 讓原服務依 NEW 條件競爭取消。沒有報價投影就不可能進入外部寫入。
                self.authorize(conn, context, work, action)
                route = self.route(conn, context, work, "lookup", target["quote"]["product_id"],
                                   target["party_size"], target=target)
            else:
                route = verify(conn)
        if route and not expired:
            catalog, before = refresh(self.repository, tenant, route, verify)
            with self.repository.short_tx(tenant) as conn:
                route = verify(conn)
                if route.snapshot(tenant) != before:
                    raise VersionConflictError("指定來源已變更")
                now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        service = self._service(context, target, catalog, route, action)
        service.dispatch_booking(None, tenant_id=tenant, task_id=task, holder="booking", now=now)
