"""共用對話的 WSGI 權限與失效邊界。"""
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest
from psycopg import OperationalError

from connectors.messaging.text import EnvelopeValidationError, ScopeMismatchError
from services.application.http import Application, InvalidApplicationRequest, StaticSessionResolver
from services.application.threads import ThreadRuntime

from tests.full_v1.application.test_http_entrypoint import app, call

THREAD = "00000000-0000-4000-8000-000000000001"
PATH = f"/v1/threads/{THREAD}/"


@pytest.mark.parametrize("token,status", [(None, 401), ("partner", 403), ("traveler", 403), ("merchant", 422)])
def test_thread_requires_current_session_and_configured_runtime(token, status):
    assert call(app(), "GET", PATH + "timeline", token=token)[0] == status


def test_authority_denial_and_transport_outage_are_distinct():

    for failure, expected in [(PermissionError(), 403), (TimeoutError(), 503)]:
        def connect():
            raise failure

        target = Application(sessions=app()._sessions, workbench=None,
                             threads=ThreadRuntime(connect, lambda *_: True, "MOCK"))
        assert call(target, "GET", PATH + "timeline")[0] == expected


def test_production_requires_managed_login_and_provider():
    from services.application.threads import create_application
    from services.application.http import _HttpError
    from services.workbench.repository import PostgresWorkbenchRepository

    runtime = ThreadRuntime(lambda: None, lambda *_: True, "PRODUCTION", provider_allowed=lambda *_: False)
    sessions = SimpleNamespace(resolve=lambda token: None)
    config = dict(sessions=sessions, repository=PostgresWorkbenchRepository(lambda: None, actor_id=THREAD),
                  connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")), threads=runtime)
    assert call(create_application(**config), "GET", PATH + "timeline")[0] == 401
    user = app()._sessions.resolve("Bearer merchant")
    sessions.resolve = lambda token: user
    assert call(create_application(**config), "GET", "/v1/context")[0] == 403
    sessions.resolve = lambda token: replace(user, actor=dict(user.actor, actor_id=THREAD))
    assert call(create_application(**config), "GET", "/v1/context")[0] == 200
    for invalid in [dict(sessions=StaticSessionResolver({})), dict(threads=replace(runtime, environment="MOCK")),
                    dict(threads=replace(runtime, provider_allowed=None)), dict(connector=None),
                    dict(connector=SimpleNamespace(account=SimpleNamespace(environment="sandbox")))]:
        with pytest.raises(ValueError):
            create_application(**(config | invalid))
    with pytest.raises(_HttpError) as denied:
        runtime.require_provider(None, None, "turn", object())
    assert denied.value.status == 422


@pytest.mark.parametrize("action,body", [
    ("claim", {"expected_epoch": True}), ("claim", {"expected_epoch": 1, "connected": True}),
    ("turn", {"session_id": THREAD, "confirmed": True}), ("transfer", {"session_id": THREAD, "destination": "other"}),
    ("reply", {"expected_epoch": 1, "causation_id": THREAD, "text": "ok", "actor": "other"}),
])
def test_commands_never_accept_authority_fields(action, body):
    target = Application(sessions=app()._sessions, workbench=None, threads=object())
    assert call(target, "POST", PATH + action, body=body, headers={"HTTP_IDEMPOTENCY_KEY": THREAD})[0] == 400


@pytest.mark.parametrize("failure,status,code", [
    (InvalidApplicationRequest("此渠道不接受額外時間戳記"), 400, "INVALID_REQUEST"),
    (EnvelopeValidationError("private"), 400, "INVALID_REQUEST"),
    (ScopeMismatchError("private"), 403, "SCOPE_DENIED"),
    (ValueError("private"), 409, "THREAD_CONFLICT"),
])
def test_inbound_error_mapping(failure, status, code):
    def receive(*args, **kwargs):
        raise failure

    target = Application(sessions=app()._sessions, workbench=None, threads=SimpleNamespace(receive=receive))
    actual, problem, _ = call(target, "POST", PATH + "inbound",
                              body=dict(provider="LINE", payload="{}", signature="signed", timestamp="1"))
    assert (actual, problem["code"]) == (status, code)
    assert "private" not in problem["detail"]


TRACE = f"/v1/journeys/{THREAD}/trace"


@pytest.mark.parametrize("failure", [ConnectionError, TimeoutError, OperationalError])
def test_work_trace_outage(failure):
    def connect():
        raise failure("private")

    target = Application(sessions=app()._sessions, workbench=None,
                         threads=ThreadRuntime(connect, lambda *_: True, "MOCK"))
    status, problem, _ = call(target, "GET", TRACE)
    assert (status, problem["code"]) == (503, "CHANNEL_UNAVAILABLE")
    assert "private" not in problem["detail"]


def test_work_trace_rejects_non_employee_before_connect():
    user = app()._sessions.resolve("Bearer merchant")
    agent = replace(user, actor=dict(user.actor, actor_kind="AI_AGENT"))
    target = Application(sessions=StaticSessionResolver({"merchant": agent}), workbench=None,
                         threads=ThreadRuntime(lambda: pytest.fail("unexpected connection"), lambda *_: True, "MOCK"))
    assert call(target, "GET", TRACE)[0] == 403


def test_turn_rechecks_authority_before_secondary_read(monkeypatch):
    from services.application import threads

    primary, secondary = object(), object()
    user = app()._sessions.resolve("Bearer merchant")
    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (user.tenant_id, "MOCK"))

    def run_turn(*, transaction, read):
        read(secondary)
        pytest.fail("revoked turn continued")

    def authorize(conn, context, resource, action):
        assert (context, resource, action) == (user, THREAD, "turn")
        return conn is primary

    monkeypatch.setattr(threads.agent, "run_turn", run_turn)
    runtime = ThreadRuntime(lambda: nullcontext(primary), authorize, "MOCK",
                            turns=lambda *_: dict(read=lambda conn: pytest.fail("read after revocation")))
    target = Application(sessions=app()._sessions, workbench=None, threads=runtime)
    assert call(target, "POST", PATH + "turn", body=dict(session_id=THREAD))[0] == 403
