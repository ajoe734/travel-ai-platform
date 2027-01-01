"""驗證同源工作台 WSGI 入口、合成登入注入與正式模式拒絕。

此測試匯入 psycopg 相關模組，於 hosted CI（repository-validation.yml）執行。
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.application import __main__ as application_main
from services.application.__main__ import (
    PhoneAcceptanceHarness,
    create_dev_application,
    create_same_origin_workbench_wsgi,
    require_non_production_environment,
)
from services.application.http import Application, AuthenticatedContext, StaticSessionResolver
from services.application.threads import ThreadRuntime, create_application
from services.workbench.repository import PostgresWorkbenchRepository

ROOT = Path(__file__).resolve().parents[3]
CLIENT_DIR = ROOT / "clients/full_v1"
TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ACTOR = {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000002"}


def _mock_application(*, token: str = "phone-staff", expired: bool = False) -> tuple[Application, StaticSessionResolver]:
    context = AuthenticatedContext(
        TENANT,
        ACTOR,
        "MERCHANT_USER",
        frozenset({"workbench:read", "workbench:write", "threads:internal"}),
        expires_at="2020-01-01T00:00:00Z" if expired else None,
    )
    resolver = StaticSessionResolver({token: context})

    def no_io():
        pytest.fail("工作台靜態資源與登入核對不應讀取資料庫")

    app = create_application(
        environment="MOCK",
        sessions=resolver,
        repository=PostgresWorkbenchRepository(no_io, actor_id=ACTOR["actor_id"]),
        connector=OtaDelayedPublicationMock(),
        threads=ThreadRuntime(no_io, lambda *_: True, "MOCK"),
    )
    return app, resolver


def _wsgi_call(target, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes = b""):
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": BytesIO(body),
    }
    if headers:
        environ.update(headers)
    captured: dict = {}
    raw = b"".join(target(environ, lambda status, hdrs: captured.update(status=status, headers=dict(hdrs))))
    return int(captured["status"].split()[0]), raw, captured["headers"]


def test_same_origin_serves_exact_client_assets_and_blocks_traversal():
    app, _ = _mock_application()
    wsgi = create_same_origin_workbench_wsgi(application=app, client_dir=CLIENT_DIR)

    status, _, headers = _wsgi_call(wsgi, "GET", "/")
    assert status == 302
    assert headers["Location"] == "/thread-workbench.html"
    assert headers["Cache-Control"] == "no-store"

    for name in ("thread-workbench.html", "thread-workbench.mjs", "application.mjs", "interaction.mjs", "forms.mjs"):
        status, body, headers = _wsgi_call(wsgi, "GET", f"/{name}")
        expected = (CLIENT_DIR / name).read_bytes()
        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        assert hashlib.sha256(body).hexdigest() == hashlib.sha256(expected).hexdigest()
        assert b"phone-staff" not in body

    assert _wsgi_call(wsgi, "GET", "/../AGENTS.md")[0] == 404
    assert _wsgi_call(wsgi, "POST", "/thread-workbench.html")[0] == 404
    assert _wsgi_call(wsgi, "GET", "/healthz")[0] == 200


def test_gap2_without_injection_returns_401_and_with_test_injection_returns_200():
    app, _ = _mock_application()
    no_injection = create_same_origin_workbench_wsgi(application=app, client_dir=CLIENT_DIR)
    status, raw, headers = _wsgi_call(no_injection, "GET", "/v1/context")
    assert status == 401
    assert headers["Content-Type"] == "application/problem+json"
    assert json.loads(raw)["code"] == "SESSION_INVALID"

    injected = create_same_origin_workbench_wsgi(
        application=app,
        client_dir=CLIENT_DIR,
        synthetic_login_token="phone-staff",
        allow_synthetic_login=True,
        bind_host="127.0.0.1",
        provider_mode="offline",
    )
    status, raw, _ = _wsgi_call(injected, "GET", "/v1/context")
    assert status == 200
    payload = json.loads(raw)
    assert payload["subject_kind"] == "MERCHANT_USER"
    assert "workbench:write" in payload["capabilities"]

    # 明確帶入無效憑證或空值時仍必須拒絕，不得被合成登入覆蓋。
    for authorization in ("Bearer invalid-token", ""):
        status, raw, _ = _wsgi_call(
            injected, "GET", "/v1/context", headers={"HTTP_AUTHORIZATION": authorization}
        )
        assert status == 401
        assert json.loads(raw)["code"] == "SESSION_INVALID"


def test_same_origin_without_login_still_requires_isolation(monkeypatch):
    assert not hasattr(application_main, "SameOriginWorkbenchWSGI")
    app, _ = _mock_application()
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(ValueError, match="正式模式"):
        create_same_origin_workbench_wsgi(application=app)


@pytest.mark.parametrize("allow", [True, False])
def test_harness_rejects_unsafe_configuration_before_reset(monkeypatch, allow):
    monkeypatch.setattr(PhoneAcceptanceHarness, "reset", lambda _: pytest.fail("不可先建立演練資料"))
    monkeypatch.setenv("APP_ENV", "staging")
    with pytest.raises(ValueError, match="正式模式"):
        PhoneAcceptanceHarness("unused", control_token="fixture", allow_synthetic_login=allow)
    monkeypatch.delenv("APP_ENV")
    with pytest.raises(ValueError, match="127.0.0.1"):
        PhoneAcceptanceHarness("unused", control_token="fixture", allow_synthetic_login=allow, bind_host="0.0.0.0")


@pytest.mark.parametrize("options,status", [
    ({}, 401), ({"allow_synthetic_login": True}, 200),
    ({"allow_synthetic_login": False}, 401), ({"allow_synthetic_login": "false"}, 401),
])
def test_harness_login_requires_explicit_enablement(monkeypatch, options, status):
    monkeypatch.setattr(PhoneAcceptanceHarness, "reset", lambda _: None)
    harness = PhoneAcceptanceHarness("unused", control_token="fixture", **options)
    code, body, _ = _wsgi_call(harness.wsgi, "GET", "/v1/context")
    assert code == status
    if status == 200:
        assert json.loads(body)["tenant_id"] == harness.store["store"]
        code, body, _ = _wsgi_call(harness.wsgi, "GET", "/v1/context",
                                   headers={"HTTP_AUTHORIZATION": "Bearer phone-south"})
        assert code == 200 and json.loads(body)["tenant_id"] != harness.store["store"]
        harness.application._sessions.revoke("phone-staff")
        assert _wsgi_call(harness.wsgi, "GET", "/v1/context")[0] == 401


def test_control_endpoint_never_receives_synthetic_login_header():
    app, _ = _mock_application()
    seen: list[str | None] = []

    def control(environ, start_response):
        seen.append(environ.get("HTTP_AUTHORIZATION"))
        start_response("403 Forbidden", [("Content-Type", "application/json"), ("Content-Length", "2")])
        return [b"{}"]

    injected = create_same_origin_workbench_wsgi(
        application=app,
        client_dir=CLIENT_DIR,
        synthetic_login_token="phone-staff",
        allow_synthetic_login=True,
        control_handler=control,
    )
    status, _, _ = _wsgi_call(injected, "GET", "/_phone_acceptance/status")
    assert status == 403
    assert seen == [None]


@pytest.mark.parametrize(
    "env",
    [
        {"ENVIRONMENT": "production"},
        {"APP_ENV": "prod"},
        {"TRAVEL_ENV": "PRODUCTION"},
        {"FV1_ENVIRONMENT": "production"},
        {"NODE_ENV": "production"},
        {"FV1_MODE": "production-eu"},
        {"APP_ENV": "staging"},
        {"FV1_PROVIDER_MODE": "live"},
    ],
)
def test_production_env_rejects_synthetic_login_injection(monkeypatch, env: dict[str, str]):
    app, _ = _mock_application()
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="正式模式") as refused:
        require_non_production_environment(env, environment="MOCK", provider_mode="offline", bind_host="127.0.0.1")
    assert not any(value in str(refused.value) for value in env.values())
    with pytest.raises(ValueError, match="正式模式"):
        create_same_origin_workbench_wsgi(
            application=app,
            client_dir=CLIENT_DIR,
            synthetic_login_token="phone-staff",
            allow_synthetic_login=True,
        )


def test_production_application_and_unsafe_options_reject_synthetic_login():
    prod_runtime = ThreadRuntime(lambda: None, lambda *_: True, "PRODUCTION", provider_allowed=lambda *_: True)
    sessions = SimpleNamespace(resolve=lambda _token: None)
    prod_app = create_application(
        sessions=sessions,
        repository=PostgresWorkbenchRepository(lambda: None, actor_id=ACTOR["actor_id"]),
        connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")),
        threads=prod_runtime,
    )
    with pytest.raises(ValueError, match="正式模式"):
        create_same_origin_workbench_wsgi(
            application=prod_app,
            client_dir=CLIENT_DIR,
            synthetic_login_token="phone-staff",
            allow_synthetic_login=True,
        )

    mock_app, resolver = _mock_application()
    with pytest.raises(ValueError, match="allow_synthetic_login"):
        create_same_origin_workbench_wsgi(
            application=mock_app,
            client_dir=CLIENT_DIR,
            synthetic_login_token="phone-staff",
            allow_synthetic_login=False,
        )
    for bad_host in ("0.0.0.0", "localhost", "::1"):
        with pytest.raises(ValueError, match="127.0.0.1"):
            create_same_origin_workbench_wsgi(
                application=mock_app,
                client_dir=CLIENT_DIR,
                synthetic_login_token="phone-staff",
                allow_synthetic_login=True,
                bind_host=bad_host,
            )
    with pytest.raises(ValueError, match="offline"):
        create_same_origin_workbench_wsgi(
            application=mock_app,
            client_dir=CLIENT_DIR,
            synthetic_login_token="phone-staff",
            allow_synthetic_login=True,
            provider_mode="live",
        )
    with pytest.raises(ValueError, match="不存在或已失效"):
        create_same_origin_workbench_wsgi(
            application=mock_app,
            client_dir=CLIENT_DIR,
            synthetic_login_token="unknown-token",
            allow_synthetic_login=True,
        )
    resolver.revoke("phone-staff")
    with pytest.raises(ValueError, match="不存在或已失效"):
        create_same_origin_workbench_wsgi(
            application=mock_app,
            client_dir=CLIENT_DIR,
            synthetic_login_token="phone-staff",
            allow_synthetic_login=True,
        )
    # 沒有 ThreadRuntime 的既有 create_dev_application 不可冒充同源工作台入口。
    dev_app = create_dev_application("postgresql://unused@127.0.0.1:1/unused")
    with pytest.raises(ValueError, match="ThreadRuntime"):
        create_same_origin_workbench_wsgi(application=dev_app, client_dir=CLIENT_DIR)
    # 正式 ThreadRuntime.environment 即使包在 StaticSessionResolver 也要拒絕。
    mixed, _ = _mock_application()
    mixed._threads = replace(mixed._threads, environment="PRODUCTION")
    with pytest.raises(ValueError, match="正式模式"):
        create_same_origin_workbench_wsgi(
            application=mixed,
            client_dir=CLIENT_DIR,
            synthetic_login_token="phone-staff",
            allow_synthetic_login=True,
        )


def test_create_same_origin_workbench_wsgi_checks_os_environ_when_env_omitted(monkeypatch):
    app, _ = _mock_application()
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(ValueError, match="正式模式"):
        create_same_origin_workbench_wsgi(
            application=app,
            client_dir=CLIENT_DIR,
            synthetic_login_token="phone-staff",
            allow_synthetic_login=True,
        )


@pytest.mark.parametrize("token,disconnect", [("invalid", False), ("fixture", False), ("fixture", True)])
def test_phone_shutdown_follows_wsgi_write_even_on_disconnect(monkeypatch, token, disconnect):
    from wsgiref.handlers import SimpleHandler
    from wsgiref.util import setup_testing_defaults
    from services.application.__main__ import PhoneAcceptanceHarness

    events = []

    class Output(BytesIO):
        def write(self, data):
            if data.startswith(b"{"):
                events.append(json.loads(data))
                if disconnect:
                    raise BrokenPipeError
            return super().write(data)

    # 讓停機執行緒立即被排程，穩定重現先停機才寫回應的競速。
    monkeypatch.setattr("services.application.__main__.threading.Thread",
                        lambda *, target, daemon: SimpleNamespace(start=target))
    harness = PhoneAcceptanceHarness.__new__(PhoneAcceptanceHarness)
    harness.control_token = "fixture"
    harness._on_shutdown = lambda: events.append("shutdown")
    env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/_phone_acceptance/shutdown",
           "HTTP_X_PHONE_ACCEPTANCE_CONTROL": token}
    setup_testing_defaults(env)
    output = Output()
    SimpleHandler(BytesIO(), output, BytesIO(), env).run(harness._control)
    if token == "invalid":
        assert output.getvalue().startswith(b"HTTP/1.0 403")
        assert "shutdown" not in events
    else:
        assert output.getvalue().startswith(b"HTTP/1.0 200")
        assert events == [{"status": "stopping"}, "shutdown"]


def test_phone_acceptance_control_maps_voice_state_conflict_to_409_json():
    from services.application.__main__ import PhoneAcceptanceHarness
    from services.voice.errors import VoiceStateConflict

    stub = SimpleNamespace(
        control_token="ctrl-token",
        _json_response=PhoneAcceptanceHarness._json_response,
        deliver_pbx=lambda *_a, **_k: (_ for _ in ()).throw(VoiceStateConflict("invalid transfer/session transition")),
    )
    body = json.dumps({"thread": "keyboard", "state": "BRIDGED_CONNECTED"}).encode("utf-8")
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/_phone_acceptance/pbx",
        "CONTENT_LENGTH": str(len(body)),
        "HTTP_X_PHONE_ACCEPTANCE_CONTROL": "ctrl-token",
        "wsgi.input": BytesIO(body),
    }
    captured: dict = {}
    raw = b"".join(
        PhoneAcceptanceHarness._control(
            stub, environ, lambda status, headers: captured.update(status=status, headers=dict(headers))
        )
    )
    assert captured["status"] == "409 Conflict"
    assert json.loads(raw) == {"error": "invalid transfer/session transition"}
