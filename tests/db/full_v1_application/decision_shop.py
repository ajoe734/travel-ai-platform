"""待商家決定的訂位與退款。全部由正式應用入口建立，只有供應與收款來源為合成。

資料庫測試與瀏覽器測試主機共用，不含斷言以外的替身。
"""
from uuid import uuid4

import psycopg

from db.repository import approval_repository, db
from services.application import receipts
from services.application.runtime import EMPLOYEE, VERIFIED
from services.authorization.canonical_json import payload_hash
from services.authorization.repository import PostgresAuthorizationRepository
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_booking.test_demand_revision import MERCHANT, TRAVELER, Shop

LIMIT = 1000


class DecisionShop(Shop):
    """自動退款上限須由呼叫端先設定 FV1_DEV_REFUND_LIMIT，否則全額退款會自動核准。"""

    def post(self, path, token="dev-merchant", body=None, **headers):
        return _call(self.application, "/v1/" + path, token, method="POST", body=body or {},
                     headers={"HTTP_" + name: value for name, value in headers.items()})

    def pending(self, token="dev-merchant"):
        return _call(self.application, "/v1/decisions", token)

    def booking(self, key="book"):
        """旅客已同意、等待商家核准的訂位。回傳工作識別。"""
        work = self.book(key)["work_id"]
        self.resolve(work, TRAVELER)
        return work

    def paid(self, key="paid"):
        """已訂位並收款的訂單。"""
        order = self.book(key)
        self.resolve(order["work_id"], TRAVELER, MERCHANT)
        self.application._booking.dispatch(self.tenant)
        receipts.collect(self.url, self.store)
        (payment,), = self.rows("""SELECT id::text FROM payment WHERE tenant_id=%s AND order_id::text=%s""",
                                order["order_id"])
        return dict(order_id=order["order_id"], payment_id=payment)

    def refund(self, key="refund", **paid):
        """商家試算原路全退。回傳試算識別。"""
        status, receipt = self.post(f"journeys/{self.store['work']}/refund", body=paid or self.paid(),
                                    IDEMPOTENCY_KEY=key)
        assert status == 200, receipt
        return receipt["preview_id"]

    def traveler_refund(self, preview):
        """旅客確認退款。回傳最後一個回應。"""
        status, card = self.post(f"refunds/{preview}/challenge", "dev-traveler")
        if status != 200:
            return status, card
        body = {**{k: card[k] for k in ("id", "revision", "payload_hash")}, "option": "accept"}
        return self.post(f"refunds/{preview}/confirm", "dev-traveler", body,
                         X_APPROVAL_NONCE=card["nonce"], IDEMPOTENCY_KEY="traveler-" + preview)

    def refund_worker(self):
        return self.application._refunds.consume(self.tenant)

    def settle(self, decision, option):
        """以正式 repository 處理目前版本，略過應用入口的核對。維持原條件是拒絕，其餘是同意。"""
        with db.connect(self.url) as conn, self.transaction(conn):
            d = approval_repository.get_decision_request(conn, tenant_id=self.tenant, decision_id=decision)
            plan, decided = d["display_payload"], dict(
                tenant_id=self.tenant, decision_id=decision, reviewed_revision=d["revision"], selected_option_id=option)
            if option == "KEEP_ORIGINAL":
                approval_repository.reject_decision(conn, **decided)
                PostgresAuthorizationRepository(conn, tenant_id=self.tenant, authority=None).put_rejection_reason(
                    self.tenant, decision, d["revision"], "維持原條件", EMPLOYEE)
                return
            now = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
            refund = "source" in plan
            approval_repository.approve_decision(conn, **decided, approval_id=str(uuid4()), approved_by=EMPLOYEE,
                verified_actor_ref=VERIFIED, approved_payload=plan, payload_hash=d["payload_hash"], approved_at=now,
                policy_version=plan["source"]["policy_version"] if refund else plan["service_or_policy_version"],
                scope_manifest=[{"item_id": plan["source"]["item"]}] if refund else plan["manifest_items"],
                expires_at=plan["source"]["expires_at"] if refund else plan["expires_at"])

    def quote(self, work):
        """旅客同意的報價決策識別與第一版內容。"""
        found, = self.rows("""SELECT id::text,display_payload FROM decision_request WHERE tenant_id=%s
            AND work_id::text=%s AND decision_type='BOOKING_QUOTE_APPROVAL' AND revision=1""", work)
        return found

    def requote(self, work, change="amount"):
        """旅客同意後，報價決策本身換成第二版。內容有變時一併重算雜湊。"""
        decision, shown = self.quote(work)
        self.redecide(decision, **quote_version(self, shown, change))

    def forge(self, query, *args):
        """以管理連線改寫不可變紀錄，只用來模擬時間經過或權限異動。"""
        with psycopg.connect(**self.admin) as conn:
            conn.execute("SET session_replication_role = replica")
            assert conn.execute(query, args).rowcount

    def expire(self, decision, after="-1 second"):
        self.forge("UPDATE decision_request SET expires_at=clock_timestamp()+%s::interval WHERE id::text=%s", after, decision)

    def redecide(self, decision, **changes):
        """以正式 repository 結束原決策，再以同一識別建立第二版。未列出的欄位與第一版相同。回傳第二版的確認。"""
        with db.connect(self.url) as conn, self.transaction(conn):
            repo = PostgresAuthorizationRepository(conn, tenant_id=self.tenant, authority=None)
            first = approval_repository.get_decision_request(conn, tenant_id=self.tenant, decision_id=decision)
            repo.update_decision_status(self.tenant, decision, first["revision"], "SUPERSEDED")
            kept = ("work_id", "decision_type", "options", "payload_hash", "target_revision", "expires_at",
                    "requested_role", "display_payload")
            second = {**{k: first[k] for k in kept}, **changes}
            approval_repository.create_decision_request(conn, tenant_id=self.tenant, decision_id=decision,
                                                        revision=first["revision"] + 1, **second)
            return repo.issue_nonce(self.tenant, decision, first["revision"] + 1, second["payload_hash"])

    def swapped(self, preview):
        """選項識別與順序不變，只把兩個選項的說明對調。"""
        (options,), = self.rows("""SELECT options FROM decision_request WHERE tenant_id=%s AND id::text=%s
                                   ORDER BY revision LIMIT 1""", preview)
        return dict(options=[dict(o, description=other["description"]) for o, other in zip(options, reversed(options))])

    def role(self, value):
        self.forge("UPDATE store_membership SET store_role=%s WHERE tenant_id=%s", value, self.tenant)

    def leave(self):
        self.forge("UPDATE store_membership SET revoked_at=clock_timestamp() WHERE tenant_id=%s", self.tenant)

    def audit(self, query, *args):
        """以管理連線查表。據點撤權後仍可核對。"""
        with psycopg.connect(**self.admin) as conn:
            return conn.execute(query, (self.tenant, *args)).fetchall()

    def confirmations(self):
        """已發出與已使用的確認筆數。"""
        return self.audit("""SELECT operation,count(*) FROM idempotency_key_record WHERE tenant_id=%s
            AND operation IN ('authorization.nonce','authorization.confirmed') GROUP BY 1 ORDER BY 1""")

    def facts(self):
        """直接查表的決定、批准、執行任務與退款。"""
        rows = self.audit
        return dict(
            decisions=[list(r) for r in rows("""SELECT d.id::text,d.decision_type,d.status,d.selected_option_id
                FROM decision_request d WHERE d.tenant_id=%s
                AND d.decision_type IN ('BOOKING_APPROVAL','AFTERCARE_EXCEPTION') ORDER BY d.created_at,d.id""")],
            approvals=[r[0] for r in rows("""SELECT a.decision_id::text FROM approval_record a
                JOIN decision_request d ON (d.tenant_id,d.id,d.revision)=(a.tenant_id,a.decision_id,a.reviewed_revision)
                WHERE a.tenant_id=%s
                AND d.decision_type IN ('BOOKING_APPROVAL','AFTERCARE_EXCEPTION') ORDER BY a.created_at,a.id""")],
            tasks=rows("""SELECT count(*) FROM execution_task WHERE tenant_id=%s
                AND operation='booking.create'""")[0][0],
            refunds=[r[0] for r in rows("SELECT state FROM refund WHERE tenant_id=%s ORDER BY id")])


def quote_version(shop, shown, change):
    """報價決策的第二版。amount 把兩人改成一人，單價不變。"""
    if change == "same":
        return {}
    if change == "type":
        return dict(decision_type="AUTHORITY_GRANT")
    changed = dict(content=lambda: dict(difference="1"), work=lambda: dict(shown, work_id=shop.store["work"]),
        subject=lambda: dict(shown, subject=dict(shown["subject"], actor_id=str(uuid4()))),
        amount=lambda: dict(shown, party_size=1, total_amount_minor_units=shown["quote"]["unit_price_minor_units"],
            quote=dict(shown["quote"], party_size=1, units=1,
                       total_amount_minor_units=shown["quote"]["unit_price_minor_units"])))[change]()
    return dict(display_payload=changed, payload_hash=payload_hash(changed))


def second_version(shop, decision, change):
    """同一識別的第二版決策，只有一處與送審內容不符。"""
    (plan, expires_at, work, target, options), = shop.rows("""SELECT display_payload,expires_at,work_id::text,
        target_revision,options FROM decision_request WHERE tenant_id=%s AND id::text=%s""", decision)
    if change == "work":
        (other,), = shop.rows("SELECT id FROM work WHERE tenant_id=%s AND id::text<>%s LIMIT 1", work)
        return dict(work_id=other)
    if change in ("payload", "source", "bare"):
        # source 拿掉畫面原因所依據的那一項，bare 只留下無關的內容。雜湊都依新內容重算。
        changed = dict(payload=dict(plan, difference="1"), bare=dict(difference="1"), source=dict(
            plan, **(dict(required_consent_refs=[]) if "required_consent_refs" in plan else dict(decision=None))))[change]
        return dict(display_payload=changed, payload_hash=payload_hash(changed))
    if change == "swapped":
        return shop.swapped(decision)
    return dict(
        same={}, missing=dict(display_payload=None), target=dict(target_revision=target + 1),
        type=dict(decision_type="AUTHORITY_GRANT"),
        role=dict(requested_role="CUSTOMER"), deadline=dict(expires_at=expires_at.replace(year=2100)),
        options=dict(options=[*options, dict(option_id="WAIVE", description="WAIVE")]),
        text=dict(options=[dict(options[0], description="不核准")]))[change]
