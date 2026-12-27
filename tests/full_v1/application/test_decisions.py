"""必要處理事項的 HTTP 邊界與畫面內容。不連資料庫，寫入結果由 tests/db/full_v1_application/test_decisions_http.py 核對。"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.aftercare.decision import apply_policy
from services.authorization.canonical_json import payload_hash
from tests.full_v1.application.test_http_entrypoint import app, call


@pytest.mark.parametrize("token,path,expected", [
    ("merchant", "/v1/decisions", (422, "CAPABILITY_UNAVAILABLE")),
    ("merchant", "/v1/decisions?case=other", (400, "INVALID_REQUEST")),
    ("traveler", "/v1/decisions", (403, "SCOPE_DENIED")),
    ("partner", "/v1/decisions", (403, "SCOPE_DENIED")),
    (None, "/v1/decisions", (401, "SESSION_INVALID")),
])
def test_pending_list_boundary(token, path, expected):
    status, problem, _ = call(app(), "GET", path, token=token)
    assert (status, problem["code"]) == expected


@pytest.mark.parametrize("token,step", [("traveler", "decide"), ("partner", "decide"), ("partner", "challenge"),
                                        ("merchant", "confirm")])
def test_refund_steps_stay_with_their_own_subject(token, step):
    target = app()
    target._journey = SimpleNamespace()  # 沒有 store 與 repository，越過邊界就會失敗。
    status, problem, _ = call(target, "POST", f"/v1/refunds/x/{step}", token=token, body={})
    assert (status, problem["code"]) == (403, "SCOPE_DENIED")


def refund_payload(limit=1000, remaining=None, conflict=False):
    """需不需要決定與需裁量額由正式的 apply_policy 計算，不另外填寫。"""
    return apply_policy(dict(
        order=dict(order_id="order-1", currency="TWD", payment=dict(captured=3600, refunded=0, reserved=0)),
        source=dict(amount=3600, ticket=dict(state="UNUSED"), policy_version="v1", limit=limit, conflict=conflict,
                    budget_limit=5000, evidence="payment-1", segment="original")), remaining)


@pytest.mark.parametrize("policy,texts,discretionary", [
    (dict(), ["超出自動退款上限 1000 TWD（最小單位）"], "2600"),
    (dict(limit=3600, remaining=200), ["超出剩餘的退款預算 200 TWD（最小單位）", "自動退款上限 3600 TWD（最小單位）"], "3400"),
    # 兩個限制都超出時，需裁量額依較低的上限計算，兩個限制都要列出，數字才對得起來。
    (dict(remaining=2000), ["超出剩餘的退款預算 2000 TWD（最小單位）", "自動退款上限 1000 TWD（最小單位）"], "2600"),
    (dict(conflict=True), ["政策互相矛盾", "自動退款上限 1000 TWD（最小單位）"], "3600"),
])
def test_refund_reason_comes_from_the_reviewed_policy_result(policy, texts, discretionary):
    from services.application.decisions import content
    shown = content("AFTERCARE_EXCEPTION", refund_payload(**policy))
    for text in (*texts, f"{discretionary} TWD（最小單位）需要商家裁量"):
        assert text in shown["reason"]
    assert shown["discretionary"] == discretionary
    assert (shown["amount"], shown["currency"]) == ("3600", "TWD")
    assert "已收 3600 TWD（最小單位）" in shown["evidence_summary"] and "票券未使用" in shown["evidence_summary"]
    assert "旅客確認" in shown["impact"]


@pytest.mark.parametrize("descriptions,expected", [
    (("同意本次例外", "維持原條件"), True),
    (("維持原條件", "同意本次例外"), False),
    (("同意本次例外", "同意本次例外"), False),
    (("同意本次例外", None), False),
])
def test_refund_option_text_must_match_what_the_option_does(descriptions, expected):
    """店長看說明作決定，送出的是識別。兩者配對不同就不是原決策，識別與順序相同也不算。"""
    from services.application.refunds import bound
    plan, deadline = refund_payload(), "2099-12-20T12:00:00+00:00"
    plan["order"].update(work_id="work-1", revision=1)
    plan["source"].update(expires_at=deadline)
    digest = payload_hash(plan)
    options = [dict(option_id=o, description=text) if text else dict(option_id=o)
               for o, text in zip(("APPROVE_EXCEPTION", "KEEP_ORIGINAL"), descriptions)]
    assert bound(dict(decision_type="AFTERCARE_EXCEPTION", work_id=dict(id="work-1"), target_revision=1, payload_hash=digest,
                      display_payload=plan, requested_role="MERCHANT", expires_at=deadline, options=options),
                 plan, digest) is expected


@pytest.mark.parametrize("status", ["PENDING", "APPROVED", "REJECTED", "SUPERSEDED"])
@pytest.mark.parametrize("visible", [True, False], ids=["work-visible", "nothing-visible"])
def test_view_is_refused_without_any_store_role(status, visible):
    """核對途中店內身分已收回。資格到期後資料列也一併查不到，兩種情況都是沒有權限。"""
    from services.application import decisions

    def execute(query, args=None):
        row = (datetime.now(timezone.utc),) if "clock_timestamp()" in query and not args else (
            ("RUNNING",) if visible and "FROM work " in query else None)
        return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [])

    decision = dict(tenant_id="store", id="d-1", status=status, revision=1, payload_hash="0" * 64, options=[],
                    expires_at="2099-12-20T12:00:00+00:00")
    with pytest.raises(PermissionError):
        decisions.view(SimpleNamespace(execute=execute), decision, "work-1", lambda matched: {}, True, lambda: True, "actor-1")


@pytest.mark.parametrize("member", [True, False])
def test_database_refusal_is_a_lost_membership_only_when_it_is_gone(member):
    """寫入被據點限制拒絕時重新核對資格。資格仍在就是資料庫授權設定錯誤，不得蓋成沒有權限。"""
    from contextlib import contextmanager
    from psycopg.errors import InsufficientPrivilege
    from services.application import decisions
    opened = []

    @contextmanager
    def short_tx(tenant):
        opened.append(tenant)
        if len(opened) > 1 and not member:
            raise PermissionError("store access denied")
        yield "conn"

    with pytest.raises(InsufficientPrivilege if member else PermissionError):
        with decisions.member_tx(SimpleNamespace(short_tx=short_tx), "store"):
            raise InsufficientPrivilege
    assert opened == ["store", "store"]


@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("status,shown_as", [("APPROVED", "APPROVED"), ("REVOKED", "REVOKED"), ("REJECTED", "REJECTED"),
                                             ("SUPERSEDED", "SUPERSEDED")])
def test_decided_view_belongs_to_the_original_only_when_bound(status, shown_as, bound):
    """已處理的決策仍要屬於這份內容，才能顯示它的狀態、選項與決定人。"""
    from services.application import decisions
    actor = dict(actor_kind="EMPLOYEE", actor_id="actor-1")

    def execute(query, args):
        row = (actor, status == "REVOKED") if "approval_record" in query else (
            (actor,) if "idempotency_key_record" in query else ("RUNNING",))
        return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [("MANAGER",)])

    options = [dict(option_id="KEEP_ORIGINAL", description="維持原條件")]
    decision = dict(tenant_id="store", id="d-1", status="APPROVED" if status == "REVOKED" else status, revision=2,
                    payload_hash="0" * 64, options=options, selected_option_id="KEEP_ORIGINAL",
                    expires_at="2099-12-20T12:00:00+00:00")
    shown = decisions.view(SimpleNamespace(execute=execute), decision, "work-1", lambda matched: dict(matched=matched),
                           bound, lambda: pytest.fail("已處理的決定不重算內容"), "actor-1")
    decided_by = None if status == "SUPERSEDED" else "actor-1"
    assert (shown["matched"], shown["status"], shown["options"], shown["selected_option_id"], shown["decided_by"]) == (
        (True, shown_as, options, "KEEP_ORIGINAL", decided_by) if bound else (False, "CHANGED", [], None, None))


def test_mismatched_refund_does_not_claim_it_can_still_be_decided():
    from services.application.decisions import content
    plan = refund_payload()
    shown, changed = content("AFTERCARE_EXCEPTION", plan), content("AFTERCARE_EXCEPTION", plan, matched=False)
    assert "已變更" in changed["reason"] and "需要商家裁量" not in changed["reason"]
    assert "不會" in changed["impact"] and "旅客確認" not in changed["impact"]
    assert {k: changed[k] for k in changed if k not in ("reason", "impact")} == {
        k: shown[k] for k in shown if k not in ("reason", "impact")}


APPROVE_BOOKING = dict(option_id="approve", description="核准這份訂位")


@pytest.mark.parametrize("changes,expected", [
    (dict(), True),
    (dict(revision=2), True),  # 版本不是固定值，內容相同的新版仍可決定。
    (dict(expires_at="2099-12-20T11:00:00+00:00"), True),
    (dict(expires_at="2099-12-20T13:00:00+00:00"), False),
    (dict(decision_type="AUTHORITY_GRANT"), False),
    (dict(work_id=dict(tenant_id="store", id="work-2")), False),
    (dict(target_revision=2), False),
    (dict(payload_hash="0" * 64), False),
    (dict(display_payload=dict(quote="other")), False),
    (dict(requested_role="CUSTOMER"), False),
    (dict(options=[dict(APPROVE_BOOKING, description="不核准")]), False),
    (dict(options=[APPROVE_BOOKING, dict(option_id="decline", description="不核准")]), False),
])
def test_booking_decision_is_bound_to_the_confirmed_quote_not_to_a_revision(changes, expected):
    from services.application.booking import BookingAuthority
    work, deadline = dict(tenant_id="store", id="work-1"), "2099-12-20T12:00:00+00:00"
    target = dict(work_id=work, target_revision=1, expires_at=deadline, quote="quote-1")
    decision = dict(decision_type="BOOKING_APPROVAL", revision=1, work_id=work, target_revision=1, expires_at=deadline,
                    payload_hash=payload_hash(target), display_payload=target, requested_role="EMPLOYEE",
                    options=[APPROVE_BOOKING])
    assert BookingAuthority.bound(SimpleNamespace(target=target), {**decision, **changes}) is expected


@pytest.mark.parametrize("value,expected", [(None, 3600), ("1000", 1000), ("9000", 3600)])
def test_refund_limit_can_only_be_lowered(monkeypatch, value, expected):
    from services.application.refunds import automatic_limit
    monkeypatch.delenv("FV1_DEV_REFUND_LIMIT", raising=False)
    if value:
        monkeypatch.setenv("FV1_DEV_REFUND_LIMIT", value)
    assert automatic_limit(3600) == expected
