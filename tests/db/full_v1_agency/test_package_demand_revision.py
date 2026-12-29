"""改需求後，組合報價的受理、確認與供應詢價都不得沿用舊版本。

由正式應用入口受理、報價、確認與詢價，只有供應來源為合成。需求改版與真人接手使用正式 repository。
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from connectors.mocks.services import SupplierMock
from db.repository import case_repository, db, outbox_inbox_repository
from services.agency import service
from services.application import package_consent, packages
from services.application.offers import offers
from services.application.runtime import ACTOR
from services.authorization.canonical_json import payload_hash
from services.authorization.service import AuthorizationService
from services.execution import engine
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_booking.test_demand_revision import TRAVELER, Shop, wait_until_blocking
from tests.db.full_v1_integration.test_dev_bootstrap import launch, mark, sandbox

UNUSABLE = pytest.mark.parametrize("value", [None, "1", True], ids=["missing", "text", "boolean"])


class PackageShop(Shop):
    def request(self, key="package"):
        status, receipt = _call(self.application, f"/v1/journeys/{self.store['work']}/book", "dev-merchant",
                                method="POST", body=dict(requirements="agency", party_size=2),
                                headers={"HTTP_IDEMPOTENCY_KEY": key})
        assert status == 200, receipt
        return receipt["work_id"]

    def consume(self):
        return packages.consume(self.url, self.store, ACTOR, "TWD")

    def follow_up(self):
        packages.follow_up(self.url, self.store)

    def package(self, key="package", *, confirmed=False):
        work = self.request(key)
        assert self.consume() == 1
        if confirmed:
            assert self.resolve(work, TRAVELER)["status"] == "WAITING_SUPPLY"
        return work

    def decisions(self, work):
        return self.rows("SELECT status,display_payload FROM decision_request WHERE tenant_id=%s AND work_id=%s", work)

    def event(self, work):
        row, = self.rows("""SELECT payload,published_at IS NOT NULL FROM outbox_event
                            WHERE tenant_id=%s AND aggregate_id=%s AND event_type=%s""", work, packages.REQUEST)
        return row

    def quotes(self):
        return self.rows("SELECT count(*) FROM quote_snapshot WHERE tenant_id=%s")[0][0]

    def inquiries(self):
        """供應端收到的詢價。每一分項的來源紀錄與它同一交易寫入。"""
        return sorted(key for key, in self.rows("""SELECT idempotency_key FROM idempotency_key_record
                      WHERE tenant_id=%s AND operation='offline.provider.agency'"""))

    def supplied(self, work):
        return sum(status == "CONFIRMED" and proof is not None for status, proof in self.rows(
            """SELECT DISTINCT ON (id) status,evidence_id FROM supply_item
               WHERE tenant_id=%s AND work_id=%s ORDER BY id,revision DESC""", work))

    def view(self, work, conn=None, **change):
        if conn is None:
            with db.connect(self.url) as conn:
                return self.view(work, conn, **change)
        return service.process(conn, tenant_id=self.tenant, actor_id=ACTOR, case_id=self.case, work_id=work,
                               lead=timedelta(minutes=5), **change)

    def events(self, work, kind):
        return [payload for payload, in self.rows(
            "SELECT payload FROM work_event WHERE tenant_id=%s AND work_id=%s AND event_type=%s", work, kind)]


@pytest.fixture
def shop(sandbox):
    env, admin, app = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    launch(env)
    return PackageShop(admin, app)


def crash_after_inquiry(shop, monkeypatch):
    """供應端已收到詢價、結果尚未寫回 Work 時中斷。"""
    with monkeypatch.context() as crash:
        def lost(*args, **kwargs):
            raise RuntimeError("simulated process crash")
        crash.setattr(packages.work_repository, "create_completion_evidence", lost)
        with pytest.raises(RuntimeError, match="simulated process crash"):
            shop.follow_up()


def test_revision_is_recorded_from_intake_to_decision(shop):
    assert shop.revise() == 2
    work = shop.package()
    payload, settled = shop.event(work)
    assert settled and type(payload["demand_revision"]) is int
    issued, = shop.events(work, service.PACKAGE)
    (status, shown), = shop.decisions(work)
    assert payload["demand_revision"] == issued["package"]["demand_revision"] == shown["demand_revision"] == 2
    assert status == "PENDING" and shown == issued["package"]
    assert payload_hash(dict(shown, demand_revision=3)) != payload_hash(shown)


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
    assert [row[0] for row in shop.decisions(work)] == ["PENDING"]
    shop.follow_up()
    assert shop.inquiries() == []
    # 新需求重新報價後照常確認與詢價。
    renewed = shop.package("renewed", confirmed=True)
    shop.follow_up()
    assert (len(shop.inquiries()), shop.supplied(renewed), shop.supplied(work)) == (1, 1, 0)


def test_same_confirmation_key_replays_after_revision(shop):
    work = shop.package()
    submit = shop.challenge(work, TRAVELER)
    saved = submit()
    assert saved[0] == 200
    before = shop.ledgers()
    shop.revise()
    assert submit() == saved and shop.ledgers() == before


def assert_requote_required(shop, work):
    assert shop.work_status(work) == "CANCELLED"
    assert (shop.decisions(work), shop.events(work, service.PACKAGE), shop.supplied(work)) == ([], [], 0)
    cancelled, = shop.events(work, "work.cancelled")
    assert "重新報價" in cancelled["reason"]
    assert shop.rows("SELECT cancellation FROM work WHERE tenant_id=%s AND id=%s", work) == [(cancelled,)]
    assert shop.event(work)[1]


def test_revision_before_quote_cancels_only_that_request(shop):
    stale = shop.request("stale")
    assert shop.revise() == 2
    current = shop.request("current")
    before = shop.quotes()
    assert shop.consume() == 2
    assert_requote_required(shop, stale)
    # 同輪較晚的請求照常報價，兩個事件都已結清。
    assert [row[0] for row in shop.decisions(current)] == ["PENDING"]
    assert shop.quotes() - before == 5 and shop.event(current)[1]
    assert shop.consume() == 0


def test_interrupted_cancellation_is_repeated_as_a_whole(shop, monkeypatch):
    work = shop.request()
    shop.revise()
    with monkeypatch.context() as crash:
        def lost(*args, **kwargs):
            raise RuntimeError("simulated process crash")
        crash.setattr(packages.outbox_inbox_repository, "mark_outbox_published", lost)
        with pytest.raises(RuntimeError, match="simulated process crash"):
            shop.consume()
    assert (shop.work_status(work), shop.event(work)[1]) == ("RUNNING", False)
    assert shop.consume() == 1
    assert_requote_required(shop, work)


def test_quote_issued_before_revision_is_settled_not_cancelled(shop, monkeypatch):
    """組合已提交、事件未結清時改需求。只結清事件，由確認階段拒絕舊版本。"""
    work = shop.request()
    with monkeypatch.context() as crash:
        def lost(*args, **kwargs):
            raise RuntimeError("simulated process crash")
        crash.setattr(packages.outbox_inbox_repository, "mark_outbox_published", lost)
        with pytest.raises(RuntimeError, match="simulated process crash"):
            shop.consume()
    submit = shop.challenge(work, TRAVELER)
    shop.revise()
    assert (shop.consume(), shop.consume()) == (1, 0)
    assert (len(shop.decisions(work)), shop.work_status(work)) == (1, "RUNNING")
    assert submit()[0] == 409


@UNUSABLE
def test_unusable_intake_revision_requires_new_quote(shop, monkeypatch, value):
    append = outbox_inbox_repository.append_outbox_event

    def legacy(conn, **row):
        if row["event_type"] == packages.REQUEST:
            row["payload"] = dict(row["payload"], demand_revision=value)
            if value is None:
                del row["payload"]["demand_revision"]
        return append(conn, **row)

    with monkeypatch.context() as old:
        old.setattr(outbox_inbox_repository, "append_outbox_event", legacy)
        work = shop.request()
    assert shop.consume() == 1
    assert_requote_required(shop, work)
    assert shop.consume() == 0


@UNUSABLE
@pytest.mark.parametrize("stage", ["confirm", "inquiry"])
def test_unusable_quoted_revision_requires_new_quote(shop, monkeypatch, stage, value):
    """重建舊版留下的組合。案件版本沒有變動，只有紀錄內的版本不可用。"""
    compose = service.compose

    def legacy(*args, **kwargs):
        package = dict(compose(*args, **kwargs), demand_revision=value)
        if value is None:
            del package["demand_revision"]
        return package

    with monkeypatch.context() as old:
        old.setattr(service, "compose", legacy)
        work = shop.package()
    if stage == "inquiry":
        with monkeypatch.context() as old:
            old.setattr(package_consent, "demand_is_current", lambda *args: True)
            shop.resolve(work, TRAVELER)
    before = shop.ledgers()
    if stage == "confirm":
        status, problem = shop.challenge(work, TRAVELER)()
        assert status == 409, problem
    shop.follow_up()
    assert shop.view(work)["state"].required_consent is not None
    assert shop.ledgers() == before and shop.inquiries() == []


@pytest.mark.parametrize("missing", ["approval", "decision", "both"])
def test_missing_consent_only_verifies_sent_item(shop, monkeypatch, missing):
    work = shop.package(confirmed=True)
    assert shop.view(work)["state"].required_consent is None
    crash_after_inquiry(shop, monkeypatch)
    sent = shop.inquiries()
    assert (len(sent), shop.supplied(work)) == (1, 0)

    # 保留實際批准索引與另一筆完整資料，僅模擬 repository 的可空回傳。
    with monkeypatch.context() as gap:
        if missing in ("approval", "both"):
            gap.setattr(service.approvals, "get_approval_record", lambda *args, **kwargs: None)
        if missing in ("decision", "both"):
            gap.setattr(service.approvals, "get_decision_request", lambda *args, **kwargs: None)
        gap.setattr(SupplierMock, "request", lambda *args, **kwargs: pytest.fail("缺件不得送出詢價"))
        assert shop.view(work)["state"].required_consent
        shop.follow_up()
        shop.follow_up()
        assert shop.inquiries() == sent and shop.supplied(work) == 1
        assert shop.work_status(work) == "RUNNING" and not shop.events(work, "work.completed")
    shop.follow_up()
    assert (len(shop.inquiries()), shop.supplied(work)) == (2, 2)


def test_sent_item_is_verified_after_revision_and_others_are_not_sent(shop, monkeypatch):
    work = shop.package(confirmed=True)
    shop.follow_up()
    crash_after_inquiry(shop, monkeypatch)
    sent = shop.inquiries()
    assert (len(sent), shop.supplied(work)) == (2, 1)
    assert shop.revise() == 2
    with monkeypatch.context() as calls:
        def resent(*args, **kwargs):
            pytest.fail("改需求後不得再向供應端送出")
        calls.setattr(SupplierMock, "request", resent)
        for _ in range(3):
            shop.follow_up()
    # 已送出的分項以原操作鍵留存結果，其餘三項仍未送出。
    view = shop.view(work)
    assert shop.inquiries() == sent and shop.supplied(work) == 2
    assert sorted(r["operation"] for r in view["results"].values() if r["status"] == "CONFIRMED") == sent
    assert view["state"].required_consent is not None
    assert (shop.work_status(work), shop.events(work, "work.completed")) == ("RUNNING", [])


def test_fully_supplied_stale_package_is_not_completed_or_promised(shop, monkeypatch):
    work = shop.package(confirmed=True)
    for _ in range(4):
        shop.follow_up()
    crash_after_inquiry(shop, monkeypatch)
    shop.revise()
    for _ in range(2):
        shop.follow_up()
    view = shop.view(work)
    assert shop.supplied(work) == len(shop.inquiries()) == 5
    assert (shop.work_status(work), shop.events(work, "work.completed")) == ("RUNNING", [])
    item, result = next(iter(view["results"].items()))
    promise = dict(event_id="promise", item=item, kind="PROMISED", operation=result["operation"],
                   revision=result["revision"], evidence_id="unused", quote_hash=service.request_hash(view["package"]))
    with pytest.raises(ValueError, match="旅客同意"):
        shop.view(work, event=promise)
    assert not any("PROMISED" in row for row in shop.view(work)["results"].values())


def test_revision_before_completion_keeps_work_open(shop, monkeypatch):
    """最後一項已回寫、尚未結案時改需求，結案前的同意重驗必須拒絕。"""
    work = shop.package(confirmed=True)
    for _ in range(4):
        shop.follow_up()
    finish = packages._finish_inquiry

    def revised(*args):
        shop.revise()
        return finish(*args)

    monkeypatch.setattr(packages, "_finish_inquiry", revised)
    shop.follow_up()
    assert shop.supplied(work) == 5
    assert (shop.work_status(work), shop.events(work, "work.completed")) == ("RUNNING", [])


def test_current_package_completes(shop):
    work = shop.package(confirmed=True)
    for _ in range(5):
        assert shop.work_status(work) == "RUNNING"
        shop.follow_up()
    assert (shop.work_status(work), shop.supplied(work), len(shop.inquiries())) == ("COMPLETED", 5, 5)
    # 完成後改需求不改寫結果。
    shop.revise()
    shop.follow_up()
    assert (shop.work_status(work), len(shop.inquiries())) == ("COMPLETED", 5)


@pytest.mark.parametrize("sent", [False, True], ids=["unsent", "sent"])
def test_expired_package_only_verifies_sent_item(shop, monkeypatch, sent):
    """改需求後報價接著到期，已送出的詢價仍有人查核，未送出的不補送。"""
    def expiring(store, instant, currency):
        # 以十五分鐘前的讀值報價，有效期只剩數秒。
        return offers(store, instant - timedelta(minutes=14, seconds=55), currency)

    with monkeypatch.context() as short:
        short.setattr(packages, "offers", expiring)
        work = shop.package(confirmed=True)
    if sent:
        crash_after_inquiry(shop, monkeypatch)
    shop.revise()
    with db.connect(shop.url) as conn, shop.transaction(conn):
        conn.execute("SELECT pg_sleep(greatest(0, extract(epoch FROM max(expires_at)-clock_timestamp())+0.1)) "
                     "FROM decision_request WHERE tenant_id=%s AND work_id=%s", (shop.tenant, work))
    for _ in range(2):
        shop.follow_up()
    assert (len(shop.inquiries()), shop.supplied(work), shop.work_status(work)) == (int(sent), int(sent), "RUNNING")


# 以下案例各用兩個連線，先確認一方真的在等另一方持有的鎖，再放行。


def test_confirmation_waits_for_uncommitted_revision(shop):
    work = shop.package()
    before = shop.ledgers()
    submit = shop.challenge(work, TRAVELER)
    with db.connect(shop.url) as conn, ThreadPoolExecutor(1) as pool:
        with shop.transaction(conn):
            case_repository.revise_demand(conn, tenant_id=shop.tenant, case_id=shop.case)
            pending = pool.submit(submit)
            wait_until_blocking(conn)
        status, problem = pending.result(timeout=10)
    assert status == 409, problem
    assert shop.ledgers() == before


def test_revision_waits_for_uncommitted_confirmation(shop, monkeypatch):
    work = shop.package()
    submit = shop.challenge(work, TRAVELER)
    record, revisions = AuthorizationService.record_customer_consent, []
    with ThreadPoolExecutor(1) as pool:

        def while_confirmation_holds_case(self, **kwargs):
            revisions.append(pool.submit(shop.revise))
            wait_until_blocking(self.repository.conn)
            return record(self, **kwargs)

        monkeypatch.setattr(AuthorizationService, "record_customer_consent", while_confirmation_holds_case)
        status, accepted = submit()
        assert status == 200, accepted
        revision, = revisions
        assert revision.result(timeout=10) == 2
    # 同意先提交而保留，但供應詢價在改版之後，仍不得送出。
    assert [row[0] for row in shop.decisions(work)] == ["APPROVED"]
    shop.follow_up()
    assert shop.inquiries() == []


def test_first_inquiry_waits_for_uncommitted_revision(shop, monkeypatch):
    """同意已核對、來源紀錄尚未寫入時改需求，由來源交易內的核對攔下。"""
    work = shop.package(confirmed=True)
    observe, sending = packages._observe_supplier, []
    with ThreadPoolExecutor(1) as pool:

        def during_revision(*args, send):
            sending.append(send)
            with db.connect(shop.url) as conn:
                with shop.transaction(conn):
                    case_repository.revise_demand(conn, tenant_id=shop.tenant, case_id=shop.case)
                    pending = pool.submit(observe, *args, send=send)
                    wait_until_blocking(conn)
            return pending.result(timeout=10)

        monkeypatch.setattr(packages, "_observe_supplier", during_revision)
        shop.follow_up()
    assert sending == [True]
    assert (shop.inquiries(), shop.supplied(work), shop.work_status(work)) == ([], 0, "RUNNING")


def test_revision_waits_for_uncommitted_first_inquiry(shop, monkeypatch):
    work = shop.package(confirmed=True)
    request, current = SupplierMock.request, service.booking_demand_is_current
    checked, revisions = [], []
    with ThreadPoolExecutor(1) as pool:

        def remember(conn, *args):
            checked.append(conn)
            return current(conn, *args)

        def while_inquiry_holds_case(self, *args):
            revisions.append(pool.submit(shop.revise))
            wait_until_blocking(checked[-1])
            return request(self, *args)

        monkeypatch.setattr(service, "booking_demand_is_current", remember)
        monkeypatch.setattr(SupplierMock, "request", while_inquiry_holds_case)
        shop.follow_up()
        revision, = revisions
        assert revision.result(timeout=10) == 2
        # 先送出的一項留存結果，其餘不再送出。
        shop.follow_up()
    assert (len(revisions), len(shop.inquiries()), shop.supplied(work)) == (1, 1, 1)
    assert shop.work_status(work) == "RUNNING"


def take_over(shop, conn, work):
    engine.take_over_work(conn, tenant_id=shop.tenant, case_id=shop.case, work_id=work,
                          new_owner=dict(actor_kind="EMPLOYEE", actor_id=ACTOR), reason="查核",
                          now=datetime.now(timezone.utc).isoformat())


def test_take_over_and_agency_process_lock_case_before_work(shop, monkeypatch):
    """真人接手先改案件再寫 Work。組合流程若先鎖 Work，兩者會互等而死結。"""
    work = shop.package(confirmed=True)
    lock, claimed = case_repository.take_over_ownership, []
    with db.connect(shop.url) as conn, ThreadPoolExecutor(1) as pool:

        def while_case_is_locked(*args, **kwargs):
            revision = lock(*args, **kwargs)
            claimed.append(pool.submit(shop.view, work))
            wait_until_blocking(conn)
            return revision

        monkeypatch.setattr(case_repository, "take_over_ownership", while_case_is_locked)
        with shop.transaction(conn):
            take_over(shop, conn, work)
        view, = claimed
        assert view.result(timeout=10)["state"].required_consent is None
    assert len(shop.events(work, "work.taken_over")) == 1


def test_take_over_waits_for_agency_process(shop, monkeypatch):
    work = shop.package(confirmed=True)
    consent, claimed = service._consent, []

    def claim():
        with db.connect(shop.url) as conn, shop.transaction(conn):
            take_over(shop, conn, work)

    with db.connect(shop.url) as conn, ThreadPoolExecutor(1) as pool:

        def while_process_holds_locks(*args):
            claimed.append(pool.submit(claim))
            wait_until_blocking(conn)
            return consent(*args)

        monkeypatch.setattr(service, "_consent", while_process_holds_locks)
        assert shop.view(work, conn)["state"].required_consent is None
        pending, = claimed
        pending.result(timeout=10)
    assert len(shop.events(work, "work.taken_over")) == 1
