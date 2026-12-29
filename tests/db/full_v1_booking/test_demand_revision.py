"""改需求後，旅客確認、商家核准與首次派送都不得沿用舊報價。

由正式應用入口走完接單、確認與核准，只有供應來源為合成。需求改版使用正式 repository。
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
import pytest

from db.repository import approval_repository, case_repository, db, execution_repository, full_v1
from services.application import booking
from services.application.__main__ import create_dev_application
from services.application.runtime import ACTOR, prepare
from services.authorization.canonical_json import payload_hash
from services.authorization.policy import target_hash
from services.fulfillment import service as fulfillment_service
from services.fulfillment.errors import WorkPhaseMismatchError
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_integration.test_dev_bootstrap import launch, mark, sandbox
from tests.db.test_fulfillment_workflow import SESSION_ID, _accept_and_approve, connector, fulfillment

TRAVELER, MERCHANT = ("confirm", "dev-traveler", "accept"), ("approve", "dev-merchant", "approve")
LEDGERS = ("customer_consent", "approval_record", "approval_revocation", "execution_authorization",
           "authorization_use", "execution_task", "execution_attempt")
AT, CHECK = "2026-12-01T00:10:00+00:00", "2026-12-01T00:12:00+00:00"
STALE = "demand revision"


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
        result = None
        for actor in actors:
            status, result = self.challenge(work, actor)()
            assert status == 200, result
        return result

    def dispatch(self):
        if hasattr(self.application._booking, "dispatch"):
            return self.application._booking.dispatch(self.tenant)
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


def test_same_confirmation_key_replays_after_revision(shop):
    work = shop.book()["work_id"]
    submit = shop.challenge(work, TRAVELER)
    saved = submit()
    assert saved[0] == 200
    before = shop.ledgers()
    shop.revise()
    assert submit() == saved and shop.ledgers() == before


def wait_until_blocking(conn):
    """另一連線確實在等本交易持有的鎖，才繼續提交。"""
    deadline = monotonic() + 10
    while not conn.execute("""SELECT count(*) FROM pg_locks
                              WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))""").fetchone()[0]:
        assert monotonic() < deadline, "另一交易未等候目前持有的鎖"
        sleep(0.01)


@pytest.mark.parametrize("confirmed", [False, True], ids=["confirmation", "approval"])
def test_acceptance_waits_for_uncommitted_revision(shop, confirmed):
    work = shop.book()["work_id"]
    if confirmed:
        shop.resolve(work, TRAVELER)
    before = shop.ledgers()
    submit = shop.challenge(work, MERCHANT if confirmed else TRAVELER)
    with db.connect(shop.url) as conn, ThreadPoolExecutor(1) as pool:
        with shop.transaction(conn):
            case_repository.revise_demand(conn, tenant_id=shop.tenant, case_id=shop.case)
            pending = pool.submit(submit)
            wait_until_blocking(conn)
        status, problem = pending.result(timeout=10)
    assert status == 409, problem
    assert shop.ledgers() == before


@pytest.mark.parametrize("value", [None, "1", True], ids=["missing", "text", "boolean"])
@pytest.mark.parametrize("stage", ["confirm", "approve", "dispatch"])
def test_unusable_recorded_revision_requires_new_quote(shop, monkeypatch, stage, value):
    """重建舊版留下的決策。前面階段略過新檢查，只驗證受測階段，且案件版本沒有變動。

    旅客與商家開啟時也核對需求版本，先取得舊的確認，再以正式檢查驗證重開、送出與派送。
    """
    create = approval_repository.create_decision_request

    def legacy(conn, **row):
        if row["decision_type"] == "BOOKING_QUOTE_APPROVAL":
            shown = dict(row["display_payload"], demand_revision=value)
            if value is None:
                del shown["demand_revision"]
            shown["confirmation_target_hash"] = target_hash(
                fulfillment_service._booking_snapshot(shown, row["decision_id"]))
            row.update(display_payload=shown, payload_hash=payload_hash(shown))
        return create(conn, **row)

    with monkeypatch.context() as old:
        old.setattr(approval_repository, "create_decision_request", legacy)
        work = shop.book()["work_id"]
    lock = fulfillment_service.lock_booking_owner
    current = booking.booking_demand_is_current
    with monkeypatch.context() as old:
        old.setattr(booking, "booking_demand_is_current",
                    lambda conn, tenant, p: current(conn, tenant, dict(p, demand_revision=1)))
        for module in (booking, fulfillment_service):
            old.setattr(module, "lock_booking_owner", lambda *args: lock(*args[:4], 1))
        earlier = {"confirm": (), "approve": (TRAVELER,), "dispatch": (TRAVELER, MERCHANT)}[stage]
        passed = shop.resolve(work, *earlier)
        if stage != "dispatch":
            actor = TRAVELER if stage == "confirm" else MERCHANT
            submit = shop.challenge(work, actor)
    before = shop.ledgers()
    if stage == "dispatch":
        with pytest.raises(WorkPhaseMismatchError, match=STALE):
            shop.dispatch()
        assert (shop.task(passed["task_id"])["status"], shop.work_status(work)) == ("CANCELLED", "CANCELLED")
        assert shop.ledgers() - before == Counter(approval_revocation=1)
    else:
        status, card = _call(shop.application, f"/v1/bookings/{work}/challenge", actor[1], method="POST", body={})
        field, expected = ("consent_status", "UNAVAILABLE") if stage == "confirm" else ("status", "CHANGED")
        assert (status, card[field]) == (200, expected) and "nonce" not in card
        status, problem = submit()
        assert status == 409, problem
        assert shop.ledgers() == before
        assert shop.work_status(work) == "WAITING_DECISION"
    assert shop.dispatch() == shop.supplier_writes() == 0


@pytest.fixture
def case(conn, tenant_a, case_factory):
    return case_factory(tenant_a)


def revise(conn, tenant, case):
    with db.tenant_transaction(conn, tenant):
        return case_repository.revise_demand(conn, tenant_id=tenant, case_id=case)


def accept(fulfillment, conn, tenant, case, **revision):
    with db.tenant_transaction(conn, tenant):
        return fulfillment.accept_order(
            conn, tenant_id=tenant, case_id=case, product_id=SESSION_ID, party_size=2,
            principal=dict(actor_kind="CUSTOMER", actor_id=str(uuid4())),
            decision_expires_at="2026-12-01T01:00:00+00:00", now="2026-12-01T00:00:00+00:00", **revision)


def task_status(conn, tenant, task):
    with db.tenant_transaction(conn, tenant):
        row = execution_repository.get_execution_task(conn, tenant_id=tenant, task_id=task["id"])
        effective = approval_repository.approval_is_effective(
            conn, tenant_id=tenant, approval_id=task["request_snapshot"]["approval_id"], now=AT)
        return row["status"], effective


def test_accepted_revision_is_part_of_the_confirmed_target(conn, tenant_a, case, fulfillment):
    assert revise(conn, tenant_a, case) == 2
    accepted = accept(fulfillment, conn, tenant_a, case, expected_demand_revision=2)
    with db.tenant_transaction(conn, tenant_a):
        shown = approval_repository.get_decision_request(
            conn, tenant_id=tenant_a, decision_id=accepted["decision_id"])["display_payload"]
    snapshot = fulfillment_service._booking_snapshot(shown, accepted["decision_id"])
    assert shown["demand_revision"] == snapshot["demand_revision"] == 2
    assert target_hash(snapshot) == shown["confirmation_target_hash"]
    assert target_hash(dict(snapshot, demand_revision=3)) != shown["confirmation_target_hash"]


@pytest.mark.parametrize("expected", [1, 3, "2", None])
def test_wrong_expected_revision_creates_nothing(conn, tenant_a, case, fulfillment, expected):
    assert revise(conn, tenant_a, case) == 2
    with pytest.raises(WorkPhaseMismatchError, match=STALE):
        accept(fulfillment, conn, tenant_a, case, expected_demand_revision=expected)
    with pytest.raises(TypeError, match="expected_demand_revision"):
        accept(fulfillment, conn, tenant_a, case)
    with db.tenant_transaction(conn, tenant_a):
        for name in ("work", "quote_snapshot", "order_record", "decision_request"):
            assert conn.execute(f"SELECT count(*) FROM {name} WHERE tenant_id=%s", (tenant_a,)).fetchone() == (0,)


def test_old_quote_can_still_be_declined(conn, tenant_a, case, fulfillment):
    accepted = accept(fulfillment, conn, tenant_a, case, expected_demand_revision=1)
    revise(conn, tenant_a, case)
    with db.tenant_transaction(conn, tenant_a):
        declined = fulfillment.approve_consent(
            conn, tenant_id=tenant_a, work_id=accepted["work"]["id"], decision_id=accepted["decision_id"],
            expected_revision=1, selected_option_id="decline", approved_by=accepted["work"]["principal"],
            verified_actor_ref="decline", scope_manifest=[], approved_at=AT, now=AT)
    assert (declined["work"]["status"], declined["task"]) == ("CANCELLED", None)


def test_stale_revision_does_not_withdraw_the_original_intent(conn, tenant_a, case, fulfillment):
    """呼叫端須先讀到現行需求。版本不符時整筆修訂不生效，由後續派送取消過期任務。"""
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case)
    revise(conn, tenant_a, case)

    def replace(expected):
        with db.tenant_transaction(conn, tenant_a):
            return fulfillment.revise_booking(
                conn, tenant_id=tenant_a, work_id=accepted["work"]["id"], task_id=approved["task"]["id"],
                product_id=SESSION_ID, party_size=3, principal=accepted["work"]["principal"],
                decision_expires_at="2026-12-01T01:00:00+00:00", now=AT, expected_demand_revision=expected)

    with pytest.raises(WorkPhaseMismatchError, match=STALE):
        replace(1)
    assert task_status(conn, tenant_a, approved["task"]) == ("NEW", True)
    assert replace(2)["replacement"]["work"]["status"] == "WAITING_DECISION"
    assert task_status(conn, tenant_a, approved["task"]) == ("CANCELLED", False)


def test_stale_task_is_cancelled_while_quote_source_is_down(conn, tenant_a, case, fulfillment, connector):
    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case)
    revise(conn, tenant_a, case)
    fulfillment.catalog.readings.clear()
    dispatch = dict(tenant_id=tenant_a, task_id=approved["task"]["id"], holder="worker", now=AT)
    with pytest.raises(WorkPhaseMismatchError, match=STALE):
        fulfillment.dispatch_booking(conn, **dispatch)
    assert task_status(conn, tenant_a, approved["task"]) == ("CANCELLED", False)
    assert fulfillment.dispatch_booking(conn, **dispatch)["outcome"] == "CANCELLED_BEFORE_DISPATCH"
    assert connector.query_availability(SESSION_ID)["booked"] == 0


def test_dispatched_booking_reconciles_after_revision(conn, tenant_a, case, fulfillment, connector):
    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case)
    scope = dict(tenant_id=tenant_a, task_id=approved["task"]["id"], holder="worker")
    assert fulfillment.dispatch_booking(conn, **scope, now=AT, simulate_timeout=True)["outcome"] == "UNKNOWN"
    revise(conn, tenant_a, case)
    assert fulfillment.reconcile_booking(conn, **scope, now=CHECK)["outcome"] == "SUCCEEDED"
    assert connector.query_availability(SESSION_ID)["booked"] == 2


def test_revision_commits_before_dispatch(conn, tenant_a, case, fulfillment, connector):
    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case)
    with ThreadPoolExecutor(1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            assert case_repository.revise_demand(conn, tenant_id=tenant_a, case_id=case) == 2
            pending = pool.submit(fulfillment.dispatch_booking, None, tenant_id=tenant_a,
                                  task_id=approved["task"]["id"], holder="worker", now=AT)
            wait_until_blocking(conn)
        with pytest.raises(WorkPhaseMismatchError, match=STALE):
            pending.result(timeout=10)
    assert connector.query_availability(SESSION_ID)["booked"] == 0
    assert task_status(conn, tenant_a, approved["task"]) == ("CANCELLED", False)


def test_dispatch_commits_before_revision(conn, tenant_a, case, fulfillment, connector):
    _, approved = _accept_and_approve(fulfillment, conn, tenant_a, case)
    scope = dict(tenant_id=tenant_a, task_id=approved["task"]["id"], holder="worker")
    authority, revisions = fulfillment._authority_factory, []
    with ThreadPoolExecutor(1) as pool:

        def while_dispatch_holds_case(worker, tenant):
            revisions.append(pool.submit(revise, conn, tenant_a, case))
            wait_until_blocking(worker)
            return authority(worker, tenant)

        fulfillment._authority_factory = while_dispatch_holds_case
        # 停在外部寫入之後、結果入庫之前。原任務須保留給查核，不得取消或重送。
        with pytest.raises(RuntimeError, match="simulated process crash"):
            fulfillment.dispatch_booking(None, **scope, now=AT, simulate_crash_after_external=True)
        revision, = revisions
        assert revision.result(timeout=10) == 2
    assert task_status(conn, tenant_a, approved["task"]) == ("EXECUTING", True)
    assert fulfillment.reconcile_booking(conn, **scope, now=CHECK)["outcome"] == "SUCCEEDED"
    assert connector.query_availability(SESSION_ID)["booked"] == 2
