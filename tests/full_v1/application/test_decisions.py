"""必要處理事項的 HTTP 邊界與畫面內容。不連資料庫，寫入結果由 tests/db/full_v1_application/test_decisions_http.py 核對。"""
from types import SimpleNamespace

import pytest

from services.aftercare.decision import apply_policy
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


@pytest.mark.parametrize("value,expected", [(None, 3600), ("1000", 1000), ("9000", 3600)])
def test_refund_limit_can_only_be_lowered(monkeypatch, value, expected):
    from services.application.refunds import automatic_limit
    monkeypatch.delenv("FV1_DEV_REFUND_LIMIT", raising=False)
    if value:
        monkeypatch.setenv("FV1_DEV_REFUND_LIMIT", value)
    assert automatic_limit(3600) == expected
