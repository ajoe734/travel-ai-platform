"""手機工作台的必要處理事項。由正式 HTTP 入口核對清單、決定、拒絕與重複送出，寫入結果直接查表。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from db.repository import approval_repository, db
from services.aftercare.service import Aftercare
from services.application.refunds import OriginalPayment
from services.application.runtime import ACTOR, EMPLOYEE, VERIFIED, identity
from services.authorization.canonical_json import payload_hash
from services.conversations.durable import revoke_identity
from tests.db.full_v1_application.decision_shop import LIMIT, DecisionShop, quote_version, second_version
from tests.db.full_v1_booking.test_demand_revision import TRAVELER, wait_until_blocking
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

    def __init__(self, shop, kind, **key):
        self.shop, self.kind = shop, kind
        self.id = shop.booking(**key) if kind == "booking" else shop.refund(**key)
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


def listed_as_changed(case, card):
    """失配的決定仍列在原工作或原試算之下，金額取自原內容，不說旅客已同意，也不說仍可裁量。"""
    status, listed = case.shop.pending()
    assert status == 200, listed
    item, = [i for i in listed["items"] if i["id"] == case.id]
    assert (item["kind"], item["amount"], item["currency"]) == (case.kind, card["amount"], card["currency"])
    assert "已變更" in item["reason"] and "旅客已同意" not in item["reason"] and "需要商家裁量" not in item["reason"]
    return item


def stays_with_the_original(case, card, shown):
    """不能決定的畫面仍是原來那一筆。工作與狀態不得換成失配決策所指的另一個工作。"""
    for key in ("id", "work_id", "work_status", "amount", "currency"):
        assert shown[key] == card[key], key
    assert shown["reason"] == listed_as_changed(case, card)["reason"]
    if case.kind == "refund":
        assert shown["discretionary"] == card["discretionary"]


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
    options = [(o["option_id"], o["description"]) for o in card["options"]]
    assert options == ([("approve", "核准這份訂位")] if case.kind == "booking" else
                       [(APPROVE, "同意本次例外"), (KEEP, "維持原條件")])
    if case.kind == "refund":
        assert f"自動退款上限 {LIMIT} " in card["reason"]
        # 總額與超出上限、真正需要裁量的部分是兩個數字，清單與決定畫面都要看得到。
        assert card["discretionary"] == str(int(card["amount"]) - LIMIT) != card["amount"]
        assert f"{card['discretionary']} {card['currency']}（最小單位）" in card["reason"]
    else:
        assert "discretionary" not in card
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
    shown = case.card()
    assert (shown["status"], "nonce" in shown) == (change.upper(), False)
    for role in ("OPERATOR", "VIEWER"):
        case.shop.role(role)
        shown = case.card()
        assert shown["status"] == change.upper() and not shown["can_decide"], "沒有店長權限時仍要看到實際狀態"
    if change == "expired":
        assert case.shop.pending()[1]["items"] == []


def test_same_content_second_version_is_decided_once(case):
    """商家決策換成內容相同的第二版。舊卡不能送出，重新開啟後照常決定，而且只成立一筆。"""
    shop, old = case.shop, case.card()
    shop.redecide(old["id"])
    before = shop.facts()
    assert case.send(old, key="old-card")[0] == 409
    card = case.card()
    assert (card["status"], card["id"], card["revision"], card["payload_hash"]) == (
        "PENDING", old["id"], 2, old["payload_hash"])
    # 舊確認配新版號、新確認配舊版號或不同內容都不成立。
    assert case.send(dict(card, nonce=old["nonce"]), key="old-nonce")[0] in (403, 409)
    assert case.send(card, key="old-revision", revision=1)[0] == 409
    assert case.send(card, key="other-content", payload_hash="0" * 64)[0] == 409
    assert shop.facts() == before
    cards, gate = [card, *(case.card() for _ in range(3))], Barrier(4)

    def worker(i):
        gate.wait(timeout=10)
        return case.send(cards[i], key=f"tap-{i}")

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(worker, range(4)))
    assert sorted(status for status, _ in results) == [200, 409, 409, 409], results
    after = shop.facts()
    assert len(after["approvals"]) == len(before["approvals"]) + 1
    assert after["tasks"] == before["tasks"] + (case.kind == "booking")
    assert shop.rows("SELECT reviewed_revision FROM approval_record WHERE tenant_id=%s AND decision_id::text=%s",
                     card["id"]) == [(2,)]
    winner = next(i for i, (status, _) in enumerate(results) if status == 200)
    assert case.send(cards[winner], key=f"tap-{winner}") == results[winner]
    assert case.send(old, key="old-card-again")[0] == 409
    assert shop.facts() == after
    assert (case.card()["status"], case.card()["revision"]) == ("APPROVED", 2)
    if case.kind == "booking":
        assert shop.dispatch() == shop.supplier_writes() == 1
        assert (shop.dispatch(), shop.supplier_writes()) == (0, 1)


@pytest.mark.parametrize("change", ["work", "target", "type", "payload", "role", "deadline", "options", "text"])
def test_booking_decision_must_still_belong_to_the_confirmed_quote(shop, change):
    case = Case(shop, "booking")
    card = case.card()
    nonce = shop.redecide(card["id"], **second_version(shop, card["id"], change))
    before = shop.facts()
    status, shown = case.open()
    assert (status, shown.get("status"), "nonce" in shown) == (200, "CHANGED", False), shown
    stays_with_the_original(case, card, shown)
    assert shop.post(f"bookings/{shop.store['work']}/challenge")[0] == 404, "不得改由其他工作開啟"
    # 確認由正式 repository 另外簽發，內容也照目前版本填寫，擋下送出的只剩綁定核對。
    status, result = case.send(dict(shown, nonce=nonce))
    assert status == 409, result
    assert shop.facts() == before
    # facts() 只列訂位與退款的決策，類型不符的第二版不在其中，因此依識別直接查。
    assert shop.rows("""SELECT revision,status,selected_option_id FROM decision_request
        WHERE tenant_id=%s AND id::text=%s ORDER BY revision""", card["id"]) == [
            (1, "SUPERSEDED", None), (2, "PENDING", None)]
    assert shop.dispatch() == shop.supplier_writes() == 0


@pytest.mark.parametrize("change", ["source", "bare", "missing"])
def test_one_mismatched_version_leaves_the_rest_of_the_list_usable(case, change):
    """第二版缺少畫面原因所依據的內容。清單照常開啟，這一筆只能查看，同案的另一筆仍可完成。"""
    shop = case.shop
    other = Case(shop, "refund" if case.kind == "booking" else "booking")
    old, beside = case.card(), other.card()
    nonce = shop.redecide(old["id"], **second_version(shop, old["id"], change))
    before = shop.facts()
    status, listed = shop.pending()
    assert status == 200 and {i["id"] for i in listed["items"]} == {case.id, other.id}, listed
    assert "unavailable" not in listed
    assert next(i for i in listed["items"] if i["id"] == other.id)["reason"] == beside["reason"]
    shown = case.card()
    assert (shown["status"], "nonce" in shown) == ("CHANGED", False)
    stays_with_the_original(case, old, shown)
    for card in (old, dict(shown, nonce=nonce)):
        assert case.send(card, key="stale-" + str(card["revision"]))[0] == 409
    assert shop.facts() == before
    status, receipt = other.send(other.card(), key="beside")
    assert status == 200, receipt
    assert [i["id"] for i in shop.pending()[1]["items"]] == [case.id]
    decided = {row[0]: row[2] for row in shop.facts()["decisions"] if row[2] != "SUPERSEDED"}
    assert (decided[beside["id"]], decided[old["id"]]) == ("APPROVED", "PENDING")


@pytest.mark.parametrize("change", ["same", "amount", "work", "content", "subject", "type"])
def test_card_opened_before_the_quote_was_reissued_keeps_the_consented_quote(shop, change):
    """旅客同意後報價決策換版。舊卡送不出去，重讀仍是旅客同意的那一版，另一筆照常完成。"""
    case, other = Case(shop, "booking"), Case(shop, "refund")
    old = case.card()
    shop.requote(case.id, change)
    before, confirmations, supplied = shop.facts(), shop.confirmations(), shop.supplier_writes()
    status, problem = case.send(old)
    assert (status, problem["code"]) == (409, "VERSION_CONFLICT"), problem
    status, shown = case.open()
    assert (status, shown.get("status"), "nonce" in shown) == (200, "CHANGED", False), shown
    stays_with_the_original(case, old, shown)
    assert (shown["quote_id"], shown["quote"]) == (old["quote_id"], old["quote"])
    assert "unavailable" not in shop.pending()[1]
    assert (shop.facts(), shop.confirmations()) == (before, confirmations)
    status, receipt = other.send(other.card(), key="beside")
    assert status == 200, receipt
    assert (shop.dispatch(), shop.supplier_writes()) == (0, supplied)


def test_quote_moved_to_another_booking_does_not_block_that_booking(shop):
    """換版的報價改指同案的另一筆訂位。兩筆各自認自己的報價，另一筆照常核准。"""
    moved, other = Case(shop, "booking"), Case(shop, "booking", key="another")
    assert moved.id != other.id
    old = moved.card()
    quote, shown = shop.quote(moved.id)
    changed = dict(shown, work_id=other.id)
    shop.redecide(quote, work_id=other.id, display_payload=changed, payload_hash=payload_hash(changed))
    assert moved.send(old, key="moved")[0] == 409
    stays_with_the_original(moved, old, moved.card())
    card = other.card()
    assert (card["status"], card["work_id"]) == ("PENDING", other.id)
    status, receipt = other.send(card, key="another")
    assert status == 200, receipt
    assert shop.dispatch() == shop.supplier_writes() == 1


@pytest.mark.parametrize("change", ["content", "rewritten", "proof"])
def test_unverifiable_quote_is_named_without_blocking_the_rest(shop, change):
    """旅客同意的那一版本身已對不上確認紀錄，沒有可信的金額可以顯示。明示不能使用，不登出，其他待辦照常處理。"""
    broken, other = Case(shop, "booking"), Case(shop, "refund")
    old = broken.card()
    quote, shown = shop.quote(broken.id)
    if change == "proof":
        shop.forge("""DELETE FROM idempotency_key_record WHERE operation='authorization.nonce'
            AND response_snapshot->>'decision_id'=%s""", quote)
    else:
        changed = dict(difference="1") if change == "content" else dict(shown, total_amount_minor_units="1")
        digest = shop.audit("SELECT payload_hash FROM decision_request WHERE tenant_id=%s AND id::text=%s", quote)[0][0]
        shop.forge("UPDATE decision_request SET display_payload=%s,payload_hash=%s WHERE id::text=%s", Jsonb(changed),
                   digest if change == "content" else payload_hash(changed), quote)
    before, confirmations = shop.facts(), shop.confirmations()
    for status, problem in (broken.send(old), broken.open()):
        assert (status, problem["code"]) == (409, "VERSION_CONFLICT") and "無法核對" in problem["detail"], problem
    assert (shop.facts(), shop.confirmations()) == (before, confirmations)
    status, listed = shop.pending()
    assert status == 200, listed
    assert ([i["id"] for i in listed["items"]], listed["unavailable"]) == ([other.id], 1)
    assert other.send(other.card())[0] == 200
    assert shop.pending() == (200, dict(items=[], view_state="READY", unavailable=1))


def test_quote_consented_by_someone_else_is_still_refused(shop):
    """旅客同意的那一版本來就屬於別人時是越權，不改成內容已變更。"""
    case = Case(shop, "booking")
    old, before = case.card(), shop.facts()
    quote, shown = shop.quote(case.id)
    changed = quote_version(shop, shown, "subject")
    shop.forge("UPDATE decision_request SET display_payload=%s,payload_hash=%s WHERE id::text=%s",
               Jsonb(changed["display_payload"]), changed["payload_hash"], quote)
    shop.forge("""UPDATE idempotency_key_record SET request_hash=%s,
        response_snapshot=response_snapshot||jsonb_build_object('payload_hash',%s::text)
        WHERE operation='authorization.nonce' AND response_snapshot->>'decision_id'=%s""",
               changed["payload_hash"], changed["payload_hash"], quote)
    for status, problem in (case.send(old), case.open()):
        assert (status, problem["code"]) == (403, "SCOPE_DENIED"), problem
    assert shop.facts() == before


def test_revoked_traveler_identity_is_shown_as_changed(case):
    """旅客身分在同意後撤回。商家仍看得到這一筆與原因，不能決定，也不會被當成自己的登入失效。"""
    shop, card = case.shop, case.card()
    with db.connect(shop.url) as conn, shop.transaction(conn):
        revoke_identity(conn, tenant_id=shop.tenant, case_id=shop.case, ids=identity(shop.store),
                        revocation_id=str(uuid4()))
    before = shop.facts()
    status, listed = shop.pending()
    assert status == 200 and [i["id"] for i in listed["items"]] == [case.id], listed
    if case.kind == "booking":
        listed_as_changed(case, card)
    status, shown = case.open()
    assert (status, shown.get("status"), "nonce" in shown) == (200, "CHANGED", False), shown
    assert case.send(card)[0] == 409
    assert shop.facts() == before and before["decisions"][-1][2:] == ["PENDING", None]


@pytest.mark.parametrize("change", ["quote", "expiry", "content"])
def test_booking_needs_the_original_traveler_consent(shop, change):
    """旅客同意的是某一版報價。報價決策換版，或同意紀錄與當時的確認不符，商家都不能核准。"""
    case = Case(shop, "booking")
    card = case.card()
    if change == "quote":
        (quote,), = shop.rows("""SELECT id::text FROM decision_request WHERE tenant_id=%s AND work_id::text=%s
                                 AND decision_type='BOOKING_QUOTE_APPROVAL'""", case.id)
        shop.redecide(quote)
    else:
        shop.forge("UPDATE customer_consent SET " + dict(expiry="expires_at=expires_at-interval '1 second'",
                   content="target_hash=repeat('0',64)")[change] + " WHERE tenant_id=%s", shop.tenant)
    before = shop.facts()
    status, result = case.send(card)
    assert status == 409, result
    assert shop.facts() == before and before["decisions"][-1][2:] == ["PENDING", None]
    shown = case.card()
    assert (shown["status"], "nonce" in shown) == ("CHANGED", False)
    stays_with_the_original(case, card, shown)


@pytest.mark.parametrize("option", [APPROVE, KEEP])
@pytest.mark.parametrize("change", ["same", "work", "target", "type", "payload", "role", "deadline", "options",
                                    "swapped"])
def test_refund_decision_must_still_belong_to_the_preview(shop, change, option):
    case = Case(shop, "refund")
    card = case.card()
    nonce = shop.redecide(case.id, **second_version(shop, case.id, change))
    before = shop.facts()
    shown = case.card()
    # 確認由正式 repository 另外簽發，證明擋下送出的是綁定核對，不只是畫面沒有給確認。
    status, result = case.send(dict(card, revision=2, nonce=nonce), option=option)
    if change == "same":
        assert (shown["status"], bool(shown.get("nonce")), status) == ("PENDING", True, 200), result
        return
    assert (shown["status"], "nonce" in shown, status) == ("CHANGED", False, 409), result
    stays_with_the_original(case, card, shown)
    assert shop.facts() == before
    assert shop.rows("""SELECT d.status,d.selected_option_id,(SELECT count(*) FROM approval_record a
        WHERE (a.tenant_id,a.decision_id)=(d.tenant_id,d.id)) FROM decision_request d
        WHERE d.tenant_id=%s AND d.id::text=%s AND d.revision=2""", case.id) == [("PENDING", None, 0)]


def refuses_to_pose_as_the_original(case, card):
    """已處理的決策不屬於這份內容。只說已變更，不顯示它的決定、決定人或選項，舊卡也送不出去。"""
    shop, before, confirmations = case.shop, case.shop.facts(), case.shop.confirmations()
    assert case.send(card, key="old-card")[0] == 409
    for role in ("MANAGER", "VIEWER"):
        shop.role(role)
        shown = case.card()
        assert (shown["status"], shown["selected_option_id"], shown["decided_by"], shown["options"]) == (
            "CHANGED", None, None, []), shown
        assert "nonce" not in shown and "已變更" in shown["reason"]
        for key in ("id", "work_id", "work_status", "amount", "currency"):
            assert shown[key] == card[key], key
    shop.role("MANAGER")
    assert (shop.facts(), shop.confirmations()) == (before, confirmations)


@pytest.mark.parametrize("change,option", [(change, option) for option in (APPROVE, KEEP)
                                           for change in ("work", "target", "type", "swapped")])
def test_decided_refund_of_another_version_is_not_shown_as_the_original(shop, change, option):
    case = Case(shop, "refund")
    card = case.card()
    shop.redecide(case.id, **second_version(shop, case.id, change))
    shop.settle(case.id, option)
    refuses_to_pose_as_the_original(case, card)
    assert shop.traveler_refund(case.id)[0] == 409
    assert (shop.refund_worker(), shop.facts()["refunds"]) == (0, [])


@pytest.mark.parametrize("change", ["work", "target", "type", "text"])
def test_approved_booking_of_another_version_is_not_shown_as_the_original(shop, change):
    case = Case(shop, "booking")
    card = case.card()
    shop.redecide(card["id"], **second_version(shop, card["id"], change))
    shop.settle(card["id"], "approve")
    refuses_to_pose_as_the_original(case, card)
    assert shop.dispatch() == shop.supplier_writes() == 0


def _approve_second_refund_revision(shop, preview_id, *, mismatch=None):
    with db.connect(shop.url) as conn, shop.transaction(conn):
        plan, digest, now = conn.execute("""SELECT preview_payload,payload_hash,clock_timestamp()::text FROM remedy_preview
            WHERE tenant_id=%s AND id::text=%s""", (shop.tenant, preview_id)).fetchone()
        source = plan["source"]
        item = str(uuid4()) if mismatch == "scope" else source["item"]
        policy = source["policy_version"] + "-other" if mismatch == "policy" else source["policy_version"]
        approval_repository.approve_decision(conn, tenant_id=shop.tenant, decision_id=preview_id, reviewed_revision=2,
            selected_option_id=APPROVE, approval_id=str(uuid4()), approved_by=EMPLOYEE, verified_actor_ref=VERIFIED,
            approved_payload=plan, payload_hash=digest, policy_version=policy, approved_at=now,
            scope_manifest=[{"item_id": item}], expires_at=source["expires_at"])


@pytest.mark.parametrize("change", ["work", "target", "type", "swapped"])
def test_traveler_cannot_continue_from_an_unrelated_approval(shop, change):
    """核准紀錄本身有效，但決策已不屬於這份試算。不得收下旅客確認後才在執行時失敗。"""
    case = Case(shop, "refund")
    shop.redecide(case.id, **second_version(shop, case.id, change))
    _approve_second_refund_revision(shop, case.id)
    status, problem = shop.traveler_refund(case.id)
    assert status == 409, problem
    assert (shop.refund_worker(), shop.facts()["refunds"]) == (0, [])
    if change == "swapped":
        return  # 售後服務只核對選項識別，說明由受理端與 worker 送出前的核對擋下。
    # 受理時的核對與售後服務執行前的核對對同一筆決策結論相同，兩邊不會各自放寬。
    source = OriginalPayment(shop.store, shop.url)
    with db.connect(shop.url) as conn:
        with conn.transaction():
            conn.execute("SELECT set_config('app.actor_id',%s,false)", (ACTOR,))
        with pytest.raises(ValueError, match="例外決策不符"):
            Aftercare(source, source).execute(conn, tenant_id=shop.tenant, actor=ACTOR, preview=case.id)


@pytest.mark.parametrize("stage", ["confirm", "dispatch"])
@pytest.mark.parametrize("mismatch", ["scope", "policy", None], ids=["other-item", "other-policy", "matching"])
def test_refund_requires_current_approval_for_the_preview_item_and_policy(shop, stage, mismatch):
    """同一試算換版，原批准仍在。旅客確認及首次派送都須核對現版批准的補救項目與政策。"""
    case = Case(shop, "refund")
    assert case.send(case.card())[0] == 200
    status, card = case.open("dev-traveler")
    assert status == 200 and card["nonce"]

    def confirm():
        body = {**{k: card[k] for k in ("id", "revision", "payload_hash")}, "option": "accept"}
        return shop.post(case.path + "confirm", "dev-traveler", body,
                         X_APPROVAL_NONCE=card["nonce"], IDEMPOTENCY_KEY="traveler-" + case.id)

    accepted = (200, dict(preview_id=case.id, status="ACCEPTED"))
    if stage == "dispatch":
        assert confirm() == accepted

    # 第一版已核准，直接追加同內容的新決策，不修改既有批准或旅客收據。
    with db.connect(shop.url) as conn, shop.transaction(conn):
        first = approval_repository.get_decision_request(conn, tenant_id=shop.tenant, decision_id=case.id)
        assert (first["revision"], first["status"]) == (1, "APPROVED")
        fields = ("work_id", "decision_type", "options", "payload_hash", "target_revision",
                  "expires_at", "requested_role", "display_payload")
        approval_repository.create_decision_request(conn, tenant_id=shop.tenant, decision_id=case.id,
                                                    revision=2, **{k: first[k] for k in fields})
    _approve_second_refund_revision(shop, case.id, mismatch=mismatch)

    if stage == "confirm":
        if mismatch:
            assert case.open("dev-traveler")[0] == 409
            assert confirm()[0] == 409
        else:
            assert confirm() == accepted

    # 已受理的同意保留原收據。批准不符時不得新增補救、退款任務或原收款方的退款紀錄。
    sent = int(mismatch is None)
    assert (shop.refund_worker(), shop.refund_worker()) == (sent, 0)
    assert shop.facts()["refunds"] == (["SUCCEEDED"] if sent else [])
    assert shop.rows("""SELECT
        (SELECT count(*) FROM idempotency_key_record i WHERE i.tenant_id=p.tenant_id
            AND i.operation='authorization.offline-refund' AND i.idempotency_key=p.id::text),
        (SELECT count(*) FROM remedy_action a WHERE a.tenant_id=p.tenant_id AND a.preview_id=p.id),
        (SELECT count(*) FROM execution_task t WHERE t.tenant_id=p.tenant_id AND t.operation='aftercare.refund'),
        (SELECT count(*) FROM idempotency_key_record i WHERE i.tenant_id=p.tenant_id
            AND i.operation='offline.provider.refund')
        FROM remedy_preview p WHERE p.tenant_id=%s AND p.id::text=%s""", case.id) == [
            (int(stage == "dispatch" or mismatch is None), sent, sent, sent)]


LOCKS = dict(
    budget="""SELECT pg_advisory_xact_lock(hashtextextended(
        'aftercare:'||tenant_id::text||':'||(preview_payload#>>'{source,budget}'),0))
        FROM remedy_preview WHERE id::text=%s""",
    decision="SELECT 1 FROM decision_request WHERE id::text=%s FOR UPDATE",
    authority="""SELECT pg_advisory_xact_lock(hashtextextended('authorization:'||tenant_id::text,0))
        FROM decision_request WHERE id::text=%s LIMIT 1""",
    case="""SELECT 1 FROM case_record WHERE id=(SELECT w.case_id FROM work w JOIN decision_request d
        ON (d.tenant_id,d.work_id)=(w.tenant_id,w.id) WHERE d.id::text=%s) FOR UPDATE""")


def wait_past_deadline(shop, decision, lock, operation):
    """期限前開始等另一交易的鎖，期限後才取得。"""
    shop.expire(decision, "5 seconds")
    with ThreadPoolExecutor(1) as pool, psycopg.connect(**shop.admin) as holder:
        holder.execute(LOCKS[lock], (decision,))
        waiting = pool.submit(operation)
        wait_until_blocking(holder)
        assert holder.execute("SELECT expires_at>clock_timestamp() FROM decision_request WHERE id::text=%s",
                              (decision,)).fetchone()[0], "須在期限前就開始等候"
        holder.execute("SELECT pg_sleep_until(expires_at+interval '0.1 second') FROM decision_request WHERE id::text=%s",
                       (decision,))
    return waiting.result(timeout=10)


def refused_after_waiting(case, lock, option):
    shop, card, before = case.shop, case.card(), case.shop.facts()
    status, result = wait_past_deadline(
        shop, card["id"], lock, lambda: case.send(card, option=option) if option else case.open())
    if option:
        assert status == 409, result
    else:
        assert (status, result["status"], "nonce" in result) == (200, "EXPIRED", False)
    assert shop.facts() == before and before["decisions"][-1][2:] == ["PENDING", None]
    assert case.card()["status"] == "EXPIRED"
    assert shop.pending()[1]["items"] == []


@pytest.mark.parametrize("lock,option", [("budget", APPROVE), ("budget", KEEP), ("budget", None),
                                         ("decision", APPROVE), ("decision", KEEP)])
def test_refund_deadline_reached_while_waiting_for_a_lock_is_refused(shop, lock, option):
    refused_after_waiting(Case(shop, "refund"), lock, option)


@pytest.mark.parametrize("lock,option", [("case", "approve"), ("case", None), ("decision", "approve")])
def test_booking_deadline_reached_while_waiting_for_a_lock_is_refused(shop, lock, option):
    refused_after_waiting(Case(shop, "booking"), lock, option)


def test_traveler_challenge_expires_while_waiting_for_case_lock(shop):
    receipt = shop.book()
    work = receipt["work_id"]
    submit = shop.challenge(work, TRAVELER)
    nonces = "SELECT count(*) FROM idempotency_key_record WHERE tenant_id=%s AND operation='authorization.nonce'"
    issued, before = shop.rows(nonces), shop.ledgers()
    status, shown = wait_past_deadline(
        shop, receipt["decision_id"], "case", lambda: shop.post(f"bookings/{work}/challenge", TRAVELER[1]))
    assert (status, shown["consent_status"], "nonce" in shown) == (200, "EXPIRED", False)
    assert shop.rows(nonces) == issued
    assert submit()[0] == 409
    assert shop.ledgers() == before and shop.work_status(work) == "WAITING_DECISION"
    assert shop.dispatch() == shop.supplier_writes() == 0


@pytest.mark.parametrize("kind,lock,option", [
    ("refund", "budget", APPROVE), ("refund", "budget", KEEP), ("refund", "budget", None),
    ("refund", "decision", APPROVE), ("refund", "decision", KEEP), ("refund", "case", None),
    ("refund", "authority", None), ("refund", "authority", APPROVE),
    ("booking", "case", "approve"), ("booking", "case", None), ("booking", "decision", "approve"),
    ("booking", "authority", None), ("booking", "authority", "approve")])
def test_membership_expiring_while_waiting_for_a_lock_is_refused(shop, kind, lock, option):
    """資格在等鎖期間自然到期，決定的期限仍有效。查不到任何資料時是沒有權限，不是伺服器錯誤或查無此筆。"""
    case = Case(shop, kind)
    card, before, confirmations = case.card(), shop.facts(), shop.confirmations()
    shop.forge("UPDATE store_membership SET expires_at=clock_timestamp()+interval '5 seconds' WHERE tenant_id=%s", shop.tenant)
    with ThreadPoolExecutor(1) as pool, psycopg.connect(**shop.admin) as holder:
        holder.execute(LOCKS[lock], (card["id"],))
        waiting = pool.submit(case.send, card, option=option) if option else pool.submit(case.open)
        wait_until_blocking(holder)
        assert holder.execute("SELECT bool_and(expires_at>clock_timestamp()) FROM store_membership WHERE tenant_id=%s",
                              (shop.tenant,)).fetchone()[0], "須在資格到期前就開始等候"
        holder.execute("""SELECT pg_sleep_until(max(expires_at)+interval '0.1 second') FROM store_membership
                          WHERE tenant_id=%s""", (shop.tenant,))
    status, problem = waiting.result(timeout=10)
    assert (status, problem["code"]) == (403, "SCOPE_DENIED"), problem
    for value in (card["reason"], card["evidence_summary"], card["payload_hash"]):
        assert value not in str(problem)
    assert case.open()[0] == shop.pending()[0] == 403
    assert (shop.facts(), shop.confirmations()) == (before, confirmations)
    # 恢復資格後同一張卡仍可決定，證明先前沒有寫入，也不是因為決定到期。
    shop.forge("UPDATE store_membership SET expires_at=NULL WHERE tenant_id=%s", shop.tenant)
    status, receipt = case.send(card)
    assert status == 200, receipt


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
    assert shown["status"] == "PENDING" and not shown["can_decide"] and "nonce" not in shown
    assert case.send(card)[0] == 403
    case.shop.role("MANAGER")
    case.shop.leave()
    assert case.open()[0] == case.send(card)[0] == case.shop.pending()[0] == 403
    case.shop.application._sessions.revoke("dev-merchant")
    assert case.open()[0] == case.send(card)[0] == case.shop.pending()[0] == 401
    assert case.shop.facts() == before and before["decisions"][-1][2:] == ["PENDING", None]


def test_store_role_limits_who_decides_not_what_is_shown(case):
    """同一份內容只換店內角色。狀態與內容不變，只有店長拿得到確認並能送出。"""
    old, before = case.card(), case.shop.facts()
    content = {k: v for k, v in old.items() if k not in ("nonce", "can_decide")}
    for role in ("MANAGER", "OPERATOR", "VIEWER", "MANAGER"):
        case.shop.role(role)
        shown, manager = case.card(), role == "MANAGER"
        assert (shown["status"], shown["can_decide"], "nonce" in shown) == ("PENDING", manager, manager), role
        assert {k: v for k, v in shown.items() if k not in ("nonce", "can_decide")} == content, role
        assert [i["id"] for i in case.shop.pending()[1]["items"]] == [case.id], role
        if not manager:
            for option in ("approve",) if case.kind == "booking" else (APPROVE, KEEP):
                assert case.send(old, key=role + option, option=option)[0] == 403, role
    assert case.shop.facts() == before
    assert case.send(old)[0] == 200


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


@pytest.mark.parametrize("withdrawn", ["approval", "OPERATOR", "VIEWER"])
def test_withdrawn_authority_stops_the_refund_after_traveler_consent(shop, withdrawn):
    case = Case(shop, "refund")
    assert case.send(case.card())[0] == 200
    assert shop.traveler_refund(case.id)[0] == 200
    if withdrawn != "approval":
        shop.role(withdrawn)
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
