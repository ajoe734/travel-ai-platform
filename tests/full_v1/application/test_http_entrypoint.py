"""FV1-APP：WSGI 入口只接受驗證後的 context，並共用 Workbench 讀模型。"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from wsgiref.util import setup_testing_defaults

import pytest
from psycopg.pq import TransactionStatus

from services.application.__main__ import create_dev_application
from services.application.http import Application, AuthenticatedContext, InvalidApplicationRequest, StaticSessionResolver
from services.application.store import ReportingScope
from services.application.threads import ThreadRuntime, create_application
from services.onboarding.service import Onboarding
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository


TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ACTOR = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000002"}
NOW = "2026-12-20T01:00:00+00:00"


def app() -> Application:
    repository = InMemoryWorkbenchRepository(strict_cases=True)
    repository._control_roles[TENANT, ACTOR["actor_id"]] = "MANAGER"
    repository.seed_case(TENANT, proposal()["case_id"])
    merchant = AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    partner = AuthenticatedContext(TENANT, {"actor_kind": "PARTNER", "actor_id": "p-1"}, "PARTNER",
                                   frozenset({"workbench:read", "partner:workbench:read"}))
    traveler = AuthenticatedContext(TENANT, {"actor_kind": "CUSTOMER", "actor_id": "guest-1"}, "TRAVELER",
                                    frozenset({"traveler:work:read"}))
    return Application(sessions=StaticSessionResolver({"merchant": merchant, "partner": partner, "traveler": traveler}),
                       workbench=WorkbenchService(repository=repository), clock=lambda: NOW,
                       traveler_work=lambda _ctx, _id: {"status": "WAITING_EXTERNAL", "customer_message": "正在向供應商確認",
                           "order_ref": "booking-1", "internal_cost": "不能外洩", "completion_evidence": ["internal"]})


def call(target, method, path, *, token="merchant", body=None, headers=None):
    raw = b"" if body is None else __import__("json").dumps(body).encode()
    pathname, _, query = path.partition("?")
    env = {"REQUEST_METHOD": method, "PATH_INFO": pathname, "QUERY_STRING": query,
           "wsgi.input": BytesIO(raw), "CONTENT_LENGTH": str(len(raw))}
    setup_testing_defaults(env)
    if token is not None:
        env["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    env.update(headers or {})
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


def test_deep_link_expiry_revocation_and_cross_tenant_reads_are_isolated():
    target = app()
    _, work, _ = call(target, "POST", "/v1/workbench/works", body=proposal())
    work_id = work["id"]
    assert call(target, "GET", f"/v1/links/work/{work_id}?expires_at=2020-01-01T00:00:00Z")[1]["code"] == "SESSION_INVALID"
    resolver = StaticSessionResolver({
        "merchant": AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read"})),
        "other": AuthenticatedContext("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", ACTOR, "MERCHANT_USER", frozenset({"workbench:read"})),
    })
    isolated = Application(sessions=resolver, workbench=target._workbench, clock=lambda: NOW)
    assert call(isolated, "GET", f"/v1/links/work/{work_id}", token="merchant")[0] == 200
    assert call(isolated, "GET", f"/v1/works/{work_id}/notifications", token="other")[1]["code"] == "WORK_NOT_FOUND"
    resolver.revoke("merchant")
    assert call(isolated, "GET", f"/v1/links/work/{work_id}", token="merchant")[1]["code"] == "SESSION_INVALID"


def test_traveler_projection_cannot_expose_merchant_internal_fields():
    status, view, _ = call(app(), "GET", "/v1/traveler/works/booking-1", token="traveler")
    assert status == 200 and view == {"status": "WAITING_EXTERNAL", "customer_message": "正在向供應商確認", "order_ref": "booking-1"}
    for suffix, body in (("?order_id=another", None), ("", {"session_id": "another"})):
        assert call(app(), "GET", "/v1/traveler/works/booking-1" + suffix, token="traveler", body=body)[0] == 400


def test_health_context_and_subject_boundaries_are_explicit():
    target = app()
    assert call(target, "GET", "/healthz", token=None)[0] == 200
    status, context, _ = call(target, "GET", "/v1/context")
    assert status == 200 and context["subject_kind"] == "MERCHANT_USER"
    status, error, _ = call(target, "GET", "/v1/works", token="partner")
    assert status == 403 and error["code"] == "SCOPE_DENIED"


def test_strict_paths_and_nested_or_query_context_claims_are_rejected():
    target = app()
    status, error, _ = call(target, "GET", "/v1/links/work/evil/extra/nope")
    assert status == 404 and error["code"] == "RESOURCE_NOT_FOUND"
    status, error, _ = call(target, "GET", "/v1/workbench/works/status")
    assert status == 404 and error["code"] == "RESOURCE_NOT_FOUND"
    status, error, _ = call(target, "GET", "/v1/works?tenant_id=other")
    assert status == 400 and error["code"] == "UNTRUSTED_CONTEXT_CLAIM"
    status, error, _ = call(target, "POST", "/v1/partner/workbench/query", token="partner", body={"filter": {"tenant_id": "other"}})
    assert status == 400 and error["code"] == "UNTRUSTED_CONTEXT_CLAIM"


def test_expired_revoked_and_no_scope_sessions_are_not_fallbacks():
    merchant = AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read"}), expires_at="2026-12-19T00:00:00Z")
    no_scope = AuthenticatedContext(None, ACTOR, "MERCHANT_USER", frozenset({"workbench:read"}))
    resolver = StaticSessionResolver({"expired": merchant, "no-scope": no_scope}, clock=lambda: NOW)
    target = Application(sessions=resolver, workbench=WorkbenchService(repository=InMemoryWorkbenchRepository()), clock=lambda: NOW)
    assert call(target, "GET", "/v1/works", token="expired")[1]["code"] == "SESSION_INVALID"
    assert call(target, "GET", "/v1/works", token="no-scope")[1]["code"] == "SCOPE_DENIED"
    resolver.revoke("expired")
    assert call(target, "GET", "/v1/works", token="expired")[1]["code"] == "SESSION_INVALID"


def test_decision_http_path_uses_nonce_actor_and_idempotency_boundary():
    target = app()
    _, work, _ = call(target, "POST", "/v1/workbench/works", body=proposal())
    work_id = work["id"]
    assert call(target, "POST", f"/v1/workbench/works/{work_id}/input", body={"asset_ref": "tea", "rights_confirmed": True})[0] == 200
    _, card, _ = call(target, "POST", f"/v1/workbench/works/{work_id}/request-decision", body={"expires_at": "2026-12-21T02:00:00Z"})
    decision = card["decision"]
    payload = {"selected_option_id": "approve", "if_match_revision": decision["revision"], "if_match_payload_hash": decision["payload_hash"]}
    status, error, _ = call(target, "POST", f"/v1/workbench/decisions/{decision['id']}/submit", body=payload)
    assert status == 403 and error["code"] == "UNVERIFIED_APPROVAL_REJECTED"
    status, updated, _ = call(target, "POST", f"/v1/workbench/decisions/{decision['id']}/submit", body=payload, headers={"HTTP_X_APPROVAL_NONCE": card["approval_nonce_id"], "HTTP_IDEMPOTENCY_KEY": "approval-1"})
    assert status == 200 and updated["status"] == "RUNNING"


def test_input_status_stop_and_malformed_body_have_problem_semantics():
    target = app()
    _, work, _ = call(target, "POST", "/v1/workbench/works", body=proposal())
    work_id = work["id"]
    assert call(target, "GET", f"/v1/workbench/works/{work_id}/status")[1]["status"] == "WAITING_INPUT"
    status, result, _ = call(target, "POST", f"/v1/workbench/works/{work_id}/stop", body={"reason": "merchant request"})
    assert status == 200 and "work" in result
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/workbench/works", "CONTENT_LENGTH": "not-an-int", "wsgi.input": BytesIO()}
    setup_testing_defaults(env)
    env["HTTP_AUTHORIZATION"] = "Bearer merchant"
    captured = {}
    payload = __import__("json").loads(b"".join(target(env, lambda status, headers: captured.update(status=status))).decode())
    assert captured["status"].startswith("400") and payload["code"] == "INVALID_REQUEST"


def test_injected_onboarding_inbound_and_notification_services_keep_context_server_side():
    seen = []
    merchant = AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    repo = InMemoryWorkbenchRepository()
    repo.seed_case(TENANT, proposal()["case_id"])
    target = Application(
        sessions=StaticSessionResolver({"merchant": merchant}), workbench=WorkbenchService(repository=repo), clock=lambda: NOW,
        onboarding_command=lambda ctx, body: seen.append(("onboard", ctx.tenant_id, body)) or {"state": "STARTED"},
        inbound_event=lambda tenant, body: seen.append(("inbound", tenant, body)) or {"status": "ACCEPTED"},
        workspace=SimpleNamespace(notifications=lambda ctx, work: [
            {"tenant": ctx.tenant_id, "work_id": work["work_id"], "state": "PENDING"}]),
    )
    assert call(target, "POST", "/v1/onboarding/commands", body={"action": "START"})[1]["state"] == "STARTED"
    assert call(target, "POST", "/v1/conversations/inbound", body={"message_ref": "m-1"})[0] == 202
    _, work, _ = call(target, "POST", "/v1/workbench/works", body=proposal())
    status, notes, _ = call(target, "GET", f"/v1/works/{work['id']}/notifications")
    assert status == 200 and notes["items"][0]["tenant"] == TENANT
    assert notes["work_id"] == notes["items"][0]["work_id"] == work["id"]
    assert [entry[0] for entry in seen] == ["onboard", "inbound"]


def test_partner_query_filters_q_and_pages():
    target = app()
    item = proposal()
    assert call(target, "POST", "/v1/workbench/works", body=item)[0] == 201
    status, found, _ = call(target, "POST", "/v1/partner/workbench/query", token="partner", body={"q": "茶席", "limit": 1})
    assert status == 200 and len(found["items"]) == 1 and "茶席" in found["items"][0]["objective"]
    status, missing, _ = call(target, "POST", "/v1/partner/workbench/query", token="partner", body={"q": "完全不存在的關鍵字XYZ"})
    assert status == 200 and missing["items"] == [] and missing["view_state"] == "EMPTY"
    status, unfiltered, _ = call(target, "POST", "/v1/partner/workbench/query", token="partner", body={"q": None, "cursor": None})
    assert status == 200 and len(unfiltered["items"]) == 1
    assert call(target, "POST", "/v1/partner/workbench/query", token="partner", body={"q": 3})[1]["code"] == "INVALID_REQUEST"


@pytest.mark.parametrize("path,body", [
    ("/v1/workbench/works", {}),
    ("/v1/workbench/works/x/request-decision", {}),
    ("/v1/workbench/works/x/stop", {}),
    ("/v1/workbench/works/x/take-over", {}),
    ("/v1/workbench/decisions/x/submit", {}),
    ("/v1/workbench/works", {**proposal(), "due_at": "not-a-timestamp"}),
    ("/v1/workbench/works", {**proposal(), "case_id": "missing-case"}),
])
def test_command_required_fields_and_times_are_invalid_request(path, body):
    status, error, _ = call(app(), "POST", path, body=body)
    assert status == 400 and error["code"] == "INVALID_REQUEST"


def test_proposal_fields_must_be_object_not_an_internal_attribute_error():
    status, error, _ = call(app(), "POST", "/v1/workbench/works", body={**proposal(), "fields": "bad"})
    assert status == 400 and error["code"] == "INVALID_REQUEST"


def test_adapter_validation_errors_are_problem_responses_without_global_valueerror_masking():
    merchant = AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    target = Application(
        sessions=StaticSessionResolver({"merchant": merchant}), workbench=WorkbenchService(repository=InMemoryWorkbenchRepository()),
        onboarding_command=lambda _context, _body: (_ for _ in ()).throw(InvalidApplicationRequest("導入內容無效")),
        inbound_event=lambda _tenant, _body: (_ for _ in ()).throw(InvalidApplicationRequest("收件內容無效")),
    )
    assert call(target, "POST", "/v1/onboarding/commands", body={})[1]["code"] == "INVALID_REQUEST"
    assert call(target, "POST", "/v1/conversations/inbound", body={})[1]["code"] == "INVALID_REQUEST"


def test_dev_traveler_projection_requires_matching_customer_principal(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from uuid import uuid4
    from db.repository import work_repository

    target = create_dev_application("postgresql://unused@127.0.0.1:1/unused")
    repository = target._workbench._repo
    traveler = target._sessions.resolve("Bearer dev-traveler")
    work = dict(id=str(uuid4()), case_id=str(uuid4()), tenant_id=traveler.tenant_id, work_type="BOOKING",
                status="WAITING_EXTERNAL", principal=ACTOR)
    path = "/v1/traveler/works/" + work["id"]
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []
    conn.execute.return_value.fetchone.return_value = (traveler.tenant_id, "MOCK")
    monkeypatch.setattr(repository, "short_tx", lambda tenant: nullcontext(conn))
    monkeypatch.setattr(work_repository, "get_work", Mock(return_value=work))
    assert call(target, "GET", path, token="dev-traveler")[1]["code"] == "WORK_NOT_FOUND"
    work["principal"] = traveler.actor
    status, view, _ = call(target, "GET", path, token="dev-traveler")
    assert status == 200 and view == {"work_id": work["id"], "status": "WAITING_EXTERNAL",
                                     "order_ref": None, "next_step": "請依通知接續"}
    conn.execute.return_value.fetchone.return_value = (traveler.tenant_id, "PRODUCTION")
    assert call(target, "GET", path, token="dev-traveler")[0] == 403


class _RouteContractWorkbench:
    """Small formal-double: routes, not domain transitions, are under test."""
    def __init__(self):
        self.rows = [{"work_id": f"w-{number:03}", "objective": f"工作 {number}"} for number in range(101)]

    def get_home_view(self, _tenant):
        return list(self.rows)

    def get_available_cases(self, _tenant, _actor):
        return []

    def get_work_status(self, _tenant, work_id, *, context=None):
        return {"work_id": work_id, "status": work_id.removeprefix("status-")}

    def take_over(self, _tenant, **kwargs):
        return {"work": {"work_id": kwargs["work_id"], "status": "WAITING_HUMAN"}}

    def return_to_ai(self, _tenant, **kwargs):
        return {"work_id": kwargs["work_id"], "returned": True}


def test_home_search_cursor_and_complete_status_contracts_are_not_truncated_at_100():
    merchant = AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    target = Application(sessions=StaticSessionResolver({"merchant": merchant}), workbench=_RouteContractWorkbench())
    status, first, _ = call(target, "GET", "/v1/workbench/home?limit=100")
    assert status == 200 and len(first["items"]) == 100 and first["next_cursor"]
    status, second, _ = call(target, "GET", f"/v1/search?q=%E5%B7%A5%E4%BD%9C&cursor={first['next_cursor']}")
    assert status == 200 and [item["work_id"] for item in second["items"]] == ["w-100"] and second["next_cursor"] is None
    for state in ("WAITING_EXTERNAL", "PARTIAL", "UNKNOWN", "COMPLETED", "FAILED", "CANCELLED"):
        status, work, _ = call(target, "GET", f"/v1/workbench/works/status-{state}/status")
        assert status == 200 and work["status"] == state


def test_takeover_return_to_ai_and_missing_adapters_have_explicit_contracts():
    merchant = AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    target = Application(sessions=StaticSessionResolver({"merchant": merchant}), workbench=_RouteContractWorkbench(),
                         source_reader=lambda _ctx, _work: {"source": "authoritative"}, ai_owner={"actor_kind": "AI_AGENT", "actor_id": "ai-1"})
    assert call(target, "POST", "/v1/workbench/works/work-1/take-over", body={"case_id": "case-1", "reason": "need human"})[1]["work"]["status"] == "WAITING_HUMAN"
    assert call(target, "POST", "/v1/workbench/works/work-1/return-to-ai", body={"case_id": "case-1", "ai_proposal": {}})[1]["returned"] is True
    unavailable = Application(sessions=StaticSessionResolver({"merchant": merchant}), workbench=_RouteContractWorkbench())
    assert call(unavailable, "POST", "/v1/workbench/works/work-1/return-to-ai", body={"case_id": "case-1", "ai_proposal": {}})[1]["code"] == "CAPABILITY_UNAVAILABLE"


def test_dev_application_requires_database_and_wires_real_adapters():
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        create_dev_application("")
    target = create_dev_application("postgresql://unused@127.0.0.1:1/unused")
    assert {"dev-merchant", "dev-partner", "dev-traveler", "dev-no-scope"} <= set(target._sessions._sessions)
    assert all(value is not None for value in (target._traveler_work, target._source_reader, target._ai_owner,
                                                target._onboarding_command, target._inbound_event, target._workspace))
    assert callable(target._workspace.notifications) and callable(target._workspace.mark_notification)


def test_work_status_checks_journey_before_workbench_to_avoid_disclosing_work_id(monkeypatch):
    from unittest.mock import Mock
    from services.workbench.errors import WorkNotFoundError

    wid = "11111111-1111-4111-8111-111111111111"
    target = create_dev_application("unused", store_label="north")
    check = Mock(side_effect=WorkNotFoundError("查無工作"))
    fetch = Mock(side_effect=WorkNotFoundError(f"no work {wid} for this tenant"))
    monkeypatch.setattr(target._workspace, "work_trace", check)
    monkeypatch.setattr(target._workbench, "get_work_status", fetch)
    status, error, _ = call(target, "GET", f"/v1/workbench/works/{wid}/status", token="dev-merchant")
    assert status == 404 and error["code"] == "WORK_NOT_FOUND" and error["detail"] == "查無工作"
    check.assert_called_once_with(target._sessions.resolve("Bearer dev-merchant"), wid)
    fetch.assert_not_called()


@pytest.mark.parametrize("label", ["north", "south"])
def test_dev_journey_returns_the_shared_trace_without_changing_work_evidence(monkeypatch, label):
    from db.seeds.full_v1 import DEFAULT, ids
    from services.application import journey

    store = ids(DEFAULT, label)
    target = create_dev_application("unused", store_label=label)
    assert target._inbound_event is None
    assert target._booking.store == target._refunds.store == target._workspace.store == store
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = (store["store"], "MOCK")
    transaction = Mock(return_value=nullcontext(conn))
    monkeypatch.setattr(target._workbench._repo, "short_tx", transaction)
    evidence = dict(work_id=store["work"], case_id=store["case"], completed=False,
                    tasks=[{"status": "UNKNOWN"}], notifications=[{"status": "PENDING"}])
    read_trace = Mock(return_value=dict(evidence))
    monkeypatch.setattr(journey, "trace", read_trace)
    path = f"/v1/journeys/{store['work']}/trace"
    assert call(target, "GET", path, token="dev-traveler")[0] == 403
    transaction.assert_not_called()
    status, projection, _ = call(target, "GET", path, token="dev-merchant")
    assert (status, projection) == (200, evidence)
    transaction.assert_called_once_with(store["store"])
    read_trace.assert_called_once_with(conn, store["store"], store["work"])
    conn.execute.return_value.fetchone.return_value = (store["store"], "PRODUCTION")
    assert call(target, "GET", path, token="dev-merchant")[0] == 403
    read_trace.assert_called_once_with(conn, store["store"], store["work"])


@pytest.mark.parametrize("label", ["north", "south"])
@pytest.mark.parametrize("action,body", [
    ("text", {"message": "請確認時間"}), ("call", {}), ("end", {"session_id": "original"}),
    ("complain", {"message": "請聯絡我", "category": "TIME", "expectation": "確認時間"}),
])
def test_journey_replay_rechecks_the_offline_scope_before_reading_the_receipt(monkeypatch, label, action, body):
    import json
    from connectors.idempotency import request_hash
    from db.seeds.full_v1 import DEFAULT, ids
    from services.application import channels

    target = create_dev_application("unused", store_label=label)
    merchant = target._sessions.resolve("Bearer dev-merchant")
    store = ids(DEFAULT, label)
    tenant, work = store["store"], store["work"]
    binding = tenant, merchant.actor["actor_id"], "dev.journey." + action, "original"
    reads, saved = [], {}
    environment = "MOCK"
    inbox = Mock(return_value=SimpleNamespace(continuation=True, inbox_event_id="inbox-1", outcome="CREATED"))
    voice = Mock()
    voice.create_session.return_value = {"id": "original"}
    voice.start_session.return_value = {"id": "original", "status": "ACTIVE"}
    voice.disconnect_session.return_value = {"id": "original", "status": "DISCONNECTED"}
    intake, event = Mock(return_value="complaint-1"), Mock()
    monkeypatch.setattr(channels, "receive_inbound_message", inbox)
    monkeypatch.setattr(channels.PersistentIdentityResolver, "current_view", lambda *_: True)
    monkeypatch.setattr(channels, "VoiceService", lambda **_: voice)
    monkeypatch.setattr(channels.Complaints, "intake", intake)
    monkeypatch.setattr(channels.work_repository, "append_work_event", event)
    result = {
        "text": dict(status="CREATED", conversation_id=store["conversation"], inbox_id="inbox-1"),
        "call": dict(status="ACTIVE", session_id="original"),
        "end": dict(status="DISCONNECTED", session_id="original"),
        "complain": dict(status="OPEN", complaint_id="complaint-1"),
    }[action]
    receipt = dict(result, case_id=store["case"], work_id=work)

    def query(sql, args=()):
        if "FROM tenant" in sql:
            row = tenant, environment
        elif "FROM store_membership" in sql:
            assert args[:2] == (tenant, merchant.actor["actor_id"])
            row = (1,)
        elif "FROM work w JOIN case_record c" in sql:
            row = store["case"], 1, 1, {}, datetime.fromisoformat(NOW)
        elif "FROM voice_session" in sql:
            assert args == (tenant, store["case"], body["session_id"]) and "transport='SIP_TEST'" in sql
            row = (1,)
        elif "pg_advisory_xact_lock" in sql:
            row = None
        elif "INSERT INTO idempotency_key_record" in sql:
            assert not saved and args[:4] == binding
            saved[binding] = (args[4], json.loads(args[5]))
            row = None
        else:
            assert "FROM idempotency_key_record" in sql
            reads.append(args)
            row = saved.get(args)
        return Mock(fetchone=lambda: row)

    conn = SimpleNamespace(execute=query)
    monkeypatch.setattr(target._workbench._repo, "short_tx", lambda *_: nullcontext(conn))
    path = f"/v1/journeys/{work}/{action}"
    request = dict(token="dev-merchant", body=body, headers={"HTTP_IDEMPOTENCY_KEY": "original"})
    assert call(target, "POST", path, **request)[:2] == (200, receipt)
    assert saved == {binding: (request_hash({"work_id": work, "body": body}), receipt)}
    assert call(target, "POST", path, **request)[:2] == (200, receipt)
    if body:
        changed = dict(body, **{next(iter(body)): "更改內容"})
        assert call(target, "POST", path, **dict(request, body=changed))[0] == 400
    event.assert_called_once_with(conn, tenant_id=tenant, work_id=work, event_type="journey." + action,
                                  schema_version="1.0", payload=result, occurred_at=NOW, correlation_id=store["case"])
    for handler, expected in ((inbox, "text"), (voice.create_session, "call"), (voice.start_session, "call"),
                              (voice.disconnect_session, "end"), (intake, "complain")):
        assert handler.call_count == (1 if action == expected else 0)
    if action == "text":
        assert inbox.call_args.kwargs["raw_payload"]["receipt"]["source_event_id"] == "original"
        assert inbox.call_args.kwargs["raw_payload"]["source"] == body
    environment = "PRODUCTION"
    wrong_environment = call(target, "POST", path, **request)[0]
    environment = "MOCK"
    revoked = replace(merchant, capabilities=merchant.capabilities - {"journeys:offline"})
    target._sessions = StaticSessionResolver({"dev-merchant": revoked})
    missing_scope = call(target, "POST", path, **request)[0]
    assert (wrong_environment, missing_scope) == (403, 403)
    assert reads == [binding] * (3 if body else 2)


@pytest.mark.parametrize("development", [True, False])
def test_invalid_identifier_is_rejected_before_querying_work(development):
    if development:
        target = create_dev_application("unused", store_label="north")
    else:
        target = app()
        target._threads = ThreadRuntime(lambda: pytest.fail("不應查詢資料庫"), lambda *_: True, "MOCK")
    for path in ("/v1/workbench/works/wrong/status", "/v1/journeys/wrong/trace"):
        status, problem, _ = call(target, "GET", path, token="dev-merchant" if development else "merchant")
        assert (status, problem["code"], problem["detail"]) == (400, "INVALID_REQUEST", "工作識別無效")


def test_write_capability_alone_does_not_make_a_partner_an_employee():
    target = app()
    context = AuthenticatedContext(TENANT, dict(ACTOR, actor_kind="PARTNER"), "MERCHANT_USER",
                                   frozenset({"workbench:read", "workbench:write"}))
    target._sessions = StaticSessionResolver({"merchant": context})
    assert call(target, "GET", "/v1/workbench/home")[0] == 403
    assert call(target, "POST", "/v1/workbench/works", body=proposal())[0] == 403
    assert target._workbench.get_home_view(TENANT) == []


def test_home_lists_open_cases_without_works_only_for_writers():
    target = app()
    case_id = proposal()["case_id"]
    status, home, _ = call(target, "GET", "/v1/workbench/home")
    assert status == 200 and home["available_cases"] == [{"case_id": case_id, "label": "服務改版需求"}]
    reader = AuthenticatedContext(TENANT, ACTOR, "MERCHANT_USER", frozenset({"workbench:read"}))
    target._sessions = StaticSessionResolver({"merchant": reader})
    status, read_home, _ = call(target, "GET", "/v1/workbench/home")
    assert status == 200 and "available_cases" not in read_home


@pytest.fixture
def managed_store(monkeypatch):
    from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult, _InMemoryConn

    org = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    merchant = app()._sessions.resolve("Bearer merchant")

    class Database(_InMemoryConn):
        info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        role = "MANAGER"
        # 僅在模擬資料庫等待時指定交易重查時間。
        transaction_time = None
        today = datetime.fromisoformat("2026-12-31T17:00:00+00:00")
        case = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        open_tasks = []

        def transaction(self):
            return nullcontext()

        def execute(self, sql, params=()):
            if sql.startswith(("SELECT set_config", "SELECT pg_advisory_xact_lock")):
                return _FakeResult()
            if "SELECT organization_id FROM tenant" in sql:
                return _FakeResult((org,) if params == (TENANT,) else None)
            if "SELECT m.store_role" in sql:
                allowed = self.role and params == (org, TENANT, ACTOR["actor_id"])
                return _FakeResult((self.role, NOW, "login") if allowed else None)
            if "SELECT 1 FROM store_membership" in sql:
                return _FakeResult((1,) if params == (TENANT, ACTOR["actor_id"], self.role) else None)
            if "SELECT id FROM case_record" in sql:
                return _FakeResult((self.case,) if params == (self.case,) else None)
            if sql == "SELECT clock_timestamp()":
                return _FakeResult((self.transaction_time or self.today,))
            if "FROM execution_task t" in sql and "operation_schedule" in sql:
                assert params[-1] == TENANT
                return _FakeResult(rows=self.open_tasks)
            return super().execute(sql, params)

    db = Database()

    # 受管登入在交易前以 UTC 查驗期限，須與交易內 clock_timestamp() 同步。
    class ManagedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return db.today.astimezone(tz) if tz is not None else db.today.astimezone().replace(tzinfo=None)

    monkeypatch.setattr("services.application.threads.datetime", ManagedDateTime)
    users = {"Bearer merchant": merchant}
    config = {
        "sessions": SimpleNamespace(resolve=users.get),
        "repository": PostgresWorkbenchRepository(lambda: nullcontext(db), actor_id=ACTOR["actor_id"]),
        "connector": SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")),
        "threads": ThreadRuntime(lambda: nullcontext(db), lambda *_: False, "PRODUCTION",
                                 provider_allowed=lambda *_: False),
        "organization_id": org,
        "onboarding": Onboarding(connectors={}),
        "reporting": {TENANT: ReportingScope(db.case, "Asia/Taipei")},
    }
    return config, db, users
