"""FV1-APP：WSGI 入口只接受驗證後的 context，並共用 Workbench 讀模型。"""
from __future__ import annotations

from io import BytesIO
from wsgiref.util import setup_testing_defaults

from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository


TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ACTOR = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000002"}
NOW = "2026-12-20T01:00:00+00:00"


def app() -> Application:
    merchant = AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    partner = AuthenticatedContext(TENANT, {"actor_kind": "PARTNER", "actor_id": "p-1"}, "PARTNER",
                                   frozenset({"workbench:read", "partner:workbench:read"}))
    traveler = AuthenticatedContext(TENANT, {"actor_kind": "CUSTOMER", "actor_id": "guest-1"}, "TRAVELER",
                                    frozenset({"traveler:work:read"}))
    return Application(sessions=StaticSessionResolver({"merchant": merchant, "partner": partner, "traveler": traveler}),
                       workbench=WorkbenchService(repository=InMemoryWorkbenchRepository()), clock=lambda: NOW,
                       traveler_work=lambda _ctx, _id: {"status": "WAITING_EXTERNAL", "customer_message": "正在向供應商確認",
                           "order_ref": "booking-1", "internal_cost": "不能外洩", "completion_evidence": ["internal"]})


def call(target, method, path, *, token="merchant", body=None):
    raw = b"" if body is None else __import__("json").dumps(body).encode()
    pathname, _, query = path.partition("?")
    env = {"REQUEST_METHOD": method, "PATH_INFO": pathname, "QUERY_STRING": query,
           "wsgi.input": BytesIO(raw), "CONTENT_LENGTH": str(len(raw))}
    setup_testing_defaults(env)
    if token is not None:
        env["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    captured = {}
    result = b"".join(target(env, lambda status, headers: captured.update(status=status, headers=dict(headers))))
    return int(captured["status"].split()[0]), __import__("json").loads(result), captured["headers"]


def proposal():
    text = "平日下午兩點新增四人茶席，提供中文導覽。"
    return {"case_id": "00000000-0000-4000-8000-000000000001", "due_at": "2026-12-21T01:00:00Z",
            "merchant_text": text, "fields": {"name": "午後茶席", "content": text,
                "price": {"amount_minor_units": "68000", "currency": "TWD", "currency_scale_ref": "twd-v1"},
                "duration_minutes": 60, "capacity": 4, "available_times": "平日 14:00", "onsite_note": "中文導覽",
                "channels": ["WEB"]}}


def test_authenticated_commands_and_all_read_entries_share_one_work():
    target = app()
    status, work, _ = call(target, "POST", "/v1/workbench/works", body=proposal())
    assert status == 201
    work_id = work["id"]
    status, home, _ = call(target, "GET", "/v1/works?limit=1")
    assert status == 200 and home["items"][0]["work_id"] == work_id and home["view_state"] == "READY"
    status, search, _ = call(target, "GET", "/v1/search?q=%E8%8C%B6%E5%B8%AD")
    assert status == 200 and [row["work_id"] for row in search["items"]] == [work_id]
    status, link, _ = call(target, "GET", f"/v1/links/work/{work_id}?source=notification")
    assert status == 200 and link["work"]["work_id"] == work_id and link["source"] == "notification"


def test_request_context_cannot_escalate_tenant_role_or_partner_scope():
    target = app()
    status, error, _ = call(target, "POST", "/v1/workbench/works", body={**proposal(), "tenant_id": "other"})
    assert status == 400 and error["code"] == "UNTRUSTED_CONTEXT_CLAIM"
    status, error, _ = call(target, "POST", "/v1/partner/workbench/query", token="merchant", body={})
    assert status == 403 and error["code"] == "SCOPE_DENIED"
    status, result, _ = call(target, "POST", "/v1/partner/workbench/query", token="partner", body={})
    assert status == 200 and result["view_state"] == "EMPTY"


def test_expired_or_cross_tenant_links_do_not_disclose_work_and_use_problem_envelope():
    target = app()
    status, error, headers = call(target, "GET", "/v1/works", token=None)
    assert status == 401 and error["code"] == "SESSION_INVALID" and error["status"] == 401
    assert headers["Content-Type"] == "application/problem+json"
    status, error, _ = call(target, "GET", "/v1/links/work/unknown")
    assert status == 404 and error["code"] == "WORK_NOT_FOUND" and error["status"] == 404


def test_traveler_projection_cannot_expose_merchant_internal_fields():
    status, view, _ = call(app(), "GET", "/v1/traveler/works/booking-1", token="traveler")
    assert status == 200 and view == {"status": "WAITING_EXTERNAL", "customer_message": "正在向供應商確認", "order_ref": "booking-1"}
