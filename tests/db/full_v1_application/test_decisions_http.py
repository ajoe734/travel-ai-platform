"""手機工作台的必要處理事項。由正式 HTTP 入口核對清單、決定、拒絕與重複送出，寫入結果直接查表。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest

from tests.db.full_v1_application.decision_shop import LIMIT, DecisionShop
from tests.db.full_v1_integration.test_dev_bootstrap import launch, mark, sandbox  # noqa: F401

APPROVE, KEEP = "APPROVE_EXCEPTION", "KEEP_ORIGINAL"


@pytest.fixture
def shop(sandbox, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FV1_DEV_REFUND_LIMIT", str(LIMIT))
    env, admin, app = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    launch(env)
    return DecisionShop(admin, app)


class Case:
    """同一組案例分別套用到訂位與退款，兩者走各自既有的確認入口。"""

    def __init__(self, shop, kind):
        self.shop, self.kind = shop, kind
        self.id = shop.booking() if kind == "booking" else shop.refund()
        self.path = f"{kind}s/{self.id}/"
        self.option = "approve" if kind == "booking" else APPROVE

    def open(self, token="dev-merchant"):
        return self.shop.post(self.path + "challenge", token)

    def card(self):
        status, card = self.open()
        assert status == 200, card
        return card

    def send(self, card, key="decide", token="dev-merchant", option=None, **changes):
        body = {**{k: card[k] for k in ("id", "revision", "payload_hash")}, "option": option or self.option, **changes}
        return self.shop.post(self.path + ("approve" if self.kind == "booking" else "decide"), token, body,
                              X_APPROVAL_NONCE=card["nonce"], IDEMPOTENCY_KEY=key)


@pytest.fixture(params=["booking", "refund"])
def case(shop, request):
    return Case(shop, request.param)


def test_pending_list_and_card_show_reason_evidence_impact_amount_and_deadline(case):
    status, listed = case.shop.pending()
    assert status == 200 and listed["view_state"] == "READY"
    item, = listed["items"]
    assert (item["kind"], item["id"]) == (case.kind, case.id)
    card = case.card()
    for key in ("reason", "amount", "currency", "expires_at"):
        assert item[key] == card[key]
    assert card["status"] == "PENDING" and card["can_decide"] and card["nonce"]
    assert card["reason"] and card["evidence_summary"] and card["impact"]
    amount, = case.shop.rows("""SELECT total_amount_minor_units::text,total_currency FROM order_record
                                WHERE tenant_id=%s ORDER BY created_at DESC LIMIT 1""")
    assert (card["amount"], card["currency"]) == amount
    options = [o["option_id"] for o in card["options"]]
    assert options == (["approve"] if case.kind == "booking" else [APPROVE, KEEP])
    if case.kind == "refund":
        assert f"自動退款上限 {LIMIT} " in card["reason"]
    # 查看本身不改變任何決定。
    assert case.shop.facts()["decisions"][-1][2:] == ["PENDING", None]


def test_decision_is_recorded_once_and_replay_returns_the_same_receipt(case):
    before, card = case.shop.facts(), case.card()
    status, receipt = case.send(card)
    assert status == 200, receipt
    after = case.shop.facts()
    assert len(after["approvals"]) == len(before["approvals"]) + 1
    assert after["tasks"] == before["tasks"] + (case.kind == "booking")
    assert after["decisions"][-1][2:] == ["APPROVED", case.option]
    # 原鍵原內容取回原收據。換鍵、換選項或沿用已用過的確認都不成立。
    assert case.send(card) == (200, receipt)
    assert case.send(card, key="again")[0] == 409
    assert case.send(card, payload_hash="0" * 64)[0] == 409
    assert case.shop.facts() == after
    shown = case.card()
    assert (shown["status"], shown["selected_option_id"]) == ("APPROVED", case.option)
    assert shown["decided_by"] and "nonce" not in shown
    assert case.shop.pending()[1] == dict(items=[], view_state="EMPTY")


def test_parallel_submissions_accept_only_one(case):
    before = case.shop.facts()
    cards, gate = [case.card() for _ in range(4)], Barrier(4)

    def worker(i):
        gate.wait(timeout=10)
        return case.send(cards[i], key=f"tap-{i}")[0]

    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(worker, range(4))) == [200, 409, 409, 409]
    after = case.shop.facts()
    assert len(after["approvals"]) == len(before["approvals"]) + 1
    assert after["tasks"] == before["tasks"] + (case.kind == "booking")


@pytest.mark.parametrize("change", ["expired", "changed"])
def test_expired_or_changed_content_is_refused_and_shown(case, change, monkeypatch):
    card = case.card()
    if change == "expired":
        case.shop.expire(card["id"])
    elif case.kind == "booking":
        case.shop.revise()
    else:
        monkeypatch.setenv("FV1_DEV_REFUND_LIMIT", str(LIMIT - 1))
    before = case.shop.facts()
    status, problem = case.send(card)
    assert status == 409, problem
    assert case.shop.facts() == before and before["decisions"][-1][2:] == ["PENDING", None]
    assert case.card()["status"] == change.upper()
    case.shop.role("OPERATOR")
    shown = case.card()
    assert shown["status"] == change.upper() and not shown["can_decide"], "沒有店長權限時仍要看到實際狀態"
    if change == "expired":
        assert case.shop.pending()[1]["items"] == []


def test_wrong_binding_or_confirmation_is_refused(case):
    card, before = case.card(), case.shop.facts()
    for changes in (dict(payload_hash="0" * 64), dict(revision=2), dict(revision=True), dict(id=case.shop.store["work"])):
        assert case.send(card, **changes)[0] == 409, changes
    assert case.send(card, option="not-an-option")[0] in (400, 409)
    assert case.send(dict(card, nonce="not-issued"))[0] in (403, 409)
    assert case.send(dict(card, nonce=""))[0] == 400
    assert case.send(card, key=" ")[0] == 400
    assert case.send(card, note="多的欄位")[0] == 400
    assert case.shop.facts() == before
    assert case.send(card)[0] == 200


def test_revoked_or_unauthorized_actor_cannot_decide(case):
    card, before = case.card(), case.shop.facts()
    for token in ("dev-traveler", "dev-partner", "dev-no-scope"):
        assert case.send(card, token=token)[0] == 403, token
        assert case.shop.pending(token)[0] == 403, token
    case.shop.role("OPERATOR")
    shown = case.card()
    assert shown["status"] == "PENDING" and not shown["can_decide"]
    assert case.send(card)[0] == 403
    case.shop.role("MANAGER")
    case.shop.leave()
    assert case.open()[0] == case.send(card)[0] == case.shop.pending()[0] == 403
    case.shop.application._sessions.revoke("dev-merchant")
    assert case.open()[0] == case.send(card)[0] == case.shop.pending()[0] == 401
    assert case.shop.facts() == before and before["decisions"][-1][2:] == ["PENDING", None]


def test_other_store_sees_neither_the_list_nor_the_card(case):
    from services.application.__main__ import create_dev_application
    from tests.db.full_v1_application.test_application_postgres import _call

    south, before = create_dev_application(case.shop.url, store_label="south"), case.shop.facts()
    assert _call(south, "/v1/decisions", "dev-merchant") == (200, dict(items=[], view_state="EMPTY"))
    status, problem = _call(south, f"/v1/{case.path}challenge", "dev-merchant", method="POST", body={})
    assert (status, problem["code"]) == (404, "WORK_NOT_FOUND")
    assert case.shop.facts() == before


def test_approved_refund_still_needs_the_traveler_and_runs_once(shop):
    case = Case(shop, "refund")
    assert shop.traveler_refund(case.id)[0] == 409, "商家尚未決定"
    assert case.send(case.card())[1] == dict(status="WAITING_CONSENT", preview_id=case.id)
    assert (shop.refund_worker(), shop.facts()["refunds"]) == (0, []), "旅客尚未確認"
    assert shop.traveler_refund(case.id)[1]["status"] == "ACCEPTED"
    assert (shop.refund_worker(), shop.refund_worker()) == (1, 0)
    assert shop.facts()["refunds"] == ["SUCCEEDED"]


def test_keeping_the_original_terms_refunds_nothing(shop):
    case, before = Case(shop, "refund"), shop.facts()["approvals"]
    card = case.card()
    status, receipt = case.send(card, option=KEEP)
    assert (status, receipt["status"]) == (200, "KEPT_ORIGINAL")
    assert case.send(card, option=KEEP) == (status, receipt)
    assert case.send(card, key="changed-mind")[0] == 409
    shown = case.card()
    assert (shown["status"], shown["selected_option_id"]) == ("REJECTED", KEEP) and shown["decided_by"]
    assert shop.traveler_refund(case.id)[0] == 409
    assert (shop.refund_worker(), shop.facts()["refunds"], shop.facts()["approvals"]) == (0, [], before)


@pytest.mark.parametrize("withdrawn", ["approval", "manager"])
def test_withdrawn_authority_stops_the_refund_after_traveler_consent(shop, withdrawn):
    case = Case(shop, "refund")
    assert case.send(case.card())[0] == 200
    assert shop.traveler_refund(case.id)[0] == 200
    if withdrawn == "manager":
        shop.role("OPERATOR")
    else:
        shop.forge("""INSERT INTO approval_revocation (tenant_id,id,approval_id,revoked_by,reason,effective_at)
            SELECT tenant_id,gen_random_uuid(),id,approved_by,'商家撤回',clock_timestamp() FROM approval_record
            WHERE decision_id::text=%s""", case.id)
        assert case.card()["status"] == "REVOKED"
    assert (shop.refund_worker(), shop.facts()["refunds"]) == (0, [])


def test_automatic_refund_keeps_the_original_flow(shop, monkeypatch):
    monkeypatch.delenv("FV1_DEV_REFUND_LIMIT")
    preview = shop.refund()
    assert shop.pending()[1]["items"] == []
    assert shop.post(f"refunds/{preview}/challenge")[0] == 403
    assert shop.traveler_refund(preview)[0] == 200
    assert (shop.refund_worker(), shop.facts()["refunds"]) == (1, ["SUCCEEDED"])
