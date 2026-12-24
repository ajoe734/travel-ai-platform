"""改需求後，旅客確認、商家核准與首次派送都不得沿用舊報價。

由正式應用入口走完接單、確認與核准，只有供應來源為合成。需求改版使用正式 repository。
"""
from collections import Counter

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from db.repository import case_repository, db, execution_repository, full_v1
from services.application import booking
from services.application.__main__ import create_dev_application
from services.application.runtime import ACTOR, prepare
from services.fulfillment.errors import WorkPhaseMismatchError
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_integration.test_dev_bootstrap import launch, mark, sandbox

TRAVELER, MERCHANT = ("confirm", "dev-traveler", "accept"), ("approve", "dev-merchant", "approve")
LEDGERS = ("customer_consent", "approval_record", "approval_revocation", "execution_authorization",
           "authorization_use", "execution_task", "execution_attempt")


class Shop:
    def __init__(self, admin, app):
        self.admin, self.url = admin, make_conninfo(**app)
        self.store = prepare(self.url, "north")
        self.tenant, self.case = self.store["store"], self.store["case"]
        self.application = create_dev_application(self.url, store_label="north")

    def transaction(self, conn):
        return full_v1.store_transaction(conn, tenant_id=self.tenant, actor_id=ACTOR)

    def rows(self, query, *args):
        with db.connect(self.url) as conn, self.transaction(conn):
            return conn.execute(query, (self.tenant, *args)).fetchall()

    def ledgers(self):
        return Counter({name: self.rows(f"SELECT count(*) FROM {name} WHERE tenant_id=%s")[0][0]
                        for name in LEDGERS})

    def revise(self):
        with db.connect(self.url) as conn, self.transaction(conn):
            return case_repository.revise_demand(conn, tenant_id=self.tenant, case_id=self.case)

    def book(self, key="book", expected=200):
        status, receipt = _call(self.application, f"/v1/journeys/{self.store['work']}/book", "dev-merchant",
                                method="POST", body=dict(requirements="experience", party_size=2),
                                headers={"HTTP_IDEMPOTENCY_KEY": key})
        assert status == expected, receipt
        return receipt

    def challenge(self, work, actor):
        step, token, option = actor
        status, card = _call(self.application, f"/v1/bookings/{work}/challenge", token, method="POST", body={})
        assert status == 200, card
        request = dict(body={**{k: card[k] for k in ("id", "revision", "payload_hash")}, "option": option},
                       headers={"HTTP_X_APPROVAL_NONCE": card["nonce"], "HTTP_IDEMPOTENCY_KEY": step + work})
        return lambda: _call(self.application, f"/v1/bookings/{work}/{step}", token, method="POST", **request)

    def resolve(self, work, *actors):
        for actor in actors:
            status, result = self.challenge(work, actor)()
            assert status == 200, result
        return result

    def dispatch(self):
        return booking.dispatch(self.url, self.store)

    def supplier_writes(self):
        return self.rows("""SELECT count(*) FROM idempotency_key_record
                            WHERE tenant_id=%s AND operation='offline.provider.booking'""")[0][0]

    def task(self, task_id):
        with db.connect(self.url) as conn, self.transaction(conn):
            return execution_repository.get_execution_task(conn, tenant_id=self.tenant, task_id=task_id)

    def work_status(self, work):
        return self.rows("SELECT status FROM work WHERE tenant_id=%s AND id=%s", work)[0][0]


@pytest.fixture
def shop(sandbox):
    env, admin, app = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    launch(env)
    return Shop(admin, app)


@pytest.mark.parametrize("confirmed", [False, True], ids=["before_confirmation", "before_approval"])
def test_stale_quote_cannot_be_accepted(shop, confirmed):
    work = shop.book()["work_id"]
    if confirmed:
        shop.resolve(work, TRAVELER)
    before = shop.ledgers()
    submit = shop.challenge(work, MERCHANT if confirmed else TRAVELER)
    assert shop.revise() == 2
    # 同一確認重試仍以最新需求判定，不因前次拒絕留下任何可沿用的紀錄。
    for _ in range(2):
        status, problem = submit()
        assert status == 409, problem
    assert shop.ledgers() == before
    assert shop.work_status(work) == "WAITING_DECISION"
    assert shop.dispatch() == shop.supplier_writes() == 0


def test_stale_task_is_cancelled_before_first_dispatch(shop):
    work = shop.book()["work_id"]
    task = shop.resolve(work, TRAVELER, MERCHANT)["task_id"]
    before = shop.ledgers()
    assert shop.revise() == 2
    with pytest.raises(WorkPhaseMismatchError):
        shop.dispatch()
    assert shop.supplier_writes() == 0
    assert (shop.task(task)["status"], shop.work_status(work)) == ("CANCELLED", "CANCELLED")
    assert shop.ledgers() - before == Counter(approval_revocation=1)
    assert shop.dispatch() == shop.supplier_writes() == 0


def test_current_quote_books_once(shop):
    receipt = shop.book()
    work = receipt["work_id"]
    task = shop.resolve(work, TRAVELER, MERCHANT)["task_id"]
    assert shop.dispatch() == shop.supplier_writes() == 1
    assert (shop.task(task)["status"], shop.dispatch(), shop.supplier_writes()) == ("DONE", 0, 1)
    # 改需求不影響已完成的操作，原鍵重送取回原收據，新報價採用新版本。
    assert shop.revise() == 2
    assert shop.book() == receipt
    renewed = shop.book("renewed")["work_id"]
    shop.resolve(renewed, TRAVELER, MERCHANT)
    assert (shop.dispatch(), shop.supplier_writes()) == (1, 2)
