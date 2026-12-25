"""改需求後，組合報價的受理、確認與供應詢價都不得沿用舊版本。

由正式應用入口受理、報價、確認與詢價，只有供應來源為合成。需求改版使用正式 repository。
"""
import psycopg
import pytest

from services.application import packages
from services.application.runtime import ACTOR
from tests.db.full_v1_booking.test_demand_revision import TRAVELER, Shop
from tests.db.full_v1_integration.test_dev_bootstrap import launch, mark, sandbox


class PackageShop(Shop):
    def request(self, key="package"):
        status, receipt = self.call(key)
        assert status == 200, receipt
        return receipt["work_id"]

    def call(self, key):
        from tests.db.full_v1_application.test_application_postgres import _call
        return _call(self.application, f"/v1/journeys/{self.store['work']}/book", "dev-merchant", method="POST",
                     body=dict(requirements="agency", party_size=2), headers={"HTTP_IDEMPOTENCY_KEY": key})

    def consume(self):
        return packages.consume(self.url, self.store, ACTOR, "TWD")

    def follow_up(self):
        packages.follow_up(self.url, self.store)

    def package(self):
        work = self.request()
        assert self.consume() == 1
        return work

    def decision(self, work):
        return self.rows("SELECT status,display_payload FROM decision_request WHERE tenant_id=%s AND work_id=%s", work)

    def inquiries(self):
        return self.rows("""SELECT count(*) FROM idempotency_key_record
                            WHERE tenant_id=%s AND operation='offline.provider.agency'""")[0][0]


@pytest.fixture
def shop(sandbox):
    env, admin, app = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    launch(env)
    return PackageShop(admin, app)


def test_stale_package_cannot_be_confirmed(shop):
    work = shop.package()
    before = shop.ledgers()
    submit = shop.challenge(work, TRAVELER)
    assert shop.revise() == 2
    # 同一確認重試仍以最新需求判定，不因前次拒絕留下任何可沿用的紀錄。
    for _ in range(2):
        status, problem = submit()
        assert status == 409, problem
    assert shop.ledgers() == before
    assert [row[0] for row in shop.decision(work)] == ["PENDING"]
    shop.follow_up()
    assert shop.inquiries() == 0


def test_consented_package_sends_no_inquiry_after_revision(shop):
    work = shop.package()
    shop.resolve(work, TRAVELER)
    assert shop.revise() == 2
    shop.follow_up()
    assert shop.inquiries() == 0
    assert shop.work_status(work) == "RUNNING"


def test_revision_between_intake_and_quote_is_not_quoted(shop):
    work = shop.request()
    assert shop.revise() == 2
    assert shop.consume() == 1
    assert shop.decision(work) == []
