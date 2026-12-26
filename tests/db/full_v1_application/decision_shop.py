"""待商家決定的訂位與退款。全部由正式應用入口建立，只有供應與收款來源為合成。

資料庫測試與瀏覽器測試主機共用，不含斷言以外的替身。
"""
import psycopg

from services.application import booking, receipts, refunds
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
        booking.dispatch(self.url, self.store)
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
        return refunds.consume(self.url, self.store)

    def forge(self, query, *args):
        """以管理連線改寫不可變紀錄，只用來模擬時間經過或權限異動。"""
        with psycopg.connect(**self.admin) as conn:
            conn.execute("SET session_replication_role = replica")
            assert conn.execute(query, args).rowcount

    def expire(self, decision):
        self.forge("UPDATE decision_request SET expires_at=now()-interval '1 second' WHERE id::text=%s", decision)

    def role(self, value):
        self.forge("UPDATE store_membership SET store_role=%s WHERE tenant_id=%s", value, self.tenant)

    def leave(self):
        self.forge("UPDATE store_membership SET revoked_at=clock_timestamp() WHERE tenant_id=%s", self.tenant)

    def facts(self):
        """以管理連線直接查表的決定、批准、執行任務與退款。據點撤權後仍可核對。"""
        def rows(query):
            with psycopg.connect(**self.admin) as conn:
                return conn.execute(query, (self.tenant,)).fetchall()

        return dict(
            decisions=[list(r) for r in rows("""SELECT d.id::text,d.decision_type,d.status,d.selected_option_id
                FROM decision_request d WHERE d.tenant_id=%s
                AND d.decision_type IN ('BOOKING_APPROVAL','AFTERCARE_EXCEPTION') ORDER BY d.created_at,d.id""")],
            approvals=[r[0] for r in rows("""SELECT a.decision_id::text FROM approval_record a
                JOIN decision_request d ON (d.tenant_id,d.id)=(a.tenant_id,a.decision_id) WHERE a.tenant_id=%s
                AND d.decision_type IN ('BOOKING_APPROVAL','AFTERCARE_EXCEPTION') ORDER BY a.created_at,a.id""")],
            tasks=rows("""SELECT count(*) FROM execution_task WHERE tenant_id=%s
                AND operation='booking.create'""")[0][0],
            refunds=[r[0] for r in rows("SELECT state FROM refund WHERE tenant_id=%s ORDER BY id")])
