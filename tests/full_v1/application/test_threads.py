"""共用對話的 WSGI 權限與失效邊界。"""
import pytest

from tests.full_v1.application.test_http_entrypoint import app, call

THREAD = "00000000-0000-4000-8000-000000000001"
PATH = f"/v1/threads/{THREAD}/"


@pytest.mark.parametrize("token,status", [(None, 401), ("partner", 403), ("traveler", 403), ("merchant", 422)])
def test_thread_requires_current_session_and_configured_runtime(token, status):
    assert call(app(), "GET", PATH + "timeline", token=token)[0] == status


def test_authority_denial_and_transport_outage_are_distinct():
    from services.application.threads import ThreadRuntime
    from services.application.http import Application

    for failure, expected in [(PermissionError(), 403), (TimeoutError(), 503)]:
        def connect():
            raise failure

        target = Application(sessions=app()._sessions, workbench=None,
                             threads=ThreadRuntime(connect, lambda *_: True, "MOCK"))
        assert call(target, "GET", PATH + "timeline")[0] == expected


def test_production_requires_managed_login_and_provider():
    from dataclasses import replace
    from types import SimpleNamespace
    from services.application.threads import ThreadRuntime, create_application
    from services.application.http import StaticSessionResolver, _HttpError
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
    from services.application.http import Application
    target = Application(sessions=app()._sessions, workbench=None, threads=object())
    assert call(target, "POST", PATH + action, body=body, headers={"HTTP_IDEMPOTENCY_KEY": THREAD})[0] == 400
