"""必要處理事項的 HTTP 邊界與畫面內容。不連資料庫，寫入結果由 tests/db/full_v1_application/test_decisions_http.py 核對。"""
from types import SimpleNamespace

import pytest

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


def refund_payload(**rule):
    return dict(order=dict(order_id="order-1", currency="TWD", payment=dict(captured=3600, refunded=0, reserved=0)),
                source=dict(amount=3600, ticket=dict(state="UNUSED"), policy_version="v1"),
                decision=dict(total="3600", **rule))


@pytest.mark.parametrize("rule,text", [
    (dict(reason="OVER_LIMIT", limit="1000"), "超出自動退款上限 1000 TWD（最小單位）"),
    (dict(reason="OVER_BUDGET", limit="1000", budget_remaining="200"), "超出剩餘的退款預算 200 TWD（最小單位）"),
    (dict(reason="POLICY_CONFLICT", limit="1000"), "政策互相矛盾"),
])
def test_refund_reason_comes_from_the_reviewed_policy_result(rule, text):
    from services.application.decisions import content
    shown = content("AFTERCARE_EXCEPTION", refund_payload(**rule))
    assert text in shown["reason"]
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
